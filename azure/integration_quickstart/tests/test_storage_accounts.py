# Unless explicitly stated otherwise all files in this repository are licensed under the Apache-2 License.

# This product includes software developed at Datadog (https://www.datadoghq.com/) Copyright 2025 Datadog, Inc.

import json
from unittest.mock import MagicMock, patch

from az_shared.errors import AccessError, RefreshTokenError, ResourceNotFoundError, UserActionRequiredError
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
    summarize_error,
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

    def test_refuses_to_turn_on_a_disabled_policy(self):
        with self.assertRaises(ValueError):
            merge_inventory_policy({"enabled": False, "rules": [CUSTOMER_RULE]}, False)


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
    @staticmethod
    def failing_lookup(stderr: str):
        def fake_execute_json(_cmd):
            # What the CLI runner logs before raising.
            log.error("Command failed: az storage account blob-inventory-policy show")
            log.error(stderr)
            raise RuntimeError(f"Command failed\nstderr: {stderr}")

        return fake_execute_json

    def test_hides_the_no_policy_error(self):
        not_found = "ERROR: (BlobInventoryPolicyNotFound) Blob inventory policy does not exist"
        with self.assertLogs("logging_installer", level="ERROR") as captured:
            with patch(f"{MODULE}.execute_json", side_effect=self.failing_lookup(not_found)):
                self.assertIsNone(get_inventory_policy(SUBSCRIPTION_ID, "accounta", "rg"))
            log.error("after the lookup")
        self.assertEqual([record.getMessage() for record in captured.records], ["after the lookup"])

    def test_logs_other_lookup_errors_once(self):
        denied = "ERROR: (AuthorizationFailed) The client does not have authorization"
        with self.assertLogs("logging_installer", level="ERROR") as captured:
            with patch(f"{MODULE}.execute_json", side_effect=self.failing_lookup(denied)):
                with self.assertRaises(RuntimeError):
                    get_inventory_policy(SUBSCRIPTION_ID, "accounta", "rg")
        self.assertEqual(len(captured.records), 1)
        self.assertIn(denied, captured.records[0].getMessage())

    def test_keeps_errors_outside_the_lookup_that_mention_it(self):
        message = "Setup failed after BlobInventoryPolicyNotFound"
        with self.assertLogs("logging_installer", level="ERROR") as captured:
            log.error(message)
        self.assertEqual([record.getMessage() for record in captured.records], [message])


def build_raw_storage_account(name: str, kind: str = "StorageV2", sku_tier: str = "Standard") -> dict:
    return {
        "name": name,
        "resourceGroup": "rg",
        "primaryLocation": "eastus",
        "id": f"{name}-id",
        "kind": kind,
        "sku": {"tier": sku_tier},
    }


class TestListStorageAccounts(DDTestCase):
    def list_with(self, raw_storage_accounts: list, read_storage_account) -> tuple:
        def fake_execute_json(cmd):
            command = str(cmd)
            if "account list" in command:
                return raw_storage_accounts
            return read_storage_account(command)

        with patch(f"{MODULE}.execute_json", side_effect=fake_execute_json):
            return list_storage_accounts(SUBSCRIPTION_ID)

    @staticmethod
    def readable(command: str):
        if "blob-service-properties show" in command:
            return True
        if "blob-inventory-policy show" in command:
            raise ResourceNotFoundError("ResourceNotFound")
        raise AssertionError(command)

    def test_lists_supported_accounts(self):
        raw_storage_account = {**build_raw_storage_account("accounta"), "isHnsEnabled": True}
        storage_accounts, unavailable = self.list_with([raw_storage_account], self.readable)

        self.assertEqual(unavailable, [])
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

    def test_reports_why_each_other_account_cant_be_set_up(self):
        def read_storage_account(command: str):
            if "unreadable" in command:
                raise AccessError("no access")
            if "paused" in command and "blob-inventory-policy show" in command:
                return {"policy": {"enabled": False, "rules": [CUSTOMER_RULE]}}
            return self.readable(command)

        storage_accounts, unavailable = self.list_with(
            [
                build_raw_storage_account("accounta"),
                build_raw_storage_account("files", kind="FileStorage"),
                build_raw_storage_account("premiumpage", sku_tier="Premium"),
                build_raw_storage_account("premiumblock", kind="BlockBlobStorage", sku_tier="Premium"),
                build_raw_storage_account("unreadable"),
                build_raw_storage_account("paused"),
            ],
            read_storage_account,
        )

        self.assertEqual([account.name for account in storage_accounts], ["accounta", "premiumblock"])
        reasons = {account.name: account.reason for account in unavailable}
        self.assertEqual(
            reasons,
            {
                "files": "FileStorage not supported",
                "premiumpage": "Premium page blobs not supported",
                "unreadable": "Couldn't read account",
                "paused": "Inventory policy is off in Azure",
            },
        )
        details = {account.name: account.details for account in unavailable}
        self.assertEqual(details["files"], "FileStorage accounts don't support Blob Inventory")
        self.assertIn("Couldn't read this storage account", details["unreadable"])
        self.assertIn("inventory policy is turned off", details["paused"])
        self.assertEqual(
            unavailable[0].to_datadog_payload(),
            {"name": "files", "resource_group": "rg", "region": "eastus", "reason": reasons["files"]},
        )

    def test_an_error_that_stops_every_account_fails_the_listing(self):
        def expired(_command: str):
            raise RefreshTokenError("AADSTS700082")

        with self.assertRaises(RefreshTokenError):
            self.list_with([build_raw_storage_account("accounta")], expired)


class TestSummarizeError(DDTestCase):
    def test_keeps_only_the_azure_error_code_and_message(self):
        error = RuntimeError(
            "Command failed: az storage account blob-service-properties update\nstdout: \n"
            "stderr: ERROR: (ScopeLocked) The scope is locked. Please remove the lock and try again.\n"
            "Code: ScopeLocked\naz version: {}"
        )
        self.assertEqual(
            summarize_error(error), "ScopeLocked: The scope is locked. Please remove the lock and try again."
        )

    def test_falls_back_to_the_first_line_capped(self):
        self.assertEqual(summarize_error(RuntimeError("Something else\nmore detail")), "Something else")
        summary = summarize_error(RuntimeError("x" * 500))
        self.assertEqual(len(summary), 200)
        self.assertTrue(summary.endswith("…"))

    def test_uses_the_action_for_errors_the_user_can_fix(self):
        self.assertTrue(summarize_error(AccessError("denied")).startswith("You don't have the necessary"))


EVENT_HUB = EventHub(name="datadog-eventhub", namespace="datadog-ns", region="eastus", authorization_rule_id="rule-id")


class TestSetUpStorageAccount(DDTestCase):
    def setUp(self):
        self.execute: MagicMock = self.patch(f"{MODULE}.execute", return_value="")
        self.existing_diagnostic_settings: list = []

        def fake_execute_json(cmd):
            if "diagnostic-settings list" in str(cmd):
                return self.existing_diagnostic_settings
            return {"exists": False}

        self.patch(f"{MODULE}.execute_json", side_effect=fake_execute_json)
        self.get_inventory_policy = self.patch(
            f"{MODULE}.get_inventory_policy", return_value={"enabled": True, "rules": [CUSTOMER_RULE]}
        )

    def executed_commands(self) -> list[str]:
        return [str(call.args[0]) for call in self.execute.call_args_list]

    def test_runs_every_setup_step_with_the_role_first(self):
        set_up_storage_account(SUBSCRIPTION_ID, STORAGE_ACCOUNT, "principal-id", None)
        commands = self.executed_commands()
        self.assertIn("container-rm create", commands[0])
        self.assertIn("role assignment create", commands[1])
        self.assertIn("--enable-last-access-tracking true", commands[2])
        self.assertIn("blob-inventory-policy create", commands[3])

    def test_without_role_permission_changes_nothing_else(self):
        def fake_execute(cmd):
            if "role assignment create" in str(cmd):
                raise AccessError("denied")
            return ""

        self.execute.side_effect = fake_execute
        with self.assertRaises(UserActionRequiredError) as raised:
            set_up_storage_account(SUBSCRIPTION_ID, STORAGE_ACCOUNT, "principal-id", None)
        self.assertIn("Owner or User Access Administrator", raised.exception.user_action_message)
        self.assertFalse(any("blob-inventory-policy" in command for command in self.executed_commands()))
        self.assertFalse(any("last-access" in command for command in self.executed_commands()))

    def test_leaves_a_disabled_policy_alone(self):
        self.get_inventory_policy.return_value = {"enabled": False, "rules": [CUSTOMER_RULE]}
        with self.assertRaises(UserActionRequiredError) as raised:
            set_up_storage_account(SUBSCRIPTION_ID, STORAGE_ACCOUNT, "principal-id", None)
        self.assertIn("turned off", raised.exception.user_action_message)
        self.assertFalse(any("blob-inventory-policy create" in command for command in self.executed_commands()))

    def test_sends_back_the_customer_rules(self):
        set_up_storage_account(SUBSCRIPTION_ID, STORAGE_ACCOUNT, "principal-id", None)
        policy_cmd = self.execute.call_args_list[3].args[0]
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
        self.assertIsNone(set_up_storage_account(SUBSCRIPTION_ID, STORAGE_ACCOUNT, "principal-id", EVENT_HUB))
        diagnostic_setting_command = self.executed_commands()[-1]
        self.assertIn("diagnostic-settings create", diagnostic_setting_command)
        self.assertIn(f"--resource {STORAGE_ACCOUNT.resource_id}/blobServices/default", diagnostic_setting_command)
        self.assertIn("--event-hub datadog-eventhub --event-hub-rule rule-id", diagnostic_setting_command)
        for category in ("StorageRead", "StorageWrite", "StorageDelete"):
            self.assertIn(category, diagnostic_setting_command)

    def test_skips_access_logs_that_already_go_to_an_event_hub(self):
        forwarder_setting = {
            "name": "forwarder-setting",
            "eventHubAuthorizationRuleId": "forwarder-rule-id",
            "logs": [{"categoryGroup": "allLogs", "enabled": True}],
        }
        unrelated_settings = [
            {"name": "workspace-only", "logs": [{"category": "StorageRead", "enabled": True}]},
            {
                "name": "transactions-only",
                "eventHubAuthorizationRuleId": "rule",
                "logs": [{"category": "StorageRead", "enabled": False}],
            },
        ]
        for settings, should_skip in ((unrelated_settings, False), ([*unrelated_settings, forwarder_setting], True)):
            self.execute.reset_mock()
            # Older Azure CLI versions wrap the list.
            self.existing_diagnostic_settings = {"value": settings}
            warning = set_up_storage_account(SUBSCRIPTION_ID, STORAGE_ACCOUNT, "principal-id", EVENT_HUB)
            created = any("diagnostic-settings create" in command for command in self.executed_commands())
            self.assertEqual(created, not should_skip)
            self.assertEqual(warning is not None, should_skip)
        self.assertIn("forwarder-setting", warning)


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
