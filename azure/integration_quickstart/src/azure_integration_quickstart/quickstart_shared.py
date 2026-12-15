# Unless explicitly stated otherwise all files in this repository are licensed under the Apache-2 License.

# This product includes software developed at Datadog (https://www.datadoghq.com/) Copyright 2025 Datadog, Inc.

"""Shared functions and constants used by the main and log forwarding quickstart scripts."""

import json
import os
import signal
import sys
import threading
from collections.abc import Sequence, Set
from typing import Optional, TypedDict

if sys.version_info >= (3, 11):
    from typing import NotRequired
else:
    from typing_extensions import NotRequired

from az_shared.auth import check_login
from az_shared.errors import AzCliNotAuthenticatedError, AzCliNotInstalledError, InputParamValidationError
from azure_integration_quickstart.scopes import Scope
from az_shared.script_status import Status, StatusReporter
from azure_logging_install.configuration import Configuration, ControlPlane, generate_control_plane_id
from azure_logging_install.existing_lfo import check_existing_lfo
from azure_logging_install.main import install_log_forwarder
from azure_logging_install.role_setup import ensure_control_plane_rg_not_deleting

# Required environment variables for both quickstart variants
REQUIRED_ENVIRONMENT_VARS = {"DD_API_KEY", "DD_APP_KEY", "DD_SITE", "WORKFLOW_ID"}

UNKNOWN_SUB_NAME_MESSAGE = "Unknown (insufficient Azure permission)"


class ResourceProviderSelection(TypedDict):
    """The resource providers selected in the quickstart UI. Logs are forwarded for a resource provider when
    `logsEnabledDefault` is true, unless it is one of `resourceProviderExceptions`, and the other way around."""

    logsEnabledDefault: bool
    resourceProviderExceptions: list[str]


class LogForwarderPayload(TypedDict):
    """Log Forwarder format expected by quickstart UI"""

    resourceGroupName: str
    controlPlaneSubscriptionId: str
    controlPlaneSubscriptionName: str
    controlPlaneRegion: str
    tagFilters: str
    resourceProviderSelection: ResourceProviderSelection
    piiFilters: str
    monitoredSubscriptions: NotRequired[list[dict[str, str]]]


def validate_environment_variables() -> None:
    """Validate that all required environment variables are set."""
    if missing_environment_vars := {var for var in REQUIRED_ENVIRONMENT_VARS if not os.environ.get(var)}:
        print(f"Missing required environment variables: {', '.join(missing_environment_vars)}")
        print('Use the "copy" button from the quickstart UI to grab the complete command.')
        if missing_environment_vars == {"DD_API_KEY", "DD_APP_KEY"}:
            print("\nNOTE: Manually selecting and copying the command won't include the masked keys.")
        sys.exit(1)


def setup_cancellation_handlers(status: StatusReporter) -> None:
    """Set up handler for manual script disconnection and 30-minute timeout."""

    def interrupt_handler(*_args):
        status.report("connection", Status.CANCELLED, "disconnected by user")
        exit(1)

    def time_out():
        status.report("connection", Status.CANCELLED, "session expired")
        print(
            "\nSession expired. If you still wish to create a new Datadog configuration, "
            "please reload the onboarding page in Datadog and reconnect using the provided command."
        )
        os._exit(1)

    signal.signal(signal.SIGINT, interrupt_handler)

    timer = threading.Timer(30 * 60, time_out)
    timer.daemon = True
    timer.start()


def login() -> None:
    """Perform the Azure CLI login with error handling."""
    try:
        check_login()
    except AzCliNotInstalledError:
        print("You must install and log in to Azure CLI to run this script.")
        raise
    except AzCliNotAuthenticatedError:
        print("You must be logged in to Azure CLI to run this script. Run `az login` and try again.")
        raise
    else:
        print("Connected! Leave this shell running and go back to the Datadog UI to continue.")


def build_log_forwarder_payload(config: Configuration, include_monitored_scopes: bool, sub_id_to_name: dict[str, str]) -> LogForwarderPayload:
    payload = LogForwarderPayload(
        resourceGroupName=config.control_plane.resource_group,
        controlPlaneSubscriptionId=config.control_plane.sub_id,
        controlPlaneSubscriptionName=sub_id_to_name.get(config.control_plane.sub_id, UNKNOWN_SUB_NAME_MESSAGE),
        controlPlaneRegion=config.control_plane.region,
        tagFilters=config.resource_tag_filters,
        resourceProviderSelection=resource_provider_configs_to_selection(config.resource_provider_configs),
        piiFilters=config.pii_scrubber_rules,
    )
    if include_monitored_scopes:
        payload["monitoredSubscriptions"] = [
            {"id": sub_id, "name": sub_id_to_name.get(sub_id, UNKNOWN_SUB_NAME_MESSAGE)} for sub_id in config.monitored_subscriptions
        ]
    return payload


def report_existing_log_forwarders(
    subscriptions: Sequence[Scope], step_metadata: dict, include_monitored_scopes: bool
) -> Optional[Configuration]:
    """Send Datadog any existing Log Forwarders in the tenant. Returns existing LFO metadata when exactly one is found, else None.
    When include_monitored_scopes is True, each payload includes monitoredSubscriptions."""
    sub_id_to_name = {s.id: s.name for s in subscriptions}
    forwarders: list[Configuration] = check_existing_lfo(set(sub_id_to_name.keys()))
    step_metadata["log_forwarders"] = [
        build_log_forwarder_payload(forwarder, include_monitored_scopes, sub_id_to_name) for forwarder in forwarders
    ]
    if len(forwarders) != 1:
        return None
    return forwarders[0]


def wait_for_rg_delete_if_needed(rg_name: str, subs_to_check: set[str], status: StatusReporter) -> None:
    if not subs_to_check:
        return
    rg_wait_started = False

    def on_rg_waiting_start():
        nonlocal rg_wait_started
        status.report(
            "wait_for_rg_delete",
            Status.IN_PROGRESS,
            "Waiting for existing resource group deletion to complete before recreating it.",
        )
        rg_wait_started = True

    ensure_control_plane_rg_not_deleting(rg_name, subs_to_check, on_rg_waiting_start)
    if rg_wait_started:
        status.report("wait_for_rg_delete", Status.FINISHED, "Resource group deletion complete.")


def resource_provider_selection_to_configs(selection: Optional[dict]) -> str:
    """Convert the quickstart UI's resource provider selection into the log forwarder's RESOURCE_PROVIDER_CONFIGS setting.
    Without a selection, or with every resource provider enabled, the setting is left empty, which the log forwarder
    treats as all resource providers enabled. That keeps an unchanged selection from updating an existing log forwarder."""
    if not selection:
        return ""
    logs_enabled_default = selection.get("logsEnabledDefault", True)
    exceptions = selection.get("resourceProviderExceptions", [])
    if (
        not isinstance(logs_enabled_default, bool)
        or not isinstance(exceptions, list)
        or not all(isinstance(namespace, str) for namespace in exceptions)
    ):
        raise InputParamValidationError(f"Invalid resource provider selection: {selection}")
    # resource provider namespaces are case-insensitive, so drop duplicates and sort for a stable setting
    namespaces = {namespace.strip().casefold(): namespace.strip() for namespace in exceptions if namespace.strip()}
    if logs_enabled_default and not namespaces:
        return ""
    return json.dumps(
        {
            "logs_enabled_default": logs_enabled_default,
            "providers": [
                {"namespace": namespace, "logs_enabled": not logs_enabled_default}
                for namespace in sorted(namespaces.values(), key=str.casefold)
            ],
        },
        separators=(",", ":"),
        sort_keys=True,
    )


def resource_provider_configs_to_selection(resource_provider_configs: str) -> ResourceProviderSelection:
    """Convert the log forwarder's RESOURCE_PROVIDER_CONFIGS setting into the quickstart UI's resource provider selection,
    resolving overrides like the log forwarder does: the last override for a resource provider wins.
    An empty or invalid setting is reported as all resource providers enabled."""
    try:
        configs = json.loads(resource_provider_configs) if resource_provider_configs else {}
    except json.JSONDecodeError:
        configs = {}
    if not isinstance(configs, dict):
        configs = {}
    logs_enabled_default = configs.get("logs_enabled_default", True)
    if not isinstance(logs_enabled_default, bool):
        logs_enabled_default = True
    overrides: dict[str, tuple[str, bool]] = {}
    providers = configs.get("providers")
    for provider in providers if isinstance(providers, list) else []:
        if isinstance(provider, dict) and isinstance(provider.get("namespace"), str) and isinstance(provider.get("logs_enabled"), bool):
            namespace = provider["namespace"].strip()
            overrides[namespace.casefold()] = (namespace, provider["logs_enabled"])
    return ResourceProviderSelection(
        logsEnabledDefault=logs_enabled_default,
        resourceProviderExceptions=sorted(
            (namespace for namespace, logs_enabled in overrides.values() if logs_enabled != logs_enabled_default),
            key=str.casefold,
        ),
    )


def upsert_log_forwarder(config: dict, subscriptions: Set[str]):
    install_log_forwarder(
        Configuration(
            control_plane=ControlPlane(
                id=generate_control_plane_id(config["controlPlaneSubscriptionId"], config["resourceGroupName"], config["controlPlaneRegion"]),
                sub_id=config["controlPlaneSubscriptionId"],
                resource_group=config["resourceGroupName"],
                region=config["controlPlaneRegion"],
            ),
            monitored_subs=",".join(subscriptions),
            datadog_api_key=os.environ["DD_API_KEY"],
            datadog_site=os.environ["DD_SITE"],
            resource_tag_filters=config.get("tagFilters", ""),
            resource_provider_configs=resource_provider_selection_to_configs(config.get("resourceProviderSelection")),
            pii_scrubber_rules=config.get("piiFilters", ""),
        )
    )
