# Unless explicitly stated otherwise all files in this repository are licensed under the Apache-2 License.

# This product includes software developed at Datadog (https://www.datadoghq.com/) Copyright 2025 Datadog, Inc.

import json
from unittest.mock import MagicMock, patch

from az_shared.errors import ResourceNotFoundError, UserActionRequiredError
from integration_quickstart.tests.dd_test_case import DDTestCase

from az_shared.logs import log
from azure_integration_quickstart.storage_accounts import (
    INVENTORY_RULE_NAME,
    EventHub,
    StorageAccount,
    build_inventory_rule,
    ensure_insights_provider_registered,
    get_app_registration_principal_id,
    get_inventory_policy,
    list_event_hubs,
    list_storage_accounts,
    merge_inventory_policy,
    set_up_storage_account,
)

MODULE = "azure_integration_quickstart.storage_accounts"
SUBSCRIPTION_ID = "00000000-0000-0000-0000-000000000000"
CUSTOMER_RULE = {"name": "customer-rule", "enabled": True, "destination": "customer-container", "definition": {}}
STORAGE_ACCOUNT = StorageAccount(
    name="accounta",
    resource_group="rg",
    region="eastus",
    resource_id=f"/subscriptions/{SUBSCRIPTION_ID}/resourceGroups/rg/providers/Microsoft.Storage/storageAccounts/accounta",
    is_hns_enabled=False,
    is_last_access_tracking_enabled=False,
    has_existing_inventory_policy=False,
)


class TestMergeInventoryPolicy(DDTestCase):
    def test_creates_policy_with_only_the_datadog_rule(self):
        policy = merge_inventory_policy(None, is_hns_enabled=False)
        self.assertEqual(policy, {"enabled": True, "rules": [build_inventory_rule(False)]})

    def test_keeps_the_customer_rules(self):
        policy = merge_inventory_policy({"enabled": True, "type": "Inventory", "rules": [CUSTOMER_RULE]}, False)
        self.assertEqual(policy["type"], "Inventory")
        self.assertEqual(policy["rules"], [CUSTOMER_RULE, build_inventory_rule(False)])

    def test_replaces_an_earlier_datadog_rule(self):
        earlier_datadog_rule = {"name": INVENTORY_RULE_NAME, "enabled": False}
        policy = merge_inventory_policy({"enabled": True, "rules": [earlier_datadog_rule, CUSTOMER_RULE]}, True)
        self.assertEqual(policy["rules"], [CUSTOMER_RULE, build_inventory_rule(True)])

    def test_enables_a_disabled_policy(self):
        self.assertTrue(merge_inventory_policy({"enabled": False, "rules": []}, False)["enabled"])


class TestBuildInventoryRule(DDTestCase):
    def test_hns_accounts_skip_versions_and_snapshots(self):
        definition = build_inventory_rule(is_hns_enabled=True)["definition"]
        self.assertEqual(definition["filters"]["blobTypes"], ["blockBlob"])
        self.assertFalse(definition["filters"]["includeBlobVersions"])
        self.assertFalse(definition["filters"]["includeSnapshots"])
        self.assertNotIn("VersionId", definition["schemaFields"])

    def test_includes_the_columns_datadog_requires(self):
        for is_hns_enabled in (True, False):
            schema_fields = build_inventory_rule(is_hns_enabled)["definition"]["schemaFields"]
            for required_field in ("Name", "AccessTier", "Last-Modified", "Content-Length", "ServerEncrypted"):
                self.assertIn(required_field, schema_fields)


class TestGetAppRegistrationPrincipalId(DDTestCase):
    def test_returns_the_service_principal_object_id(self):
        self.patch(f"{MODULE}.execute", return_value="principal-id\n")
        self.assertEqual(get_app_registration_principal_id("client-id"), "principal-id")

    def test_a_missing_app_registration_asks_the_user_to_act(self):
        not_found = RuntimeError("stderr: ERROR: Resource 'client-id' does not exist or one of its queried ...")
        for side_effect in (not_found, None):
            self.patch(f"{MODULE}.execute", side_effect=side_effect, return_value="")
            with self.assertRaises(UserActionRequiredError) as raised:
                get_app_registration_principal_id("client-id")
            self.assertIn("App Registration client-id", raised.exception.user_action_message)

    def test_other_errors_stay_unexpected(self):
        self.patch(f"{MODULE}.execute", side_effect=RuntimeError("Command failed: network unreachable"))
        with self.assertRaises(RuntimeError) as raised:
            get_app_registration_principal_id("client-id")
        self.assertNotIsInstance(raised.exception, UserActionRequiredError)


class TestGetInventoryPolicy(DDTestCase):
    def test_returns_the_policy(self):
        with patch(f"{MODULE}.execute_json", return_value={"policy": {"rules": [CUSTOMER_RULE]}}):
            self.assertEqual(get_inventory_policy(SUBSCRIPTION_ID, "accounta", "rg"), {"rules": [CUSTOMER_RULE]})

    def test_none_when_the_account_has_no_policy(self):
        for error in (ResourceNotFoundError("ResourceNotFound"), RuntimeError("(BlobInventoryPolicyNotFound)")):
            with patch(f"{MODULE}.execute_json", side_effect=error):
                self.assertIsNone(get_inventory_policy(SUBSCRIPTION_ID, "accounta", "rg"))

    def test_other_errors_stop_setup_rather_than_overwrite_the_policy(self):
        for error in (RuntimeError("Command failed"), RuntimeError("(SubscriptionNotFound)")):
            with patch(f"{MODULE}.execute_json", side_effect=error):
                with self.assertRaisesRegex(RuntimeError, "blob inventory policy of accounta"):
                    get_inventory_policy(SUBSCRIPTION_ID, "accounta", "rg")


class TestInventoryPolicyLookupLogs(DDTestCase):
    def test_hides_the_no_policy_error_and_keeps_other_errors(self):
        with self.assertLogs("logging_installer", level="ERROR") as captured:
            log.error("Command failed: az storage account blob-inventory-policy show --account-name accounta")
            log.error("ERROR: (BlobInventoryPolicyNotFound) Blob inventory policy does not exist")
            log.error("Command failed: az storage account blob-inventory-policy show --account-name accountb")
            log.error("ERROR: (AuthorizationFailed) The client does not have authorization")
            log.error("Command failed: az storage account blob-service-properties update")
        self.assertEqual(
            [record.getMessage() for record in captured.records],
            [
                "ERROR: (AuthorizationFailed) The client does not have authorization",
                "Command failed: az storage account blob-service-properties update",
            ],
        )


class TestListStorageAccounts(DDTestCase):
    def test_lists_supported_accounts_and_names_unsupported_ones(self):
        raw_storage_accounts = [
            {
                "name": "accounta",
                "resourceGroup": "rg",
                "primaryLocation": "eastus",
                "id": STORAGE_ACCOUNT.resource_id,
                "kind": "StorageV2",
                "isHnsEnabled": True,
            },
            {"name": "files", "resourceGroup": "rg", "primaryLocation": "eastus", "id": "id", "kind": "FileStorage"},
        ]

        def fake_execute_json(cmd):
            command = str(cmd)
            if "account list" in command:
                return raw_storage_accounts
            if "blob-service-properties show" in command:
                return True
            if "blob-inventory-policy show" in command:
                raise ResourceNotFoundError("ResourceNotFound")
            raise AssertionError(command)

        with patch(f"{MODULE}.execute_json", side_effect=fake_execute_json):
            storage_accounts, unsupported_names = list_storage_accounts(SUBSCRIPTION_ID)

        self.assertEqual(unsupported_names, ["files"])
        self.assertEqual(
            [storage_account.to_datadog_payload() for storage_account in storage_accounts],
            [
                {
                    "name": "accounta",
                    "resource_group": "rg",
                    "region": "eastus",
                    "last_access_tracking_enabled": True,
                    "has_existing_inventory_policy": False,
                }
            ],
        )
        self.assertTrue(storage_accounts[0].is_hns_enabled)


class TestSetUpStorageAccount(DDTestCase):
    def setUp(self):
        self.execute: MagicMock = self.patch(f"{MODULE}.execute", return_value="")
        self.patch(f"{MODULE}.execute_json", return_value={"exists": False})
        self.patch(f"{MODULE}.get_inventory_policy", return_value={"rules": [CUSTOMER_RULE]})

    def executed_commands(self) -> list[str]:
        return [str(call.args[0]) for call in self.execute.call_args_list]

    def test_runs_every_setup_step(self):
        set_up_storage_account(SUBSCRIPTION_ID, STORAGE_ACCOUNT, "principal-id", None)
        commands = self.executed_commands()
        self.assertIn("--enable-last-access-tracking true", commands[0])
        self.assertIn("container-rm create", commands[1])
        self.assertIn("blob-inventory-policy create", commands[2])
        self.assertIn("role assignment create", commands[3])

    def test_sends_back_the_customer_rules(self):
        set_up_storage_account(SUBSCRIPTION_ID, STORAGE_ACCOUNT, "principal-id", None)
        policy_cmd = self.execute.call_args_list[2].args[0]
        policy = json.loads(policy_cmd[policy_cmd.index("--policy") + 1].strip("'"))
        self.assertEqual([rule["name"] for rule in policy["rules"]], ["customer-rule", INVENTORY_RULE_NAME])

    def test_an_existing_role_assignment_is_not_an_error(self):
        def fake_execute(cmd):
            if "role assignment create" in str(cmd):
                raise RuntimeError("(RoleAssignmentExists) The role assignment already exists.")
            return ""

        self.execute.side_effect = fake_execute
        set_up_storage_account(SUBSCRIPTION_ID, STORAGE_ACCOUNT, "principal-id", None)

    def test_does_not_send_access_logs_without_an_event_hub(self):
        set_up_storage_account(SUBSCRIPTION_ID, STORAGE_ACCOUNT, "principal-id", None)
        self.assertFalse(any("diagnostic-settings" in command for command in self.executed_commands()))

    def test_sends_access_logs_to_the_event_hub(self):
        event_hub = EventHub(
            name="datadog-eventhub", namespace="datadog-ns", region="eastus", authorization_rule_id="rule-id"
        )
        set_up_storage_account(SUBSCRIPTION_ID, STORAGE_ACCOUNT, "principal-id", event_hub)
        diagnostic_setting_command = self.executed_commands()[-1]
        self.assertIn("diagnostic-settings create", diagnostic_setting_command)
        self.assertIn(f"--resource {STORAGE_ACCOUNT.resource_id}/blobServices/default", diagnostic_setting_command)
        self.assertIn("--event-hub datadog-eventhub --event-hub-rule rule-id", diagnostic_setting_command)
        for category in ("StorageRead", "StorageWrite", "StorageDelete"):
            self.assertIn(category, diagnostic_setting_command)


class TestListEventHubs(DDTestCase):
    def test_lists_event_hubs_of_namespaces_with_a_send_rule(self):
        def fake_execute_json(cmd):
            command = str(cmd)
            if "namespace list" in command:
                return [
                    {"name": "datadog-ns", "resourceGroup": "rg", "location": "East US"},
                    {"name": "listen-only-ns", "resourceGroup": "rg", "location": "West US"},
                ]
            if "authorization-rule list" in command:
                if "datadog-ns" not in command:
                    return [{"id": "listen-rule-id", "rights": ["Listen"]}]
                return [
                    {"id": "root-rule-id", "rights": ["Listen", "Manage", "Send"]},
                    {"id": "send-rule-id", "rights": ["Send"]},
                ]
            if "eventhub list" in command:
                return [{"name": "datadog-eventhub"}]
            raise AssertionError(command)

        self.patch(f"{MODULE}.execute_json", side_effect=fake_execute_json)
        self.assertEqual(
            list_event_hubs(SUBSCRIPTION_ID),
            [
                EventHub(
                    name="datadog-eventhub",
                    namespace="datadog-ns",
                    region="eastus",
                    authorization_rule_id="send-rule-id",
                )
            ],
        )


class TestEnsureInsightsProviderRegistered(DDTestCase):
    def test_registers_the_provider_only_when_needed(self):
        for registration_state, expected_command_count in (("Registered", 1), ("NotRegistered", 2)):
            execute = self.patch(f"{MODULE}.execute", return_value=f"{registration_state}\n")
            ensure_insights_provider_registered(SUBSCRIPTION_ID)
            self.assertEqual(execute.call_count, expected_command_count)
