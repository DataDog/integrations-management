# Unless explicitly stated otherwise all files in this repository are licensed under the Apache-2 License.

# This product includes software developed at Datadog (https://www.datadoghq.com/) Copyright 2025 Datadog, Inc.

import json
from unittest import TestCase
from unittest.mock import patch as mock_patch

from azure_logging_install.configuration import Configuration, ControlPlane, ControlPlaneType, generate_control_plane_id

from logging_install.tests.test_data import (
    CONTROL_PLANE_ID,
    CONTROL_PLANE_REGION,
    CONTROL_PLANE_RESOURCE_GROUP,
    CONTROL_PLANE_SUBSCRIPTION_ID,
    DATADOG_API_KEY,
    DATADOG_SITE,
    MONITORED_SUBSCRIPTIONS,
    PII_SCRUBBER_RULES,
    RESOURCE_TAG_FILTERS,
)

CONTROL_PLANE_ID_LENGTH = 12
LFO_STORAGE_PREFIX = "lfostorage"
LOG_FORWARDER_ENV_PREFIX = "dd-log-forwarder-env-"
DEPLOYER_JOB_PREFIX = "deployer-task-"
TEST_STORAGE_KEY = "test-storage-key"


class TestConfiguration(TestCase):
    def setUp(self) -> None:
        """Set up test fixtures and reset global settings"""
        # Set up mocks
        self.az_cmd_execute_mock = self.patch("azure_logging_install.configuration.execute")

    def patch(self, path: str, **kwargs):
        """Helper method to patch and auto-cleanup"""
        patcher = mock_patch(path, **kwargs)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def create_test_config(self, **overrides):
        """Helper to create a test configuration with optional overrides"""
        control_plane_defaults = {
            "id": CONTROL_PLANE_ID,
            "sub_id": CONTROL_PLANE_SUBSCRIPTION_ID,
            "resource_group": CONTROL_PLANE_RESOURCE_GROUP,
            "region": CONTROL_PLANE_REGION,
            "type": ControlPlaneType.FunctionApps,
        }
        control_plane_overrides = {
            "control_plane_region": "region",
            "control_plane_sub_id": "sub_id",
            "control_plane_rg": "resource_group",
            "control_plane_type": "type",
        }
        for override_key, control_plane_key in control_plane_overrides.items():
            if override_key in overrides:
                control_plane_defaults[control_plane_key] = overrides.pop(override_key)

        defaults = {
            "control_plane": ControlPlane(**control_plane_defaults),
            "monitored_subs": MONITORED_SUBSCRIPTIONS,
            "datadog_api_key": DATADOG_API_KEY,
            "datadog_site": DATADOG_SITE,
            "resource_tag_filters": RESOURCE_TAG_FILTERS,
            "pii_scrubber_rules": PII_SCRUBBER_RULES,
            "datadog_telemetry": False,
            "log_level": "INFO",
        }
        defaults.update(overrides)
        return Configuration(**defaults)

    def test_configuration_initialization_with_defaults(self):
        """Test Configuration initialization with default values"""
        config = Configuration(
            control_plane=ControlPlane(
                id=CONTROL_PLANE_ID,
                sub_id=CONTROL_PLANE_SUBSCRIPTION_ID,
                resource_group=CONTROL_PLANE_RESOURCE_GROUP,
                region=CONTROL_PLANE_REGION,
                type=ControlPlaneType.FunctionApps,
            ),
            monitored_subs=MONITORED_SUBSCRIPTIONS,
            datadog_api_key=DATADOG_API_KEY,
        )

        # Required fields
        self.assertEqual(config.control_plane.region, CONTROL_PLANE_REGION)
        self.assertEqual(config.control_plane.sub_id, CONTROL_PLANE_SUBSCRIPTION_ID)
        self.assertEqual(config.control_plane.resource_group, CONTROL_PLANE_RESOURCE_GROUP)
        self.assertEqual(config.monitored_subs, MONITORED_SUBSCRIPTIONS)
        self.assertEqual(config.datadog_api_key, DATADOG_API_KEY)

        # Default values
        self.assertEqual(config.datadog_site, "datadoghq.com")
        self.assertEqual(config.resource_tag_filters, "")
        self.assertEqual(config.pii_scrubber_rules, "")
        self.assertFalse(config.datadog_telemetry)
        self.assertEqual(config.log_level, "INFO")

    def test_configuration_initialization_with_custom_values(self):
        """Test Configuration initialization with custom values"""
        config = self.create_test_config(datadog_site="datadoghq.eu", datadog_telemetry=True, log_level="DEBUG")

        self.assertEqual(config.datadog_site, "datadoghq.eu")
        self.assertEqual(config.resource_tag_filters, RESOURCE_TAG_FILTERS)
        self.assertEqual(config.pii_scrubber_rules, PII_SCRUBBER_RULES)
        self.assertTrue(config.datadog_telemetry)
        self.assertEqual(config.log_level, "DEBUG")

    def test_resource_provider_configs_whitespace_is_stripped(self):
        """Test whitespace-only resource provider configs are stored as empty, which the log forwarder treats as all enabled"""
        configs = '{"logs_enabled_default":false}'
        for value, expected in (("  ", ""), ("\n", ""), (f"  {configs}\n", configs)):
            with self.subTest(value=value):
                config = self.create_test_config(resource_provider_configs=value)
                self.assertEqual(config.resource_provider_configs, expected)

    # ===== Control Plane ID Generation Tests ===== #

    def test_generate_control_plane_id_deterministic(self):
        """Test control plane ID generation is deterministic"""
        id1 = generate_control_plane_id(CONTROL_PLANE_SUBSCRIPTION_ID, CONTROL_PLANE_RESOURCE_GROUP, CONTROL_PLANE_REGION)
        id2 = generate_control_plane_id(CONTROL_PLANE_SUBSCRIPTION_ID, CONTROL_PLANE_RESOURCE_GROUP, CONTROL_PLANE_REGION)

        self.assertEqual(id1, id2)
        self.assertEqual(len(id1), CONTROL_PLANE_ID_LENGTH)
        self.assertIsInstance(id1, str)

    def test_generate_control_plane_id_different_inputs(self):
        """Test control plane ID changes with different inputs"""
        id1 = generate_control_plane_id(CONTROL_PLANE_SUBSCRIPTION_ID, CONTROL_PLANE_RESOURCE_GROUP, CONTROL_PLANE_REGION)
        id2 = generate_control_plane_id(CONTROL_PLANE_SUBSCRIPTION_ID, "different-rg", CONTROL_PLANE_REGION)

        self.assertNotEqual(id1, id2)

    # ===== Property Tests ===== #

    def test_monitored_subscriptions_property(self):
        """Test monitored_subscriptions property splits comma-separated values"""
        config = self.create_test_config(monitored_subs="sub1,sub2,sub3")

        result = config.monitored_subscriptions

        self.assertEqual(result, ["sub1", "sub2", "sub3"])

    def test_monitored_subscriptions_property_single_sub(self):
        """Test monitored_subscriptions property with single subscription"""
        config = self.create_test_config(monitored_subs="single-sub")

        result = config.monitored_subscriptions

        self.assertEqual(result, ["single-sub"])

    def test_monitored_subscriptions_property_with_spaces(self):
        """Test monitored_subscriptions property strips whitespace"""
        config = self.create_test_config(monitored_subs=" sub1 , sub2 , sub3 ")

        result = config.monitored_subscriptions

        self.assertEqual(result, ["sub1", "sub2", "sub3"])

    def test_all_subscriptions_property(self):
        """Test all_subscriptions property includes control plane + monitored"""
        config = self.create_test_config(control_plane_sub_id="control-sub", monitored_subs="mon1,mon2")

        result = config.all_subscriptions

        expected = ["control-sub", "mon1", "mon2"]
        self.assertEqual(sorted(result), sorted(expected))

    def test_all_subscriptions_property_no_duplicates(self):
        """Test all_subscriptions property removes duplicates"""
        config = self.create_test_config(control_plane_sub_id="same-sub", monitored_subs="same-sub,other-sub")

        result = config.all_subscriptions

        expected = ["same-sub", "other-sub"]
        self.assertEqual(sorted(result), sorted(expected))

    # ===== Storage Account Cache Key Tests ===== #

    def test_get_control_plane_cache_key_cached(self):
        """Test cache key returns cached value if available"""
        config = self.create_test_config()
        config.control_plane_cache_storage_key = TEST_STORAGE_KEY

        self.assertEqual(config.get_control_plane_cache_key(), TEST_STORAGE_KEY)
        self.az_cmd_execute_mock.assert_not_called()

    def test_get_control_plane_cache_key_fetches_from_azure(self):
        """Test cache key fetches from Azure when not cached"""
        config = self.create_test_config()
        config.control_plane_cache_storage_key = None
        # Mock the execute to return a proper JSON response with valid permissions
        mock_keys_response = [{"keyName": "key1", "value": TEST_STORAGE_KEY, "permissions": "FULL"}]
        self.az_cmd_execute_mock.return_value = json.dumps(mock_keys_response)

        result = config.get_control_plane_cache_key()

        self.assertEqual(result, TEST_STORAGE_KEY)
        self.assertEqual(config.control_plane_cache_storage_key, TEST_STORAGE_KEY)
        self.az_cmd_execute_mock.assert_called_once()

    # ===== Derived Property Tests ===== #

    def test_control_plane_cache_storage_name_property(self):
        """Test control_plane_cache_storage_name includes control plane ID"""
        config = self.create_test_config()

        self.assertTrue(config.control_plane_cache_storage_name.startswith(LFO_STORAGE_PREFIX))
        self.assertEqual(
            len(config.control_plane_cache_storage_name),
            len(LFO_STORAGE_PREFIX) + CONTROL_PLANE_ID_LENGTH,
        )

    def test_control_plane_env_name_property(self):
        """Test control_plane_env_name includes region and control plane ID"""
        config = self.create_test_config(control_plane_region="westus2")

        self.assertIn("westus2", config.control_plane_env_name)
        self.assertTrue(config.control_plane_env_name.startswith(LOG_FORWARDER_ENV_PREFIX))
        self.assertEqual(
            len(config.control_plane_env_name),
            len(LOG_FORWARDER_ENV_PREFIX) + len("westus2-") + CONTROL_PLANE_ID_LENGTH,
        )

    def test_deployer_job_name_property(self):
        """Test deployer_job_name format"""
        config = self.create_test_config()

        self.assertTrue(config.deployer_job_name.startswith(DEPLOYER_JOB_PREFIX))
        self.assertEqual(
            len(config.deployer_job_name),
            len(DEPLOYER_JOB_PREFIX) + CONTROL_PLANE_ID_LENGTH,
        )

    def test_deployer_image_property(self):
        """Test deployer_image_url format"""
        function_app_config = self.create_test_config()
        self.assertEqual(function_app_config.deployer_image_url, "datadoghq.azurecr.io/deployer:latest")

        caj_config = self.create_test_config(control_plane_type=ControlPlaneType.ContainerAppJobs)
        self.assertEqual(caj_config.deployer_image_url, "datadoghq.azurecr.io/deployer-caj:latest")

    def test_diagnostic_settings_task_name(self):
        """Test diagnostic_settings_task_name format"""
        function_app_config = self.create_test_config()
        self.assertTrue(function_app_config.control_plane.diagnostic_settings_task_name.startswith("diagnostic-settings-task-"))

        caj_config = self.create_test_config(control_plane_type=ControlPlaneType.ContainerAppJobs)
        self.assertTrue(caj_config.control_plane.diagnostic_settings_task_name.startswith("diag-settings-task-"))

    def test_repr_redacts_datadog_api_key(self):
        """Test that repr/str never expose the raw Datadog API key"""
        config = self.create_test_config()

        self.assertNotIn(DATADOG_API_KEY, repr(config))
        self.assertNotIn(DATADOG_API_KEY, str(config))
        self.assertIn("***REDACTED***", repr(config))
