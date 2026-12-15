# Unless explicitly stated otherwise all files in this repository are licensed under the Apache-2 License.

# This product includes software developed at Datadog (https://www.datadoghq.com/) Copyright 2025 Datadog, Inc.

import json
import unittest
from unittest.mock import Mock, patch
import os
from contextlib import contextmanager

from gcp_integration_quickstart.integration_configuration import (
    REQUIRED_APIS,
    REQUIRED_ROLES,
    CUSTOM_ORG_ROLE_ID,
    CUSTOM_ORG_ROLE_PERMISSIONS,
    assign_delegate_permissions,
    assign_organization_permissions,
    create_integration_with_permissions,
    create_logs_forwarding_integration,
    create_project_configs,
    project_config_attributes,
)

from gcp_integration_quickstart.models import (
    IntegrationConfiguration,
    ProductRequirements,
    LogsForwardingConfiguration,
)

from gcp_shared.dataflow_models import DataflowConfiguration, ExclusionFilter
from gcp_shared.gcloud import CommandResult, GcloudCmd
from gcp_shared.models import (
    ConfigurationScope,
    Folder,
    Project,
)
from gcp_shared.service_accounts import find_or_create_service_account
from gcp_integration_quickstart.main import main


class TestFindOrCreateServiceAccount(unittest.TestCase):
    """Test the find_or_create_service_account function."""

    @patch("gcp_shared.service_accounts.gcloud")
    def test_find_or_create_service_account_existing(self, mock_gcloud):
        """Test find_or_create_service_account when service account already exists."""
        mock_gcloud.return_value = [{"email": "test@project.iam.gserviceaccount.com"}]

        step_reporter = Mock()

        result = find_or_create_service_account(
            step_reporter, "test-account", "test-project"
        )

        actual_commands = [str(call[0][0]) for call in mock_gcloud.call_args_list]

        self.assertEqual(len(actual_commands), 1)
        self.assertEqual(
            actual_commands[0],
            "iam service-accounts list --project test-project '--filter=email='\"'\"'test-account@test-project.iam.gserviceaccount.com'\"'\"''",
        )
        self.assertEqual(result, "test@project.iam.gserviceaccount.com")

    @patch("gcp_shared.service_accounts.gcloud")
    def test_find_or_create_service_account_new(self, mock_gcloud):
        """Test find_or_create_service_account when creating new service account."""
        mock_gcloud.side_effect = [
            [],
            {"email": "test-account@test-project.iam.gserviceaccount.com"},
        ]

        step_reporter = Mock()

        result = find_or_create_service_account(
            step_reporter, "test-account", "test-project"
        )

        actual_commands = [str(call[0][0]) for call in mock_gcloud.call_args_list]

        self.assertEqual(len(actual_commands), 2)
        self.assertEqual(
            actual_commands[0],
            "iam service-accounts list --project test-project '--filter=email='\"'\"'test-account@test-project.iam.gserviceaccount.com'\"'\"''",
        )
        self.assertEqual(
            actual_commands[1],
            "iam service-accounts create test-account --display-name 'Datadog Service Account' --project test-project",
        )
        self.assertEqual(result, "test-account@test-project.iam.gserviceaccount.com")


class TestAssignDelegatePermissions(unittest.TestCase):
    """Test the assign_delegate_permissions function."""

    @patch("gcp_integration_quickstart.integration_configuration.gcloud")
    @patch("gcp_integration_quickstart.integration_configuration.dd_request")
    def test_assign_delegate_permissions_success(self, mock_dd_request, mock_gcloud):
        """Test assign_delegate_permissions when successful."""

        mock_dd_request.return_value = (
            json.dumps(
                {
                    "data": {
                        "id": "datadog-service-account@datadog.iam.gserviceaccount.com"
                    }
                }
            ),
            200,
        )

        mock_gcloud.return_value = None

        step_reporter = Mock()

        assign_delegate_permissions(
            step_reporter,
            "test-sa@test-project.iam.gserviceaccount.com",
            "test-project",
        )

        mock_dd_request.assert_called_once_with(
            "GET", "/api/v2/integration/gcp/sts_delegate"
        )

        actual_commands = [str(call[0][0]) for call in mock_gcloud.call_args_list]

        self.assertEqual(len(actual_commands), 1)
        self.assertEqual(
            actual_commands[0],
            "iam service-accounts add-iam-policy-binding test-sa@test-project.iam.gserviceaccount.com --member serviceAccount:datadog-service-account@datadog.iam.gserviceaccount.com --role roles/iam.serviceAccountTokenCreator --condition None --project test-project --quiet",
        )

    @patch("gcp_integration_quickstart.integration_configuration.dd_request")
    def test_assign_delegate_permissions_sts_failure(self, mock_dd_request):
        """Test assign_delegate_permissions when STS delegate request fails."""

        mock_dd_request.return_value = ('{"error": "not found"}', 404)

        step_reporter = Mock()

        with self.assertRaises(RuntimeError) as context:
            assign_delegate_permissions(
                step_reporter,
                "test-sa@test-project.iam.gserviceaccount.com",
                "test-project",
            )

        self.assertIn("failed to get sts delegate", str(context.exception))


class TestAssignOrganizationPermissions(unittest.TestCase):
    """Test the assign_organization_permissions function."""

    @patch("gcp_integration_quickstart.integration_configuration.gcloud")
    def test_assign_organization_permissions_creates_new_role(self, mock_gcloud):
        """Test assign_organization_permissions when the custom role does not exist yet."""

        mock_gcloud.side_effect = [
            [
                {"id": "test-project", "type": "project"},
                {"id": "org-123", "type": "organization"},
            ],
            [],
            None,
            None,
        ]

        step_reporter = Mock()

        assign_organization_permissions(
            step_reporter,
            "test-sa@test-project.iam.gserviceaccount.com",
            "test-project",
        )

        actual_commands = [str(call[0][0]) for call in mock_gcloud.call_args_list]

        self.assertEqual(len(actual_commands), 4)
        self.assertEqual(
            actual_commands[0],
            str(GcloudCmd("projects", "get-ancestors").arg("test-project")),
        )
        self.assertEqual(
            actual_commands[1],
            str(
                GcloudCmd("iam roles", "list")
                .param("--organization", "org-123")
                .param_equals(
                    "--filter",
                    f"name='organizations/org-123/roles/{CUSTOM_ORG_ROLE_ID}'",
                )
            ),
        )
        self.assertEqual(
            actual_commands[2],
            str(
                GcloudCmd("iam roles", "create")
                .arg(CUSTOM_ORG_ROLE_ID)
                .param("--organization", "org-123")
                .param("--title", "Datadog Org Folder Resource Collection Role")
                .param(
                    "--description",
                    "Grants Datadog necessary permissions to collect org/folder resources via Cloud Asset Inventory",
                )
                .param(
                    "--permissions",
                    ",".join(CUSTOM_ORG_ROLE_PERMISSIONS),
                )
                .param("--stage", "GA")
                .flag("--quiet")
            ),
        )
        self.assertEqual(
            actual_commands[3],
            str(
                GcloudCmd("organizations", "add-iam-policy-binding")
                .arg("org-123")
                .param(
                    "--member",
                    "serviceAccount:test-sa@test-project.iam.gserviceaccount.com",
                )
                .param("--role", f"organizations/org-123/roles/{CUSTOM_ORG_ROLE_ID}")
                .param("--condition", "None")
                .flag("--quiet")
            ),
        )

    @patch("gcp_integration_quickstart.integration_configuration.gcloud")
    def test_assign_organization_permissions_updates_existing_role(self, mock_gcloud):
        """Test assign_organization_permissions when the custom role already exists."""

        mock_gcloud.side_effect = [
            [{"id": "org-123", "type": "organization"}],
            [{"name": f"organizations/org-123/roles/{CUSTOM_ORG_ROLE_ID}"}],
            None,
            None,
        ]

        step_reporter = Mock()

        assign_organization_permissions(
            step_reporter,
            "test-sa@test-project.iam.gserviceaccount.com",
            "test-project",
        )

        actual_commands = [str(call[0][0]) for call in mock_gcloud.call_args_list]

        self.assertEqual(len(actual_commands), 4)
        self.assertTrue(actual_commands[2].startswith("iam roles update"))

    @patch("gcp_integration_quickstart.integration_configuration.gcloud")
    def test_assign_organization_permissions_no_org_found(self, mock_gcloud):
        """Test assign_organization_permissions when no organization ancestor can be found."""

        mock_gcloud.return_value = [{"id": "test-project", "type": "project"}]

        step_reporter = Mock()

        with self.assertRaises(RuntimeError) as context:
            assign_organization_permissions(
                step_reporter,
                "test-sa@test-project.iam.gserviceaccount.com",
                "test-project",
            )

        self.assertIn("could not determine organization_id", str(context.exception))


class TestCreateIntegrationWithPermissions(unittest.TestCase):
    """Test the create_integration_with_permissions function."""

    def setUp(self):
        """Set up test fixtures."""
        self.service_account = (
            "test-service-account@test-project.iam.gserviceaccount.com"
        )
        self.integration_configuration = IntegrationConfiguration(
            metric_namespace_configs=[{"namespace": "test"}],
            monitored_resource_configs=[{"cloud_run": ["filter1"]}],
            account_tags=["tag1", "tag2"],
            resource_collection_enabled=True,
            automute=False,
            region_filter_configs=["lushy", "boo_boi"],
            is_global_location_enabled=True,
            is_org_folder_resource_collection_enabled=False,
        )

    @patch("gcp_integration_quickstart.integration_configuration.try_gcloud")
    @patch("gcp_integration_quickstart.integration_configuration.gcloud")
    @patch("gcp_integration_quickstart.integration_configuration.dd_request")
    def test_create_integration_with_permissions_success(
        self, mock_dd_request, mock_gcloud, mock_try_gcloud
    ):
        """Test create_integration_with_permissions when successful."""

        mock_dd_request.return_value = ('{"status": "ok"}', 201)

        actual_commands = _record_commands(mock_gcloud, mock_try_gcloud)

        step_reporter = Mock()

        child_project = Project(
            parent_id="folder123",
            id="child-project123",
            name="Child Project",
            is_already_monitored=False,
        )

        folder = Folder(
            parent_id="parent123",
            id="folder123",
            name="Test Folder",
            child_scopes=[child_project],
        )

        project = Project(
            parent_id="parent456",
            id="project123",
            name="Test Project",
            is_already_monitored=False,
        )

        configuration_scope = ConfigurationScope(projects=[project], folders=[folder])

        create_integration_with_permissions(
            step_reporter,
            self.service_account,
            self.integration_configuration,
            configuration_scope,
        )

        expected_commands = []

        services_str = " ".join(REQUIRED_APIS)

        expected_commands.append(
            f"services enable {services_str} --project child-project123 --quiet"
        )

        for role in REQUIRED_ROLES:
            expected_commands.append(
                f"resource-manager folders add-iam-policy-binding folder123 --member serviceAccount:{self.service_account} --role {role} --condition None --quiet"
            )

        expected_commands.append(
            f"services enable {services_str} --project project123 --quiet"
        )

        for role in REQUIRED_ROLES:
            expected_commands.append(
                f"projects add-iam-policy-binding project123 --member serviceAccount:{self.service_account} --role {role} --condition None --quiet"
            )

        self.assertEqual(len(actual_commands), len(expected_commands))
        for i, (actual, expected) in enumerate(zip(actual_commands, expected_commands)):
            self.assertEqual(actual, expected, f"Command {i} mismatch")

        mock_dd_request.assert_called_once_with(
            "POST",
            "/api/v2/integration/gcp/accounts?source=script",
            {
                "data": {
                    "type": "gcp_service_account",
                    "attributes": {
                        "client_email": self.service_account,
                        "is_per_project_quota_enabled": True,
                        "metric_namespace_configs": [{"namespace": "test"}],
                        "monitored_resource_configs": [{"cloud_run": ["filter1"]}],
                        "account_tags": ["tag1", "tag2"],
                        "resource_collection_enabled": True,
                        "automute": False,
                        "region_filter_configs": ["lushy", "boo_boi"],
                        "is_global_location_enabled": True,
                        "is_org_folder_resource_collection_enabled": False,
                        "project_filter_configs": [],
                    },
                }
            },
        )

    @patch("gcp_integration_quickstart.integration_configuration.try_gcloud")
    @patch("gcp_integration_quickstart.integration_configuration.gcloud")
    @patch("gcp_integration_quickstart.integration_configuration.dd_request")
    def test_create_integration_with_permissions_with_product_requirements(
        self, mock_dd_request, mock_gcloud, mock_try_gcloud
    ):
        """Test create_integration_with_permissions with additional product requirements."""

        mock_dd_request.return_value = ('{"status": "ok"}', 201)

        actual_commands = _record_commands(mock_gcloud, mock_try_gcloud)

        step_reporter = Mock()

        project = Project(
            parent_id="parent456",
            id="project123",
            name="Test Project",
            is_already_monitored=False,
        )

        configuration_scope = ConfigurationScope(projects=[project], folders=[])

        additional_required_apis = ["additional-api.googleapis.com"]
        additional_required_roles = ["roles/additional.role"]

        product_requirements = ProductRequirements(
            required_apis=additional_required_apis,
            required_roles=additional_required_roles,
        )

        create_integration_with_permissions(
            step_reporter,
            self.service_account,
            self.integration_configuration,
            configuration_scope,
            product_requirements,
        )

        expected_commands = []

        all_services = REQUIRED_APIS + additional_required_apis
        services_str = " ".join(all_services)

        expected_commands.append(
            f"services enable {services_str} --project project123 --quiet"
        )

        all_roles = REQUIRED_ROLES + additional_required_roles
        for role in all_roles:
            expected_commands.append(
                f"projects add-iam-policy-binding project123 --member serviceAccount:{self.service_account} --role {role} --condition None --quiet"
            )

        self.assertEqual(len(actual_commands), len(expected_commands))
        for i, (actual, expected) in enumerate(zip(actual_commands, expected_commands)):
            self.assertEqual(actual, expected, f"Command {i} mismatch")

        mock_dd_request.assert_called_once()

    @patch("gcp_integration_quickstart.integration_configuration.try_gcloud")
    @patch("gcp_integration_quickstart.integration_configuration.gcloud")
    @patch("gcp_integration_quickstart.integration_configuration.dd_request")
    def test_create_integration_with_permissions_with_project_filter_configs(
        self, mock_dd_request, mock_gcloud, mock_try_gcloud
    ):
        """Test create_integration_with_permissions sends the project filters chosen during onboarding."""

        mock_dd_request.return_value = ('{"status": "ok"}', 201)

        _record_commands(mock_gcloud, mock_try_gcloud)

        step_reporter = Mock()

        project = Project(
            parent_id="parent456",
            id="project123",
            name="Test Project",
            is_already_monitored=False,
        )

        configuration_scope = ConfigurationScope(projects=[project], folders=[])

        project_filter_configs = [
            {"type": "project_id", "filters": ["project123", "project456"]}
        ]

        integration_configuration = IntegrationConfiguration(
            metric_namespace_configs=[{"namespace": "test"}],
            monitored_resource_configs=[{"cloud_run": ["filter1"]}],
            account_tags=["tag1", "tag2"],
            resource_collection_enabled=True,
            automute=False,
            region_filter_configs=["lushy", "boo_boi"],
            is_global_location_enabled=True,
            is_org_folder_resource_collection_enabled=False,
            project_filter_configs=project_filter_configs,
        )

        create_integration_with_permissions(
            step_reporter,
            self.service_account,
            integration_configuration,
            configuration_scope,
        )

        mock_dd_request.assert_called_once_with(
            "POST",
            "/api/v2/integration/gcp/accounts?source=script",
            {
                "data": {
                    "type": "gcp_service_account",
                    "attributes": {
                        "client_email": self.service_account,
                        "is_per_project_quota_enabled": True,
                        "metric_namespace_configs": [{"namespace": "test"}],
                        "monitored_resource_configs": [{"cloud_run": ["filter1"]}],
                        "account_tags": ["tag1", "tag2"],
                        "resource_collection_enabled": True,
                        "automute": False,
                        "region_filter_configs": ["lushy", "boo_boi"],
                        "is_global_location_enabled": True,
                        "is_org_folder_resource_collection_enabled": False,
                        "project_filter_configs": project_filter_configs,
                    },
                }
            },
        )

    @patch("gcp_integration_quickstart.integration_configuration.gcloud")
    @patch("gcp_integration_quickstart.integration_configuration.dd_request")
    def test_create_integration_with_permissions_integration_creation_failure(
        self, mock_dd_request, mock_gcloud
    ):
        """Test create_integration_with_permissions when integration creation fails."""

        mock_dd_request.return_value = ('{"error": "bad request"}', 400)

        mock_gcloud.return_value = None
        step_reporter = Mock()

        configuration_scope = ConfigurationScope(projects=[], folders=[])

        with self.assertRaises(RuntimeError) as context:
            create_integration_with_permissions(
                step_reporter,
                self.service_account,
                self.integration_configuration,
                configuration_scope,
            )

        self.assertIn("failed to create service account", str(context.exception))

    @patch("gcp_integration_quickstart.integration_configuration.try_gcloud")
    @patch("gcp_integration_quickstart.integration_configuration.gcloud")
    @patch("gcp_integration_quickstart.integration_configuration.dd_request")
    def test_create_integration_with_permissions_enables_apis_in_nested_folder_projects(
        self, mock_dd_request, mock_gcloud, mock_try_gcloud
    ):
        """Projects in subfolders of a selected folder get their APIs enabled; roles are bound on the selected folder only."""

        mock_dd_request.return_value = ('{"data": {"id": "sa-id"}}', 201)
        actual_commands = _record_commands(mock_gcloud, mock_try_gcloud)

        subfolder = Folder(
            parent_id="folder123",
            id="subfolder456",
            name="Subfolder",
            child_scopes=[
                Folder(
                    parent_id="subfolder456",
                    id="subfolder789",
                    name="Sub-subfolder",
                    child_scopes=[_project("deep-project", "subfolder789")],
                ),
                _project("nested-project", "subfolder456"),
            ],
        )
        folder = Folder(
            parent_id="parent123",
            id="folder123",
            name="Test Folder",
            child_scopes=[_project("direct-project", "folder123"), subfolder],
        )

        create_integration_with_permissions(
            Mock(),
            self.service_account,
            self.integration_configuration,
            ConfigurationScope(projects=[], folders=[folder]),
        )

        services_str = " ".join(REQUIRED_APIS)
        expected_commands = [
            f"services enable {services_str} --project direct-project --quiet",
            f"services enable {services_str} --project deep-project --quiet",
            f"services enable {services_str} --project nested-project --quiet",
        ] + [
            f"resource-manager folders add-iam-policy-binding folder123 --member serviceAccount:{self.service_account} --role {role} --condition None --quiet"
            for role in REQUIRED_ROLES
        ]
        self.assertEqual(expected_commands, actual_commands)
        mock_dd_request.assert_called_once()

    @patch("gcp_integration_quickstart.integration_configuration.try_gcloud")
    @patch("gcp_integration_quickstart.integration_configuration.gcloud")
    @patch("gcp_integration_quickstart.integration_configuration.dd_request")
    def test_create_integration_with_permissions_skips_unbilled_project_in_subfolder(
        self, mock_dd_request, mock_gcloud, mock_try_gcloud
    ):
        """An unbilled project inside a subfolder is reported with the other skipped projects."""

        mock_dd_request.return_value = ('{"data": {"id": "sa-id"}}', 201)
        _record_commands(
            mock_gcloud,
            mock_try_gcloud,
            failing_projects={"nested-unbilled": BILLING_NOT_FOUND_STDERR},
        )
        step_reporter = Mock()

        folder = Folder(
            parent_id="parent123",
            id="folder123",
            name="Test Folder",
            child_scopes=[
                Folder(
                    parent_id="folder123",
                    id="subfolder456",
                    name="Subfolder",
                    child_scopes=[_project("nested-unbilled", "subfolder456")],
                ),
            ],
        )

        create_integration_with_permissions(
            step_reporter,
            self.service_account,
            self.integration_configuration,
            ConfigurationScope(projects=[], folders=[folder]),
        )

        step_reporter.report.assert_any_call(
            message="Skipped 1 project(s) without an open billing account",
            metadata={"skipped_unbilled_projects": ["nested-unbilled"]},
        )
        mock_dd_request.assert_called_once()

    @patch("gcp_integration_quickstart.integration_configuration.try_gcloud")
    @patch("gcp_integration_quickstart.integration_configuration.gcloud")
    @patch("gcp_integration_quickstart.integration_configuration.dd_request")
    def test_create_integration_with_permissions_skips_folder_project_whose_apis_cannot_be_enabled(
        self, mock_dd_request, mock_gcloud, mock_try_gcloud
    ):
        """A non-billing failure on a folder project is skipped and reported; the folder and integration are still set up."""

        mock_dd_request.return_value = ('{"data": {"id": "sa-id"}}', 201)
        actual_commands = _record_commands(
            mock_gcloud,
            mock_try_gcloud,
            failing_projects={"restricted-project": ORG_POLICY_RESTRICTED_STDERR},
        )
        step_reporter = Mock()

        folder = Folder(
            parent_id="parent123",
            id="folder123",
            name="Test Folder",
            child_scopes=[
                _project("restricted-project", "folder123"),
                _project("billed-project", "folder123"),
            ],
        )

        create_integration_with_permissions(
            step_reporter,
            self.service_account,
            self.integration_configuration,
            ConfigurationScope(projects=[], folders=[folder]),
        )

        services_str = " ".join(REQUIRED_APIS)
        expected_commands = [
            f"services enable {services_str} --project restricted-project --quiet",
            f"services enable {services_str} --project billed-project --quiet",
        ] + [
            f"resource-manager folders add-iam-policy-binding folder123 --member serviceAccount:{self.service_account} --role {role} --condition None --quiet"
            for role in REQUIRED_ROLES
        ]
        self.assertEqual(expected_commands, actual_commands)
        step_reporter.report.assert_any_call(
            message="Skipping project 'restricted-project': could not enable the required APIs: "
            "ERROR: (gcloud.services.enable) PERMISSION_DENIED: Request is disallowed by "
            "organization's constraints/gcp.restrictServiceUsage constraint for "
            "projects/restricted-project attempting to use service compute.googleapis.com."
        )
        step_reporter.report.assert_any_call(
            message="Skipped 1 project(s) whose required APIs could not be enabled",
            metadata={"skipped_failed_projects": ["restricted-project"]},
        )
        mock_dd_request.assert_called_once()

    @patch("gcp_integration_quickstart.integration_configuration.try_gcloud")
    @patch("gcp_integration_quickstart.integration_configuration.gcloud")
    @patch("gcp_integration_quickstart.integration_configuration.dd_request")
    def test_create_integration_with_permissions_skips_unbilled_folder_child(
        self, mock_dd_request, mock_gcloud, mock_try_gcloud
    ):
        """An unbilled child project is skipped; the folder roles and the integration are still created."""

        mock_dd_request.return_value = ('{"data": {"id": "sa-id"}}', 201)
        actual_commands = _record_commands(
            mock_gcloud,
            mock_try_gcloud,
            failing_projects={"unbilled-project": BILLING_NOT_FOUND_STDERR},
        )
        step_reporter = Mock()

        folder = Folder(
            parent_id="parent123",
            id="folder123",
            name="Test Folder",
            child_scopes=[
                _project("unbilled-project", "folder123"),
                _project("billed-project", "folder123"),
            ],
        )

        create_integration_with_permissions(
            step_reporter,
            self.service_account,
            self.integration_configuration,
            ConfigurationScope(projects=[], folders=[folder]),
        )

        services_str = " ".join(REQUIRED_APIS)
        expected_commands = [
            f"services enable {services_str} --project unbilled-project --quiet",
            f"services enable {services_str} --project billed-project --quiet",
        ] + [
            f"resource-manager folders add-iam-policy-binding folder123 --member serviceAccount:{self.service_account} --role {role} --condition None --quiet"
            for role in REQUIRED_ROLES
        ]
        self.assertEqual(expected_commands, actual_commands)
        step_reporter.report.assert_any_call(
            message="Skipping project 'unbilled-project': it has no billing account, so the required APIs cannot be enabled"
        )
        step_reporter.report.assert_any_call(
            message="Skipped 1 project(s) without an open billing account",
            metadata={"skipped_unbilled_projects": ["unbilled-project"]},
        )
        mock_dd_request.assert_called_once()

    @patch("gcp_integration_quickstart.integration_configuration.try_gcloud")
    @patch("gcp_integration_quickstart.integration_configuration.gcloud")
    @patch("gcp_integration_quickstart.integration_configuration.dd_request")
    def test_create_integration_with_permissions_skips_unbilled_selected_project(
        self, mock_dd_request, mock_gcloud, mock_try_gcloud
    ):
        """An unbilled selected project gets no role bindings; later projects and the integration still proceed."""

        mock_dd_request.return_value = ('{"data": {"id": "sa-id"}}', 201)
        actual_commands = _record_commands(
            mock_gcloud,
            mock_try_gcloud,
            failing_projects={"unbilled-project": BILLING_NOT_FOUND_STDERR},
        )
        step_reporter = Mock()

        create_integration_with_permissions(
            step_reporter,
            self.service_account,
            self.integration_configuration,
            ConfigurationScope(
                projects=[
                    _project("unbilled-project", "parent456"),
                    _project("billed-project", "parent456"),
                ],
                folders=[],
            ),
        )

        services_str = " ".join(REQUIRED_APIS)
        expected_commands = [
            f"services enable {services_str} --project unbilled-project --quiet",
            f"services enable {services_str} --project billed-project --quiet",
        ] + [
            f"projects add-iam-policy-binding billed-project --member serviceAccount:{self.service_account} --role {role} --condition None --quiet"
            for role in REQUIRED_ROLES
        ]
        self.assertEqual(expected_commands, actual_commands)
        step_reporter.report.assert_any_call(
            message="Skipped 1 project(s) without an open billing account",
            metadata={"skipped_unbilled_projects": ["unbilled-project"]},
        )
        mock_dd_request.assert_called_once()

    @patch("gcp_integration_quickstart.integration_configuration.try_gcloud")
    @patch("gcp_integration_quickstart.integration_configuration.gcloud")
    @patch("gcp_integration_quickstart.integration_configuration.dd_request")
    def test_create_integration_with_permissions_fails_when_every_selected_project_is_skipped(
        self, mock_dd_request, mock_gcloud, mock_try_gcloud
    ):
        """With no folders, skipping every selected project fails the run instead of creating an empty integration."""

        _record_commands(
            mock_gcloud,
            mock_try_gcloud,
            failing_projects={
                "unbilled-a": BILLING_NOT_FOUND_STDERR,
                "unbilled-b": BILLING_NOT_FOUND_STDERR,
            },
        )
        step_reporter = Mock()

        with self.assertRaises(RuntimeError) as context:
            create_integration_with_permissions(
                step_reporter,
                self.service_account,
                self.integration_configuration,
                ConfigurationScope(
                    projects=[
                        _project("unbilled-a", "parent456"),
                        _project("unbilled-b", "parent456"),
                    ],
                    folders=[],
                ),
            )

        self.assertEqual(
            "none of the selected projects has an open billing account, so there is nothing to monitor",
            str(context.exception),
        )
        step_reporter.report.assert_any_call(
            message="Skipped 2 project(s) without an open billing account",
            metadata={"skipped_unbilled_projects": ["unbilled-a", "unbilled-b"]},
        )
        mock_dd_request.assert_not_called()

    @patch("gcp_integration_quickstart.integration_configuration.try_gcloud")
    @patch("gcp_integration_quickstart.integration_configuration.gcloud")
    @patch("gcp_integration_quickstart.integration_configuration.dd_request")
    def test_create_integration_with_permissions_fails_on_other_enable_errors(
        self, mock_dd_request, mock_gcloud, mock_try_gcloud
    ):
        """Errors other than a missing billing account still stop the run before the integration is created."""

        _record_commands(
            mock_gcloud,
            mock_try_gcloud,
            failing_projects={"denied-project": PERMISSION_DENIED_STDERR},
        )

        with self.assertRaises(RuntimeError) as context:
            create_integration_with_permissions(
                Mock(),
                self.service_account,
                self.integration_configuration,
                ConfigurationScope(
                    projects=[_project("denied-project", "parent456")], folders=[]
                ),
            )

        self.assertIn("PERMISSION_DENIED", str(context.exception))
        mock_dd_request.assert_not_called()

    @patch("gcp_integration_quickstart.integration_configuration.try_gcloud")
    @patch("gcp_integration_quickstart.integration_configuration.gcloud")
    @patch("gcp_integration_quickstart.integration_configuration.dd_request")
    def test_create_integration_with_permissions_skips_project_with_closed_billing_account(
        self, mock_dd_request, mock_gcloud, mock_try_gcloud
    ):
        """A project whose billing account is not open is skipped, with that reason."""

        mock_dd_request.return_value = ('{"data": {"id": "sa-id"}}', 201)
        actual_commands = _record_commands(
            mock_gcloud,
            mock_try_gcloud,
            failing_projects={"closed-billing-project": BILLING_NOT_OPEN_STDERR},
        )
        step_reporter = Mock()

        create_integration_with_permissions(
            step_reporter,
            self.service_account,
            self.integration_configuration,
            ConfigurationScope(
                projects=[
                    _project("closed-billing-project", "parent456"),
                    _project("billed-project", "parent456"),
                ],
                folders=[],
            ),
        )

        services_str = " ".join(REQUIRED_APIS)
        expected_commands = [
            f"services enable {services_str} --project closed-billing-project --quiet",
            f"services enable {services_str} --project billed-project --quiet",
        ] + [
            f"projects add-iam-policy-binding billed-project --member serviceAccount:{self.service_account} --role {role} --condition None --quiet"
            for role in REQUIRED_ROLES
        ]
        self.assertEqual(expected_commands, actual_commands)
        step_reporter.report.assert_any_call(
            message="Skipping project 'closed-billing-project': its billing account is not open, so the required APIs cannot be enabled"
        )
        step_reporter.report.assert_any_call(
            message="Skipped 1 project(s) without an open billing account",
            metadata={"skipped_unbilled_projects": ["closed-billing-project"]},
        )
        mock_dd_request.assert_called_once()


# Mirrors the error the customer hit in CLOUDS-9037.
BILLING_NOT_FOUND_STDERR = (
    "ERROR: (gcloud.services.enable) FAILED_PRECONDITION: Billing account for project "
    "'123456789012' is not found. Billing must be enabled for activation of service(s) "
    "'compute.googleapis.com' to proceed.\n"
    "- '@type': type.googleapis.com/google.rpc.ErrorInfo\n"
    "  reason: UREQ_PROJECT_BILLING_NOT_FOUND\n"
)

# Mirrors the customer's second error in CLOUDS-9037: a linked billing account that is closed.
BILLING_NOT_OPEN_STDERR = (
    "ERROR: (gcloud.services.enable) FAILED_PRECONDITION: Billing account for project "
    "'123456789012' is not open. Billing must be enabled for activation of service(s) "
    "'compute.googleapis.com' to proceed.\n"
    "- '@type': type.googleapis.com/google.rpc.PreconditionFailure\n"
    "  violations:\n"
    "  - subject: ?error_code=390002&project=123456789012&services=compute.googleapis.com\n"
    "    type: googleapis.com/billing-enabled\n"
    "- '@type': type.googleapis.com/google.rpc.ErrorInfo\n"
    "  reason: UREQ_PROJECT_BILLING_NOT_OPEN\n"
)

PERMISSION_DENIED_STDERR = (
    "ERROR: (gcloud.services.enable) PERMISSION_DENIED: Permission denied to enable "
    "service [compute.googleapis.com]\n"
)

# Shape of an org policy block, from GCP's restrictServiceUsage docs; not captured from a real run.
ORG_POLICY_RESTRICTED_STDERR = (
    "ERROR: (gcloud.services.enable) PERMISSION_DENIED: Request is disallowed by "
    "organization's constraints/gcp.restrictServiceUsage constraint for "
    "projects/restricted-project attempting to use service compute.googleapis.com.\n"
    "- '@type': type.googleapis.com/google.rpc.ErrorInfo\n"
    "  reason: RESOURCE_USAGE_RESTRICTION_VIOLATED\n"
)


def _project(project_id, parent_id):
    return Project(
        parent_id=parent_id,
        id=project_id,
        name=project_id,
        is_already_monitored=False,
    )


def _record_commands(mock_gcloud, mock_try_gcloud, failing_projects=None):
    """Record gcloud and try_gcloud calls in one ordered list.

    try_gcloud fails with the mapped stderr for commands targeting a project in failing_projects.
    """
    commands = []
    failing_projects = failing_projects or {}

    def run_gcloud(cmd, *keys):
        commands.append(str(cmd))

    def run_try_gcloud(cmd, *keys, **kwargs):
        commands.append(str(cmd))
        for project_id, stderr in failing_projects.items():
            if f"--project {project_id} " in str(cmd):
                return CommandResult(returncode=1, data=None, error=stderr)
        return CommandResult(returncode=0, data=None, error="")

    mock_gcloud.side_effect = run_gcloud
    mock_try_gcloud.side_effect = run_try_gcloud
    return commands


@contextmanager
def _step_ctx(step_reporter):
    yield step_reporter


class TestMainLogsForwardingConfiguration(unittest.TestCase):
    def setUp(self):
        self.env = {
            "DD_API_KEY": "x",
            "DD_APP_KEY": "y",
            "DD_SITE": "datad0g.com",
            "WORKFLOW_ID": "11111111-1111-1111-1111-111111111111",
        }

    @patch("gcp_integration_quickstart.main.create_project_configs")
    @patch("gcp_integration_quickstart.main.signal.signal")
    @patch("gcp_integration_quickstart.main.create_logs_forwarding_integration")
    @patch("gcp_integration_quickstart.main.create_integration_with_permissions")
    @patch("gcp_integration_quickstart.main.assign_organization_permissions")
    @patch("gcp_integration_quickstart.main.assign_delegate_permissions")
    @patch("gcp_integration_quickstart.main.find_or_create_service_account")
    @patch("gcp_integration_quickstart.main.WorkflowReporter")
    def test_main_calls_create_logs_forwarding_when_present(
        self,
        mock_workflow_reporter_cls,
        mock_find_or_create_sa,
        _mock_assign_delegate,
        mock_assign_organization_permissions,
        mock_create_integration,
        mock_create_logs_forwarding,
        _mock_signal,
        _mock_create_project_configs,
    ):
        user_selections = {
            "service_account_id": "my-sa",
            "default_project_id": "my-project",
            "projects": [],
            "folders": [],
            "integration_configuration": {
                "metric_namespace_configs": [{"namespace": "test"}],
                "monitored_resource_configs": [{"cloud_run": ["filter1"]}],
                "account_tags": ["tag1"],
                "resource_collection_enabled": True,
                "automute": False,
                "region_filter_configs": [],
                "is_global_location_enabled": True,
            },
            "logs_forwarding_configuration": {
                "region": "us-central1",
                "inclusion_filter": "",
                "exclusion_filters": [
                    {"filter": "resource.type=gce_instance", "name": "ex1"}
                ],
                "dataflow_configuration": {
                    "is_dataflow_prime_enabled": False,
                    "is_streaming_engine_enabled": False,
                    "max_workers": 5,
                    "num_workers": 1,
                    "machine_type": "n1-standard-1",
                    "parallelism": 1,
                    "batch_size": 100,
                },
            },
        }

        step_reporter = Mock()

        workflow_reporter = Mock()
        workflow_reporter.is_valid_workflow_id.return_value = True
        workflow_reporter.is_scopes_step_already_completed.return_value = True
        workflow_reporter.receive_user_selections.return_value = user_selections
        workflow_reporter.report_step.side_effect = lambda *_a, **_k: _step_ctx(
            step_reporter
        )

        mock_workflow_reporter_cls.return_value = workflow_reporter
        mock_find_or_create_sa.return_value = "sa@my-project.iam.gserviceaccount.com"

        with patch.dict(os.environ, self.env, clear=True):
            main()

        mock_create_integration.assert_called_once()
        mock_create_logs_forwarding.assert_called_once()
        mock_assign_organization_permissions.assert_not_called()

    @patch("gcp_integration_quickstart.main.create_project_configs")
    @patch("gcp_integration_quickstart.main.signal.signal")
    @patch("gcp_integration_quickstart.main.create_logs_forwarding_integration")
    @patch("gcp_integration_quickstart.main.create_integration_with_permissions")
    @patch("gcp_integration_quickstart.main.assign_organization_permissions")
    @patch("gcp_integration_quickstart.main.assign_delegate_permissions")
    @patch("gcp_integration_quickstart.main.find_or_create_service_account")
    @patch("gcp_integration_quickstart.main.WorkflowReporter")
    def test_main_skips_create_logs_forwarding_when_missing(
        self,
        mock_workflow_reporter_cls,
        mock_find_or_create_sa,
        _mock_assign_delegate,
        mock_assign_organization_permissions,
        mock_create_integration,
        mock_create_logs_forwarding,
        _mock_signal,
        _mock_create_project_configs,
    ):
        user_selections = {
            "service_account_id": "my-sa",
            "default_project_id": "my-project",
            "projects": [],
            "folders": [],
            "integration_configuration": {
                "metric_namespace_configs": [{"namespace": "test"}],
                "monitored_resource_configs": [{"cloud_run": ["filter1"]}],
                "account_tags": ["tag1"],
                "resource_collection_enabled": True,
                "automute": False,
                "region_filter_configs": [],
                "is_global_location_enabled": True,
            },
        }

        step_reporter = Mock()

        workflow_reporter = Mock()
        workflow_reporter.is_valid_workflow_id.return_value = True
        workflow_reporter.is_scopes_step_already_completed.return_value = True
        workflow_reporter.receive_user_selections.return_value = user_selections
        workflow_reporter.report_step.side_effect = lambda *_a, **_k: _step_ctx(
            step_reporter
        )

        mock_workflow_reporter_cls.return_value = workflow_reporter
        mock_find_or_create_sa.return_value = "sa@my-project.iam.gserviceaccount.com"

        with patch.dict(os.environ, self.env, clear=True):
            main()

        mock_create_integration.assert_called_once()
        mock_create_logs_forwarding.assert_not_called()
        mock_assign_organization_permissions.assert_not_called()

    @patch("gcp_integration_quickstart.main.create_project_configs")
    @patch("gcp_integration_quickstart.main.signal.signal")
    @patch("gcp_integration_quickstart.main.create_logs_forwarding_integration")
    @patch("gcp_integration_quickstart.main.create_integration_with_permissions")
    @patch("gcp_integration_quickstart.main.assign_organization_permissions")
    @patch("gcp_integration_quickstart.main.assign_delegate_permissions")
    @patch("gcp_integration_quickstart.main.find_or_create_service_account")
    @patch("gcp_integration_quickstart.main.WorkflowReporter")
    def test_main_assigns_organization_permissions_when_enabled(
        self,
        mock_workflow_reporter_cls,
        mock_find_or_create_sa,
        _mock_assign_delegate,
        mock_assign_organization_permissions,
        mock_create_integration,
        mock_create_logs_forwarding,
        _mock_signal,
        _mock_create_project_configs,
    ):
        user_selections = {
            "service_account_id": "my-sa",
            "default_project_id": "my-project",
            "projects": [],
            "folders": [],
            "integration_configuration": {
                "metric_namespace_configs": [{"namespace": "test"}],
                "monitored_resource_configs": [{"cloud_run": ["filter1"]}],
                "account_tags": ["tag1"],
                "resource_collection_enabled": True,
                "automute": False,
                "region_filter_configs": [],
                "is_global_location_enabled": True,
                "is_org_folder_resource_collection_enabled": True,
            },
        }

        step_reporter = Mock()

        workflow_reporter = Mock()
        workflow_reporter.is_valid_workflow_id.return_value = True
        workflow_reporter.is_scopes_step_already_completed.return_value = True
        workflow_reporter.receive_user_selections.return_value = user_selections
        workflow_reporter.report_step.side_effect = lambda *_a, **_k: _step_ctx(
            step_reporter
        )

        mock_workflow_reporter_cls.return_value = workflow_reporter
        mock_find_or_create_sa.return_value = "sa@my-project.iam.gserviceaccount.com"

        with patch.dict(os.environ, self.env, clear=True):
            main()

        mock_assign_organization_permissions.assert_called_once_with(
            step_reporter,
            "sa@my-project.iam.gserviceaccount.com",
            "my-project",
        )
        mock_create_integration.assert_called_once()
        mock_create_logs_forwarding.assert_not_called()

    @patch("gcp_integration_quickstart.integration_configuration.create_dataflow_job")
    @patch(
        "gcp_integration_quickstart.integration_configuration.assign_required_dataflow_roles"
    )
    @patch("gcp_integration_quickstart.integration_configuration.create_log_sinks")
    @patch(
        "gcp_integration_quickstart.integration_configuration.create_secret_manager_entry"
    )
    @patch(
        "gcp_integration_quickstart.integration_configuration.create_dataflow_staging_bucket"
    )
    @patch(
        "gcp_integration_quickstart.integration_configuration.create_topics_with_subscription"
    )
    def test_create_logs_forwarding_integration_success_when_called(
        self,
        mock_create_topics,
        mock_create_bucket,
        mock_create_secret,
        mock_create_log_sinks,
        mock_assign_roles,
        mock_create_job,
    ):
        step_reporter = Mock()
        service_account_email = "test-sa@test-project.iam.gserviceaccount.com"
        default_project_id = "default-project"
        configuration_scope = ConfigurationScope(projects=[], folders=[])

        logs_cfg = LogsForwardingConfiguration(
            region="us-central1",
            inclusion_filter="severity>=ERROR",
            exclusion_filters=[
                {"filter": "resource.type=gce_instance", "name": "ex1"},
            ],
            dataflow_configuration={
                "is_dataflow_prime_enabled": False,
                "is_streaming_engine_enabled": False,
                "max_workers": 7,
                "num_workers": 2,
                "machine_type": "n1-standard-1",
                "parallelism": 3,
                "batch_size": 111,
            },
        )

        create_logs_forwarding_integration(
            step_reporter,
            service_account_email,
            logs_cfg,
            default_project_id,
            configuration_scope,
        )

        mock_create_topics.assert_called_once_with(
            step_reporter, default_project_id, service_account_email
        )
        mock_create_bucket.assert_called_once_with(
            step_reporter, default_project_id, service_account_email, logs_cfg.region
        )
        mock_create_secret.assert_called_once_with(
            step_reporter, default_project_id, service_account_email
        )
        mock_create_log_sinks.assert_called_once_with(
            step_reporter,
            default_project_id,
            configuration_scope,
            logs_cfg.inclusion_filter,
            exclusion_filters=[
                ExclusionFilter(filter="resource.type=gce_instance", name="ex1")
            ],
        )
        mock_assign_roles.assert_called_once_with(
            step_reporter, service_account_email, default_project_id
        )

        df_args = mock_create_job.call_args.args
        self.assertEqual(
            df_args[:4],
            (step_reporter, default_project_id, service_account_email, logs_cfg.region),
        )
        self.assertIsInstance(df_args[4], DataflowConfiguration)
        self.assertEqual(df_args[4].max_workers, 7)
        self.assertEqual(df_args[4].batch_size, 111)

class TestCreateIntegrationWithPermissionsConfiguredProjects(unittest.TestCase):
    """create_integration_with_permissions returns the projects it set up."""

    def setUp(self):
        self.integration_configuration = IntegrationConfiguration(
            metric_namespace_configs=[],
            monitored_resource_configs=[],
            account_tags=[],
            resource_collection_enabled=True,
            automute=False,
        )

    @patch("gcp_integration_quickstart.integration_configuration.try_gcloud")
    @patch("gcp_integration_quickstart.integration_configuration.gcloud")
    @patch("gcp_integration_quickstart.integration_configuration.dd_request")
    def test_returns_selected_and_folder_projects_without_skipped_or_failed(
        self, mock_dd_request, mock_gcloud, mock_try_gcloud
    ):
        mock_dd_request.return_value = ('{"data": {"id": "sa-id"}}', 201)
        _record_commands(
            mock_gcloud,
            mock_try_gcloud,
            failing_projects={
                "folder-unbilled": BILLING_NOT_FOUND_STDERR,
                "folder-denied": PERMISSION_DENIED_STDERR,
                "selected-unbilled": BILLING_NOT_OPEN_STDERR,
            },
        )
        folder = Folder(
            parent_id="org",
            id="folder1",
            name="Folder",
            child_scopes=[
                _project("folder-ok", "folder1"),
                _project("folder-unbilled", "folder1"),
                Folder(
                    parent_id="folder1",
                    id="subfolder",
                    name="Subfolder",
                    child_scopes=[
                        _project("nested-ok", "subfolder"),
                        _project("folder-denied", "subfolder"),
                    ],
                ),
            ],
        )

        result = create_integration_with_permissions(
            Mock(),
            "sa@test-project.iam.gserviceaccount.com",
            self.integration_configuration,
            ConfigurationScope(
                projects=[
                    _project("selected-ok", "org"),
                    _project("selected-unbilled", "org"),
                ],
                folders=[folder],
            ),
        )

        self.assertEqual(result, ["folder-ok", "nested-ok", "selected-ok"])


class TestCreateProjectConfigs(unittest.TestCase):
    """Test the create_project_configs function."""

    def setUp(self):
        self.integration_configuration = IntegrationConfiguration(
            metric_namespace_configs=[{"id": "prometheus", "disabled": True}],
            monitored_resource_configs=[{"type": "gce_instance", "filters": ["env:prod"]}],
            account_tags=["tag1"],
            resource_collection_enabled=False,
            automute=True,
            region_filter_configs=["us-central1"],
            is_global_location_enabled=False,
            is_org_folder_resource_collection_enabled=True,
            project_filter_configs=[{"type": "include", "filters": ["p1"]}],
        )
        self.expected_attributes = {
            "automute": True,
            "resource_collection_enabled": False,
            "is_global_location_enabled": False,
            "account_tags": ["tag1"],
            "region_filter_configs": ["us-central1"],
            "metric_namespace_configs": [{"id": "prometheus", "disabled": True}],
            "monitored_resource_configs": [
                {"type": "gce_instance", "filters": ["env:prod"]}
            ],
        }

    def test_project_config_attributes_leaves_out_account_level_settings(self):
        self.assertEqual(
            project_config_attributes(self.integration_configuration),
            self.expected_attributes,
        )

    @patch("gcp_integration_quickstart.integration_configuration.dd_request")
    def test_posts_one_config_per_project(self, mock_dd_request):
        mock_dd_request.return_value = ('{"data": {"id": "uuid"}}', 201)
        step_reporter = Mock()

        create_project_configs(
            step_reporter, self.integration_configuration, ["p1", "p2"]
        )

        self.assertEqual(
            mock_dd_request.call_args_list,
            [
                unittest.mock.call(
                    "POST",
                    "/api/v2/integration/gcp/projects",
                    {
                        "data": {
                            "type": "gcp_project_config",
                            "attributes": {
                                "project_id": project_id,
                                **self.expected_attributes,
                            },
                        }
                    },
                )
                for project_id in ["p1", "p2"]
            ],
        )
        step_reporter.report.assert_any_call(
            message="Created 2 project config(s), 0 already existed, 0 failed",
            metadata={
                "created_project_config_project_ids": ["p1", "p2"],
                "existing_project_config_project_ids": [],
                "failed_project_config_project_ids": [],
            },
        )

    @patch("gcp_integration_quickstart.integration_configuration.dd_request")
    def test_keeps_going_past_existing_and_failed_projects(self, mock_dd_request):
        mock_dd_request.side_effect = [
            ('{"data": {"id": "uuid"}}', 201),
            ('{"errors": [{"detail": "Project already configured"}]}', 409),
            ('{"errors": [{"detail": "API input validation failed: bad"}]}', 400),
            RuntimeError("HTTP error 503: unavailable"),
            ('{"data": {"id": "uuid"}}', 201),
        ]
        step_reporter = Mock()

        create_project_configs(
            step_reporter,
            self.integration_configuration,
            ["created", "existing", "invalid", "unavailable", "created-too"],
        )

        self.assertEqual(mock_dd_request.call_count, 5)
        step_reporter.report.assert_any_call(
            message="Failed to create project config for project 'invalid': API input validation failed: bad"
        )
        step_reporter.report.assert_any_call(
            message="Created 2 project config(s), 1 already existed, 2 failed",
            metadata={
                "created_project_config_project_ids": ["created", "created-too"],
                "existing_project_config_project_ids": ["existing"],
                "failed_project_config_project_ids": ["invalid", "unavailable"],
            },
        )


class TestMainCreateProjectConfigs(unittest.TestCase):
    def setUp(self):
        self.env = {
            "DD_API_KEY": "x",
            "DD_APP_KEY": "y",
            "DD_SITE": "datad0g.com",
            "WORKFLOW_ID": "11111111-1111-1111-1111-111111111111",
        }
        self.user_selections = {
            "service_account_id": "my-sa",
            "default_project_id": "my-project",
            "projects": [],
            "folders": [],
            "integration_configuration": {
                "metric_namespace_configs": [],
                "monitored_resource_configs": [],
                "account_tags": [],
                "resource_collection_enabled": True,
                "automute": False,
            },
        }

    def _run_main(self, configured_project_ids, enable_per_project_configuration=True):
        if enable_per_project_configuration is not None:
            self.user_selections[
                "enable_per_project_configuration"
            ] = enable_per_project_configuration
        step_reporter = Mock()
        workflow_reporter = Mock()
        workflow_reporter.is_valid_workflow_id.return_value = True
        workflow_reporter.is_scopes_step_already_completed.return_value = True
        workflow_reporter.receive_user_selections.return_value = self.user_selections
        workflow_reporter.report_step.side_effect = lambda *_a, **_k: _step_ctx(
            step_reporter
        )

        with patch(
            "gcp_integration_quickstart.main.WorkflowReporter",
            return_value=workflow_reporter,
        ), patch(
            "gcp_integration_quickstart.main.find_or_create_service_account",
            return_value="sa@my-project.iam.gserviceaccount.com",
        ), patch(
            "gcp_integration_quickstart.main.assign_delegate_permissions"
        ), patch(
            "gcp_integration_quickstart.main.create_integration_with_permissions",
            return_value=configured_project_ids,
        ), patch(
            "gcp_integration_quickstart.main.create_project_configs"
        ) as mock_create_project_configs, patch(
            "gcp_integration_quickstart.main.signal.signal"
        ), patch.dict(os.environ, self.env, clear=True):
            main()

        steps = [c.args[0] for c in workflow_reporter.report_step.call_args_list]
        return step_reporter, steps, mock_create_project_configs

    def test_creates_project_configs_after_the_integration(self):
        step_reporter, steps, mock_create_project_configs = self._run_main(
            ["p1", "p2"]
        )

        mock_create_project_configs.assert_called_once_with(
            step_reporter,
            IntegrationConfiguration(**self.user_selections["integration_configuration"]),
            ["p1", "p2"],
        )
        self.assertEqual(
            steps[-2:],
            ["create_integration_with_permissions", "create_project_configs"],
        )

    def test_skips_project_configs_step_when_not_enabled(self):
        _, steps, mock_create_project_configs = self._run_main(
            ["p1", "p2"], enable_per_project_configuration=False
        )

        mock_create_project_configs.assert_not_called()
        self.assertNotIn("create_project_configs", steps)

    def test_skips_project_configs_step_when_flag_is_absent(self):
        _, steps, mock_create_project_configs = self._run_main(
            ["p1", "p2"], enable_per_project_configuration=None
        )

        mock_create_project_configs.assert_not_called()
        self.assertNotIn("create_project_configs", steps)

    def test_skips_project_configs_step_without_projects(self):
        _, steps, mock_create_project_configs = self._run_main([])

        mock_create_project_configs.assert_not_called()
        self.assertNotIn("create_project_configs", steps)


if __name__ == "__main__":
    unittest.main()
