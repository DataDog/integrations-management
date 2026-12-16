# Unless explicitly stated otherwise all files in this repository are licensed under the Apache-2 License.

# This product includes software developed at Datadog (https://www.datadoghq.com/) Copyright 2026 Datadog, Inc.

import pytest

from az_shared.errors import InputParamValidationError
from azure_agent_install_permissions.config import parse_config, parse_subscriptions

SUB_A = "11111111-1111-1111-1111-111111111111"
SUB_B = "22222222-2222-2222-2222-222222222222"
CLIENT_ID = "33333333-3333-3333-3333-333333333333"


def _env(**overrides):
    env = {
        "CLIENT_ID": CLIENT_ID,
        "SUBSCRIPTIONS": f"{SUB_A},{SUB_B}",
        "DD_API_KEY": "api",
        "DD_APP_KEY": "app",
        "DD_SITE": "datadoghq.com",
        "WORKFLOW_ID": "wf",
    }
    env.update(overrides)
    return env


def test_parse_config():
    config = parse_config(_env())
    assert config.client_id == CLIENT_ID
    assert config.subscriptions == [SUB_A, SUB_B]
    assert config.site == "datadoghq.com"
    assert config.workflow_id == "wf"


def test_parse_subscriptions_splits_dedupes_and_lowercases():
    assert parse_subscriptions(f" {SUB_A.upper()}, {SUB_B}\n{SUB_A} ") == [SUB_A, SUB_B]


def test_missing_subscriptions_is_an_error():
    with pytest.raises(InputParamValidationError, match="SUBSCRIPTIONS is required"):
        parse_config(_env(SUBSCRIPTIONS=""))


def test_reports_every_problem_at_once():
    with pytest.raises(InputParamValidationError) as e:
        parse_config(_env(CLIENT_ID="not-a-guid", DD_API_KEY="", SUBSCRIPTIONS=f"{SUB_A},bad"))
    message = str(e.value)
    assert "DD_API_KEY is required" in message
    assert "CLIENT_ID is not a valid ID" in message
    assert "invalid subscription IDs: bad" in message
