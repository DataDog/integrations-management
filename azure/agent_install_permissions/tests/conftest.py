# Unless explicitly stated otherwise all files in this repository are licensed under the Apache-2 License.

# This product includes software developed at Datadog (https://www.datadoghq.com/) Copyright 2026 Datadog, Inc.

from unittest.mock import patch

import pytest


@pytest.fixture(autouse=True)
def _no_az_version():
    """The shared errors append `az version` output, which would run the real Azure CLI in every test."""
    with (
        patch("az_shared.errors.get_az_and_python_version", return_value=""),
        patch("az_shared.execute_cmd.get_az_and_python_version", return_value=""),
    ):
        yield
