# Unless explicitly stated otherwise all files in this repository are licensed under the Apache-2 License.

# This product includes software developed at Datadog (https://www.datadoghq.com/) Copyright 2026 Datadog, Inc.

"""Sign-in, service principal lookup and per-subscription permission checks."""

import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Optional
from urllib.error import HTTPError

from az_shared.auth import check_login
from az_shared.errors import AzCliNotAuthenticatedError
from az_shared.execute_cmd import execute_json
from common.requests import request
from common.shell import Cmd

from .config import GUID_PATTERN
from .constants import (
    ARM_URL,
    ASSIGN_ROLES_ACTION,
    AUTHORIZATION_API_VERSION,
    CREATE_ROLES_ACTION,
    CUSTOM_ROLE_ID,
    CUSTOM_ROLE_NAME,
    FALLBACK_ROLE_ID,
    FALLBACK_ROLE_NAME,
    MAX_AZ_WORKERS,
)
from .errors import (
    SIGN_IN_ERRORS,
    NotSignedInError,
    ServicePrincipalAccessDeniedError,
    ServicePrincipalLookupError,
    ServicePrincipalNotFoundError,
    TenantNotFoundError,
    WrongTenantError,
    describe_error,
)
from .permissions import allows, get_permissions

INVALID_SUBSCRIPTION_REASON = "not a valid subscription ID"
LOGIN_URL = "https://login.microsoftonline.com"


@dataclass(frozen=True)
class ServicePrincipal:
    object_id: str
    display_name: str


@dataclass(frozen=True)
class SubscriptionAccess:
    can_assign_roles: bool
    can_create_roles: bool
    existing_role: Optional[str]
    error: Optional[str] = None


def resolve_tenant_id(tenant: str) -> str:
    """Return the tenant GUID for a tenant GUID or custom domain.

    A domain is resolved through Entra ID's public OpenID configuration, which needs no sign-in or Graph permission.

    Raises:
        TenantNotFoundError: If Entra ID doesn't know the domain.
    """
    tenant = tenant.lower()
    if GUID_PATTERN.match(tenant):
        return tenant
    try:
        body, _ = request("GET", f"{LOGIN_URL}/{tenant}/v2.0/.well-known/openid-configuration")
    except HTTPError as e:
        if e.code not in (400, 404):
            raise
        raise TenantNotFoundError(tenant, f"HTTP {e.code}") from e
    issuer = json.loads(body).get("issuer", "")
    tenant_id = issuer.removeprefix(f"{LOGIN_URL}/").split("/", 1)[0].lower()
    if not GUID_PATTERN.match(tenant_id):
        raise TenantNotFoundError(tenant, f"unexpected issuer {issuer!r}")
    return tenant_id


def check_tenant(tenant: str) -> str:
    """Check the user is signed in to the app registration's tenant. Returns the tenant GUID.

    Raises:
        AzCliNotInstalledError: If Azure CLI isn't installed.
        NotSignedInError: If the user isn't signed in.
        TenantNotFoundError: If the configured tenant domain can't be resolved.
        WrongTenantError: If the user is signed in to another tenant.
    """
    try:
        account = json.loads(check_login())
    except AzCliNotAuthenticatedError as e:
        raise NotSignedInError() from e
    tenant_id = account["tenantId"].lower()
    if resolve_tenant_id(tenant) != tenant_id:
        raise WrongTenantError(tenant, tenant_id)
    return tenant_id


def find_service_principal(client_id: str, tenant_id: str) -> ServicePrincipal:
    """Find the app registration's service principal in the signed-in tenant.

    Raises:
        ServicePrincipalNotFoundError: If the service principal isn't in the signed-in tenant.
        ServicePrincipalAccessDeniedError: If the user can't read service principals in Entra ID.
        ServicePrincipalLookupError: If the lookup fails for another reason.
    """
    try:
        sp = execute_json(
            Cmd(["az", "ad", "sp", "show"])
            .param("--id", client_id)
            .param("--query", "{id:id, displayName:displayName}")
            .param("--output", "json")
        )
    except SIGN_IN_ERRORS:
        raise
    except Exception as e:
        text = str(e)
        if "Authorization_RequestDenied" in text or "Insufficient privileges" in text:
            raise ServicePrincipalAccessDeniedError(client_id) from e
        if "does not exist" in text or "doesn't exist" in text or "ResourceNotFound" in text:
            raise ServicePrincipalNotFoundError(client_id, tenant_id) from e
        raise ServicePrincipalLookupError(client_id, describe_error(e)) from e
    if not sp:
        raise ServicePrincipalNotFoundError(client_id, tenant_id)
    return ServicePrincipal(object_id=sp["id"], display_name=sp.get("displayName") or client_id)


def _applies_to_subscription(assignment_scope: str, subscription_scope: str) -> bool:
    """Whether an assignment returned for a subscription covers the whole subscription, not just a resource in it."""
    scope = assignment_scope.lower().rstrip("/")
    return scope in ("", subscription_scope.lower()) or scope.startswith("/providers/microsoft.management/")


def get_existing_role(subscription_id: str, principal_id: str) -> Optional[str]:
    """Return which of our roles the principal already has on the subscription, directly or inherited."""
    scope = f"/subscriptions/{subscription_id}"
    url = (
        f"{ARM_URL}{scope}/providers/Microsoft.Authorization/roleAssignments"
        f"?api-version={AUTHORIZATION_API_VERSION}&$filter=atScope()+and+assignedTo('{principal_id}')"
    )
    assignments = execute_json(Cmd(["az", "rest"]).param("-u", url).param("--query", "value")) or []
    role_ids = {
        a["properties"]["roleDefinitionId"].rsplit("/", 1)[-1].lower()
        for a in assignments
        if _applies_to_subscription(a["properties"].get("scope", ""), scope)
    }
    if CUSTOM_ROLE_ID in role_ids:
        return CUSTOM_ROLE_NAME
    if FALLBACK_ROLE_ID in role_ids:
        return FALLBACK_ROLE_NAME
    return None


def check_subscription(subscription_id: str, principal_id: str) -> SubscriptionAccess:
    """Check one subscription. Failures are returned, except an unusable sign-in, which would fail them all."""
    if not GUID_PATTERN.match(subscription_id):
        return SubscriptionAccess(False, False, None, INVALID_SUBSCRIPTION_REASON)
    try:
        permissions = get_permissions(f"/subscriptions/{subscription_id}")
    except SIGN_IN_ERRORS:
        raise
    except Exception as e:
        reason = describe_error(e, denied="you can't read your permissions on this subscription")
        return SubscriptionAccess(False, False, None, reason)
    try:
        existing_role = get_existing_role(subscription_id, principal_id)
    except Exception:
        existing_role = None
    return SubscriptionAccess(
        can_assign_roles=allows(permissions, ASSIGN_ROLES_ACTION),
        can_create_roles=allows(permissions, CREATE_ROLES_ACTION),
        existing_role=existing_role,
    )


def check_subscriptions(subscriptions: list[str], principal_id: str) -> dict[str, SubscriptionAccess]:
    """Check every subscription in parallel. Keeps the input order."""
    with ThreadPoolExecutor(max_workers=min(len(subscriptions), MAX_AZ_WORKERS) or 1) as executor:
        results = list(executor.map(lambda s: check_subscription(s, principal_id), subscriptions))
    return dict(zip(subscriptions, results))
