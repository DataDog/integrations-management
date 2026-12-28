# Unless explicitly stated otherwise all files in this repository are licensed under the Apache-2 License.

# This product includes software developed at Datadog (https://www.datadoghq.com/) Copyright 2025 Datadog, Inc.

import json
import shlex
from unittest import TestCase
from unittest.mock import MagicMock
from unittest.mock import patch as mock_patch

from az_shared.errors import FatalError, ResourceGroupNotFoundError, ResourceNotFoundError
from azure_logging_install import resource_setup
from azure_logging_install.configuration import Configuration, ControlPlane, ControlPlaneType

from logging_install.tests.test_data import (
    CONTROL_PLANE_ID,
    CONTROL_PLANE_REGION,
    CONTROL_PLANE_RESOURCE_GROUP,
    CONTROL_PLANE_SUBSCRIPTION_ID,
    get_test_config,
)

STORAGE_ACCOUNT_NAME = "teststorageaccount"
CONTAINER_APP_ENV_NAME = "test-env"
CONTAINER_APP_JOB_NAME = "test-job"
BLOB_CONTAINER_NAME = "test-container"
FILE_SHARE_NAME = "test-share"


class TestResourceSetup(TestCase):
    def setUp(self) -> None:
        """Set up test fixtures and reset global settings"""
        # Set up mocks
        self.log_mock = self.patch("azure_logging_install.resource_setup.log")
        self.execute_mock = self.patch("azure_logging_install.resource_setup.execute")
        self.time_mock = self.patch("azure_logging_install.resource_setup.time")

        # Create test configuration
        self.config = Configuration(
            control_plane=ControlPlane(
                id=CONTROL_PLANE_ID,
                sub_id="test-sub",
                resource_group=CONTROL_PLANE_RESOURCE_GROUP,
                region=CONTROL_PLANE_REGION,
                type=ControlPlaneType.FunctionApps,
            ),
            monitored_subs="sub-1,sub-2",
            datadog_api_key="test-api-key",
        )

    def patch(self, path: str, **kwargs):
        """Helper method to patch and auto-cleanup"""
        patcher = mock_patch(path, **kwargs)
        self.addCleanup(patcher.stop)
        return patcher.start()

    # ===== Resource Group Tests ===== #

    def test_create_resource_group_success(self):
        """Test successful resource group creation"""
        self.execute_mock.side_effect = [ResourceGroupNotFoundError("Group not found"), None]
        resource_setup.create_resource_group(CONTROL_PLANE_RESOURCE_GROUP, CONTROL_PLANE_REGION)

        self.assertEqual(self.execute_mock.call_count, 2)
        call_args = self.execute_mock.call_args[0][0]
        cmd_str = str(call_args)

        self.assertIn("group", cmd_str)
        self.assertIn("create", cmd_str)
        self.assertIn(CONTROL_PLANE_RESOURCE_GROUP, cmd_str)
        self.assertIn(CONTROL_PLANE_REGION, cmd_str)
        self.assertIn("--tags datadog_cloud_integration=azure", cmd_str)

        self.log_mock.info.assert_called_with(
            f"Creating resource group {CONTROL_PLANE_RESOURCE_GROUP} in {CONTROL_PLANE_REGION}"
        )

    def test_create_resource_group_failure(self):
        """Test resource group creation failure"""
        self.execute_mock.side_effect = [ResourceGroupNotFoundError("Group not found"), FatalError("Creation failed")]

        with self.assertRaises(FatalError):
            resource_setup.create_resource_group(CONTROL_PLANE_RESOURCE_GROUP, CONTROL_PLANE_REGION)

    def test_existing_resource_group_is_reused_without_retagging(self):
        resource_setup.create_resource_group(CONTROL_PLANE_RESOURCE_GROUP, CONTROL_PLANE_REGION)

        self.execute_mock.assert_called_once()
        self.assertTrue(str(self.execute_mock.call_args.args[0]).startswith("az group show "))

    # ===== Storage Account Tests ===== #

    def test_create_storage_account_success(self):
        """Test successful storage account creation"""
        self.execute_mock.side_effect = [ResourceNotFoundError("Account not found"), None]
        resource_setup.create_storage_account(STORAGE_ACCOUNT_NAME, CONTROL_PLANE_RESOURCE_GROUP, CONTROL_PLANE_REGION)

        self.assertEqual(self.execute_mock.call_count, 2)
        call_args = self.execute_mock.call_args[0][0]
        cmd_str = str(call_args)

        self.assertIn("storage", cmd_str)
        self.assertIn("account", cmd_str)
        self.assertIn("create", cmd_str)
        self.assertIn(STORAGE_ACCOUNT_NAME, cmd_str)
        self.assertIn(CONTROL_PLANE_RESOURCE_GROUP, cmd_str)
        self.assertIn(CONTROL_PLANE_REGION, cmd_str)
        self.assertIn("Standard_LRS", cmd_str)
        self.assertIn("StorageV2", cmd_str)
        self.assertIn("--tags datadog_cloud_integration=azure", cmd_str)

        self.log_mock.info.assert_called_with(f"Creating storage account {STORAGE_ACCOUNT_NAME}")

    def test_existing_storage_account_is_reused_without_retagging(self):
        resource_setup.create_storage_account(STORAGE_ACCOUNT_NAME, CONTROL_PLANE_RESOURCE_GROUP, CONTROL_PLANE_REGION)

        self.assertEqual(self.execute_mock.call_count, 2)
        create_command = str(self.execute_mock.call_args.args[0])
        self.assertTrue(create_command.startswith("az storage account create "))
        self.assertIn("--min-tls-version TLS1_2", create_command)
        self.assertIn("--https-only", create_command)
        self.assertNotIn("--tags", create_command)

    def test_wait_for_storage_account_ready_success(self):
        """Test waiting for storage account to be ready - success"""
        with mock_patch("azure_logging_install.resource_setup.time") as mock_time:
            mock_time.side_effect = [0, 5]  # Simulate time progression
            self.execute_mock.return_value = "Succeeded"  # Return state directly

            resource_setup.wait_for_storage_account_ready(STORAGE_ACCOUNT_NAME, CONTROL_PLANE_RESOURCE_GROUP)

            self.execute_mock.assert_called_once()
            self.log_mock.info.assert_called_with(f"Storage account {STORAGE_ACCOUNT_NAME} is ready")

    def test_wait_for_storage_account_ready_timeout(self):
        """Test waiting for storage account times out"""
        with mock_patch("azure_logging_install.resource_setup.time") as mock_time:
            mock_time.side_effect = [0, 30, 65]  # Simulate timeout
            self.execute_mock.return_value = "Creating"  # Always in Creating state

            with self.assertRaises(TimeoutError):
                resource_setup.wait_for_storage_account_ready(STORAGE_ACCOUNT_NAME, CONTROL_PLANE_RESOURCE_GROUP)

    def test_wait_for_storage_account_ready_failed_state(self):
        """Test waiting for storage account with failed state"""
        with mock_patch("azure_logging_install.resource_setup.time") as mock_time:
            mock_time.side_effect = [0, 5]
            self.execute_mock.return_value = "Failed"  # Failed state

            with self.assertRaises(RuntimeError):
                resource_setup.wait_for_storage_account_ready(STORAGE_ACCOUNT_NAME, CONTROL_PLANE_RESOURCE_GROUP)

    # ===== Container App Environment Tests ===== #

    def test_create_container_app_environment_success(self):
        """Test successful container app environment creation"""
        # The function first checks if environment exists, then creates it if not found
        # Mock ResourceNotFoundError for the first call (show), then success for create
        self.execute_mock.side_effect = [
            ResourceNotFoundError("Environment not found"),  # First call: env show
            None,  # Second call: env create (successful)
        ]

        resource_setup.create_container_app_environment(
            CONTAINER_APP_ENV_NAME, CONTROL_PLANE_RESOURCE_GROUP, CONTROL_PLANE_SUBSCRIPTION_ID, CONTROL_PLANE_REGION
        )

        # Should have been called twice: once for show, once for create
        self.assertEqual(self.execute_mock.call_count, 2)

        # Check the second call (create command)
        second_call_args = self.execute_mock.call_args_list[1][0][0]
        cmd_str = str(second_call_args)

        self.assertIn("containerapp", cmd_str)
        self.assertIn("env", cmd_str)
        self.assertIn("create", cmd_str)
        self.assertIn(CONTAINER_APP_ENV_NAME, cmd_str)
        self.assertIn(CONTROL_PLANE_RESOURCE_GROUP, cmd_str)
        self.assertIn(CONTROL_PLANE_REGION, cmd_str)
        self.assertIn("--tags datadog_cloud_integration=azure", cmd_str)

    # ===== Blob Container Tests ===== #

    def test_create_blob_container_success(self):
        """Test successful blob container creation"""
        # create_blob_container takes 2 args: storage_account_name, account_key
        resource_setup.create_blob_container(STORAGE_ACCOUNT_NAME, "test-key")

        self.execute_mock.assert_called_once()
        call_args = self.execute_mock.call_args[0][0]
        cmd_str = str(call_args)

        self.assertIn("storage", cmd_str)
        self.assertIn("container", cmd_str)
        self.assertIn("create", cmd_str)
        # The actual container name is "control-plane-cache" (from constants)
        self.assertIn("control-plane-cache", cmd_str)
        self.assertIn(STORAGE_ACCOUNT_NAME, cmd_str)

    # ===== File Share Tests ===== #

    def test_create_file_share_success(self):
        """Test successful file share creation"""
        # create_file_share takes 2 args: storage_account_name, control_plane_rg
        resource_setup.create_file_share(STORAGE_ACCOUNT_NAME, CONTROL_PLANE_RESOURCE_GROUP)

        self.execute_mock.assert_called_once()
        call_args = self.execute_mock.call_args[0][0]
        cmd_str = str(call_args)

        self.assertIn("storage", cmd_str)
        self.assertIn("share-rm", cmd_str)  # Actual command used
        self.assertIn("create", cmd_str)
        self.assertIn(STORAGE_ACCOUNT_NAME, cmd_str)

    # ===== Container App Job Tests ===== #

    def test_create_deployer_container_app_job_success(self):
        """Test successful container app job creation"""
        mock_config = MagicMock()
        mock_config.deployer_job_name = CONTAINER_APP_JOB_NAME
        mock_config.control_plane.resource_group = CONTROL_PLANE_RESOURCE_GROUP
        mock_config.control_plane_env_name = CONTAINER_APP_ENV_NAME
        mock_config.control_plane.sub_id = "test-sub"
        mock_config.deployer_image_url = "test-image:latest"
        mock_config.get_control_plane_cache_conn_string.return_value = "test-conn-string"

        # Mock both show and create calls (function checks if job exists first)
        self.execute_mock.side_effect = [
            ResourceNotFoundError("Job not found"),  # First call: job show
            None,  # Second call: job create (successful)
        ]

        with mock_patch("azure_logging_install.resource_setup.tempfile.NamedTemporaryFile") as mock_temp_file:
            mock_temp_file.return_value.__enter__.return_value.name = "/tmp/test.json"

            resource_setup.create_deployer_container_app_job(mock_config)

        # Should have been called twice: once for show, once for create
        self.assertEqual(self.execute_mock.call_count, 2)

        # Check the second call (create command)
        second_call_args = self.execute_mock.call_args_list[1][0][0]
        cmd_str = str(second_call_args)

        self.assertIn("containerapp", cmd_str)
        self.assertIn("job", cmd_str)
        self.assertIn("create", cmd_str)
        self.assertIn("--tags datadog_cloud_integration=azure", cmd_str)

    # ===== Control Plane Container App Job Tests ===== #

    def test_create_control_plane_container_app_jobs_success(self):
        """Test that all three control plane Container App Jobs are created"""
        with (
            mock_patch("azure_logging_install.resource_setup.create_resources_task_container_app_job") as mock_resources,
            mock_patch(
                "azure_logging_install.resource_setup.create_diagnostic_settings_task_container_app_job"
            ) as mock_diagnostic,
            mock_patch("azure_logging_install.resource_setup.create_scaling_task_container_app_job") as mock_scaling,
        ):
            caj_config = get_test_config()
            resource_setup.create_control_plane_container_app_jobs(caj_config)

            mock_resources.assert_called_once_with(caj_config)
            mock_diagnostic.assert_called_once_with(caj_config)
            mock_scaling.assert_called_once_with(caj_config)

    def test_create_resources_task_container_app_job_creates_when_not_exists(self):
        """Test the resources task Container App Job is created when it doesn't already exist"""
        caj_config = get_test_config()
        self.execute_mock.side_effect = [
            ResourceNotFoundError("Job not found"),  # First call: job show
            None,  # Second call: job create
        ]

        with mock_patch.object(caj_config, "get_control_plane_cache_key", return_value="test-key"):
            resource_setup.create_resources_task_container_app_job(caj_config)

        self.assertEqual(self.execute_mock.call_count, 2)

        create_cmd = str(self.execute_mock.call_args_list[1][0][0])
        self.assertIn("containerapp", create_cmd)
        self.assertIn("job create", create_cmd)
        self.assertIn(caj_config.control_plane.resources_task_name, create_cmd)
        self.assertIn(caj_config.control_plane.resources_task_image, create_cmd)
        self.assertIn(caj_config.control_plane_env_name, create_cmd)
        self.assertIn("300", create_cmd)
        self.assertIn("*/5 * * * *", create_cmd)
        self.assertIn("--tags datadog_cloud_integration=azure", create_cmd)
        self.assertIn("MONITORED_SUBSCRIPTIONS", create_cmd)
        self.assertIn("RESOURCE_TAG_FILTERS", create_cmd)

    def test_create_resources_task_container_app_job_serializes_monitored_subscriptions_as_json(self):
        caj_config = get_test_config()

        with mock_patch(
            "azure_logging_install.resource_setup._create_control_plane_task_container_app_job"
        ) as mock_create:
            resource_setup.create_resources_task_container_app_job(caj_config)

        extra_vars = mock_create.call_args.args[3]
        monitored_subs = json.dumps(caj_config.monitored_subscriptions)
        self.assertIn(f"MONITORED_SUBSCRIPTIONS={shlex.quote(monitored_subs)}", extra_vars)

    def test_create_resources_task_container_app_job_reuses_existing(self):
        """Test the resources task Container App Job is reused when it already exists"""
        caj_config = get_test_config()
        self.execute_mock.return_value = None  # job show succeeds

        resource_setup.create_resources_task_container_app_job(caj_config)

        self.execute_mock.assert_called_once()
        create_cmd = str(self.execute_mock.call_args[0][0])
        self.assertIn("job show", create_cmd)

    def test_create_diagnostic_settings_task_container_app_job_creates_when_not_exists(self):
        """Test the diagnostic settings task Container App Job is created when it doesn't already exist"""
        caj_config = get_test_config()
        self.execute_mock.side_effect = [
            ResourceNotFoundError("Job not found"),
            None,
        ]

        with mock_patch.object(caj_config, "get_control_plane_cache_key", return_value="test-key"):
            resource_setup.create_diagnostic_settings_task_container_app_job(caj_config)

        self.assertEqual(self.execute_mock.call_count, 2)

        create_cmd = str(self.execute_mock.call_args_list[1][0][0])
        self.assertIn("job create", create_cmd)
        self.assertIn(caj_config.control_plane.diagnostic_settings_task_name, create_cmd)
        self.assertIn(caj_config.control_plane.diagnostic_settings_task_image, create_cmd)
        self.assertIn("300", create_cmd)
        self.assertIn("*/5 * * * *", create_cmd)
        self.assertIn("RESOURCE_GROUP", create_cmd)

    def test_create_scaling_task_container_app_job_creates_when_not_exists(self):
        """Test the scaling task Container App Job is created when it doesn't already exist"""
        caj_config = get_test_config()
        self.execute_mock.side_effect = [
            ResourceNotFoundError("Job not found"),
            None,
        ]

        with mock_patch.object(caj_config, "get_control_plane_cache_key", return_value="test-key"):
            resource_setup.create_scaling_task_container_app_job(caj_config)

        self.assertEqual(self.execute_mock.call_count, 2)

        create_cmd = str(self.execute_mock.call_args_list[1][0][0])
        self.assertIn("job create", create_cmd)
        self.assertIn(caj_config.control_plane.scaling_task_name, create_cmd)
        self.assertIn(caj_config.control_plane.scaling_task_image, create_cmd)
        self.assertIn("500", create_cmd)
        self.assertIn("3/5 * * * *", create_cmd)
        self.assertIn("RESOURCE_GROUP", create_cmd)
        self.assertIn("FORWARDER_IMAGE", create_cmd)
        self.assertIn("PII_SCRUBBER_RULES", create_cmd)

    def test_create_control_plane_task_container_app_job_existence_check_error(self):
        """Test that unexpected errors while checking Container App Job existence are propagated"""
        caj_config = get_test_config()
        self.execute_mock.side_effect = FatalError("Unexpected failure")

        with self.assertRaises(FatalError):
            resource_setup.create_resources_task_container_app_job(caj_config)

        self.execute_mock.assert_called_once()

    # ===== Function App Tests ===== #

    def test_create_control_plane_function_apps_success(self):
        """Test successful function app creation"""
        with mock_patch("azure_logging_install.resource_setup.create_function_app") as mock_create_func:
            # Mock the storage key retrieval to avoid actual Azure CLI calls
            with mock_patch.object(self.config, "get_control_plane_cache_key", return_value="test-key"):
                resource_setup.create_control_plane_function_apps(self.config)

                # Should create 3 function apps (resources, scaling, diagnostic settings)
                self.assertEqual(mock_create_func.call_count, 3)

    def test_create_function_app_success(self):
        """Test successful individual function app creation"""
        # Mock the storage key retrieval to avoid actual Azure CLI calls
        with mock_patch.object(self.config, "get_control_plane_cache_key", return_value="test-key"):
            # Mock the function app existence check to return ResourceNotFoundError
            # so it proceeds to create the function app
            self.execute_mock.side_effect = [
                ResourceNotFoundError("Function app not found"),  # First call (existence check)
                None,  # Second call (create function app)
                None,  # Third call (configure runtime)
            ]

            resource_setup.create_function_app(self.config, self.config.control_plane.resources_task_name)

            # Should call execute 3 times: check existence, create app, configure runtime
            self.assertEqual(self.execute_mock.call_count, 3)
            create_command = str(self.execute_mock.call_args_list[1].args[0])
            self.assertIn("--tags datadog_cloud_integration=azure", create_command)

    # ===== Error Handling Tests ===== #

    def test_resource_creation_handles_errors(self):
        """Test resource creation handles various errors appropriately"""
        # Test ResourceNotFoundError handling
        self.execute_mock.side_effect = ResourceNotFoundError("Resource not found")

        with self.assertRaises(ResourceNotFoundError):
            resource_setup.create_resource_group(CONTROL_PLANE_RESOURCE_GROUP, CONTROL_PLANE_REGION)

    def test_wait_function_retries_on_not_found(self):
        """Test wait functions handle ResourceNotFoundError correctly"""
        # Mock time.time() calls correctly
        with mock_patch("azure_logging_install.resource_setup.time") as mock_time:
            mock_time.side_effect = [0, 1]  # Simulate time progression

            # The function doesn't actually retry on ResourceNotFoundError - it propagates it
            self.execute_mock.side_effect = ResourceNotFoundError("Not found yet")

            with self.assertRaises(ResourceNotFoundError):
                resource_setup.wait_for_storage_account_ready(STORAGE_ACCOUNT_NAME, CONTROL_PLANE_RESOURCE_GROUP)

            # Should have been called once and then exception propagated
            self.assertEqual(self.execute_mock.call_count, 1)

    # ===== Configuration Integration Tests ===== #

    def test_functions_use_configuration_correctly(self):
        """Test that functions properly use Configuration object properties"""
        mock_config = MagicMock()
        mock_config.control_plane_cache_storage_name = "test-storage"
        mock_config.control_plane.resource_group = "test-rg"
        mock_config.control_plane.region = "test-region"
        self.execute_mock.side_effect = [ResourceNotFoundError("Account not found"), None]

        # Test that configuration properties are used
        resource_setup.create_storage_account(
            mock_config.control_plane_cache_storage_name,
            mock_config.control_plane.resource_group,
            mock_config.control_plane.region,
        )

        call_args = self.execute_mock.call_args_list[1].args[0]
        cmd_str = str(call_args)

        self.assertIn("test-storage", cmd_str)
        self.assertIn("test-rg", cmd_str)
        self.assertIn("test-region", cmd_str)
