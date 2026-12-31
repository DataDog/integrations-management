# Unless explicitly stated otherwise all files in this repository are licensed under the Apache-2 License.

# This product includes software developed at Datadog (https://www.datadoghq.com/) Copyright 2026 Datadog, Inc.

import socket
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError

import pytest
from az_shared.script_status import Status

from azure_agent_install_permissions.reporter import (
    CANCELLED_MESSAGE,
    WORKFLOW_TYPE,
    PageStatusReporter,
    Reporter,
    Step,
)


def test_status_api_errors_warn_once_and_keep_reporting(capsys):
    status = MagicMock()
    status.report.side_effect = HTTPError("url", 500, "Internal Server Error", None, None)
    reporter = Reporter("wf", status_reporter=status)
    with reporter.step(Step.LOGIN):
        pass
    reporter.done("Done")

    assert status.report.call_count == 3
    assert capsys.readouterr().err.count("Couldn't report progress to Datadog") == 1


def test_status_api_timeout_only_skips_in_progress_reports(capsys):
    status = MagicMock()
    status.report.side_effect = socket.timeout("timed out")
    reporter = Reporter("wf", status_reporter=status)
    with reporter.step(Step.LOGIN):
        pass
    with pytest.raises(ValueError), reporter.step(Step.PREFLIGHT):
        raise ValueError("boom")
    reporter.done("Done")

    assert [c.args[:2] for c in status.report.call_args_list] == [
        ("login", Status.IN_PROGRESS),
        ("login", Status.FINISHED),
        ("preflight", Status.FAILED),
        ("done", Status.FINISHED),
    ]
    assert capsys.readouterr().err.count("Couldn't report progress to Datadog") == 1


def test_messages_are_sentences():
    status = MagicMock()
    reporter = Reporter("wf", status_reporter=status)
    with reporter.step(Step.LOGIN) as outcome:
        outcome.message = "Signed in"
    try:
        with reporter.step(Step.PREFLIGHT):
            raise ValueError("boom")
    except ValueError:
        pass

    messages = [c[0][2] for c in status.report.call_args_list]
    assert messages == [
        "Checking your Azure sign-in...",
        "Signed in",
        "Checking the app registration and subscriptions...",
        "Something went wrong: boom. Generate a new command in Datadog and run it to try again.",
    ]


@pytest.mark.parametrize(
    ("status", "sent"),
    [
        (Status.IN_PROGRESS, "in_progress"),
        (Status.FINISHED, "finished"),
        (Status.FAILED, "failed"),
        (Status.CANCELLED, "cancelled"),
        (Status.WARN, "warning"),
        (Status.USER_ACTIONABLE_ERROR, "user_actionable_error"),
    ],
)
def test_sends_statuses_the_datadog_page_reads(status, sent):
    with patch("az_shared.script_status.dd_request") as dd_request:
        PageStatusReporter(WORKFLOW_TYPE, "wf").report("role", status, "message", {"k": "v"})

    body = dd_request.call_args[0][2]
    assert body["data"]["attributes"] == {"status": sent, "step": "role", "message": "message", "metadata": {"k": "v"}}


def test_reporter_uses_the_page_statuses_by_default():
    assert isinstance(Reporter("wf").status, PageStatusReporter)


def test_interrupt_during_the_in_progress_report_is_still_reported_as_cancelled():
    status = MagicMock()
    status.report.side_effect = [KeyboardInterrupt, None]
    with pytest.raises(KeyboardInterrupt), Reporter("wf", status_reporter=status).step(Step.LOGIN):
        pass
    assert status.report.call_args.args[:3] == ("login", Status.CANCELLED, CANCELLED_MESSAGE)
