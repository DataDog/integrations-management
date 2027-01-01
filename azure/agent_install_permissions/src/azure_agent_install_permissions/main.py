# Unless explicitly stated otherwise all files in this repository are licensed under the Apache-2 License.

# This product includes software developed at Datadog (https://www.datadoghq.com/) Copyright 2026 Datadog, Inc.

"""Grant a Datadog app registration the Azure permissions needed to install the Datadog Agent on VMs.

Runs in Azure Cloud Shell as the signed-in user and reports progress to Datadog under WORKFLOW_ID.
"""

import logging
import os
import signal
import socket
import sys
from dataclasses import dataclass, field
from typing import Callable, Optional

from az_shared.errors import AccessError, InputParamValidationError, UserActionRequiredError
from az_shared.logs import log as shared_log
from az_shared.script_status import Status
from common.datadog_validation import validate_api_key, validate_app_key

from .assign import ALREADY_ASSIGNED, FAILED, AssignmentResult, AssignmentTarget, assign_roles
from .config import Config, parse_config
from .constants import (
    CUSTOM_ROLE_ID,
    CUSTOM_ROLE_NAME,
    FALLBACK_ROLE_ID,
    FALLBACK_ROLE_NAME,
)
from .errors import (
    ADMIN_HINT,
    RETRY_HINT,
    ROLE_COVERAGE_HINT,
    ROLE_MISSING_ACTIONS_REASON,
    SHARED_ROLE_HINT,
    SIGN_IN_ERRORS,
    TENANT_ROLE_HINT,
    CustomRoleNameConflictError,
    FallbackDeclinedError,
    NoSubscriptionGrantedError,
    NoSubscriptionsError,
    NoUsableSubscriptionError,
    RoleMissingActionsError,
    RoleSetupError,
    RoleWriteDeniedError,
    SharedRoleWriteDeniedError,
    describe_error,
    format_failures,
    warn_about_sharing_once,
)
from .preflight import ServicePrincipal, SubscriptionAccess, check_subscriptions, check_tenant, find_service_principal
from .reporter import Reporter, Step, StepOutcome
from .role import (
    confirm_fallback,
    covered_subscriptions,
    ensure_custom_role,
    get_role_definition,
    has_needed_actions,
)

DECLINED = f"chose not to use {FALLBACK_ROLE_NAME}"
NO_TERMINAL = f"there was no terminal to ask whether to use {FALLBACK_ROLE_NAME}"
ROLE_UNCHECKED = (
    f"Couldn't check that the {CUSTOM_ROLE_NAME} role has every permission Datadog needs: you can't read it."
)
NO_ASSIGN_REASON = "you can't assign roles here"
HTTP_TIMEOUT_SECONDS = 10
KEYS_UNVERIFIED_WARNING = (
    "Couldn't verify your Datadog keys, so the Datadog page may not show progress. Setup continues."
)


@dataclass
class RolePlan:
    """The role to assign on each subscription that needs one, and why the others don't get one."""

    targets: dict[str, AssignmentTarget] = field(default_factory=dict)
    failures: dict[str, str] = field(default_factory=dict)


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
        access = _check_access(config.subscriptions, sp, reporter, outcome)
    with reporter.step(Step.ROLE) as outcome:
        plan = _prepare_role(access, confirm, reporter, outcome)
    with reporter.step(Step.ASSIGN) as outcome:
        results = _grant(access, plan, sp, reporter, outcome)
    granted = sum(1 for r in results.values() if r.result != FAILED)
    reporter.done(f"Datadog can install the Agent on VMs in {granted} subscription(s)")
    return results


def _check_access(
    subscriptions: list[str], sp: ServicePrincipal, reporter: Reporter, outcome: StepOutcome
) -> dict[str, SubscriptionAccess]:
    """Check what the user can do on each subscription.

    Raises:
        NoSubscriptionsError, NoUsableSubscriptionError: If there's nothing this user can grant access on.
    """
    if not subscriptions:
        raise NoSubscriptionsError()
    access = check_subscriptions(subscriptions, sp.object_id)
    outcome.metadata["subscriptions"] = {
        sub: {
            "can_assign_roles": a.can_assign_roles,
            "can_create_roles": a.can_create_roles,
            "existing_role": a.existing_role,
        }
        for sub, a in access.items()
    }
    _print_access(reporter, access)
    usable = sum(1 for a in access.values() if a.existing_role or a.can_assign_roles)
    if not usable:
        needs_admin = any(not a.error for a in access.values())
        raise NoUsableSubscriptionError({sub: a.error or NO_ASSIGN_REASON for sub, a in access.items()}, needs_admin)
    outcome.message = f"Datadog has or can be given access on {usable} of {len(access)} subscriptions"
    return access


def _read_custom_role(holds_custom: list[str]) -> tuple[Optional[dict], Optional[Exception]]:
    """The custom role before this run, and the error if it couldn't be read across the tenant.

    When that read is denied, the role is read where Datadog already holds it, to check its actions. Don't write a role
    read that way: it may not list every scope, and writing it would drop the missing ones.
    """
    try:
        return get_role_definition(), None
    except SIGN_IN_ERRORS:
        raise
    except Exception as e:
        read_error = e
    if not isinstance(read_error, AccessError) or not holds_custom:
        return None, read_error
    try:
        return get_role_definition(holds_custom[0]), read_error
    except SIGN_IN_ERRORS:
        raise
    except Exception as e:
        return None, read_error if isinstance(e, AccessError) else e


def _prepare_role(
    access: dict[str, SubscriptionAccess],
    confirm: Callable[[list[str]], Optional[bool]],
    reporter: Reporter,
    outcome: StepOutcome,
) -> RolePlan:
    """Set up the custom role, and offer the built-in fallback where it can't be used.

    Raises:
        CustomRoleNameConflictError, RoleSetupError, RoleMissingActionsError, FallbackDeclinedError: If that leaves no
            subscription with access.
    """
    needs_grant = [s for s, a in access.items() if not a.existing_role and a.can_assign_roles]
    holds_custom = [s for s, a in access.items() if a.existing_role == CUSTOM_ROLE_NAME]
    can_write = [s for s in needs_grant if access[s].can_create_roles]
    # Subscriptions that already hold the custom role are included so a run also repairs a drifted definition.
    role_subs = can_write + [s for s in holds_custom if access[s].can_create_roles]
    plan = RolePlan()
    warnings = []
    role_error: Optional[UserActionRequiredError] = None
    answer: Optional[bool] = None
    blocked = "you can't create custom roles"
    role_reason: Optional[str] = None
    hint = ADMIN_HINT
    result: Optional[str] = None

    existing, read_error = _read_custom_role(holds_custom) if needs_grant or holds_custom else (None, None)
    # Without knowing the role, even subscriptions where the user can't create it may already be covered.
    depends_on_setup = needs_grant if read_error else can_write
    # A role that already covers a subscription can be assigned there by someone who can't change the role.
    custom_subs = covered_subscriptions(existing, needs_grant) if existing and has_needed_actions(existing) else []

    if role_subs or read_error:
        try:
            if read_error:
                raise read_error
            result = ensure_custom_role(role_subs, existing)
        except (RoleWriteDeniedError, AccessError) as e:
            if isinstance(e, AccessError) and holds_custom and not existing:
                reporter.warning(ROLE_UNCHECKED)
                warnings.append(ROLE_UNCHECKED)
            if all(s in custom_subs for s in depends_on_setup):
                reporter.info(f"Azure denied reading or updating the {CUSTOM_ROLE_NAME} role")
            elif isinstance(e, SharedRoleWriteDeniedError):
                role_reason = e.reason
                blocked = f"you can't update the {CUSTOM_ROLE_NAME} role because {e.reason}"
                hint = SHARED_ROLE_HINT
                reporter.warning(f"You can't update the {CUSTOM_ROLE_NAME} role: {e.reason}")
                reporter.info(SHARED_ROLE_HINT)
            elif isinstance(e, AccessError):
                role_reason = "you can't read it across the tenant"
                blocked = f"you can't read the {CUSTOM_ROLE_NAME} role across the tenant"
                hint = TENANT_ROLE_HINT
                reporter.warning(f"Azure denied reading the {CUSTOM_ROLE_NAME} role")
            else:
                reporter.warning(f"Azure denied creating or updating the {CUSTOM_ROLE_NAME} role")
        except SIGN_IN_ERRORS:
            raise
        except Exception as e:
            if isinstance(e, CustomRoleNameConflictError):
                reason = f"another custom role is already named {CUSTOM_ROLE_NAME}"
                role_error = e
            else:
                reason = describe_error(e)
                role_error = RoleSetupError(reason)
            reporter.error(f"Couldn't set up the {CUSTOM_ROLE_NAME} role: {reason}")
            warnings.append(f"Couldn't set up the {CUSTOM_ROLE_NAME} role: {reason}.")
            plan.failures.update(
                {
                    s: f"couldn't set up the {CUSTOM_ROLE_NAME} role: {reason}"
                    for s in depends_on_setup
                    if s not in custom_subs
                }
            )
        else:
            reporter.success(f"{CUSTOM_ROLE_NAME} role {result}")
            # The update kept the scopes the role had and gave it every needed action.
            already_covered = covered_subscriptions(existing, needs_grant) if existing else []
            custom_subs = [s for s in needs_grant if s in can_write or s in already_covered]
    fallback_subs = [s for s in needs_grant if s not in custom_subs and s not in plan.failures]
    if custom_subs or result:
        outcome.metadata["custom_role"] = {
            "name": CUSTOM_ROLE_NAME,
            "role_definition_id": CUSTOM_ROLE_ID,
            "result": result or "unchanged",
            "subscriptions": role_subs + [s for s in custom_subs if s not in role_subs] if result else custom_subs,
        }
    plan.targets.update({s: AssignmentTarget(CUSTOM_ROLE_NAME, CUSTOM_ROLE_ID) for s in custom_subs})
    missing_actions = holds_custom and existing and not has_needed_actions(existing) and not result
    if missing_actions:
        plan.failures.update({s: ROLE_MISSING_ACTIONS_REASON for s in holds_custom})
    has_access = any(a.existing_role and s not in plan.failures for s, a in access.items())
    if missing_actions and not role_error:
        error = RoleMissingActionsError(TENANT_ROLE_HINT if read_error else ROLE_COVERAGE_HINT)
        if not (plan.targets or fallback_subs or has_access):
            raise error
        reporter.warning(error.user_action_message)
        warnings.append(error.user_action_message)

    if fallback_subs:
        answer = confirm(fallback_subs)
        if answer:
            reporter.warning(f"Using {FALLBACK_ROLE_NAME} on {len(fallback_subs)} subscription(s)")
            outcome.metadata["fallback_role"] = {
                "name": FALLBACK_ROLE_NAME,
                "role_definition_id": FALLBACK_ROLE_ID,
                "subscriptions": fallback_subs,
            }
            warnings.append(
                f"Using {FALLBACK_ROLE_NAME} on {len(fallback_subs)} subscription(s): {blocked}. "
                "It grants more than Datadog needs."
            )
            plan.targets.update({s: AssignmentTarget(FALLBACK_ROLE_NAME, FALLBACK_ROLE_ID) for s in fallback_subs})
        else:
            declined = NO_TERMINAL if answer is None else DECLINED
            warnings.append(
                f"{blocked[0].upper()}{blocked[1:]} and {declined} on {len(fallback_subs)} subscription(s). {hint}"
            )
            separator = ", and" if role_reason else " here and"
            plan.failures.update({s: f"{blocked}{separator} {declined}" for s in fallback_subs})

    if not plan.targets and not has_access:
        raise role_error or FallbackDeclinedError(
            fallback_subs, no_terminal=answer is None, role_reason=role_reason, hint=hint
        )

    if warnings:
        outcome.status = Status.WARN
        outcome.message = warn_about_sharing_once(" ".join(warnings))
    elif custom_subs or result:
        outcome.message = f"{CUSTOM_ROLE_NAME} role ready"
    elif all(a.existing_role == FALLBACK_ROLE_NAME for a in access.values()):
        outcome.message = f"Datadog already has {FALLBACK_ROLE_NAME} on every subscription"
    else:
        outcome.message = "Datadog already has access everywhere you can grant it"
    if not needs_grant and not plan.failures:
        reporter.success("Datadog already has access on every subscription it can be given access on")
    return plan


def _grant(
    access: dict[str, SubscriptionAccess],
    plan: RolePlan,
    sp: ServicePrincipal,
    reporter: Reporter,
    outcome: StepOutcome,
) -> dict[str, AssignmentResult]:
    """Assign the planned roles and report a result for every subscription.

    Raises:
        NoSubscriptionGrantedError: If Datadog ends up with access on none of them.
    """
    results = assign_roles(plan.targets, sp.object_id)
    for sub, a in access.items():
        if sub in results:
            continue
        if sub in plan.failures:
            results[sub] = AssignmentResult(FAILED, a.existing_role, plan.failures[sub])
        elif a.existing_role:
            results[sub] = AssignmentResult(ALREADY_ASSIGNED, a.existing_role)
        else:
            results[sub] = AssignmentResult(FAILED, None, a.error or NO_ASSIGN_REASON)
    results = {sub: results[sub] for sub in access}
    outcome.metadata["subscriptions"] = {sub: r.to_metadata() for sub, r in results.items()}
    _print_results(reporter, results)

    failures = {sub: r.error or "" for sub, r in results.items() if r.result == FAILED}
    if len(failures) == len(results):
        raise NoSubscriptionGrantedError(failures)
    outcome.message = f"Datadog has access on {len(results) - len(failures)} of {len(results)} subscriptions."
    if failures:
        outcome.status = Status.WARN
        outcome.message += f" Couldn't grant on: {format_failures(failures)}."
    return results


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
    failed = [s for s, r in results.items() if r.result == FAILED]
    print()
    print("=" * 60)
    print(f"✅ Datadog can now install the Agent on VMs in {len(ok)} subscription(s).")
    if failed:
        print(f"⚠ {len(failed)} subscription(s) weren't granted. {RETRY_HINT}")
    print("=" * 60)


def _check_datadog_keys(config: Config) -> None:
    """Warn when the Datadog keys can't be verified. Only progress reporting needs them, so the grant goes on."""
    try:
        validate_api_key(config.api_key, config.site)
        validate_app_key(config.api_key, config.app_key, config.site)
    except Exception:
        print(f"⚠ {KEYS_UNVERIFIED_WARNING}", file=sys.stderr)


def _raise_cancelled(*_args: object) -> None:
    raise KeyboardInterrupt


def main() -> None:
    # Closing Cloud Shell sends SIGHUP. Handle it like Ctrl-C so the Datadog page doesn't wait forever.
    for signum in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(signum, _raise_cancelled)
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

    try:
        _check_datadog_keys(config)
        results = run(config, Reporter(config.workflow_id))
    except UserActionRequiredError as e:
        print(f"\n❌ {e.user_action_message}", file=sys.stderr)
        sys.exit(1)
    except KeyboardInterrupt:
        try:
            print("\nCancelled.", file=sys.stderr)
            sys.stdout.flush()
            sys.stderr.flush()
        finally:
            # A normal exit waits for worker threads, which can keep retrying to grant access for minutes. This also has
            # to run when the terminal is gone and printing fails.
            os._exit(130)
    except Exception as e:
        print(f"\n❌ Failed: {describe_error(e)}", file=sys.stderr)
        sys.exit(1)

    _print_summary(results)


if __name__ == "__main__":
    main()
