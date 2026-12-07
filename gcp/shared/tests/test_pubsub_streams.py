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
    fetch_account_project_ids,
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


def _feed(name: str, topic: str) -> dict[str, Any]:
    return {"name": name, "feedOutputConfig": {"pubsubDestination": {"topic": topic}}}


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
    def run_setup(
        self,
        fake: FakeGcloud,
        streams,
        patch_status: int = 201,
        organizations: Optional[dict[str, str]] = None,
        scope: Optional[ConfigurationScope] = None,
        hub_project_ids: Optional[set[str]] = None,
    ):
        dd_request = Mock(return_value=(json.dumps({"data": {}}), patch_status))
        step_reporter = Mock()
        with patch("gcp_shared.pubsub_streams.try_gcloud", fake.try_gcloud), patch(
            "gcp_shared.pubsub_streams.gcloud", fake.gcloud
        ), patch("gcp_shared.pubsub_streams.dd_request", dd_request), patch(
            "gcp_shared.pubsub_streams.feed_organizations",
            return_value=organizations or {},
        ):
            error = None
            try:
                setup_pubsub_streams(
                    step_reporter,
                    streams,
                    SA_EMAIL,
                    ACCOUNT_ID,
                    scope or _scope(),
                    hub_project_ids,
                )
            except RuntimeError as e:
                error = e
        messages = [
            c.kwargs.get("message") or "" for c in step_reporter.report.call_args_list
        ]
        self.metadata = [
            c.kwargs.get("metadata") for c in step_reporter.report.call_args_list
            if c.kwargs.get("metadata")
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
                "asset feeds list --folder f1": _ok(
                    {"feeds": [_feed("folders/f1/feeds/export-asset-changes-to-datadog", "projects/x/topics/y")]}
                ),
                f"asset feeds list --project {HUB}": _ok(
                    {"feeds": [_feed("projects/1/feeds/export-asset-changes-to-datadog", TOPIC_PATH)]}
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

    def test_unsupported_source_type_is_skipped_before_creating_anything(self):
        fake = FakeGcloud()

        dd_request, messages, error = self.run_setup(
            fake, [_cloudchanges_stream(source={"type": "something_else"})]
        )

        self.assertIsNone(error)
        self.assertEqual(fake.commands, [])
        dd_request.assert_not_called()
        self.assertTrue(any("unsupported source type" in m for m in messages))

    def test_reuses_any_feed_that_already_publishes_to_the_topic(self):
        fake = FakeGcloud(
            {
                "asset feeds list --folder f1": _ok(
                    {"feeds": [_feed("folders/f1/feeds/datadog-resource-changes", TOPIC_PATH)]}
                ),
            }
        )

        dd_request, messages, error = self.run_setup(fake, [_cloudchanges_stream()])

        self.assertIsNone(error)
        self.assertEqual(
            [c for c in fake.started_with("asset feeds create") if "--folder f1" in c], []
        )
        self.assertTrue(any("Reusing asset feed 'datadog-resource-changes'" in m for m in messages))
        dd_request.assert_called_once()

    def test_two_feeds_to_the_topic_in_one_scope_are_reported_as_duplicates(self):
        fake = FakeGcloud(
            {
                f"asset feeds list --project {HUB}": _ok(
                    {
                        "feeds": [
                            _feed("projects/1/feeds/datadog-resource-changes", TOPIC_PATH),
                            _feed("projects/1/feeds/kevin_test_feed", TOPIC_PATH),
                        ]
                    }
                ),
            }
        )

        _, messages, error = self.run_setup(fake, [_cloudchanges_stream()])

        self.assertIsNone(error)
        self.assertIn(
            {
                "duplicate_asset_feeds": [
                    "projects/1/feeds/datadog-resource-changes",
                    "projects/1/feeds/kevin_test_feed",
                ]
            },
            self.metadata,
        )
        self.assertEqual(fake.started_with("asset feeds delete"), [])

    def test_organization_creates_one_feed_and_no_folder_or_project_feeds(self):
        fake = FakeGcloud()

        dd_request, _, error = self.run_setup(
            fake,
            [_cloudchanges_stream(source={"type": "asset_feed", "organization_id": "123"})],
            organizations={"123": "example.com"},
        )

        self.assertIsNone(error)
        self.assertEqual(
            fake.started_with("asset feeds create"),
            [
                "asset feeds create export-asset-changes-to-datadog --organization 123 "
                f"--billing-project {HUB} --pubsub-topic {TOPIC_PATH} --asset-types '.*' "
                "--content-type resource --quiet"
            ],
        )
        dd_request.assert_called_once()

    def test_organization_mode_warns_about_folder_and_project_feeds_to_the_topic(self):
        fake = FakeGcloud(
            {
                f"asset feeds list --project {HUB}": _ok(
                    {"feeds": [_feed("projects/1/feeds/export-asset-changes-to-datadog", TOPIC_PATH)]}
                ),
            }
        )

        _, messages, error = self.run_setup(
            fake,
            [_cloudchanges_stream(source={"type": "asset_feed", "organization_id": "123"})],
            organizations={"123": "example.com"},
        )

        self.assertIsNone(error)
        self.assertIn(
            {"duplicate_asset_feeds": ["projects/1/feeds/export-asset-changes-to-datadog"]},
            self.metadata,
        )
        self.assertTrue(any(m.startswith(f"Changes from project '{HUB}'") for m in messages))
        self.assertEqual(fake.started_with("asset feeds delete"), [])

    def test_folder_mode_does_not_look_for_organization_feeds(self):
        fake = FakeGcloud()

        _, _, error = self.run_setup(
            fake, [_cloudchanges_stream()], organizations={"123": "example.com"}
        )

        self.assertIsNone(error)
        self.assertEqual(fake.started_with("asset feeds list --organization"), [])

    def test_feed_listing_failure_falls_back_to_our_feed(self):
        fake = FakeGcloud(
            {
                "asset feeds list --folder f1": _fail("PERMISSION_DENIED"),
                "asset feeds describe export-asset-changes-to-datadog --folder f1": _ok(
                    _feed("folders/f1/feeds/export-asset-changes-to-datadog", TOPIC_PATH)
                ),
            }
        )

        dd_request, messages, error = self.run_setup(fake, [_cloudchanges_stream()])

        self.assertIsNone(error)
        self.assertEqual(
            [c for c in fake.started_with("asset feeds create") if "--folder f1" in c], []
        )
        self.assertTrue(
            any("Could not list the asset feeds in folder 'folder-one'" in m for m in messages)
        )
        self.assertTrue(
            any(
                "Reusing asset feed 'export-asset-changes-to-datadog' in folder 'folder-one'" in m
                for m in messages
            )
        )
        dd_request.assert_called_once()

    def test_feed_listing_failure_without_our_feed_creates_it(self):
        fake = FakeGcloud({"asset feeds list --folder f1": _fail("PERMISSION_DENIED")})

        dd_request, _, error = self.run_setup(fake, [_cloudchanges_stream()])

        self.assertIsNone(error)
        self.assertEqual(
            len([c for c in fake.started_with("asset feeds create") if "--folder f1" in c]), 1
        )
        dd_request.assert_called_once()

    def test_organization_the_user_cannot_use_is_skipped(self):
        for organization_id in ("999", "not-a-number"):
            with self.subTest(organization_id=organization_id):
                fake = FakeGcloud()

                dd_request, messages, error = self.run_setup(
                    fake,
                    [
                        _cloudchanges_stream(
                            source={"type": "asset_feed", "organization_id": organization_id}
                        )
                    ],
                    organizations={"123": "example.com"},
                )

                self.assertIsNone(error)
                self.assertEqual(fake.commands, [])
                dd_request.assert_not_called()
                self.assertTrue(any("organization" in m for m in messages))

    def test_failed_organization_feed_fails_the_stream(self):
        fake = FakeGcloud(
            {"asset feeds create": _fail("ERROR: PERMISSION_DENIED: cloudasset.feeds.create")}
        )

        dd_request, _, error = self.run_setup(
            fake,
            [_cloudchanges_stream(source={"type": "asset_feed", "organization_id": "123"})],
            organizations={"123": "example.com"},
        )

        self.assertIsNotNone(error)
        self.assertIn(
            {"skipped_asset_feed_scopes": ["organization 'example.com'"]}, self.metadata
        )
        dd_request.assert_not_called()

    def test_nested_selected_folder_gets_no_feed(self):
        inner = Folder(
            parent_id="f1", id="f2", name="inner", child_scopes=[_project("deep", "f2")]
        )
        scope = ConfigurationScope(
            projects=[_project(HUB)],
            folders=[
                Folder(parent_id="org", id="f1", name="outer", child_scopes=[inner]),
                # Sent again on its own, as a caller might.
                Folder(parent_id="f1", id="f2", name="inner"),
                # Its parent folder f3 is selected, but f4 is not in f3's child_scopes.
                Folder(parent_id="org", id="f3", name="other"),
                Folder(parent_id="f3", id="f4", name="other-child"),
            ],
        )
        fake = FakeGcloud()

        _, _, error = self.run_setup(fake, [_cloudchanges_stream()], scope=scope)

        self.assertIsNone(error)
        created = fake.started_with("asset feeds create")
        self.assertEqual(
            [c.split()[5] for c in created if "--folder" in c], ["f1", "f3"]
        )

    def test_standalone_hub_must_be_monitored_by_the_account(self):
        fake = FakeGcloud()

        dd_request, messages, error = self.run_setup(
            fake, [_cloudchanges_stream()], hub_project_ids={"some-other-project"}
        )

        self.assertIsNone(error)
        self.assertEqual(fake.commands, [])
        dd_request.assert_not_called()
        self.assertTrue(any("not monitored by this integration" in m for m in messages))

    def test_standalone_hub_outside_the_selection_is_fine_when_monitored(self):
        fake = FakeGcloud()

        dd_request, _, error = self.run_setup(
            fake,
            [_cloudchanges_stream(hub_project_id="monitored-hub")],
            hub_project_ids={"monitored-hub"},
        )

        self.assertIsNone(error)
        dd_request.assert_called_once()


class TestFetchAccountProjectIds(unittest.TestCase):
    @patch("gcp_shared.pubsub_streams.dd_request")
    def test_returns_the_accounts_accessible_projects(self, mock_dd_request):
        mock_dd_request.return_value = (
            json.dumps(
                {
                    "data": [
                        {"id": "other", "meta": {"accessible_projects": ["x"]}},
                        {"id": ACCOUNT_ID, "meta": {"accessible_projects": ["a", "b"]}},
                    ]
                }
            ),
            200,
        )

        self.assertEqual(fetch_account_project_ids(ACCOUNT_ID), {"a", "b"})

    @patch("gcp_shared.pubsub_streams.dd_request")
    def test_missing_account_explains_sts_requirement(self, mock_dd_request):
        mock_dd_request.return_value = (json.dumps({"data": []}), 200)

        with self.assertRaisesRegex(RuntimeError, "STS"):
            fetch_account_project_ids(ACCOUNT_ID)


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
