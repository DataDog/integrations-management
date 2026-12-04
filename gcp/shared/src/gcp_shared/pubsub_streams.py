# Unless explicitly stated otherwise all files in this repository are licensed under the Apache-2 License.

# This product includes software developed at Datadog (https://www.datadoghq.com/) Copyright 2025 Datadog, Inc.

"""Set up Pub/Sub subscriptions that Datadog pulls from, one handler per product."""

import json
from dataclasses import dataclass, field
from typing import Any, Callable, Iterator, Optional

from gcp_shared.gcloud import GcloudCmd, gcloud, try_gcloud
from gcp_shared.models import ConfigurationScope, Folder, Project
from gcp_shared.reporter import StepStatusReporter
from gcp_shared.requests import dd_request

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
    """

    subscription_id: str
    topic_id: str
    create_source: Callable[
        [StepStatusReporter, PubSubStream, str, ConfigurationScope], int
    ]
    register: Callable[[StepStatusReporter, str], None]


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
) -> None:
    """Set up every stream, skipping the ones this version cannot handle.

    Raises once all streams were attempted if any of them failed, so the step is reported as failed.
    """
    monitored_project_ids = set(_scope_project_ids(configuration_scope))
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

        if stream.hub_project_id not in monitored_project_ids:
            step_reporter.report(
                message=f"Skipping {stream.product} setup: project '{stream.hub_project_id}' is not in the selected scope."
            )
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


def create_asset_feeds(
    step_reporter: StepStatusReporter,
    stream: PubSubStream,
    topic_path: str,
    configuration_scope: ConfigurationScope,
) -> int:
    """Create one Cloud Asset feed per selected folder and per selected project outside those folders.

    Return how many feeds publish to the topic. A scope that fails is reported and skipped.
    """
    source_type = stream.source.get("type", ASSET_FEED_SOURCE_TYPE)
    if source_type != ASSET_FEED_SOURCE_TYPE:
        raise RuntimeError(f"unsupported source type '{source_type}'")

    asset_types = stream.source.get("asset_types") or DEFAULT_ASSET_TYPES
    hub_project_id = stream.hub_project_id

    # A project inside a selected folder is covered by the folder's feed; a second feed would duplicate its events.
    folder_project_ids = {
        project_id
        for folder in configuration_scope.folders
        for project_id in _descendant_project_ids(folder)
    }
    scopes: list[tuple[str, str, str]] = [
        ("--folder", folder.id, f"folder '{folder.name}'")
        for folder in configuration_scope.folders
    ] + [
        ("--project", project.id, f"project '{project.name}'")
        for project in configuration_scope.projects
        if project.id not in folder_project_ids
    ]

    ready_count = 0
    failed_scopes: list[str] = []
    for scope_flag, scope_id, scope_label in scopes:
        existing = try_gcloud(
            GcloudCmd("asset feeds", "describe")
            .arg(CLOUDCHANGES_FEED_ID)
            .param(scope_flag, scope_id)
            .param("--billing-project", hub_project_id)
        )
        if existing.success and isinstance(existing.data, dict):
            existing_topic = (
                existing.data.get("feedOutputConfig", {})
                .get("pubsubDestination", {})
                .get("topic")
            )
            if existing_topic == topic_path:
                step_reporter.report(
                    message=f"Asset feed '{CLOUDCHANGES_FEED_ID}' already exists in {scope_label}."
                )
                ready_count += 1
            else:
                step_reporter.report(
                    message=f"Skipping {scope_label}: asset feed '{CLOUDCHANGES_FEED_ID}' already exists and publishes to '{existing_topic}'."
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
    return ready_count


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
    ),
}


def _scope_project_ids(configuration_scope: ConfigurationScope) -> Iterator[str]:
    for project in configuration_scope.projects:
        yield project.id
    for folder in configuration_scope.folders:
        yield from _descendant_project_ids(folder)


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
