# Unless explicitly stated otherwise all files in this repository are licensed under the Apache-2 License.

# This product includes software developed at Datadog (https://www.datadoghq.com/) Copyright 2025 Datadog, Inc.

import json
import unittest
from typing import Any, Optional
from unittest.mock import Mock, patch

from gcp_shared.gcloud import CommandResult
from gcp_shared.models import ConfigurationScope, Folder, Project
from gcp_shared.pubsub_streams import (
    PubSubStream,
    parse_pubsub_streams,
    setup_pubsub_streams,
)

HUB = "hub-project"
SA_EMAIL = "sa@hub-project.iam.gserviceaccount.com"
ACCOUNT_ID = "11111111-2222-3333-4444-555555555555"
TOPIC_PATH = f"projects/{HUB}/topics/export-asset-changes-to-datadog"


def _project(project_id: str, parent_id: str = "org") -> Project:
    return Project(
        parent_id=parent_id, id=project_id, name=project_id, is_already_monitored=False
    )


def _scope() -> ConfigurationScope:
    return ConfigurationScope(
        projects=[_project(HUB), _project("in-folder", "f1")],
        folders=[
            Folder(
                parent_id="org",
                id="f1",
                name="folder-one",
                child_scopes=[_project("in-folder", "f1")],
            )
        ],
    )


def _cloudchanges_stream(**overrides: Any) -> PubSubStream:
    values = {
        "product": "cloudchanges",
        "hub_project_id": HUB,
        "subscription_id": "export-asset-changes-to-datadog",
        "source": {"type": "asset_feed", "asset_types": [".*"]},
    }
    values.update(overrides)
    return PubSubStream(**values)


class FakeGcloud:
    """Answers gcloud commands by prefix and records every command run."""

    def __init__(self, responses: Optional[dict[str, CommandResult]] = None):
        self.responses = responses or {}
        self.commands: list[str] = []

    def try_gcloud(self, cmd, *_keys, **_kwargs) -> CommandResult:
        command = str(cmd)
        self.commands.append(command)
        for prefix, result in self.responses.items():
            if command.startswith(prefix):
                return result
        if " describe " in f" {command} ":
            return CommandResult(returncode=1, data=None, error="NOT_FOUND")
        return CommandResult(returncode=0, data={}, error="")

    def gcloud(self, cmd, *keys):
        result = self.try_gcloud(cmd, *keys)
        if not result.success:
            raise RuntimeError(f"could not execute gcloud command '{cmd}': {result.error}")
        return result.data

    def started_with(self, prefix: str) -> list[str]:
        return [c for c in self.commands if c.startswith(prefix)]


def _ok(data: Any = None) -> CommandResult:
    return CommandResult(returncode=0, data=data if data is not None else {}, error="")


def _fail(error: str) -> CommandResult:
    return CommandResult(returncode=1, data=None, error=error)


class TestSetupPubSubStreams(unittest.TestCase):
    def run_setup(self, fake: FakeGcloud, streams, patch_status: int = 201):
        dd_request = Mock(return_value=(json.dumps({"data": {}}), patch_status))
        step_reporter = Mock()
        with patch("gcp_shared.pubsub_streams.try_gcloud", fake.try_gcloud), patch(
            "gcp_shared.pubsub_streams.gcloud", fake.gcloud
        ), patch("gcp_shared.pubsub_streams.dd_request", dd_request):
            error = None
            try:
                setup_pubsub_streams(
                    step_reporter, streams, SA_EMAIL, ACCOUNT_ID, _scope()
                )
            except RuntimeError as e:
                error = e
        messages = [
            c.kwargs.get("message") or "" for c in step_reporter.report.call_args_list
        ]
        return dd_request, messages, error

    def test_new_setup_creates_delivery_feeds_and_enables_collection(self):
        fake = FakeGcloud()

        dd_request, _, error = self.run_setup(fake, [_cloudchanges_stream()])

        self.assertIsNone(error)
        self.assertEqual(
            fake.started_with("services enable"),
            [
                f"services enable pubsub.googleapis.com cloudasset.googleapis.com --project {HUB} --quiet"
            ],
        )
        self.assertEqual(
            fake.started_with("pubsub topics create"),
            [f"pubsub topics create export-asset-changes-to-datadog --project {HUB} --quiet"],
        )
        self.assertEqual(
            fake.started_with("pubsub subscriptions create"),
            [
                "pubsub subscriptions create export-asset-changes-to-datadog "
                f"--topic {TOPIC_PATH} --project {HUB} --message-retention-duration 1d "
                "--min-retry-delay 10s --max-retry-delay 600s --expiration-period never --quiet"
            ],
        )
        self.assertEqual(
            fake.started_with("pubsub subscriptions add-iam-policy-binding"),
            [
                f"pubsub subscriptions add-iam-policy-binding export-asset-changes-to-datadog --project {HUB} "
                f"--member serviceAccount:{SA_EMAIL} --role roles/pubsub.subscriber --quiet"
            ],
        )
        # The project inside the selected folder is covered by the folder feed.
        self.assertEqual(
            fake.started_with("asset feeds create"),
            [
                "asset feeds create export-asset-changes-to-datadog --folder f1 "
                f"--billing-project {HUB} --pubsub-topic {TOPIC_PATH} --asset-types '.*' "
                "--content-type resource --quiet",
                f"asset feeds create export-asset-changes-to-datadog --project {HUB} "
                f"--billing-project {HUB} --pubsub-topic {TOPIC_PATH} --asset-types '.*' "
                "--content-type resource --quiet",
            ],
        )
        dd_request.assert_called_once_with(
            "PATCH",
            f"/api/v2/integration/gcp/accounts/{ACCOUNT_ID}",
            {
                "data": {
                    "type": "gcp_service_account",
                    "attributes": {"is_resource_change_collection_enabled": True},
                }
            },
        )

    def test_existing_subscription_is_reused_with_its_topic(self):
        custom_topic = f"projects/{HUB}/topics/my-own-topic"
        fake = FakeGcloud(
            {
                "pubsub subscriptions describe": _ok({"topic": custom_topic}),
            }
        )

        dd_request, _, error = self.run_setup(fake, [_cloudchanges_stream()])

        self.assertIsNone(error)
        self.assertEqual(fake.started_with("pubsub topics create"), [])
        self.assertEqual(fake.started_with("pubsub subscriptions create"), [])
        self.assertEqual(fake.started_with("pubsub subscriptions delete"), [])
        self.assertTrue(
            all(
                f"--pubsub-topic {custom_topic}" in c
                for c in fake.started_with("asset feeds create")
            )
        )
        dd_request.assert_called_once()

    def test_subscription_on_deleted_topic_fails_without_changes(self):
        fake = FakeGcloud(
            {"pubsub subscriptions describe": _ok({"topic": "_deleted-topic_"})}
        )

        dd_request, messages, error = self.run_setup(fake, [_cloudchanges_stream()])

        self.assertIsNotNone(error)
        self.assertTrue(any("deleted topic" in m for m in messages))
        self.assertEqual(fake.started_with("pubsub subscriptions create"), [])
        self.assertEqual(fake.started_with("pubsub subscriptions delete"), [])
        self.assertEqual(fake.started_with("asset feeds"), [])
        dd_request.assert_not_called()

    def test_existing_feed_on_another_topic_is_left_alone(self):
        fake = FakeGcloud(
            {
                "asset feeds describe export-asset-changes-to-datadog --folder f1": _ok(
                    {"feedOutputConfig": {"pubsubDestination": {"topic": "projects/x/topics/y"}}}
                ),
                f"asset feeds describe export-asset-changes-to-datadog --project {HUB}": _ok(
                    {"feedOutputConfig": {"pubsubDestination": {"topic": TOPIC_PATH}}}
                ),
            }
        )

        dd_request, messages, error = self.run_setup(fake, [_cloudchanges_stream()])

        self.assertIsNone(error)
        self.assertEqual(fake.started_with("asset feeds create"), [])
        self.assertEqual(fake.started_with("asset feeds update"), [])
        self.assertEqual(fake.started_with("asset feeds delete"), [])
        self.assertTrue(any("publishes to 'projects/x/topics/y'" in m for m in messages))
        # The project feed already points at our topic, so collection is still enabled.
        dd_request.assert_called_once()

    def test_failed_scope_is_skipped_and_others_still_enable_collection(self):
        fake = FakeGcloud(
            {
                "asset feeds create export-asset-changes-to-datadog --folder f1": _fail(
                    "ERROR: PERMISSION_DENIED: cloudasset.feeds.create\nmore detail"
                ),
            }
        )

        dd_request, messages, error = self.run_setup(fake, [_cloudchanges_stream()])

        self.assertIsNone(error)
        self.assertTrue(
            any("Skipping folder 'folder-one'" in m and "PERMISSION_DENIED" in m for m in messages)
        )
        dd_request.assert_called_once()

    def test_no_feed_created_does_not_enable_collection(self):
        fake = FakeGcloud({"asset feeds create": _fail("ERROR: PERMISSION_DENIED")})

        dd_request, _, error = self.run_setup(fake, [_cloudchanges_stream()])

        self.assertIsNotNone(error)
        dd_request.assert_not_called()

    def test_every_gcloud_call_failing_reports_instead_of_crashing(self):
        fake = FakeGcloud({"": _fail("ERROR: boom")})

        dd_request, messages, error = self.run_setup(fake, [_cloudchanges_stream()])

        self.assertIsInstance(error, RuntimeError)
        self.assertIn("cloudchanges", str(error))
        self.assertTrue(any("Could not set up cloudchanges" in m for m in messages))
        dd_request.assert_not_called()

    def test_patch_not_found_explains_sts_requirement(self):
        fake = FakeGcloud()

        _, messages, error = self.run_setup(
            fake, [_cloudchanges_stream()], patch_status=404
        )

        self.assertIsNotNone(error)
        self.assertTrue(any("STS" in m for m in messages))

    def test_unknown_product_is_skipped(self):
        fake = FakeGcloud()

        dd_request, messages, error = self.run_setup(
            fake, [_cloudchanges_stream(product="gcpmetrics")]
        )

        self.assertIsNone(error)
        self.assertEqual(fake.commands, [])
        dd_request.assert_not_called()
        self.assertTrue(any("unsupported product 'gcpmetrics'" in m for m in messages))

    def test_hub_outside_scope_is_skipped(self):
        fake = FakeGcloud()

        dd_request, messages, error = self.run_setup(
            fake, [_cloudchanges_stream(hub_project_id="elsewhere")]
        )

        self.assertIsNone(error)
        self.assertEqual(fake.commands, [])
        dd_request.assert_not_called()
        self.assertTrue(any("not in the selected scope" in m for m in messages))

    def test_hub_inside_selected_folder_is_accepted(self):
        fake = FakeGcloud()

        dd_request, _, error = self.run_setup(
            fake, [_cloudchanges_stream(hub_project_id="in-folder")]
        )

        self.assertIsNone(error)
        dd_request.assert_called_once()

    def test_non_canonical_subscription_is_skipped(self):
        fake = FakeGcloud()

        dd_request, messages, error = self.run_setup(
            fake, [_cloudchanges_stream(subscription_id="my-sub")]
        )

        self.assertIsNone(error)
        self.assertEqual(fake.commands, [])
        dd_request.assert_not_called()

    def test_unsupported_source_type_fails_the_stream(self):
        fake = FakeGcloud()

        dd_request, _, error = self.run_setup(
            fake, [_cloudchanges_stream(source={"type": "something_else"})]
        )

        self.assertIsNotNone(error)
        self.assertEqual(fake.started_with("asset feeds"), [])
        dd_request.assert_not_called()


class TestParsePubSubStreams(unittest.TestCase):
    def test_ignores_unknown_keys_and_missing_fields(self):
        streams = parse_pubsub_streams(
            [{"product": "cloudchanges", "hub_project_id": HUB, "future_field": 1}]
        )

        self.assertEqual(
            streams,
            [PubSubStream(product="cloudchanges", hub_project_id=HUB)],
        )

    def test_none_is_empty(self):
        self.assertEqual(parse_pubsub_streams(None), [])


if __name__ == "__main__":
    unittest.main()
