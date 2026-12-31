# Unless explicitly stated otherwise all files in this repository are licensed under the Apache-2 License.

# This product includes software developed at Datadog (https://www.datadoghq.com/) Copyright 2026 Datadog, Inc.

from unittest.mock import patch

import pytest

_commands = []


def _record_command(*args, **_kwargs):
    _commands.append(args)
    raise RuntimeError(f"Tests must not run commands: {args}")


# Started on import rather than in a fixture because parametrized errors are built during collection, and the shared
# errors append `az version` output.
patch("az_shared.errors.get_az_and_python_version", return_value="").start()
patch("az_shared.execute_cmd.get_az_and_python_version", return_value="").start()
patch("subprocess.run", _record_command).start()


@pytest.fixture(autouse=True)
def _no_commands():
    """Fail any test that reached the real Azure CLI, even if the code under test handled the error."""
    yield
    ran = list(_commands)
    _commands.clear()
    assert not ran
