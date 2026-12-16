# Unless explicitly stated otherwise all files in this repository are licensed under the Apache-2 License.

# This product includes software developed at Datadog (https://www.datadoghq.com/) Copyright 2026 Datadog, Inc.

"""The Datadog Agent Installation custom role, and the Virtual Machine Contributor fallback prompt."""

import json
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Callable, Optional

from az_shared.execute_cmd import execute, execute_json
from common.shell import Cmd

from .constants import (
    ARM_URL,
    AUTHORIZATION_API_VERSION,
    CUSTOM_ROLE_ACTIONS,
    CUSTOM_ROLE_DESCRIPTION,
    CUSTOM_ROLE_ID,
    CUSTOM_ROLE_NAME,
    FALLBACK_ROLE_NAME,
)
from .errors import CustomRoleNameConflictError

MAX_WORKERS = 10
ROLE_READY_TIMEOUT_SECONDS = 120
ROLE_READY_POLL_SECONDS = 5
NAME_CONFLICT_ERROR = "RoleDefinitionWithSameNameExists"


@dataclass(frozen=True)
class CustomRoleResult:
    role_definition_id: str
    result: str  # created, updated or unchanged


def _role_definition_url(scope: str) -> str:
    return (
        f"{ARM_URL}{scope}/providers/Microsoft.Authorization/roleDefinitions/{CUSTOM_ROLE_ID}"
        f"?api-version={AUTHORIZATION_API_VERSION}"
    )


def get_role_definition(subscription_id: str) -> Optional[dict]:
    """Read the custom role at a subscription. None if it doesn't exist or isn't assignable there."""
    try:
        return execute_json(Cmd(["az", "rest"]).param("-u", _role_definition_url(f"/subscriptions/{subscription_id}")))
    except Exception:
        return None


def _first_found(subscriptions: list[str]) -> Optional[dict]:
    if not subscriptions:
        return None
    with ThreadPoolExecutor(max_workers=min(len(subscriptions), MAX_WORKERS)) as executor:
        return next((d for d in executor.map(get_role_definition, subscriptions) if d), None)


def list_tenant_subscriptions(tenant_id: str) -> list[str]:
    result = execute_json(
        Cmd(["az", "account", "list"])
        .param("--query", f"[?tenantId=='{tenant_id}'].id")
        .param("--output", "json")
    )
    return [s.lower() for s in result or []]


def find_role_definition(subscriptions: list[str], tenant_id: str) -> Optional[dict]:
    """Find the custom role if an earlier run created it.

    A role definition can only be read at a scope it's assignable at. When an earlier run covered other
    subscriptions, look at every subscription the user can see, so its scopes are kept rather than overwritten.
    """
    found = _first_found(subscriptions)
    if found:
        return found
    others = [s for s in list_tenant_subscriptions(tenant_id) if s not in subscriptions]
    return _first_found(others)


def _role_definition_body(assignable_scopes: list[str]) -> dict:
    return {
        "properties": {
            "roleName": CUSTOM_ROLE_NAME,
            "description": CUSTOM_ROLE_DESCRIPTION,
            "type": "CustomRole",
            "permissions": [{"actions": CUSTOM_ROLE_ACTIONS, "notActions": []}],
            "assignableScopes": assignable_scopes,
        }
    }


def _is_up_to_date(definition: dict, assignable_scopes: list[str]) -> bool:
    properties = definition.get("properties") or {}
    permissions = properties.get("permissions") or []
    if len(permissions) != 1 or permissions[0].get("notActions"):
        return False
    actions = {a.lower() for a in permissions[0].get("actions") or []}
    existing_scopes = {s.lower() for s in properties.get("assignableScopes") or []}
    return actions == {a.lower() for a in CUSTOM_ROLE_ACTIONS} and existing_scopes == {
        s.lower() for s in assignable_scopes
    }


def _put_role_definition(subscription_id: str, assignable_scopes: list[str]) -> None:
    try:
        execute(
            Cmd(["az", "rest"])
            .param("--method", "put")
            .param("-u", _role_definition_url(f"/subscriptions/{subscription_id}"))
            .param("--body", json.dumps(_role_definition_body(assignable_scopes)))
        )
    except RuntimeError as e:
        if NAME_CONFLICT_ERROR in str(e):
            raise CustomRoleNameConflictError(str(e)) from e
        raise


def wait_for_role_definition(
    subscriptions: list[str], sleep: Callable[[float], None] = time.sleep, clock: Callable[[], float] = time.monotonic
) -> None:
    """Wait until the role can be read at every subscription, since Azure applies role definitions asynchronously."""
    deadline = clock() + ROLE_READY_TIMEOUT_SECONDS
    pending = list(subscriptions)
    while True:
        pending = [s for s in pending if not get_role_definition(s)]
        if not pending:
            return
        if clock() >= deadline:
            raise TimeoutError(
                f"The {CUSTOM_ROLE_NAME} role still isn't available on {', '.join(pending)} "
                f"after {ROLE_READY_TIMEOUT_SECONDS} seconds"
            )
        sleep(ROLE_READY_POLL_SECONDS)


def ensure_custom_role(
    subscriptions: list[str], tenant_id: str, sleep: Callable[[float], None] = time.sleep
) -> CustomRoleResult:
    """Create the custom role, or update it so it has exactly our actions and can be assigned on these subscriptions.

    Existing assignable scopes are kept, so a run never takes the role away from subscriptions an earlier run covered.
    """
    wanted = [f"/subscriptions/{s}" for s in subscriptions]
    existing = find_role_definition(subscriptions, tenant_id)
    if existing:
        scopes = list((existing.get("properties") or {}).get("assignableScopes") or [])
        known = {s.lower() for s in scopes}
        scopes += [s for s in wanted if s.lower() not in known]
        result = "unchanged" if _is_up_to_date(existing, scopes) else "updated"
    else:
        scopes = wanted
        result = "created"

    if result != "unchanged":
        _put_role_definition(subscriptions[0], scopes)
        wait_for_role_definition(subscriptions, sleep=sleep)

    return CustomRoleResult(role_definition_id=CUSTOM_ROLE_ID, result=result)


def _read_answer(prompt: str) -> Optional[str]:
    """Read a line from the user's terminal, even when stdin is a pipe. None if there is no terminal."""
    if sys.stdin is not None and sys.stdin.isatty():
        try:
            return input(prompt)
        except EOFError:
            return None
    try:
        with open("/dev/tty", "r+") as tty:
            tty.write(prompt)
            tty.flush()
            return tty.readline()
    except OSError:
        return None


def confirm_fallback(subscriptions: list[str], read_answer: Callable[[str], Optional[str]] = _read_answer) -> bool:
    """Ask before using Virtual Machine Contributor. Only an explicit yes counts."""
    print()
    print(f"    ⚠ You can't create the {CUSTOM_ROLE_NAME} custom role on:")
    for s in subscriptions:
        print(f"        - {s}")
    print(f"      Datadog can use the built-in {FALLBACK_ROLE_NAME} role there instead.")
    print("      It grants much more than Datadog needs, including deleting, restarting and reconfiguring VMs.")
    answer = read_answer(f"      Use {FALLBACK_ROLE_NAME} on these subscriptions? [y/N] ")
    if answer is None:
        print(f"\n    ℹ No terminal to confirm with, so {FALLBACK_ROLE_NAME} won't be used.")
        return False
    return answer.strip().lower() in ("y", "yes")
