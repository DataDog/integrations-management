# Unless explicitly stated otherwise all files in this repository are licensed under the Apache-2 License.

# This product includes software developed at Datadog (https://www.datadoghq.com/) Copyright 2026 Datadog, Inc.

import json
import shlex
from unittest.mock import MagicMock, patch

import pytest

from azure_agent_install_permissions.constants import CUSTOM_ROLE_ACTIONS, CUSTOM_ROLE_ID, CUSTOM_ROLE_NAME
from azure_agent_install_permissions.errors import CustomRoleNameConflictError
from azure_agent_install_permissions.role import (
    confirm_fallback,
    ensure_custom_role,
    find_role_definition,
    wait_for_role_definition,
)

MODULE = "azure_agent_install_permissions.role"
SUB_A = "11111111-1111-1111-1111-111111111111"
SUB_B = "22222222-2222-2222-2222-222222222222"
SUB_OLD = "33333333-3333-3333-3333-333333333333"


def _definition(scopes: list[str], actions: list[str] = CUSTOM_ROLE_ACTIONS) -> dict:
    return {
        "name": CUSTOM_ROLE_ID,
        "properties": {
            "roleName": CUSTOM_ROLE_NAME,
            "permissions": [{"actions": actions, "notActions": []}],
            "assignableScopes": scopes,
        },
    }


def _put_body(execute: MagicMock) -> dict:
    cmd = execute.call_args[0][0]
    assert cmd[cmd.index("--method") + 1] == "put"
    return json.loads(shlex.split(cmd[cmd.index("--body") + 1])[0])


@patch(f"{MODULE}.wait_for_role_definition")
@patch(f"{MODULE}.execute")
@patch(f"{MODULE}.find_role_definition", return_value=None)
def test_creates_role(_find, execute, wait):
    result = ensure_custom_role([SUB_A, SUB_B], "tenant")
    assert result.result == "created"
    body = _put_body(execute)["properties"]
    assert body["roleName"] == CUSTOM_ROLE_NAME
    assert body["permissions"] == [{"actions": CUSTOM_ROLE_ACTIONS, "notActions": []}]
    assert body["assignableScopes"] == [f"/subscriptions/{SUB_A}", f"/subscriptions/{SUB_B}"]
    assert f"/subscriptions/{SUB_A}/providers/Microsoft.Authorization/roleDefinitions/{CUSTOM_ROLE_ID}" in str(
        execute.call_args[0][0]
    )
    wait.assert_called_once()


@patch(f"{MODULE}.wait_for_role_definition")
@patch(f"{MODULE}.execute")
@patch(f"{MODULE}.find_role_definition")
def test_updates_role_keeping_earlier_scopes(find, execute, _wait):
    find.return_value = _definition([f"/subscriptions/{SUB_OLD}", f"/subscriptions/{SUB_A.upper()}"])
    result = ensure_custom_role([SUB_A, SUB_B], "tenant")
    assert result.result == "updated"
    assert _put_body(execute)["properties"]["assignableScopes"] == [
        f"/subscriptions/{SUB_OLD}",
        f"/subscriptions/{SUB_A.upper()}",
        f"/subscriptions/{SUB_B}",
    ]


@patch(f"{MODULE}.wait_for_role_definition")
@patch(f"{MODULE}.execute")
@patch(f"{MODULE}.find_role_definition")
def test_updates_role_with_outdated_actions(find, execute, _wait):
    find.return_value = _definition([f"/subscriptions/{SUB_A}"], actions=CUSTOM_ROLE_ACTIONS[:3])
    assert ensure_custom_role([SUB_A], "tenant").result == "updated"
    assert _put_body(execute)["properties"]["permissions"][0]["actions"] == CUSTOM_ROLE_ACTIONS


@patch(f"{MODULE}.wait_for_role_definition")
@patch(f"{MODULE}.execute")
@patch(f"{MODULE}.find_role_definition")
def test_unchanged_role_is_not_written(find, execute, wait):
    find.return_value = _definition([f"/subscriptions/{SUB_A}", f"/subscriptions/{SUB_B}"])
    assert ensure_custom_role([SUB_A], "tenant").result == "unchanged"
    execute.assert_not_called()
    wait.assert_not_called()


@patch(f"{MODULE}.execute", side_effect=RuntimeError("stderr: (RoleDefinitionWithSameNameExists) taken"))
@patch(f"{MODULE}.find_role_definition", return_value=None)
def test_name_conflict(_find, _execute):
    with pytest.raises(CustomRoleNameConflictError):
        ensure_custom_role([SUB_A], "tenant")


@patch(f"{MODULE}.list_tenant_subscriptions", return_value=[SUB_A, SUB_OLD])
@patch(f"{MODULE}.get_role_definition")
def test_find_role_definition_looks_at_other_subscriptions(get_role_definition, _list):
    earlier = _definition([f"/subscriptions/{SUB_OLD}"])
    get_role_definition.side_effect = lambda s: earlier if s == SUB_OLD else None
    assert find_role_definition([SUB_A, SUB_B], "tenant") == earlier
    assert sorted(c[0][0] for c in get_role_definition.call_args_list) == sorted([SUB_A, SUB_B, SUB_OLD])


@patch(f"{MODULE}.list_tenant_subscriptions")
@patch(f"{MODULE}.get_role_definition", return_value=_definition([f"/subscriptions/{SUB_A}"]))
def test_find_role_definition_stops_at_target_subscriptions(_get, list_tenant_subscriptions):
    assert find_role_definition([SUB_A], "tenant")
    list_tenant_subscriptions.assert_not_called()


@patch(f"{MODULE}.get_role_definition")
def test_wait_for_role_definition_polls_until_ready(get_role_definition):
    get_role_definition.side_effect = [None, {}, {"name": CUSTOM_ROLE_ID}]
    sleep = MagicMock()
    wait_for_role_definition([SUB_A], sleep=sleep, clock=lambda: 0)
    assert sleep.call_count == 2


@patch(f"{MODULE}.get_role_definition", return_value=None)
def test_wait_for_role_definition_times_out(_get):
    times = iter([0, 0, 1000])
    with pytest.raises(TimeoutError):
        wait_for_role_definition([SUB_A], sleep=MagicMock(), clock=lambda: next(times))


@pytest.mark.parametrize(
    "answer, expected",
    [("y", True), ("YES\n", True), ("", False), ("n", False), ("sure", False), (None, False)],
)
def test_confirm_fallback(answer, expected, capsys):
    prompts = []

    def read_answer(prompt):
        prompts.append(prompt)
        return answer

    assert confirm_fallback([SUB_A], read_answer=read_answer) is expected
    out = capsys.readouterr().out
    assert SUB_A in out
    assert "deleting" in out
    assert prompts[0].rstrip().endswith("[y/N]")
