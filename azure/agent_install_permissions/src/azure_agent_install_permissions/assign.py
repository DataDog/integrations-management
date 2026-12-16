# Unless explicitly stated otherwise all files in this repository are licensed under the Apache-2 License.

# This product includes software developed at Datadog (https://www.datadoghq.com/) Copyright 2026 Datadog, Inc.

"""Assigning the chosen role to the app registration's service principal on each subscription."""

import re
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Callable, Optional

from az_shared.execute_cmd import execute
from common.shell import Cmd

from .constants import role_definition_id

MAX_WORKERS = 10
ASSIGNMENT_EXISTS_ERROR = "RoleAssignmentExists"
ROLE_NOT_READY_ERROR = "RoleDefinitionDoesNotExist"
ROLE_NOT_READY_RETRIES = 6
ROLE_NOT_READY_DELAY_SECONDS = 10

GRANTED = "granted"
ALREADY_ASSIGNED = "already_assigned"
FAILED = "failed"


@dataclass(frozen=True)
class AssignmentResult:
    result: str
    role: Optional[str]
    error: Optional[str] = None

    def to_metadata(self) -> dict:
        metadata = {"result": self.result, "role": self.role}
        if self.error:
            metadata["error"] = self.error
        return metadata


@dataclass(frozen=True)
class AssignmentTarget:
    role_name: str
    role_id: str


def _reason(e: Exception) -> str:
    """Azure's error text without the command echo and the az/python version footer the shared errors add."""
    text = str(e)
    if "\nstderr:" in text:
        text = text.split("\nstderr:", 1)[1]
    return re.split(r"\n(?:az version:|Could not retrieve 'az version')", text)[0].strip()


def assign_role(
    subscription_id: str,
    principal_id: str,
    target: AssignmentTarget,
    sleep: Callable[[float], None] = time.sleep,
) -> AssignmentResult:
    cmd = (
        Cmd(["az", "role", "assignment", "create"])
        .param("--assignee-object-id", principal_id)
        .param("--assignee-principal-type", "ServicePrincipal")
        .param("--role", role_definition_id(subscription_id, target.role_id))
        .param("--scope", f"/subscriptions/{subscription_id}")
    )
    for attempt in range(ROLE_NOT_READY_RETRIES):
        try:
            execute(cmd)
            return AssignmentResult(GRANTED, target.role_name)
        except Exception as e:
            if ASSIGNMENT_EXISTS_ERROR in str(e):
                return AssignmentResult(ALREADY_ASSIGNED, target.role_name)
            if ROLE_NOT_READY_ERROR in str(e) and attempt < ROLE_NOT_READY_RETRIES - 1:
                sleep(ROLE_NOT_READY_DELAY_SECONDS)
                continue
            return AssignmentResult(FAILED, target.role_name, _reason(e))
    raise AssertionError("unreachable")


def assign_roles(
    targets: dict[str, AssignmentTarget],
    principal_id: str,
    sleep: Callable[[float], None] = time.sleep,
) -> dict[str, AssignmentResult]:
    """Assign each subscription's role in parallel. Failures are returned per subscription, never raised."""
    if not targets:
        return {}
    subscriptions = list(targets)
    with ThreadPoolExecutor(max_workers=min(len(subscriptions), MAX_WORKERS)) as executor:
        results = list(executor.map(lambda s: assign_role(s, principal_id, targets[s], sleep), subscriptions))
    return dict(zip(subscriptions, results))
