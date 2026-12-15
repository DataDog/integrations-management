# Unless explicitly stated otherwise all files in this repository are licensed under the Apache-2 License.

# This product includes software developed at Datadog (https://www.datadoghq.com/) Copyright 2025 Datadog, Inc.

import json
from dataclasses import asdict
from typing import Any, Iterator, Optional

from gcp_shared.gcloud import GcloudCmd, gcloud, try_gcloud
from gcp_shared.models import ConfigurationScope, Folder, Project
from gcp_shared.reporter import StepStatusReporter
from gcp_shared.requests import dd_request
from gcp_shared.dataflow_configuration import (
    create_topics_with_subscription,
    create_dataflow_staging_bucket,
    create_secret_manager_entry,
    create_log_sinks,
    assign_required_dataflow_roles,
    create_dataflow_job,
)

from gcp_shared.dataflow_models import DataflowConfiguration, ExclusionFilter
from .models import (
    IntegrationConfiguration,
    ProductRequirements,
    LogsForwardingConfiguration,
)

REQUIRED_APIS: list[str] = [
    "cloudasset.googleapis.com",
    "compute.googleapis.com",
    "monitoring.googleapis.com",
    "cloudresourcemanager.googleapis.com",
]

# Reasons GCP returns when an API that needs billing (compute) is enabled on a
# project without an open billing account, mapped to why the project is skipped.
BILLING_DISABLED_REASONS: dict[str, str] = {
    "UREQ_PROJECT_BILLING_NOT_FOUND": "it has no billing account",
    "UREQ_PROJECT_BILLING_NOT_OPEN": "its billing account is not open",
}


class ApiEnablementError(RuntimeError):
    """The required APIs could not be enabled on a project, for a reason other than billing."""

    def __init__(self, cmd: GcloudCmd, error: str):
        super().__init__(f"could not execute gcloud command '{cmd}': {error}")
        lines = error.strip().splitlines()
        self.summary = lines[0] if lines else "unknown error"


REQUIRED_ROLES: list[str] = [
    "roles/cloudasset.viewer",
    "roles/browser",
    "roles/compute.viewer",
    "roles/monitoring.viewer",
    "roles/serviceusage.serviceUsageConsumer",
]

# Per https://docs.google.com/document/d/1HvxTa20Z1psOoDnrKRnJHEqum_lbJYcCcjOxUzmxGHE/edit?pli=1&tab=t.8yt0vdl0pdr9#heading=h.fei8q0l8pfs1
# it was decided that a custom role would be used for org folder resource collection 
CUSTOM_ORG_ROLE_ID = "datadogOrgFolderResourceCollectionRole"
CUSTOM_ORG_ROLE_PERMISSIONS: list[str] = [
    "cloudasset.assets.analyzeIamPolicy",
    "cloudasset.assets.analyzeMove",
    "cloudasset.assets.analyzeOrgPolicy",
    "cloudasset.assets.exportAccessPolicy",
    "cloudasset.assets.exportIamPolicy",
    "cloudasset.assets.exportOSInventories",
    "cloudasset.assets.exportOrgPolicy",
    "cloudasset.assets.exportResource",
    "cloudasset.assets.listAccessPolicy",
    "cloudasset.assets.listIamPolicy",
    "cloudasset.assets.listOSInventories",
    "cloudasset.assets.listOrgPolicy",
    "cloudasset.assets.listResource",
    "cloudasset.assets.queryAccessPolicy",
    "cloudasset.assets.queryIamPolicy",
    "cloudasset.assets.queryOSInventories",
    "cloudasset.assets.queryResource",
    "cloudasset.assets.searchAllIamPolicies",
    "cloudasset.assets.searchAllResources",
    "cloudasset.assets.searchEnrichmentResourceOwners",
    "iam.roles.get",
    "recommender.cloudAssetInsights.get",
    "recommender.cloudAssetInsights.list",
    "recommender.locations.get",
    "recommender.locations.list",
    "serviceusage.services.use",
]

def assign_organization_permissions(
        step_reporter:StepStatusReporter, service_account_email: str, project_id:str
) -> None:
    """Assign a custom role for org folder resource collection"""

    step_reporter.report(message=f"Assigning custom role for org folder resource collection for organization that houses project '{project_id}'")

    # first find the organization from the project id the service account lives in 
    ancestors = gcloud(
        GcloudCmd("projects", "get-ancestors").arg(project_id),
        "id",
        "type",
    )

    org_id = None
    for ancestor in ancestors:
        if ancestor.get("type") == "organization":
            org_id = ancestor.get("id")
            break

    if not org_id:
        raise RuntimeError(
            f"could not determine organization_id for project '{project_id}'"
        )

    # if the custom role already exists - replace/update the perms, else create the role
    existing_role_search = gcloud(
        GcloudCmd("iam roles", "list")
        .param("--organization", org_id)
        .param_equals("--filter", f"name='organizations/{org_id}/roles/{CUSTOM_ORG_ROLE_ID}'"),
        "name",
    )
    if existing_role_search and len(existing_role_search) > 0:
        step_reporter.report(
            message=f"Found existing custom role '{CUSTOM_ORG_ROLE_ID}', updating permissions"
        )
        gcloud(
            GcloudCmd("iam roles", "update")
            .arg(CUSTOM_ORG_ROLE_ID)
            .param("--organization", org_id)
            .param("--permissions", ",".join(CUSTOM_ORG_ROLE_PERMISSIONS))
            .flag("--quiet")
        )
    else: 
        step_reporter.report(
            message=f"Creating custom role [{CUSTOM_ORG_ROLE_ID}] on organization '{org_id}'"
        )

        gcloud(
            GcloudCmd("iam roles", "create")
            .arg(CUSTOM_ORG_ROLE_ID)
            .param("--organization", org_id)
            .param("--title", "Datadog Org Folder Resource Collection Role")
            .param(
                "--description",
                "Grants Datadog necessary permissions to collect org/folder resources via Cloud Asset Inventory",
            )
            .param("--permissions", ",".join(CUSTOM_ORG_ROLE_PERMISSIONS))
            .param("--stage", "GA")
            .flag("--quiet")
        )

    step_reporter.report(
        message=f"Assigning custom role [{CUSTOM_ORG_ROLE_ID}] to service account '{service_account_email}' on organization '{org_id}'"
    )

    gcloud(
        GcloudCmd("organizations", "add-iam-policy-binding")
        .arg(org_id)
        .param("--member", f"serviceAccount:{service_account_email}")
        .param("--role", f"organizations/{org_id}/roles/{CUSTOM_ORG_ROLE_ID}")
        .param("--condition", "None")
        .flag("--quiet")
    )
    

def assign_delegate_permissions(
    step_reporter: StepStatusReporter, service_account_email: str, project_id: str
) -> None:
    """Assign the roles/iam.serviceAccountTokenCreator role to the Datadog Principal on the specified service account."""

    step_reporter.report(
        message=f"Fetching Datadog STS delegate for service account '{service_account_email}'..."
    )

    response, status = dd_request("GET", "/api/v2/integration/gcp/sts_delegate")
    if status != 200 or not response:
        raise RuntimeError("failed to get sts delegate")

    json_response = json.loads(response)
    datadog_principal = json_response["data"]["id"]

    step_reporter.report(
        message=f"Assigning role [roles/iam.serviceAccountTokenCreator] to principal '{datadog_principal}' on service account '{service_account_email}'"
    )

    gcloud(
        GcloudCmd("iam service-accounts", "add-iam-policy-binding")
        .arg(service_account_email)
        .param("--member", f"serviceAccount:{datadog_principal}")
        .param("--role", "roles/iam.serviceAccountTokenCreator")
        .param("--condition", "None")
        .param("--project", project_id)
        .flag("--quiet")
    )


def create_logs_forwarding_integration(
    step_reporter: StepStatusReporter,
    service_account_email: str,
    logs_forwarding_configuration: LogsForwardingConfiguration,
    default_project_id: str,
    configuration_scope: ConfigurationScope,
):
    """Create the logs forwarding integration in Datadog during main onboarding using the new service account."""
    create_topics_with_subscription(
        step_reporter, default_project_id, service_account_email
    )
    create_dataflow_staging_bucket(
        step_reporter,
        default_project_id,
        service_account_email,
        logs_forwarding_configuration.region,
    )
    create_secret_manager_entry(
        step_reporter, default_project_id, service_account_email
    )
    create_log_sinks(
        step_reporter,
        default_project_id,
        configuration_scope,
        logs_forwarding_configuration.inclusion_filter,
        exclusion_filters=[
            ExclusionFilter(**exclusion)
            for exclusion in logs_forwarding_configuration.exclusion_filters
        ],
    )

    assign_required_dataflow_roles(
        step_reporter, service_account_email, default_project_id
    )
    create_dataflow_job(
        step_reporter,
        default_project_id,
        service_account_email,
        logs_forwarding_configuration.region,
        DataflowConfiguration(**logs_forwarding_configuration.dataflow_configuration),
    )


def create_integration_with_permissions(
    step_reporter: StepStatusReporter,
    service_account_email: str,
    integration_configuration: IntegrationConfiguration,
    configuration_scope: ConfigurationScope,
    product_requirements: Optional[ProductRequirements] = None,
) -> list[str]:
    """Create the GCP integration in Datadog with the specified permissions.

    Return the IDs of the projects that were set up (APIs enabled), in the order they were processed.
    Projects skipped for billing or failed API enablement are left out.
    """

    required_services = REQUIRED_APIS.copy()
    if product_requirements:
        required_services.extend(
            [
                api
                for api in product_requirements.required_apis
                if api not in REQUIRED_APIS
            ]
        )

    required_roles = REQUIRED_ROLES.copy()
    if product_requirements:
        required_roles.extend(
            [
                role
                for role in product_requirements.required_roles
                if role not in REQUIRED_ROLES
            ]
        )

    skipped_project_ids: list[str] = []
    failed_project_ids: list[str] = []
    configured_project_ids: list[str] = []
    configured_project_count = 0

    for folder in configuration_scope.folders:
        for project in descendant_projects(folder):
            # A skipped project still inherits the folder's role bindings below, so it is still discovered.
            # One failing project deep in a folder tree shouldn't stop the setup for the rest of it.
            try:
                if enable_required_apis(step_reporter, project, required_services):
                    configured_project_ids.append(project.id)
                else:
                    skipped_project_ids.append(project.id)
            except ApiEnablementError as e:
                step_reporter.report(
                    message=f"Skipping project '{project.name}': could not enable the required APIs: {e.summary}"
                )
                failed_project_ids.append(project.id)

        for role in required_roles:
            step_reporter.report(
                message=f"Assigning role [{role}] to service account '{service_account_email}' in folder '{folder.name}'"
            )

            gcloud(
                GcloudCmd("resource-manager folders", "add-iam-policy-binding")
                .arg(folder.id)
                .param("--member", f"serviceAccount:{service_account_email}")
                .param("--role", role)
                .param("--condition", "None")
                .flag("--quiet")
            )

    for project in configuration_scope.projects:
        if not enable_required_apis(step_reporter, project, required_services):
            skipped_project_ids.append(project.id)
            continue

        configured_project_count += 1
        configured_project_ids.append(project.id)
        for role in required_roles:
            step_reporter.report(
                message=f"Assigning role [{role}] to service account '{service_account_email}' in project '{project.name}'"
            )

            gcloud(
                GcloudCmd("projects", "add-iam-policy-binding")
                .arg(project.id)
                .param("--member", f"serviceAccount:{service_account_email}")
                .param("--role", role)
                .param("--condition", "None")
                .flag("--quiet")
            )

    if skipped_project_ids:
        report_skipped_projects(step_reporter, skipped_project_ids)
    if failed_project_ids:
        report_failed_projects(step_reporter, failed_project_ids)

    if (
        configuration_scope.projects
        and not configuration_scope.folders
        and configured_project_count == 0
    ):
        raise RuntimeError(
            "none of the selected projects has an open billing account, so there is nothing to monitor"
        )

    step_reporter.report(message="Creating GCP integration in Datadog...")

    response, status = dd_request(
        "POST",
        "/api/v2/integration/gcp/accounts?source=script",
        {
            "data": {
                "type": "gcp_service_account",
                "attributes": {
                    "client_email": service_account_email,
                    "is_per_project_quota_enabled": True,
                    **asdict(integration_configuration),
                },
            }
        },
    )

    data = json.loads(response)
    if status >= 400:
        errors = data.get("errors", [])
        if len(errors) > 0:
            error_message = ", ".join(map(lambda e: e.get("detail", ""), errors))
            raise RuntimeError(error_message)

        raise RuntimeError(f"failed to create service account: {response}")

    step_reporter.report(
        metadata={"created_service_account_id": data.get("data", {}).get("id")}
    )

    return list(dict.fromkeys(configured_project_ids))


def project_config_attributes(
    integration_configuration: IntegrationConfiguration,
) -> dict[str, Any]:
    """Map the integration configuration onto the per-project config attributes the Datadog API takes."""
    return {
        "automute": integration_configuration.automute,
        "resource_collection_enabled": integration_configuration.resource_collection_enabled,
        "is_global_location_enabled": integration_configuration.is_global_location_enabled,
        "account_tags": integration_configuration.account_tags,
        "region_filter_configs": integration_configuration.region_filter_configs,
        "metric_namespace_configs": integration_configuration.metric_namespace_configs,
        "monitored_resource_configs": integration_configuration.monitored_resource_configs,
    }


def create_project_configs(
    step_reporter: StepStatusReporter,
    integration_configuration: IntegrationConfiguration,
    project_ids: list[str],
) -> None:
    """Create a Datadog project config for each project, using the integration configuration's settings.

    A project that already has a config (409) is left as it is. A failure on one project does not stop the
    others, since the integration already exists at this point; failures are reported once at the end.
    """
    attributes = project_config_attributes(integration_configuration)
    created_project_ids: list[str] = []
    existing_project_ids: list[str] = []
    failed_project_ids: list[str] = []

    for project_id in project_ids:
        step_reporter.report(
            message=f"Creating Datadog project config for project '{project_id}'"
        )
        try:
            response, status = dd_request(
                "POST",
                "/api/v2/integration/gcp/projects",
                {
                    "data": {
                        "type": "gcp_project_config",
                        "attributes": {"project_id": project_id, **attributes},
                    }
                },
            )
        except RuntimeError as e:
            step_reporter.report(
                message=f"Failed to create project config for project '{project_id}': {e}"
            )
            failed_project_ids.append(project_id)
            continue

        if status == 409:
            step_reporter.report(
                message=f"Project '{project_id}' already has a Datadog project config, leaving it as is"
            )
            existing_project_ids.append(project_id)
        elif status >= 400:
            step_reporter.report(
                message=f"Failed to create project config for project '{project_id}': {error_detail(response)}"
            )
            failed_project_ids.append(project_id)
        else:
            created_project_ids.append(project_id)

    step_reporter.report(
        message=(
            f"Created {len(created_project_ids)} project config(s), "
            f"{len(existing_project_ids)} already existed, {len(failed_project_ids)} failed"
        ),
        metadata={
            "created_project_config_project_ids": created_project_ids,
            "existing_project_config_project_ids": existing_project_ids,
            "failed_project_config_project_ids": failed_project_ids,
        },
    )


def error_detail(response: str) -> str:
    """Pull the error details out of a Datadog API error response, falling back to the raw body."""
    try:
        errors = json.loads(response).get("errors", [])
    except (ValueError, AttributeError):
        return response
    details = [e.get("detail", "") if isinstance(e, dict) else str(e) for e in errors]
    return ", ".join(d for d in details if d) or response


def descendant_projects(folder: Folder) -> Iterator[Project]:
    """Yield every project under a folder, including those in its subfolders."""
    for child in folder.child_scopes:
        if isinstance(child, Folder):
            yield from descendant_projects(child)
        else:
            yield child


def enable_required_apis(
    step_reporter: StepStatusReporter, project: Project, required_services: list[str]
) -> bool:
    """Enable the required APIs on a project.

    Return False when the project has no open billing account, so the caller can skip it.
    Raise ApiEnablementError on any other failure.
    """
    step_reporter.report(
        message=f"Enabling required APIs [{', '.join(required_services)}] for project '{project.name}'"
    )

    enable_api_cmd = GcloudCmd("services", "enable")
    for service in required_services:
        enable_api_cmd.arg(service)
    enable_api_cmd.param("--project", project.id).flag("--quiet")

    result = try_gcloud(enable_api_cmd)
    if result.success:
        return True
    for reason, explanation in BILLING_DISABLED_REASONS.items():
        if reason in result.error:
            step_reporter.report(
                message=f"Skipping project '{project.name}': {explanation}, so the required APIs cannot be enabled"
            )
            return False
    raise ApiEnablementError(enable_api_cmd, result.error)


def report_skipped_projects(
    step_reporter: StepStatusReporter, skipped_project_ids: list[str]
) -> None:
    """Report the projects skipped for having no open billing account, once for the whole run."""
    step_reporter.report(
        message=f"Skipped {len(skipped_project_ids)} project(s) without an open billing account",
        metadata={"skipped_unbilled_projects": skipped_project_ids},
    )


def report_failed_projects(
    step_reporter: StepStatusReporter, failed_project_ids: list[str]
) -> None:
    """Report the folder projects skipped because their APIs could not be enabled, once for the whole run."""
    step_reporter.report(
        message=f"Skipped {len(failed_project_ids)} project(s) whose required APIs could not be enabled",
        metadata={"skipped_failed_projects": failed_project_ids},
    )
