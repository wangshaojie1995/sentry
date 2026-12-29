from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any
from uuid import uuid4

from sentry.ai_monitoring.grouptype import DeprecatedAIModelGroupType
from sentry.ai_monitoring.model_deprecations import (
    Deprecation,
    Deprecations,
    find_host,
    parse_model_id,
)
from sentry.issues.ingest import hash_fingerprint
from sentry.issues.issue_occurrence import IssueEvidence, IssueOccurrence
from sentry.issues.producer import PayloadType, produce_occurrence_to_kafka
from sentry.models.group import GroupStatus
from sentry.models.grouphash import GroupHash
from sentry.models.project import Project
from sentry.search.eap.types import SearchResolverConfig
from sentry.search.events.types import SnubaParams
from sentry.snuba.referrer import Referrer
from sentry.snuba.spans_rpc import Spans
from sentry.types.group import PriorityLevel

# How far back detection looks for spans.
LOOKBACK = timedelta(days=1)
# Rows of (project, reported model, provider) per organization. Organizations rarely use
# more than a few dozen models, so hitting this means the results are incomplete.
MAX_MODEL_CALL_ROWS = 1000

# Severity tiers by time left until the shutdown.
SHUTDOWN_SOON = timedelta(days=30)
SHUTDOWN_IMMINENT = timedelta(days=7)

PROVIDER_ALIASES = {
    "google_genai": "gemini",
}


def find_deprecation(
    model: str, provider: str | None, deprecations: Deprecations
) -> Deprecation | None:
    model_id = parse_model_id(model)
    provider = (provider or "").strip().lower()
    if not model_id or not provider:
        return None
    provider = PROVIDER_ALIASES.get(provider, provider)

    if host := find_host(provider):
        return deprecations.get((host, model_id))

    for (platform, deprecated_model_id), deprecation in deprecations.items():
        if deprecated_model_id == model_id and platform in provider:
            return deprecation
    return None


@dataclass
class DeprecatedModelUsage:
    project: Project
    deprecation: Deprecation
    # The model name as the spans reported it, which can differ from LiteLLM's ID.
    reported_model: str
    span_count: int
    trace_id: str | None


def find_ai_model_calls(
    projects: list[Project], start: datetime, end: datetime
) -> list[dict[str, Any]]:
    result = Spans.run_table_query(
        params=SnubaParams(start=start, end=end, projects=projects),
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
        limit=MAX_MODEL_CALL_ROWS,
        referrer=Referrer.AI_MONITORING_MODEL_DEPRECATION_DETECTION.value,
        config=SearchResolverConfig(),
        sampling_mode="NORMAL",
    )
    return result["data"]


def find_deprecated_model_usages(
    rows: Iterable[Mapping[str, Any]], projects: list[Project], deprecations: Deprecations
) -> list[DeprecatedModelUsage]:
    projects_by_id = {project.id: project for project in projects}
    usages = []
    for row in rows:
        model = row["gen_ai.request.model"]
        deprecation = find_deprecation(model, row["gen_ai.provider.name"], deprecations)
        if deprecation is None:
            continue
        usages.append(
            DeprecatedModelUsage(
                project=projects_by_id[row["project.id"]],
                deprecation=deprecation,
                reported_model=model,
                span_count=int(row["count()"]),
                trace_id=row["any(trace)"] or None,
            )
        )
    return usages


def build_fingerprint(deprecation: Deprecation) -> list[str]:
    return [f"deprecated-ai-model:{deprecation.platform}:{deprecation.model_id}"]


def find_recent_resolutions(
    usages: list[DeprecatedModelUsage], since: datetime
) -> dict[tuple[int, str], datetime | None]:
    hashes = {hash_fingerprint(build_fingerprint(usage.deprecation))[0] for usage in usages}
    rows = GroupHash.objects.filter(
        project_id__in={usage.project.id for usage in usages},
        hash__in=hashes,
        group__status=GroupStatus.RESOLVED,
        group__resolved_at__gt=since,
    ).values_list("project_id", "hash", "group__resolved_at")
    return {(project_id, hash): resolved_at for project_id, hash, resolved_at in rows}


def drop_calls_before_resolution(
    usages: list[DeprecatedModelUsage], deprecations: Deprecations, now: datetime
) -> list[DeprecatedModelUsage]:
    resolutions = find_recent_resolutions(usages, now - LOOKBACK)
    if not resolutions:
        return usages

    kept = []
    # Several usages can share an issue, like a model reported under two provider names, so
    # each resolved issue's calls since the resolve are added once.
    replaced: set[tuple[int, str]] = set()
    for usage in usages:
        key = _resolution_key(usage)
        resolved_at = resolutions.get(key)
        if resolved_at is None:
            kept.append(usage)
            continue
        if key in replaced:
            continue
        replaced.add(key)
        rows = find_ai_model_calls([usage.project], resolved_at, now)
        later_usages = find_deprecated_model_usages(rows, [usage.project], deprecations)
        kept.extend(later for later in later_usages if _resolution_key(later) == key)
    return kept


def _resolution_key(usage: DeprecatedModelUsage) -> tuple[int, str]:
    return (usage.project.id, hash_fingerprint(build_fingerprint(usage.deprecation))[0])


def get_severity(deprecation: Deprecation, today: date) -> tuple[PriorityLevel, str]:
    left = deprecation.shutdown - today
    if left <= SHUTDOWN_IMMINENT:
        return PriorityLevel.HIGH, "fatal"
    if left <= SHUTDOWN_SOON:
        return PriorityLevel.MEDIUM, "error"
    return PriorityLevel.LOW, "warning"


def build_title_and_subtitle(deprecation: Deprecation, today: date) -> tuple[str, str]:
    shutdown = deprecation.shutdown.isoformat()
    days = (deprecation.shutdown - today).days
    title = (
        f"Agent calls {deprecation.model_id} through {deprecation.provider}, "
        f"which shuts down on {shutdown}"
    )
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
            name="Spans in the last 24 hours",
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
    priority, level = get_severity(deprecation, today)
    title, subtitle = build_title_and_subtitle(deprecation, today)

    event_id = uuid4().hex
    event_data: dict[str, Any] = {
        "event_id": event_id,
        "project_id": usage.project.id,
        "platform": usage.project.platform or "other",
        "timestamp": now.isoformat(),
        "received": now.isoformat(),
        "level": level,
        "tags": {"gen_ai.request.model": usage.reported_model},
    }
    if usage.trace_id:
        event_data["contexts"] = {"trace": {"trace_id": usage.trace_id, "type": "trace"}}

    occurrence = IssueOccurrence(
        id=uuid4().hex,
        event_id=event_id,
        project_id=usage.project.id,
        fingerprint=build_fingerprint(deprecation),
        issue_title=title,
        subtitle=subtitle,
        resource_id=None,
        evidence_data={
            "model_id": deprecation.model_id,
            "reported_model": usage.reported_model,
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
