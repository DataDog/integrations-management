# Unless explicitly stated otherwise all files in this repository are licensed under the Apache-2 License.

# This product includes software developed at Datadog (https://www.datadoghq.com/) Copyright 2025 Datadog, Inc.

import json
import os
import tempfile
import time
from collections.abc import Callable
from typing import Final, Iterable, NamedTuple, Optional

from az_shared.constants import GRAPH_ASSIGNEE_NOT_IN_DIRECTORY
from az_shared.errors import (
    ExistenceCheckError,
    ResourceGroupNotFoundError,
    ResourceNotFoundError,
    TimeoutError,
)
from az_shared.execute_cmd import execute
from az_shared.logs import log

from .az_cmd import AzCmd, set_subscription
from .configuration import Configuration, ControlPlaneType, ControlPlane
from .constants import (
    CONTAINER_APPS_JOBS_CONTRIBUTOR,
    INITIAL_DEPLOY_IDENTITY_NAME,
    INTEGRATION_TAG,
    MONITORING_CONTRIBUTOR_ID,
    MONITORING_READER_ID,
    RG_DELETING_POLL_INTERVAL,
    SCALING_CONTRIBUTOR_ID,
    STORAGE_READER_AND_DATA_ACCESS_ID,
    WEBSITE_CONTRIBUTOR_ID,
)


class TaskRoleAssignment(NamedTuple):
    """A role assignment that a control plane task gets in every subscription the control plane covers."""

    task: str  # "resources", "scaling" or "diagnostic_settings"
    role_id: str
    resource_group_scoped: bool  # scoped to the control plane resource group if True, else the whole subscription


# Single source of truth for granting, revoking, and describing (--dry-run) the per-subscription role assignments
SUBSCRIPTION_TASK_ROLE_ASSIGNMENTS: Final = (
    TaskRoleAssignment("resources", MONITORING_READER_ID, resource_group_scoped=False),
    TaskRoleAssignment("scaling", SCALING_CONTRIBUTOR_ID, resource_group_scoped=True),
    TaskRoleAssignment("diagnostic_settings", MONITORING_CONTRIBUTOR_ID, resource_group_scoped=False),
    TaskRoleAssignment("diagnostic_settings", STORAGE_READER_AND_DATA_ACCESS_ID, resource_group_scoped=True),
)


def task_role_assignment_scope(assignment: TaskRoleAssignment, sub_id: str, resource_group: str) -> str:
    subscription_scope = f"/subscriptions/{sub_id}"
    return f"{subscription_scope}/resourceGroups/{resource_group}" if assignment.resource_group_scoped else subscription_scope


def create_initial_deploy_identity(control_plane_rg: str, control_plane_region: str):
    """Create a managed identity for initial deploy if it does not exist"""
    try:
        log.info("Checking if user-assigned managed identity already exists...")
        execute(
            AzCmd("identity", "show")
            .param("--name", INITIAL_DEPLOY_IDENTITY_NAME)
            .param("--resource-group", control_plane_rg)
        )
        log.info(
            f"User-assigned managed identity '{INITIAL_DEPLOY_IDENTITY_NAME}' already exists - reusing existing identity"
        )
        return
    except ResourceNotFoundError:
        log.info("User-assigned managed identity not found - creating new identity")

    execute(
        AzCmd("identity", "create")
        .param("--name", INITIAL_DEPLOY_IDENTITY_NAME)
        .param("--resource-group", control_plane_rg)
        .param("--location", control_plane_region)
        .param("--tags", INTEGRATION_TAG)
    )


def create_custom_container_app_start_role(role_name: str, role_scope: str):
    """Create a custom role for starting container app jobs if it does not exist"""

    try:
        log.info(f"Checking if custom role definition '{role_name}' already exists...")
        output = execute(
            AzCmd("role", "definition list")
            .param("--name", role_name)
            .param("--scope", role_scope)
            .param("--output", "tsv")
        )
        if output.strip():
            log.info(f"Custom role definition '{role_name}' already exists - reusing existing role")
            return

        # `az role definition list` returns empty string if the role definition doesn't exist
        log.info(f"Custom role definition '{role_name}' not found - creating new role")
    except Exception as e:
        raise ExistenceCheckError(f"Failed to check if custom role definition '{role_name}' exists: {e}") from e

    log.info(f"Creating custom role definition {role_name}")

    role_definition = {
        "Name": role_name,
        "IsCustom": True,
        "Description": "Custom role to start container app jobs",
        "Actions": ["Microsoft.App/jobs/start/action"],
        "NotActions": [],
        "AssignableScopes": [role_scope],
    }

    with tempfile.NamedTemporaryFile("w+", delete=False, suffix=".json") as tmpfile:
        json.dump(role_definition, tmpfile)
        tmpfile.flush()
        tmpfile_path = tmpfile.name

    try:
        execute(AzCmd("role", "definition create").param("--role-definition", tmpfile_path))
    except Exception as e:
        raise RuntimeError(f"Failed to create custom role definition '{role_name}': {e}") from e
    finally:
        os.unlink(tmpfile_path)


def role_exists(role_id: str, scope: str, principal_id: str) -> bool:
    """Check if a role assignment exists for a given role, scope, and principal"""

    try:
        output = execute(
            AzCmd("role", "assignment list")
            .param("--assignee", principal_id)
            .param("--role", role_id)
            .param("--scope", scope)
            .param("--query", '"length([])"')
            .param("--output", "tsv")
        )

        return int(output.strip()) > 0
    except (RuntimeError, ValueError) as e:
        # Graph lag on list --assignee; omit error log (create path still runs).
        if not (GRAPH_ASSIGNEE_NOT_IN_DIRECTORY in str(e) and principal_id in str(e)):
            log.error(f"Failed to check if role assignment exists: {e}")
        return False


def assign_custom_role_to_identity(
    role_name: str,
    role_id: str,
    control_plane_resource_group: str,
    control_plane_rg_scope: str,
):
    """Assign the custom role to the managed identity if the role assignment does not exist"""
    log.info("Assigning custom role to managed identity")
    identity_id = execute(
        AzCmd("identity", "show")
        .param("--name", INITIAL_DEPLOY_IDENTITY_NAME)
        .param("--resource-group", control_plane_resource_group)
        .param("--query", "principalId")
        .param("--output", "tsv")
    ).strip()

    log.debug(f"Checking if custom role assignment already exists for role {role_name} to identity {identity_id}")
    if role_exists(role_id, control_plane_rg_scope, identity_id):
        log.info(f"Custom role assignment already exists for role {role_name} to managed identity - skipping")
        return
    log.debug("Custom role assignment not found - creating new assignment")

    execute(
        AzCmd("role", "assignment create")
        .param("--role", role_id)
        .param("--assignee-object-id", identity_id)
        .param("--assignee-principal-type", "ServicePrincipal")
        .param("--scope", control_plane_rg_scope)
    )


def wait_for_role_definition_ready(role_name: str, role_scope: str) -> str:
    """Waits for custom role definition to be available in Azure.
    Role definitions are created asynchronously, so we need to wait for them to be available.
    Returns the role ID when the role definition is ready.
    """
    log.info(f"Waiting for role definition {role_name} to be ready...")

    start_time = time.time()
    max_wait_seconds = 120
    poll_interval = 5  # seconds
    while time.time() - start_time < max_wait_seconds:
        try:
            role_id = execute(
                AzCmd("role", "definition list")
                .param("--name", role_name)
                .param("--scope", role_scope)
                .param("--query", '"[0].name"')
                .param("--output", "tsv")
            ).strip()

            if role_id:
                log.info(f"Role definition {role_name} is ready")
                log.debug(f"ID: {role_id}")
                return role_id

        except RuntimeError as e:
            raise ExistenceCheckError(f"Failure to check if role definition {role_name} is ready: {e}") from e

        log.info(f"Role definition {role_name} not yet available, will check again in {poll_interval} seconds")
        time.sleep(poll_interval)

    raise TimeoutError(f"Timeout waiting for role definition {role_name} to be ready after {max_wait_seconds} seconds")


def create_initial_deploy_role(config: Configuration):
    log.info("Creating identity for initial deployment...")
    create_initial_deploy_identity(config.control_plane.resource_group, config.control_plane.region)

    log.info("Defining custom ContainerAppStart role...")
    role_scope = config.control_plane_rg_scope
    create_custom_container_app_start_role(config.container_app_start_role_name, role_scope)

    role_id = wait_for_role_definition_ready(config.container_app_start_role_name, role_scope)

    log.info("Assigning custom role to identity...")
    assign_custom_role_to_identity(
        config.container_app_start_role_name,
        role_id,
        config.control_plane.resource_group,
        role_scope,
    )


def get_function_app_principal_id(resouce_group: str, subscription_id: str, function_app_name: str) -> str:
    """Get the principal ID of a Function App's managed identity."""
    log.debug(f"Getting principal ID for Function App {function_app_name}")
    output = execute(
        AzCmd("functionapp", "identity show")
        .param("--subscription", subscription_id)
        .param("--name", function_app_name)
        .param("--resource-group", resouce_group)
        .param("--query", "principalId")
        .param("--output", "tsv")
    )
    return output.strip()


def get_container_app_job_principal_id(resource_group: str, subscription_id: str, job_name: str) -> str:
    """Get the principal ID of a Container App Job's managed identity."""
    log.debug(f"Getting principal ID for Container App Job {job_name}")
    output = execute(
        AzCmd("containerapp", "job show")
        .param("--name", job_name)
        .param("--subscription", subscription_id)
        .param("--resource-group", resource_group)
        .param("--query", "identity.principalId")
        .param("--output", "tsv")
    )
    return output.strip()


def assign_role(scope: str, principal_id: str, role_id: str, control_plane_id: str):
    """Assign a role to a principal at a given scope."""

    log.debug(
        f"Checking if role assignment already exists for role {role_id} to principal {principal_id} at scope {scope}"
    )

    if role_exists(role_id, scope, principal_id):
        log.debug(
            f"Role assignment already exists for role {role_id} to principal {principal_id} at scope {scope} - skipping"
        )
        return
    log.debug("Role assignment not found - creating new assignment")

    log.debug(f"Assigning role {role_id} to principal {principal_id} at scope {scope}")
    execute(
        AzCmd("role", "assignment create")
        .param("--assignee-object-id", principal_id)
        .param("--assignee-principal-type", "ServicePrincipal")
        .param("--role", role_id)
        .param("--scope", scope)
        .param("--description", f"ddlfo{control_plane_id}")
    )


def remove_role(scope: str, principal_id: str, role_id: str) -> None:
    """Remove a role assignment for a principal at a given scope."""

    log.debug(f"Removing role assignment for role {role_id} from principal {principal_id} at scope {scope}")

    output = execute(
        AzCmd("role", "assignment list")
        .param("--scope", scope)
        .param("--assignee", principal_id)
        .param("--role", role_id)
        .param("--query", "[].id")
        .param("--output", "tsv")
    )
    assignment_ids = [aid.strip() for aid in output.strip().split() if aid.strip()]
    if assignment_ids:
        execute(AzCmd("role", "assignment delete").param("--ids", assignment_ids[0]))


def _get_control_plane_task_principal_ids(control_plane: ControlPlane) -> tuple[str, str, str]:
    """Return (resources_task, scaling_task, diagnostic_settings_task) principal IDs for the control plane."""
    if control_plane.type == ControlPlaneType.FunctionApps:
        resource_principal_id = get_function_app_principal_id(control_plane.resource_group, control_plane.sub_id, control_plane.resources_task_name)
        scaling_principal_id = get_function_app_principal_id(control_plane.resource_group, control_plane.sub_id, control_plane.scaling_task_name)
        diagnostic_principal_id = get_function_app_principal_id(control_plane.resource_group, control_plane.sub_id, control_plane.diagnostic_settings_task_name)
        return resource_principal_id, scaling_principal_id, diagnostic_principal_id
    
    if control_plane.type == ControlPlaneType.ContainerAppJobs:
        resource_principal_id = get_container_app_job_principal_id(control_plane.resource_group, control_plane.sub_id, control_plane.resources_task_name)
        scaling_principal_id = get_container_app_job_principal_id(control_plane.resource_group, control_plane.sub_id, control_plane.scaling_task_name)
        diagnostic_principal_id = get_container_app_job_principal_id(control_plane.resource_group, control_plane.sub_id, control_plane.diagnostic_settings_task_name)
        return resource_principal_id, scaling_principal_id, diagnostic_principal_id


def _get_control_plane_task_principal_ids_by_task(control_plane: ControlPlane) -> dict[str, str]:
    """Return the control plane task principal IDs keyed by TaskRoleAssignment.task."""
    return dict(zip(("resources", "scaling", "diagnostic_settings"), _get_control_plane_task_principal_ids(control_plane)))


def ensure_control_plane_rg_not_deleting(
    rg_name: str,
    sub_ids: Iterable[str],
    on_rg_waiting_start: Optional[Callable[[], None]] = None,
) -> None:
    """For each subscription, poll while the control-plane resource group is Deleting until it is gone or no longer Deleting."""
    started_waiting = False
    for sub_id in list(sub_ids):
        logged_waiting_for_delete = False
        while True:
            try:
                output = execute(
                    AzCmd("group", "show")
                    .param("--name", rg_name)
                    .param("--subscription", sub_id)
                    .param("--output", "json")
                )
            except (ResourceGroupNotFoundError, ResourceNotFoundError):
                break

            state = json.loads(output).get("properties", {}).get("provisioningState")
            if state == "Deleting":
                if not started_waiting:
                    if on_rg_waiting_start:
                        on_rg_waiting_start()
                    started_waiting = True
                if not logged_waiting_for_delete:
                    log.info(
                        f"Waiting for resource group {rg_name} in subscription {sub_id} to finish deleting before creating it to avoid race condition..."
                    )
                    logged_waiting_for_delete = True
                time.sleep(RG_DELETING_POLL_INTERVAL)
                continue
            break


def _ensure_resource_group_exists(rg_name: str, sub_id: str, region: str) -> None:
    """Create the resource group in the given subscription if it doesn't already exist."""
    try:
        execute(AzCmd("group", "show").param("--name", rg_name).param("--subscription", sub_id))
        log.info(f"Resource group {rg_name} already exists in subscription: {sub_id}")
    except (ResourceGroupNotFoundError, ResourceNotFoundError):
        log.info(f"Creating resource group {rg_name} in subscription: {sub_id}")
        execute(
            AzCmd("group", "create")
            .param("--name", rg_name)
            .param("--location", region)
            .param("--subscription", sub_id)
            .param("--tags", INTEGRATION_TAG)
        )


def grant_subscriptions_permissions(control_plane: ControlPlane, sub_ids: Iterable[str]):
    """Grant permissions to a set of subscriptions."""

    principal_ids = _get_control_plane_task_principal_ids_by_task(control_plane)

    for sub_id in sub_ids:
        set_subscription(sub_id)
        _ensure_resource_group_exists(control_plane.resource_group, sub_id, control_plane.region)

        log.info(f"Assigning permissions in subscription: {sub_id}")
        for assignment in SUBSCRIPTION_TASK_ROLE_ASSIGNMENTS:
            assign_role(
                task_role_assignment_scope(assignment, sub_id, control_plane.resource_group),
                principal_ids[assignment.task],
                assignment.role_id,
                control_plane.id,
            )

    set_subscription(control_plane.sub_id)
    log.info("Role assignment complete")


def revoke_subscriptions_role_assignments(control_plane: ControlPlane, sub_ids: Iterable[str]) -> None:
    """Revoke the four role assignments per subscription granted by grant_subscriptions_permissions, without
    touching the LFO-created resource group. Used when only the role assignments need to be undone, e.g. rolling
    back a partially-applied permission grant."""
    principal_ids = _get_control_plane_task_principal_ids_by_task(control_plane)

    for sub_id in sub_ids:
        log.info(f"Revoking permissions in subscription: {sub_id}")
        for assignment in SUBSCRIPTION_TASK_ROLE_ASSIGNMENTS:
            remove_role(
                task_role_assignment_scope(assignment, sub_id, control_plane.resource_group),
                principal_ids[assignment.task],
                assignment.role_id,
            )

    log.info("Revoke complete")


def remove_subscription_resources(control_plane: ControlPlane, sub_ids: Iterable[str]) -> None:
    """Revoke permissions and delete the LFO-created resource group for each subscription in sub_ids.
    Mirrors grant_subscriptions_permissions: remove the four role assignments per subscription, then delete the RG."""
    revoke_subscriptions_role_assignments(control_plane, sub_ids)

    for sub_id in sub_ids:
        log.info(f"Deleting resource group {control_plane.resource_group} in subscription: {sub_id}")
        try:
            execute(
                AzCmd("group", "delete")
                .param("--name", control_plane.resource_group)
                .param("--subscription", sub_id)
                .flag("--yes")
                .flag("--no-wait")
            )
            log.info(
                "Resource group deletion was started and will continue in the background in Azure; completion may take some time."
            )
        except ResourceGroupNotFoundError as e:
            log.debug("Resource group already deleted or not found: %s", e)
        except RuntimeError as e:
            if "could not be found" in str(e).lower() or "ResourceGroupNotFound" in str(e):
                log.debug("Resource group already deleted or not found: %s", e)
            else:
                raise

    set_subscription(control_plane.sub_id)
    log.info("Revoke and resource group deletion complete")


def grant_permissions(config: Configuration):
    """Grant permissions for control plane and monitored subscriptions"""
    deployer_principal_id = get_container_app_job_principal_id(config.control_plane.resource_group, config.control_plane.sub_id, config.deployer_job_name)

    deployer_role = None
    if config.control_plane.type == ControlPlaneType.FunctionApps:
        log.info("Assigning Website Contributor role to deployer container app job...")
        deployer_role = WEBSITE_CONTRIBUTOR_ID
    if config.control_plane.type == ControlPlaneType.ContainerAppJobs:
        log.info("Assigning Container Apps Jobs role to deployer container app job...")
        deployer_role = CONTAINER_APPS_JOBS_CONTRIBUTOR
    assign_role(
        config.control_plane_rg_scope,
        deployer_principal_id,
        deployer_role,
        config.control_plane.id,
    )

    grant_subscriptions_permissions(config.control_plane, config.all_subscriptions)
