"""
Detect LLM models in agent traces that their provider is shutting down.

The shutdown dates come from LiteLLM's deprecated models list
(https://models.litellm.ai/deprecated-models), which tracks the makers' own APIs and
hosting platforms like Azure, Bedrock or Together. `refresh_deprecations` caches it, and
`find_deprecation` matches it against the models that gen_ai spans report.

A host retires the models it serves on its own schedule: Azure retiring gpt-5.2 says
nothing about OpenAI's own API. So a host's rows only match calls through that host.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any
from uuid import uuid4

from sentry.ai_monitoring.grouptype import DeprecatedAIModelGroupType
from sentry.http import safe_urlopen
from sentry.issues.issue_occurrence import IssueEvidence, IssueOccurrence
from sentry.issues.producer import PayloadType, produce_occurrence_to_kafka
from sentry.models.organization import Organization
from sentry.models.project import Project
from sentry.search.eap.types import SearchResolverConfig
from sentry.search.events.types import SnubaParams
from sentry.snuba.referrer import Referrer
from sentry.snuba.spans_rpc import Spans
from sentry.types.group import PriorityLevel
from sentry.utils.cache import cache

LITELLM_URL = "https://models.litellm.ai/deprecated-models.json"
CACHE_KEY = "ai-model-deprecations:litellm"
# The list is refetched daily. Keep the last good copy for a week, so a few failed
# fetches don't stop detection.
CACHE_TTL = int(timedelta(days=7).total_seconds())

# How far back detection looks for spans.
LOOKBACK = timedelta(days=7)
# Rows of (project, reported model, provider) per organization. Organizations rarely use
# more than a few dozen models, so hitting this means the results are incomplete.
MAX_REPORTED_MODEL_ROWS = 1000

# Only deprecations that shut down after today and within this horizon are kept. Later
# dates reflect provider listings that often move, and past ones are already gone.
DETECTION_HORIZON = timedelta(days=90)

# Severity tiers by time left until the shutdown.
SHUTDOWN_SOON = timedelta(days=30)
SHUTDOWN_IMMINENT = timedelta(days=7)

VALID_MODEL_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._:@/-]{0,127}$")

# Hosts by every name we know them under: LiteLLM's provider names, which Sentry's
# LiteLLM integration also reports, and what other SDKs report in `gen_ai.provider.name`.
# LiteLLM tracks these hosts' own retirements, so a call through one only matches the
# host's rows: when it has none for a model, it still serves it, whatever its maker did.
HOSTS = {
    # Azure: LiteLLM, and the OpenTelemetry convention.
    "azure": "azure",
    "azure_ai": "azure",
    "azure.ai.openai": "azure",
    "azure.ai.inference": "azure",
    # Bedrock: LiteLLM, and Sentry's boto3 and AWS SDK integrations.
    "bedrock": "bedrock",
    "bedrock_converse": "bedrock",
    "bedrock_mantle": "bedrock",
    "aws.bedrock": "bedrock",
    # Vertex: LiteLLM, and the OpenTelemetry convention.
    "vertex_ai": "vertex",
    "gcp.vertex_ai": "vertex",
    # LiteLLM, and Sentry's JS Together and Groq integrations.
    "together_ai": "together",
    "fireworks_ai": "fireworks",
    "groq": "groq",
    # LiteLLM's names for Anthropic's models on Bedrock and Vertex.
    "bedrock_claude_platform": "bedrock",
    "anthropic_google_cloud": "vertex",
}
_KNOWN_HOSTS = frozenset(HOSTS.values())

# LiteLLM providers that are a maker's own API. Their rows are the maker's schedule, and
# match calls through any provider but a known host. Every other provider is a host, under
# its LiteLLM name when `HOSTS` doesn't map it, like "dashscope" or "github_copilot".
_MAKERS = frozenset(
    {
        "openai",
        "text-completion-openai",
        "anthropic",
        "gemini",
        "xai",
        "deepseek",
        "moonshot",
        "meta",
        # Mistral's own API, Codestral included. Sentry's JS Mistral integration reports
        # "mistralai", which falls back to these rows like any provider but a known host.
        "mistral",
        "codestral",
        "text-completion-codestral",
        "cohere",
    }
)

# Leading path segments of LiteLLM's model keys that aren't part of the model ID:
# deployment regions and types, like `azure/eu/gpt-4o`,
# `bedrock/us-east-1/meta.llama3-70b-instruct-v1:0` or
# `bedrock/claude_platform/claude-opus-4-5`, and image settings, like
# `azure/high/1024-x-1024/gpt-image-1`. These share the model's shutdown date. Government
# clouds, like `azure/us-gov/`, don't, so they stay in the ID and match no other calls.
_SETTING_SEGMENT_RE = re.compile(
    r"^(?:eu|us|apac|global|global-standard|[a-z]{2}-[a-z]+-\d|invoke|converse|claude_platform"
    r"|low|medium|high|hd|standard|\d+-x-\d+|\d+-steps)$"
)


@dataclass(frozen=True)
class Deprecation:
    model_id: str
    # The provider's display name, like "Azure OpenAI".
    provider: str
    # The platform retiring the model when it hosts another maker's model, like "azure".
    # None when the model's maker retires it.
    host: str | None
    # The date the provider stops serving the model.
    shutdown: date
    replacement: str | None
    # The provider's deprecation notice.
    url: str | None


# Deprecations by (host, model ID). A maker's are under a host of None.
Deprecations = dict[tuple[str | None, str], Deprecation]


def refresh_deprecations(today: date) -> int:
    """
    Fetch LiteLLM's list and cache its entries that shut down within the horizon. Returns
    how many deprecations the whole list has. None means it broke, which keeps the last
    good copy, as does a failure, which raises.
    """
    response = safe_urlopen(LITELLM_URL)
    response.raise_for_status()
    data = response.json()
    count = len(parse_deprecations(data))
    if count:
        upcoming = [entry for entry in data if _entry_within_horizon(entry, today)]
        cache.set(CACHE_KEY, upcoming, CACHE_TTL)
    return count


def get_deprecations(today: date) -> Deprecations | None:
    """
    The cached deprecations that shut down within the horizon. The cached copy can be a
    few days old when fetches fail, so the horizon applies again. None when there's no
    cached copy, as opposed to none within the horizon.
    """
    data = cache.get(CACHE_KEY)
    if data is None:
        return None
    return {
        key: deprecation
        for key, deprecation in parse_deprecations(data).items()
        if _within_horizon(deprecation.shutdown, today)
    }


def _within_horizon(shutdown: date, today: date) -> bool:
    return today < shutdown <= today + DETECTION_HORIZON


def _entry_within_horizon(entry: Any, today: date) -> bool:
    try:
        return _within_horizon(date.fromisoformat(entry["d"][:10]), today)
    except (KeyError, TypeError, ValueError):
        return False


def parse_deprecations(data: Any) -> Deprecations:
    """
    Turn LiteLLM's list into a lookup. Each entry is one model at one provider, with the
    keys LiteLLM routes it by. Duplicate rows keep the earliest shutdown.
    """
    if not isinstance(data, list):
        raise ValueError("Invalid LiteLLM deprecations: expected a list of entries")

    # LiteLLM's routing prefixes are its provider names, like `azure_ai` or `vertex_ai`. A
    # provider can route under another's prefix, like `bedrock_claude_platform` under
    # `bedrock/`, so the names we know count even when the list has no entry for them.
    providers = (
        {
            entry["p"]
            for entry in data
            if isinstance(entry, dict) and isinstance(entry.get("p"), str)
        }
        | HOSTS.keys()
        | _MAKERS
    )
    deprecations: Deprecations = {}
    for entry in data:
        try:
            parsed = _parse_entry(entry, providers)
        except (AttributeError, KeyError, TypeError, ValueError):
            continue
        for deprecation in parsed:
            key = (deprecation.host, deprecation.model_id)
            existing = deprecations.get(key)
            if existing is None or deprecation.shutdown < existing.shutdown:
                deprecations[key] = deprecation
    return deprecations


def _parse_entry(entry: Any, providers: Collection[str]) -> list[Deprecation]:
    provider: str = entry["p"]
    keys = entry["ids"]
    if not isinstance(provider, str) or not isinstance(keys, list):
        return []
    shutdown = date.fromisoformat(entry["d"][:10])
    name = entry.get("pn")
    replacement = _model_id(entry["r"], providers) if entry.get("r") else None
    url = entry.get("ref")

    return [
        Deprecation(
            model_id=model_id,
            provider=name if isinstance(name, str) and name else provider,
            host=None if provider in _MAKERS else HOSTS.get(provider, provider),
            shutdown=shutdown,
            replacement=replacement
            if replacement and VALID_MODEL_ID_RE.match(replacement)
            else None,
            url=url if isinstance(url, str) and url.startswith("https://") else None,
        )
        for model_id in {_model_id(key, providers) for key in keys}
        if VALID_MODEL_ID_RE.match(model_id) and not _is_alias(model_id)
    ]


def _is_alias(model_id: str) -> bool:
    """
    Aliases like `codestral-latest` usually move to a newer model rather than shut down, so
    their callers have nothing to migrate.
    """
    return model_id.endswith("latest")


def _model_id(key: str, providers: Collection[str]) -> str:
    """
    The model ID in a LiteLLM key, as the provider's API names it: without LiteLLM's
    routing prefix (`azure/`, `vertex_ai/`), regions, or image settings.
    """
    segments = key.split("/")
    if len(segments) > 1 and segments[0] in providers:
        segments = segments[1:]
    while len(segments) > 1 and _SETTING_SEGMENT_RE.match(segments[0]):
        segments = segments[1:]
    return "/".join(segments).strip().lower()


def find_deprecation(
    model: str, deprecations: Deprecations, provider: str | None = None
) -> Deprecation | None:
    """
    Match a model name from a span against the deprecations.

    Matching is deliberately strict. Deprecations often name one dated snapshot, like
    `gpt-4-0613`, so stripping dates, as the cost lookup does, would flag every caller of
    `gpt-4`. The only loosening is a routing prefix, as in `openai/gpt-4-0613`.

    The span names its host in `provider` (its `gen_ai.provider.name`) or in a routing
    prefix like LiteLLM's `azure/gpt-4o`. A call through a host in `HOSTS` only matches
    that host's rows. Any other provider's rows match calls under its own name, and
    otherwise its calls get the maker's deprecation. The SDKs' OpenAI and Anthropic
    integrations report "openai" and "anthropic" even through Azure, Bedrock or Vertex
    clients, so those calls get the maker's deprecation.
    """
    candidate = model.strip().lower()
    if not candidate:
        return None
    # The full name, without a routing prefix like `together_ai/` in
    # `together_ai/openai/gpt-image-1.5`, and the last segment.
    route, _, unrouted = candidate.partition("/")
    model_ids = tuple(
        dict.fromkeys(filter(None, (candidate, unrouted, candidate.rpartition("/")[2])))
    )
    provider = (provider or "").strip().lower()
    host = HOSTS.get(provider) or (HOSTS.get(route) if unrouted else None) or provider or None

    if host in _KNOWN_HOSTS:
        hosts: tuple[str | None, ...] = (host,)
    elif host:
        hosts = (host, None)
    else:
        hosts = (None,)
    for candidate_host in hosts:
        for model_id in model_ids:
            if deprecation := deprecations.get((candidate_host, model_id)):
                return deprecation
    return None


@dataclass
class DeprecatedModelUsage:
    """A deprecated model seen in a project's spans."""

    project: Project
    deprecation: Deprecation
    # The model names as the spans reported them, which can differ from LiteLLM's ID.
    reported_models: set[str] = field(default_factory=set)
    span_count: int = 0
    trace_id: str | None = None


def query_reported_models(
    organization: Organization, projects: list[Project], now: datetime
) -> list[dict[str, Any]]:
    """
    Span counts in the lookback window, grouped by project, requested model and provider.
    `group_usages` needs the provider to match a host's retirements.
    """
    result = Spans.run_table_query(
        params=SnubaParams(
            start=now - LOOKBACK,
            end=now,
            projects=projects,
            organization=organization,
        ),
        query_string="has:gen_ai.request.model",
        selected_columns=[
            "project.id",
            "gen_ai.request.model",
            "gen_ai.provider.name",
            "count()",
            "any(trace)",
        ],
        orderby=["-count()"],
        offset=0,
        limit=MAX_REPORTED_MODEL_ROWS,
        referrer=Referrer.AI_MONITORING_DEPRECATED_MODELS.value,
        config=SearchResolverConfig(),
        sampling_mode="NORMAL",
    )
    return result["data"]


def group_usages(
    rows: Iterable[Mapping[str, Any]],
    projects_by_id: Mapping[int, Project],
    deprecations: Deprecations,
) -> list[DeprecatedModelUsage]:
    """
    Turn rows grouped by project, reported model and provider into one usage per project
    and deprecated model. Several reported names, like `gpt-4-0613` and
    `openai/gpt-4-0613`, can match the same deprecated model. When calls of one model
    match both its maker's and a host's deprecation, the issue shows the earlier shutdown.
    """
    usages: dict[tuple[int, str], DeprecatedModelUsage] = {}
    for row in rows:
        reported_model = row.get("gen_ai.request.model")
        project = projects_by_id.get(int(row.get("project.id") or 0))
        if not isinstance(reported_model, str) or project is None:
            continue
        provider = row.get("gen_ai.provider.name")
        deprecation = find_deprecation(
            reported_model, deprecations, provider if isinstance(provider, str) else None
        )
        if deprecation is None:
            continue

        usage = usages.setdefault(
            (project.id, deprecation.model_id), DeprecatedModelUsage(project, deprecation)
        )
        if deprecation.shutdown < usage.deprecation.shutdown:
            usage.deprecation = deprecation
        usage.reported_models.add(reported_model)
        usage.span_count += int(row.get("count()") or 0)
        usage.trace_id = usage.trace_id or row.get("any(trace)") or None

    return list(usages.values())


def build_fingerprint(model_id: str) -> list[str]:
    return [f"deprecated-ai-model:{model_id}"]


def get_severity(deprecation: Deprecation, today: date) -> tuple[PriorityLevel, str]:
    """
    The issue's priority and event level, by time left until the shutdown:

    - more than 30 days: low, warning
    - 30 days or less: medium, error
    - 7 days or less: high, fatal

    Only deprecations within `DETECTION_HORIZON` get this far.

    The occurrence of each daily run sets the issue's priority, so it escalates as the
    shutdown nears, unless someone has set the priority by hand.
    """
    left = deprecation.shutdown - today
    if left <= SHUTDOWN_IMMINENT:
        return PriorityLevel.HIGH, "fatal"
    if left <= SHUTDOWN_SOON:
        return PriorityLevel.MEDIUM, "error"
    return PriorityLevel.LOW, "warning"


def build_title_and_subtitle(deprecation: Deprecation, today: date) -> tuple[str, str]:
    shutdown = deprecation.shutdown.isoformat()
    days = (deprecation.shutdown - today).days
    title = f"Agent calls {deprecation.model_id}, which shuts down on {shutdown}"
    subtitle = f"It shuts down on {shutdown}, in {days} day{'' if days == 1 else 's'}."
    if deprecation.replacement:
        subtitle += f" Recommended replacement: {deprecation.replacement}."
    return title, subtitle


def build_evidence_display(usage: DeprecatedModelUsage) -> list[IssueEvidence]:
    deprecation = usage.deprecation
    evidence = [
        IssueEvidence(name="Model", value=deprecation.model_id, important=True),
        IssueEvidence(name="Provider", value=deprecation.provider, important=False),
        IssueEvidence(
            name="Shutdown date", value=deprecation.shutdown.isoformat(), important=False
        ),
        IssueEvidence(
            name=f"Spans in the last {LOOKBACK.days} days",
            value=str(usage.span_count),
            important=False,
        ),
    ]
    if deprecation.replacement:
        evidence.append(
            IssueEvidence(
                name="Recommended replacement", value=deprecation.replacement, important=False
            )
        )
    if deprecation.url:
        evidence.append(
            IssueEvidence(name="Deprecation notice", value=deprecation.url, important=False)
        )
    return evidence


def send_deprecated_model_occurrence(usage: DeprecatedModelUsage, now: datetime) -> None:
    deprecation = usage.deprecation
    today = now.date()
    reported_models = sorted(usage.reported_models)
    priority, level = get_severity(deprecation, today)
    title, subtitle = build_title_and_subtitle(deprecation, today)

    event_id = uuid4().hex
    event_data: dict[str, Any] = {
        "event_id": event_id,
        "project_id": usage.project.id,
        # The event schema requires a platform, and projects can have none.
        "platform": usage.project.platform or "other",
        "timestamp": now.isoformat(),
        "received": now.isoformat(),
        "level": level,
        "tags": {"gen_ai.request.model": reported_models[0]},
    }
    if usage.trace_id:
        event_data["contexts"] = {"trace": {"trace_id": usage.trace_id, "type": "trace"}}

    occurrence = IssueOccurrence(
        id=uuid4().hex,
        event_id=event_id,
        project_id=usage.project.id,
        fingerprint=build_fingerprint(deprecation.model_id),
        issue_title=title,
        subtitle=subtitle,
        resource_id=None,
        evidence_data={
            "model_id": deprecation.model_id,
            "reported_models": reported_models,
            "provider": deprecation.provider,
            "shutdown_date": deprecation.shutdown.isoformat(),
            "replacement": deprecation.replacement,
            "url": deprecation.url,
            "span_count": usage.span_count,
        },
        evidence_display=build_evidence_display(usage),
        type=DeprecatedAIModelGroupType,
        detection_time=now,
        culprit=deprecation.model_id,
        level=level,
        priority=priority,
    )
    produce_occurrence_to_kafka(
        payload_type=PayloadType.OCCURRENCE, occurrence=occurrence, event_data=event_data
    )
