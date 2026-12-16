# Unless explicitly stated otherwise all files in this repository are licensed under the Apache-2 License.

# This product includes software developed at Datadog (https://www.datadoghq.com/) Copyright 2026 Datadog, Inc.

import json
import shlex
from unittest.mock import patch

import pytest

from azure_agent_install_permissions.constants import (
    CUSTOM_ROLE_ID,
    CUSTOM_ROLE_NAME,
    FALLBACK_ROLE_ID,
    FALLBACK_ROLE_NAME,
)
from azure_agent_install_permissions.errors import ServicePrincipalNotFoundError
from azure_agent_install_permissions.permissions import Permission
from azure_agent_install_permissions.preflight import (
    ServicePrincipal,
    SubscriptionAccess,
    check_subscription,
    check_subscriptions,
    find_service_principal,
    get_existing_role,
)

MODULE = "azure_agent_install_permissions.preflight"
SUB = "11111111-1111-1111-1111-111111111111"


def _assignment(role_id: str, scope: str) -> dict:
    return {
        "properties": {
            "roleDefinitionId": f"/subscriptions/{SUB}/providers/Microsoft.Authorization/roleDefinitions/{role_id}",
            "scope": scope,
        }
    }


@patch(f"{MODULE}.execute_json")
@patch(f"{MODULE}.check_login")
def test_find_service_principal(check_login, execute_json):
    check_login.return_value = json.dumps({"tenantId": "tenant"})
    execute_json.return_value = {"id": "sp-object-id", "displayName": "Datadog"}
    assert find_service_principal("client") == ServicePrincipal("sp-object-id", "Datadog", "tenant")


@patch(f"{MODULE}.execute_json")
@patch(f"{MODULE}.check_login")
def test_find_service_principal_in_wrong_tenant(check_login, execute_json):
    check_login.return_value = json.dumps({"tenantId": "tenant"})
    execute_json.side_effect = RuntimeError("Service principal 'client' doesn't exist")
    with pytest.raises(ServicePrincipalNotFoundError) as e:
        find_service_principal("client")
    assert "az login --tenant" in e.value.user_action_message


@pytest.mark.parametrize(
    "assignments, expected",
    [
        ([], None),
        ([_assignment(CUSTOM_ROLE_ID, f"/subscriptions/{SUB}")], CUSTOM_ROLE_NAME),
        ([_assignment(FALLBACK_ROLE_ID, "/providers/Microsoft.Management/managementGroups/mg")], FALLBACK_ROLE_NAME),
        ([_assignment(FALLBACK_ROLE_ID, "/"), _assignment(CUSTOM_ROLE_ID, f"/subscriptions/{SUB}")], CUSTOM_ROLE_NAME),
        ([_assignment(CUSTOM_ROLE_ID, f"/subscriptions/{SUB}/resourceGroups/rg")], None),
        ([_assignment("acdd72a7-3385-48ef-bd42-f606fba81ae7", f"/subscriptions/{SUB}")], None),
    ],
    ids=["none", "custom", "fallback-inherited", "prefers-custom", "resource-group-only", "other-role"],
)
@patch(f"{MODULE}.execute_json")
def test_get_existing_role(execute_json, assignments, expected):
    execute_json.return_value = assignments
    assert get_existing_role(SUB, "sp") == expected
    assert "assignedTo('sp')" in " ".join(shlex.split(str(execute_json.call_args[0][0])))


@patch(f"{MODULE}.get_existing_role", return_value=None)
@patch(f"{MODULE}.get_permissions", return_value=[Permission(["*/read", "Microsoft.Authorization/roleAssignments/write"], [])])
def test_check_subscription(_get_permissions, _get_existing_role):
    assert check_subscription(SUB, "sp") == SubscriptionAccess(True, False, None)


@patch(f"{MODULE}.get_permissions", side_effect=RuntimeError("boom"))
def test_check_subscription_unreadable(_get_permissions):
    access = check_subscription(SUB, "sp")
    assert not access.can_assign_roles
    assert "boom" in access.error


@patch(f"{MODULE}.get_existing_role", side_effect=RuntimeError("boom"))
@patch(f"{MODULE}.get_permissions", return_value=[Permission(["*"], [])])
def test_check_subscription_existing_role_unreadable(_get_permissions, _get_existing_role):
    assert check_subscription(SUB, "sp") == SubscriptionAccess(True, True, None)


@patch(f"{MODULE}.check_subscription", side_effect=lambda s, _p: SubscriptionAccess(s == "b", False, None))
def test_check_subscriptions_keeps_order(_check):
    assert list(check_subscriptions(["c", "a", "b"], "sp")) == ["c", "a", "b"]
