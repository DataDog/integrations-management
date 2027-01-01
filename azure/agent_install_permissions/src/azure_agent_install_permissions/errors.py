# Unless explicitly stated otherwise all files in this repository are licensed under the Apache-2 License.

# This product includes software developed at Datadog (https://www.datadoghq.com/) Copyright 2026 Datadog, Inc.

import re
from typing import Optional

from az_shared.errors import (
    AccessError,
    InteractiveAuthenticationRequiredError,
    RateLimitExceededError,
    RefreshTokenError,
    UserActionRequiredError,
)

from .constants import CUSTOM_ROLE_NAME, FALLBACK_ROLE_NAME

DONT_SHARE = "Don't share yours: it contains your Datadog keys."


def _ask_to_run_their_own(who: str) -> str:
    return f"Ask {who} to open the Azure install page in Datadog and run their own command. {DONT_SHARE}"


def warn_about_sharing_once(message: str) -> str:
    before, warning, after = message.partition(DONT_SHARE)
    return before + warning + after.replace(f" {DONT_SHARE}", "")


ADMIN_HINT = _ask_to_run_their_own("an Owner or User Access Administrator on these subscriptions")
SHARED_ROLE_HINT = (
    _ask_to_run_their_own("someone who can create custom roles on all of those subscriptions")
    + " If one of those subscriptions no longer exists, remove it from the role's assignable scopes."
)
TENANT_ROLE_HINT = _ask_to_run_their_own("someone who can manage custom roles across the tenant")
ROLE_COVERAGE_HINT = _ask_to_run_their_own("someone who can create custom roles on every subscription it covers")
RETRY_HINT = "Fix the problems listed, then generate a new command in Datadog and run it."
ROLE_MISSING_ACTIONS_REASON = f"the {CUSTOM_ROLE_NAME} role is missing permissions Datadog needs"
TRY_AGAIN_HINT = "Generate a new command in Datadog and run it to try again."
# The Azure sign-in itself is unusable, so every other subscription would fail the same way.
SIGN_IN_ERRORS = (RefreshTokenError, InteractiveAuthenticationRequiredError)


MAX_LISTED_SUBSCRIPTIONS = 5


def _shorten(subscriptions: list[str]) -> str:
    listed = ", ".join(subscriptions[:MAX_LISTED_SUBSCRIPTIONS])
    more = len(subscriptions) - MAX_LISTED_SUBSCRIPTIONS
    return f"{listed} and {more} more" if more > 0 else listed


def format_failures(failures: dict[str, str]) -> str:
    """The first few failures, for the Datadog page. The terminal and the step metadata have all of them."""
    listed = "; ".join(f"{sub} ({reason})" for sub, reason in list(failures.items())[:MAX_LISTED_SUBSCRIPTIONS])
    more = len(failures) - MAX_LISTED_SUBSCRIPTIONS
    return f"{listed}; and {more} more" if more > 0 else listed


class NotSignedInError(UserActionRequiredError):
    def __init__(self):
        super().__init__(
            "Not signed in to Azure",
            "You're not signed in to Azure. Run `az login`. Then generate a new command in Datadog and run it.",
        )


class ServicePrincipalNotFoundError(UserActionRequiredError):
    def __init__(self, client_id: str, tenant_id: str):
        super().__init__(
            f"Service principal for client ID {client_id} not found in tenant {tenant_id}",
            f"The app registration {client_id} wasn't found in Azure tenant {tenant_id}. "
            "Check its client ID and tenant in the Datadog Azure integration. "
            "Then generate a new command in Datadog and run it.",
        )


class ServicePrincipalAccessDeniedError(UserActionRequiredError):
    def __init__(self, client_id: str):
        super().__init__(
            f"Not allowed to read the service principal for client ID {client_id}",
            f"You don't have permission to read the app registration {client_id} in Microsoft Entra ID. "
            + _ask_to_run_their_own("someone who can read app registrations and assign roles on these subscriptions"),
        )


class ServicePrincipalLookupError(UserActionRequiredError):
    def __init__(self, client_id: str, reason: str):
        super().__init__(
            f"Couldn't look up the service principal for client ID {client_id}: {reason}",
            f"Couldn't look up the app registration {client_id} in Microsoft Entra ID: {reason}. {TRY_AGAIN_HINT}",
        )


class WrongTenantError(UserActionRequiredError):
    def __init__(self, expected_tenant: str, signed_in_tenant: str):
        super().__init__(
            f"Signed in to tenant {signed_in_tenant}, expected {expected_tenant}",
            f"You're signed in to Azure tenant {signed_in_tenant}, but the app registration is in {expected_tenant}. "
            f"Run `az login --tenant {expected_tenant}`. Then generate a new command in Datadog and run it.",
        )


class TenantNotFoundError(UserActionRequiredError):
    def __init__(self, tenant: str, detail: str):
        super().__init__(
            f"Couldn't resolve tenant {tenant}: {detail}",
            f"Azure doesn't recognize the tenant {tenant} configured for this app registration in Datadog. "
            "Correct it in the Datadog Azure integration. Then generate a new command in Datadog and run it.",
        )


class NoSubscriptionsError(UserActionRequiredError):
    def __init__(self):
        super().__init__(
            "No subscriptions to grant access on",
            "Datadog doesn't monitor any subscriptions for this app registration yet. "
            "Add them in the Datadog Azure integration. Then generate a new command in Datadog and run it.",
        )


class NoUsableSubscriptionError(UserActionRequiredError):
    def __init__(self, failures: dict[str, str], needs_admin: bool):
        hint = ADMIN_HINT if needs_admin else RETRY_HINT
        super().__init__(
            "No subscription where the user can grant access",
            f"Couldn't grant access on any subscription: {format_failures(failures)}. {hint}",
        )


class FallbackDeclinedError(UserActionRequiredError):
    def __init__(
        self,
        subscriptions: list[str],
        no_terminal: bool = False,
        role_reason: Optional[str] = None,
        hint: str = ADMIN_HINT,
    ):
        declined = (
            f"there was no terminal to ask whether to use {FALLBACK_ROLE_NAME} instead"
            if no_terminal
            else f"you chose not to use {FALLBACK_ROLE_NAME} instead"
        )
        super().__init__(
            f"{FALLBACK_ROLE_NAME} declined",
            f"You can't use the {CUSTOM_ROLE_NAME} custom role on {_shorten(subscriptions)}: {role_reason}. "
            f"Also, {declined}. {hint}"
            if role_reason
            else f"You can't create the {CUSTOM_ROLE_NAME} custom role on {_shorten(subscriptions)}, and {declined}. "
            f"{hint}",
        )


class RoleMissingActionsError(UserActionRequiredError):
    def __init__(self, hint: str):
        super().__init__(
            ROLE_MISSING_ACTIONS_REASON,
            f"The {CUSTOM_ROLE_NAME} role is missing permissions Datadog needs, and you can't update it. {hint}",
        )


class CustomRoleNameConflictError(UserActionRequiredError):
    def __init__(self, error_message: str):
        super().__init__(
            error_message,
            f"Another custom role named {CUSTOM_ROLE_NAME} already exists in this tenant. "
            "Rename or delete it. Then generate a new command in Datadog and run it.",
        )


class RoleSetupError(UserActionRequiredError):
    def __init__(self, reason: str):
        super().__init__(
            f"Couldn't set up the {CUSTOM_ROLE_NAME} role: {reason}",
            f"Couldn't set up the {CUSTOM_ROLE_NAME} role: {reason}. {TRY_AGAIN_HINT}",
        )


class RoleWriteDeniedError(Exception):
    """Azure denied writing the custom role, e.g. because of a deny assignment or a scope the user can't write."""


class SharedRoleWriteDeniedError(RoleWriteDeniedError):
    """The tenant's one custom role also covers subscriptions the user can't change it on.

    Azure lets a user edit a custom role only if they may write it on every one of its assignable scopes, so someone
    who manages only some subscriptions can't add theirs to a role another admin set up.
    """

    def __init__(self, error_message: str, subscriptions: list[str]):
        super().__init__(error_message)
        self.reason = "it also covers " + (
            f"subscriptions you can't manage ({_shorten(subscriptions)})"
            if subscriptions
            else "subscriptions you can't manage"
        )


class NoSubscriptionGrantedError(UserActionRequiredError):
    def __init__(self, failures: dict[str, str]):
        super().__init__(
            "No subscription was granted access",
            f"Granted on 0 of {len(failures)} subscriptions. Couldn't grant on: {format_failures(failures)}. "
            + RETRY_HINT,
        )


MAX_REASON_LENGTH = 300
_JSON_ERROR = re.compile(r'"code"\s*:\s*"(\w+)"\s*,\s*"message"\s*:\s*"((?:[^"\\]|\\.)*)"')
_CLI_ERROR = re.compile(r"\((\w+)\)\s*([^\n]*)")
# Azure CLI rejects a subscription it doesn't know before calling Azure, so there's no error code.
_CLI_SUBSCRIPTION_NOT_FOUND = re.compile(r"Subscription '[^']*' not found")
_KNOWN_REASONS = {
    "SubscriptionNotFound": "not visible to you in this tenant",
    "InvalidSubscriptionId": "not visible to you in this tenant",
    # The subscription belongs to another tenant than the one the user is signed in to.
    "InvalidAuthenticationTokenTenant": "not visible to you in this tenant",
    "DisabledSubscription": "the subscription is disabled",
    "ReadOnlyDisabledSubscription": "the subscription is disabled",
    "RequestDisallowedByPolicy": "blocked by an Azure Policy assignment",
    "RoleDefinitionDoesNotExist": f"the {CUSTOM_ROLE_NAME} role still isn't available here; try again in a few minutes",
    "PrincipalNotFound": "Azure can't find the app registration's service principal yet; try again in a few minutes",
}


def azure_error_text(e: BaseException) -> str:
    """Azure CLI's stderr for a failed command, without the command line the shared errors put in their message."""
    stderr = getattr(e.__cause__ or e.__context__, "stderr", None)
    if isinstance(stderr, str) and stderr.strip():
        return stderr
    text = str(e)
    if "\nstderr:" in text:
        text = text.split("\nstderr:", 1)[1]
    return re.split(r"\n(?:az version:|Could not retrieve 'az version')", text)[0]


def page_message(e: UserActionRequiredError) -> str:
    """The error's guidance without the raw Azure CLI output the shared errors append to it."""
    return e.user_action_message.split("\n\nError Details:", 1)[0]


def describe_error(e: BaseException, denied: str = "you don't have permission to do this") -> str:
    """A short reason a customer can act on, without command lines, tracebacks or version footers."""
    if isinstance(e, RateLimitExceededError):
        return "Azure is throttling requests; try again in a few minutes"
    text = azure_error_text(e)
    if _CLI_SUBSCRIPTION_NOT_FOUND.search(text):
        return _KNOWN_REASONS["SubscriptionNotFound"]
    match = _JSON_ERROR.search(text) or _CLI_ERROR.search(text)
    code = match.group(1) if match else None
    if code in _KNOWN_REASONS:
        return _KNOWN_REASONS[code]
    if code == "AuthorizationFailed" or (isinstance(e, AccessError) and not code):
        return denied
    if match:
        reason = f"{code}: {match.group(2).strip()}"
    else:
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        reason = lines[0].removeprefix("ERROR:").strip() if lines else type(e).__name__
    reason = reason.rstrip(".")
    return reason if len(reason) <= MAX_REASON_LENGTH else reason[: MAX_REASON_LENGTH - 1] + "…"
