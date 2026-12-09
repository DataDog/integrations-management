# Unless explicitly stated otherwise all files in this repository are licensed under the Apache-2 License.

# This product includes software developed at Datadog (https://www.datadoghq.com/) Copyright 2025 Datadog, Inc.

import json
import unittest
from unittest.mock import Mock, patch
import os
from contextlib import ExitStack, contextmanager

from gcp_integration_quickstart.integration_configuration import (
    REQUIRED_APIS,
    REQUIRED_ROLES,
    CUSTOM_ORG_ROLE_ID,
    CUSTOM_ORG_ROLE_PERMISSIONS,
    assign_delegate_permissions,
    assign_organization_permissions,
    create_integration_with_permissions,
    create_logs_forwarding_integration,
    enable_required_apis,
    resolve_access_requirements,
)

from gcp_integration_quickstart.models import (
    AccessRequirements,
    IntegrationConfiguration,
    LogsForwardingConfiguration,
    from_selection,
)

from gcp_shared.dataflow_models import DataflowConfiguration, ExclusionFilter
from gcp_shared.gcloud import CommandResult, GcloudCmd
from gcp_shared.models import (
    ConfigurationScope,
    Folder,
    Project,
)
from gcp_shared.service_accounts import find_or_create_service_account
from gcp_integration_quickstart.main import OnboardingStep, main

BASE_ACCESS_REQUIREMENTS = AccessRequirements(
    project_roles=REQUIRED_ROLES, apis=REQUIRED_APIS
)


class TestResolveAccessRequirements(unittest.TestCase):
    """Test the resolve_access_requirements function."""

    def test_uses_access_requirements_as_the_complete_set(self):
        """Test that access_requirements replaces the base roles and APIs and product requirements."""
        access_requirements = resolve_access_requirements(
            {
                "access_requirements": {
                    "project_roles": ["roles/a", "roles/b", "roles/a"],
                    "organization_roles": ["roles/org"],
                    "apis": ["a.googleapis.com"],
                    "unknown_field": ["ignored"],
                },
                "product_requirements": {
                    "required_roles": ["roles/product"],
                    "required_apis": ["product.googleapis.com"],
                },
            }
        )

        self.assertEqual(
            access_requirements,
            AccessRequirements(
                project_roles=["roles/a", "roles/b"],
                organization_roles=["roles/org"],
                apis=["a.googleapis.com"],
            ),
        )

    def test_adds_product_requirements_to_the_base_without_access_requirements(self):
        """Test the fallback for setup UIs that send only product_requirements."""
        access_requirements = resolve_access_requirements(
            {
                "product_requirements": {
                    "required_roles": ["roles/product", REQUIRED_ROLES[0]],
                    "required_apis": ["product.googleapis.com"],
                },
            }
        )

        self.assertEqual(
            access_requirements,
            AccessRequirements(
                project_roles=REQUIRED_ROLES + ["roles/product"],
                apis=REQUIRED_APIS + ["product.googleapis.com"],
            ),
        )

    def test_uses_the_base_without_any_requirements(self):
        """Test the fallback for setup UIs that send no requirements."""
        self.assertEqual(resolve_access_requirements({}), BASE_ACCESS_REQUIREMENTS)


class TestFromSelection(unittest.TestCase):
    """Test the from_selection function."""

    def test_ignores_unknown_keys(self):
        """Test that a field from a newer setup UI does not stop the script."""
        self.assertEqual(
            from_selection(
                AccessRequirements, {"apis": ["a.googleapis.com"], "new_field": True}
            ),
            AccessRequirements(apis=["a.googleapis.com"]),
        )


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
    def test_assign_organization_permissions_with_organization_roles(self, mock_gcloud):
        """Test assign_organization_permissions binds the organization roles after the custom role."""

        mock_gcloud.side_effect = [
            [{"id": "org-123", "type": "organization"}],
            [{"name": f"organizations/org-123/roles/{CUSTOM_ORG_ROLE_ID}"}],
            None,
            None,
            None,
            None,
        ]

        assign_organization_permissions(
            Mock(),
            "test-sa@test-project.iam.gserviceaccount.com",
            "test-project",
            ["roles/first.role", "roles/second.role"],
        )

        actual_commands = [str(call[0][0]) for call in mock_gcloud.call_args_list]

        self.assertEqual(
            actual_commands[4:],
            [
                str(
                    GcloudCmd("organizations", "add-iam-policy-binding")
                    .arg("org-123")
                    .param(
                        "--member",
                        "serviceAccount:test-sa@test-project.iam.gserviceaccount.com",
                    )
                    .param("--role", role)
                    .param("--condition", "None")
                    .flag("--quiet")
                )
                for role in ["roles/first.role", "roles/second.role"]
            ],
        )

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
            BASE_ACCESS_REQUIREMENTS,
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
    def test_create_integration_with_permissions_grants_only_the_given_access_requirements(
        self, mock_dd_request, mock_gcloud, mock_try_gcloud
    ):
        """Test create_integration_with_permissions grants the given roles and APIs, without the base ones."""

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

        access_requirements = AccessRequirements(
            project_roles=["roles/first.role", "roles/second.role"],
            apis=["first-api.googleapis.com", "second-api.googleapis.com"],
        )

        create_integration_with_permissions(
            step_reporter,
            self.service_account,
            self.integration_configuration,
            configuration_scope,
            access_requirements,
        )

        expected_commands = [
            "services enable first-api.googleapis.com second-api.googleapis.com --project project123 --quiet"
        ]

        for role in access_requirements.project_roles:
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
            BASE_ACCESS_REQUIREMENTS,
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
                BASE_ACCESS_REQUIREMENTS,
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
            BASE_ACCESS_REQUIREMENTS,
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
            BASE_ACCESS_REQUIREMENTS,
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
            BASE_ACCESS_REQUIREMENTS,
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
            BASE_ACCESS_REQUIREMENTS,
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
            BASE_ACCESS_REQUIREMENTS,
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
                BASE_ACCESS_REQUIREMENTS,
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
                BASE_ACCESS_REQUIREMENTS,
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
            BASE_ACCESS_REQUIREMENTS,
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


@contextmanager
def _recording_step_ctx(failed_steps, step, step_reporter):
    """Like a workflow step: record the step as failed when its body raises."""
    try:
        yield step_reporter
    except Exception:
        failed_steps.append(step)
        raise


def _main_selections(is_org_folder_resource_collection_enabled=False, **extra):
    return {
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
            "is_org_folder_resource_collection_enabled": is_org_folder_resource_collection_enabled,
        },
        **extra,
    }


class TestEnableRequiredApis(unittest.TestCase):
    """Test the enable_required_apis function."""

    @patch("gcp_integration_quickstart.integration_configuration.try_gcloud")
    def test_keeps_the_project_without_apis_to_enable(self, mock_try_gcloud):
        step_reporter = Mock()

        self.assertTrue(
            enable_required_apis(step_reporter, _project("project123", "parent"), [])
        )

        mock_try_gcloud.assert_not_called()
        step_reporter.report.assert_not_called()


class TestMainLogsForwardingConfiguration(unittest.TestCase):
    def setUp(self):
        self.env = {
            "DD_API_KEY": "x",
            "DD_APP_KEY": "y",
            "DD_SITE": "datad0g.com",
            "WORKFLOW_ID": "11111111-1111-1111-1111-111111111111",
        }

    def _run_main(self, user_selections, failed_steps=None):
        """Run main() with its collaborators mocked, and return the mocks by name.

        The names of the steps whose body raised are added to failed_steps.
        """
        failed_steps = [] if failed_steps is None else failed_steps
        step_reporter = Mock()
        workflow_reporter = Mock()
        workflow_reporter.is_valid_workflow_id.return_value = True
        workflow_reporter.is_scopes_step_already_completed.return_value = True
        workflow_reporter.receive_user_selections.return_value = user_selections
        workflow_reporter.report_step.side_effect = (
            lambda step, *_a, **_k: _recording_step_ctx(
                failed_steps, step, step_reporter
            )
        )

        names = [
            "signal.signal",
            "create_logs_forwarding_integration",
            "create_integration_with_permissions",
            "assign_organization_permissions",
            "assign_delegate_permissions",
            "find_or_create_service_account",
        ]
        with ExitStack() as stack:
            mocks = {
                name: stack.enter_context(
                    patch(f"gcp_integration_quickstart.main.{name}")
                )
                for name in names
            }
            stack.enter_context(
                patch(
                    "gcp_integration_quickstart.main.WorkflowReporter",
                    return_value=workflow_reporter,
                )
            )
            stack.enter_context(patch.dict(os.environ, self.env, clear=True))
            mocks[
                "find_or_create_service_account"
            ].return_value = "sa@my-project.iam.gserviceaccount.com"
            main()
        return mocks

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
            "access_requirements": {
                "project_roles": ["roles/project.role"],
                "organization_roles": ["roles/org.role"],
                "apis": ["project-api.googleapis.com"],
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
            ["roles/org.role"],
        )
        mock_create_integration.assert_called_once()
        self.assertEqual(
            mock_create_integration.call_args[0][4],
            AccessRequirements(
                project_roles=["roles/project.role"],
                organization_roles=["roles/org.role"],
                apis=["project-api.googleapis.com"],
            ),
        )
        mock_create_logs_forwarding.assert_not_called()

    def test_main_skips_organization_roles_when_org_folder_collection_is_disabled(
        self,
    ):
        mocks = self._run_main(
            _main_selections(
                access_requirements={
                    "project_roles": ["roles/project.role"],
                    "organization_roles": ["roles/org.role"],
                    "apis": ["project-api.googleapis.com"],
                }
            )
        )

        mocks["assign_organization_permissions"].assert_not_called()
        self.assertEqual(
            mocks["create_integration_with_permissions"].call_args[0][4],
            AccessRequirements(
                project_roles=["roles/project.role"],
                organization_roles=["roles/org.role"],
                apis=["project-api.googleapis.com"],
            ),
        )

    def test_main_uses_the_base_and_product_requirements_without_access_requirements(
        self,
    ):
        mocks = self._run_main(
            _main_selections(
                product_requirements={
                    "required_roles": ["roles/product.role"],
                    "required_apis": ["product-api.googleapis.com"],
                }
            )
        )

        self.assertEqual(
            mocks["create_integration_with_permissions"].call_args[0][4],
            AccessRequirements(
                project_roles=REQUIRED_ROLES + ["roles/product.role"],
                apis=REQUIRED_APIS + ["product-api.googleapis.com"],
            ),
        )

    def test_main_reports_malformed_access_requirements_in_the_selections_step(self):
        failed_steps = []

        with self.assertRaises(TypeError):
            self._run_main(
                _main_selections(access_requirements={"project_roles": None}),
                failed_steps,
            )

        self.assertEqual(failed_steps, [OnboardingStep.SELECTIONS])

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

if __name__ == "__main__":
    unittest.main()
