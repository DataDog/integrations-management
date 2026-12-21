# Unless explicitly stated otherwise all files in this repository are licensed under the Apache-2 License.

# This product includes software developed at Datadog (https://www.datadoghq.com/) Copyright 2026 Datadog, Inc.

"""Configuration read from environment variables."""

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass

from az_shared.errors import InputParamValidationError

GUID_PATTERN = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
# Datadog stores the tenant as entered: a GUID or a custom domain such as contoso.onmicrosoft.com.
TENANT_PATTERN = re.compile(r"^[a-z0-9.-]+$")


@dataclass(frozen=True)
class Config:
    client_id: str
    tenant_id: str
    subscriptions: list[str]
    api_key: str
    app_key: str
    site: str
    workflow_id: str


def parse_subscriptions(value: str) -> list[str]:
    """Split a comma- or whitespace-separated list of subscription IDs, lowercased and deduplicated in order."""
    subscriptions: list[str] = []
    for token in re.split(r"[,\s]+", value.strip()):
        sub_id = token.lower()
        if sub_id and sub_id not in subscriptions:
            subscriptions.append(sub_id)
    return subscriptions


def parse_config(env: Mapping[str, str] = os.environ) -> Config:
    """Read and validate the configuration.

    Raises:
        InputParamValidationError: If a variable is missing or malformed. Lists every problem at once.
    """
    values = {
        name: env.get(name, "").strip()
        for name in ("CLIENT_ID", "TENANT_ID", "SUBSCRIPTIONS", "DD_API_KEY", "DD_APP_KEY", "DD_SITE", "WORKFLOW_ID")
    }
    # An empty subscription list is reported on the Datadog page by the preflight step instead.
    errors = [f"{name} is required" for name, value in values.items() if not value and name != "SUBSCRIPTIONS"]

    client_id = values["CLIENT_ID"].lower()
    if client_id and not GUID_PATTERN.match(client_id):
        errors.append(f"CLIENT_ID is not a valid ID: {values['CLIENT_ID']}")

    tenant_id = values["TENANT_ID"].lower()
    if tenant_id and not TENANT_PATTERN.match(tenant_id):
        errors.append(f"TENANT_ID is not a valid tenant ID or domain: {values['TENANT_ID']}")

    # Tokens that aren't subscription IDs are reported as failed subscriptions rather than failing the whole run.
    subscriptions = parse_subscriptions(values["SUBSCRIPTIONS"])

    if errors:
        raise InputParamValidationError("\n".join(errors))

    return Config(
        client_id=client_id,
        tenant_id=tenant_id,
        subscriptions=subscriptions,
        api_key=values["DD_API_KEY"],
        app_key=values["DD_APP_KEY"],
        site=values["DD_SITE"],
        workflow_id=values["WORKFLOW_ID"],
    )
