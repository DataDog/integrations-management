# Unless explicitly stated otherwise all files in this repository are licensed under the Apache-2 License.

# This product includes software developed at Datadog (https://www.datadoghq.com/) Copyright 2025 Datadog, Inc.

import json
from unittest.mock import MagicMock

from azure_integration_quickstart.user_selections import (
    AppRegistrationUserSelections,
    LogForwardingUserSelections,
    StorageMonitoringUserSelections,
    receive_app_registration_selections,
    receive_log_forwarding_selections,
    receive_storage_monitoring_selections,
)

from integration_quickstart.tests.dd_test_case import DDTestCase
from integration_quickstart.tests.test_data import (
    ERROR_403,
    ERROR_404,
    EXAMPLE_WORKFLOW_ID,
    LFO_SELECTION,
    LFO_SELECTION_OVERLAPPING_ADD,
    LFO_SELECTION_OVERLAPPING_ADD_RESPONSE,
    LFO_SELECTION_RESPONSE,
    MGROUP_SELECTION_RESPONSE,
    MGROUP_SELECTIONS,
    OVERLAPPING_SELECTIONS,
    OVERLAPPING_SELECTIONS_RESPONSE,
    SELECTIONS_WITH_LOG_FORWARDING,
    SELECTIONS_WITH_LOG_FORWARDING_RESPONSE,
    SUBSCRIPTION_SELECTION,
    SUBSCRIPTION_SELECTION_RESPONSE,
)


class TestReceiveAppRegistrationSelections(DDTestCase):
    def setUp(self) -> None:
        self.dd_request_mock: MagicMock = self.patch("azure_integration_quickstart.user_selections.dd_request")

    def assert_selections_equal(
        self, selections1: AppRegistrationUserSelections, selections2: AppRegistrationUserSelections
    ):
        """Assert that two AppRegistrationUserSelections objects are equal."""
        self.assert_same_scopes(selections1.scopes, selections2.scopes)
        self.assertEqual(selections1.display_name, selections2.display_name)
        self.assertEqual(selections1.app_registration_config, selections2.app_registration_config)
        self.assertEqual(selections1.log_forwarding_config, selections2.log_forwarding_config)

    def test_receive_subscriptions(self):
        self.dd_request_mock.return_value = (SUBSCRIPTION_SELECTION_RESPONSE, 200)
        selections = receive_app_registration_selections(EXAMPLE_WORKFLOW_ID)
        self.assertIsInstance(selections, AppRegistrationUserSelections)
        self.assert_selections_equal(selections, SUBSCRIPTION_SELECTION)

    def test_receive_selections_without_display_name(self):
        response = json.loads(SUBSCRIPTION_SELECTION_RESPONSE)
        del response["data"]["attributes"]["metadata"]["selections"]["display_name"]
        self.dd_request_mock.return_value = (json.dumps(response), 200)

        selections = receive_app_registration_selections(EXAMPLE_WORKFLOW_ID)

        self.assertIsNone(selections.display_name)
        self.assert_same_scopes(selections.scopes, SUBSCRIPTION_SELECTION.scopes)
        self.assertEqual(selections.app_registration_config, SUBSCRIPTION_SELECTION.app_registration_config)

    def test_receive_selections_with_null_display_name(self):
        response = json.loads(SUBSCRIPTION_SELECTION_RESPONSE)
        response["data"]["attributes"]["metadata"]["selections"]["display_name"] = None
        self.dd_request_mock.return_value = (json.dumps(response), 200)

        selections = receive_app_registration_selections(EXAMPLE_WORKFLOW_ID)

        self.assertIsNone(selections.display_name)

    def test_receive_mgroup(self):
        self.dd_request_mock.return_value = (MGROUP_SELECTION_RESPONSE, 200)
        selections = receive_app_registration_selections(EXAMPLE_WORKFLOW_ID)
        self.assert_selections_equal(selections, MGROUP_SELECTIONS)

    def test_receive_overlapping(self):
        self.dd_request_mock.return_value = (OVERLAPPING_SELECTIONS_RESPONSE, 200)
        selections = receive_app_registration_selections(EXAMPLE_WORKFLOW_ID)
        self.assert_selections_equal(selections, OVERLAPPING_SELECTIONS)

    def test_receive_log_forwarder(self):
        self.dd_request_mock.return_value = (SELECTIONS_WITH_LOG_FORWARDING_RESPONSE, 200)
        selections = receive_app_registration_selections(EXAMPLE_WORKFLOW_ID)
        self.assert_selections_equal(selections, SELECTIONS_WITH_LOG_FORWARDING)

    def test_error(self):
        self.dd_request_mock.side_effect = [ERROR_403, (SUBSCRIPTION_SELECTION_RESPONSE, 200)]
        with self.assertRaises(RuntimeError):
            receive_app_registration_selections(EXAMPLE_WORKFLOW_ID)

    def test_polling(self):
        self.dd_request_mock.side_effect = [ERROR_404, (SUBSCRIPTION_SELECTION_RESPONSE, 200)]
        selections = receive_app_registration_selections(EXAMPLE_WORKFLOW_ID)
        self.assert_selections_equal(selections, SUBSCRIPTION_SELECTION)


class TestReceiveLogForwardingSelections(DDTestCase):
    def setUp(self) -> None:
        self.dd_request_mock: MagicMock = self.patch("azure_integration_quickstart.user_selections.dd_request")

    def assert_selections_equal(
        self, selections1: LogForwardingUserSelections, selections2: LogForwardingUserSelections
    ):
        """Assert that two LogForwardingUserSelections objects are equal."""
        self.assert_same_scopes(selections1.add_subscriptions, selections2.add_subscriptions)
        self.assert_same_scopes(selections1.remove_subscriptions, selections2.remove_subscriptions)
        self.assertEqual(selections1.log_forwarding_config, selections2.log_forwarding_config)

    def test_receive_log_forwarding_selections(self):
        """Test that log forwarding selections returns LogForwardingUserSelections with add_subscriptions and remove_subscriptions."""
        self.dd_request_mock.return_value = (LFO_SELECTION_RESPONSE, 200)
        selections = receive_log_forwarding_selections(EXAMPLE_WORKFLOW_ID)
        self.assertIsInstance(selections, LogForwardingUserSelections)
        self.assert_selections_equal(selections, LFO_SELECTION)
        self.assertIsNotNone(selections.log_forwarding_config)

    def test_receive_log_forwarding_selections_dedupes_add(self):
        """Add_subscriptions and add_management_groups can overlap; add_subscriptions must be unique by subscription id."""
        self.dd_request_mock.return_value = (LFO_SELECTION_OVERLAPPING_ADD_RESPONSE, 200)
        selections = receive_log_forwarding_selections(EXAMPLE_WORKFLOW_ID)
        self.assert_selections_equal(selections, LFO_SELECTION_OVERLAPPING_ADD)
        self.assertEqual(len(selections.add_subscriptions), 2)


class TestReceiveStorageMonitoringSelections(DDTestCase):
    def setUp(self) -> None:
        self.dd_request_mock: MagicMock = self.patch("azure_integration_quickstart.user_selections.dd_request")
        self.patch("azure_integration_quickstart.user_selections.time.sleep")

    def test_waits_for_selections_then_returns_them(self):
        def status_response(metadata: dict) -> tuple[str, int]:
            return json.dumps({"data": {"attributes": {"metadata": metadata}}}), 200

        self.dd_request_mock.side_effect = [
            ERROR_404,
            status_response({"storage_accounts": []}),
            status_response(
                {
                    "selections": {
                        "storage_accounts": [{"name": "accounta", "resource_group": "rg"}],
                        "access_log_event_hubs": [
                            {"region": "eastus", "namespace": "ns", "name": "hub", "authorization_rule_id": "rule-id"}
                        ],
                    }
                }
            ),
        ]

        self.assertEqual(
            receive_storage_monitoring_selections(EXAMPLE_WORKFLOW_ID),
            StorageMonitoringUserSelections(["accounta"], {"eastus": ("ns", "hub")}),
        )

    def test_access_logging_is_off_without_event_hubs(self):
        self.dd_request_mock.return_value = (
            json.dumps({"data": {"attributes": {"metadata": {"selections": {"storage_accounts": []}}}}}),
            200,
        )
        self.assertEqual(
            receive_storage_monitoring_selections(EXAMPLE_WORKFLOW_ID).access_log_event_hubs_by_region, {}
        )
