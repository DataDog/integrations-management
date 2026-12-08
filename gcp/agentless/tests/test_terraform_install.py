# Unless explicitly stated otherwise all files in this repository are licensed under the Apache-2 License.
# This product includes software developed at Datadog (https://www.datadoghq.com/) Copyright 2025 Datadog, Inc.

import hashlib
import io
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from gcp_agentless_setup import terraform_install
from gcp_agentless_setup.errors import TerraformError


class TestTerraformInstallChecksums(unittest.TestCase):
    def make_archive(self):
        archive = io.BytesIO()
        with zipfile.ZipFile(archive, "w") as terraform_zip:
            terraform_zip.writestr("terraform", "terraform binary")
        return archive.getvalue()

    def install_paths(self, root):
        local_bin = root / "bin"
        return local_bin, local_bin / "terraform"

    def test_trusted_default_version_is_available_for_supported_architectures(self):
        self.assertEqual(
            terraform_install._expected_sha256("1.12.2", "linux_amd64"),
            "1eaed12ca41fcfe094da3d76a7e9aa0639ad3409c43be0103ee9f5a1ff4b7437",
        )
        self.assertEqual(
            terraform_install._expected_sha256("1.12.2", "linux_arm64"),
            "f8a0347dc5e68e6d60a9fa2db361762e7943ed084a773f28a981d988ceb6fdc9",
        )

    def test_missing_checksum_points_to_manual_install_before_download(self):
        with (
            patch.object(terraform_install, "_terraform_reports_version", return_value=False),
            patch.object(terraform_install, "_platform_slug", return_value="linux_amd64"),
            patch.object(terraform_install, "_TRUSTED_SHA256", {}),
            patch.object(terraform_install, "_download") as download,
        ):
            with self.assertRaises(TerraformError) as error:
                terraform_install.ensure_terraform()

        download.assert_not_called()
        self.assertIn("supported checksum map", error.exception.detail)
        self.assertIn("Install Terraform manually", error.exception.detail)

    def test_unsupported_architecture_points_to_manual_install_before_download(self):
        with (
            patch.object(terraform_install, "_terraform_reports_version", return_value=False),
            patch.object(terraform_install.platform, "machine", return_value="riscv64"),
            patch.object(terraform_install, "_download") as download,
        ):
            with self.assertRaises(TerraformError) as error:
                terraform_install.ensure_terraform()

        download.assert_not_called()
        self.assertIn("riscv64", error.exception.detail)
        self.assertIn("Install Terraform manually", error.exception.detail)

    def test_download_is_checked_before_installation(self):
        archive_bytes = self.make_archive()
        archive_digest = hashlib.sha256(archive_bytes).hexdigest()
        trusted_checksums = {
            "test-version": {"linux_amd64": archive_digest},
        }

        with tempfile.TemporaryDirectory() as temporary:
            local_bin, terraform_bin = self.install_paths(Path(temporary))

            def download_archive(url, destination):
                self.assertEqual(
                    url,
                    "https://releases.hashicorp.com/terraform/test-version/"
                    "terraform_test-version_linux_amd64.zip",
                )
                destination.write_bytes(archive_bytes)

            with (
                patch.object(terraform_install, "TERRAFORM_VERSION", "test-version"),
                patch.object(terraform_install, "LOCAL_BIN_DIR", local_bin),
                patch.object(terraform_install, "TERRAFORM_BIN", terraform_bin),
                patch.object(terraform_install, "_TRUSTED_SHA256", trusted_checksums),
                patch.object(terraform_install, "_platform_slug", return_value="linux_amd64"),
                patch.object(terraform_install, "_download", side_effect=download_archive),
            ):
                terraform_install._install_terraform(None)

            self.assertEqual(terraform_bin.read_text(), "terraform binary")

    def test_checksum_mismatch_fails_before_installation(self):
        archive_bytes = self.make_archive()
        trusted_checksums = {"test-version": {"linux_amd64": "0" * 64}}

        with tempfile.TemporaryDirectory() as temporary:
            local_bin, terraform_bin = self.install_paths(Path(temporary))

            def download_archive(url, destination):
                destination.write_bytes(archive_bytes)

            with (
                patch.object(terraform_install, "TERRAFORM_VERSION", "test-version"),
                patch.object(terraform_install, "LOCAL_BIN_DIR", local_bin),
                patch.object(terraform_install, "TERRAFORM_BIN", terraform_bin),
                patch.object(terraform_install, "_TRUSTED_SHA256", trusted_checksums),
                patch.object(terraform_install, "_platform_slug", return_value="linux_amd64"),
                patch.object(terraform_install, "_download", side_effect=download_archive),
            ):
                with self.assertRaises(TerraformError):
                    terraform_install._install_terraform(None)

            self.assertFalse(terraform_bin.exists())


if __name__ == "__main__":
    unittest.main()
