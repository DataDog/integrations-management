# Unless explicitly stated otherwise all files in this repository are licensed under the Apache-2 License.

# This product includes software developed at Datadog (https://www.datadoghq.com/) Copyright 2026 Datadog, Inc.

from unittest.mock import patch

import pytest

from azure_agent_install_permissions.constants import ASSIGN_ROLES_ACTION, CREATE_ROLES_ACTION
from azure_agent_install_permissions.permissions import Permission, allows, get_permissions

# notActions as on the built-in roles, abbreviated to the parts that matter here.
OWNER = Permission(["*"], [])
CONTRIBUTOR = Permission(["*"], ["Microsoft.Authorization/*/Delete", "Microsoft.Authorization/*/Write"])
USER_ACCESS_ADMIN = Permission(["*/read", "Microsoft.Authorization/*"], [])
RBAC_ADMIN = Permission(["*/read", "Microsoft.Authorization/roleAssignments/write"], [])
READER = Permission(["*/read"], [])


@pytest.mark.parametrize(
    "permissions, can_assign, can_create",
    [
        ([OWNER], True, True),
        ([USER_ACCESS_ADMIN], True, True),
        ([CONTRIBUTOR], False, False),
        ([RBAC_ADMIN], True, False),
        ([READER], False, False),
        ([READER, RBAC_ADMIN], True, False),
        ([], False, False),
    ],
)
def test_allows(permissions, can_assign, can_create):
    assert allows(permissions, ASSIGN_ROLES_ACTION) is can_assign
    assert allows(permissions, CREATE_ROLES_ACTION) is can_create


def test_matching_ignores_case():
    assert Permission(["microsoft.authorization/ROLEASSIGNMENTS/*"], []).allows(ASSIGN_ROLES_ACTION)


@patch("azure_agent_install_permissions.permissions.execute_json")
def test_get_permissions(execute_json):
    execute_json.return_value = [{"actions": ["*"], "notActions": ["Microsoft.Authorization/*/Write"]}, {}]
    assert get_permissions("/subscriptions/s") == [
        Permission(["*"], ["Microsoft.Authorization/*/Write"]),
        Permission([], []),
    ]
    assert "/subscriptions/s/providers/Microsoft.Authorization/permissions" in str(execute_json.call_args[0][0])
