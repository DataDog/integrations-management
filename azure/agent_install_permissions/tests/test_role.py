# Unless explicitly stated otherwise all files in this repository are licensed under the Apache-2 License.

# This product includes software developed at Datadog (https://www.datadoghq.com/) Copyright 2026 Datadog, Inc.

import json
import shlex
import subprocess
import threading
from unittest.mock import MagicMock, patch

import pytest
from az_shared.errors import AccessError, RateLimitExceededError, RefreshTokenError

from azure_agent_install_permissions.constants import (
    CUSTOM_ROLE_ACTIONS,
    CUSTOM_ROLE_DESCRIPTION,
    CUSTOM_ROLE_ID,
    CUSTOM_ROLE_NAME,
)
from azure_agent_install_permissions.errors import (
    CustomRoleNameConflictError,
    RoleWriteDeniedError,
    SharedRoleWriteDeniedError,
)
from azure_agent_install_permissions.role import (
    confirm_fallback,
    covered_subscriptions,
    ensure_custom_role,
    get_role_definition,
    has_needed_actions,
    wait_for_role_definition,
)

MODULE = "azure_agent_install_permissions.role"
SUB_A = "11111111-1111-1111-1111-111111111111"
SUB_B = "22222222-2222-2222-2222-222222222222"
SUB_OLD = "33333333-3333-3333-3333-333333333333"


def _definition(scopes: list[str], actions: list[str] = CUSTOM_ROLE_ACTIONS, **properties) -> dict:
    return {
        "name": CUSTOM_ROLE_ID,
        "properties": {
            "roleName": CUSTOM_ROLE_NAME,
            "description": CUSTOM_ROLE_DESCRIPTION,
            "permissions": [{"actions": actions, "notActions": [], "dataActions": [], "notDataActions": []}],
            "assignableScopes": scopes,
            **properties,
        },
    }


def _put_body(execute: MagicMock) -> dict:
    cmd = execute.call_args[0][0]
    assert cmd[cmd.index("--method") + 1] == "put"
    return json.loads(shlex.split(cmd[cmd.index("--body") + 1])[0])


@patch(f"{MODULE}.wait_for_role_definition", return_value=[])
@patch(f"{MODULE}.execute")
@patch(f"{MODULE}.get_role_definition", return_value=None)
def test_creates_role(_find, execute, wait):
    result = ensure_custom_role([SUB_A, SUB_B])
    assert result == "created"
    body = _put_body(execute)["properties"]
    assert body["roleName"] == CUSTOM_ROLE_NAME
    assert body["description"] == CUSTOM_ROLE_DESCRIPTION
    assert body["permissions"] == [
        {"actions": CUSTOM_ROLE_ACTIONS, "notActions": [], "dataActions": [], "notDataActions": []}
    ]
    assert body["assignableScopes"] == [f"/subscriptions/{SUB_A}", f"/subscriptions/{SUB_B}"]
    assert f"/subscriptions/{SUB_A}/providers/Microsoft.Authorization/roleDefinitions/{CUSTOM_ROLE_ID}" in str(
        execute.call_args[0][0]
    )
    wait.assert_called_once()


@patch(f"{MODULE}.wait_for_role_definition", return_value=[])
@patch(f"{MODULE}.execute")
@patch(f"{MODULE}.get_role_definition")
def test_updates_role_keeping_earlier_scopes(find, execute, _wait):
    find.return_value = _definition([f"/subscriptions/{SUB_OLD}", f"/subscriptions/{SUB_A.upper()}"])
    result = ensure_custom_role([SUB_A, SUB_B])
    assert result == "updated"
    assert _put_body(execute)["properties"]["assignableScopes"] == [
        f"/subscriptions/{SUB_OLD}",
        f"/subscriptions/{SUB_A.upper()}",
        f"/subscriptions/{SUB_B}",
    ]


@patch(f"{MODULE}.wait_for_role_definition", return_value=[])
@patch(f"{MODULE}.execute")
@patch(f"{MODULE}.get_role_definition")
def test_updates_role_with_outdated_actions(find, execute, _wait):
    find.return_value = _definition([f"/subscriptions/{SUB_A}"], actions=CUSTOM_ROLE_ACTIONS[:3])
    assert ensure_custom_role([SUB_A]) == "updated"
    assert _put_body(execute)["properties"]["permissions"][0]["actions"] == CUSTOM_ROLE_ACTIONS


@patch(f"{MODULE}.wait_for_role_definition", return_value=[])
@patch(f"{MODULE}.execute")
@patch(f"{MODULE}.get_role_definition")
def test_unchanged_role_is_not_written(find, execute, wait):
    find.return_value = _definition([f"/subscriptions/{SUB_A}", f"/subscriptions/{SUB_B}"])
    assert ensure_custom_role([SUB_A]) == "unchanged"
    execute.assert_not_called()
    wait.assert_not_called()


@patch(f"{MODULE}.execute", side_effect=RuntimeError("stderr: (RoleDefinitionWithSameNameExists) taken"))
@patch(f"{MODULE}.get_role_definition", return_value=None)
def test_name_conflict(_find, _execute):
    with pytest.raises(CustomRoleNameConflictError):
        ensure_custom_role([SUB_A])


@pytest.mark.parametrize(
    "drift",
    [
        {"roleName": "Renamed"},
        {"description": "Old description"},
        {
            "permissions": [
                {"actions": CUSTOM_ROLE_ACTIONS, "dataActions": ["Microsoft.Compute/virtualMachines/login/action"]}
            ]
        },
        {"permissions": [{"actions": CUSTOM_ROLE_ACTIONS, "notDataActions": ["x"]}]},
        {"permissions": [{"actions": CUSTOM_ROLE_ACTIONS, "notActions": ["x"]}]},
    ],
    ids=["role-name", "description", "data-actions", "not-data-actions", "not-actions"],
)
@patch(f"{MODULE}.wait_for_role_definition", return_value=[])
@patch(f"{MODULE}.execute")
@patch(f"{MODULE}.get_role_definition")
def test_updates_role_with_any_drift(find, execute, _wait, drift):
    find.return_value = _definition([f"/subscriptions/{SUB_A}"], **drift)
    assert ensure_custom_role([SUB_A]) == "updated"
    assert _put_body(execute)["properties"] == _definition([f"/subscriptions/{SUB_A}"])["properties"] | {
        "type": "CustomRole"
    }


@patch(f"{MODULE}.get_role_definition", return_value=None)
@patch(f"{MODULE}.execute", side_effect=AccessError("(AuthorizationFailed) denied"))
def test_write_denied(_execute, _find):
    with pytest.raises(RoleWriteDeniedError):
        ensure_custom_role([SUB_A])


@patch(f"{MODULE}.execute")
@patch(f"{MODULE}.execute_json", side_effect=AccessError("(AuthorizationFailed) denied"))
def test_read_denied_writes_nothing(_execute_json, execute):
    with pytest.raises(AccessError):
        ensure_custom_role([SUB_A])
    execute.assert_not_called()


@pytest.mark.parametrize(
    "detail",
    [
        f"however the linked subscription '{SUB_OLD}' was not found. ",
        "however, it does not have permission to perform action 'Microsoft.Authorization/roleDefinitions/write' "
        f"on the linked scope(s) '/subscriptions/{SUB_OLD}' or the linked scope(s) are invalid.",
    ],
)
@patch(f"{MODULE}.get_role_definition", return_value=_definition([f"/subscriptions/{SUB_OLD}"]))
def test_write_denied_by_another_admins_subscription(_find, detail):
    stderr = (
        'ERROR: Forbidden({"error":{"code":"LinkedAuthorizationFailed","message":"The client has permission to perform '
        f"action 'Microsoft.Authorization/roleDefinitions/write' on scope '/subscriptions/{SUB_A}/providers/"
        f"Microsoft.Authorization/roleDefinitions/{CUSTOM_ROLE_ID}', {detail}\"}}}})"
    )
    failure = subprocess.CalledProcessError(1, "az", stderr=stderr)
    with (
        patch("az_shared.execute_cmd.subprocess.run", side_effect=failure),
        pytest.raises(SharedRoleWriteDeniedError) as error,
    ):
        ensure_custom_role([SUB_A])
    assert error.value.reason == f"it also covers subscriptions you can't manage ({SUB_OLD})"


@patch(f"{MODULE}.execute_json", return_value=_definition([f"/subscriptions/{SUB_OLD}"]))
def test_get_role_definition_reads_across_the_tenant(execute_json):
    assert get_role_definition() == _definition([f"/subscriptions/{SUB_OLD}"])
    url = shlex.split(str(execute_json.call_args[0][0]))[-1]
    assert url == (
        f"https://management.azure.com/providers/Microsoft.Authorization/roleDefinitions/{CUSTOM_ROLE_ID}"
        "?api-version=2022-04-01"
    )


@patch(f"{MODULE}.execute_json", side_effect=RuntimeError("stderr: (RoleDefinitionDoesNotExist) not found"))
def test_get_role_definition_absent(_execute_json):
    assert get_role_definition() is None


@pytest.mark.parametrize(
    "error",
    [RateLimitExceededError("throttled"), AccessError("(AuthorizationFailed) denied"), RuntimeError("boom")],
    ids=["throttled", "denied", "other"],
)
def test_get_role_definition_raises_anything_but_absent(error):
    with patch(f"{MODULE}.execute_json", side_effect=error), pytest.raises(type(error)):
        get_role_definition()


@patch(f"{MODULE}.execute_json", return_value=None)
def test_get_role_definition_rejects_an_empty_response(_execute_json):
    with pytest.raises(RuntimeError):
        get_role_definition()


@patch(f"{MODULE}.get_role_definition")
def test_wait_for_role_definition_polls_until_ready(get_role_definition):
    get_role_definition.side_effect = [None, {}, {"name": CUSTOM_ROLE_ID}]
    sleep = MagicMock()
    wait_for_role_definition([SUB_A], sleep=sleep, clock=lambda: 0)
    assert sleep.call_count == 2


@patch(f"{MODULE}.get_role_definition")
def test_wait_for_role_definition_returns_what_is_still_missing_after_the_timeout(get_role_definition):
    get_role_definition.side_effect = lambda sub: {"name": CUSTOM_ROLE_ID} if sub == SUB_A else None
    now = [0]
    sleep = MagicMock(side_effect=lambda _: now.__setitem__(0, 1000))
    assert wait_for_role_definition([SUB_A, SUB_B], sleep=sleep, clock=lambda: now[0]) == [SUB_B]


@patch(f"{MODULE}.get_role_definition")
def test_wait_for_role_definition_starts_no_read_after_the_timeout(get_role_definition):
    now = [0]
    get_role_definition.side_effect = lambda _sub: now.__setitem__(0, 1000)
    with patch("azure_agent_install_permissions.parallel.MAX_AZ_WORKERS", 1):
        assert wait_for_role_definition([SUB_A, SUB_B], sleep=MagicMock(), clock=lambda: now[0]) == [SUB_A, SUB_B]
    get_role_definition.assert_called_once_with(SUB_A)


@patch(f"{MODULE}.get_role_definition")
def test_wait_for_role_definition_reads_in_parallel(get_role_definition):
    both_reading = threading.Barrier(2, timeout=5)
    get_role_definition.side_effect = lambda _sub: both_reading.wait() is not None and {"name": CUSTOM_ROLE_ID}
    now = [0]
    sleep = MagicMock(side_effect=lambda _: now.__setitem__(0, 1000))
    assert wait_for_role_definition([SUB_A, SUB_B], sleep=sleep, clock=lambda: now[0]) == []
    assert get_role_definition.call_count == 2


@patch(f"{MODULE}.wait_for_role_definition", return_value=[SUB_B])
@patch(f"{MODULE}.execute")
@patch(f"{MODULE}.get_role_definition", return_value=None)
def test_role_slow_to_appear_only_warns(_find, _execute, _wait, capsys):
    assert ensure_custom_role([SUB_A, SUB_B]) == "created"
    assert f"isn't visible yet on {SUB_B}. Trying to grant it anyway." in capsys.readouterr().out


@pytest.mark.parametrize(
    "answer, expected",
    [("y", True), ("YES\n", True), ("", False), ("n", False), ("sure", False), (None, None)],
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


@patch(f"{MODULE}.get_role_definition")
def test_wait_treats_a_failed_read_as_not_visible_yet(get_role_definition):
    get_role_definition.side_effect = [RateLimitExceededError("throttled"), {"name": "role"}]
    assert wait_for_role_definition([SUB_A], sleep=lambda _: None) == []


@patch(f"{MODULE}.get_role_definition", side_effect=RefreshTokenError("AADSTS700082"))
def test_wait_stops_when_the_sign_in_expired(_get_role_definition):
    with pytest.raises(RefreshTokenError):
        wait_for_role_definition([SUB_A], sleep=lambda _: None)


@pytest.mark.parametrize(
    "permissions, expected",
    [
        ([{"actions": CUSTOM_ROLE_ACTIONS}], True),
        ([{"actions": ["Microsoft.Compute/*"], "notActions": None}], True),
        ([{"actions": CUSTOM_ROLE_ACTIONS[1:]}], False),
        ([{"actions": CUSTOM_ROLE_ACTIONS, "notActions": ["Microsoft.Compute/virtualMachines/read"]}], False),
        ([], False),
    ],
    ids=["exact", "wildcard", "missing", "not-action", "none"],
)
def test_has_needed_actions(permissions, expected):
    assert has_needed_actions(_definition([], permissions=permissions)) is expected


def test_role_description_says_it_runs_commands():
    assert "Microsoft.Compute/virtualMachines/runCommand/action" in CUSTOM_ROLE_ACTIONS
    assert CUSTOM_ROLE_DESCRIPTION == (
        "Lets Datadog install, update and remove the Datadog Agent VM extension, and run commands, on virtual machines."
    )


def test_covered_subscriptions_ignores_case():
    assert covered_subscriptions(_definition([f"/subscriptions/{SUB_A.upper()}"]), [SUB_A, SUB_B]) == [SUB_A]


@pytest.mark.parametrize("stdin", [None, MagicMock(isatty=lambda: False)], ids=["closed", "pipe"])
def test_confirm_fallback_without_a_terminal_does_not_ask(stdin, capsys):
    with (
        patch(f"{MODULE}.sys.stdin", stdin),
        patch("builtins.input") as input_,
        patch("builtins.open", side_effect=AssertionError("opened a file")),
    ):
        assert confirm_fallback([SUB_A]) is None
    input_.assert_not_called()
    assert "No terminal to confirm with" in capsys.readouterr().out


@pytest.mark.parametrize("typed, expected", [("y", True), (EOFError, None)])
def test_confirm_fallback_reads_the_terminal(typed, expected):
    with (
        patch(f"{MODULE}.sys.stdin", MagicMock(isatty=lambda: True)),
        patch("builtins.input", side_effect=[typed]),
    ):
        assert confirm_fallback([SUB_A]) is expected
