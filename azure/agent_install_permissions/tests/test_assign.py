# Unless explicitly stated otherwise all files in this repository are licensed under the Apache-2 License.

# This product includes software developed at Datadog (https://www.datadoghq.com/) Copyright 2026 Datadog, Inc.

from unittest.mock import MagicMock, patch

import pytest
from az_shared.errors import AccessError

from azure_agent_install_permissions.assign import (
    ALREADY_ASSIGNED,
    DENIED_REASON,
    FAILED,
    GRANTED,
    ROLE_NOT_READY_RETRIES,
    AssignmentResult,
    AssignmentTarget,
    assign_role,
    assign_roles,
)
from azure_agent_install_permissions.constants import CUSTOM_ROLE_ID, CUSTOM_ROLE_NAME

MODULE = "azure_agent_install_permissions.assign"
SUB = "11111111-1111-1111-1111-111111111111"
TARGET = AssignmentTarget(CUSTOM_ROLE_NAME, CUSTOM_ROLE_ID)


def _cli_error(stderr: str) -> RuntimeError:
    return RuntimeError(f"Command failed: az role assignment create\nstdout: \nstderr: {stderr}\naz version:\n{{}}")


@patch(f"{MODULE}.execute")
def test_grants(execute):
    assert assign_role(SUB, "sp", TARGET) == AssignmentResult(GRANTED, CUSTOM_ROLE_NAME)
    cmd = str(execute.call_args[0][0])
    assert "--assignee-object-id sp" in cmd
    assert "--assignee-principal-type ServicePrincipal" in cmd
    assert f"--scope /subscriptions/{SUB}" in cmd
    assert f"/subscriptions/{SUB}/providers/Microsoft.Authorization/roleDefinitions/{CUSTOM_ROLE_ID}" in cmd


@patch(f"{MODULE}.execute", side_effect=_cli_error("(RoleAssignmentExists) The role assignment already exists."))
def test_existing_assignment_counts_as_already_assigned(_execute):
    assert assign_role(SUB, "sp", TARGET).result == ALREADY_ASSIGNED


@pytest.mark.parametrize("code", ["RoleDefinitionDoesNotExist", "PrincipalNotFound"])
@patch(f"{MODULE}.execute")
def test_retries_while_role_or_principal_is_not_ready(execute, code):
    execute.side_effect = [_cli_error(f"({code}) not found"), ""]
    sleep = MagicMock()
    assert assign_role(SUB, "sp", TARGET, sleep=sleep).result == GRANTED
    sleep.assert_called_once()


@pytest.mark.parametrize("code", ["RoleDefinitionDoesNotExist", "PrincipalNotFound"])
def test_gives_up_when_role_or_principal_never_appears(code):
    sleep = MagicMock()
    with patch(f"{MODULE}.execute", side_effect=_cli_error(f"({code}) not found")) as execute:
        result = assign_role(SUB, "sp", TARGET, sleep=sleep)
    assert result.result == FAILED
    assert "try again in a few minutes" in result.error
    assert execute.call_count == ROLE_NOT_READY_RETRIES
    assert sleep.call_count == ROLE_NOT_READY_RETRIES - 1


@patch(f"{MODULE}.execute", side_effect=_cli_error("ERROR: (LinkedAuthorizationFailed) blocked by a condition"))
def test_failure_keeps_azure_reason_only(_execute):
    result = assign_role(SUB, "sp", TARGET)
    assert result == AssignmentResult(FAILED, CUSTOM_ROLE_NAME, "LinkedAuthorizationFailed: blocked by a condition")


@patch(f"{MODULE}.execute")
def test_partial_failure_across_subscriptions(execute):
    def fake_execute(cmd):
        if "/subscriptions/bad" in str(cmd):
            raise AccessError(f"Insufficient permissions to access resource when executing '{cmd}'")
        return ""

    execute.side_effect = fake_execute
    results = assign_roles({"good": TARGET, "bad": TARGET}, "sp")
    assert list(results) == ["good", "bad"]
    assert results["good"].result == GRANTED
    assert results["bad"].result == FAILED
    assert results["bad"].error == DENIED_REASON


def test_to_metadata():
    assert AssignmentResult(GRANTED, "r").to_metadata() == {"result": "granted", "role": "r"}
    assert AssignmentResult(FAILED, None, "why").to_metadata() == {"result": "failed", "role": None, "error": "why"}
