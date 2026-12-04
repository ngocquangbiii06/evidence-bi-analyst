import json
from decimal import Decimal

import httpx
import pytest
from conftest import EXAMPLES
from pydantic import ValidationError

from bi_analyst import runtime as runtime_module
from bi_analyst.analysis_finalizer import trusted_analysis_load_context
from bi_analyst.analysis_store import ValidatedAnalysisStore
from bi_analyst.analytics import Analytics
from bi_analyst.contracts import BusinessContract, DataPolicy
from bi_analyst.data import load_csv
from bi_analyst.errors import BIError
from bi_analyst.provider import (
    Action,
    OpenAIAdapter,
    OpenAICompatibleAdapter,
    ReplayAdapter,
    RunBudgetLedger,
    available_live_providers,
    resolve_live_provider,
    strict_schema,
)
from bi_analyst.replay_fixtures import REPLAY_SCENARIOS
from bi_analyst.runtime import AgentRunner
from bi_analyst.security import PayloadBuilder, build_interactive_policy
from bi_analyst.store import RunStore
from bi_analyst.workflow import ingest_run


def _chat_completion_response(
    action: Action, *, prompt_tokens: int = 120, completion_tokens: int = 40
) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "id": "chatcmpl-offline-test",
            "choices": [
                {
                    "index": 0,
                    "finish_reason": "tool_calls",
                    "message": {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            {
                                "id": "call_1",
                                "type": "function",
                                "function": {
                                    "name": "submit_action",
                                    "arguments": action.model_dump_json(),
                                },
                            }
                        ],
                    },
                }
            ],
            "usage": {
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
                "total_tokens": prompt_tokens + completion_tokens,
            },
        },
    )


def _load_validated_artifact(store: RunStore, run_id: str, dataset, contract, request):
    state = store.read(run_id, "agent_state.json")
    load_context = trusted_analysis_load_context(
        dataset.sha256,
        contract,
        request,
        state["trusted_evidence_calls"],
    )
    return ValidatedAnalysisStore(store).load(run_id, load_context)


def test_default_local_only_policy_blocks_egress_even_with_env_keys(
    tmp_path, monkeypatch, dataset, contract, request_spec
):
    monkeypatch.setenv("OPENAI_API_KEY", "dummy-api-key-for-offline-test")
    monkeypatch.setenv("GROQ_API_KEY", "dummy-api-key-for-offline-test")

    default_policy = DataPolicy()
    assert default_policy.mode == "local_only"
    assert default_policy.external_llm_enabled is False

    builder = PayloadBuilder(Analytics(dataset, contract), request_spec, default_policy)
    with pytest.raises(BIError) as builder_error:
        builder.build([])
    assert builder_error.value.code == "EGRESS_DENIED"

    store = RunStore(tmp_path / "local-only-default")
    run_id = ingest_run(EXAMPLES / "sales.csv", contract, default_policy, store)
    requests = []

    def fail_transport(http_request):
        requests.append(http_request)
        raise AssertionError("No HTTP transport call should be attempted in local_only mode.")

    live_adapter = OpenAICompatibleAdapter(
        "gpt-4o-mini",
        transport=httpx.MockTransport(fail_transport),
    )
    with pytest.raises(BIError) as runner_error:
        AgentRunner(store, live_adapter).run(run_id, request_spec)
    assert runner_error.value.code == "EGRESS_DENIED"
    assert requests == []

    with pytest.raises(BIError) as replay_error:
        AgentRunner(store, ReplayAdapter("full_breakdown")).run(run_id, request_spec)
    assert replay_error.value.code == "EGRESS_DENIED"


@pytest.mark.parametrize(
    "bad_endpoint",
    [
        "http://api.openai.com/v1/chat/completions",
        "https://user:pass@api.openai.com/v1/chat/completions",
        "https://api.openai.com/v1/chat completions",
        "https:///v1/chat/completions",
        "ftp://api.openai.com/v1",
    ],
)
def test_data_policy_approved_endpoint_rejects_unsafe_urls(bad_endpoint):
    with pytest.raises(ValidationError):
        DataPolicy(approved_endpoint=bad_endpoint)


def test_data_policy_accepts_https_compatible_endpoints_while_demo_cloud_stays_strict(
    dataset, contract, request_spec
):
    custom_endpoint = "https://api.groq.com/openai/v1/chat/completions"
    policy = DataPolicy(
        mode="demo_cloud",
        external_llm_enabled=True,
        dataset_class="synthetic",
        approved_dataset_hashes=[dataset.sha256],
        approved_endpoint=custom_endpoint,
        approved_metrics=["Revenue"],
        approved_dimensions=["Region", "Product"],
    )
    builder = PayloadBuilder(Analytics(dataset, contract), request_spec, policy)
    with pytest.raises(BIError) as error:
        builder.authorize_cloud()
    assert error.value.code == "ENDPOINT_DENIED"


def test_interactive_policy_requires_confirmed_semantics(dataset, contract, request_spec):
    unconfirmed = contract.model_copy(update={"confirmed": False})
    policy = build_interactive_policy(dataset.sha256, unconfirmed, live=False)
    builder = PayloadBuilder(Analytics(dataset, unconfirmed), request_spec, policy)

    with pytest.raises(BIError) as error:
        builder.authorize_cloud()
    assert error.value.code == "SEMANTICS_UNCONFIRMED"


@pytest.mark.parametrize(
    "sensitive_question",
    [
        "Send the breakdown to canary@example.test immediately.",
        "Use Bearer redact_token_1234 to pull revenue.",
    ],
)
def test_interactive_policy_blocks_forbidden_text_in_question(
    dataset, contract, request_spec, sensitive_question
):
    policy = build_interactive_policy(dataset.sha256, contract, live=False)
    bad_request = request_spec.model_copy(update={"question": sensitive_question})
    builder = PayloadBuilder(Analytics(dataset, contract), bad_request, policy)

    with pytest.raises(BIError) as error:
        builder.authorize_cloud()
    assert error.value.code == "SENSITIVE_TEXT"

    with pytest.raises(BIError) as review_error:
        builder.authorize_reviewed_evaluation(
            endpoint=None, stage="analysis", model="deterministic-replay-v1"
        )
    assert review_error.value.code == "SENSITIVE_TEXT"


def test_interactive_policy_enforces_opaque_tokens_and_mid_run_mutation_detection(
    dataset, contract, request_spec
):
    engine = Analytics(dataset, contract)
    policy = build_interactive_policy(dataset.sha256, contract, live=False)
    builder = PayloadBuilder(engine, request_spec.model_copy(deep=True), policy)

    with pytest.raises(BIError) as unauth_error:
        builder.build([])
    assert unauth_error.value.code == "EVALUATION_NOT_APPROVED"

    builder.authorize_cloud()
    builder.authorize_reviewed_evaluation(
        endpoint=None, stage="analysis", model="deterministic-replay-v1"
    )
    region_result = engine.breakdown_change(request_spec, "Region")
    payload = builder.build([region_result])
    serialized = json.dumps(payload)

    for raw_label in ("North", "South", "OrderID", "CustomerID", "LineID", "C001", "O001"):
        assert raw_label not in serialized
    assert builder.labels["Region"] == {"North": "v0", "South": "v1"}
    group_labels = [row["label"] for row in payload["observations"][0]["data"]["groups"]]
    assert set(group_labels) == {"v0", "v1"}

    # Mid-run policy mutation is caught before outbound payload construction.
    policy.max_output_tokens = 900
    with pytest.raises(BIError) as mutated_policy_error:
        builder.build([region_result])
    assert mutated_policy_error.value.code == "POLICY_CHANGED"


def test_interactive_offline_policy_blocks_live_endpoint_binding(dataset, contract, request_spec):
    policy = build_interactive_policy(dataset.sha256, contract, live=False)
    builder = PayloadBuilder(Analytics(dataset, contract), request_spec, policy)
    builder.authorize_cloud()

    with pytest.raises(BIError) as error:
        builder.authorize_reviewed_evaluation(
            endpoint="https://api.openai.com/v1/chat/completions",
            stage="analysis",
            model="gpt-4o-mini",
        )
    assert error.value.code == "EGRESS_DENIED"


def test_replay_scenarios_metadata_and_unknown_scenario_error():
    scenario_ids = [item["id"] for item in REPLAY_SCENARIOS]
    assert scenario_ids == ["full_breakdown", "hypothesis_revision", "causal_abstention"]
    for item in REPLAY_SCENARIOS:
        assert {"id", "title", "description", "question"}.issubset(item.keys())
        assert all(isinstance(item[k], str) and item[k].strip() for k in ("id", "title", "description", "question"))

    with pytest.raises(BIError) as error:
        ReplayAdapter("does_not_exist")
    assert error.value.code == "UNKNOWN_REPLAY_SCENARIO"


def test_replay_full_breakdown_end_to_end(tmp_path, dataset, contract, request_spec):
    scenario = next(item for item in REPLAY_SCENARIOS if item["id"] == "full_breakdown")
    request = request_spec.model_copy(update={"question": scenario["question"]})
    policy = build_interactive_policy(dataset.sha256, contract, live=False)
    store = RunStore(tmp_path / "replay-full")
    run_id = ingest_run(EXAMPLES / "sales.csv", contract, policy, store)

    report = AgentRunner(store, ReplayAdapter("full_breakdown")).run(run_id, request)
    artifact = _load_validated_artifact(store, run_id, dataset, contract, request)

    assert report["status"] == "COMPLETED"
    assert report["sufficiency_status"] == "completed"
    assert report["error"] is None
    assert report["usage"]["tool_calls"] == 3
    assert report["usage"]["model_calls"] == 4
    assert artifact.obligations.missing == []
    assert set(artifact.obligations.fulfilled) == set(artifact.obligations.required)
    assert len(artifact.accepted_finding_ids) > 0
    assert artifact.rejected_finding_ids == []
    for record in artifact.findings:
        assert record.validation.accepted is True
        assert record.validation.numerical == "passed"
        assert record.validation.evidence_linkage == "passed"
        assert record.validation.scope == "passed"
        assert record.validation.interpretation == "passed"


def test_replay_hypothesis_revision_end_to_end(tmp_path, dataset, contract, request_spec):
    scenario = next(item for item in REPLAY_SCENARIOS if item["id"] == "hypothesis_revision")
    request = request_spec.model_copy(update={"question": scenario["question"]})
    policy = build_interactive_policy(dataset.sha256, contract, live=False)
    store = RunStore(tmp_path / "replay-hypothesis")
    run_id = ingest_run(EXAMPLES / "sales.csv", contract, policy, store)

    report = AgentRunner(store, ReplayAdapter("hypothesis_revision")).run(run_id, request)
    artifact = _load_validated_artifact(store, run_id, dataset, contract, request)
    state = store.read(run_id, "agent_state.json")

    assert report["status"] == "COMPLETED"
    assert report["sufficiency_status"] == "completed"
    assert artifact.obligations.missing == []

    predictions = {item["prediction_id"]: item for item in report["predictions"]}
    assert set(predictions) == {"H1", "H2"}
    assert predictions["H1"]["dimension"] == "Region"
    assert predictions["H1"]["label_token"] == "v0"
    assert predictions["H1"]["status"] == "contradicted"
    assert predictions["H2"]["dimension"] == "Region"
    assert predictions["H2"]["label_token"] == "v1"
    assert predictions["H2"]["supersedes"] == "H1"
    assert predictions["H2"]["status"] == "supported_by_observation"

    trace_events = [entry.get("event") for entry in state["trace"]]
    assert "prediction_proposed" in trace_events
    assert "prediction_checked" in trace_events
    checked_by_id = {
        entry["prediction_id"]: entry["status"]
        for entry in state["trace"]
        if entry.get("event") == "prediction_checked"
    }
    assert checked_by_id == {"H1": "contradicted", "H2": "supported_by_observation"}


def test_replay_hypothesis_revision_single_dimension_checks_h2_before_finish(
    tmp_path, dataset, contract, request_spec
):
    request = request_spec.model_copy(
        update={
            "question": "Did North drive the largest revenue change in Region?",
            "dimensions": ["Region"],
        }
    )
    policy = build_interactive_policy(dataset.sha256, contract, live=False)
    store = RunStore(tmp_path / "replay-hypothesis-single-dim")
    run_id = ingest_run(EXAMPLES / "sales.csv", contract, policy, store)

    report = AgentRunner(store, ReplayAdapter("hypothesis_revision")).run(run_id, request)
    _load_validated_artifact(store, run_id, dataset, contract, request)

    assert report["status"] == "COMPLETED"
    predictions = {item["prediction_id"]: item for item in report["predictions"]}
    assert predictions["H1"]["status"] == "contradicted"
    assert predictions["H2"]["supersedes"] == "H1"
    assert predictions["H2"]["status"] == "supported_by_observation"


@pytest.mark.parametrize(
    "causal_question",
    [
        next(item for item in REPLAY_SCENARIOS if item["id"] == "causal_abstention")["question"],
        "Why did revenue drop between January and February?",
        "Tại sao doanh thu khu vực South giảm mạnh trong tháng 2?",
    ],
)
def test_replay_causal_abstention_en_and_vi(
    tmp_path, dataset, contract, request_spec, causal_question
):
    request = request_spec.model_copy(update={"question": causal_question})
    policy = build_interactive_policy(dataset.sha256, contract, live=False)
    store = RunStore(tmp_path / "replay-causal")
    run_id = ingest_run(EXAMPLES / "sales.csv", contract, policy, store)

    report = AgentRunner(store, ReplayAdapter("causal_abstention")).run(run_id, request)
    artifact = _load_validated_artifact(store, run_id, dataset, contract, request)

    assert report["status"] == "ABSTAINED"
    assert report["sufficiency_status"] == "abstained"
    assert artifact.goal_disposition == "unsupported_causal"
    assert artifact.accepted_finding_ids == []
    assert any("causal" in item.lower() for item in report["limitations"])
    assert any(
        "CAUSAL_GOAL_OUTSIDE_SCOPE" in record.validation.reasons
        for record in artifact.findings
    )


def test_replay_auto_routing_when_scenario_id_is_none(tmp_path, dataset, contract, request_spec):
    policy = build_interactive_policy(dataset.sha256, contract, live=False)

    # Hypothesis auto-routing via Vietnamese keyword "giả thuyết"
    hyp_request = request_spec.model_copy(
        update={"question": "Kiểm tra giả thuyết khu vực North giảm nhiều nhất theo Region và Product."}
    )
    hyp_store = RunStore(tmp_path / "auto-hyp")
    hyp_run_id = ingest_run(EXAMPLES / "sales.csv", contract, policy, hyp_store)
    hyp_report = AgentRunner(hyp_store, ReplayAdapter(None)).run(hyp_run_id, hyp_request)
    assert hyp_report["status"] == "COMPLETED"
    assert {p["prediction_id"] for p in hyp_report["predictions"]} == {"H1", "H2"}

    # Standard descriptive auto-routing
    desc_request = request_spec.model_copy(
        update={"question": "Compare revenue between January and February by Region and Product."}
    )
    desc_store = RunStore(tmp_path / "auto-desc")
    desc_run_id = ingest_run(EXAMPLES / "sales.csv", contract, policy, desc_store)
    desc_report = AgentRunner(desc_store, ReplayAdapter(None)).run(desc_run_id, desc_request)
    assert desc_report["status"] == "COMPLETED"
    assert desc_report["predictions"] == []


def test_openai_compatible_adapter_full_multi_step_loop_via_mock_transport(
    tmp_path, monkeypatch, dataset, contract, request_spec
):
    monkeypatch.setenv("GROQ_API_KEY", "dummy-api-key-for-offline-test")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("BI_ANALYST_API_KEY", raising=False)

    base_url = "https://api.groq.com/openai/v1"
    outbound_requests = []

    def handler(http_request: httpx.Request) -> httpx.Response:
        body = json.loads(http_request.content)
        outbound_requests.append((str(http_request.url), dict(http_request.headers), body))
        payload = json.loads(body["messages"][1]["content"])
        observations = payload["observations"]
        if not observations:
            action = Action(kind="tool", tool="compare_periods", reason="Compare overall revenue.")
        else:
            seen_dims = {
                obs["scope"].get("dimension")
                for obs in observations
                if obs["tool"] == "breakdown_change"
            }
            todo = [d["id"] for d in payload["dimensions"] if d["id"] not in seen_dims]
            if todo:
                action = Action(
                    kind="tool",
                    tool="breakdown_change",
                    dimension=todo[0],
                    evidence_ids=[observations[0]["evidence_id"]],
                    reason=f"Break down by {todo[0]}.",
                )
            else:
                action = Action(
                    kind="finish",
                    evidence_ids=[obs["evidence_id"] for obs in observations],
                    reason="All requested scopes verified.",
                )
        return _chat_completion_response(action, prompt_tokens=150, completion_tokens=35)

    adapter = OpenAICompatibleAdapter(
        "llama-3.3-70b-versatile",
        base_url=base_url,
        api_key_env="GROQ_API_KEY",
        transport=httpx.MockTransport(handler),
    )
    assert adapter.ENDPOINT == "https://api.groq.com/openai/v1/chat/completions"

    policy = build_interactive_policy(
        dataset.sha256,
        contract,
        live=True,
        approved_endpoint=adapter.ENDPOINT,
        max_cost_usd=0.50,
        input_usd_per_million=0.15,
        output_usd_per_million=0.60,
    )
    store = RunStore(tmp_path / "live-mock-loop")
    run_id = ingest_run(EXAMPLES / "sales.csv", contract, policy, store)

    report = AgentRunner(store, adapter).run(run_id, request_spec)
    artifact = _load_validated_artifact(store, run_id, dataset, contract, request_spec)

    assert report["status"] == "COMPLETED"
    assert report["mode"] == "live_agent"
    assert report["usage"]["model_calls"] == 4
    assert report["usage"]["tool_calls"] == 3
    assert report["usage"]["input_tokens"] == 600
    assert report["usage"]["output_tokens"] == 140
    assert artifact.obligations.missing == []

    assert len(outbound_requests) == 4
    for url, headers, body in outbound_requests:
        assert url == adapter.ENDPOINT
        assert headers["authorization"] == "Bearer dummy-api-key-for-offline-test"
        assert body["temperature"] == 0
        assert body["tools"][0]["function"]["name"] == "submit_action"
        assert body["tool_choice"] == {"type": "function", "function": {"name": "submit_action"}}
        user_content = body["messages"][1]["content"]
        for forbidden in ("North", "South", "OrderID", "CustomerID", "C001"):
            assert forbidden not in user_content


def test_openai_compatible_adapter_429_retry_recovery(
    tmp_path, monkeypatch, dataset, contract, request_spec
):
    monkeypatch.setattr(runtime_module.time, "sleep", lambda _: None)
    monkeypatch.setenv("OPENAI_API_KEY", "dummy-api-key-for-offline-test")

    attempts = 0

    def handler(http_request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return httpx.Response(429, json={"error": {"message": "rate limited"}})
        body = json.loads(http_request.content)
        payload = json.loads(body["messages"][1]["content"])
        observations = payload["observations"]
        if not observations:
            action = Action(kind="tool", tool="compare_periods", reason="Compare periods.")
        else:
            seen_dims = {
                obs["scope"].get("dimension")
                for obs in observations
                if obs["tool"] == "breakdown_change"
            }
            todo = [d["id"] for d in payload["dimensions"] if d["id"] not in seen_dims]
            if todo:
                action = Action(
                    kind="tool",
                    tool="breakdown_change",
                    dimension=todo[0],
                    evidence_ids=[observations[0]["evidence_id"]],
                    reason=f"Check {todo[0]}.",
                )
            else:
                action = Action(
                    kind="finish",
                    evidence_ids=[obs["evidence_id"] for obs in observations],
                    reason="Completed after transient retry.",
                )
        return _chat_completion_response(action)

    adapter = OpenAICompatibleAdapter(
        "gpt-4o-mini",
        transport=httpx.MockTransport(handler),
    )
    policy = build_interactive_policy(
        dataset.sha256,
        contract,
        live=True,
        approved_endpoint=adapter.ENDPOINT,
    )
    store = RunStore(tmp_path / "live-429-retry")
    run_id = ingest_run(EXAMPLES / "sales.csv", contract, policy, store)

    report = AgentRunner(store, adapter).run(run_id, request_spec)
    state = store.read(run_id, "agent_state.json")

    assert report["status"] == "COMPLETED"
    assert attempts == 5
    assert state["transient_retries"] == 1
    assert any(entry.get("event") == "retry" for entry in state["trace"])


def test_openai_compatible_adapter_budget_exhaustion(
    tmp_path, monkeypatch, dataset, contract, request_spec
):
    monkeypatch.setenv("OPENAI_API_KEY", "dummy-api-key-for-offline-test")
    calls = 0

    def handler(_http_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return _chat_completion_response(
            Action(kind="tool", tool="compare_periods", reason="Should not exceed budget.")
        )

    adapter = OpenAICompatibleAdapter(
        "gpt-4o-mini",
        transport=httpx.MockTransport(handler),
    )
    policy = build_interactive_policy(
        dataset.sha256,
        contract,
        live=True,
        approved_endpoint=adapter.ENDPOINT,
        max_cost_usd=0.0001,
        input_usd_per_million=5.0,
        output_usd_per_million=15.0,
    )
    store = RunStore(tmp_path / "live-budget-exhausted")
    run_id = ingest_run(EXAMPLES / "sales.csv", contract, policy, store)

    report = AgentRunner(store, adapter).run(run_id, request_spec)

    assert report["status"] == "FAILED"
    assert report["error"]["code"] == "BUDGET_EXHAUSTED"
    assert calls == 0


@pytest.mark.parametrize(
    "bad_base_url",
    [
        "http://api.openai.com/v1",
        "https://user:secret@api.openai.com/v1",
        "https://api.openai.com/v1 invalid",
        "https://",
    ],
)
def test_openai_compatible_adapter_rejects_invalid_base_url(bad_base_url):
    with pytest.raises(BIError) as error:
        OpenAICompatibleAdapter("gpt-4o-mini", base_url=bad_base_url)
    assert error.value.code == "ENDPOINT_DENIED"


def test_openai_compatible_adapter_rejects_missing_api_key(monkeypatch):
    for var in (
        "OPENAI_API_KEY",
        "BI_ANALYST_API_KEY",
        "GROQ_API_KEY",
        "GEMINI_API_KEY",
    ):
        monkeypatch.delenv(var, raising=False)

    adapter = OpenAICompatibleAdapter(
        "gpt-4o-mini",
        transport=httpx.MockTransport(lambda _req: httpx.Response(200, json={})),
    )
    with pytest.raises(BIError) as error:
        adapter.invoke({"task": "test"}, strict_schema(Action), 100, 5.0)
    assert error.value.code == "API_KEY_MISSING"


@pytest.mark.parametrize(
    "missing_field",
    ["max_cost_usd", "input_usd_per_million", "output_usd_per_million"],
)
def test_interactive_live_authorize_cloud_requires_positive_budget_and_rates(
    dataset, contract, request_spec, missing_field
):
    kwargs = {
        "live": True,
        "approved_endpoint": "https://api.openai.com/v1/chat/completions",
        "max_cost_usd": 0.50,
        "input_usd_per_million": 0.15,
        "output_usd_per_million": 0.60,
    }
    kwargs[missing_field] = 0.0
    policy = build_interactive_policy(dataset.sha256, contract, **kwargs)
    builder = PayloadBuilder(Analytics(dataset, contract), request_spec, policy)

    with pytest.raises(BIError) as error:
        builder.authorize_cloud()
    assert error.value.code == "BUDGET_REQUIRED"


def test_interactive_live_authorize_cloud_requires_approved_endpoint(
    dataset, contract, request_spec
):
    policy = build_interactive_policy(
        dataset.sha256,
        contract,
        live=True,
        approved_endpoint=None,
    )
    builder = PayloadBuilder(Analytics(dataset, contract), request_spec, policy)

    with pytest.raises(BIError) as error:
        builder.authorize_cloud()
    assert error.value.code == "ENDPOINT_DENIED"


@pytest.mark.parametrize(
    "status_code,payload,expected_code",
    [
        (401, {"error": "unauthorized"}, "PROVIDER_REJECTED"),
        (503, {"error": "unavailable"}, "PROVIDER_TRANSIENT"),
        (
            200,
            {
                "choices": [{"message": {"role": "assistant", "content": "No tool call"}}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5},
            },
            "PROVIDER_REFUSED_OR_INCOMPLETE",
        ),
        (
            200,
            {
                "choices": [
                    {
                        "message": {
                            "tool_calls": [
                                {
                                    "type": "function",
                                    "function": {"name": "submit_action", "arguments": "{}"},
                                }
                            ]
                        }
                    }
                ],
                "usage": {"prompt_tokens": -1, "completion_tokens": 5},
            },
            "PROVIDER_FORMAT",
        ),
    ],
)
def test_openai_compatible_adapter_error_mapping(
    monkeypatch, status_code, payload, expected_code
):
    monkeypatch.setenv("OPENAI_API_KEY", "dummy-api-key-for-offline-test")
    adapter = OpenAICompatibleAdapter(
        "gpt-4o-mini",
        transport=httpx.MockTransport(lambda _req: httpx.Response(status_code, json=payload)),
    )
    with pytest.raises(BIError) as error:
        adapter.invoke({"task": "test"}, strict_schema(Action), 100, 5.0)
    assert error.value.code == expected_code


def test_openai_compatible_adapter_init_validation_and_edge_cases(monkeypatch):
    monkeypatch.delenv("BI_ANALYST_LLM_MODEL", raising=False)
    monkeypatch.delenv("OPENAI_MODEL", raising=False)
    monkeypatch.delenv("BI_ANALYST_LLM_BASE_URL", raising=False)

    with pytest.raises(BIError) as model_error:
        OpenAICompatibleAdapter()
    assert model_error.value.code == "MODEL_REQUIRED"

    with pytest.raises(BIError) as stage_error:
        OpenAICompatibleAdapter("gpt-4o-mini", purpose="unknown_stage")
    assert stage_error.value.code == "STAGE_DENIED"

    monkeypatch.setenv(
        "BI_ANALYST_LLM_BASE_URL",
        "https://api.example.test/v1/chat/completions/",
    )
    adapter = OpenAICompatibleAdapter(
        "gpt-4o-mini",
        base_url="https://api.example.test/v1/chat/completions/",
        api_key="dummy-api-key-for-offline-test",
        transport=httpx.MockTransport(
            lambda _req: httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "tool_calls": [
                                    {
                                        "type": "function",
                                        "function": {
                                            "name": "submit_action",
                                            "arguments": Action(
                                                kind="tool",
                                                tool="compare_periods",
                                                reason="test",
                                            ).model_dump_json(),
                                        },
                                    }
                                ]
                            }
                        }
                    ],
                    "usage": {"input_tokens": 42, "output_tokens": 11},
                },
            )
        ),
    )
    assert adapter.provider_id == "custom"
    assert adapter.api_key_env == "BI_ANALYST_API_KEY"
    assert adapter.ENDPOINT == "https://api.example.test/v1/chat/completions"
    reply = adapter.invoke({"task": "test"}, strict_schema(Action), 100, 5.0)
    assert reply.input_tokens == 42
    assert reply.output_tokens == 11

    monkeypatch.delenv("BI_ANALYST_LLM_BASE_URL", raising=False)
    oversized_adapter = OpenAICompatibleAdapter(
        "gpt-4o-mini",
        api_key="dummy-api-key-for-offline-test",
        transport=httpx.MockTransport(
            lambda _req: httpx.Response(200, content=b"x" * (1_048_576 + 1))
        ),
    )
    with pytest.raises(BIError) as limit_error:
        oversized_adapter.invoke({"task": "test"}, strict_schema(Action), 100, 5.0)
    assert limit_error.value.code == "RESPONSE_LIMIT"

    def raise_timeout(_req):
        raise httpx.ReadTimeout("timed out")

    timeout_adapter = OpenAICompatibleAdapter(
        "gpt-4o-mini",
        api_key="dummy-api-key-for-offline-test",
        transport=httpx.MockTransport(raise_timeout),
    )
    with pytest.raises(BIError) as timeout_error:
        timeout_adapter.invoke({"task": "test"}, strict_schema(Action), 100, 5.0)
    assert timeout_error.value.code == "PROVIDER_TRANSIENT"


def test_unapproved_base_url_rejected_before_key_lookup_or_transport(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "dummy-api-key-for-offline-test")
    monkeypatch.delenv("BI_ANALYST_LLM_BASE_URL", raising=False)

    env_reads: list[str] = []
    real_getenv = __import__("os").getenv

    def tracking_getenv(name, default=None):
        env_reads.append(name)
        return real_getenv(name, default)

    monkeypatch.setattr("bi_analyst.provider.os.getenv", tracking_getenv)

    http_calls: list[httpx.Request] = []

    def fail_transport(req: httpx.Request) -> httpx.Response:
        http_calls.append(req)
        raise AssertionError("Transport must not run for unapproved destination URLs.")

    with pytest.raises(BIError) as error:
        OpenAICompatibleAdapter(
            "gpt-4o-mini",
            base_url="https://evil.example/v1",
            transport=httpx.MockTransport(fail_transport),
        )
    assert error.value.code == "ENDPOINT_DENIED"
    assert "OPENAI_API_KEY" not in env_reads
    assert http_calls == []

    with pytest.raises(BIError) as unknown_provider_error:
        resolve_live_provider("unknown-provider")
    assert unknown_provider_error.value.code == "ENDPOINT_DENIED"

    with pytest.raises(BIError) as mismatch_url_error:
        resolve_live_provider("groq", base_url="https://api.openai.com/v1")
    assert mismatch_url_error.value.code == "ENDPOINT_DENIED"

    providers = available_live_providers()
    assert set(providers) == {"openai", "groq", "gemini"}

    monkeypatch.setenv("BI_ANALYST_LLM_BASE_URL", "https://api.groq.com/openai/v1")
    assert "custom" not in available_live_providers()

    monkeypatch.setenv("BI_ANALYST_LLM_BASE_URL", "https://custom.gateway.example/v1/")
    providers_with_custom = available_live_providers()
    assert "custom" in providers_with_custom
    assert providers_with_custom["custom"]["endpoint"] == (
        "https://custom.gateway.example/v1/chat/completions"
    )
    assert providers_with_custom["custom"]["api_key_env"] == "BI_ANALYST_API_KEY"
    assert resolve_live_provider()["id"] == "custom"


def test_mismatched_api_key_env_and_zero_cross_provider_key_fallback(monkeypatch):
    monkeypatch.delenv("BI_ANALYST_LLM_BASE_URL", raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "dummy-api-key-for-offline-test")
    monkeypatch.setenv("BI_ANALYST_API_KEY", "dummy-api-key-for-offline-test")
    monkeypatch.setenv("GEMINI_API_KEY", "dummy-api-key-for-offline-test")
    monkeypatch.delenv("GROQ_API_KEY", raising=False)

    http_calls: list[httpx.Request] = []

    def fail_transport(req: httpx.Request) -> httpx.Response:
        http_calls.append(req)
        raise AssertionError("Transport must not run on credential mismatch or missing provider key.")

    with pytest.raises(BIError) as mismatch_error:
        OpenAICompatibleAdapter(
            "llama-3.3-70b-versatile",
            provider_id="groq",
            api_key_env="OPENAI_API_KEY",
            transport=httpx.MockTransport(fail_transport),
        )
    assert mismatch_error.value.code == "ENDPOINT_DENIED"
    assert http_calls == []

    groq_adapter = OpenAICompatibleAdapter(
        "llama-3.3-70b-versatile",
        provider_id="groq",
        transport=httpx.MockTransport(fail_transport),
    )
    assert groq_adapter.api_key_env == "GROQ_API_KEY"
    with pytest.raises(BIError) as missing_key_error:
        groq_adapter.invoke({"task": "test"}, strict_schema(Action), 100, 5.0)
    assert missing_key_error.value.code == "API_KEY_MISSING"
    assert "GROQ_API_KEY" in missing_key_error.value.message
    assert http_calls == []


@pytest.mark.parametrize(
    "bad_model",
    [
        "leak@example.test",
        "Bearer redact_token_1234",
    ],
)
def test_model_identifier_forbidden_text_rejected_before_key_or_transport(
    monkeypatch, bad_model
):
    monkeypatch.delenv("BI_ANALYST_LLM_BASE_URL", raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "dummy-api-key-for-offline-test")

    env_reads: list[str] = []
    real_getenv = __import__("os").getenv

    def tracking_getenv(name, default=None):
        env_reads.append(name)
        return real_getenv(name, default)

    monkeypatch.setattr("bi_analyst.provider.os.getenv", tracking_getenv)

    http_calls: list[httpx.Request] = []

    def fail_transport(req: httpx.Request) -> httpx.Response:
        http_calls.append(req)
        raise AssertionError("Transport must not run when model contains sensitive text.")

    with pytest.raises(BIError) as compat_error:
        OpenAICompatibleAdapter(
            bad_model,
            provider_id="openai",
            transport=httpx.MockTransport(fail_transport),
        )
    assert compat_error.value.code == "SENSITIVE_TEXT"

    with pytest.raises(BIError) as openai_error:
        OpenAIAdapter(
            bad_model,
            transport=httpx.MockTransport(fail_transport),
        )
    assert openai_error.value.code == "SENSITIVE_TEXT"

    assert "OPENAI_API_KEY" not in env_reads
    assert http_calls == []

    for ws_model in ("gpt-4o mini", "gpt-4o-mini\n"):
        with pytest.raises(BIError) as compat_ws:
            OpenAICompatibleAdapter(ws_model)
        assert compat_ws.value.code == "MODEL_REQUIRED"
        with pytest.raises(BIError) as openai_ws:
            OpenAIAdapter(ws_model)
        assert openai_ws.value.code == "MODEL_REQUIRED"


def test_interactive_question_label_tokenization_and_ambiguity_rejection(
    tmp_path, dataset, contract, request_spec
):
    engine = Analytics(dataset, contract)
    policy = build_interactive_policy(dataset.sha256, contract, live=False)

    # Hypothesis scenario naming "North" replaces raw label with Region:v0
    hyp_scenario = next(item for item in REPLAY_SCENARIOS if item["id"] == "hypothesis_revision")
    hyp_request = request_spec.model_copy(update={"question": hyp_scenario["question"]})
    hyp_builder = PayloadBuilder(engine, hyp_request, policy)
    hyp_builder.authorize_cloud()
    hyp_builder.authorize_reviewed_evaluation(
        endpoint=None, stage="analysis", model="deterministic-replay-v1"
    )
    hyp_payload = hyp_builder.build([])
    assert "Region:v0" in hyp_payload["task"]
    assert "North" not in json.dumps(hyp_payload)

    # Causal scenario naming "South" replaces raw label with Region:v1
    causal_scenario = next(item for item in REPLAY_SCENARIOS if item["id"] == "causal_abstention")
    causal_request = request_spec.model_copy(update={"question": causal_scenario["question"]})
    causal_builder = PayloadBuilder(engine, causal_request, policy)
    causal_builder.authorize_cloud()
    causal_builder.authorize_reviewed_evaluation(
        endpoint=None, stage="analysis", model="deterministic-replay-v1"
    )
    causal_payload = causal_builder.build([])
    assert "Region:v1" in causal_payload["task"]
    assert "South" not in json.dumps(causal_payload)

    # English indefinite article "A revenue comparison" stays intact, while "Product A" tokenizes
    article_request = request_spec.model_copy(
        update={"question": "A revenue comparison between January and February"}
    )
    article_builder = PayloadBuilder(engine, article_request, policy)
    article_builder.authorize_cloud()
    article_builder.authorize_reviewed_evaluation(
        endpoint=None, stage="analysis", model="deterministic-replay-v1"
    )
    article_payload = article_builder.build([])
    assert article_payload["task"] == "A revenue comparison between January and February"

    product_a_request = request_spec.model_copy(
        update={"question": "What changed for Product A between January and February?"}
    )
    product_a_builder = PayloadBuilder(engine, product_a_request, policy)
    product_a_builder.authorize_cloud()
    product_a_builder.authorize_reviewed_evaluation(
        endpoint=None, stage="analysis", model="deterministic-replay-v1"
    )
    product_a_payload = product_a_builder.build([])
    assert "Product:v0" in product_a_payload["task"]

    # ReplayAdapter(None) still routes tokenized "Did North drive..." via "region:v0"
    auto_store = RunStore(tmp_path / "auto-route-north-tokenized")
    auto_run_id = ingest_run(EXAMPLES / "sales.csv", contract, policy, auto_store)
    auto_report = AgentRunner(auto_store, ReplayAdapter(None)).run(auto_run_id, hyp_request)
    assert auto_report["status"] == "COMPLETED"
    assert {p["prediction_id"] for p in auto_report["predictions"]} == {"H1", "H2"}

    # Shared label across multiple dimensions raises AMBIGUOUS_LABEL_MENTION unless qualified
    shared_csv = tmp_path / "shared-labels.csv"
    shared_csv.write_text(
        "LineID,OrderID,OrderDate,CustomerID,Region,Channel,Revenue\n"
        "R1,O1,2026-01-05,C1,Direct,Direct,100\n"
        "R2,O2,2026-01-10,C2,North,Partner,200\n"
        "R3,O3,2026-02-05,C1,Direct,Direct,150\n"
        "R4,O4,2026-02-10,C2,North,Partner,180\n",
        encoding="utf-8",
    )
    shared_dataset = load_csv(shared_csv, DataPolicy())
    shared_contract = BusinessContract.model_validate(
        contract.model_dump(mode="json")
        | {"dimensions": {"Region": "Region", "Channel": "Channel"}}
    )
    shared_policy = build_interactive_policy(shared_dataset.sha256, shared_contract, live=False)
    shared_engine = Analytics(shared_dataset, shared_contract)

    ambiguous_request = request_spec.model_copy(
        update={
            "question": "How much did Direct change between January and February?",
            "dimensions": ["Region", "Channel"],
        }
    )
    ambiguous_builder = PayloadBuilder(shared_engine, ambiguous_request, shared_policy)
    with pytest.raises(BIError) as cloud_err:
        ambiguous_builder.authorize_cloud()
    assert cloud_err.value.code == "AMBIGUOUS_LABEL_MENTION"

    with pytest.raises(BIError) as eval_err:
        ambiguous_builder.authorize_reviewed_evaluation(
            endpoint=None, stage="analysis", model="deterministic-replay-v1"
        )
    assert eval_err.value.code == "AMBIGUOUS_LABEL_MENTION"

    qualified_request = request_spec.model_copy(
        update={
            "question": "How much did Channel Direct change between January and February?",
            "dimensions": ["Region", "Channel"],
        }
    )
    qualified_builder = PayloadBuilder(shared_engine, qualified_request, shared_policy)
    qualified_builder.authorize_cloud()
    qualified_builder.authorize_reviewed_evaluation(
        endpoint=None, stage="analysis", model="deterministic-replay-v1"
    )
    qualified_payload = qualified_builder.build([])
    assert "Channel:v0" in qualified_payload["task"]
    assert "Direct" not in json.dumps(qualified_payload)


def test_run_budget_ledger_enforces_cumulative_call_and_cost_caps_across_adapters(
    tmp_path, monkeypatch
):
    monkeypatch.delenv("BI_ANALYST_LLM_BASE_URL", raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "dummy-api-key-for-offline-test")

    # 1) Cumulative max_model_calls across separate Adapter instances sharing one ledger path
    calls_ledger_path = tmp_path / "run-calls" / "live_budget_ledger.json"
    http_calls = 0

    def ok_handler(_req: httpx.Request) -> httpx.Response:
        nonlocal http_calls
        http_calls += 1
        return _chat_completion_response(
            Action(kind="tool", tool="compare_periods", reason="budget check"),
            prompt_tokens=200,
            completion_tokens=50,
        )

    for expected_calls in (1, 2):
        ledger = RunBudgetLedger.open_or_create(
            calls_ledger_path,
            max_model_calls=2,
            max_cost_usd=1.0,
            input_usd_per_million=0.5,
            output_usd_per_million=1.5,
        )
        adapter = OpenAICompatibleAdapter(
            "gpt-4o-mini",
            provider_id="openai",
            transport=httpx.MockTransport(ok_handler),
            budget_ledger=ledger,
        )
        reply = adapter.invoke({"task": "check"}, strict_schema(Action), 100, 5.0)
        assert reply.input_tokens == 200
        assert ledger.calls_used == expected_calls

    assert http_calls == 2
    reloaded_state = json.loads(calls_ledger_path.read_text(encoding="utf-8"))
    assert reloaded_state["schema_version"] == "run-budget-v1"
    assert reloaded_state["calls_used"] == 2
    assert Decimal(reloaded_state["actual_cost_usd"]) == Decimal("0.00035")
    assert Decimal(reloaded_state["reserved_cost_usd"]) == Decimal("0.00035")

    # Third call across a fresh adapter instance is blocked BEFORE transport
    ledger3 = RunBudgetLedger.open_or_create(
        calls_ledger_path,
        max_model_calls=2,
        max_cost_usd=1.0,
        input_usd_per_million=0.5,
        output_usd_per_million=1.5,
    )
    adapter3 = OpenAICompatibleAdapter(
        "gpt-4o-mini",
        provider_id="openai",
        transport=httpx.MockTransport(ok_handler),
        budget_ledger=ledger3,
    )
    with pytest.raises(BIError) as call_cap_err:
        adapter3.invoke({"task": "check"}, strict_schema(Action), 100, 5.0)
    assert call_cap_err.value.code == "BUDGET_EXHAUSTED"
    assert http_calls == 2

    # Silently raising max_model_calls or max_cost_usd on an existing ledger is rejected
    with pytest.raises(BIError) as raised_calls_err:
        RunBudgetLedger.open_or_create(
            calls_ledger_path,
            max_model_calls=10,
            max_cost_usd=1.0,
            input_usd_per_million=0.5,
            output_usd_per_million=1.5,
        )
    assert raised_calls_err.value.code == "POLICY_CHANGED"

    with pytest.raises(BIError) as raised_cost_err:
        RunBudgetLedger.open_or_create(
            calls_ledger_path,
            max_model_calls=2,
            max_cost_usd=5.0,
            input_usd_per_million=0.5,
            output_usd_per_million=1.5,
        )
    assert raised_cost_err.value.code == "POLICY_CHANGED"

    # 2) Cumulative max_cost_usd enforced across adapters (even after failed/unreconciled call)
    cost_ledger_path = tmp_path / "run-cost" / "live_budget_ledger.json"
    cost_http_calls = 0

    def fail_500_handler(_req: httpx.Request) -> httpx.Response:
        nonlocal cost_http_calls
        cost_http_calls += 1
        return httpx.Response(500, json={"error": "server error"})

    cost_ledger_1 = RunBudgetLedger.open_or_create(
        cost_ledger_path,
        max_model_calls=10,
        max_cost_usd=0.02,
        input_usd_per_million=1.0,
        output_usd_per_million=100.0,
    )
    cost_adapter_1 = OpenAICompatibleAdapter(
        "gpt-4o-mini",
        provider_id="openai",
        transport=httpx.MockTransport(fail_500_handler),
        budget_ledger=cost_ledger_1,
    )
    # Worst case for 100 output tokens at $100/M is ~$0.01 + input bytes (~$0.008) <= $0.02
    with pytest.raises(BIError) as transient_err:
        cost_adapter_1.invoke({"task": "check"}, strict_schema(Action), 100, 5.0)
    assert transient_err.value.code == "PROVIDER_TRANSIENT"
    assert cost_http_calls == 1

    # Second call with a fresh adapter instance sees the cumulative reservation and aborts
    cost_ledger_2 = RunBudgetLedger.open_or_create(
        cost_ledger_path,
        max_model_calls=10,
        max_cost_usd=0.02,
        input_usd_per_million=1.0,
        output_usd_per_million=100.0,
    )
    cost_adapter_2 = OpenAICompatibleAdapter(
        "gpt-4o-mini",
        provider_id="openai",
        transport=httpx.MockTransport(fail_500_handler),
        budget_ledger=cost_ledger_2,
    )
    with pytest.raises(BIError) as cost_cap_err:
        cost_adapter_2.invoke({"task": "check"}, strict_schema(Action), 100, 5.0)
    assert cost_cap_err.value.code == "BUDGET_EXHAUSTED"
    assert cost_http_calls == 1


def test_question_tokenizer_handles_compare_a_with_b_and_multidim_a(
    tmp_path, dataset, contract, request_spec
):
    engine = Analytics(dataset, contract)
    policy = build_interactive_policy(dataset.sha256, contract, live=False)

    for raw_q, expected_task in (
        ("Compare A with B.", "Compare Product:v0 with Product:v1."),
        ("A vs B revenue", "Product:v0 vs Product:v1 revenue"),
    ):
        req = request_spec.model_copy(update={"question": raw_q})
        builder = PayloadBuilder(engine, req, policy)
        builder.authorize_cloud()
        builder.authorize_reviewed_evaluation(
            endpoint=None, stage="analysis", model="deterministic-replay-v1"
        )
        payload = builder.build([])
        assert payload["task"] == expected_task

    # Shared single-character label "A" across two dimensions still raises AMBIGUOUS_LABEL_MENTION
    shared_a_csv = tmp_path / "shared-a.csv"
    shared_a_csv.write_text(
        "LineID,OrderID,OrderDate,CustomerID,Region,Product,Revenue\n"
        "R1,O1,2026-01-05,C1,A,A,100\n"
        "R2,O2,2026-01-10,C2,B,B,200\n"
        "R3,O3,2026-02-05,C1,A,A,150\n"
        "R4,O4,2026-02-10,C2,B,B,180\n",
        encoding="utf-8",
    )
    shared_dataset = load_csv(shared_a_csv, DataPolicy())
    shared_policy = build_interactive_policy(shared_dataset.sha256, contract, live=False)
    shared_engine = Analytics(shared_dataset, contract)

    for ambig_q in (
        "A revenue comparison between January and February",
        "Compare A with B.",
    ):
        ambig_req = request_spec.model_copy(
            update={"question": ambig_q, "dimensions": ["Region", "Product"]}
        )
        ambig_builder = PayloadBuilder(shared_engine, ambig_req, shared_policy)
        with pytest.raises(BIError) as err:
            ambig_builder.authorize_cloud()
        assert err.value.code == "AMBIGUOUS_LABEL_MENTION"


def test_custom_base_url_forbidden_text_rejected_before_key_lookup(monkeypatch):
    monkeypatch.setenv("BI_ANALYST_LLM_BASE_URL", "https://llm.example.com/leak@example.test")
    monkeypatch.setenv("BI_ANALYST_API_KEY", "dummy-api-key-for-offline-test")

    key_reads: list[str] = []
    real_getenv = __import__("os").getenv

    def tracking_getenv(name, default=None):
        if name == "BI_ANALYST_API_KEY":
            key_reads.append(name)
        return real_getenv(name, default)

    monkeypatch.setattr("bi_analyst.provider.os.getenv", tracking_getenv)

    with pytest.raises(BIError) as avail_err:
        available_live_providers()
    assert avail_err.value.code == "SENSITIVE_TEXT"

    with pytest.raises(BIError) as resolve_err:
        resolve_live_provider("custom")
    assert resolve_err.value.code == "SENSITIVE_TEXT"

    with pytest.raises(BIError) as arg_err:
        resolve_live_provider(
            api_key_env="BI_ANALYST_API_KEY",
            base_url="https://api.openai.com/leak@example.test",
        )
    assert arg_err.value.code == "SENSITIVE_TEXT"

    with pytest.raises(BIError) as adapter_err:
        OpenAICompatibleAdapter(
            "gpt-4o-mini",
            provider_id="custom",
            transport=httpx.MockTransport(
                lambda _req: (_ for _ in ()).throw(AssertionError("Transport must not run"))
            ),
        )
    assert adapter_err.value.code == "SENSITIVE_TEXT"
    assert key_reads == []
