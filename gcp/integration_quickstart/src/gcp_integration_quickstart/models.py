# Unless explicitly stated otherwise all files in this repository are licensed under the Apache-2 License.

# This product includes software developed at Datadog (https://www.datadoghq.com/) Copyright 2025 Datadog, Inc.

from dataclasses import dataclass, field, fields
from typing import Any, TypedDict, TypeVar

T = TypeVar("T")


def from_selection(cls: type[T], data: dict[str, Any]) -> T:
    """Build a dataclass from a user selections dict, ignoring the keys it does not define.

    A newer setup UI can send fields that this script does not know yet."""
    known_fields = {f.name for f in fields(cls)}
    return cls(**{key: value for key, value in data.items() if key in known_fields})


class ProjectFilterConfig(TypedDict):
    """One entry of the account's project_filter_configs, as the Datadog API takes it."""

    type: str
    filters: list[str]


@dataclass
class IntegrationConfiguration:
    """Holds configuration details for the GCP integration with Datadog."""

    metric_namespace_configs: list[dict[str, Any]]
    monitored_resource_configs: list[dict[str, list[str]]]
    account_tags: list[str]
    resource_collection_enabled: bool
    automute: bool

    region_filter_configs: list[str] = field(default_factory=list)
    is_global_location_enabled: bool = True
    is_org_folder_resource_collection_enabled: bool = False
    project_filter_configs: list[ProjectFilterConfig] = field(default_factory=list)


@dataclass
class ProductRequirements:
    """Holds product requirements for a downstream Datadog product."""

    required_roles: list[str]
    required_apis: list[str]


@dataclass
class AccessRequirements:
    """The complete set of roles to grant and APIs to enable for the service account."""

    # Granted on each selected project and folder.
    project_roles: list[str] = field(default_factory=list)
    # Granted on the organization, only when org/folder resource collection is enabled.
    organization_roles: list[str] = field(default_factory=list)
    # Enabled on each monitored project.
    apis: list[str] = field(default_factory=list)


@dataclass
class LogsForwardingConfiguration:
    """Wrapper for logs forwarding in main onboarding"""

    region: str
    exclusion_filters: list[dict[str, str]]
    inclusion_filter: str
    dataflow_configuration: dict[str, Any]
