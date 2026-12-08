"""The bot scopes the Slack apps request on install, and the features that need them."""

from __future__ import annotations

from typing import NamedTuple

from sentry import options
from sentry.integrations.constants import SlackScope
from sentry.integrations.types import IntegrationProviderSlug


class SlackScopeFeature(NamedTuple):
    key: str
    description: str


# Only scopes listed here mark an install out of date, so the upgrade modal can always
# say what reinstalling unlocks. Ordered as the modal lists them.
SLACK_SCOPE_FEATURES: dict[str, SlackScopeFeature] = {
    SlackScope.APP_MENTIONS_READ: SlackScopeFeature(
        key="seer_mentions",
        description="Mention @Sentry in Slack to ask any questions and investigate issues.",
    ),
    SlackScope.ASSISTANT_WRITE: SlackScopeFeature(
        key="seer_direct_messages",
        description="Message Sentry directly in Slack to ask questions and investigate issues.",
    ),
}


def get_requested_slack_scopes(*, provider_key: str) -> frozenset[str]:
    """The bot scopes a new install of the given Slack provider requests."""
    scopes = frozenset(options.get("slack.oauth-scopes"))
    if provider_key == IntegrationProviderSlug.SLACK_STAGING.value:
        scopes |= frozenset(options.get("slack-staging.extra-oauth-scopes"))
    return scopes


def get_missing_slack_features(
    *, provider_key: str, granted_scopes: list[str] | None
) -> list[SlackScopeFeature]:
    """Features an install lacks because a scope we now request was never granted."""
    requested = get_requested_slack_scopes(provider_key=provider_key)
    granted = set(granted_scopes or [])
    return [
        feature
        for scope, feature in SLACK_SCOPE_FEATURES.items()
        if scope in requested and scope not in granted
    ]
