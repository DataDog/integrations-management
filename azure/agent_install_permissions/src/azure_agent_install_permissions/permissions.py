# Unless explicitly stated otherwise all files in this repository are licensed under the Apache-2 License.

# This product includes software developed at Datadog (https://www.datadoghq.com/) Copyright 2026 Datadog, Inc.

"""What the signed-in user may do at a scope, honoring notActions.

Same matching rules as azure_integration_quickstart.actions; copied rather than moved into shared/src so this
package doesn't force a rebuild and release of every other Azure package.
"""

import re
from collections.abc import Iterable
from dataclasses import dataclass
from functools import lru_cache

from az_shared.execute_cmd import execute_json
from common.shell import Cmd

from .constants import ARM_URL, AUTHORIZATION_API_VERSION


@lru_cache(maxsize=256)
def _compile_wildcard(pattern: str) -> re.Pattern:
    return re.compile("^{}$".format(re.escape(pattern).replace(r"\*", ".*")))


def is_action_lte(a1: str, a2: str) -> bool:
    """Whether action a1 is covered by action a2, e.g. "Microsoft.Compute/virtualMachines/read" by "*/read"."""
    return bool(_compile_wildcard(a2.lower()).match(a1.lower()))


def is_action_overlapping(a1: str, a2: str) -> bool:
    return is_action_lte(a1, a2) or is_action_lte(a2, a1)


@dataclass
class Permission:
    """One entry of the Azure permissions API: granted actions minus notActions."""

    actions: list[str]
    not_actions: list[str]

    def allows(self, action: str) -> bool:
        return any(is_action_lte(action, a) for a in self.actions) and not any(
            is_action_overlapping(a, action) for a in self.not_actions
        )


def allows(permissions: Iterable[Permission], action: str) -> bool:
    """Whether any of the user's permissions at a scope allows the action."""
    return any(p.allows(action) for p in permissions)


def get_permissions(scope: str) -> list[Permission]:
    """Fetch the signed-in user's effective permissions at a scope, including ones inherited from above it."""
    url = f"{ARM_URL}{scope}/providers/Microsoft.Authorization/permissions?api-version={AUTHORIZATION_API_VERSION}"
    result = execute_json(Cmd(["az", "rest"]).param("-u", url).param("--query", "value")) or []
    return [Permission(p.get("actions") or [], p.get("notActions") or []) for p in result]
