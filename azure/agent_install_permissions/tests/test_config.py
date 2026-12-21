# Unless explicitly stated otherwise all files in this repository are licensed under the Apache-2 License.

# This product includes software developed at Datadog (https://www.datadoghq.com/) Copyright 2026 Datadog, Inc.

import pytest

from az_shared.errors import InputParamValidationError
from azure_agent_install_permissions.config import parse_config, parse_subscriptions

SUB_A = "11111111-1111-1111-1111-111111111111"
SUB_B = "22222222-2222-2222-2222-222222222222"
CLIENT_ID = "33333333-3333-3333-3333-333333333333"
TENANT_ID = "44444444-4444-4444-4444-444444444444"


def _env(**overrides):
    env = {
        "CLIENT_ID": CLIENT_ID,
        "TENANT_ID": TENANT_ID,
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
    assert config.tenant_id == TENANT_ID
    assert config.subscriptions == [SUB_A, SUB_B]
    assert config.site == "datadoghq.com"
    assert config.workflow_id == "wf"


def test_parse_subscriptions_splits_dedupes_and_lowercases():
    assert parse_subscriptions(f" {SUB_A.upper()}, {SUB_B}\n{SUB_A} ") == [SUB_A, SUB_B]


@pytest.mark.parametrize("value", ["", " , ", "\n"])
def test_no_subscriptions_is_left_to_the_preflight_step(value):
    assert parse_config(_env(SUBSCRIPTIONS=value)).subscriptions == []


def test_reports_every_problem_at_once():
    with pytest.raises(InputParamValidationError) as e:
        parse_config(_env(CLIENT_ID="not-a-guid", DD_API_KEY="", SUBSCRIPTIONS=f"{SUB_A},bad"))
    message = str(e.value)
    assert "DD_API_KEY is required" in message
    assert "CLIENT_ID is not a valid ID" in message
    assert "SUBSCRIPTIONS" not in message


def test_keeps_tokens_that_are_not_subscription_ids():
    assert parse_config(_env(SUBSCRIPTIONS=f"{SUB_A} Bad")).subscriptions == [SUB_A, "bad"]


@pytest.mark.parametrize(
    "value, expected",
    [(TENANT_ID.upper(), TENANT_ID), ("Contoso.onmicrosoft.com", "contoso.onmicrosoft.com")],
)
def test_tenant_id_accepts_a_guid_or_a_domain(value, expected):
    assert parse_config(_env(TENANT_ID=value)).tenant_id == expected


@pytest.mark.parametrize("value", ["contoso/evil", "https://contoso.com", "contoso com"])
def test_invalid_tenant_id_is_an_error(value):
    with pytest.raises(InputParamValidationError, match="TENANT_ID is not a valid tenant ID or domain"):
        parse_config(_env(TENANT_ID=value))


def test_missing_tenant_id_is_an_error():
    with pytest.raises(InputParamValidationError, match="TENANT_ID is required"):
        parse_config(_env(TENANT_ID=""))
