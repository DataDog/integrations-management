# Unless explicitly stated otherwise all files in this repository are licensed under the Apache-2 License.

# This product includes software developed at Datadog (https://www.datadoghq.com/) Copyright 2026 Datadog, Inc.

import subprocess

import pytest
from az_shared.errors import AccessError, RateLimitExceededError

from azure_agent_install_permissions.errors import (
    ADMIN_HINT,
    ROLE_COVERAGE_HINT,
    SHARED_ROLE_HINT,
    TENANT_ROLE_HINT,
    FallbackDeclinedError,
    ServicePrincipalAccessDeniedError,
    describe_error,
    format_failures,
)


def _from_cli(stderr: str, error_type: type = RuntimeError) -> Exception:
    """An error raised like the shared az helper does: the command line in the message, stderr on the cause."""
    try:
        try:
            raise subprocess.CalledProcessError(1, "az", "", stderr)
        except subprocess.CalledProcessError as cause:
            raise error_type("Command failed: az role assignment create --assignee-object-id sp") from cause
    except Exception as e:
        return e


@pytest.mark.parametrize(
    "stderr, expected",
    [
        (
            'ERROR: Not Found({"error":{"code":"SubscriptionNotFound","message":"The subscription could not be found."}})',
            "not visible to you in this tenant",
        ),
        (
            "ERROR: (RequestDisallowedByPolicy) Resource was disallowed by policy.",
            "blocked by an Azure Policy assignment",
        ),
        ("ERROR: (Weird) Something odd happened.\nCode: Weird", "Weird: Something odd happened"),
        ("ERROR: something without a code\nmore", "something without a code"),
        (
            "ERROR: Subscription '11111111-1111-1111-1111-111111111111' not found. Check the spelling and casing and try again.",
            "not visible to you in this tenant",
        ),
        (
            'ERROR: Unauthorized({"error":{"code":"InvalidAuthenticationTokenTenant","message":"The access token is '
            "from the wrong issuer 'https://sts.windows.net/aaaa/'. It must match the tenant "
            "'https://sts.windows.net/bbbb/' associated with this subscription.\"}})",
            "not visible to you in this tenant",
        ),
    ],
    ids=["known-json", "known-cli", "unknown-code", "no-code", "cli-subscription-not-found", "other-tenant"],
)
def test_describe_error(stderr, expected):
    assert describe_error(_from_cli(stderr)) == expected


def test_describe_error_never_includes_the_command():
    assert "az role assignment" not in describe_error(_from_cli("ERROR: (Weird) odd"))


def test_describe_error_denied():
    error = _from_cli("ERROR: (AuthorizationFailed) The client does not have authorization", AccessError)
    assert describe_error(error, denied="no permission") == "no permission"


def test_describe_error_throttled():
    assert "throttling" in describe_error(RateLimitExceededError("Rate limit exceeded."))


def test_describe_error_truncates():
    assert len(describe_error(_from_cli("ERROR: " + "x" * 1000))) == 300


def test_describe_error_subscription_in_another_tenant_is_not_a_permission_problem():
    stderr = 'ERROR: Unauthorized({"error":{"code":"InvalidAuthenticationTokenTenant","message":"wrong issuer"}})'
    assert describe_error(_from_cli(stderr, AccessError)) == "not visible to you in this tenant"


@pytest.mark.parametrize("count, suffix", [(5, "s4 (no)"), (6, "s4 (no); and 1 more")])
def test_format_failures_lists_the_first_five(count, suffix):
    text = format_failures({f"s{i}": "no" for i in range(count)})
    assert text.startswith("s0 (no); s1 (no)")
    assert text.endswith(suffix)


@pytest.mark.parametrize("reason", [None, "it also covers others"])
def test_declined_fallback_lists_the_first_five_subscriptions(reason):
    message = FallbackDeclinedError([f"s{i}" for i in range(7)], role_reason=reason).user_action_message
    assert "s0, s1, s2, s3, s4 and 2 more" in message


@pytest.mark.parametrize(
    "message",
    [
        ADMIN_HINT,
        SHARED_ROLE_HINT,
        ROLE_COVERAGE_HINT,
        TENANT_ROLE_HINT,
        ServicePrincipalAccessDeniedError("client").user_action_message,
    ],
    ids=["admin", "shared-role", "role-coverage", "tenant-role", "app-registration-denied"],
)
def test_someone_else_is_asked_to_run_their_own_command(message):
    assert "to open the Azure install page in Datadog and run their own command." in message
    assert message.count("Don't share yours: it contains your Datadog keys.") == 1
    assert "to run it" not in message
    assert "enerate a new command" not in message
