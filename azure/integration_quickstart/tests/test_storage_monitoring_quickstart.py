# Unless explicitly stated otherwise all files in this repository are licensed under the Apache-2 License.

# This product includes software developed at Datadog (https://www.datadoghq.com/) Copyright 2025 Datadog, Inc.

import json
from dataclasses import replace
from email.message import Message
from unittest import TestCase
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError

from az_shared.errors import AccessError, RefreshTokenError
from az_shared.script_status import Status
from azure_integration_quickstart.storage_accounts import EventHub, StorageAccount
from azure_integration_quickstart.storage_monitoring_quickstart import (
    get_access_log_event_hubs_by_region,
    get_selected_storage_accounts,
    set_up_storage_accounts,
    was_workflow_disconnected,
)
from azure_integration_quickstart.user_selections import StorageMonitoringUserSelections

MODULE = "azure_integration_quickstart.storage_monitoring_quickstart"

ACCOUNT_A = StorageAccount(
    name="accounta",
    resource_group="rg",
    region="eastus",
    resource_id="account-a-id",
    is_hns_enabled=False,
    is_last_access_tracking_enabled=True,
    has_existing_inventory_policy=False,
)
ACCOUNT_B = replace(ACCOUNT_A, name="accountb", resource_id="account-b-id")


class TestGetSelectedStorageAccounts(TestCase):
    def test_returns_the_selected_listed_accounts(self):
        self.assertEqual(get_selected_storage_accounts(["accountb"], [ACCOUNT_A, ACCOUNT_B]), [ACCOUNT_B])

    def test_rejects_accounts_the_script_did_not_list(self):
        with self.assertRaises(RuntimeError):
            get_selected_storage_accounts(["unknown"], [ACCOUNT_A])


class TestSetUpStorageAccounts(TestCase):
    def test_reports_each_account_and_keeps_going_after_a_failure(self):
        status = MagicMock()

        def fake_set_up(_subscription_id, storage_account, _principal_id, _access_log_event_hub):
            if storage_account.name == "accounta":
                raise AccessError("no access")
            return None

        with patch(
            "azure_integration_quickstart.storage_monitoring_quickstart.set_up_storage_account", side_effect=fake_set_up
        ):
            failed_names, _ = set_up_storage_accounts(
                status, "subscription-id", [ACCOUNT_A, ACCOUNT_B], "principal-id", {}
            )

        self.assertEqual(failed_names, ["accounta"])
        reported = [(c.args[0], c.args[1]) for c in status.report.call_args_list]
        self.assertEqual(
            reported,
            [
                ("storage_account:accounta", Status.IN_PROGRESS),
                ("storage_account:accounta", Status.FAILED),
                ("storage_account:accountb", Status.IN_PROGRESS),
                ("storage_account:accountb", Status.FINISHED),
            ],
        )
        # The page shows the action the user can take, not the raw error.
        self.assertIn("necessary Azure permissions", status.report.call_args_list[1].args[2])

    def test_an_error_that_stops_every_account_ends_the_run(self):
        status = MagicMock()
        with patch(f"{MODULE}.set_up_storage_account", side_effect=RefreshTokenError("AADSTS700082")):
            with self.assertRaises(RefreshTokenError):
                set_up_storage_accounts(status, "subscription-id", [ACCOUNT_A, ACCOUNT_B], "principal-id", {})
        # Not reported as a handled per-account failure: the setup step reports it.
        self.assertNotIn(Status.FAILED, [c.args[1] for c in status.report.call_args_list])

    def test_returns_the_warnings_of_finished_accounts(self):
        status = MagicMock()
        with patch(f"{MODULE}.set_up_storage_account", side_effect=["Access logs already go to an Event Hub", None]):
            _, warnings = set_up_storage_accounts(status, "subscription-id", [ACCOUNT_A, ACCOUNT_B], "principal-id", {})
        self.assertEqual(warnings, [{"name": "accounta", "warning": "Access logs already go to an Event Hub"}])
        self.assertEqual(status.report.call_args_list[1].args[1], Status.FINISHED)

    def test_without_access_logs_every_account_is_set_up_with_the_reason(self):
        status = MagicMock()
        with patch(f"{MODULE}.set_up_storage_account", return_value=None) as set_up:
            _, warnings = set_up_storage_accounts(
                status, "subscription-id", [ACCOUNT_A], "principal-id", {}, "Access logs weren't turned on: denied"
            )
        self.assertIsNone(set_up.call_args.args[3])
        self.assertEqual(warnings, [{"name": "accounta", "warning": "Access logs weren't turned on: denied"}])


EAST_US_EVENT_HUB = EventHub(name="hub", namespace="ns", region="eastus", authorization_rule_id="rule-id")


class TestGetAccessLogEventHubsByRegion(TestCase):
    def selections(self, access_log_event_hubs_by_region: dict) -> StorageMonitoringUserSelections:
        return StorageMonitoringUserSelections(["accounta"], access_log_event_hubs_by_region)

    def test_empty_when_access_logging_is_off(self):
        self.assertEqual(get_access_log_event_hubs_by_region(self.selections({}), [ACCOUNT_A], []), {})

    def test_returns_the_listed_event_hub_for_each_region(self):
        self.assertEqual(
            get_access_log_event_hubs_by_region(
                self.selections({"eastus": ("ns", "hub")}), [ACCOUNT_A], [EAST_US_EVENT_HUB]
            ),
            {"eastus": EAST_US_EVENT_HUB},
        )

    def test_rejects_an_event_hub_the_script_did_not_list(self):
        with self.assertRaises(RuntimeError):
            get_access_log_event_hubs_by_region(
                self.selections({"eastus": ("ns", "other-hub")}), [ACCOUNT_A], [EAST_US_EVENT_HUB]
            )

    def test_rejects_a_selected_account_whose_region_has_no_event_hub(self):
        west_us_account = replace(ACCOUNT_B, region="westus")
        with self.assertRaisesRegex(RuntimeError, "westus"):
            get_access_log_event_hubs_by_region(
                self.selections({"eastus": ("ns", "hub")}), [ACCOUNT_A, west_us_account], [EAST_US_EVENT_HUB]
            )


class TestWasWorkflowDisconnected(TestCase):
    def workflow_response(self, *statuses):
        return json.dumps({"data": {"attributes": {"statuses": list(statuses)}}}), 200

    def test_true_once_the_script_reported_a_disconnect(self):
        response = self.workflow_response(
            {"step": "login", "status": "finished"}, {"step": "connection", "status": "cancelled"}
        )
        with patch(f"{MODULE}.dd_request", return_value=response):
            self.assertTrue(was_workflow_disconnected("workflow-id"))

    def test_false_for_a_running_or_new_workflow(self):
        with patch(
            f"{MODULE}.dd_request", return_value=self.workflow_response({"step": "login", "status": "finished"})
        ):
            self.assertFalse(was_workflow_disconnected("workflow-id"))
        not_found = HTTPError("url", 404, "Not Found", Message(), None)
        with patch(f"{MODULE}.dd_request", side_effect=not_found):
            self.assertFalse(was_workflow_disconnected("workflow-id"))

