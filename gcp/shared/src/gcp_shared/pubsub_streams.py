# Unless explicitly stated otherwise all files in this repository are licensed under the Apache-2 License.

# This product includes software developed at Datadog (https://www.datadoghq.com/) Copyright 2025 Datadog, Inc.

"""Set up Pub/Sub subscriptions that Datadog pulls from, one handler per product."""

import json
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Any, Callable, Iterator, Optional

from gcp_shared.gcloud import GcloudCmd, gcloud, try_gcloud
from gcp_shared.models import ConfigurationScope, Folder, Project
from gcp_shared.reporter import StepStatusReporter
from gcp_shared.requests import dd_request
from gcp_shared.scopes import fetch_feed_organizations

CLOUDCHANGES_PRODUCT: str = "cloudchanges"
# The crawler only pulls a subscription with this exact name.
CLOUDCHANGES_SUBSCRIPTION_ID: str = "export-asset-changes-to-datadog"
CLOUDCHANGES_TOPIC_ID: str = "export-asset-changes-to-datadog"
CLOUDCHANGES_FEED_ID: str = "export-asset-changes-to-datadog"
ASSET_FEED_SOURCE_TYPE: str = "asset_feed"
DEFAULT_ASSET_TYPES: list[str] = [".*"]

HUB_REQUIRED_APIS: list[str] = [
    "pubsub.googleapis.com",
    "cloudasset.googleapis.com",
]

# Messages older than the change pipeline's ~17h cutoff are dropped, so longer retention only costs money.
SUBSCRIPTION_RETENTION: str = "1d"
SUBSCRIPTION_MIN_RETRY_DELAY: str = "10s"
SUBSCRIPTION_MAX_RETRY_DELAY: str = "600s"


@dataclass
class PubSubStream:
    """One Pub/Sub subscription for Datadog to read, and the source that publishes to its topic."""

    product: str
    hub_project_id: str
    subscription_id: str = ""
    source: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class StreamHandler:
    """Product-specific parts of a stream setup.

    create_source points a publisher at the topic and returns how many sources now publish to it.
    register tells Datadog to read the subscription.
    validate, when set, returns a reason to skip the stream before anything is created.
    """

    subscription_id: str
    topic_id: str
    create_source: Callable[
        [StepStatusReporter, PubSubStream, str, ConfigurationScope], int
    ]
    register: Callable[[StepStatusReporter, str], None]
    # Returns why the stream must be skipped, checked before anything is created.
    validate: Optional[Callable[[PubSubStream], Optional[str]]] = None


def parse_pubsub_streams(raw_streams: Optional[list[dict[str, Any]]]) -> list[PubSubStream]:
    """Build streams from the user selections, ignoring keys this version does not know."""
    streams = []
    for raw in raw_streams or []:
        streams.append(
            PubSubStream(
                product=raw.get("product", ""),
                hub_project_id=raw.get("hub_project_id", ""),
                subscription_id=raw.get("subscription_id", ""),
                source=raw.get("source") or {},
            )
        )
    return streams


def setup_pubsub_streams(
    step_reporter: StepStatusReporter,
    streams: list[PubSubStream],
    service_account_email: str,
    service_account_reference_id: str,
    configuration_scope: ConfigurationScope,
    hub_project_ids: Optional[set[str]] = None,
) -> None:
    """Set up every stream, skipping the ones this version cannot handle.

    hub_project_ids are the projects Datadog reads from for this account; the hub must be one of them,
    since the collector only pulls subscriptions in monitored projects. Onboarding leaves it unset, so
    the selected scope, which the new account monitors, is used.

    Raises once all streams were attempted if any of them failed, so the step is reported as failed.
    """
    allowed_hubs = (
        hub_project_ids
        if hub_project_ids is not None
        else set(_scope_project_ids(configuration_scope))
    )
    hub_scope_label = (
        "monitored by this integration" if hub_project_ids is not None else "in the selected scope"
    )
    failed_products: list[str] = []

    for stream in streams:
        handler = STREAM_HANDLERS.get(stream.product)
        if handler is None:
            step_reporter.report(
                message=f"Skipping Pub/Sub stream for unsupported product '{stream.product}'."
            )
            continue

        subscription_id = stream.subscription_id or handler.subscription_id
        if subscription_id != handler.subscription_id:
            step_reporter.report(
                message=f"Skipping {stream.product} setup: the subscription must be named '{handler.subscription_id}', got '{subscription_id}'."
            )
            continue

        if stream.hub_project_id not in allowed_hubs:
            step_reporter.report(
                message=f"Skipping {stream.product} setup: project '{stream.hub_project_id}' is not {hub_scope_label}."
            )
            continue

        if handler.validate and (skip_reason := handler.validate(stream)):
            step_reporter.report(message=f"Skipping {stream.product} setup: {skip_reason}")
            continue

        try:
            topic_path = _ensure_subscription(
                step_reporter,
                stream.hub_project_id,
                subscription_id,
                handler.topic_id,
                service_account_email,
            )
            source_count = handler.create_source(
                step_reporter, stream, topic_path, configuration_scope
            )
            if source_count == 0:
                raise RuntimeError("no source publishes to the topic")
            handler.register(step_reporter, service_account_reference_id)
        except Exception as e:
            step_reporter.report(message=f"Could not set up {stream.product}: {e}")
            failed_products.append(stream.product)

    if failed_products:
        raise RuntimeError(
            f"Pub/Sub setup failed for: {', '.join(failed_products)}"
        )


def _ensure_subscription(
    step_reporter: StepStatusReporter,
    hub_project_id: str,
    subscription_id: str,
    topic_id: str,
    service_account_email: str,
) -> str:
    """Make sure the subscription exists and the service account can read it. Return its topic path.

    An existing subscription is reused with whatever topic it already reads, so a manual
    setup keeps working. Nothing is ever deleted.
    """
    step_reporter.report(
        message=f"Enabling Pub/Sub and Cloud Asset APIs in project '{hub_project_id}'..."
    )
    enable_cmd = GcloudCmd("services", "enable")
    for api in HUB_REQUIRED_APIS:
        enable_cmd.arg(api)
    gcloud(enable_cmd.param("--project", hub_project_id).flag("--quiet"))

    existing = try_gcloud(
        GcloudCmd("pubsub subscriptions", "describe")
        .arg(subscription_id)
        .param("--project", hub_project_id)
    )
    if existing.success and isinstance(existing.data, dict) and existing.data.get("topic"):
        topic_path = existing.data["topic"]
        # GCP keeps a subscription after its topic is deleted and reports this placeholder.
        if topic_path == "_deleted-topic_":
            raise RuntimeError(
                f"subscription '{subscription_id}' reads a deleted topic; delete or recreate the subscription, then rerun"
            )
        step_reporter.report(
            message=f"Reusing subscription '{subscription_id}', which reads topic '{topic_path}'."
        )
    else:
        topic_path = f"projects/{hub_project_id}/topics/{topic_id}"
        if not try_gcloud(
            GcloudCmd("pubsub topics", "describe")
            .arg(topic_id)
            .param("--project", hub_project_id)
        ).success:
            step_reporter.report(
                message=f"Creating Pub/Sub topic '{topic_id}' in project '{hub_project_id}'..."
            )
            gcloud(
                GcloudCmd("pubsub topics", "create")
                .arg(topic_id)
                .param("--project", hub_project_id)
                .flag("--quiet")
            )

        step_reporter.report(
            message=f"Creating subscription '{subscription_id}' for topic '{topic_id}'..."
        )
        gcloud(
            GcloudCmd("pubsub subscriptions", "create")
            .arg(subscription_id)
            .param("--topic", topic_path)
            .param("--project", hub_project_id)
            .param("--message-retention-duration", SUBSCRIPTION_RETENTION)
            .param("--min-retry-delay", SUBSCRIPTION_MIN_RETRY_DELAY)
            .param("--max-retry-delay", SUBSCRIPTION_MAX_RETRY_DELAY)
            # GCP deletes a subscription after 31 idle days by default, and the collector treats a missing one as a silent no-op.
            .param("--expiration-period", "never")
            .flag("--quiet")
        )

    step_reporter.report(
        message=f"Granting subscriber permissions to service account '{service_account_email}' for subscription '{subscription_id}'..."
    )
    gcloud(
        GcloudCmd("pubsub subscriptions", "add-iam-policy-binding")
        .arg(subscription_id)
        .param("--project", hub_project_id)
        .param("--member", f"serviceAccount:{service_account_email}")
        .param("--role", "roles/pubsub.subscriber")
        .flag("--quiet")
    )
    return topic_path


def validate_asset_feed_source(stream: PubSubStream) -> Optional[str]:
    """Return why an asset feed source can't be used, or None."""
    source_type = stream.source.get("type", ASSET_FEED_SOURCE_TYPE)
    if source_type != ASSET_FEED_SOURCE_TYPE:
        return f"unsupported source type '{source_type}'."

    organization_id = stream.source.get("organization_id")
    if organization_id is None:
        return None
    if not str(organization_id).isdigit():
        return f"organization ID '{organization_id}' is not numeric."
    if str(organization_id) not in feed_organizations():
        return f"you can't create Cloud Asset feeds in organization '{organization_id}', or it doesn't exist."
    return None


@lru_cache(maxsize=1)
def feed_organizations() -> dict[str, str]:
    """Organizations where the user can create Cloud Asset feeds, by ID to name."""
    try:
        token = gcloud(GcloudCmd("auth", "print-access-token"))["token"]
    except (RuntimeError, KeyError, TypeError):
        return {}
    return {o["id"]: o["name"] for o in fetch_feed_organizations(token)}


def create_asset_feeds(
    step_reporter: StepStatusReporter,
    stream: PubSubStream,
    topic_path: str,
    configuration_scope: ConfigurationScope,
) -> int:
    """Point Cloud Asset feeds at the topic and return how many publish to it.

    With source.organization_id, one feed covers the organization. Otherwise there is one per selected
    folder and per selected project outside those folders. A feed that already publishes to the topic is
    reused, whatever its name; a scope that fails is reported and skipped. Feeds in overlapping selected
    scopes that publish the same changes again are reported, never removed.
    """
    asset_types = stream.source.get("asset_types") or DEFAULT_ASSET_TYPES
    hub_project_id = stream.hub_project_id
    organization_id = stream.source.get("organization_id")

    selected_folders = _outermost_folders(configuration_scope.folders)
    folder_project_ids = {
        project_id
        for folder in selected_folders
        for project_id in _descendant_project_ids(folder)
    }
    folder_scopes = [
        ("--folder", folder.id, f"folder '{folder.name}'") for folder in selected_folders
    ]
    project_scopes = [
        ("--project", project.id, f"project '{project.name}'")
        for project in configuration_scope.projects
        if project.id not in folder_project_ids
    ]

    if organization_id is not None:
        organization_id = str(organization_id)
        name = feed_organizations().get(organization_id, organization_id)
        scopes = [("--organization", organization_id, f"organization '{name}'")]
        # Inside the organization, so their feeds to this topic would duplicate its feed.
        overlapping_scopes = folder_scopes + project_scopes
    else:
        scopes = folder_scopes + project_scopes
        nested_folders = [
            ("--folder", folder.id, f"folder '{folder.name}'")
            for folder in configuration_scope.folders
            if folder not in selected_folders
        ]
        covered_projects = [
            ("--project", project.id, f"project '{project.name}'")
            for project in configuration_scope.projects
            if project.id in folder_project_ids
        ]
        overlapping_scopes = nested_folders + covered_projects

    ready_count = 0
    failed_scopes: list[str] = []
    for scope_flag, scope_id, scope_label in scopes:
        feeds = _list_feeds(scope_flag, scope_id, hub_project_id)
        if feeds is None:
            step_reporter.report(
                message=f"Could not list the asset feeds in {scope_label}; only checking for '{CLOUDCHANGES_FEED_ID}'."
            )
            feeds = _describe_feed(scope_flag, scope_id, hub_project_id)
        to_topic = [f for f in feeds if _feed_topic(f) == topic_path]
        ours = next(
            (f for f in feeds if f.get("name", "").endswith(f"/feeds/{CLOUDCHANGES_FEED_ID}")),
            None,
        )

        if to_topic:
            names = [_feed_id(f) for f in to_topic]
            step_reporter.report(
                message=f"Reusing asset feed '{names[0]}' in {scope_label}, which already publishes to the topic."
            )
            if len(to_topic) > 1:
                _report_duplicates(step_reporter, scope_label, to_topic)
            ready_count += 1
            continue

        if ours is not None:
            step_reporter.report(
                message=f"Skipping {scope_label}: asset feed '{CLOUDCHANGES_FEED_ID}' already exists and publishes to '{_feed_topic(ours)}'."
            )
            failed_scopes.append(scope_label)
            continue

        step_reporter.report(
            message=f"Creating asset feed '{CLOUDCHANGES_FEED_ID}' in {scope_label}..."
        )
        result = try_gcloud(
            GcloudCmd("asset feeds", "create")
            .arg(CLOUDCHANGES_FEED_ID)
            .param(scope_flag, scope_id)
            .param("--billing-project", hub_project_id)
            .param("--pubsub-topic", topic_path)
            .param("--asset-types", ",".join(asset_types))
            .param("--content-type", "resource")
            .flag("--quiet")
        )
        if result.success:
            ready_count += 1
        else:
            summary = (result.error.strip().splitlines() or ["unknown error"])[0]
            step_reporter.report(
                message=f"Skipping {scope_label}: could not create the asset feed: {summary}"
            )
            failed_scopes.append(scope_label)

    if failed_scopes:
        step_reporter.report(
            metadata={"skipped_asset_feed_scopes": failed_scopes},
            message=f"Resource changes are not collected from: {', '.join(failed_scopes)}",
        )

    if ready_count:
        for scope_flag, scope_id, scope_label in overlapping_scopes:
            duplicates = [
                f
                for f in _list_feeds(scope_flag, scope_id, hub_project_id) or []
                if _feed_topic(f) == topic_path
            ]
            if duplicates:
                _report_duplicates(step_reporter, scope_label, duplicates)

    return ready_count


def _list_feeds(scope_flag: str, scope_id: str, hub_project_id: str) -> Optional[list[dict[str, Any]]]:
    """List the asset feeds of a scope, or None if they can't be listed."""
    result = try_gcloud(
        GcloudCmd("asset feeds", "list")
        .param(scope_flag, scope_id)
        .param("--billing-project", hub_project_id)
    )
    if not result.success:
        return None
    if isinstance(result.data, dict):
        return result.data.get("feeds", [])
    return result.data if isinstance(result.data, list) else []


def _describe_feed(scope_flag: str, scope_id: str, hub_project_id: str) -> list[dict[str, Any]]:
    """Return our feed in a scope as a one-item list, or an empty list if it can't be read."""
    result = try_gcloud(
        GcloudCmd("asset feeds", "describe")
        .arg(CLOUDCHANGES_FEED_ID)
        .param(scope_flag, scope_id)
        .param("--billing-project", hub_project_id)
    )
    return [result.data] if result.success and isinstance(result.data, dict) else []


def _feed_topic(feed: dict[str, Any]) -> Optional[str]:
    return feed.get("feedOutputConfig", {}).get("pubsubDestination", {}).get("topic")


def _feed_id(feed: dict[str, Any]) -> str:
    return feed.get("name", "").split("/")[-1]


def _report_duplicates(
    step_reporter: StepStatusReporter, scope_label: str, feeds: list[dict[str, Any]]
) -> None:
    names = [f.get("name", "") for f in feeds]
    step_reporter.report(
        metadata={"duplicate_asset_feeds": names},
        message=(
            f"Changes from {scope_label} are published more than once, which adds Pub/Sub cost. "
            f"These asset feeds all publish to the topic: {', '.join(names)}. Delete the ones you don't need."
        ),
    )


def enable_resource_change_collection(
    step_reporter: StepStatusReporter, service_account_reference_id: str
) -> None:
    """Turn on resource change collection for the Datadog GCP account."""
    step_reporter.report(
        message="Enabling resource change collection in Datadog..."
    )
    response, status = dd_request(
        "PATCH",
        f"/api/v2/integration/gcp/accounts/{service_account_reference_id}",
        {
            "data": {
                "type": "gcp_service_account",
                "attributes": {"is_resource_change_collection_enabled": True},
            }
        },
    )
    if status >= 400:
        if status == 404:
            raise RuntimeError(
                "the Datadog GCP account was not found; only service account impersonation (STS) accounts are supported"
            )
        raise RuntimeError(
            f"failed to enable resource change collection: {_error_detail(response)}"
        )


STREAM_HANDLERS: dict[str, StreamHandler] = {
    CLOUDCHANGES_PRODUCT: StreamHandler(
        subscription_id=CLOUDCHANGES_SUBSCRIPTION_ID,
        topic_id=CLOUDCHANGES_TOPIC_ID,
        create_source=create_asset_feeds,
        register=enable_resource_change_collection,
        validate=validate_asset_feed_source,
    ),
}


def _scope_project_ids(configuration_scope: ConfigurationScope) -> Iterator[str]:
    for project in configuration_scope.projects:
        yield project.id
    for folder in configuration_scope.folders:
        yield from _descendant_project_ids(folder)


def fetch_account_project_ids(service_account_reference_id: str) -> set[str]:
    """Return the projects the Datadog GCP account monitors."""
    response, status = dd_request("GET", "/api/v2/integration/gcp/accounts")
    if status != 200:
        raise RuntimeError(f"failed to get the Datadog GCP accounts: {_error_detail(response)}")
    for account in json.loads(response).get("data", []):
        if account.get("id") == service_account_reference_id:
            return set(account.get("meta", {}).get("accessible_projects", []))
    raise RuntimeError(
        f"Datadog GCP account '{service_account_reference_id}' was not found; only service account impersonation (STS) accounts are supported"
    )


def _outermost_folders(folders: list[Folder]) -> list[Folder]:
    """Drop folders that sit under another selected folder, whose feed already covers them."""
    selected_ids = {folder.id for folder in folders}
    parent_by_id = {folder.id: folder.parent_id for folder in folders}
    nested_ids = {
        descendant_id
        for folder in folders
        for descendant_id in _descendant_folder_ids(folder)
    }
    for folder in folders:
        parent_id = parent_by_id.get(folder.id)
        seen = set()
        while parent_id and parent_id not in seen:
            seen.add(parent_id)
            if parent_id in selected_ids:
                nested_ids.add(folder.id)
                break
            parent_id = parent_by_id.get(parent_id)
    return [folder for folder in folders if folder.id not in nested_ids]


def _descendant_folder_ids(folder: Folder) -> Iterator[str]:
    for child in folder.child_scopes:
        if isinstance(child, Folder):
            yield child.id
            yield from _descendant_folder_ids(child)


def _descendant_project_ids(folder: Folder) -> Iterator[str]:
    for child in folder.child_scopes:
        if isinstance(child, Project):
            yield child.id
        else:
            yield from _descendant_project_ids(child)


def _error_detail(response: str) -> str:
    try:
        errors = json.loads(response).get("errors", [])
    except (ValueError, AttributeError):
        return response
    details = [e.get("detail", "") if isinstance(e, dict) else str(e) for e in errors]
    return ", ".join(d for d in details if d) or response
