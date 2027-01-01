# Unless explicitly stated otherwise all files in this repository are licensed under the Apache-2 License.

# This product includes software developed at Datadog (https://www.datadoghq.com/) Copyright 2026 Datadog, Inc.

import json
import shlex
from unittest.mock import patch
from urllib.error import HTTPError

import pytest
from az_shared.errors import AzCliNotAuthenticatedError, RefreshTokenError

from azure_agent_install_permissions.constants import (
    CUSTOM_ROLE_ID,
    CUSTOM_ROLE_NAME,
    FALLBACK_ROLE_ID,
    FALLBACK_ROLE_NAME,
)
from azure_agent_install_permissions.errors import (
    NotSignedInError,
    ServicePrincipalAccessDeniedError,
    ServicePrincipalLookupError,
    ServicePrincipalNotFoundError,
    TenantNotFoundError,
    WrongTenantError,
)
from azure_agent_install_permissions.permissions import Permission
from azure_agent_install_permissions.preflight import (
    INVALID_SUBSCRIPTION_REASON,
    ServicePrincipal,
    SubscriptionAccess,
    check_subscription,
    check_subscriptions,
    check_tenant,
    find_service_principal,
    get_existing_role,
    resolve_tenant_id,
)

MODULE = "azure_agent_install_permissions.preflight"
SUB = "11111111-1111-1111-1111-111111111111"
TENANT = "44444444-4444-4444-4444-444444444444"


def _assignment(role_id: str, scope: str) -> dict:
    return {
        "properties": {
            "roleDefinitionId": f"/subscriptions/{SUB}/providers/Microsoft.Authorization/roleDefinitions/{role_id}",
            "scope": scope,
        }
    }


def _openid_issuer(tenant_id: str) -> tuple[str, int]:
    return json.dumps({"issuer": f"https://login.microsoftonline.com/{tenant_id}/v2.0"}), 200


@patch(f"{MODULE}.request")
def test_resolve_tenant_id_keeps_a_guid(request):
    assert resolve_tenant_id(TENANT.upper()) == TENANT
    request.assert_not_called()


@patch(f"{MODULE}.request", return_value=_openid_issuer(TENANT.upper()))
def test_resolve_tenant_id_resolves_a_domain(request):
    assert resolve_tenant_id("Contoso.onmicrosoft.com") == TENANT
    assert request.call_args.args[1] == (
        "https://login.microsoftonline.com/contoso.onmicrosoft.com/v2.0/.well-known/openid-configuration"
    )


@pytest.mark.parametrize("code", [400, 404])
def test_resolve_tenant_id_unknown_domain(code):
    with (
        patch(f"{MODULE}.request", side_effect=HTTPError("url", code, "error", None, None)),
        pytest.raises(TenantNotFoundError) as e,
    ):
        resolve_tenant_id("nope.example.com")
    assert e.value.user_action_message == (
        "Azure doesn't recognize the tenant nope.example.com configured for this app registration in Datadog. "
        "Correct it in the Datadog Azure integration. Then generate a new command in Datadog and run it."
    )


@pytest.mark.parametrize("code", [403, 429, 503])
def test_resolve_tenant_id_other_http_errors_do_not_blame_the_tenant(code):
    with (
        patch(f"{MODULE}.request", side_effect=HTTPError("url", code, "error", None, None)),
        pytest.raises(HTTPError),
    ):
        resolve_tenant_id("contoso.com")


@patch(f"{MODULE}.request", return_value=(json.dumps({"issuer": "https://elsewhere/"}), 200))
def test_resolve_tenant_id_unexpected_issuer(_request):
    with pytest.raises(TenantNotFoundError):
        resolve_tenant_id("contoso.com")


@pytest.mark.parametrize("configured", [TENANT, TENANT.upper()])
@patch(f"{MODULE}.check_login")
def test_check_tenant(check_login, configured):
    check_login.return_value = json.dumps({"tenantId": TENANT})
    assert check_tenant(configured) == TENANT


@patch(f"{MODULE}.request", return_value=_openid_issuer(TENANT))
@patch(f"{MODULE}.check_login")
def test_check_tenant_with_a_tenant_domain(check_login, _request):
    check_login.return_value = json.dumps({"tenantId": TENANT})
    assert check_tenant("contoso.onmicrosoft.com") == TENANT


@patch(f"{MODULE}.check_login")
def test_check_tenant_signed_in_to_another_tenant(check_login):
    check_login.return_value = json.dumps({"tenantId": "55555555-5555-5555-5555-555555555555"})
    with pytest.raises(WrongTenantError) as e:
        check_tenant(TENANT)
    assert f"az login --tenant {TENANT}" in e.value.user_action_message


@patch(f"{MODULE}.execute_json")
def test_find_service_principal(execute_json):
    execute_json.return_value = {"id": "sp-object-id", "displayName": "Datadog"}
    assert find_service_principal("client", TENANT) == ServicePrincipal("sp-object-id", "Datadog")


@patch(f"{MODULE}.execute_json")
def test_find_service_principal_missing_from_the_tenant(execute_json):
    execute_json.side_effect = RuntimeError("Service principal 'client' doesn't exist")
    with pytest.raises(ServicePrincipalNotFoundError) as e:
        find_service_principal("client", TENANT)
    assert e.value.user_action_message == (
        f"The app registration client wasn't found in Azure tenant {TENANT}. Check its client ID and tenant in the "
        "Datadog Azure integration. Then generate a new command in Datadog and run it."
    )


@pytest.mark.parametrize(
    "error, expected",
    [
        (
            RuntimeError(
                "stderr: ERROR: Insufficient privileges to complete the operation. Authorization_RequestDenied"
            ),
            ServicePrincipalAccessDeniedError,
        ),
        (RuntimeError("stderr: ERROR: (Weird) odd"), ServicePrincipalLookupError),
    ],
    ids=["denied", "other"],
)
@patch(f"{MODULE}.execute_json")
def test_find_service_principal_other_failures(execute_json, error, expected):
    execute_json.side_effect = error
    with pytest.raises(expected) as e:
        find_service_principal("client", TENANT)
    assert "wasn't found" not in e.value.user_action_message


@pytest.mark.parametrize(
    "assignments, expected",
    [
        ([], None),
        ([_assignment(CUSTOM_ROLE_ID, f"/subscriptions/{SUB}")], CUSTOM_ROLE_NAME),
        ([_assignment(FALLBACK_ROLE_ID, "/providers/Microsoft.Management/managementGroups/mg")], FALLBACK_ROLE_NAME),
        (
            [_assignment(FALLBACK_ROLE_ID, "/"), _assignment(CUSTOM_ROLE_ID, f"/subscriptions/{SUB}")],
            FALLBACK_ROLE_NAME,
        ),
        ([_assignment(CUSTOM_ROLE_ID, f"/subscriptions/{SUB}/resourceGroups/rg")], None),
        ([_assignment("acdd72a7-3385-48ef-bd42-f606fba81ae7", f"/subscriptions/{SUB}")], None),
    ],
    ids=["none", "custom", "fallback-inherited", "prefers-fallback", "resource-group-only", "other-role"],
)
@patch(f"{MODULE}.execute_json")
def test_get_existing_role(execute_json, assignments, expected):
    execute_json.return_value = assignments
    assert get_existing_role(SUB, "sp") == expected
    assert "assignedTo('sp')" in " ".join(shlex.split(str(execute_json.call_args[0][0])))


@patch(f"{MODULE}.get_existing_role", return_value=None)
@patch(
    f"{MODULE}.get_permissions",
    return_value=[Permission(["*/read", "Microsoft.Authorization/roleAssignments/write"], [])],
)
def test_check_subscription(_get_permissions, _get_existing_role):
    assert check_subscription(SUB, "sp") == SubscriptionAccess(True, False, None)


@patch(f"{MODULE}.get_permissions")
def test_check_subscription_unreadable(get_permissions):
    get_permissions.side_effect = RuntimeError(
        'Command failed: az rest\nstdout: \nstderr: ERROR: Not Found({"error":{"code":"SubscriptionNotFound",'
        '"message":"The subscription could not be found."}})'
    )
    access = check_subscription(SUB, "sp")
    assert not access.can_assign_roles
    assert access.error == "not visible to you in this tenant"


@patch(f"{MODULE}.get_permissions")
def test_check_subscription_not_a_subscription_id(get_permissions):
    assert check_subscription("not-a-guid", "sp") == SubscriptionAccess(False, False, None, INVALID_SUBSCRIPTION_REASON)
    get_permissions.assert_not_called()


@patch(f"{MODULE}.get_existing_role", side_effect=RuntimeError("boom"))
@patch(f"{MODULE}.get_permissions", return_value=[Permission(["*"], [])])
def test_check_subscription_existing_role_unreadable(_get_permissions, _get_existing_role):
    assert check_subscription(SUB, "sp") == SubscriptionAccess(True, True, None)


@patch(f"{MODULE}.check_subscription", side_effect=lambda s, _p: SubscriptionAccess(s == "b", False, None))
def test_check_subscriptions_keeps_order(_check):
    assert list(check_subscriptions(["c", "a", "b"], "sp")) == ["c", "a", "b"]


@patch(f"{MODULE}.get_permissions", side_effect=RefreshTokenError("AADSTS700082"))
def test_an_expired_sign_in_ends_the_check_instead_of_failing_each_subscription(_get_permissions):
    with pytest.raises(RefreshTokenError):
        check_subscriptions([SUB], "sp")


@patch(f"{MODULE}.check_login", side_effect=AzCliNotAuthenticatedError("Command failed: az account show"))
def test_check_tenant_says_how_to_sign_in_without_raw_cli_output(_check_login):
    with pytest.raises(NotSignedInError) as e:
        check_tenant(TENANT)
    assert e.value.user_action_message == (
        "You're not signed in to Azure. Run `az login`. Then generate a new command in Datadog and run it."
    )
