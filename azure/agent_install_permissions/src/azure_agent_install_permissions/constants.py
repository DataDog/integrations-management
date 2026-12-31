# Unless explicitly stated otherwise all files in this repository are licensed under the Apache-2 License.

# This product includes software developed at Datadog (https://www.datadoghq.com/) Copyright 2026 Datadog, Inc.

ARM_URL = "https://management.azure.com"
AUTHORIZATION_API_VERSION = "2022-04-01"
# Each worker runs an `az` process (100 MB+), and ARM throttles bursts.
MAX_AZ_WORKERS = 8

CUSTOM_ROLE_NAME = "Datadog Agent Installation"
# Fixed so every run finds and updates the same role definition. IDs only need to be unique within a tenant.
CUSTOM_ROLE_ID = "2e46b5a0-fad7-4b1b-be79-82bfbd32410b"
CUSTOM_ROLE_DESCRIPTION = (
    "Lets Datadog install, update and remove the Datadog Agent VM extension, and run commands, on virtual machines."
)
CUSTOM_ROLE_ACTIONS = [
    "Microsoft.Compute/virtualMachines/extensions/write",
    "Microsoft.Compute/virtualMachines/extensions/delete",
    "Microsoft.Compute/virtualMachines/runCommand/action",
    "Microsoft.Compute/virtualMachines/read",
    "Microsoft.Compute/virtualMachines/extensions/read",
    "Microsoft.Compute/virtualMachines/instanceView/read",
    "Microsoft.Compute/locations/publishers/artifacttypes/types/versions/read",
    "Microsoft.Compute/locations/operations/read",
]

FALLBACK_ROLE_NAME = "Virtual Machine Contributor"
FALLBACK_ROLE_ID = "9980e02c-c2be-4d73-94e8-173b1dc7cf3c"

ASSIGN_ROLES_ACTION = "Microsoft.Authorization/roleAssignments/write"
CREATE_ROLES_ACTION = "Microsoft.Authorization/roleDefinitions/write"


def role_definition_id(subscription_id: str, role_id: str) -> str:
    return f"/subscriptions/{subscription_id}/providers/Microsoft.Authorization/roleDefinitions/{role_id}"
