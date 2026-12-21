# Unless explicitly stated otherwise all files in this repository are licensed under the Apache-2 License.

# This product includes software developed at Datadog (https://www.datadoghq.com/) Copyright 2026 Datadog, Inc.

import socket
from unittest.mock import MagicMock
from urllib.error import HTTPError

from azure_agent_install_permissions.reporter import Reporter, Step


def test_status_api_errors_warn_once_and_keep_reporting(capsys):
    status = MagicMock()
    status.report.side_effect = HTTPError("url", 500, "Internal Server Error", None, None)
    reporter = Reporter("wf", status_reporter=status)
    with reporter.step(Step.LOGIN):
        pass
    reporter.done()

    assert status.report.call_count == 3
    assert capsys.readouterr().err.count("Couldn't report progress to Datadog") == 1


def test_status_api_timeout_stops_reporting(capsys):
    status = MagicMock()
    status.report.side_effect = socket.timeout("timed out")
    reporter = Reporter("wf", status_reporter=status)
    with reporter.step(Step.LOGIN):
        pass
    reporter.done()

    assert status.report.call_count == 1
    assert capsys.readouterr().err.count("Couldn't report progress to Datadog") == 1
