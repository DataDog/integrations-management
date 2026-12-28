# Unless explicitly stated otherwise all files in this repository are licensed under the Apache-2 License.
# This product includes software developed at Datadog (https://www.datadoghq.com/) Copyright 2025 Datadog, Inc.

"""Secret Manager utilities for storing the Datadog API key."""

from typing import Optional

from gcp_shared.gcloud import INTEGRATION_LABEL, GcloudCmd, try_gcloud
from .errors import SecretManagerError
from .reporter import Reporter, AgentlessStep


API_KEY_SECRET_NAME = "datadog-agentless-scanner-api-key"


def get_secret_id(project: str) -> str:
    """Get the full secret ID for a project."""
    return f"projects/{project}/secrets/{API_KEY_SECRET_NAME}"


def is_secret_existing(project: str) -> bool:
    """Check if the API key secret exists in the project."""
    result = try_gcloud(
        GcloudCmd("secrets", "describe")
        .arg(API_KEY_SECRET_NAME)
        .param("--project", project)
    )
    return result.success


def get_secret_value(project: str) -> Optional[str]:
    """Get the latest version of the secret value.

    Returns:
        The secret value, or None if the secret doesn't exist or has no versions.
    """
    import base64

    result = try_gcloud(
        GcloudCmd("secrets versions", "access")
        .arg("latest")
        .param("--secret", API_KEY_SECRET_NAME)
        .param("--project", project)
    )

    if not result.success:
        return None

    # JSON format returns {"payload": {"data": "BASE64_ENCODED_VALUE"}}
    try:
        payload_data = result.data.get("payload", {}).get("data")
        if payload_data:
            return base64.b64decode(payload_data).decode("utf-8")
    except (AttributeError, KeyError, ValueError):
        pass

    return None


def create_secret(project: str, api_key: str) -> None:
    """Create a new secret with the API key.

    Raises:
        SecretManagerError: If secret creation fails.
    """
    result = try_gcloud(
        GcloudCmd("secrets", "create")
        .arg(API_KEY_SECRET_NAME)
        .param("--project", project)
        .param("--labels", INTEGRATION_LABEL)
        .flag("--replication-policy=automatic")
    )

    if not result.success:
        raise SecretManagerError(
            f"Failed to create secret: {API_KEY_SECRET_NAME}",
            result.error,
        )

    add_secret_version(project, api_key)


def add_secret_version(project: str, api_key: str) -> None:
    """Add a new version to the secret with the API key value.

    Raises:
        SecretManagerError: If adding the version fails.
    """
    result = try_gcloud(
        GcloudCmd("secrets versions", "add")
        .arg(API_KEY_SECRET_NAME)
        .param("--project", project)
        .flag("--data-file=-"),
        input_data=api_key,
    )

    if not result.success:
        raise SecretManagerError(
            f"Failed to add secret version to: {API_KEY_SECRET_NAME}",
            result.error,
        )


def ensure_api_key_secret(
    reporter: Reporter,
    project: str,
    api_key: str,
) -> str:
    """Create or update the API key secret in Secret Manager.

    If the secret doesn't exist, creates it.
    If the secret exists with a different value, adds a new version.
    If the secret exists with the same value, does nothing.

    Args:
        reporter: Reporter for progress output.
        project: GCP project ID.
        api_key: Datadog API key to store.

    Returns:
        Full secret ID in format: projects/{project}/secrets/{secret_name}

    Raises:
        SecretManagerError: If secret operations fail.
    """
    reporter.start_step("Storing API key in Secret Manager", AgentlessStep.STORE_API_KEY)
    secret_id = get_secret_id(project)

    if not is_secret_existing(project):
        # Secret doesn't exist - create it
        reporter.info(f"Creating secret in project {project}...")
        create_secret(project, api_key)
        reporter.success(f"API key stored: {secret_id}")
    else:
        # Secret exists - check if value matches
        current_value = get_secret_value(project)

        if current_value == api_key:
            reporter.success(f"API key secret exists (unchanged): {secret_id}")
        else:
            # Value is different - add new version
            reporter.info(f"Updating secret in project {project}...")
            add_secret_version(project, api_key)
            reporter.success(f"API key secret updated: {secret_id}")

    reporter.finish_step()
    return secret_id

