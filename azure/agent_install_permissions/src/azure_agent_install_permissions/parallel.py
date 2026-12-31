# Unless explicitly stated otherwise all files in this repository are licensed under the Apache-2 License.

# This product includes software developed at Datadog (https://www.datadoghq.com/) Copyright 2026 Datadog, Inc.

from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from typing import Callable, TypeVar

from .constants import MAX_AZ_WORKERS

T = TypeVar("T")
R = TypeVar("R")


def map_parallel(function: Callable[[T], R], items: Sequence[T]) -> list[R]:
    """Run the function on every item in parallel. Keeps the input order, and raises the first error.

    An error or Ctrl-C is raised right away instead of after the calls that are still running or retrying.
    """
    executor = ThreadPoolExecutor(max_workers=min(len(items), MAX_AZ_WORKERS) or 1)
    try:
        return list(executor.map(function, items))
    finally:
        executor.shutdown(wait=False, cancel_futures=True)
