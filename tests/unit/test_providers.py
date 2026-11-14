"""Provider abstraction: selection, retry classification, and the mock."""

from __future__ import annotations

import pytest

from agentmesh.config import Settings
from agentmesh.errors import ConfigurationError, ProviderError, ProviderTimeout
from agentmesh.providers.base import ModelClient, ModelRequest, ModelResponse
from agentmesh.providers.mock_client import MockModelClient
from agentmesh.providers.registry import build_client
from agentmesh.providers.retry import backoff_delay, is_retryable, with_retries


class _Counting(ModelClient):
    """Fails a fixed number of times, then succeeds."""

    provider_name = "counting"

    def __init__(self, failures: int, exc: Exception) -> None:
        super().__init__("counting-1", max_retries=4)
        self.failures = failures
        self.exc = exc
        self.calls = 0

    async def _invoke(self, request: ModelRequest) -> ModelResponse:
        self.calls += 1
        if self.calls <= self.failures:
            raise self.exc
        return ModelResponse(text="ok", provider=self.provider_name, model=self.model)


def test_build_client_returns_mock_without_keys():
    client = build_client("mock")
    assert client.provider_name == "mock"
    assert client.describe() == {"provider": "mock", "model": "mock-compliance-v1"}


def test_build_client_rejects_unknown_provider():
    with pytest.raises(ConfigurationError):
        build_client("llama")  # type: ignore[arg-type]


@pytest.mark.parametrize("provider", ["openai", "gemini", "anthropic"])
def test_real_providers_require_a_key(provider):
    """Each real provider exists and fails loudly rather than silently degrading."""
    bare = Settings(
        model_provider=provider,
        openai_api_key=None,
        google_api_key=None,
        anthropic_api_key=None,
    )
    with pytest.raises(ConfigurationError) as excinfo:
        build_client(provider, settings=bare)
    assert "API_KEY" in str(excinfo.value)


async def test_retry_succeeds_after_transient_failures():
    client = _Counting(2, ProviderTimeout("timeout", detail={"retryable": True}))
    response = await client.complete(ModelRequest(system="s", user="u"))
    assert client.calls == 3
    assert response.attempts == 3


async def test_retry_gives_up_after_max_attempts():
    client = _Counting(10, ProviderTimeout("timeout", detail={"retryable": True}))
    with pytest.raises(ProviderTimeout):
        await client.complete(ModelRequest(system="s", user="u"))
    assert client.calls == client.max_retries


async def test_non_retryable_error_is_not_retried():
    client = _Counting(10, ProviderError("bad request", detail={"retryable": False, "status": 400}))
    with pytest.raises(ProviderError):
        await client.complete(ModelRequest(system="s", user="u"))
    assert client.calls == 1


def test_retryable_classification():
    assert is_retryable(ProviderTimeout("t"))
    assert is_retryable(ProviderError("rate limit", detail={"retryable": True}))
    assert not is_retryable(ProviderError("bad request", detail={"retryable": False}))
    assert not is_retryable(ValueError("unrelated"))


def test_backoff_is_bounded_and_increasing():
    assert backoff_delay(1, jitter=False) == pytest.approx(0.5)
    assert backoff_delay(2, jitter=False) == pytest.approx(1.0)
    assert backoff_delay(20, jitter=False) <= 8.0
    assert 0 <= backoff_delay(3) <= 2.0


async def test_with_retries_does_not_sleep_in_tests():
    slept: list[float] = []

    async def fake_sleep(delay: float) -> None:
        slept.append(delay)

    attempts = {"n": 0}

    async def flaky():
        attempts["n"] += 1
        if attempts["n"] < 3:
            raise ProviderTimeout("nope")
        return "done"

    result = await with_retries(flaky, max_attempts=5, sleep=fake_sleep)
    assert result == "done"
    assert len(slept) == 2


async def test_mock_queued_response_is_returned_verbatim():
    client = MockModelClient()
    client.queue_response({"hello": "world"})
    response = await client.complete(ModelRequest(system="s", user="u"))
    assert '"hello": "world"' in response.text or '"hello":"world"' in response.text


async def test_mock_queued_failure_raises():
    client = MockModelClient()
    client.queue_failure(ProviderError("injected", detail={"retryable": False}))
    with pytest.raises(ProviderError):
        await client.complete(ModelRequest(system="s", user="u"))


async def test_mock_plan_derives_topics_from_document_text():
    client = MockModelClient()
    response = await client.complete(
        ModelRequest(
            system="s",
            user="This policy covers KYC onboarding, record retention and outsourcing to vendors.",
            schema_name="research_plan",
            json_schema={"type": "object"},
        )
    )
    import json

    plan = json.loads(response.text)
    topics = {t["topic_id"] for t in plan["topics"]}
    assert {"kyc-onboarding", "record-retention", "outsourcing-governance"} <= topics


async def test_mock_always_returns_at_least_one_topic():
    client = MockModelClient()
    response = await client.complete(
        ModelRequest(system="s", user="Nothing recognisable here.", schema_name="research_plan")
    )
    import json

    assert len(json.loads(response.text)["topics"]) >= 1


def test_response_log_fields_exclude_prompt_and_output_text():
    response = ModelResponse(text="secret output", provider="mock", model="m")
    fields = response.log_fields()
    assert "secret output" not in str(fields)
    assert fields["response_chars"] == len("secret output")


async def test_mock_report_cites_only_catalog_documents():
    """The mock must never invent a citation; it reads the catalogue."""
    import json

    client = MockModelClient()
    catalog = [
        {
            "document_id": "rbi-kyc-md-2016-summary",
            "title": "RBI KYC",
            "clause": "3",
            "quote": "Identity must be verified.",
            "source_kind": "regulation",
            "score": 9.1,
        }
    ]
    user = (
        "<review_id>rev_1</review_id>\n<document_id>doc_1</document_id>\n"
        f"<evidence_catalog>{json.dumps(catalog)}</evidence_catalog>"
    )
    response = await client.complete(
        ModelRequest(system="s", user=user, schema_name="compliance_report")
    )
    report = json.loads(response.text)
    cited = {e["document_id"] for f in report["findings"] for e in f["evidence"]}
    assert cited == {"rbi-kyc-md-2016-summary"}
    assert report["review_id"] == "rev_1"
    assert report["document_id"] == "doc_1"
