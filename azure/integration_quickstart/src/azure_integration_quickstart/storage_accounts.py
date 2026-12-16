# Unless explicitly stated otherwise all files in this repository are licensed under the Apache-2 License.

# This product includes software developed at Datadog (https://www.datadoghq.com/) Copyright 2025 Datadog, Inc.

"""Azure operations that set up storage accounts for Datadog Storage Monitoring."""

import json
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any, Optional, Union

from az_shared.errors import (
    AccessError,
    DisabledSubscriptionError,
    InteractiveAuthenticationRequiredError,
    RateLimitExceededError,
    RefreshTokenError,
    ResourceNotFoundError,
    UserActionRequiredError,
)
from az_shared.execute_cmd import execute, execute_json
from az_shared.logs import log
from common.shell import Cmd

INVENTORY_CONTAINER_NAME = "datadog-storage-monitoring"
INVENTORY_RULE_NAME = INVENTORY_CONTAINER_NAME
BLOB_DATA_READER_ROLE = "Storage Blob Data Reader"
INVENTORY_SUPPORTED_ACCOUNT_KINDS = {"storagev2", "blockblobstorage", "blobstorage"}
# Each task runs an `az` process (100 MB+), and ARM throttles bursts.
MAX_AZ_WORKERS = 8
# Errors that stop every remaining storage account too, so they end the run
# instead of failing one account at a time.
RUN_ENDING_ERRORS = (
    RefreshTokenError,
    InteractiveAuthenticationRequiredError,
    DisabledSubscriptionError,
    RateLimitExceededError,
)
# How the Azure CLI states an error in its stderr, e.g. "ERROR: (ScopeLocked) The scope ... is locked."
AZURE_CLI_ERROR = re.compile(r"ERROR: \((?P<code>\w+)\) (?P<message>[^\n]+)")
MAX_ERROR_SUMMARY_LENGTH = 200

# Datadog's inventory reader requires Name, AccessTier, Last-Modified,
# Content-Length and ServerEncrypted, and reads the rest when present.
HNS_INVENTORY_SCHEMA_FIELDS = [
    "Name",
    "Creation-Time",
    "AccessTier",
    "AccessTierInferred",
    "Last-Modified",
    "LastAccessTime",
    "Content-Length",
    "ServerEncrypted",
    "BlobType",
]
FLAT_NAMESPACE_INVENTORY_SCHEMA_FIELDS = [*HNS_INVENTORY_SCHEMA_FIELDS, "VersionId", "IsCurrentVersion", "Snapshot"]

# Same name and categories as the Terraform module's access log diagnostic setting.
ACCESS_LOG_DIAGNOSTIC_SETTING_NAME = "datadog-storage-management"
ACCESS_LOG_CATEGORIES = ("StorageRead", "StorageWrite", "StorageDelete")
# Category groups that include the access log categories.
ACCESS_LOG_CATEGORY_GROUPS = ("allLogs", "audit")


def summarize_error(error: Exception) -> str:
    """A short reason to show in the Datadog UI; the shell already has the full error."""
    if isinstance(error, UserActionRequiredError):
        message = error.user_action_message
    elif azure_cli_error := AZURE_CLI_ERROR.search(str(error)):
        message = f"{azure_cli_error['code']}: {azure_cli_error['message']}"
    else:
        message = str(error)
    first_line = message.strip().split("\n", 1)[0]
    if len(first_line) <= MAX_ERROR_SUMMARY_LENGTH:
        return first_line
    return first_line[: MAX_ERROR_SUMMARY_LENGTH - 1] + "…"


def normalize_region(region: str) -> str:
    """Azure reports some regions by display name ("East US") and others by name ("eastus")."""
    return region.replace(" ", "").lower()


@dataclass(frozen=True)
class EventHub:
    """An Event Hub that can receive access logs: the Datadog log forwarder reads it."""

    name: str
    namespace: str
    region: str
    authorization_rule_id: str

    def to_datadog_payload(self) -> dict[str, Any]:
        """The Event Hub as the Datadog UI reads it."""
        return {
            "name": self.name,
            "namespace": self.namespace,
            "region": self.region,
            "authorization_rule_id": self.authorization_rule_id,
        }


@dataclass(frozen=True)
class StorageAccount:
    """A storage account the user can set up, as listed from their Azure session."""

    name: str
    resource_group: str
    region: str
    resource_id: str
    is_hns_enabled: bool
    is_last_access_tracking_enabled: bool
    has_existing_inventory_policy: bool

    def to_datadog_payload(self) -> dict[str, Any]:
        """The storage account as the Datadog UI reads it."""
        return {
            "name": self.name,
            "resource_group": self.resource_group,
            "region": self.region,
            "last_access_tracking_enabled": self.is_last_access_tracking_enabled,
            "has_existing_inventory_policy": self.has_existing_inventory_policy,
        }


@dataclass(frozen=True)
class UnavailableStorageAccount:
    """A storage account the user can't set up here, and why."""

    name: str
    resource_group: str
    region: str
    # A few words for the Datadog table; details is the full explanation for the shell.
    reason: str
    details: str

    def to_datadog_payload(self) -> dict[str, Any]:
        """The storage account as the Datadog UI reads it."""
        return {"name": self.name, "resource_group": self.resource_group, "region": self.region, "reason": self.reason}


def get_app_registration_principal_id(app_registration_client_id: str) -> str:
    """The object ID of the Datadog App Registration's service principal, which gets read access."""
    not_found_message = (
        f"The Datadog App Registration {app_registration_client_id} wasn't found in your Azure tenant. "
        "Check the tenant you're signed in to, then run a new command from the onboarding page."
    )
    try:
        principal_id = execute(
            Cmd(["az", "ad", "sp", "show"])
            .param("--id", app_registration_client_id)
            .param("--query", "id")
            .param("--output", "tsv")
        ).strip()
    except RuntimeError as e:
        if "does not exist" not in str(e):
            raise
        raise UserActionRequiredError(str(e), not_found_message) from e
    if not principal_id:
        raise UserActionRequiredError(f"No service principal for {app_registration_client_id}", not_found_message)
    return principal_id


def _blob_service_cmd(subscription_id: str, name: str, resource_group: str, *subcommand: str) -> Cmd:
    return (
        Cmd(["az", "storage", "account", *subcommand])
        .param("--account-name", name)
        .param("--resource-group", resource_group)
        .param("--subscription", subscription_id)
    )


INVENTORY_POLICY_NOT_FOUND_ERROR = "BlobInventoryPolicyNotFound"


DISABLED_INVENTORY_POLICY_MESSAGE = (
    "Its blob inventory policy is turned off, and turning it on would also run your paused rules. "
    "Turn the policy on in Azure, then run a new command from the onboarding page."
)
# Set while this thread looks up an inventory policy, whose real failures are
# logged again by the lookup. A thread-local flag, not log.disabled: storage
# accounts are listed in threads.
_inventory_policy_lookup = threading.local()


# Azure answers "no policy" with an error, which the CLI runner would print as
# a failure for every such account; the quickstart prints a plain line instead.
log.addFilter(lambda _record: not getattr(_inventory_policy_lookup, "is_active", False))


def get_inventory_policy(subscription_id: str, name: str, resource_group: str) -> Optional[dict[str, Any]]:
    """The storage account's blob inventory policy, or None when it has none."""
    _inventory_policy_lookup.is_active = True
    try:
        result = execute_json(
            _blob_service_cmd(subscription_id, name, resource_group, "blob-inventory-policy", "show").param(
                "--output", "json"
            )
        )
    except ResourceNotFoundError:
        return None
    except RuntimeError as e:
        if INVENTORY_POLICY_NOT_FOUND_ERROR in str(e):
            return None
        # The filter dropped the CLI's own log of this failure.
        _inventory_policy_lookup.is_active = False
        log.error(str(e))
        # Anything other than "no policy" must stop setup: treating it as no
        # policy would overwrite the customer's inventory rules.
        raise RuntimeError(f"Couldn't read the blob inventory policy of {name}: {e}") from e
    finally:
        _inventory_policy_lookup.is_active = False
    return result.get("policy") if result else None


def is_inventory_policy_disabled(policy: Optional[dict[str, Any]]) -> bool:
    return policy is not None and policy.get("enabled") is False


def _is_last_access_tracking_enabled(subscription_id: str, name: str, resource_group: str) -> bool:
    is_enabled = execute_json(
        _blob_service_cmd(subscription_id, name, resource_group, "blob-service-properties", "show")
        .param("--query", "lastAccessTimeTrackingPolicy.enable")
        .param("--output", "json")
    )
    return is_enabled is True


def get_unsupported_reason(raw_storage_account: dict[str, Any]) -> Optional[tuple[str, str]]:
    """Why Blob Inventory can't run on this kind of storage account, if it can't: (reason, details)."""
    kind = raw_storage_account["kind"]
    if kind.lower() not in INVENTORY_SUPPORTED_ACCOUNT_KINDS:
        return f"{kind} not supported", f"{kind} accounts don't support Blob Inventory"
    # Premium general-purpose accounts only hold page blobs. Premium
    # BlockBlobStorage accounts do support Blob Inventory.
    is_premium = (raw_storage_account.get("sku") or {}).get("tier") == "Premium"
    if kind.lower() == "storagev2" and is_premium:
        return "Premium page blobs not supported", "Premium page blob accounts don't support Blob Inventory"
    return None


def _describe_storage_account(
    subscription_id: str, raw_storage_account: dict[str, Any]
) -> Union[StorageAccount, UnavailableStorageAccount]:
    name = raw_storage_account["name"]
    resource_group = raw_storage_account["resourceGroup"]
    region = normalize_region(raw_storage_account["primaryLocation"])

    def unavailable(reason: str, details: str) -> UnavailableStorageAccount:
        return UnavailableStorageAccount(
            name=name, resource_group=resource_group, region=region, reason=reason, details=details
        )

    if unsupported_reason := get_unsupported_reason(raw_storage_account):
        return unavailable(*unsupported_reason)
    # One account the user can't read (no role, a lock, deleted meanwhile)
    # must not stop them from setting up the others.
    try:
        is_last_access_tracking_enabled = _is_last_access_tracking_enabled(subscription_id, name, resource_group)
        inventory_policy = get_inventory_policy(subscription_id, name, resource_group)
    except RUN_ENDING_ERRORS:
        raise
    except Exception as e:
        return unavailable("Couldn't read account", f"Couldn't read this storage account: {summarize_error(e)}")
    if is_inventory_policy_disabled(inventory_policy):
        return unavailable("Inventory policy is off in Azure", DISABLED_INVENTORY_POLICY_MESSAGE)
    return StorageAccount(
        name=name,
        resource_group=resource_group,
        region=region,
        resource_id=raw_storage_account["id"],
        is_hns_enabled=bool(raw_storage_account.get("isHnsEnabled")),
        is_last_access_tracking_enabled=is_last_access_tracking_enabled,
        has_existing_inventory_policy=inventory_policy is not None,
    )


def list_storage_accounts(subscription_id: str) -> tuple[list[StorageAccount], list[UnavailableStorageAccount]]:
    """The storage accounts the user can set up, and those they can't, with why."""
    raw_storage_accounts: list[dict[str, Any]] = (
        execute_json(
            Cmd(["az", "storage", "account", "list"]).param("--subscription", subscription_id).param("--output", "json")
        )
        or []
    )
    with ThreadPoolExecutor(max_workers=MAX_AZ_WORKERS) as executor:
        described = list(executor.map(lambda a: _describe_storage_account(subscription_id, a), raw_storage_accounts))
    return (
        [account for account in described if isinstance(account, StorageAccount)],
        [account for account in described if isinstance(account, UnavailableStorageAccount)],
    )


def _list_namespace_event_hubs(subscription_id: str, raw_namespace: dict[str, Any]) -> list[EventHub]:
    def namespace_cmd(*subcommand: str) -> Cmd:
        return (
            Cmd(["az", "eventhubs", *subcommand])
            .param("--namespace-name", raw_namespace["name"])
            .param("--resource-group", raw_namespace["resourceGroup"])
            .param("--subscription", subscription_id)
            .param("--output", "json")
        )

    raw_rules = execute_json(namespace_cmd("namespace", "authorization-rule", "list")) or []
    send_rules = [rule for rule in raw_rules if "Send" in rule.get("rights", [])]
    # Every namespace has RootManageSharedAccessKey, which can also manage it:
    # use a rule without Manage rights when there is one.
    send_rule_ids = [rule["id"] for rule in sorted(send_rules, key=lambda rule: "Manage" in rule.get("rights", []))]
    if not send_rule_ids:
        return []
    return [
        EventHub(
            name=raw_event_hub["name"],
            namespace=raw_namespace["name"],
            region=normalize_region(raw_namespace["location"]),
            authorization_rule_id=send_rule_ids[0],
        )
        for raw_event_hub in execute_json(namespace_cmd("eventhub", "list")) or []
    ]


def list_event_hubs(subscription_id: str) -> list[EventHub]:
    """The subscription's Event Hubs that have a namespace rule allowed to send logs."""
    raw_namespaces: list[dict[str, Any]] = (
        execute_json(
            Cmd(["az", "eventhubs", "namespace", "list"])
            .param("--subscription", subscription_id)
            .param("--output", "json")
        )
        or []
    )
    with ThreadPoolExecutor(max_workers=MAX_AZ_WORKERS) as executor:
        return [
            event_hub
            for namespace_event_hubs in executor.map(
                lambda raw_namespace: _list_namespace_event_hubs(subscription_id, raw_namespace), raw_namespaces
            )
            for event_hub in namespace_event_hubs
        ]


def ensure_insights_provider_registered(subscription_id: str) -> None:
    """Diagnostic settings need the Microsoft.Insights resource provider in the storage accounts' subscription."""
    registration_state = execute(
        Cmd(["az", "provider", "show"])
        .param("--namespace", "Microsoft.Insights")
        .param("--subscription", subscription_id)
        .param("--query", "registrationState")
        .param("--output", "tsv")
    ).strip()
    if registration_state != "Registered":
        execute(
            Cmd(["az", "provider", "register"])
            .param("--namespace", "Microsoft.Insights")
            .param("--subscription", subscription_id)
            .flag("--wait")
        )


def build_inventory_rule(is_hns_enabled: bool) -> dict[str, Any]:
    """The daily CSV inventory rule Datadog reads, written to the Datadog container."""
    return {
        "name": INVENTORY_RULE_NAME,
        "enabled": True,
        "destination": INVENTORY_CONTAINER_NAME,
        "definition": {
            "filters": {
                # Accounts with a hierarchical namespace only have block blobs,
                # and no versions or snapshots.
                "blobTypes": ["blockBlob"] if is_hns_enabled else ["blockBlob", "appendBlob", "pageBlob"],
                "prefixMatch": [],
                "excludePrefix": [INVENTORY_CONTAINER_NAME],
                "includeSnapshots": not is_hns_enabled,
                "includeBlobVersions": not is_hns_enabled,
            },
            "format": "csv",
            "objectType": "blob",
            "schedule": "daily",
            "schemaFields": HNS_INVENTORY_SCHEMA_FIELDS if is_hns_enabled else FLAT_NAMESPACE_INVENTORY_SCHEMA_FIELDS,
        },
    }


def merge_inventory_policy(existing_policy: Optional[dict[str, Any]], is_hns_enabled: bool) -> dict[str, Any]:
    """The existing policy with the Datadog rule added, or replaced if it is already there.

    Azure keeps one inventory policy per storage account, and writing it
    replaces the whole policy, so the customer's own rules must be sent back.
    """
    if is_inventory_policy_disabled(existing_policy):
        # Turning it on would also run the customer's paused rules.
        raise ValueError("A disabled inventory policy must not be turned on")
    existing_policy = existing_policy or {}
    customer_rules = [rule for rule in existing_policy.get("rules", []) if rule.get("name") != INVENTORY_RULE_NAME]
    return {**existing_policy, "enabled": True, "rules": [*customer_rules, build_inventory_rule(is_hns_enabled)]}


def _enable_last_access_tracking(subscription_id: str, storage_account: StorageAccount) -> None:
    execute(
        _blob_service_cmd(
            subscription_id, storage_account.name, storage_account.resource_group, "blob-service-properties", "update"
        )
        .param("--enable-last-access-tracking", "true")
        .param("--output", "none")
    )


def _ensure_inventory_container(subscription_id: str, storage_account: StorageAccount) -> None:
    # The management-plane container commands need no data-plane role on the account.
    def container_cmd(action: str) -> Cmd:
        return (
            Cmd(["az", "storage", "container-rm", action])
            .param("--storage-account", storage_account.name)
            .param("--resource-group", storage_account.resource_group)
            .param("--subscription", subscription_id)
            .param("--name", INVENTORY_CONTAINER_NAME)
        )

    if not execute_json(container_cmd("exists").param("--output", "json"))["exists"]:
        execute(container_cmd("create").param("--output", "none"))


def _apply_inventory_policy(subscription_id: str, storage_account: StorageAccount) -> None:
    # Read again: the policy may have changed while the user was choosing.
    existing_policy = get_inventory_policy(subscription_id, storage_account.name, storage_account.resource_group)
    if is_inventory_policy_disabled(existing_policy):
        raise UserActionRequiredError(
            f"The blob inventory policy of {storage_account.name} is disabled", DISABLED_INVENTORY_POLICY_MESSAGE
        )
    execute(
        _blob_service_cmd(
            subscription_id, storage_account.name, storage_account.resource_group, "blob-inventory-policy", "create"
        )
        .param("--policy", json.dumps(merge_inventory_policy(existing_policy, storage_account.is_hns_enabled)))
        .param("--output", "none")
    )


def _grant_inventory_read_access(storage_account: StorageAccount, principal_id: str) -> None:
    try:
        execute(
            Cmd(["az", "role", "assignment", "create"])
            .param("--assignee-object-id", principal_id)
            .param("--assignee-principal-type", "ServicePrincipal")
            .param("--role", BLOB_DATA_READER_ROLE)
            .param(
                "--scope", f"{storage_account.resource_id}/blobServices/default/containers/{INVENTORY_CONTAINER_NAME}"
            )
            .param("--output", "none")
        )
    except AccessError as e:
        raise UserActionRequiredError(
            str(e),
            f"Giving Datadog read access to {storage_account.name} needs the Owner or User Access Administrator "
            "role on it. Nothing else was changed on this storage account.",
        ) from e
    except RuntimeError as e:
        if "RoleAssignmentExists" not in str(e):
            raise


def _get_existing_access_log_setting_name(storage_account: StorageAccount) -> Optional[str]:
    """A diagnostic setting, other than Datadog's, that already sends access logs to an Event Hub."""
    raw_settings = execute_json(
        Cmd(["az", "monitor", "diagnostic-settings", "list"])
        .param("--resource", f"{storage_account.resource_id}/blobServices/default")
        .param("--output", "json")
    )
    # Older Azure CLI versions wrap the list in "value".
    if isinstance(raw_settings, dict):
        raw_settings = raw_settings.get("value", [])
    for setting in raw_settings or []:
        if setting.get("name") == ACCESS_LOG_DIAGNOSTIC_SETTING_NAME or not setting.get("eventHubAuthorizationRuleId"):
            continue
        for log_setting in setting.get("logs") or []:
            is_access_log = (
                log_setting.get("category") in ACCESS_LOG_CATEGORIES
                or log_setting.get("categoryGroup") in ACCESS_LOG_CATEGORY_GROUPS
            )
            if is_access_log and log_setting.get("enabled"):
                return setting.get("name")
    return None


def _send_access_logs(storage_account: StorageAccount, event_hub: EventHub) -> Optional[str]:
    """Returns a warning instead when access logs already go to an Event Hub."""
    # The Datadog log forwarder may have added its own setting: a second one
    # would ingest every log twice.
    if existing_setting_name := _get_existing_access_log_setting_name(storage_account):
        return (
            f"Access logs already go to an Event Hub through the diagnostic setting {existing_setting_name}, "
            "so Datadog didn't add another."
        )
    # Diagnostic settings are additive, so the customer's own settings are kept.
    execute(
        Cmd(["az", "monitor", "diagnostic-settings", "create"])
        .param("--name", ACCESS_LOG_DIAGNOSTIC_SETTING_NAME)
        .param("--resource", f"{storage_account.resource_id}/blobServices/default")
        .param("--event-hub", event_hub.name)
        .param("--event-hub-rule", event_hub.authorization_rule_id)
        .param("--logs", json.dumps([{"category": category, "enabled": True} for category in ACCESS_LOG_CATEGORIES]))
        .param("--output", "none")
    )
    return None


def set_up_storage_account(
    subscription_id: str,
    storage_account: StorageAccount,
    principal_id: str,
    access_log_event_hub: Optional[EventHub],
) -> Optional[str]:
    """Turn on daily Blob Inventory reports Datadog can read, last-access tracking for their LastAccessTime, and,
    with an Event Hub, access logs for request metrics by prefix. Returns a warning for the user, if any."""
    _ensure_inventory_container(subscription_id, storage_account)
    # First: it's the step most likely to fail, and an inventory rule Datadog
    # can't read would only cost the customer.
    _grant_inventory_read_access(storage_account, principal_id)
    if not storage_account.is_last_access_tracking_enabled:
        _enable_last_access_tracking(subscription_id, storage_account)
    _apply_inventory_policy(subscription_id, storage_account)
    if access_log_event_hub is not None:
        return _send_access_logs(storage_account, access_log_event_hub)
    return None
