# Unless explicitly stated otherwise all files in this repository are licensed under the Apache-2 License.

# This product includes software developed at Datadog (https://www.datadoghq.com/) Copyright 2025 Datadog, Inc.

"""Set up Pub/Sub streams, such as resource change collection, for an existing Datadog GCP integration."""

import os
import signal
import sys
from enum import Enum

from gcp_shared.models import ConfigurationScope, Project, from_dict_recursive
from gcp_shared.pubsub_streams import (
    fetch_account_project_ids,
    parse_pubsub_streams,
    setup_pubsub_streams,
)
from gcp_shared.reporter import WorkflowReporter
from gcp_shared.scopes import collect_configuration_scopes

REQUIRED_ENVIRONMENT_VARS: set[str] = {
    "DD_API_KEY",
    "DD_APP_KEY",
    "DD_SITE",
    "WORKFLOW_ID",
}

WORKFLOW_TYPE: str = "gcp-pubsub-setup"


class OnboardingStep(str, Enum):
    SCOPES = "scopes"
    SELECTIONS = "selections"
    CREATE_PUBSUB_STREAMS = "create_pubsub_streams"


def main():
    signal.signal(signal.SIGINT, sigint_handler)
    if missing_environment_vars := REQUIRED_ENVIRONMENT_VARS - os.environ.keys():
        print(
            f"Missing required environment variables: {', '.join(missing_environment_vars)}"
        )
        exit(1)

    workflow_id = os.environ["WORKFLOW_ID"]

    workflow_reporter = WorkflowReporter(workflow_id, WORKFLOW_TYPE)

    if not workflow_reporter.is_valid_workflow_id(OnboardingStep.CREATE_PUBSUB_STREAMS):
        print(
            f"Workflow ID {workflow_id} has already been used. Please start a new workflow."
        )
        exit(1)

    workflow_reporter.handle_login_step()

    with workflow_reporter.report_step(OnboardingStep.SCOPES) as step_reporter:
        if not workflow_reporter.is_scopes_step_already_completed():
            collect_configuration_scopes(step_reporter, include_feed_organizations=True)

    with workflow_reporter.report_step(OnboardingStep.SELECTIONS):
        user_selections = workflow_reporter.receive_user_selections()
        # The integration already exists, so the UI sends its account instead of creating one.
        service_account_email = user_selections.get("service_account_email")
        service_account_reference_id = user_selections.get("service_account_reference_id")
        if not service_account_email or not service_account_reference_id:
            raise RuntimeError(
                "the selections must include the existing account's service_account_email and service_account_reference_id"
            )
        pubsub_streams = parse_pubsub_streams(user_selections.get("pubsub_streams"))
        if not pubsub_streams:
            raise RuntimeError("no Pub/Sub stream was selected")
        monitored_project_ids = fetch_account_project_ids(service_account_reference_id)

    configuration_scope = ConfigurationScope(
        projects=[
            Project(**project) for project in user_selections.get("projects", [])
        ],
        folders=[
            from_dict_recursive(folder) for folder in user_selections.get("folders", [])
        ],
    )

    with workflow_reporter.report_step(
        OnboardingStep.CREATE_PUBSUB_STREAMS
    ) as step_reporter:
        setup_pubsub_streams(
            step_reporter,
            pubsub_streams,
            service_account_email,
            service_account_reference_id,
            configuration_scope,
            hub_project_ids=monitored_project_ids,
        )

    print("Script succeeded. You may exit this shell.")


def sigint_handler(_, __):
    print("Script terminating.")
    sys.exit(0)


if __name__ == "__main__":
    main()
