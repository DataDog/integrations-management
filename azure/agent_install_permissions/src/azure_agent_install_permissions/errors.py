# Unless explicitly stated otherwise all files in this repository are licensed under the Apache-2 License.

# This product includes software developed at Datadog (https://www.datadoghq.com/) Copyright 2026 Datadog, Inc.

from az_shared.errors import UserActionRequiredError

from .constants import ASSIGN_ROLES_ACTION, CUSTOM_ROLE_NAME, FALLBACK_ROLE_NAME

ADMIN_HINT = "Ask an Owner or User Access Administrator on these subscriptions to run this command instead."


def _bullets(items: list[str]) -> str:
    return "\n".join(f"  - {i}" for i in items)


class ServicePrincipalNotFoundError(UserActionRequiredError):
    def __init__(self, client_id: str, tenant_id: str):
        super().__init__(
            f"Service principal for client ID {client_id} not found in tenant {tenant_id}",
            f"The app registration {client_id} wasn't found in the Azure tenant you're signed in to ({tenant_id}). "
            "Sign in to the tenant that holds it with `az login --tenant <tenant ID>` and run the command again.",
        )


class WrongTenantError(UserActionRequiredError):
    def __init__(self, expected_tenant: str, signed_in_tenant: str):
        super().__init__(
            f"Signed in to tenant {signed_in_tenant}, expected {expected_tenant}",
            f"You're signed in to Azure tenant {signed_in_tenant}, but the app registration is in {expected_tenant}. "
            f"Run `az login --tenant {expected_tenant}` and run the command again.",
        )


class TenantNotFoundError(UserActionRequiredError):
    def __init__(self, tenant: str, detail: str):
        super().__init__(
            f"Couldn't resolve tenant {tenant}: {detail}",
            f"Azure doesn't recognize the tenant {tenant} configured for this app registration in Datadog. "
            "Check the tenant in the Datadog Azure integration, or run `az login --tenant <tenant ID>` "
            "on the right tenant and run the command again.",
        )


class NoUsableSubscriptionError(UserActionRequiredError):
    def __init__(self, subscriptions: list[str]):
        super().__init__(
            "No subscription where the user can assign roles",
            f"You don't have permission to assign roles ({ASSIGN_ROLES_ACTION}) on any of these subscriptions:\n"
            f"{_bullets(subscriptions)}\n{ADMIN_HINT}",
        )


class FallbackDeclinedError(UserActionRequiredError):
    def __init__(self, subscriptions: list[str]):
        super().__init__(
            f"{FALLBACK_ROLE_NAME} declined",
            f"You can't create the {CUSTOM_ROLE_NAME} custom role on these subscriptions, and you chose not to use "
            f"{FALLBACK_ROLE_NAME} instead:\n{_bullets(subscriptions)}\n{ADMIN_HINT}",
        )


class CustomRoleNameConflictError(UserActionRequiredError):
    def __init__(self, error_message: str):
        super().__init__(
            error_message,
            f"Another custom role named {CUSTOM_ROLE_NAME} already exists in this tenant. "
            "Rename or delete it, then run the command again.",
        )


class RoleWriteDeniedError(Exception):
    """Azure denied writing the custom role, e.g. because of a deny assignment or a scope the user can't write."""


class NoSubscriptionGrantedError(UserActionRequiredError):
    def __init__(self, failures: dict[str, str]):
        super().__init__(
            "No subscription was granted access",
            "Datadog couldn't be given access on any subscription:\n"
            + _bullets([f"{sub}: {reason}" for sub, reason in failures.items()]),
        )
