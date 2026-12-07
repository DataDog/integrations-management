# Unless explicitly stated otherwise all files in this repository are licensed under the Apache-2 License.

# This product includes software developed at Datadog (https://www.datadoghq.com/) Copyright 2025 Datadog, Inc.

import json
import unittest
from unittest.mock import Mock, patch

from gcp_shared.models import Folder, Project
from gcp_shared.scopes import (
    collect_configuration_scopes,
    fetch_feed_organizations,
    fetch_folders,
    fetch_iam_permissions_for,
)


class TestFetchFolders(unittest.TestCase):
    """Test the fetch_folders function."""

    @patch("gcp_shared.scopes.request")
    def test_fetch_folders_success(self, mock_request):
        """Test fetch_folders when successful."""
        mock_request.return_value = (
            '{"folders": [{"displayName": "Test Folder", "name": "folders/folder123", "parent": "folders/parent456"}]}',
            200,
        )

        result = fetch_folders("test-token")

        mock_request.assert_called_once_with(
            "POST",
            "https://cloudresourcemanager.googleapis.com/v2/folders:search",
            {"query": "lifecycleState=ACTIVE"},
            headers={
                "Authorization": "Bearer test-token",
                "Content-Type": "application/json",
            },
        )
        self.assertEqual(
            result,
            [
                {
                    "displayName": "Test Folder",
                    "name": "folders/folder123",
                    "parent": "folders/parent456",
                }
            ],
        )

    @patch("gcp_shared.scopes.request")
    def test_fetch_folders_with_pagination(self, mock_request):
        """Test fetch_folders with pagination."""
        # First call returns first page with nextPageToken
        # Second call returns second page without nextPageToken
        mock_request.side_effect = [
            (
                '{"folders": [{"displayName": "Folder 1", "name": "folders/folder1", "parent": "folders/parent1"}], "nextPageToken": "token123"}',
                200,
            ),
            (
                '{"folders": [{"displayName": "Folder 2", "name": "folders/folder2", "parent": "folders/parent2"}]}',
                200,
            ),
        ]

        result = fetch_folders("test-token")

        self.assertEqual(mock_request.call_count, 2)

        mock_request.assert_any_call(
            "POST",
            "https://cloudresourcemanager.googleapis.com/v2/folders:search",
            {"query": "lifecycleState=ACTIVE"},
            headers={
                "Authorization": "Bearer test-token",
                "Content-Type": "application/json",
            },
        )

        mock_request.assert_any_call(
            "POST",
            "https://cloudresourcemanager.googleapis.com/v2/folders:search",
            {
                "query": "lifecycleState=ACTIVE",
                "pageToken": "token123",
            },
            headers={
                "Authorization": "Bearer test-token",
                "Content-Type": "application/json",
            },
        )

        self.assertEqual(
            result,
            [
                {
                    "displayName": "Folder 1",
                    "name": "folders/folder1",
                    "parent": "folders/parent1",
                },
                {
                    "displayName": "Folder 2",
                    "name": "folders/folder2",
                    "parent": "folders/parent2",
                },
            ],
        )

    @patch("gcp_shared.scopes.request")
    def test_fetch_folders_api_error(self, mock_request):
        """Test fetch_folders when API returns error."""
        mock_request.return_value = ('{"error": "server error"}', 500)

        with self.assertRaises(RuntimeError) as context:
            fetch_folders("test-token")

        self.assertIn("failed to fetch folders", str(context.exception))


class TestFetchIamPermissionsFor(unittest.TestCase):
    """Test the fetch_iam_permissions_for function."""

    @patch("gcp_shared.scopes.request")
    def test_fetch_iam_permissions_for_project(self, mock_request):
        """Test fetch_iam_permissions_for for a project."""
        mock_request.return_value = ('{"permissions": ["test"]}', 200)

        project = Project(
            parent_id="parent123",
            id="project123",
            name="Test Project",
            is_already_monitored=False,
        )

        result_scope, result_response, result_status = fetch_iam_permissions_for(
            project, "test_token"
        )

        mock_request.assert_called_once_with(
            "POST",
            "https://cloudresourcemanager.googleapis.com/v1/projects/project123:testIamPermissions",
            {"permissions": project.required_permissions},
            {
                "Authorization": "Bearer test_token",
                "Content-Type": "application/json",
            },
        )
        self.assertEqual(result_scope, project)
        self.assertEqual(result_response, '{"permissions": ["test"]}')
        self.assertEqual(result_status, 200)

    @patch("gcp_shared.scopes.request")
    def test_fetch_iam_permissions_for_folder(self, mock_request):
        """Test fetch_iam_permissions_for for a folder."""
        mock_request.return_value = ('{"permissions": ["test"]}', 200)

        folder = Folder(parent_id="parent123", id="folder123", name="Test Folder")

        result_scope, result_response, result_status = fetch_iam_permissions_for(
            folder, "test_token"
        )

        mock_request.assert_called_once_with(
            "POST",
            "https://cloudresourcemanager.googleapis.com/v2/folders/folder123:testIamPermissions",
            {"permissions": folder.required_permissions},
            {
                "Authorization": "Bearer test_token",
                "Content-Type": "application/json",
            },
        )
        self.assertEqual(result_scope, folder)
        self.assertEqual(result_response, '{"permissions": ["test"]}')
        self.assertEqual(result_status, 200)


class TestCollectConfigurationScopes(unittest.TestCase):
    """Test the collect_configuration_scopes function."""

    @patch("gcp_shared.scopes.gcloud")
    @patch("gcp_shared.scopes.dd_request")
    @patch("gcp_shared.scopes.request")
    @patch("gcp_shared.scopes.fetch_folders")
    def test_collect_configuration_scopes_get_service_accounts_404(
        self, mock_fetch_folders, mock_request, mock_dd_request, mock_gcloud
    ):
        """Test collect_configuration_scopes when get service accounts endpoint returns 404 (no existing accounts)."""

        mock_dd_request.return_value = ('{"error": "not found"}', 404)

        mock_request.return_value = (
            '{"permissions": ["resourcemanager.projects.setIamPolicy", "serviceusage.services.enable"]}',
            200,
        )

        def gcloud_side_effect(cmd, *_):
            cmd_str = str(cmd)
            if "auth print-access-token" in cmd_str:
                return {"token": "test-token"}
            elif "projects list" in cmd_str:
                return [
                    {
                        "name": "Test Project",
                        "projectId": "test-project",
                        "parent": {"id": "parent123"},
                    }
                ]
            else:
                return None

        mock_gcloud.side_effect = gcloud_side_effect

        mock_fetch_folders.return_value = [
            {
                "displayName": "Test Folder",
                "name": "folders/folder123",
                "parent": "folders/parent456",
            }
        ]

        step_reporter = Mock()

        collect_configuration_scopes(step_reporter)

        mock_dd_request.assert_called_once_with(
            "GET", "/api/v2/integration/gcp/accounts"
        )

        actual_commands = [str(call[0][0]) for call in mock_gcloud.call_args_list]

        self.assertEqual(len(actual_commands), 2)
        self.assertEqual(
            actual_commands[0],
            "projects list '--filter=lifecycleState=ACTIVE AND NOT projectId:sys*'",
        )
        self.assertEqual(actual_commands[1], "auth print-access-token")

        mock_fetch_folders.assert_called_once_with("test-token")

        step_reporter.report.assert_called_once()
        call_args = step_reporter.report.call_args
        self.assertIn("metadata", call_args.kwargs)
        metadata = call_args.kwargs["metadata"]
        self.assertIn("folders", metadata)
        self.assertIn("projects", metadata)

    @patch("gcp_shared.scopes.gcloud")
    @patch("gcp_shared.scopes.dd_request")
    @patch("gcp_shared.scopes.request")
    @patch("gcp_shared.scopes.fetch_folders")
    def test_collect_configuration_scopes_get_service_accounts_200(
        self, mock_fetch_folders, mock_request, mock_dd_request, mock_gcloud
    ):
        """Test collect_configuration_scopes when get service accounts endpoint returns 200 (existing accounts)."""

        mock_dd_request.return_value = (
            '{"data": [{"meta": {"accessible_projects": ["existing-project"]}}]}',
            200,
        )

        mock_request.return_value = (
            '{"permissions": ["resourcemanager.projects.setIamPolicy", "serviceusage.services.enable"]}',
            200,
        )

        def gcloud_side_effect(cmd, *_):
            cmd_str = str(cmd)
            if "auth print-access-token" in cmd_str:
                return {"token": "test-token"}
            elif "projects list" in cmd_str:
                return [
                    {
                        "name": "Test Project",
                        "projectId": "test-project",
                        "parent": {"id": "parent123"},
                    }
                ]
            else:
                return None

        mock_gcloud.side_effect = gcloud_side_effect

        mock_fetch_folders.return_value = [
            {
                "displayName": "Test Folder",
                "name": "folders/folder123",
                "parent": "folders/parent456",
            }
        ]

        step_reporter = Mock()

        collect_configuration_scopes(step_reporter)

        mock_dd_request.assert_called_once_with(
            "GET", "/api/v2/integration/gcp/accounts"
        )

        actual_commands = [str(call[0][0]) for call in mock_gcloud.call_args_list]

        self.assertEqual(len(actual_commands), 2)
        self.assertEqual(
            actual_commands[0],
            "projects list '--filter=lifecycleState=ACTIVE AND NOT projectId:sys*'",
        )
        self.assertEqual(actual_commands[1], "auth print-access-token")

        mock_fetch_folders.assert_called_once_with("test-token")

        step_reporter.report.assert_called_once()
        call_args = step_reporter.report.call_args
        self.assertIn("metadata", call_args.kwargs)
        metadata = call_args.kwargs["metadata"]
        self.assertIn("folders", metadata)
        self.assertIn("projects", metadata)

    @patch("gcp_shared.scopes.dd_request")
    def test_collect_configuration_scopes_get_service_accounts_error(
        self, mock_dd_request
    ):
        """Test collect_configuration_scopes when get service accounts endpoint returns an error status."""

        mock_dd_request.return_value = ('{"error": "server error"}', 500)

        step_reporter = Mock()

        with self.assertRaises(RuntimeError) as context:
            collect_configuration_scopes(step_reporter)

        self.assertIn("failed to get service accounts", str(context.exception))

        mock_dd_request.assert_called_once_with(
            "GET", "/api/v2/integration/gcp/accounts"
        )

    @patch("gcp_shared.scopes.fetch_feed_organizations")
    @patch("gcp_shared.scopes.filter_configuration_scope")
    @patch("gcp_shared.scopes.fetch_folders", return_value=[])
    @patch("gcp_shared.scopes.gcloud")
    @patch("gcp_shared.scopes.dd_request", return_value=('{"data": []}', 200))
    def test_organizations_are_not_looked_up_by_default(
        self, _dd_request, mock_gcloud, _fetch_folders, mock_filter, mock_fetch_organizations
    ):
        mock_gcloud.side_effect = lambda cmd, *_: (
            {"token": "test-token"} if "auth print-access-token" in str(cmd) else []
        )
        mock_filter.return_value = Mock(folders=[], projects=[])
        step_reporter = Mock()

        collect_configuration_scopes(step_reporter)

        mock_fetch_organizations.assert_not_called()
        self.assertNotIn("organizations", step_reporter.report.call_args.kwargs["metadata"])


class TestFetchFeedOrganizations(unittest.TestCase):
    """Test the fetch_feed_organizations function."""

    def fake_request(self, search_pages, granted):
        pages = iter(search_pages)

        def request(method, url, body=None, headers=None):
            if url.endswith("organizations:search"):
                return json.dumps(next(pages)), 200
            organization_id = url.split("/")[-1].split(":")[0]
            if organization_id not in granted:
                return json.dumps({}), 200
            return json.dumps({"permissions": ["cloudasset.feeds.create"]}), 200

        return request

    def test_keeps_active_organizations_where_feeds_can_be_created(self):
        search_pages = [
            {
                "organizations": [
                    {"name": "organizations/1", "displayName": "one.com", "lifecycleState": "ACTIVE"},
                    {"name": "organizations/2", "displayName": "two.com", "lifecycleState": "ACTIVE"},
                ],
                "nextPageToken": "next",
            },
            {
                "organizations": [
                    {"name": "organizations/3", "displayName": "three.com", "lifecycleState": "DELETE_REQUESTED"},
                    {"name": "organizations/4", "displayName": "four.com"},
                ]
            },
        ]
        with patch(
            "gcp_shared.scopes.request",
            side_effect=self.fake_request(search_pages, granted={"1", "3", "4"}),
        ) as mock_request:
            organizations = fetch_feed_organizations("token")

        self.assertEqual(
            organizations, [{"id": "1", "name": "one.com"}, {"id": "4", "name": "four.com"}]
        )
        search_bodies = [
            c.args[2] for c in mock_request.call_args_list if c.args[1].endswith(":search")
        ]
        self.assertEqual(search_bodies, [{"pageSize": 100}, {"pageSize": 100, "pageToken": "next"}])

    def test_search_failure_hides_organizations(self):
        for side_effect in (
            lambda *a, **k: ("forbidden", 403),
            RuntimeError("HTTP error 503"),
        ):
            with self.subTest(side_effect=side_effect):
                with patch("gcp_shared.scopes.request", side_effect=side_effect):
                    self.assertEqual(fetch_feed_organizations("token"), [])

    def test_permission_check_failure_hides_the_organization(self):
        def request(method, url, body=None, headers=None):
            if url.endswith("organizations:search"):
                return json.dumps({"organizations": [{"name": "organizations/1"}]}), 200
            return "error", 500

        with patch("gcp_shared.scopes.request", side_effect=request):
            self.assertEqual(fetch_feed_organizations("token"), [])

    @patch("gcp_shared.scopes.fetch_feed_organizations")
    @patch("gcp_shared.scopes.filter_configuration_scope")
    @patch("gcp_shared.scopes.fetch_folders")
    @patch("gcp_shared.scopes.gcloud")
    @patch("gcp_shared.scopes.dd_request")
    def test_collect_configuration_scopes_reports_organizations(
        self,
        mock_dd_request,
        mock_gcloud,
        mock_fetch_folders,
        mock_filter,
        mock_fetch_organizations,
    ):
        from gcp_shared.models import ConfigurationScope

        mock_dd_request.return_value = (json.dumps({"data": []}), 200)
        mock_gcloud.side_effect = [[], {"token": "t"}]
        mock_fetch_folders.return_value = []
        mock_filter.return_value = ConfigurationScope(projects=[], folders=[])
        mock_fetch_organizations.return_value = [{"id": "1", "name": "one.com"}]
        step_reporter = Mock()

        collect_configuration_scopes(step_reporter, include_feed_organizations=True)

        mock_fetch_organizations.assert_called_once_with("t")
        self.assertEqual(
            step_reporter.report.call_args.kwargs["metadata"]["organizations"],
            [{"id": "1", "name": "one.com"}],
        )

if __name__ == "__main__":
    unittest.main()
