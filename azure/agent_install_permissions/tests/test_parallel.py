# Unless explicitly stated otherwise all files in this repository are licensed under the Apache-2 License.

# This product includes software developed at Datadog (https://www.datadoghq.com/) Copyright 2026 Datadog, Inc.

import threading

import pytest

from azure_agent_install_permissions.parallel import map_parallel


def test_keeps_the_order():
    assert map_parallel(lambda n: n * 2, [3, 1, 2]) == [6, 2, 4]


def test_accepts_nothing():
    assert map_parallel(str, []) == []


def test_an_interrupt_does_not_wait_for_running_calls_or_start_queued_ones():
    release = threading.Event()
    started = []

    def work(n):
        started.append(n)
        if n == 0:
            raise KeyboardInterrupt
        release.wait(timeout=5)

    timer = threading.Timer(5, release.set)
    timer.start()
    try:
        with pytest.raises(KeyboardInterrupt):
            map_parallel(work, range(50))
        assert not release.is_set()
        assert len(started) < 50
    finally:
        release.set()
        timer.cancel()
