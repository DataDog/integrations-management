# Unless explicitly stated otherwise all files in this repository are licensed under the Apache-2 License.

# This product includes software developed at Datadog (https://www.datadoghq.com/) Copyright 2025 Datadog, Inc.

"""Storage Monitoring setup for the Azure onboarding page in Storage Management.

Lists the subscription's storage accounts, waits for the ones the user picks in
Datadog, then reports a result for each, so Datadog only registers storage
accounts that were really set up.
"""

import json
import os
import re
import sys
from collections.abc import Mapping, Sequence
from typing import Optional
from urllib.error import HTTPError

from az_shared.auth import set_subscription
from az_shared.errors import AccessError, UserActionRequiredError
from az_shared.script_status import Status, StatusReporter
from azure_integration_quickstart.constants import STORAGE_MONITORING_WORKFLOW_TYPE
from azure_integration_quickstart.quickstart_shared import (
    login,
    setup_cancellation_handlers,
    validate_environment_variables,
)
from azure_integration_quickstart.storage_accounts import (
    EventHub,
    StorageAccount,
    ensure_insights_provider_registered,
    get_app_registration_principal_id,
    list_event_hubs,
    list_storage_accounts,
    set_up_storage_account,
)
from azure_integration_quickstart.user_selections import (
    StorageMonitoringUserSelections,
    receive_storage_monitoring_selections,
)
from azure_integration_quickstart.util import dd_request

SETUP_STEP_ID = "setup"
# How the Azure CLI states an error in its stderr, e.g. "ERROR: (ScopeLocked) The scope ... is locked."
AZURE_CLI_ERROR = re.compile(r"ERROR: \((?P<code>\w+)\) (?P<message>[^\n]+)")
STORAGE_MONITORING_ENVIRONMENT_VARS = ("AZURE_SUBSCRIPTION_ID", "DATADOG_APP_REGISTRATION_CLIENT_ID")


def get_storage_account_step_id(storage_account_name: str) -> str:
    return f"storage_account:{storage_account_name}"


def was_workflow_disconnected(workflow_id: str) -> bool:
    """Once its script disconnects, the Datadog UI drops the workflow and shows a new command."""
    try:
        response, _ = dd_request(
            "GET", f"/api/unstable/integration/azure/workflow/{STORAGE_MONITORING_WORKFLOW_TYPE}/{workflow_id}"
        )
    except HTTPError as e:
        if e.code == 404:
            return False
        raise
    statuses = json.loads(response)["data"]["attributes"]["statuses"]
    return any(status["step"] == "connection" and status["status"] == Status.CANCELLED.value for status in statuses)


def get_selected_storage_accounts(
    selected_names: Sequence[str], storage_accounts: Sequence[StorageAccount]
) -> list[StorageAccount]:
    """The listed storage accounts the user picked."""
    storage_accounts_by_name = {storage_account.name: storage_account for storage_account in storage_accounts}
    if unknown_names := [name for name in selected_names if name not in storage_accounts_by_name]:
        raise RuntimeError(f"Selected storage accounts were not listed by this script: {', '.join(unknown_names)}")
    return [storage_accounts_by_name[name] for name in selected_names]


def get_access_log_event_hubs_by_region(
    selections: StorageMonitoringUserSelections,
    selected_storage_accounts: Sequence[StorageAccount],
    event_hubs: Sequence[EventHub],
) -> dict[str, EventHub]:
    """The listed Event Hub the user picked for each region; empty when access logging is off."""
    if not selections.access_log_event_hubs_by_region:
        return {}
    event_hubs_by_key = {(event_hub.region, event_hub.namespace, event_hub.name): event_hub for event_hub in event_hubs}
    event_hubs_by_region = {}
    for region, (namespace, name) in selections.access_log_event_hubs_by_region.items():
        if (region, namespace, name) not in event_hubs_by_key:
            raise RuntimeError(f"Selected Event Hub {namespace}/{name} in {region} was not listed by this script")
        event_hubs_by_region[region] = event_hubs_by_key[(region, namespace, name)]
    # Azure only sends diagnostic logs to an Event Hub in the storage account's region.
    if regions_without_event_hub := sorted(
        {account.region for account in selected_storage_accounts} - event_hubs_by_region.keys()
    ):
        raise RuntimeError(f"No Event Hub selected for access logs in: {', '.join(regions_without_event_hub)}")
    return event_hubs_by_region


def get_failure_message(error: Exception) -> str:
    """A short reason to show next to the storage account; the shell already has the full error."""
    if isinstance(error, UserActionRequiredError):
        return error.user_action_message
    if azure_cli_error := AZURE_CLI_ERROR.search(str(error)):
        return f"{azure_cli_error['code']}: {azure_cli_error['message']}"
    return str(error)


def set_up_storage_accounts(
    status: StatusReporter,
    subscription_id: str,
    storage_accounts: Sequence[StorageAccount],
    principal_id: str,
    access_log_event_hubs_by_region: Mapping[str, EventHub],
) -> list[str]:
    """Set up each storage account, reporting its result. Returns the names of those that failed."""
    failed_names = []
    for storage_account in storage_accounts:
        step_id = get_storage_account_step_id(storage_account.name)
        print(f"Setting up storage account {storage_account.name}...")
        status.report(step_id, Status.IN_PROGRESS, f"Setting up {storage_account.name}")
        try:
            access_log_event_hub: Optional[EventHub] = access_log_event_hubs_by_region.get(storage_account.region)
            set_up_storage_account(subscription_id, storage_account, principal_id, access_log_event_hub)
        except Exception as e:
            # One storage account failing must not stop the others; Datadog
            # shows each failure next to its storage account.
            message = get_failure_message(e)
            print(f"  Failed: {message}")
            status.report(step_id, Status.FAILED, message)
            failed_names.append(storage_account.name)
        else:
            print("  Done.")
            status.report(step_id, Status.FINISHED, f"Set up {storage_account.name}")
    return failed_names


def main():
    validate_environment_variables()
    if missing := [name for name in STORAGE_MONITORING_ENVIRONMENT_VARS if not os.environ.get(name)]:
        print(f"Missing required environment variables: {', '.join(missing)}")
        print('Use the "copy" button from the onboarding UI to grab the complete command.')
        sys.exit(1)
    workflow_id = os.environ["WORKFLOW_ID"]
    subscription_id = os.environ["AZURE_SUBSCRIPTION_ID"]
    status = StatusReporter(STORAGE_MONITORING_WORKFLOW_TYPE, workflow_id)
    if not status.is_valid_workflow_id(SETUP_STEP_ID) or was_workflow_disconnected(workflow_id):
        print("This command was already used. Reload the Datadog onboarding page and run the new command.")
        sys.exit(1)

    setup_cancellation_handlers(status)
    with status.report_step("login"):
        login()
        set_subscription(subscription_id)

    with status.report_step("app_registration"):
        principal_id = get_app_registration_principal_id(os.environ["DATADOG_APP_REGISTRATION_CLIENT_ID"])

    with status.report_step("storage_accounts", "Listing storage accounts") as step_metadata:
        storage_accounts, unsupported_names = list_storage_accounts(subscription_id)
        try:
            event_hubs = list_event_hubs(subscription_id)
            can_list_event_hubs = True
        except AccessError:
            # Access logs are optional: without access to Event Hubs, the UI offers none.
            event_hubs = []
            can_list_event_hubs = False
        # Both lists go in this step's metadata, so the UI gets them together.
        step_metadata["storage_accounts"] = [
            storage_account.to_datadog_payload() for storage_account in storage_accounts
        ]
        step_metadata["event_hubs"] = [event_hub.to_datadog_payload() for event_hub in event_hubs]
    # Printed after the step: the step's spinner shares the line while it runs.
    if unsupported_names:
        print(f"Skipped storage accounts that don't support Blob Inventory: {', '.join(unsupported_names)}")
    if names_without_policy := [
        account.name for account in storage_accounts if not account.has_existing_inventory_policy
    ]:
        print(f"No blob inventory policy yet (setup creates one): {', '.join(names_without_policy)}")
    if not can_list_event_hubs:
        print("Couldn't list Event Hubs, so access logs can't be turned on from this session.")

    with status.report_step("selections", "Waiting for user selections in the Datadog UI"):
        selections = receive_storage_monitoring_selections(workflow_id)
        selected_storage_accounts = get_selected_storage_accounts(selections.storage_account_names, storage_accounts)
        access_log_event_hubs_by_region = get_access_log_event_hubs_by_region(
            selections, selected_storage_accounts, event_hubs
        )

    with status.report_step(SETUP_STEP_ID):
        if access_log_event_hubs_by_region:
            ensure_insights_provider_registered(subscription_id)
        failed_names = set_up_storage_accounts(
            status, subscription_id, selected_storage_accounts, principal_id, access_log_event_hubs_by_region
        )

    if failed_names:
        print(f"\nSetup failed for: {', '.join(failed_names)}. See the Datadog UI for details.")
        sys.exit(1)
    print("Script succeeded. You may exit this shell.")


if __name__ == "__main__":
    main()
