# Unless explicitly stated otherwise all files in this repository are licensed under the Apache-2 License.

# This product includes software developed at Datadog (https://www.datadoghq.com/) Copyright 2026 Datadog, Inc.

"""Progress for the terminal and for the Datadog page, through the workflow-status API."""

import socket
import sys
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Optional
from urllib.error import URLError

from az_shared.errors import UserActionRequiredError
from az_shared.script_status import Status, StatusReporter

from .errors import TRY_AGAIN_HINT, describe_error, page_message

CANCELLED_MESSAGE = (
    "Cancelled. Some subscriptions may already have access. Generate a new command in Datadog and run it to finish."
)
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
    Step.PREFLIGHT: "Checking the app registration and subscriptions",
    Step.ROLE: "Preparing the role",
    Step.ASSIGN: "Granting access on each subscription",
}


@dataclass
class StepOutcome:
    """Filled in by the code running a step: what to report when it ends without raising."""

    metadata: dict[str, Any] = field(default_factory=dict)
    status: Status = Status.FINISHED
    message: Optional[str] = None


class _PageStatus(Enum):
    """Statuses the Datadog page reads where they differ from the shared Status values."""

    WARNING = "warning"
    USER_ACTIONABLE_ERROR = "user_actionable_error"


_PAGE_STATUSES = {Status.WARN: _PageStatus.WARNING, Status.USER_ACTIONABLE_ERROR: _PageStatus.USER_ACTIONABLE_ERROR}


class PageStatusReporter(StatusReporter):
    """The shared reporter, sending the warning and error statuses the Datadog page understands."""

    def report(self, step_id: str, status: Status, message: str, metadata: Optional[dict] = None) -> None:
        # The shared reporter only reads status.value.
        super().report(step_id, _PAGE_STATUSES.get(status, status), message, metadata)  # type: ignore[arg-type]


def _is_timeout(e: BaseException) -> bool:
    timeouts = (TimeoutError, socket.timeout)
    return isinstance(e, timeouts) or (isinstance(e, URLError) and isinstance(e.reason, timeouts))


class Reporter:
    def __init__(self, workflow_id: str, status_reporter: Optional[StatusReporter] = None):
        self.status = status_reporter or PageStatusReporter(WORKFLOW_TYPE, workflow_id)
        self._step_number = 0
        self._report_failed = False
        self._skip_in_progress = False

    def _report(self, step: Step, status: Status, message: str, metadata: Optional[dict] = None) -> None:
        """Best effort: an outage of the workflow-status API must not stop the grant itself."""
        if self._skip_in_progress and status is Status.IN_PROGRESS:
            return
        try:
            self.status.report(step.value, status, message, metadata or None)
        except Exception as e:
            if not self._report_failed:
                self._report_failed = True
                print("    ⚠ Couldn't report progress to Datadog. Setup continues.", file=sys.stderr)
            # Each report can wait for the full timeout again, so once the API hangs only send how each step ended.
            # Without those, the Datadog page would wait forever.
            if _is_timeout(e):
                self._skip_in_progress = True

    @contextmanager
    def step(self, step: Step) -> Generator[StepOutcome, None, None]:
        self._step_number += 1
        print(f"\n[{self._step_number}/{len(STEP_TITLES)}] {STEP_TITLES[step]}...")
        outcome = StepOutcome()
        try:
            self._report(step, Status.IN_PROGRESS, f"{STEP_TITLES[step]}...")
            yield outcome
        except UserActionRequiredError as e:
            self._report(step, Status.USER_ACTIONABLE_ERROR, page_message(e), outcome.metadata)
            raise
        except KeyboardInterrupt:
            self._report(step, Status.CANCELLED, CANCELLED_MESSAGE, outcome.metadata)
            raise
        except Exception as e:
            self._report(
                step, Status.FAILED, f"Something went wrong: {describe_error(e)}. {TRY_AGAIN_HINT}", outcome.metadata
            )
            raise
        else:
            self._report(step, outcome.status, outcome.message or f"{STEP_TITLES[step]}: done", outcome.metadata)

    def done(self, message: str) -> None:
        self._report(Step.DONE, Status.FINISHED, message)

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
