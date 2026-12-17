from __future__ import annotations

from dataclasses import dataclass

from sentry_redis_tools.sliding_windows_rate_limiter import Quota

from sentry.issues.grouptype import GroupCategory, GroupType, NotificationConfig
from sentry.types.group import PriorityLevel


@dataclass(frozen=True)
class DeprecatedAIModelGroupType(GroupType):
    """
    An agent trace called an LLM model that its provider has deprecated or shut down.

    Created by `sentry.ai_monitoring.tasks.detect_deprecated_ai_models_for_organization`,
    one issue per project and model.
    """

    type_id = 14001
    slug = "deprecated_ai_model"
    description = "Deprecated AI Model"
    category = GroupCategory.OUTAGE.value
    released = False
    default_priority = PriorityLevel.LOW
    enable_auto_resolve = False
    enable_escalation_detection = False
    creation_quota = Quota(3600, 60, 100)
    notification_config = NotificationConfig(context=[])
