# Unless explicitly stated otherwise all files in this repository are licensed under the Apache-2 License.

# This product includes software developed at Datadog (https://www.datadoghq.com/) Copyright 2026 Datadog, Inc.

"""Progress for the terminal and for the Datadog page, through the workflow-status API."""

import sys
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Optional

from az_shared.errors import UserActionRequiredError
from az_shared.script_status import Status, StatusReporter

WORKFLOW_TYPE = "azure-agent-install-permissions"


class Step(str, Enum):
    """Step IDs the Datadog page reads. Changing one breaks the page."""

    LOGIN = "login"
    PREFLIGHT = "preflight"
    ROLE = "role"
    ASSIGN = "assign"
    DONE = "done"


STEP_TITLES = {
    Step.LOGIN: "Checking your Azure sign-in",
    Step.PREFLIGHT: "Checking your permissions",
    Step.ROLE: "Preparing the role",
    Step.ASSIGN: "Granting access on each subscription",
}


@dataclass
class StepOutcome:
    """Filled in by the code running a step: what to report when it ends without raising."""

    metadata: dict[str, Any] = field(default_factory=dict)
    status: Status = Status.FINISHED


class Reporter:
    def __init__(self, workflow_id: str, status_reporter: Optional[StatusReporter] = None):
        # best_effort: an outage of the workflow-status API must not stop the grant itself.
        self.status = status_reporter or StatusReporter(WORKFLOW_TYPE, workflow_id, best_effort=True)
        self._step_number = 0

    @contextmanager
    def step(self, step: Step) -> Generator[StepOutcome, None, None]:
        self._step_number += 1
        print(f"\n[{self._step_number}/{len(STEP_TITLES)}] {STEP_TITLES[step]}...")
        self.status.report(step.value, Status.IN_PROGRESS, f"{step.value}: {Status.IN_PROGRESS.value}")
        outcome = StepOutcome()
        try:
            yield outcome
        except UserActionRequiredError as e:
            self.status.report(step.value, Status.USER_ACTIONABLE_ERROR, e.user_action_message, outcome.metadata or None)
            raise
        except KeyboardInterrupt:
            self.status.report(step.value, Status.CANCELLED, f"{step.value}: cancelled", outcome.metadata or None)
            raise
        except Exception as e:
            self.status.report(step.value, Status.FAILED, f"{step.value}: {e}", outcome.metadata or None)
            raise
        else:
            self.status.report(
                step.value, outcome.status, f"{step.value}: {outcome.status.value}", outcome.metadata or None
            )

    def done(self) -> None:
        self.status.report(Step.DONE.value, Status.FINISHED, f"{Step.DONE.value}: {Status.FINISHED.value}")

    @staticmethod
    def success(message: str) -> None:
        print(f"    ✓ {message}")

    @staticmethod
    def info(message: str) -> None:
        print(f"    ℹ {message}")

    @staticmethod
    def warning(message: str) -> None:
        print(f"    ⚠ {message}")

    @staticmethod
    def error(message: str) -> None:
        print(f"    ❌ {message}", file=sys.stderr)
