# Unless explicitly stated otherwise all files in this repository are licensed under the Apache-2 License.

# This product includes software developed at Datadog (https://www.datadoghq.com/) Copyright 2026 Datadog, Inc.

"""End-to-end flow of run(), with Azure calls replaced and the status API recorded."""

import logging
import os
import re
import signal
import socket
import sys
from unittest.mock import MagicMock, patch

import pytest
from az_shared.errors import AccessError, RefreshTokenError
from az_shared.logs import log as shared_log
from az_shared.script_status import Status
from common.datadog_validation import InvalidAPIKeyError, InvalidAppKeyError

from azure_agent_install_permissions.assign import ALREADY_ASSIGNED, FAILED, GRANTED, AssignmentResult
from azure_agent_install_permissions.config import Config
from azure_agent_install_permissions.constants import (
    CUSTOM_ROLE_ACTIONS,
    CUSTOM_ROLE_NAME,
    FALLBACK_ROLE_ID,
    FALLBACK_ROLE_NAME,
)
from azure_agent_install_permissions.errors import (
    FallbackDeclinedError,
    NoSubscriptionGrantedError,
    NoSubscriptionsError,
    NoUsableSubscriptionError,
    DONT_SHARE,
    ROLE_COVERAGE_HINT,
    TENANT_ROLE_HINT,
    RoleMissingActionsError,
    RoleSetupError,
    RoleWriteDeniedError,
    ServicePrincipalNotFoundError,
    SharedRoleWriteDeniedError,
)
from azure_agent_install_permissions.main import (
    HTTP_TIMEOUT_SECONDS,
    KEYS_UNVERIFIED_WARNING,
    ROLE_UNCHECKED,
    _check_datadog_keys,
    _print_summary,
    main,
    run,
)
from azure_agent_install_permissions.preflight import ServicePrincipal, SubscriptionAccess
from azure_agent_install_permissions.reporter import Reporter

MODULE = "azure_agent_install_permissions.main"
SUB_A = "11111111-1111-1111-1111-111111111111"
SUB_B = "22222222-2222-2222-2222-222222222222"
SUB_C = "33333333-3333-3333-3333-333333333333"

CAN_CREATE = SubscriptionAccess(True, True, None)
CAN_ONLY_ASSIGN = SubscriptionAccess(True, False, None)
CANNOT_ASSIGN = SubscriptionAccess(False, False, None)


def _config(subscriptions):
    return Config("client", "tenant", subscriptions, "api", "app", "datadoghq.com", "wf")


def _role(subscriptions, actions=CUSTOM_ROLE_ACTIONS, description=""):
    return {
        "properties": {
            "description": description,
            "permissions": [{"actions": actions, "notActions": []}],
            "assignableScopes": [f"/subscriptions/{s}" for s in subscriptions],
        }
    }


class Flow:
    """Patches Azure calls for one run() and records what was reported."""

    def __init__(self, access, confirm=False, role_result="created", assign_result=None, existing=None):
        self.access = access
        self.status = MagicMock()
        self.reporter = Reporter("wf", status_reporter=self.status)
        self.confirm = MagicMock(return_value=confirm)
        self.get_role_definition = MagicMock(return_value=existing)
        self.ensure_custom_role = MagicMock(return_value=role_result)
        self.assign_roles = MagicMock(
            side_effect=assign_result
            or (lambda targets, _sp: {s: AssignmentResult(GRANTED, t.role_name) for s, t in targets.items()})
        )

    def run(self):
        with (
            patch(f"{MODULE}.check_tenant", return_value="tenant"),
            patch(f"{MODULE}.find_service_principal", return_value=ServicePrincipal("sp", "Datadog")),
            patch(f"{MODULE}.check_subscriptions", return_value=self.access),
            patch(f"{MODULE}.get_role_definition", self.get_role_definition),
            patch(f"{MODULE}.ensure_custom_role", self.ensure_custom_role),
            patch(f"{MODULE}.assign_roles", self.assign_roles),
        ):
            try:
                return run(_config(list(self.access)), self.reporter, confirm=self.confirm)
            finally:
                self._check_nobody_else_runs_this_command()

    def _check_nobody_else_runs_this_command(self):
        """The command holds the user's Datadog keys, so anyone else has to run their own."""
        for call in self.status.report.call_args_list:
            message = call.args[2]
            asks = len(re.findall(r"\bask (?:an|someone)\b", message, re.IGNORECASE))
            assert message.count("run their own command") == asks, message
            assert message.count(DONT_SHARE) == min(asks, 1), message

    def message(self, step):
        return [c[0][2] for c in self.status.report.call_args_list if c[0][0] == step][-1]

    def final(self, step):
        """The last (status, metadata) reported for a step."""
        calls = [c for c in self.status.report.call_args_list if c[0][0] == step]
        assert calls, f"{step} was never reported"
        args = calls[-1][0]
        return args[1], (args[3] if len(args) > 3 else None)

    def reported_steps(self):
        return [c[0][0] for c in self.status.report.call_args_list]

    def targets(self):
        return {s: t.role_name for s, t in self.assign_roles.call_args[0][0].items()}


def test_happy_path_grants_custom_role():
    flow = Flow({SUB_A: CAN_CREATE, SUB_B: CAN_CREATE})
    results = flow.run()

    assert {s: r.result for s, r in results.items()} == {SUB_A: GRANTED, SUB_B: GRANTED}
    flow.ensure_custom_role.assert_called_once_with([SUB_A, SUB_B], None)
    flow.confirm.assert_not_called()
    status, metadata = flow.final("role")
    assert status == Status.FINISHED
    assert metadata["custom_role"]["name"] == CUSTOM_ROLE_NAME
    assert metadata["custom_role"]["result"] == "created"
    assert "fallback_role" not in metadata
    assert flow.final("assign") == (
        Status.FINISHED,
        {"subscriptions": {s: {"result": GRANTED, "role": CUSTOM_ROLE_NAME} for s in (SUB_A, SUB_B)}},
    )
    assert flow.final("done")[0] == Status.FINISHED
    assert [s for s in dict.fromkeys(flow.reported_steps())] == ["login", "preflight", "role", "assign", "done"]
    assert flow.message("login") == "Signed in to Azure tenant tenant"
    assert flow.message("preflight") == "Datadog has or can be given access on 2 of 2 subscriptions"
    assert flow.message("role") == f"{CUSTOM_ROLE_NAME} role ready"
    assert flow.message("assign") == "Datadog has access on 2 of 2 subscriptions."
    assert flow.message("done") == "Datadog can install the Agent on VMs in 2 subscription(s)"


def test_rerun_with_role_updated_reports_updated():
    flow = Flow({SUB_A: CAN_CREATE}, role_result="updated")
    flow.run()
    assert flow.final("role")[1]["custom_role"]["result"] == "updated"


def test_already_assigned_subscription_is_skipped():
    flow = Flow({SUB_A: SubscriptionAccess(True, True, CUSTOM_ROLE_NAME), SUB_B: CAN_CREATE})
    results = flow.run()

    assert flow.targets() == {SUB_B: CUSTOM_ROLE_NAME}
    flow.ensure_custom_role.assert_called_once_with([SUB_B, SUB_A], None)
    assert results[SUB_A] == AssignmentResult(ALREADY_ASSIGNED, CUSTOM_ROLE_NAME)


def test_everything_already_assigned_needs_no_role_changes():
    flow = Flow({SUB_A: SubscriptionAccess(False, False, FALLBACK_ROLE_NAME)})
    results = flow.run()

    flow.ensure_custom_role.assert_not_called()
    flow.confirm.assert_not_called()
    assert results[SUB_A].result == ALREADY_ASSIGNED
    assert flow.final("role")[0] == Status.FINISHED
    assert flow.message("role") == f"Datadog already has {FALLBACK_ROLE_NAME} on every subscription"
    assert flow.final("done")[0] == Status.FINISHED


def test_nothing_to_change_where_the_user_can_grant_access():
    flow = Flow({SUB_A: SubscriptionAccess(True, False, CUSTOM_ROLE_NAME), SUB_B: CANNOT_ASSIGN})
    flow.run()

    flow.ensure_custom_role.assert_not_called()
    assert flow.final("role")[0] == Status.FINISHED
    assert flow.message("role") == "Datadog already has access everywhere you can grant it"


def test_preflight_fails_when_user_cannot_assign_anywhere():
    flow = Flow({SUB_A: CANNOT_ASSIGN, SUB_B: SubscriptionAccess(False, False, None, "unreadable")})
    with pytest.raises(NoUsableSubscriptionError):
        flow.run()

    status, metadata = flow.final("preflight")
    assert status == Status.USER_ACTIONABLE_ERROR
    assert metadata["subscriptions"][SUB_A]["can_assign_roles"] is False
    message = flow.status.report.call_args_list[-1][0][2]
    assert f"{SUB_A} (you can't assign roles here)" in message
    assert f"{SUB_B} (unreadable)" in message
    assert message.endswith(
        "Ask an Owner or User Access Administrator on these subscriptions to open the Azure install page in Datadog and run "
        "their own command. Don't share yours: it contains your Datadog keys."
    )
    assert "role" not in flow.reported_steps()
    assert "done" not in flow.reported_steps()


def test_fallback_accepted_grants_vm_contributor():
    flow = Flow({SUB_A: CAN_ONLY_ASSIGN}, confirm=True)
    results = flow.run()

    flow.confirm.assert_called_once_with([SUB_A])
    flow.ensure_custom_role.assert_not_called()
    assert flow.targets() == {SUB_A: FALLBACK_ROLE_NAME}
    assert flow.final("role")[1] == {
        "fallback_role": {"name": FALLBACK_ROLE_NAME, "role_definition_id": FALLBACK_ROLE_ID, "subscriptions": [SUB_A]}
    }
    assert results[SUB_A] == AssignmentResult(GRANTED, FALLBACK_ROLE_NAME)
    assert flow.final("role")[0] == Status.WARN
    assert flow.message("role") == (
        f"Using {FALLBACK_ROLE_NAME} on 1 subscription(s): you can't create custom roles. "
        "It grants more than Datadog needs."
    )


def test_fallback_declined_with_nothing_else_stops():
    flow = Flow({SUB_A: CAN_ONLY_ASSIGN}, confirm=False)
    with pytest.raises(FallbackDeclinedError):
        flow.run()

    assert flow.final("role")[0] == Status.USER_ACTIONABLE_ERROR
    flow.assign_roles.assert_not_called()
    assert "done" not in flow.reported_steps()


def test_fallback_declined_still_grants_custom_role_elsewhere():
    flow = Flow({SUB_A: CAN_CREATE, SUB_B: CAN_ONLY_ASSIGN}, confirm=False)
    results = flow.run()

    assert flow.targets() == {SUB_A: CUSTOM_ROLE_NAME}
    assert results[SUB_B].result == FAILED
    assert "chose not to use" in results[SUB_B].error
    assert flow.final("role")[0] == Status.WARN
    assert flow.message("role") == (
        f"You can't create custom roles and chose not to use {FALLBACK_ROLE_NAME} on 1 subscription(s). "
        "Ask an Owner or User Access Administrator on these subscriptions to open the Azure install page in Datadog and run "
        "their own command. Don't share yours: it contains your Datadog keys."
    )
    assert flow.final("assign")[0] == Status.WARN
    assert flow.final("done")[0] == Status.FINISHED


def test_mixed_custom_and_fallback():
    flow = Flow({SUB_A: CAN_CREATE, SUB_B: CAN_ONLY_ASSIGN}, confirm=True)
    flow.run()

    assert flow.targets() == {SUB_A: CUSTOM_ROLE_NAME, SUB_B: FALLBACK_ROLE_NAME}
    metadata = flow.final("role")[1]
    assert metadata["custom_role"]["subscriptions"] == [SUB_A]
    assert metadata["fallback_role"]["subscriptions"] == [SUB_B]


def test_partial_failure_reports_warn_with_per_subscription_results():
    def assign(targets, _sp):
        return {
            SUB_A: AssignmentResult(GRANTED, CUSTOM_ROLE_NAME),
            SUB_B: AssignmentResult(FAILED, CUSTOM_ROLE_NAME, "(RequestDisallowedByPolicy) denied"),
        }

    flow = Flow({SUB_A: CAN_CREATE, SUB_B: CAN_CREATE, SUB_C: CANNOT_ASSIGN}, assign_result=assign)
    flow.run()

    status, metadata = flow.final("assign")
    assert status == Status.WARN
    assert metadata["subscriptions"][SUB_A]["result"] == GRANTED
    assert metadata["subscriptions"][SUB_B]["error"] == "(RequestDisallowedByPolicy) denied"
    assert metadata["subscriptions"][SUB_C]["result"] == FAILED
    assert "assign roles" in metadata["subscriptions"][SUB_C]["error"]
    assert flow.message("assign") == (
        f"Datadog has access on 1 of 3 subscriptions. Couldn't grant on: {SUB_B} ((RequestDisallowedByPolicy) denied); "
        f"{SUB_C} (you can't assign roles here)."
    )
    assert flow.final("done")[0] == Status.FINISHED


def test_every_assignment_failing_is_an_error():
    def assign(targets, _sp):
        return {s: AssignmentResult(FAILED, CUSTOM_ROLE_NAME, "denied") for s in targets}

    flow = Flow({SUB_A: CAN_CREATE}, assign_result=assign)
    with pytest.raises(NoSubscriptionGrantedError):
        flow.run()

    status, metadata = flow.final("assign")
    assert status == Status.USER_ACTIONABLE_ERROR
    assert metadata["subscriptions"][SUB_A]["error"] == "denied"
    assert flow.message("assign") == (
        f"Granted on 0 of 1 subscriptions. Couldn't grant on: {SUB_A} (denied). "
        "Fix the problems listed, then generate a new command in Datadog and run it."
    )
    assert "done" not in flow.reported_steps()


def test_role_failure_with_nothing_else_stops():
    flow = Flow({SUB_A: CAN_CREATE})
    flow.ensure_custom_role.side_effect = RuntimeError("stderr: ERROR: (InternalServerError) boom")
    with pytest.raises(RoleSetupError):
        flow.run()
    assert flow.final("role")[0] == Status.USER_ACTIONABLE_ERROR
    flow.assign_roles.assert_not_called()


@pytest.mark.parametrize("answer", [True, False])
def test_role_read_denied_offers_vm_contributor(answer):
    denied = AccessError("Insufficient permissions when executing 'az rest -u x'")
    flow = Flow({SUB_A: CAN_CREATE}, confirm=answer)
    flow.get_role_definition.side_effect = denied
    if answer:
        flow.run()
        assert flow.targets() == {SUB_A: FALLBACK_ROLE_NAME}
        assert flow.message("role") == (
            f"Using {FALLBACK_ROLE_NAME} on 1 subscription(s): you can't read the {CUSTOM_ROLE_NAME} role across "
            "the tenant. "
            "It grants more than Datadog needs."
        )
    else:
        with pytest.raises(FallbackDeclinedError):
            flow.run()
        assert flow.message("role") == (
            f"You can't use the {CUSTOM_ROLE_NAME} custom role on {SUB_A}: you can't read it across the tenant. "
            f"Also, you chose not to use {FALLBACK_ROLE_NAME} instead. {TENANT_ROLE_HINT}"
        )
    flow.confirm.assert_called_once_with([SUB_A])
    flow.ensure_custom_role.assert_not_called()
    assert "az rest" not in flow.message("role")


def test_unexpected_error_marks_step_failed():
    flow = Flow({SUB_A: CAN_CREATE})
    flow.assign_roles.side_effect = ValueError("boom")
    with pytest.raises(ValueError):
        flow.run()
    assert flow.final("assign")[0] == Status.FAILED


def test_drift_is_repaired_when_every_subscription_already_has_the_role():
    flow = Flow({SUB_A: SubscriptionAccess(True, True, CUSTOM_ROLE_NAME)}, role_result="updated")
    results = flow.run()

    flow.ensure_custom_role.assert_called_once_with([SUB_A], None)
    assert flow.final("role")[1]["custom_role"]["result"] == "updated"
    assert results[SUB_A].result == ALREADY_ASSIGNED
    flow.assign_roles.assert_called_once_with({}, "sp")


def test_drift_is_not_repaired_where_the_user_cannot_write_the_role():
    flow = Flow({SUB_A: SubscriptionAccess(True, False, CUSTOM_ROLE_NAME)})
    flow.run()
    flow.ensure_custom_role.assert_not_called()


@pytest.mark.parametrize("answer, expected", [(True, GRANTED), (False, FAILED)])
def test_role_write_denied_offers_vm_contributor(answer, expected):
    flow = Flow({SUB_A: CAN_CREATE, SUB_B: SubscriptionAccess(True, True, CUSTOM_ROLE_NAME)}, confirm=answer)
    flow.ensure_custom_role.side_effect = RoleWriteDeniedError("denied")
    results = flow.run()

    flow.confirm.assert_called_once_with([SUB_A])
    assert results[SUB_A].result == expected
    assert results[SUB_B].result == ALREADY_ASSIGNED
    assert flow.final("role")[0] == Status.WARN
    if answer:
        assert flow.targets() == {SUB_A: FALLBACK_ROLE_NAME}
    assert flow.final("done")[0] == Status.FINISHED


@pytest.mark.parametrize("answer, expected", [(True, GRANTED), (False, FAILED), (None, FAILED)])
def test_role_shared_with_unmanaged_subscriptions_says_who_can_run_it(answer, expected, capsys):
    holds_role = SubscriptionAccess(False, False, CUSTOM_ROLE_NAME)
    flow = Flow({SUB_A: CAN_CREATE, SUB_B: holds_role}, confirm=answer)
    flow.ensure_custom_role.side_effect = SharedRoleWriteDeniedError("denied", [SUB_C])
    results = flow.run()

    flow.confirm.assert_called_once_with([SUB_A])
    assert results[SUB_A].result == expected
    assert f"it also covers subscriptions you can't manage ({SUB_C})" in flow.message("role")
    assert "can't create custom roles" not in flow.message("role")
    assert ("Ask someone who can create custom roles on all" in flow.message("role")) == (not answer)
    assert "Ask someone who can create custom roles on all" in capsys.readouterr().out


def test_role_shared_with_unmanaged_subscriptions_stops_when_nothing_is_granted():
    flow = Flow({SUB_A: CAN_CREATE}, confirm=False)
    flow.ensure_custom_role.side_effect = SharedRoleWriteDeniedError("denied", [f"sub-{i}" for i in range(7)])
    with pytest.raises(FallbackDeclinedError):
        flow.run()
    assert flow.message("role") == (
        f"You can't use the {CUSTOM_ROLE_NAME} custom role on {SUB_A}: it also covers subscriptions you can't manage "
        f"(sub-0, sub-1, sub-2, sub-3, sub-4 and 2 more). Also, you chose not to use {FALLBACK_ROLE_NAME} instead. "
        "Ask someone who can create custom roles on all of those subscriptions to open the Azure install page in Datadog "
        "and run their own command. Don't share yours: it contains your Datadog keys. "
        "If one of those subscriptions no longer exists, remove it from the role's assignable scopes."
    )


def test_role_write_denied_is_not_a_problem_when_only_the_description_drifted():
    holds_role = SubscriptionAccess(True, True, CUSTOM_ROLE_NAME)
    flow = Flow({SUB_A: holds_role, SUB_B: holds_role}, existing=_role([SUB_A, SUB_B], description="Old"))
    flow.ensure_custom_role.side_effect = RoleWriteDeniedError("denied")
    results = flow.run()

    flow.confirm.assert_not_called()
    assert flow.final("role")[0] == Status.FINISHED
    assert flow.message("role") == "Datadog already has access everywhere you can grant it"
    assert results[SUB_B].result == ALREADY_ASSIGNED
    assert results[SUB_A].result == ALREADY_ASSIGNED
    assert flow.final("done")[0] == Status.FINISHED


def test_role_failure_still_finishes_when_another_subscription_has_access():
    flow = Flow({SUB_A: CAN_CREATE, SUB_B: SubscriptionAccess(False, False, FALLBACK_ROLE_NAME)})
    flow.ensure_custom_role.side_effect = RuntimeError("stderr: ERROR: (InternalServerError) boom")
    results = flow.run()

    assert flow.final("role")[0] == Status.WARN
    assert results[SUB_A].result == FAILED
    assert "InternalServerError: boom" in results[SUB_A].error
    assert results[SUB_B].result == ALREADY_ASSIGNED
    assert flow.final("assign")[0] == Status.WARN
    assert flow.final("done")[0] == Status.FINISHED


_ENV = {
    "CLIENT_ID": "33333333-3333-3333-3333-333333333333",
    "TENANT_ID": "44444444-4444-4444-4444-444444444444",
    "SUBSCRIPTIONS": SUB_A,
    "DD_API_KEY": " api ",
    "DD_APP_KEY": "app",
    "DD_SITE": " datadoghq.eu\n",
    "WORKFLOW_ID": "wf",
}


def test_main_sets_an_http_timeout_and_trims_the_site(monkeypatch):
    for name, value in _ENV.items():
        monkeypatch.setenv(name, value)
    previous = socket.getdefaulttimeout()
    try:
        with (
            patch(f"{MODULE}._check_datadog_keys"),
            patch(f"{MODULE}.run", return_value={}),
            patch(f"{MODULE}._print_summary"),
        ):
            main()
        assert socket.getdefaulttimeout() == HTTP_TIMEOUT_SECONDS
        assert os.environ["DD_SITE"] == "datadoghq.eu"
        assert os.environ["DD_API_KEY"] == "api"
        assert any(isinstance(h, logging.NullHandler) for h in shared_log.handlers)
    finally:
        socket.setdefaulttimeout(previous)


@pytest.mark.parametrize("failing", ["validate_api_key", "validate_app_key"])
@pytest.mark.parametrize(
    "error", [TimeoutError("timed out"), InvalidAPIKeyError("datadoghq.com"), InvalidAppKeyError()]
)
def test_unverified_datadog_keys_only_warn(failing, error, capsys):
    with (
        patch(f"{MODULE}.validate_api_key"),
        patch(f"{MODULE}.validate_app_key"),
        patch(f"{MODULE}.{failing}", side_effect=error),
    ):
        _check_datadog_keys(_config([SUB_A]))
    assert capsys.readouterr().err.strip() == f"⚠ {KEYS_UNVERIFIED_WARNING}"


def test_main_runs_the_grant_when_datadog_keys_cant_be_verified(monkeypatch, capsys):
    for name, value in _ENV.items():
        monkeypatch.setenv(name, value)
    previous = socket.getdefaulttimeout()
    try:
        with (
            patch(f"{MODULE}.validate_api_key", side_effect=InvalidAPIKeyError("datadoghq.com")),
            patch(f"{MODULE}.run", return_value={}) as run_,
            patch(f"{MODULE}._print_summary"),
        ):
            main()
    finally:
        socket.setdefaulttimeout(previous)
    run_.assert_called_once()
    assert KEYS_UNVERIFIED_WARNING in capsys.readouterr().err


def test_main_still_rejects_missing_settings(monkeypatch):
    for name, value in _ENV.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("CLIENT_ID")
    previous = socket.getdefaulttimeout()
    try:
        with patch(f"{MODULE}.run") as run_, pytest.raises(SystemExit) as exit_:
            main()
    finally:
        socket.setdefaulttimeout(previous)
    assert exit_.value.code == 1
    run_.assert_not_called()


def test_app_registration_problems_are_reported_on_preflight():
    flow = Flow({SUB_A: CAN_CREATE})
    with (
        patch(f"{MODULE}.check_tenant", return_value="tenant"),
        patch(f"{MODULE}.find_service_principal", side_effect=ServicePrincipalNotFoundError("client", "tenant")),
        pytest.raises(ServicePrincipalNotFoundError),
    ):
        run(_config([SUB_A]), flow.reporter, confirm=flow.confirm)

    assert flow.final("login")[0] == Status.FINISHED
    assert flow.final("preflight")[0] == Status.USER_ACTIONABLE_ERROR
    assert "wasn't found" in flow.message("preflight")


def test_no_subscriptions_is_reported_on_preflight():
    flow = Flow({})
    with pytest.raises(NoSubscriptionsError):
        flow.run()

    assert flow.final("preflight")[0] == Status.USER_ACTIONABLE_ERROR
    assert flow.message("preflight") == (
        "Datadog doesn't monitor any subscriptions for this app registration yet. "
        "Add them in the Datadog Azure integration. "
        "Then generate a new command in Datadog and run it."
    )
    assert "role" not in flow.reported_steps()


def test_no_terminal_says_so_instead_of_a_choice():
    flow = Flow({SUB_A: CAN_CREATE, SUB_B: CAN_ONLY_ASSIGN}, confirm=None)
    results = flow.run()

    assert results[SUB_B].error == (
        f"you can't create custom roles here and there was no terminal to ask whether to use {FALLBACK_ROLE_NAME}"
    )
    assert flow.final("role")[0] == Status.WARN
    assert f"there was no terminal to ask whether to use {FALLBACK_ROLE_NAME}" in flow.message("role")
    assert "chose" not in flow.message("role")


def test_no_terminal_with_nothing_else_stops():
    flow = Flow({SUB_A: CAN_ONLY_ASSIGN}, confirm=None)
    with pytest.raises(FallbackDeclinedError):
        flow.run()

    message = flow.message("role")
    assert f"there was no terminal to ask whether to use {FALLBACK_ROLE_NAME} instead" in message
    assert "chose" not in message


def test_role_write_denied_while_repairing_drift_still_offers_vm_contributor_elsewhere():
    flow = Flow({SUB_A: SubscriptionAccess(True, True, CUSTOM_ROLE_NAME), SUB_B: CAN_ONLY_ASSIGN}, confirm=True)
    flow.ensure_custom_role.side_effect = RoleWriteDeniedError("denied")
    results = flow.run()

    flow.confirm.assert_called_once_with([SUB_B])
    assert results[SUB_B] == AssignmentResult(GRANTED, FALLBACK_ROLE_NAME)
    assert flow.final("role")[0] == Status.WARN
    assert flow.message("role").startswith(f"Using {FALLBACK_ROLE_NAME} on 1 subscription(s)")


def test_an_expired_sign_in_is_reported_without_raw_cli_output():
    flow = Flow({SUB_A: CAN_CREATE})
    flow.ensure_custom_role.side_effect = RefreshTokenError("AADSTS700082: raw output")
    with pytest.raises(RefreshTokenError):
        flow.run()
    step, status, message = flow.status.report.call_args.args[:3]
    assert (step, status) == ("role", Status.USER_ACTIONABLE_ERROR)
    assert "az login" in message
    assert "raw output" not in message


@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGHUP])
def test_closing_the_shell_reports_the_running_step_as_cancelled(signum):
    flow = Flow({SUB_A: CAN_CREATE})
    flow.ensure_custom_role.side_effect = lambda *_: signal.raise_signal(signum)
    previous = signal.getsignal(signum)
    try:
        with (
            patch(f"{MODULE}.parse_config", return_value=_config([SUB_A])),
            patch(f"{MODULE}._check_datadog_keys"),
            patch(f"{MODULE}.run", side_effect=lambda *_: flow.run()),
            patch(f"{MODULE}.os._exit", side_effect=sys.exit),
            patch.dict(os.environ),
            pytest.raises(SystemExit) as exit_,
        ):
            main()
    finally:
        signal.signal(signum, previous)
    assert exit_.value.code == 130
    assert flow.status.report.call_args.args[:2] == ("role", Status.CANCELLED)


def test_role_that_already_covers_the_subscriptions_is_used_by_someone_who_cannot_create_roles():
    flow = Flow({SUB_A: CAN_ONLY_ASSIGN, SUB_B: CAN_ONLY_ASSIGN}, existing=_role([SUB_A.upper(), SUB_B]))
    flow.run()

    flow.ensure_custom_role.assert_not_called()
    flow.confirm.assert_not_called()
    assert flow.targets() == {SUB_A: CUSTOM_ROLE_NAME, SUB_B: CUSTOM_ROLE_NAME}
    status, metadata = flow.final("role")
    assert status == Status.FINISHED
    assert metadata["custom_role"]["result"] == "unchanged"
    assert metadata["custom_role"]["subscriptions"] == [SUB_A, SUB_B]
    assert flow.message("role") == f"{CUSTOM_ROLE_NAME} role ready"


@pytest.mark.parametrize("error", [SharedRoleWriteDeniedError("denied", [SUB_C]), RoleWriteDeniedError("denied")])
def test_only_uncovered_subscriptions_fall_back_when_the_role_cannot_be_updated(error):
    flow = Flow({SUB_A: CAN_CREATE, SUB_B: CAN_CREATE}, confirm=True, existing=_role([SUB_A, SUB_C]))
    flow.ensure_custom_role.side_effect = error
    flow.run()

    flow.confirm.assert_called_once_with([SUB_B])
    assert flow.targets() == {SUB_A: CUSTOM_ROLE_NAME, SUB_B: FALLBACK_ROLE_NAME}


def test_covered_subscription_is_still_granted_when_updating_the_role_fails():
    flow = Flow({SUB_A: CAN_CREATE, SUB_B: CAN_CREATE}, existing=_role([SUB_A]))
    flow.ensure_custom_role.side_effect = RuntimeError("stderr: ERROR: (InternalServerError) boom")
    results = flow.run()

    flow.confirm.assert_not_called()
    assert flow.targets() == {SUB_A: CUSTOM_ROLE_NAME}
    assert "InternalServerError: boom" in results[SUB_B].error


def test_role_repaired_in_this_run_is_used_where_the_user_cannot_create_roles():
    flow = Flow(
        {SUB_A: CAN_CREATE, SUB_B: CAN_ONLY_ASSIGN},
        role_result="updated",
        existing=_role([SUB_B], actions=CUSTOM_ROLE_ACTIONS[:3]),
    )
    flow.run()

    flow.confirm.assert_not_called()
    assert flow.targets() == {SUB_A: CUSTOM_ROLE_NAME, SUB_B: CUSTOM_ROLE_NAME}
    assert flow.final("role")[1]["custom_role"]["subscriptions"] == [SUB_A, SUB_B]


def test_role_missing_actions_is_not_used_where_it_cannot_be_repaired():
    flow = Flow({SUB_A: CAN_ONLY_ASSIGN}, confirm=True, existing=_role([SUB_A], actions=CUSTOM_ROLE_ACTIONS[:3]))
    flow.run()
    assert flow.targets() == {SUB_A: FALLBACK_ROLE_NAME}


@pytest.mark.parametrize("access", [CAN_CREATE, CAN_ONLY_ASSIGN], ids=["can-create", "can-only-assign"])
def test_temporary_error_reading_the_role_grants_nothing(access):
    flow = Flow({SUB_A: access}, confirm=True)
    flow.get_role_definition.side_effect = RuntimeError("stderr: ERROR: (InternalServerError) boom")
    with pytest.raises(RoleSetupError):
        flow.run()

    flow.confirm.assert_not_called()
    flow.ensure_custom_role.assert_not_called()
    flow.assign_roles.assert_not_called()
    assert flow.message("role") == (
        f"Couldn't set up the {CUSTOM_ROLE_NAME} role: InternalServerError: boom. "
        "Generate a new command in Datadog and run it to try again."
    )


def test_temporary_error_reading_the_role_where_datadog_holds_it_warns():
    flow = Flow({SUB_A: SubscriptionAccess(True, False, CUSTOM_ROLE_NAME)})
    flow.get_role_definition.side_effect = RuntimeError("stderr: ERROR: (InternalServerError) boom")
    flow.run()
    assert flow.final("role")[0] == Status.WARN
    assert "InternalServerError: boom" in flow.message("role")


def _denied_across_the_tenant(at_subscription):
    def read(subscription=None):
        if subscription and not isinstance(at_subscription, Exception):
            return at_subscription
        raise at_subscription if subscription else AccessError("denied")

    return read


def test_denied_tenant_read_checks_the_role_where_datadog_holds_it():
    flow = Flow({SUB_A: SubscriptionAccess(True, True, CUSTOM_ROLE_NAME)})
    flow.get_role_definition.side_effect = _denied_across_the_tenant(_role([SUB_A], actions=CUSTOM_ROLE_ACTIONS[:3]))
    with pytest.raises(RoleMissingActionsError):
        flow.run()
    flow.ensure_custom_role.assert_not_called()
    assert flow.message("role").endswith(TENANT_ROLE_HINT)


def test_denied_tenant_read_still_uses_a_complete_role_where_it_is_known_to_cover():
    flow = Flow({SUB_A: SubscriptionAccess(True, True, CUSTOM_ROLE_NAME), SUB_B: CAN_CREATE, SUB_C: CAN_CREATE})
    flow.confirm.return_value = True
    flow.get_role_definition.side_effect = _denied_across_the_tenant(_role([SUB_A, SUB_B]))
    flow.run()
    flow.ensure_custom_role.assert_not_called()
    flow.confirm.assert_called_once_with([SUB_C])
    assert flow.targets() == {SUB_B: CUSTOM_ROLE_NAME, SUB_C: FALLBACK_ROLE_NAME}


@pytest.mark.parametrize("error", [AccessError("denied"), RuntimeError("stderr: ERROR: (InternalServerError) boom")])
def test_warns_when_the_role_datadog_holds_cannot_be_checked(error):
    flow = Flow({SUB_A: SubscriptionAccess(True, False, CUSTOM_ROLE_NAME)})
    flow.get_role_definition.side_effect = _denied_across_the_tenant(error)
    flow.run()
    assert flow.final("role")[0] == Status.WARN
    assert (flow.message("role") == ROLE_UNCHECKED) == isinstance(error, AccessError)


MISSING_ACTIONS_REASON = f"the {CUSTOM_ROLE_NAME} role is missing permissions Datadog needs"
ROLE_MISSING_ACTIONS = RoleMissingActionsError(ROLE_COVERAGE_HINT).user_action_message


@pytest.mark.parametrize(
    "error, message",
    [
        (RoleWriteDeniedError("denied"), ROLE_MISSING_ACTIONS),
        (RuntimeError("stderr: ERROR: (InternalServerError) boom"), "InternalServerError: boom"),
    ],
    ids=["denied", "other-failure"],
)
@pytest.mark.parametrize("fallback_elsewhere", [True, False], ids=["mixed", "all-failed"])
def test_subscription_with_a_role_missing_actions_fails_when_it_cannot_be_repaired(error, message, fallback_elsewhere):
    access = {SUB_A: SubscriptionAccess(True, True, CUSTOM_ROLE_NAME)}
    if fallback_elsewhere:
        access[SUB_B] = SubscriptionAccess(True, False, FALLBACK_ROLE_NAME)
    flow = Flow(access, existing=_role([SUB_A], actions=CUSTOM_ROLE_ACTIONS[:3]))
    flow.ensure_custom_role.side_effect = error
    if not fallback_elsewhere:
        with pytest.raises((RoleMissingActionsError, RoleSetupError)):
            flow.run()
        assert flow.final("role")[0] == Status.USER_ACTIONABLE_ERROR
        assert message in flow.message("role")
        assert "done" not in flow.reported_steps()
        return

    results = flow.run()
    assert flow.final("role")[0] == Status.WARN
    assert message in flow.message("role")
    assert results[SUB_A] == AssignmentResult(FAILED, CUSTOM_ROLE_NAME, MISSING_ACTIONS_REASON)
    assert results[SUB_B].result == ALREADY_ASSIGNED
    assert flow.final("assign")[0] == Status.WARN
    assert f"{SUB_A} ({MISSING_ACTIONS_REASON})" in flow.message("assign")
    assert flow.message("done") == "Datadog can install the Agent on VMs in 1 subscription(s)"


def test_someone_who_cannot_create_roles_is_told_when_the_role_is_missing_actions(capsys):
    flow = Flow(
        {SUB_A: SubscriptionAccess(True, False, CUSTOM_ROLE_NAME)},
        existing=_role([SUB_A], actions=CUSTOM_ROLE_ACTIONS[:3]),
    )
    with pytest.raises(RoleMissingActionsError):
        flow.run()
    assert flow.message("role") == ROLE_MISSING_ACTIONS
    printed = capsys.readouterr()
    assert "already has access on every subscription" not in printed.out
    # main() prints the error, so printing it here too would repeat it.
    assert ROLE_MISSING_ACTIONS not in printed.out + printed.err


def test_page_lists_a_few_failures_and_the_terminal_lists_them_all(capsys):
    subs = [f"sub-{i}" for i in range(7)]
    flow = Flow({SUB_A: CAN_CREATE, **{s: CANNOT_ASSIGN for s in subs}})
    flow.run()

    assert "sub-4 (you can't assign roles here); and 2 more." in flow.message("assign")
    assert "sub-5" not in flow.message("assign")
    assert set(subs) < set(flow.final("assign")[1]["subscriptions"])
    printed = capsys.readouterr().err
    assert all(f"{s}: you can't assign roles here" in printed for s in subs)


def test_unexpected_error_is_printed_without_the_command(monkeypatch, capsys):
    error = RuntimeError("Command failed: az rest -u secret-url\nstdout: \nstderr: ERROR: (Weird) odd\naz version:\n{}")
    previous = socket.getdefaulttimeout()
    try:
        with (
            patch(f"{MODULE}.parse_config", return_value=_config([SUB_A])),
            patch(f"{MODULE}._check_datadog_keys"),
            patch(f"{MODULE}.run", side_effect=error),
            patch.dict(os.environ),
            pytest.raises(SystemExit),
        ):
            main()
    finally:
        socket.setdefaulttimeout(previous)
    assert capsys.readouterr().err.strip() == "❌ Failed: Weird: odd"


def test_interrupt_while_checking_datadog_keys_exits_cleanly(capsys):
    previous = socket.getdefaulttimeout()
    try:
        with (
            patch(f"{MODULE}.parse_config", return_value=_config([SUB_A])),
            patch(f"{MODULE}._check_datadog_keys", side_effect=KeyboardInterrupt),
            patch(f"{MODULE}.os._exit", side_effect=sys.exit),
            patch(f"{MODULE}.run") as run_,
            patch.dict(os.environ),
            pytest.raises(SystemExit) as exit_,
        ):
            main()
    finally:
        socket.setdefaulttimeout(previous)
    assert exit_.value.code == 130
    assert capsys.readouterr().err.strip() == "Cancelled."
    run_.assert_not_called()


def test_preflight_hint_when_no_subscription_could_be_checked():
    flow = Flow({SUB_A: SubscriptionAccess(False, False, None, "unreadable")})
    with pytest.raises(NoUsableSubscriptionError):
        flow.run()
    assert flow.message("preflight") == (
        f"Couldn't grant access on any subscription: {SUB_A} (unreadable). "
        "Fix the problems listed, then generate a new command in Datadog and run it."
    )


@pytest.mark.parametrize("failed", [0, 2])
def test_print_summary_counts_granted_and_failed_subscriptions(failed, capsys):
    results = {
        SUB_A: AssignmentResult(GRANTED, CUSTOM_ROLE_NAME),
        SUB_B: AssignmentResult(ALREADY_ASSIGNED, FALLBACK_ROLE_NAME),
        **{f"failed-{i}": AssignmentResult(FAILED, None, "denied") for i in range(failed)},
    }
    _print_summary(results)
    out = capsys.readouterr().out
    assert "Datadog can now install the Agent on VMs in 2 subscription(s)." in out
    assert ("2 subscription(s) weren't granted. Fix the problems listed" in out) == bool(failed)


def test_cancelling_exits_even_when_the_terminal_is_gone():
    previous = socket.getdefaulttimeout()
    try:
        with (
            patch(f"{MODULE}.parse_config", return_value=_config([SUB_A])),
            patch(f"{MODULE}._check_datadog_keys", side_effect=KeyboardInterrupt),
            patch(f"{MODULE}.os._exit", side_effect=sys.exit) as exit_,
            patch(f"{MODULE}.print", side_effect=OSError("terminal closed"), create=True),
            patch.dict(os.environ),
            pytest.raises(SystemExit),
        ):
            main()
    finally:
        socket.setdefaulttimeout(previous)
    exit_.assert_called_once_with(130)


def test_two_requests_for_someone_else_warn_about_sharing_once():
    access = {SUB_A: SubscriptionAccess(True, False, CUSTOM_ROLE_NAME), SUB_B: CAN_ONLY_ASSIGN}
    access[SUB_C] = SubscriptionAccess(True, False, FALLBACK_ROLE_NAME)
    flow = Flow(access, confirm=False, existing=_role([SUB_A], actions=CUSTOM_ROLE_ACTIONS[:3]))
    flow.run()
    assert flow.message("role").count("run their own command") == 2
    assert flow.message("role").count(DONT_SHARE) == 1
