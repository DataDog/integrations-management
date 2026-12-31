# Unless explicitly stated otherwise all files in this repository are licensed under the Apache-2 License.

# This product includes software developed at Datadog (https://www.datadoghq.com/) Copyright 2026 Datadog, Inc.

"""The Datadog Agent Installation custom role, and the Virtual Machine Contributor fallback prompt."""

import json
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Callable, Optional

from az_shared.errors import AccessError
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
    MAX_AZ_WORKERS,
)
from .errors import (
    SIGN_IN_ERRORS,
    CustomRoleNameConflictError,
    RoleWriteDeniedError,
    SharedRoleWriteDeniedError,
    azure_error_text,
)
from .permissions import Permission, allows

ROLE_READY_TIMEOUT_SECONDS = 120
ROLE_READY_POLL_SECONDS = 5
NAME_CONFLICT_ERROR = "RoleDefinitionWithSameNameExists"
ROLE_NOT_FOUND_ERROR = "RoleDefinitionDoesNotExist"
LINKED_SCOPE_DENIED_ERROR = "LinkedAuthorizationFailed"
_GUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.IGNORECASE)


def _role_definition_url(scope: str = "") -> str:
    return (
        f"{ARM_URL}{scope}/providers/Microsoft.Authorization/roleDefinitions/{CUSTOM_ROLE_ID}"
        f"?api-version={AUTHORIZATION_API_VERSION}"
    )


def get_role_definition(subscription_id: Optional[str] = None) -> Optional[dict]:
    """Read the custom role at a subscription, or across the tenant when no subscription is given.

    Returns None only when Azure says the role doesn't exist there. Any other failure is raised: treating it as
    "absent" would make the next write drop the scopes an earlier run added.
    """
    scope = f"/subscriptions/{subscription_id}" if subscription_id else ""
    try:
        definition = execute_json(Cmd(["az", "rest"]).param("-u", _role_definition_url(scope)))
    except Exception as e:
        if ROLE_NOT_FOUND_ERROR in str(e):
            return None
        raise
    if not isinstance(definition, dict):
        raise RuntimeError(f"Unexpected response when reading the {CUSTOM_ROLE_NAME} role: {definition!r}")
    return definition


def _role_definition_body(assignable_scopes: list[str]) -> dict:
    return {
        "properties": {
            "roleName": CUSTOM_ROLE_NAME,
            "description": CUSTOM_ROLE_DESCRIPTION,
            "type": "CustomRole",
            "permissions": [
                {"actions": CUSTOM_ROLE_ACTIONS, "notActions": [], "dataActions": [], "notDataActions": []}
            ],
            "assignableScopes": assignable_scopes,
        }
    }


def _is_up_to_date(definition: dict, assignable_scopes: list[str]) -> bool:
    properties = definition.get("properties") or {}
    permissions = properties.get("permissions") or []
    if len(permissions) != 1:
        return False
    permission = permissions[0]
    if any(permission.get(key) for key in ("notActions", "dataActions", "notDataActions")):
        return False
    actions = {a.lower() for a in permission.get("actions") or []}
    existing_scopes = {s.lower() for s in properties.get("assignableScopes") or []}
    return (
        properties.get("roleName") == CUSTOM_ROLE_NAME
        and properties.get("description") == CUSTOM_ROLE_DESCRIPTION
        and actions == {a.lower() for a in CUSTOM_ROLE_ACTIONS}
        and existing_scopes == {s.lower() for s in assignable_scopes}
    )


def has_needed_actions(definition: dict) -> bool:
    """Whether the role lets Datadog do everything it needs, even if it differs from our definition otherwise."""
    permissions = [
        Permission(p.get("actions") or [], p.get("notActions") or [])
        for p in (definition.get("properties") or {}).get("permissions") or []
    ]
    return all(allows(permissions, action) for action in CUSTOM_ROLE_ACTIONS)


def covered_subscriptions(definition: dict, subscriptions: list[str]) -> list[str]:
    """The subscriptions the role can already be assigned on, without changing it."""
    scopes = {s.lower() for s in (definition.get("properties") or {}).get("assignableScopes") or []}
    return [s for s in subscriptions if f"/subscriptions/{s}".lower() in scopes]


def _denied_linked_subscriptions(error_text: str, assignable_scopes: list[str]) -> list[str]:
    """The role's subscriptions that Azure's error names as the ones the user can't write the role on."""
    named = {match.lower() for match in _GUID.findall(error_text.partition("however")[2])}
    subscriptions = [scope.rsplit("/", 1)[-1] for scope in assignable_scopes]
    return [s for s in subscriptions if s.lower() in named]


def _put_role_definition(subscription_id: str, assignable_scopes: list[str]) -> None:
    try:
        execute(
            Cmd(["az", "rest"])
            .param("--method", "put")
            .param("-u", _role_definition_url(f"/subscriptions/{subscription_id}"))
            .param("--body", json.dumps(_role_definition_body(assignable_scopes)))
        )
    except AccessError as e:
        error_text = azure_error_text(e)
        if LINKED_SCOPE_DENIED_ERROR in error_text:
            denied = _denied_linked_subscriptions(error_text, assignable_scopes)
            raise SharedRoleWriteDeniedError(str(e), denied) from e
        raise RoleWriteDeniedError(str(e)) from e
    except RuntimeError as e:
        if NAME_CONFLICT_ERROR in str(e):
            raise CustomRoleNameConflictError(str(e)) from e
        raise


def _is_role_visible(subscription_id: str) -> bool:
    try:
        return bool(get_role_definition(subscription_id))
    except SIGN_IN_ERRORS:
        raise
    except Exception:
        # The role is already written, so a failed read (e.g. throttling) only means it isn't confirmed yet.
        return False


def wait_for_role_definition(
    subscriptions: list[str], sleep: Callable[[float], None] = time.sleep, clock: Callable[[], float] = time.monotonic
) -> list[str]:
    """Wait until the role can be read at every subscription, since Azure applies role definitions asynchronously.

    Reads run in parallel and none starts after the timeout, so many subscriptions can't stretch the wait.
    Returns the subscriptions where it couldn't be read in time.
    """
    deadline = clock() + ROLE_READY_TIMEOUT_SECONDS
    pending = list(subscriptions)
    with ThreadPoolExecutor(max_workers=min(len(pending), MAX_AZ_WORKERS)) as executor:
        while True:
            visible = list(executor.map(lambda s: clock() < deadline and _is_role_visible(s), pending))
            pending = [s for s, is_visible in zip(pending, visible) if not is_visible]
            if not pending or clock() >= deadline:
                return pending
            sleep(ROLE_READY_POLL_SECONDS)


def ensure_custom_role(subscriptions: list[str], sleep: Callable[[float], None] = time.sleep) -> str:
    """Create the custom role, or update it so it has exactly our actions and can be assigned on these subscriptions.

    Existing assignable scopes are kept, so a run never takes the role away from subscriptions an earlier run covered.
    Returns "created", "updated" or "unchanged".

    Raises:
        AccessError: If Azure denies reading the role across the tenant.
        SharedRoleWriteDeniedError: If the role also covers subscriptions the user can't write it on.
        RoleWriteDeniedError: If Azure denies writing the role for another reason, even though the permission check
            allowed it.
        CustomRoleNameConflictError: If another custom role already has our role's name.
    """
    wanted = [f"/subscriptions/{s}" for s in subscriptions]
    existing = get_role_definition()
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
        pending = wait_for_role_definition(subscriptions, sleep=sleep)
        if pending:
            # Assigning retries while the role propagates, so a slow subscription can still succeed.
            print(
                f"    ⚠ The {CUSTOM_ROLE_NAME} role isn't visible yet on {', '.join(pending)}. "
                "Trying to grant it anyway."
            )

    return result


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


def confirm_fallback(
    subscriptions: list[str], read_answer: Callable[[str], Optional[str]] = _read_answer
) -> Optional[bool]:
    """Ask before using Virtual Machine Contributor. Only an explicit yes counts. None if there was no terminal."""
    print()
    print(f"    ⚠ You can't use the {CUSTOM_ROLE_NAME} custom role on:")
    for s in subscriptions:
        print(f"        - {s}")
    print(f"      Datadog can use the built-in {FALLBACK_ROLE_NAME} role there instead.")
    print("      It grants much more than Datadog needs, including deleting, restarting and reconfiguring VMs.")
    answer = read_answer(f"      Use {FALLBACK_ROLE_NAME} on these subscriptions? [y/N] ")
    if answer is None:
        print(f"\n    ℹ No terminal to confirm with, so {FALLBACK_ROLE_NAME} won't be used.")
        return None
    return answer.strip().lower() in ("y", "yes")
