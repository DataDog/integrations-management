# Unless explicitly stated otherwise all files in this repository are licensed under the Apache-2 License.

# This product includes software developed at Datadog (https://www.datadoghq.com/) Copyright 2026 Datadog, Inc.

"""Grant a Datadog app registration the Azure permissions needed to install the Datadog Agent on VMs.

Runs in Azure Cloud Shell as the signed-in user and reports progress to Datadog under WORKFLOW_ID.
"""

import logging
import os
import socket
import sys
from typing import Callable, Optional

from az_shared.errors import InputParamValidationError, UserActionRequiredError
from az_shared.logs import log as shared_log
from az_shared.script_status import Status
from common.datadog_validation import validate_api_key, validate_app_key

from .assign import ALREADY_ASSIGNED, FAILED, AssignmentResult, AssignmentTarget, assign_roles
from .config import Config, parse_config
from .constants import (
    ASSIGN_ROLES_ACTION,
    CUSTOM_ROLE_ID,
    CUSTOM_ROLE_NAME,
    FALLBACK_ROLE_ID,
    FALLBACK_ROLE_NAME,
)
from .errors import (
    ADMIN_HINT,
    CustomRoleNameConflictError,
    FallbackDeclinedError,
    NoSubscriptionGrantedError,
    NoSubscriptionsError,
    NoUsableSubscriptionError,
    RoleSetupError,
    RoleWriteDeniedError,
    describe_error,
    format_failures,
)
from .preflight import SubscriptionAccess, check_subscriptions, check_tenant, find_service_principal
from .reporter import Reporter, Step
from .role import confirm_fallback, ensure_custom_role

DECLINED_REASON = f"you can't create custom roles here and chose not to use {FALLBACK_ROLE_NAME}"
NO_TERMINAL_REASON = (
    f"you can't create custom roles here and there was no terminal to ask whether to use {FALLBACK_ROLE_NAME}"
)
NO_ASSIGN_REASON = f"you don't have permission to assign roles ({ASSIGN_ROLES_ACTION})"
HTTP_TIMEOUT_SECONDS = 10
KEYS_UNVERIFIED_WARNING = "Couldn't verify your Datadog keys, so the Datadog page may not show progress. Setup continues."


def run(
    config: Config,
    reporter: Reporter,
    confirm: Callable[[list[str]], Optional[bool]] = confirm_fallback,
) -> dict[str, AssignmentResult]:
    with reporter.step(Step.LOGIN) as outcome:
        tenant_id = check_tenant(config.tenant_id)
        reporter.success(f"Signed in to tenant {tenant_id}")
        outcome.message = f"Signed in to Azure tenant {tenant_id}"

    with reporter.step(Step.PREFLIGHT) as outcome:
        sp = find_service_principal(config.client_id, tenant_id)
        reporter.success(f"Found app registration {sp.display_name} ({config.client_id})")
        if not config.subscriptions:
            raise NoSubscriptionsError()
        access = check_subscriptions(config.subscriptions, sp.object_id)
        outcome.metadata["subscriptions"] = {
            sub: {
                "can_assign_roles": a.can_assign_roles,
                "can_create_roles": a.can_create_roles,
                "existing_role": a.existing_role,
            }
            for sub, a in access.items()
        }
        _print_access(reporter, access)
        if not any(a.existing_role or a.can_assign_roles for a in access.values()):
            failures = {sub: _result_for(sub, a, None).error or "" for sub, a in access.items()}
            needs_admin = any(not a.error and not a.can_assign_roles for a in access.values())
            raise NoUsableSubscriptionError(failures, needs_admin)
        usable = sum(1 for a in access.values() if a.existing_role or a.can_assign_roles)
        outcome.message = f"You can grant access on {usable} of {len(access)} subscriptions"

    needs_grant = [s for s, a in access.items() if not a.existing_role and a.can_assign_roles]
    custom_subs = [s for s in needs_grant if access[s].can_create_roles]
    fallback_subs = [s for s in needs_grant if not access[s].can_create_roles]
    already_assigned = [s for s, a in access.items() if a.existing_role]
    # Subscriptions that already hold the custom role are included so a run also repairs a drifted definition.
    role_subs = custom_subs + [
        s for s, a in access.items() if a.existing_role == CUSTOM_ROLE_NAME and a.can_create_roles
    ]
    role_failures: dict[str, str] = {}

    with reporter.step(Step.ROLE) as outcome:
        role_error: Optional[Exception] = None
        if role_subs:
            try:
                custom = ensure_custom_role(role_subs)
                outcome.metadata["custom_role"] = {
                    "name": CUSTOM_ROLE_NAME,
                    "role_definition_id": custom.role_definition_id,
                    "result": custom.result,
                    "subscriptions": role_subs,
                }
                reporter.success(f"{CUSTOM_ROLE_NAME} role {custom.result}")
            except RoleWriteDeniedError:
                if custom_subs:
                    reporter.warning(f"Azure denied creating the {CUSTOM_ROLE_NAME} role")
                    fallback_subs = custom_subs + fallback_subs
                    custom_subs = []
                else:
                    # Every subscription that needs the role already holds it, so an update Azure won't let this
                    # user write doesn't block anything.
                    reporter.info(f"Azure denied updating the {CUSTOM_ROLE_NAME} role; Datadog already holds it")
            except Exception as e:
                role_error = e

        if role_error:
            reason = _role_failure_reason(role_error)
            reporter.error(f"Couldn't set up the {CUSTOM_ROLE_NAME} role: {reason}")
            role_failures = {s: f"couldn't set up the {CUSTOM_ROLE_NAME} role: {reason}" for s in custom_subs}
            custom_subs = []

        answer = confirm(fallback_subs) if fallback_subs else False
        fallback_accepted = answer is True
        no_terminal = answer is None
        if fallback_accepted:
            outcome.metadata["fallback_role"] = {
                "name": FALLBACK_ROLE_NAME,
                "role_definition_id": FALLBACK_ROLE_ID,
                "subscriptions": fallback_subs,
            }
            reporter.warning(f"Using {FALLBACK_ROLE_NAME} on {len(fallback_subs)} subscription(s)")
        if not custom_subs and not fallback_accepted and not already_assigned:
            if role_error:
                if isinstance(role_error, CustomRoleNameConflictError):
                    raise role_error
                raise RoleSetupError(_role_failure_reason(role_error)) from role_error
            raise FallbackDeclinedError(fallback_subs, no_terminal)
        warnings = []
        if role_error:
            warnings.append(f"Couldn't set up the {CUSTOM_ROLE_NAME} role: {_role_failure_reason(role_error)}.")
        if fallback_accepted:
            warnings.append(
                f"Using {FALLBACK_ROLE_NAME} on {len(fallback_subs)} subscription(s): you can't create custom roles. "
                "It grants more than Datadog needs."
            )
        elif fallback_subs:
            declined = (
                f"there was no terminal to ask whether to use {FALLBACK_ROLE_NAME}"
                if no_terminal
                else f"chose not to use {FALLBACK_ROLE_NAME}"
            )
            warnings.append(
                f"You can't create custom roles and {declined} on {len(fallback_subs)} subscription(s). {ADMIN_HINT}"
            )
        if warnings:
            outcome.status = Status.WARN
            outcome.message = " ".join(warnings)
        elif role_subs:
            outcome.message = f"{CUSTOM_ROLE_NAME} role ready"
        elif all(a.existing_role == FALLBACK_ROLE_NAME for a in access.values()):
            outcome.message = f"Datadog already has {FALLBACK_ROLE_NAME} on every subscription"
        else:
            outcome.message = "No role changes needed: Datadog already has access everywhere you can grant it"
        if not needs_grant:
            reporter.success("Datadog already has access on every subscription it can be given access on")

    with reporter.step(Step.ASSIGN) as outcome:
        targets = {s: AssignmentTarget(CUSTOM_ROLE_NAME, CUSTOM_ROLE_ID) for s in custom_subs}
        if fallback_accepted:
            targets.update({s: AssignmentTarget(FALLBACK_ROLE_NAME, FALLBACK_ROLE_ID) for s in fallback_subs})
        assigned = assign_roles(targets, sp.object_id)
        results = {
            sub: _result_for(
                sub,
                access[sub],
                assigned.get(sub),
                role_failures.get(sub),
                NO_TERMINAL_REASON if no_terminal else DECLINED_REASON,
            )
            for sub in config.subscriptions
        }
        outcome.metadata["subscriptions"] = {sub: r.to_metadata() for sub, r in results.items()}
        _print_results(reporter, results)

        failures = {sub: r.error or "" for sub, r in results.items() if r.result == FAILED}
        if len(failures) == len(results):
            raise NoSubscriptionGrantedError(failures)
        ok = len(results) - len(failures)
        outcome.message = f"Granted on {ok} of {len(results)} subscriptions."
        if failures:
            outcome.status = Status.WARN
            outcome.message += f" Couldn't grant on: {format_failures(failures)}."

    reporter.done(f"Datadog can install the Agent on VMs in {ok} subscription(s)")
    return results


def _result_for(
    sub: str,
    access: SubscriptionAccess,
    assigned: Optional[AssignmentResult],
    role_failure: Optional[str] = None,
    declined_reason: str = DECLINED_REASON,
) -> AssignmentResult:
    if assigned:
        return assigned
    if access.existing_role:
        return AssignmentResult(ALREADY_ASSIGNED, access.existing_role)
    if access.error:
        return AssignmentResult(FAILED, None, access.error)
    if role_failure:
        return AssignmentResult(FAILED, CUSTOM_ROLE_NAME, role_failure)
    if not access.can_assign_roles:
        return AssignmentResult(FAILED, None, NO_ASSIGN_REASON)
    return AssignmentResult(FAILED, None, declined_reason)


def _role_failure_reason(e: Exception) -> str:
    if isinstance(e, RoleWriteDeniedError):
        return "Azure denied writing it"
    if isinstance(e, CustomRoleNameConflictError):
        return f"another custom role is already named {CUSTOM_ROLE_NAME}"
    return describe_error(e)


def _print_access(reporter: Reporter, access: dict[str, SubscriptionAccess]) -> None:
    for sub, a in access.items():
        if a.existing_role:
            reporter.success(f"{sub}: Datadog already has {a.existing_role}")
        elif a.error:
            reporter.warning(f"{sub}: {a.error}")
        elif not a.can_assign_roles:
            reporter.warning(f"{sub}: you can't assign roles here")
        elif not a.can_create_roles:
            reporter.warning(f"{sub}: you can assign roles but can't create custom roles")
        else:
            reporter.success(f"{sub}: you can grant access")


def _print_results(reporter: Reporter, results: dict[str, AssignmentResult]) -> None:
    for sub, r in results.items():
        if r.result == FAILED:
            reporter.error(f"{sub}: {r.error}")
        elif r.result == ALREADY_ASSIGNED:
            reporter.success(f"{sub}: already had {r.role}")
        else:
            reporter.success(f"{sub}: granted {r.role}")


def _print_summary(results: dict[str, AssignmentResult]) -> None:
    ok = [s for s, r in results.items() if r.result != FAILED]
    failed = {s: r for s, r in results.items() if r.result == FAILED}
    print()
    print("=" * 60)
    print(f"✅ Datadog can now install the Agent on VMs in {len(ok)} subscription(s).")
    if failed:
        print(f"⚠ {len(failed)} subscription(s) weren't granted. Fix the reasons above, then generate a new command in Datadog and run it.")
    print("=" * 60)


def _check_datadog_keys(config: Config) -> None:
    """Warn when the Datadog keys can't be verified. Only progress reporting needs them, so the grant goes on."""
    try:
        validate_api_key(config.api_key, config.site)
        validate_app_key(config.api_key, config.app_key, config.site)
    except Exception:
        print(f"⚠ {KEYS_UNVERIFIED_WARNING}", file=sys.stderr)


def main() -> None:
    # The shared HTTP helpers set no timeout, so a hanging endpoint would otherwise hang the script.
    socket.setdefaulttimeout(HTTP_TIMEOUT_SECONDS)
    # The shared az helper logs every failed command, including the expected 404 when probing for the role.
    # Failures this script cares about are reported with a reason instead.
    shared_log.addHandler(logging.NullHandler())
    try:
        config = parse_config()
        # The shared status reporter reads these from the environment; use the trimmed values.
        os.environ.update(DD_SITE=config.site, DD_API_KEY=config.api_key, DD_APP_KEY=config.app_key)
    except InputParamValidationError as e:
        print(f"❌ {e.user_action_message}", file=sys.stderr)
        sys.exit(1)

    _check_datadog_keys(config)

    try:
        results = run(config, Reporter(config.workflow_id))
    except UserActionRequiredError as e:
        print(f"\n❌ {e.user_action_message}", file=sys.stderr)
        sys.exit(1)
    except KeyboardInterrupt:
        print("\nCancelled.", file=sys.stderr)
        sys.exit(130)
    except Exception as e:
        print(f"\n❌ Failed: {e}", file=sys.stderr)
        sys.exit(1)

    _print_summary(results)


if __name__ == "__main__":
    main()
