# Unless explicitly stated otherwise all files in this repository are licensed under the Apache-2 License.

# This product includes software developed at Datadog (https://www.datadoghq.com/) Copyright 2025 Datadog, Inc.

"""Azure operations that set up storage accounts for Datadog Storage Monitoring."""

import json
import logging
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any, Optional

from az_shared.errors import ResourceNotFoundError, UserActionRequiredError
from az_shared.execute_cmd import execute, execute_json
from az_shared.logs import log
from common.shell import Cmd

INVENTORY_CONTAINER_NAME = "datadog-storage-monitoring"
INVENTORY_RULE_NAME = INVENTORY_CONTAINER_NAME
BLOB_DATA_READER_ROLE = "Storage Blob Data Reader"
INVENTORY_SUPPORTED_ACCOUNT_KINDS = {"storagev2", "blockblobstorage", "blobstorage"}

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


def _is_inventory_policy_lookup_noise(record: logging.LogRecord) -> bool:
    message = record.getMessage()
    is_lookup_failure_header = message.startswith("Command failed:") and "blob-inventory-policy show" in message
    return is_lookup_failure_header or INVENTORY_POLICY_NOT_FOUND_ERROR in message


# Azure answers "no policy" with an error, which the CLI runner would print as
# a failure for every such account; the quickstart prints a plain line instead.
# Other lookup errors keep Azure's text. A filter, not log.disabled: storage
# accounts are listed in threads.
log.addFilter(lambda record: not _is_inventory_policy_lookup_noise(record))


def get_inventory_policy(subscription_id: str, name: str, resource_group: str) -> Optional[dict[str, Any]]:
    """The storage account's blob inventory policy, or None when it has none."""
    try:
        result = execute_json(
            _blob_service_cmd(subscription_id, name, resource_group, "blob-inventory-policy", "show").param(
                "--output", "json"
            )
        )
    except ResourceNotFoundError:
        return None
    except RuntimeError as e:
        # Anything other than "no policy" must stop setup: treating it as no
        # policy would overwrite the customer's inventory rules.
        if INVENTORY_POLICY_NOT_FOUND_ERROR in str(e):
            return None
        raise RuntimeError(f"Couldn't read the blob inventory policy of {name}: {e}") from e
    return result.get("policy") if result else None


def _is_last_access_tracking_enabled(subscription_id: str, name: str, resource_group: str) -> bool:
    is_enabled = execute_json(
        _blob_service_cmd(subscription_id, name, resource_group, "blob-service-properties", "show")
        .param("--query", "lastAccessTimeTrackingPolicy.enable")
        .param("--output", "json")
    )
    return is_enabled is True


def _describe_storage_account(subscription_id: str, raw_storage_account: dict[str, Any]) -> StorageAccount:
    name = raw_storage_account["name"]
    resource_group = raw_storage_account["resourceGroup"]
    return StorageAccount(
        name=name,
        resource_group=resource_group,
        region=normalize_region(raw_storage_account["primaryLocation"]),
        resource_id=raw_storage_account["id"],
        is_hns_enabled=bool(raw_storage_account.get("isHnsEnabled")),
        is_last_access_tracking_enabled=_is_last_access_tracking_enabled(subscription_id, name, resource_group),
        has_existing_inventory_policy=get_inventory_policy(subscription_id, name, resource_group) is not None,
    )


def list_storage_accounts(subscription_id: str) -> tuple[list[StorageAccount], list[str]]:
    """The storage accounts that support Blob Inventory, and the names of those that don't."""
    raw_storage_accounts: list[dict[str, Any]] = (
        execute_json(
            Cmd(["az", "storage", "account", "list"]).param("--subscription", subscription_id).param("--output", "json")
        )
        or []
    )
    supported = [a for a in raw_storage_accounts if a["kind"].lower() in INVENTORY_SUPPORTED_ACCOUNT_KINDS]
    unsupported_names = [
        a["name"] for a in raw_storage_accounts if a["kind"].lower() not in INVENTORY_SUPPORTED_ACCOUNT_KINDS
    ]
    with ThreadPoolExecutor() as executor:
        storage_accounts = list(executor.map(lambda a: _describe_storage_account(subscription_id, a), supported))
    return storage_accounts, unsupported_names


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
    with ThreadPoolExecutor() as executor:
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
    existing_policy = existing_policy or {}
    customer_rules = [rule for rule in existing_policy.get("rules", []) if rule.get("name") != INVENTORY_RULE_NAME]
    # A disabled policy runs no rules, including Datadog's.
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
    except RuntimeError as e:
        if "RoleAssignmentExists" not in str(e):
            raise


def _send_access_logs(storage_account: StorageAccount, event_hub: EventHub) -> None:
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


def set_up_storage_account(
    subscription_id: str,
    storage_account: StorageAccount,
    principal_id: str,
    access_log_event_hub: Optional[EventHub],
) -> None:
    """Turn on daily Blob Inventory reports Datadog can read, last-access tracking for their LastAccessTime, and,
    with an Event Hub, access logs for request metrics by prefix."""
    if not storage_account.is_last_access_tracking_enabled:
        _enable_last_access_tracking(subscription_id, storage_account)
    _ensure_inventory_container(subscription_id, storage_account)
    _apply_inventory_policy(subscription_id, storage_account)
    _grant_inventory_read_access(storage_account, principal_id)
    if access_log_event_hub is not None:
        _send_access_logs(storage_account, access_log_event_hub)
