from dataclasses import replace
from datetime import date

import pytest
import responses

from sentry.ai_monitoring.deprecated_models import (
    CACHE_KEY,
    CACHE_TTL,
    LITELLM_URL,
    DeprecatedModelUsage,
    Deprecation,
    Deprecations,
    build_evidence_display,
    build_title_and_subtitle,
    find_deprecation,
    get_deprecations,
    get_severity,
    group_usages,
    parse_deprecations,
    refresh_deprecations,
)
from sentry.testutils.cases import TestCase
from sentry.types.group import PriorityLevel
from sentry.utils.cache import cache


def _deprecation(
    model_id: str, shutdown: str = "2024-06-01", host: str | None = None
) -> Deprecation:
    return Deprecation(
        model_id=model_id,
        provider="OpenAI",
        host=host,
        shutdown=date.fromisoformat(shutdown),
        replacement="gpt-4o",
        url="https://example.com/deprecations",
    )


def _entry(provider: str, ids: object, **fields: object) -> dict[str, object]:
    return {"p": provider, "d": "2024-06-01", "ids": ids, **fields}


def test_parse_deprecations_keeps_valid_rows() -> None:
    data = [
        _entry(
            "openai",
            ["GPT-4-0613"],
            pn="OpenAI",
            r="gpt-4o",
            ref="https://example.com/deprecations",
            n="GPT-4",
            observed="2024-01-02",
        )
    ]

    assert parse_deprecations(data) == {(None, "gpt-4-0613"): _deprecation("gpt-4-0613")}


def test_parse_deprecations_drops_invalid_entries() -> None:
    data = [
        _entry("openai", ["gpt-4-0613"], d=None),
        _entry("openai", ["gpt-4-0613"], d="soon"),
        _entry("openai", ["not a model id"]),
        _entry("openai", "gpt-4-0613"),
        _entry("openai", [123]),
        {"d": "2024-06-01", "ids": ["gpt-4-0613"]},
        "not a dict",
    ]

    assert parse_deprecations(data) == {}


def test_parse_deprecations_drops_unsafe_urls_and_bad_replacements() -> None:
    data = [_entry("openai", ["gpt-4-0613"], ref="javascript:alert(1)", r="not a model")]

    deprecation = parse_deprecations(data)[(None, "gpt-4-0613")]

    assert deprecation.url is None
    assert deprecation.replacement is None


def test_parse_deprecations_keeps_hosts_apart_from_the_maker() -> None:
    data = [
        _entry("openai", ["gpt-4o"], d="2024-09-01"),
        _entry("openai", ["gpt-4o-2024-05-13"], d="2024-06-01"),
        _entry("azure", ["azure/gpt-4o", "azure/eu/gpt-4o"], d="2024-03-01", pn="Azure OpenAI"),
        _entry("bedrock_mantle", ["bedrock_mantle/deepseek.v3.1"]),
        _entry("dashscope", ["dashscope/deepseek-v4-flash"]),
    ]

    deprecations = parse_deprecations(data)

    assert sorted(deprecations, key=str) == [
        ("azure", "gpt-4o"),
        ("bedrock", "deepseek.v3.1"),
        ("dashscope", "deepseek-v4-flash"),
        (None, "gpt-4o"),
        (None, "gpt-4o-2024-05-13"),
    ]
    # Azure's earlier date doesn't replace OpenAI's.
    assert deprecations[(None, "gpt-4o")].shutdown == date(2024, 9, 1)
    assert deprecations[("azure", "gpt-4o")].provider == "Azure OpenAI"
    # Without a display name, the provider's LiteLLM name.
    assert deprecations[("dashscope", "deepseek-v4-flash")].provider == "dashscope"


def test_parse_deprecations_skips_latest_aliases() -> None:
    data = [
        _entry(
            "mistral",
            ["mistral/mistral-medium-2604", "mistral/mistral-medium-latest"],
            # A replacement can still be an alias.
            r="mistral/mistral-medium-latest",
        ),
        _entry("codestral", ["codestral/codestral-latest"]),
        _entry("azure", ["azure/gpt-chat-latest", "azure/us/gpt-chat-latest"]),
    ]

    deprecations = parse_deprecations(data)

    assert list(deprecations) == [(None, "mistral-medium-2604")]
    assert deprecations[(None, "mistral-medium-2604")].replacement == "mistral-medium-latest"


def test_parse_deprecations_maps_anthropic_platforms_to_their_hosts() -> None:
    data = [
        # LiteLLM keys Bedrock's Claude Platform under `bedrock/`, with a deployment type.
        _entry("bedrock_claude_platform", ["bedrock/claude_platform/claude-3-opus"]),
        _entry("anthropic_google_cloud", ["anthropic_google_cloud/claude-3-opus"]),
    ]

    assert sorted(parse_deprecations(data), key=str) == [
        ("bedrock", "claude-3-opus"),
        ("vertex", "claude-3-opus"),
    ]


def test_parse_deprecations_treats_mistral_and_cohere_as_makers() -> None:
    data = [
        _entry("mistral", ["mistral/codestral-2508"]),
        _entry("codestral", ["codestral/codestral-2501"]),
        _entry("text-completion-codestral", ["text-completion-codestral/codestral-2405"]),
        _entry("cohere", ["cohere/command-r-03-2024"]),
    ]

    assert sorted(parse_deprecations(data), key=str) == [
        (None, "codestral-2405"),
        (None, "codestral-2501"),
        (None, "codestral-2508"),
        (None, "command-r-03-2024"),
    ]


def test_parse_deprecations_keeps_the_earliest_shutdown() -> None:
    data = [
        _entry("openai", ["gpt-4o"], d="2024-09-01"),
        _entry("openai", ["gpt-4o"], d="2024-06-01"),
    ]

    assert parse_deprecations(data)[(None, "gpt-4o")].shutdown == date(2024, 6, 1)


def test_parse_deprecations_strips_routing_regions_and_settings() -> None:
    data = [
        _entry(
            "azure",
            [
                "azure/us/gpt-6-luna",
                "azure/high/1024-x-1024/gpt-image-1",
                # Government clouds have their own dates, so they stay apart.
                "azure/us-gov/gpt-4o",
            ],
            r="azure_ai/gpt-6.1-terra",
        ),
        _entry("azure_ai", []),
        _entry("openai", ["low/1024-x-1024/gpt-image-1-mini"]),
        _entry("bedrock", ["bedrock/us-east-1/meta.llama3-70b-instruct-v1:0"]),
        _entry("fireworks_ai", ["fireworks_ai/accounts/fireworks/models/glm-5p2"]),
        _entry("together_ai", ["together_ai/openai/gpt-image-1.5"]),
        _entry("vertex_ai", ["vertex_ai/claude-3-5-haiku@20241022"]),
    ]

    deprecations = parse_deprecations(data)

    assert sorted(deprecations, key=str) == [
        ("azure", "gpt-6-luna"),
        ("azure", "gpt-image-1"),
        ("azure", "us-gov/gpt-4o"),
        ("bedrock", "meta.llama3-70b-instruct-v1:0"),
        ("fireworks", "accounts/fireworks/models/glm-5p2"),
        ("together", "openai/gpt-image-1.5"),
        ("vertex", "claude-3-5-haiku@20241022"),
        (None, "gpt-image-1-mini"),
    ]
    assert deprecations[("azure", "gpt-6-luna")].replacement == "gpt-6.1-terra"


def test_parse_deprecations_rejects_non_list() -> None:
    with pytest.raises(ValueError):
        parse_deprecations({"data": []})


def test_find_deprecation_matches_exact_id() -> None:
    deprecations: Deprecations = {(None, "gpt-4-0613"): _deprecation("gpt-4-0613")}

    assert find_deprecation("GPT-4-0613 ", deprecations) == _deprecation("gpt-4-0613")


def test_find_deprecation_strips_routing_prefix() -> None:
    deprecations: Deprecations = {(None, "gpt-4-0613"): _deprecation("gpt-4-0613")}

    assert find_deprecation("openai/gpt-4-0613", deprecations) == _deprecation("gpt-4-0613")


def test_find_deprecation_matches_a_host_only_for_its_calls() -> None:
    azure = _deprecation("gpt-5.2", host="azure")
    deprecations: Deprecations = {("azure", "gpt-5.2"): azure}

    # The OpenAI SDK, or a span without a provider, means OpenAI's API as far as we know.
    assert find_deprecation("gpt-5.2", deprecations) is None
    assert find_deprecation("gpt-5.2", deprecations, "openai") is None
    # The span's provider or a routing prefix names Azure.
    assert find_deprecation("gpt-5.2", deprecations, "azure.ai.openai") == azure
    assert find_deprecation("gpt-5.2", deprecations, "azure_ai") == azure
    assert find_deprecation("azure/gpt-5.2", deprecations) == azure


def test_find_deprecation_matches_a_provider_by_its_own_name() -> None:
    # Hosts that `HOSTS` doesn't map are stored and reported under LiteLLM's name.
    dashscope = _deprecation("deepseek-v4-flash", host="dashscope")
    deprecations: Deprecations = {("dashscope", "deepseek-v4-flash"): dashscope}

    assert find_deprecation("deepseek-v4-flash", deprecations, "dashscope") == dashscope
    assert find_deprecation("deepseek-v4-flash", deprecations, "deepseek") is None


def test_find_deprecation_matches_anthropic_platform_calls_to_their_hosts() -> None:
    # Sentry's LiteLLM integration reports LiteLLM's provider names.
    bedrock = _deprecation("claude-3-opus", host="bedrock")
    vertex = _deprecation("claude-3-opus", host="vertex")
    deprecations: Deprecations = {
        ("bedrock", "claude-3-opus"): bedrock,
        ("vertex", "claude-3-opus"): vertex,
    }

    assert find_deprecation("claude-3-opus", deprecations, "bedrock_claude_platform") == bedrock
    assert find_deprecation("claude-3-opus", deprecations, "anthropic_google_cloud") == vertex
    assert find_deprecation("anthropic_google_cloud/claude-3-opus", deprecations) == vertex


def test_find_deprecation_reads_the_host_from_a_multi_segment_prefix() -> None:
    # LiteLLM model names can carry a deployment region or type after the host.
    maker = _deprecation("claude-opus-4-5", shutdown="2027-01-22")
    bedrock = _deprecation("claude-opus-4-5", shutdown="2026-06-01", host="bedrock")
    azure = _deprecation("gpt-4o", host="azure")
    together = _deprecation("openai/gpt-image-1.5", host="together")
    deprecations: Deprecations = {
        (None, "claude-opus-4-5"): maker,
        ("bedrock", "claude-opus-4-5"): bedrock,
        ("azure", "gpt-4o"): azure,
        ("together", "openai/gpt-image-1.5"): together,
    }

    assert find_deprecation("bedrock/claude_platform/claude-opus-4-5", deprecations) == bedrock
    assert find_deprecation("azure/eu/gpt-4o", deprecations) == azure
    assert find_deprecation("together_ai/openai/gpt-image-1.5", deprecations) == together


def test_find_deprecation_matches_mistral_as_a_maker() -> None:
    mistral = _deprecation("codestral-2508")
    deprecations: Deprecations = {(None, "codestral-2508"): mistral}

    # Sentry's Python and JS integrations name Mistral differently.
    assert find_deprecation("codestral-2508", deprecations, "mistral") == mistral
    assert find_deprecation("codestral-2508", deprecations, "mistralai") == mistral
    # Azure serves Mistral's models on its own schedule.
    assert find_deprecation("codestral-2508", deprecations, "azure_ai") is None


def test_find_deprecation_prefers_the_host_for_its_calls() -> None:
    maker = _deprecation("gpt-4o", shutdown="2025-01-01")
    azure = _deprecation("gpt-4o", shutdown="2025-06-01", host="azure")
    deprecations: Deprecations = {(None, "gpt-4o"): maker, ("azure", "gpt-4o"): azure}

    assert find_deprecation("gpt-4o", deprecations, "openai") == maker
    assert find_deprecation("gpt-4o", deprecations, "azure.ai.openai") == azure
    assert find_deprecation("azure/gpt-4o", deprecations) == azure


def test_find_deprecation_falls_back_to_the_maker_for_other_providers() -> None:
    maker = _deprecation("gpt-4o")
    deprecations: Deprecations = {(None, "gpt-4o"): maker}

    assert find_deprecation("gpt-4o", deprecations, "openrouter") == maker
    assert find_deprecation("openrouter/openai/gpt-4o", deprecations) == maker


def test_find_deprecation_trusts_known_hosts_to_list_their_retirements() -> None:
    # The makers retired these, but the hosts have no row for them, so they still serve
    # them.
    deprecations: Deprecations = {
        (None, "gpt-4-0613"): _deprecation("gpt-4-0613"),
        (None, "claude-3-opus-20240229"): _deprecation("claude-3-opus-20240229"),
    }

    assert find_deprecation("gpt-4-0613", deprecations, "azure.ai.openai") is None
    assert find_deprecation("azure/gpt-4-0613", deprecations) is None
    assert find_deprecation("claude-3-opus-20240229", deprecations, "aws.bedrock") is None
    assert find_deprecation("claude-3-opus-20240229", deprecations, "gcp.vertex_ai") is None


def test_find_deprecation_does_not_match_other_snapshots() -> None:
    deprecations: Deprecations = {(None, "gpt-4-0613"): _deprecation("gpt-4-0613")}

    assert find_deprecation("gpt-4", deprecations) is None
    assert find_deprecation("gpt-4-0613-preview", deprecations) is None
    assert find_deprecation("", deprecations) is None


def test_get_severity_tiers() -> None:
    today = date(2024, 5, 1)

    def severity(shutdown: str) -> tuple[PriorityLevel, str]:
        return get_severity(_deprecation("a", shutdown=shutdown), today)

    assert severity("2024-07-30") == (PriorityLevel.LOW, "warning")  # 90 days
    assert severity("2024-06-01") == (PriorityLevel.LOW, "warning")  # 31 days
    assert severity("2024-05-31") == (PriorityLevel.MEDIUM, "error")  # 30 days
    assert severity("2024-05-09") == (PriorityLevel.MEDIUM, "error")  # 8 days
    assert severity("2024-05-08") == (PriorityLevel.HIGH, "fatal")  # 7 days
    assert severity("2024-05-02") == (PriorityLevel.HIGH, "fatal")  # 1 day


def test_title_and_subtitle_follow_the_shutdown() -> None:
    today = date(2024, 5, 1)

    near = _deprecation("gpt-4-0613", shutdown="2024-05-21")
    tomorrow = replace(near, shutdown=date(2024, 5, 2), replacement=None)

    assert build_title_and_subtitle(near, today) == (
        "Agent calls gpt-4-0613, which shuts down on 2024-05-21",
        "It shuts down on 2024-05-21, in 20 days. Recommended replacement: gpt-4o.",
    )
    assert build_title_and_subtitle(tomorrow, today)[1] == "It shuts down on 2024-05-02, in 1 day."


def test_evidence_display() -> None:
    usage = DeprecatedModelUsage(
        project=None,  # type: ignore[arg-type]
        deprecation=replace(_deprecation("gpt-4-32k"), replacement="gpt-5"),
        reported_models={"gpt-4-32k"},
        span_count=8,
    )

    evidence = {e.name: e.value for e in build_evidence_display(usage)}

    assert evidence == {
        "Model": "gpt-4-32k",
        "Provider": "OpenAI",
        "Shutdown date": "2024-06-01",
        "Spans in the last 7 days": "8",
        "Recommended replacement": "gpt-5",
        "Deprecation notice": "https://example.com/deprecations",
    }


class GetDeprecationsTest(TestCase):
    today = date(2024, 5, 1)

    def test_none_without_list(self) -> None:
        assert get_deprecations(self.today) is None

    def test_empty_when_nothing_shuts_down_within_the_horizon(self) -> None:
        cache.set(CACHE_KEY, [], CACHE_TTL)

        assert get_deprecations(self.today) == {}

    def test_keeps_only_shutdowns_within_the_horizon(self) -> None:
        # A cached copy can be days old, so entries can pass their date while cached.
        cache.set(
            CACHE_KEY,
            [
                _entry("openai", ["shut-down"], d="2024-04-30"),
                _entry("openai", ["shuts-down-today"], d="2024-05-01"),
                _entry("openai", ["tomorrow"], d="2024-05-02"),
                _entry("openai", ["in-90-days"], d="2024-07-30"),
                _entry("openai", ["in-91-days"], d="2024-07-31"),
            ],
            CACHE_TTL,
        )

        assert sorted(get_deprecations(self.today) or {}, key=str) == [
            (None, "in-90-days"),
            (None, "tomorrow"),
        ]

    @responses.activate
    def test_refresh_caches_only_shutdowns_within_the_horizon(self) -> None:
        responses.add(
            responses.GET,
            LITELLM_URL,
            json=[
                _entry("openai", ["shut-down"], d="2024-04-30"),
                _entry("openai", ["tomorrow"], d="2024-05-02"),
                _entry("openai", ["in-91-days"], d="2024-07-31"),
            ],
        )

        # The count is the whole list's, which tells whether the fetch worked.
        assert refresh_deprecations(self.today) == 3
        assert cache.get(CACHE_KEY) == [_entry("openai", ["tomorrow"], d="2024-05-02")]

    @responses.activate
    def test_refresh_keeps_the_last_good_copy_when_the_list_is_broken(self) -> None:
        cache.set(CACHE_KEY, [_entry("openai", ["tomorrow"], d="2024-05-02")], CACHE_TTL)
        responses.add(responses.GET, LITELLM_URL, json=[{"not": "an entry"}])

        assert refresh_deprecations(self.today) == 0
        assert cache.get(CACHE_KEY) == [_entry("openai", ["tomorrow"], d="2024-05-02")]


class GroupUsagesTest(TestCase):
    def test_merges_reported_names_of_the_same_model(self) -> None:
        deprecations: Deprecations = {(None, "gpt-4-0613"): _deprecation("gpt-4-0613")}
        rows = [
            {
                "project.id": self.project.id,
                "gen_ai.request.model": "gpt-4-0613",
                "count()": 5,
                "any(trace)": "a" * 32,
            },
            {
                "project.id": self.project.id,
                "gen_ai.request.model": "openai/gpt-4-0613",
                "count()": 3,
                "any(trace)": "b" * 32,
            },
            {
                "project.id": self.project.id,
                "gen_ai.request.model": "gpt-4o",
                "count()": 100,
                "any(trace)": "c" * 32,
            },
        ]

        usages = group_usages(rows, {self.project.id: self.project}, deprecations)

        assert usages == [
            DeprecatedModelUsage(
                project=self.project,
                deprecation=_deprecation("gpt-4-0613"),
                reported_models={"gpt-4-0613", "openai/gpt-4-0613"},
                span_count=8,
                trace_id="a" * 32,
            )
        ]

    def test_matches_hosts_by_the_reported_provider(self) -> None:
        maker = _deprecation("gpt-4o", shutdown="2025-01-01")
        azure = _deprecation("gpt-4o", shutdown="2024-10-01", host="azure")
        azure_only = _deprecation("gpt-5.2", host="azure")
        deprecations: Deprecations = {
            (None, "gpt-4o"): maker,
            ("azure", "gpt-4o"): azure,
            ("azure", "gpt-5.2"): azure_only,
        }
        rows = [
            {
                "project.id": self.project.id,
                "gen_ai.request.model": "gpt-4o",
                "gen_ai.provider.name": "openai",
                "count()": 5,
            },
            {
                "project.id": self.project.id,
                "gen_ai.request.model": "gpt-4o",
                "gen_ai.provider.name": "azure.ai.openai",
                "count()": 2,
            },
            {
                "project.id": self.project.id,
                "gen_ai.request.model": "gpt-5.2",
                "gen_ai.provider.name": "openai",
                "count()": 9,
            },
        ]

        usages = group_usages(rows, {self.project.id: self.project}, deprecations)

        # Both calls of gpt-4o make one issue, with the earlier shutdown; gpt-5.2 none.
        assert len(usages) == 1
        assert usages[0].deprecation == azure
        assert usages[0].span_count == 7

    def test_ignores_rows_of_unknown_projects(self) -> None:
        deprecations: Deprecations = {(None, "gpt-4-0613"): _deprecation("gpt-4-0613")}
        rows = [
            {
                "project.id": self.project.id + 1,
                "gen_ai.request.model": "gpt-4-0613",
                "count()": 5,
                "any(trace)": "a" * 32,
            }
        ]

        assert group_usages(rows, {self.project.id: self.project}, deprecations) == []
