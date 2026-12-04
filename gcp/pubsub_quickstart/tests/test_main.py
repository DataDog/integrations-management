# Unless explicitly stated otherwise all files in this repository are licensed under the Apache-2 License.

# This product includes software developed at Datadog (https://www.datadoghq.com/) Copyright 2025 Datadog, Inc.

import os
import unittest
from contextlib import contextmanager
from typing import Any
from unittest.mock import Mock, patch

from gcp_pubsub_quickstart.main import WORKFLOW_TYPE, main

ENV = {
    "DD_API_KEY": "x",
    "DD_APP_KEY": "y",
    "DD_SITE": "datad0g.com",
    "WORKFLOW_ID": "11111111-1111-1111-1111-111111111111",
}


@contextmanager
def _step_ctx(step_reporter, step_id, failures):
    try:
        yield step_reporter
    except Exception as e:
        failures[step_id] = e
        raise


def _selections(**overrides: Any) -> dict[str, Any]:
    selections = {
        "service_account_email": "sa@hub.iam.gserviceaccount.com",
        "service_account_reference_id": "account-ref-id",
        "projects": [
            {
                "parent_id": "org",
                "id": "hub",
                "name": "hub",
                "is_already_monitored": True,
            }
        ],
        "folders": [],
        "pubsub_streams": [
            {
                "product": "cloudchanges",
                "hub_project_id": "hub",
                "source": {"type": "asset_feed"},
            }
        ],
    }
    selections.update(overrides)
    return selections


class TestMain(unittest.TestCase):
    def setUp(self):
        self.fetch_projects = lambda reference_id: {"hub", "other-monitored"}

    def run_main(self, selections, valid_workflow=True):
        step_reporter = Mock()
        failures: dict[str, Exception] = {}
        workflow_reporter = Mock()
        workflow_reporter.is_valid_workflow_id.return_value = valid_workflow
        workflow_reporter.is_scopes_step_already_completed.return_value = True
        workflow_reporter.receive_user_selections.return_value = selections
        workflow_reporter.report_step.side_effect = lambda step_id: _step_ctx(
            step_reporter, step_id, failures
        )

        with patch("gcp_pubsub_quickstart.main.signal.signal"), patch(
            "gcp_pubsub_quickstart.main.WorkflowReporter",
            return_value=workflow_reporter,
        ) as mock_reporter_cls, patch(
            "gcp_pubsub_quickstart.main.setup_pubsub_streams"
        ) as mock_setup, patch(
            "gcp_pubsub_quickstart.main.fetch_account_project_ids",
            side_effect=self.fetch_projects,
        ), patch.dict(os.environ, ENV, clear=True):
            error = None
            try:
                main()
            except (RuntimeError, SystemExit) as e:
                error = e

        steps = [c.args[0] for c in workflow_reporter.report_step.call_args_list]
        return mock_reporter_cls, mock_setup, steps, failures, error

    def test_sets_up_streams_for_the_existing_account(self):
        mock_reporter_cls, mock_setup, steps, _, error = self.run_main(_selections())

        self.assertIsNone(error)
        mock_reporter_cls.assert_called_once_with(ENV["WORKFLOW_ID"], WORKFLOW_TYPE)
        self.assertEqual(steps, ["scopes", "selections", "create_pubsub_streams"])
        args = mock_setup.call_args.args
        self.assertEqual(args[1][0].product, "cloudchanges")
        self.assertEqual(args[2], "sa@hub.iam.gserviceaccount.com")
        self.assertEqual(args[3], "account-ref-id")
        self.assertEqual([p.id for p in args[4].projects], ["hub"])
        self.assertEqual(
            mock_setup.call_args.kwargs["hub_project_ids"], {"hub", "other-monitored"}
        )

    def test_unknown_account_fails_the_selections_step(self):
        def fetch_projects(reference_id):
            raise RuntimeError("Datadog GCP account 'account-ref-id' was not found")

        self.fetch_projects = fetch_projects

        _, mock_setup, steps, failures, error = self.run_main(_selections())

        self.assertIsInstance(error, RuntimeError)
        self.assertIn("selections", failures)
        self.assertNotIn("create_pubsub_streams", steps)
        mock_setup.assert_not_called()

    def test_missing_account_fails_the_selections_step(self):
        for missing in ("service_account_email", "service_account_reference_id"):
            with self.subTest(missing=missing):
                _, mock_setup, steps, failures, error = self.run_main(
                    _selections(**{missing: ""})
                )

                self.assertIsInstance(error, RuntimeError)
                self.assertIn("selections", failures)
                self.assertNotIn("create_pubsub_streams", steps)
                mock_setup.assert_not_called()

    def test_no_stream_fails_the_selections_step(self):
        _, mock_setup, _, failures, error = self.run_main(_selections(pubsub_streams=[]))

        self.assertIsInstance(error, RuntimeError)
        self.assertIn("selections", failures)
        mock_setup.assert_not_called()

    def test_reused_workflow_id_exits(self):
        _, mock_setup, steps, _, error = self.run_main(
            _selections(), valid_workflow=False
        )

        self.assertIsInstance(error, SystemExit)
        self.assertEqual(steps, [])
        mock_setup.assert_not_called()


if __name__ == "__main__":
    unittest.main()
