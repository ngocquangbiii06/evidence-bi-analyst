import concurrent.futures
import functools
import json
import re
import threading
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from bi_analyst import __version__
from bi_analyst.api import _verify_accepted_findings, create_app
from bi_analyst.contracts import ValidatedAnalysisArtifact
from bi_analyst.errors import BIError
from bi_analyst.provider import Action, OpenAICompatibleAdapter
from bi_analyst.store import RunStore


def _chat_completion_response(
    action: Action, *, prompt_tokens: int = 120, completion_tokens: int = 40
) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "id": "chatcmpl-api-offline-test",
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


def _assert_all_accepted_findings_valid(body: dict) -> None:
    registry = body["evidence_registry"]
    accepted = body["accepted_findings"]
    assert len(accepted) > 0
    for item in accepted:
        candidate = item["candidate"]
        validation = item["validation"]
        assert candidate["evidence_id"].startswith("EV_")
        assert candidate["evidence_id"] in registry
        assert validation["accepted"] is True
        assert validation["numerical"] == "passed"
        assert validation["evidence_linkage"] == "passed"
        assert validation["scope"] == "passed"
        assert validation["interpretation"] == "passed"


def test_health_endpoint(tmp_path):
    app = create_app(runtime_dir=tmp_path / "runtime")
    client = TestClient(app)

    response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {
        "status": "ok",
        "service": "evidence-bi-analyst",
        "version": __version__,
        "default_policy_mode": "local_only",
        "supported_modes": ["deterministic", "agent_replay", "agent_live"],
    }


def test_openapi_and_docs_metadata(tmp_path):
    app = create_app(runtime_dir=tmp_path / "runtime")
    client = TestClient(app)

    openapi_resp = client.get("/openapi.json")
    assert openapi_resp.status_code == 200
    spec = openapi_resp.json()

    assert spec["info"]["title"] == "Evidence-Driven AI BI Analyst API"
    assert "summary" in spec["info"]
    description = spec["info"]["description"]
    for token in (
        "aggregate_metric",
        "compare_periods",
        "breakdown_change",
        "finding_validation.py",
        "v0",
        "FORBIDDEN_TEXT",
        "tại sao",
    ):
        assert token in description

    tag_names = [tag["name"] for tag in spec["tags"]]
    assert {"System", "Interactive Runs", "Audit & Trace"}.issubset(tag_names)

    schemas = spec["components"]["schemas"]
    for model_name in (
        "HealthResponse",
        "DemoRunResponse",
        "AskResponse",
        "TraceResponse",
        "ErrorResponse",
    ):
        assert model_name in schemas

    ask_examples = spec["paths"]["/v1/runs/{run_id}/ask"]["post"]["requestBody"]["content"][
        "application/json"
    ]["examples"]
    assert {
        "deterministic",
        "full_breakdown",
        "hypothesis_revision",
        "causal_abstention",
    }.issubset(ask_examples.keys())
    assert "Try It Out Flow" in description
    assert "latest /ask" in spec["paths"]["/v1/runs/{run_id}/trace"]["get"]["summary"]

    docs_resp = client.get("/docs")
    assert docs_resp.status_code == 200
    assert "Evidence-Driven AI BI Analyst API" in docs_resp.text


def test_demo_run_deterministic_and_trace(tmp_path):
    app = create_app(runtime_dir=tmp_path / "runtime")
    client = TestClient(app)

    demo_resp = client.post("/v1/demo/runs")
    assert demo_resp.status_code == 200
    demo = demo_resp.json()
    run_id = demo["run_id"]
    assert demo["status"] == "READY"
    assert demo["contract_id"] == "synthetic-sales"
    assert demo["policy_mode"] == "interactive_agent"
    assert demo["external_llm_enabled"] is False
    assert demo["available_dimensions"] == ["Region", "Product"]
    assert demo["default_period_previous"] == {"start": "2026-01-01", "end": "2026-02-01"}
    assert demo["default_period_current"] == {"start": "2026-02-01", "end": "2026-03-01"}
    assert [s["id"] for s in demo["replay_scenarios"]] == [
        "full_breakdown",
        "hypothesis_revision",
        "causal_abstention",
    ]

    ask_resp = client.post(
        f"/v1/runs/{run_id}/ask",
        json={"mode": "deterministic"},
    )
    assert ask_resp.status_code == 200
    ask_body = ask_resp.json()
    assert ask_body["run_id"] == run_id
    assert ask_body["mode"] == "deterministic"
    assert ask_body["status"] == "COMPLETED"
    assert ask_body["sufficiency_status"] == "completed"
    assert ask_body["goal_disposition"] == "supported_descriptive"
    assert ask_body["obligations"]["missing"] == []
    assert ask_body["rejected_findings"] == []
    assert len(ask_body["steps"]) >= 3
    _assert_all_accepted_findings_valid(ask_body)

    trace_resp = client.get(f"/v1/runs/{run_id}/trace")
    assert trace_resp.status_code == 200
    trace = trace_resp.json()
    assert trace["run_id"] == run_id
    assert trace["mode"] == "deterministic"
    assert trace["status"] == "COMPLETED"
    assert trace["sufficiency_status"] == "completed"
    assert trace["goal_disposition"] == "supported_descriptive"
    assert trace["validated_analysis_fingerprint"] == ask_body["validated_analysis_fingerprint"]
    assert trace["root_evidence_ids"] == ask_body["root_evidence_ids"]
    assert trace["accepted_finding_ids"] == [
        item["candidate"]["finding_id"] for item in ask_body["accepted_findings"]
    ]
    assert trace["rejected_finding_ids"] == []
    assert trace["steps"] == ask_body["steps"]
    assert trace["investigation_trace"] == ask_body["investigation_trace"]


def test_agent_replay_full_breakdown(tmp_path):
    app = create_app(runtime_dir=tmp_path / "runtime")
    client = TestClient(app)

    run_id = client.post("/v1/demo/runs", json={}).json()["run_id"]
    ask_resp = client.post(
        f"/v1/runs/{run_id}/ask",
        json={
            "mode": "agent_replay",
            "replay_scenario": "full_breakdown",
            "question": (
                "What changed in revenue between January and February, "
                "and which region and product contributed most?"
            ),
        },
    )
    assert ask_resp.status_code == 200
    body = ask_resp.json()

    assert body["mode"] == "agent_replay"
    assert body["status"] == "COMPLETED"
    assert body["sufficiency_status"] == "completed"
    assert body["goal_disposition"] == "supported_descriptive"
    assert body["obligations"]["missing"] == []
    assert set(body["obligations"]["fulfilled"]) == set(body["obligations"]["required"])
    assert body["rejected_findings"] == []
    _assert_all_accepted_findings_valid(body)

    step_events = [step["event"] for step in body["steps"]]
    assert "tool_requested" in step_events
    assert "tool_completed" in step_events
    assert "finish" in step_events

    trace = client.get(f"/v1/runs/{run_id}/trace").json()
    assert trace["mode"] == "agent_replay"
    assert trace["validated_analysis_fingerprint"] == body["validated_analysis_fingerprint"]


def test_agent_replay_hypothesis_revision(tmp_path):
    app = create_app(runtime_dir=tmp_path / "runtime")
    client = TestClient(app)

    run_id = client.post("/v1/demo/runs").json()["run_id"]
    ask_resp = client.post(
        f"/v1/runs/{run_id}/ask",
        json={
            "mode": "agent_replay",
            "replay_scenario": "hypothesis_revision",
            "question": (
                "Did North drive the largest revenue change between January and February? "
                "Reconcile Region and Product."
            ),
        },
    )
    assert ask_resp.status_code == 200
    body = ask_resp.json()

    assert body["status"] == "COMPLETED"
    assert body["sufficiency_status"] == "completed"
    _assert_all_accepted_findings_valid(body)

    predictions = {item["prediction_id"]: item for item in body["predictions"]}
    assert set(predictions) == {"H1", "H2"}
    assert predictions["H1"]["status"] == "contradicted"
    assert predictions["H1"]["dimension"] == "Region"
    assert predictions["H1"]["label_token"] == "v0"
    assert predictions["H2"]["supersedes"] == "H1"
    assert predictions["H2"]["status"] == "supported_by_observation"
    assert predictions["H2"]["dimension"] == "Region"
    assert predictions["H2"]["label_token"] == "v1"

    steps = body["steps"]
    assert any(
        step["event"] == "prediction_proposed" and step["prediction_id"] == "H1"
        for step in steps
    )
    assert any(
        step["event"] == "prediction_checked"
        and step["prediction_id"] == "H1"
        and step["prediction_status"] == "contradicted"
        for step in steps
    )
    assert any(
        step["event"] == "prediction_proposed"
        and step["prediction_id"] == "H2"
        and step["supersedes"] == "H1"
        for step in steps
    )
    assert any(
        step["event"] == "prediction_checked"
        and step["prediction_id"] == "H2"
        and step["prediction_status"] == "supported_by_observation"
        and step["supersedes"] == "H1"
        for step in steps
    )

    trace = client.get(f"/v1/runs/{run_id}/trace").json()
    assert trace["predictions"] == body["predictions"]
    assert trace["validated_analysis_fingerprint"] == body["validated_analysis_fingerprint"]


@pytest.mark.parametrize(
    "causal_question",
    [
        "Why did revenue drop between January and February?",
        "Tại sao doanh thu khu vực South giảm mạnh trong tháng 2?",
    ],
)
def test_agent_replay_causal_abstention_en_and_vi(tmp_path, causal_question):
    app = create_app(runtime_dir=tmp_path / "runtime")
    client = TestClient(app)

    run_id = client.post("/v1/demo/runs").json()["run_id"]
    ask_resp = client.post(
        f"/v1/runs/{run_id}/ask",
        json={
            "mode": "agent_replay",
            "replay_scenario": "causal_abstention",
            "question": causal_question,
        },
    )
    assert ask_resp.status_code == 200
    body = ask_resp.json()

    assert body["status"] == "ABSTAINED"
    assert body["sufficiency_status"] == "abstained"
    assert body["goal_disposition"] == "unsupported_causal"
    assert body["accepted_findings"] == []
    assert len(body["rejected_findings"]) > 0
    assert any("causal" in item.lower() for item in body["limitations"])

    trace = client.get(f"/v1/runs/{run_id}/trace").json()
    assert trace["status"] == "ABSTAINED"
    assert trace["goal_disposition"] == "unsupported_causal"
    assert trace["accepted_finding_ids"] == []


@pytest.mark.parametrize(
    "sensitive_question,leaked_token",
    [
        ("Send revenue to leak@example.test", "leak@example.test"),
        ("Use Bearer redact_token_1234", "redact_token_1234"),
    ],
)
def test_sensitive_text_blocked_without_echoing_pii(tmp_path, sensitive_question, leaked_token):
    app = create_app(runtime_dir=tmp_path / "runtime")
    client = TestClient(app)

    run_id = client.post("/v1/demo/runs").json()["run_id"]
    for mode in ("agent_replay", "deterministic"):
        resp = client.post(
            f"/v1/runs/{run_id}/ask",
            json={"mode": mode, "question": sensitive_question},
        )
        assert resp.status_code == 422
        assert resp.json()["error"]["code"] == "SENSITIVE_TEXT"
        assert leaked_token not in resp.text


def test_validation_errors_never_echo_raw_input_or_pii(tmp_path):
    app = create_app(runtime_dir=tmp_path / "runtime")
    client = TestClient(app)

    run_id = client.post("/v1/demo/runs").json()["run_id"]

    # Empty question alongside PII in another field
    resp_empty = client.post(
        f"/v1/runs/{run_id}/ask",
        json={"question": "", "metric_id": "leak@example.test"},
    )
    assert resp_empty.status_code == 422
    body_empty = resp_empty.json()
    assert body_empty["error"]["code"] == "VALIDATION_ERROR"
    assert "leak@example.test" not in resp_empty.text
    for detail in body_empty["error"]["details"]:
        assert "input" not in detail

    # Invalid mode alongside PII in question and unknown key
    resp_bad_mode = client.post(
        f"/v1/runs/{run_id}/ask",
        json={
            "question": "Forward to leak@example.test with Bearer redact_token_1234",
            "mode": "not_a_mode",
            "leak@example.test": "Bearer redact_token_1234",
        },
    )
    assert resp_bad_mode.status_code == 422
    assert resp_bad_mode.json()["error"]["code"] == "VALIDATION_ERROR"
    assert "leak@example.test" not in resp_bad_mode.text
    assert "redact_token_1234" not in resp_bad_mode.text

    # Malformed JSON payload containing PII
    resp_malformed = client.post(
        f"/v1/runs/{run_id}/ask",
        content=b'{"question": "leak@example.test", "broken": ',
        headers={"content-type": "application/json"},
    )
    assert resp_malformed.status_code == 422
    assert resp_malformed.json()["error"]["code"] == "VALIDATION_ERROR"
    assert "leak@example.test" not in resp_malformed.text

    # Overlapping periods rejected cleanly
    resp_overlap = client.post(
        f"/v1/runs/{run_id}/ask",
        json={
            "question": "Compare revenue",
            "previous": {"start": "2026-01-01", "end": "2026-02-15"},
            "current": {"start": "2026-02-01", "end": "2026-03-01"},
        },
    )
    assert resp_overlap.status_code == 422
    assert resp_overlap.json()["error"]["code"] == "VALIDATION_ERROR"


def test_local_only_demo_blocks_agent_modes_even_with_env_keys(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "dummy-api-key-for-offline-test")
    monkeypatch.setenv("GROQ_API_KEY", "dummy-api-key-for-offline-test")

    app = create_app(runtime_dir=tmp_path / "runtime")

    def fail_factory(**_kwargs):
        raise AssertionError("Live adapter must never be constructed for local_only runs.")

    app.state.live_adapter_factory = fail_factory
    client = TestClient(app)

    demo_resp = client.post("/v1/demo/runs", json={"policy_mode": "local_only"})
    assert demo_resp.status_code == 200
    demo = demo_resp.json()
    assert demo["policy_mode"] == "local_only"
    assert demo["external_llm_enabled"] is False
    run_id = demo["run_id"]

    replay_resp = client.post(f"/v1/runs/{run_id}/ask", json={"mode": "agent_replay"})
    assert replay_resp.status_code == 403
    assert replay_resp.json()["error"]["code"] == "EGRESS_DENIED"

    live_resp = client.post(
        f"/v1/runs/{run_id}/ask",
        json={"mode": "agent_live", "model": "gpt-4o-mini"},
    )
    assert live_resp.status_code == 403
    assert live_resp.json()["error"]["code"] == "EGRESS_DENIED"

    live_no_model_resp = client.post(f"/v1/runs/{run_id}/ask", json={"mode": "agent_live"})
    assert live_no_model_resp.status_code == 403
    assert live_no_model_resp.json()["error"]["code"] == "EGRESS_DENIED"

    det_resp = client.post(f"/v1/runs/{run_id}/ask", json={"mode": "deterministic"})
    assert det_resp.status_code == 200
    assert det_resp.json()["status"] == "COMPLETED"


def test_agent_live_mock_transport_and_disabled_live_guard(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "dummy-api-key-for-offline-test")
    monkeypatch.setenv("GROQ_API_KEY", "dummy-api-key-for-offline-test")

    app = create_app(runtime_dir=tmp_path / "runtime")
    client = TestClient(app)

    # enable_live=False blocks agent_live with 403 EGRESS_DENIED
    offline_run = client.post(
        "/v1/demo/runs",
        json={"policy_mode": "interactive_agent", "enable_live": False},
    ).json()
    blocked = client.post(
        f"/v1/runs/{offline_run['run_id']}/ask",
        json={"mode": "agent_live", "model": "gpt-4o-mini"},
    )
    assert blocked.status_code == 403
    assert blocked.json()["error"]["code"] == "EGRESS_DENIED"

    # enable_live=True with non-HTTPS or unapproved base_url is rejected with 403 ENDPOINT_DENIED
    for bad_url in ("http://api.openai.com/v1", "https://evil.example/v1"):
        bad_url_resp = client.post(
            "/v1/demo/runs",
            json={
                "policy_mode": "interactive_agent",
                "enable_live": True,
                "base_url": bad_url,
            },
        )
        assert bad_url_resp.status_code == 403
        assert bad_url_resp.json()["error"]["code"] == "ENDPOINT_DENIED"

    # enable_live=True with injected httpx.MockTransport completes and validates findings
    outbound_payloads: list[str] = []

    def handler(http_request: httpx.Request) -> httpx.Response:
        body = json.loads(http_request.content)
        user_content = body["messages"][1]["content"]
        outbound_payloads.append(user_content)
        payload = json.loads(user_content)
        observations = payload["observations"]
        if not observations:
            action = Action(kind="tool", tool="compare_periods", reason="Compare overall revenue.")
        else:
            seen_dims = {
                obs["scope"].get("dimension")
                for obs in observations
                if obs["tool"] == "breakdown_change"
            }
            remaining = [d["id"] for d in payload["dimensions"] if d["id"] not in seen_dims]
            if remaining:
                action = Action(
                    kind="tool",
                    tool="breakdown_change",
                    dimension=remaining[0],
                    evidence_ids=[observations[0]["evidence_id"]],
                    reason=f"Break down by {remaining[0]}.",
                )
            else:
                action = Action(
                    kind="finish",
                    evidence_ids=[obs["evidence_id"] for obs in observations],
                    reason="All requested scopes verified.",
                )
        return _chat_completion_response(action, prompt_tokens=150, completion_tokens=35)

    app.state.live_adapter_factory = functools.partial(
        OpenAICompatibleAdapter,
        transport=httpx.MockTransport(handler),
    )

    live_demo = client.post(
        "/v1/demo/runs",
        json={
            "policy_mode": "interactive_agent",
            "enable_live": True,
            "provider_id": "groq",
            "base_url": "https://api.groq.com/openai/v1",
            "max_cost_usd": 0.50,
        },
    )
    assert live_demo.status_code == 200
    live_run = live_demo.json()
    assert live_run["external_llm_enabled"] is True

    ask_resp = client.post(
        f"/v1/runs/{live_run['run_id']}/ask",
        json={
            "mode": "agent_live",
            "provider_id": "groq",
            "model": "llama-3.3-70b-versatile",
        },
    )
    assert ask_resp.status_code == 200
    body = ask_resp.json()
    assert body["mode"] == "agent_live"
    assert body["status"] == "COMPLETED"
    assert body["usage"]["input_tokens"] == 600
    assert body["usage"]["output_tokens"] == 140
    _assert_all_accepted_findings_valid(body)

    assert len(outbound_payloads) == 4
    for raw_payload in outbound_payloads:
        for forbidden in ("North", "South", "OrderID", "CustomerID", "C001"):
            assert forbidden not in raw_payload

    trace = client.get(f"/v1/runs/{live_run['run_id']}/trace").json()
    assert trace["mode"] == "agent_live"
    assert trace["validated_analysis_fingerprint"] == body["validated_analysis_fingerprint"]

    # Provider 401 maps to 502 PROVIDER_REJECTED
    app.state.live_adapter_factory = functools.partial(
        OpenAICompatibleAdapter,
        transport=httpx.MockTransport(
            lambda _req: httpx.Response(401, json={"error": "unauthorized"})
        ),
    )
    rejected = client.post(
        f"/v1/runs/{live_run['run_id']}/ask",
        json={"mode": "agent_live", "provider_id": "groq", "model": "llama-3.3-70b-versatile"},
    )
    assert rejected.status_code == 502
    assert rejected.json()["error"]["code"] == "PROVIDER_REJECTED"

    # Missing API key maps to 400 API_KEY_MISSING
    for var in ("OPENAI_API_KEY", "BI_ANALYST_API_KEY", "GROQ_API_KEY", "GEMINI_API_KEY"):
        monkeypatch.delenv(var, raising=False)
    missing_key = client.post(
        f"/v1/runs/{live_run['run_id']}/ask",
        json={"mode": "agent_live", "provider_id": "groq", "model": "llama-3.3-70b-versatile"},
    )
    assert missing_key.status_code == 400
    assert missing_key.json()["error"]["code"] == "API_KEY_MISSING"


def test_unknown_run_id_and_trace_before_ask_return_404(tmp_path):
    app = create_app(runtime_dir=tmp_path / "runtime")
    client = TestClient(app)

    bad_ask = client.post("/v1/runs/not-a-hex-id/ask", json={"mode": "deterministic"})
    assert bad_ask.status_code == 404
    assert bad_ask.json()["error"]["code"] == "INVALID_RUN_ID"

    missing_ask = client.post(
        f"/v1/runs/{'0' * 32}/ask",
        json={"mode": "deterministic"},
    )
    assert missing_ask.status_code == 404
    assert missing_ask.json()["error"]["code"] == "RUN_UNAVAILABLE"

    bad_trace = client.get("/v1/runs/not-a-hex-id/trace")
    assert bad_trace.status_code == 404
    assert bad_trace.json()["error"]["code"] == "INVALID_RUN_ID"

    missing_trace = client.get(f"/v1/runs/{'0' * 32}/trace")
    assert missing_trace.status_code == 404
    assert missing_trace.json()["error"]["code"] == "RUN_UNAVAILABLE"

    run_id = client.post("/v1/demo/runs").json()["run_id"]
    early_trace = client.get(f"/v1/runs/{run_id}/trace")
    assert early_trace.status_code == 404
    assert early_trace.json()["error"]["code"] == "ARTIFACT_UNAVAILABLE"


def test_cross_mode_reask_isolation_and_domain_422_errors(tmp_path):
    app = create_app(runtime_dir=tmp_path / "runtime")
    client = TestClient(app)

    run_id = client.post("/v1/demo/runs").json()["run_id"]

    # First run hypothesis_revision replay, then re-ask in deterministic mode on the same run
    rep = client.post(
        f"/v1/runs/{run_id}/ask",
        json={"mode": "agent_replay", "replay_scenario": "hypothesis_revision"},
    )
    assert rep.status_code == 200
    assert len(rep.json()["predictions"]) == 2

    det = client.post(f"/v1/runs/{run_id}/ask", json={"mode": "deterministic"})
    assert det.status_code == 200
    det_body = det.json()
    assert det_body["mode"] == "deterministic"
    assert det_body["predictions"] == []

    trace = client.get(f"/v1/runs/{run_id}/trace").json()
    assert trace["mode"] == "deterministic"
    assert trace["predictions"] == []
    assert trace["validated_analysis_fingerprint"] == det_body["validated_analysis_fingerprint"]

    # Unknown metric & dimension return 422
    bad_metric = client.post(
        f"/v1/runs/{run_id}/ask",
        json={"mode": "deterministic", "metric_id": "Profit"},
    )
    assert bad_metric.status_code == 422
    assert bad_metric.json()["error"]["code"] == "UNKNOWN_METRIC"

    bad_dim = client.post(
        f"/v1/runs/{run_id}/ask",
        json={"mode": "deterministic", "dimensions": ["Channel"]},
    )
    assert bad_dim.status_code == 422
    assert bad_dim.json()["error"]["code"] == "UNKNOWN_DIMENSION"


def test_create_app_factory_default_uses_bi_analyst_runtime_env(tmp_path, monkeypatch):
    env_root = tmp_path / "env-runtime"
    monkeypatch.setenv("BI_ANALYST_RUNTIME", str(env_root))

    app = create_app()
    client = TestClient(app)

    demo = client.post("/v1/demo/runs").json()
    assert demo["status"] == "READY"
    assert (env_root / "runs" / demo["run_id"] / "manifest.json").is_file()


def test_verify_accepted_findings_rejects_missing_or_tampered_evidence(tmp_path):
    runtime_dir = tmp_path / "runtime"
    app = create_app(runtime_dir=runtime_dir)
    client = TestClient(app)

    run_id = client.post("/v1/demo/runs").json()["run_id"]
    ask_resp = client.post(
        f"/v1/runs/{run_id}/ask",
        json={"mode": "agent_replay", "replay_scenario": "full_breakdown"},
    )
    assert ask_resp.status_code == 200

    store = RunStore(root=runtime_dir, owner="api")
    artifact = ValidatedAnalysisArtifact.model_validate(
        store.read(run_id, "validated_analysis.json")
    )
    state = store.read(run_id, "agent_state.json")

    # Missing trusted_evidence_calls must fail independent finding_validation re-check
    with pytest.raises(BIError) as missing_ctx_err:
        _verify_accepted_findings(artifact, None)
    assert missing_ctx_err.value.code == "FINDING_VALIDATION_FAILED"

    # Tampered candidate delta must fail finding_validation numerical gate
    tampered_finding = artifact.findings[0].model_copy(
        update={
            "candidate": artifact.findings[0].candidate.model_copy(
                update={"delta_minor": artifact.findings[0].candidate.delta_minor + 999}
            )
        }
    )
    tampered_artifact = artifact.model_copy(
        update={"findings": [tampered_finding, *artifact.findings[1:]]}
    )
    with pytest.raises(BIError) as tampered_err:
        _verify_accepted_findings(tampered_artifact, state["trusted_evidence_calls"])
    assert tampered_err.value.code == "FINDING_VALIDATION_FAILED"


def test_unapproved_base_url_denied_before_credential_lookup_or_transport(tmp_path, monkeypatch):
    for var in ("OPENAI_API_KEY", "GROQ_API_KEY", "GEMINI_API_KEY", "BI_ANALYST_API_KEY"):
        monkeypatch.delenv(var, raising=False)

    app = create_app(runtime_dir=tmp_path / "runtime")

    def fail_factory(**_kwargs):
        raise AssertionError("Adapter factory must not be called for unapproved endpoints.")

    app.state.live_adapter_factory = fail_factory
    client = TestClient(app)

    bad_demo = client.post(
        "/v1/demo/runs",
        json={
            "policy_mode": "interactive_agent",
            "enable_live": True,
            "base_url": "https://evil.example/v1",
        },
    )
    assert bad_demo.status_code == 403
    assert bad_demo.json()["error"]["code"] == "ENDPOINT_DENIED"

    approved_demo = client.post(
        "/v1/demo/runs",
        json={
            "policy_mode": "interactive_agent",
            "enable_live": True,
            "provider_id": "openai",
        },
    )
    assert approved_demo.status_code == 200
    run_id = approved_demo.json()["run_id"]

    bad_ask = client.post(
        f"/v1/runs/{run_id}/ask",
        json={
            "mode": "agent_live",
            "model": "gpt-4o-mini",
            "base_url": "https://evil.example/v1",
        },
    )
    assert bad_ask.status_code == 403
    assert bad_ask.json()["error"]["code"] == "ENDPOINT_DENIED"

    mismatched_provider = client.post(
        f"/v1/runs/{run_id}/ask",
        json={
            "mode": "agent_live",
            "provider_id": "groq",
            "model": "llama-3.3-70b-versatile",
        },
    )
    assert mismatched_provider.status_code == 403
    assert mismatched_provider.json()["error"]["code"] == "ENDPOINT_DENIED"


def test_provider_credential_binding_rejects_missing_or_mismatched_env_var(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "dummy-api-key-for-offline-test")
    for var in ("GROQ_API_KEY", "GEMINI_API_KEY", "BI_ANALYST_API_KEY"):
        monkeypatch.delenv(var, raising=False)

    app = create_app(runtime_dir=tmp_path / "runtime")
    app.state.live_adapter_factory = functools.partial(
        OpenAICompatibleAdapter,
        transport=httpx.MockTransport(
            lambda _req: (_ for _ in ()).throw(AssertionError("Transport should not be invoked"))
        ),
    )
    client = TestClient(app)

    demo = client.post(
        "/v1/demo/runs",
        json={"policy_mode": "interactive_agent", "enable_live": True, "provider_id": "groq"},
    )
    assert demo.status_code == 200
    run_id = demo.json()["run_id"]

    missing_groq = client.post(
        f"/v1/runs/{run_id}/ask",
        json={"mode": "agent_live", "provider_id": "groq", "model": "llama-3.3-70b-versatile"},
    )
    assert missing_groq.status_code == 400
    assert missing_groq.json()["error"]["code"] == "API_KEY_MISSING"

    mismatched_env = client.post(
        f"/v1/runs/{run_id}/ask",
        json={
            "mode": "agent_live",
            "provider_id": "groq",
            "model": "llama-3.3-70b-versatile",
            "api_key_env": "OPENAI_API_KEY",
        },
    )
    assert mismatched_env.status_code == 403
    assert mismatched_env.json()["error"]["code"] == "ENDPOINT_DENIED"


def test_sensitive_model_or_base_url_blocked_with_422_without_echo(tmp_path):
    app = create_app(runtime_dir=tmp_path / "runtime")
    client = TestClient(app)
    run_id = client.post("/v1/demo/runs").json()["run_id"]

    bad_model = client.post(
        f"/v1/runs/{run_id}/ask",
        json={"mode": "agent_live", "model": "leak@example.test"},
    )
    assert bad_model.status_code == 422
    assert bad_model.json()["error"]["code"] == "SENSITIVE_TEXT"
    assert "leak@example.test" not in bad_model.text

    bad_url = client.post(
        f"/v1/runs/{run_id}/ask",
        json={"mode": "agent_live", "base_url": "https://leak@example.test/v1"},
    )
    assert bad_url.status_code == 422
    assert bad_url.json()["error"]["code"] == "SENSITIVE_TEXT"
    assert "leak@example.test" not in bad_url.text


def test_model_authored_prose_and_numeric_claims_never_leak_into_ask_or_trace(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("OPENAI_API_KEY", "dummy-api-key-for-offline-test")
    hallucinated = "Revenue rose 91%."

    def completing_handler(http_request: httpx.Request) -> httpx.Response:
        body = json.loads(http_request.content)
        payload = json.loads(body["messages"][1]["content"])
        observations = payload["observations"]
        if not observations:
            action = Action(
                kind="tool",
                tool="compare_periods",
                reason=hallucinated,
                hypothesis=hallucinated,
            )
        else:
            seen_dims = {
                obs["scope"].get("dimension")
                for obs in observations
                if obs["tool"] == "breakdown_change"
            }
            remaining = [d["id"] for d in payload["dimensions"] if d["id"] not in seen_dims]
            if remaining:
                action = Action(
                    kind="tool",
                    tool="breakdown_change",
                    dimension=remaining[0],
                    evidence_ids=[observations[0]["evidence_id"]],
                    reason=hallucinated,
                    hypothesis=hallucinated,
                )
            else:
                action = Action(
                    kind="finish",
                    evidence_ids=[obs["evidence_id"] for obs in observations],
                    reason=hallucinated,
                    hypothesis=hallucinated,
                )
        return _chat_completion_response(action, prompt_tokens=100, completion_tokens=30)

    app = create_app(runtime_dir=tmp_path / "runtime")
    app.state.live_adapter_factory = functools.partial(
        OpenAICompatibleAdapter,
        transport=httpx.MockTransport(completing_handler),
    )
    client = TestClient(app)

    run_id = client.post(
        "/v1/demo/runs",
        json={"policy_mode": "interactive_agent", "enable_live": True, "provider_id": "openai"},
    ).json()["run_id"]

    ask_resp = client.post(
        f"/v1/runs/{run_id}/ask",
        json={"mode": "agent_live", "provider_id": "openai", "model": "gpt-4o-mini"},
    )
    assert ask_resp.status_code == 200
    assert hallucinated not in ask_resp.text
    assert "91%" not in ask_resp.text
    steps = ask_resp.json()["steps"]
    assert any(s["reason"] == "Requested compare_periods." for s in steps)
    assert any(s["reason"] == "Requested breakdown_change on Region." for s in steps)
    assert any(
        s["event"] == "tool_completed" and s["reason"].startswith("Completed compare_periods (EV_")
        for s in steps
    )
    assert any(
        s["event"] == "finish"
        and s["reason"] == "Completed investigation citing verified root evidence."
        for s in steps
    )

    trace_resp = client.get(f"/v1/runs/{run_id}/trace")
    assert trace_resp.status_code == 200
    assert hallucinated not in trace_resp.text
    assert "91%" not in trace_resp.text

    # Also check Action(kind="ask") clarification text never exposes model-authored prose
    app.state.live_adapter_factory = functools.partial(
        OpenAICompatibleAdapter,
        transport=httpx.MockTransport(
            lambda _req: _chat_completion_response(
                Action(kind="ask", reason=f"{hallucinated} Please confirm scope."),
                prompt_tokens=90,
                completion_tokens=20,
            )
        ),
    )
    ask_clarify = client.post(
        f"/v1/runs/{run_id}/ask",
        json={"mode": "agent_live", "provider_id": "openai", "model": "gpt-4o-mini"},
    )
    assert ask_clarify.status_code == 200
    assert hallucinated not in ask_clarify.text
    assert "91%" not in ask_clarify.text
    clarify_body = ask_clarify.json()
    assert clarify_body["status"] == "NEEDS_INPUT"
    assert clarify_body["clarification_request"] == (
        "Semantic or scope clarification is required before quantitative conclusions can be finalized."
    )
    assert any(
        s["event"] == "ask"
        and s["reason"] == "Clarification requested on semantic or scope ambiguity."
        for s in clarify_body["steps"]
    )

    trace_clarify = client.get(f"/v1/runs/{run_id}/trace")
    assert trace_clarify.status_code == 200
    assert hallucinated not in trace_clarify.text
    assert "91%" not in trace_clarify.text


def test_cumulative_live_budget_ledger_persists_and_blocks_second_ask(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "dummy-api-key-for-offline-test")

    def costly_handler(http_request: httpx.Request) -> httpx.Response:
        body = json.loads(http_request.content)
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
            remaining = [d["id"] for d in payload["dimensions"] if d["id"] not in seen_dims]
            if remaining:
                action = Action(
                    kind="tool",
                    tool="breakdown_change",
                    dimension=remaining[0],
                    evidence_ids=[observations[0]["evidence_id"]],
                    reason=f"Break down by {remaining[0]}.",
                )
            else:
                action = Action(
                    kind="finish",
                    evidence_ids=[obs["evidence_id"] for obs in observations],
                    reason="Done.",
                )
        # 12_000 * 0.15/1e6 + 5_000 * 0.60/1e6 = $0.0048/call -> 4 calls = $0.0192
        return _chat_completion_response(action, prompt_tokens=12_000, completion_tokens=5_000)

    runtime_dir = tmp_path / "runtime"
    app = create_app(runtime_dir=runtime_dir)
    app.state.live_adapter_factory = functools.partial(
        OpenAICompatibleAdapter,
        transport=httpx.MockTransport(costly_handler),
    )
    client = TestClient(app)

    demo = client.post(
        "/v1/demo/runs",
        json={
            "policy_mode": "interactive_agent",
            "enable_live": True,
            "provider_id": "openai",
            "max_cost_usd": 0.021,
        },
    )
    assert demo.status_code == 200
    run_id = demo.json()["run_id"]

    first = client.post(
        f"/v1/runs/{run_id}/ask",
        json={"mode": "agent_live", "provider_id": "openai", "model": "gpt-4o-mini"},
    )
    assert first.status_code == 200
    assert first.json()["status"] == "COMPLETED"

    ledger_path = runtime_dir / "runs" / run_id / "live_budget_ledger.json"
    assert ledger_path.is_file()
    ledger_after_first = json.loads(ledger_path.read_text(encoding="utf-8"))
    assert ledger_after_first["calls_used"] == 4

    second = client.post(
        f"/v1/runs/{run_id}/ask",
        json={"mode": "agent_live", "provider_id": "openai", "model": "gpt-4o-mini"},
    )
    assert second.status_code == 400
    assert second.json()["error"]["code"] == "BUDGET_EXHAUSTED"


def test_concurrent_ask_calls_on_same_run_id_stay_consistent(tmp_path):
    app = create_app(runtime_dir=tmp_path / "runtime")
    with TestClient(app) as setup_client:
        run_id = setup_client.post("/v1/demo/runs").json()["run_id"]

    barrier = threading.Barrier(2)
    req_region = {
        "mode": "agent_replay",
        "replay_scenario": "full_breakdown",
        "question": "Compare Region revenue between January and February.",
        "dimensions": ["Region"],
    }
    req_product = {
        "mode": "agent_replay",
        "replay_scenario": "full_breakdown",
        "question": "Compare Product revenue between January and February.",
        "dimensions": ["Product"],
    }

    def worker(payload: dict) -> tuple[int, dict]:
        with TestClient(app) as worker_client:
            barrier.wait(timeout=10)
            resp = worker_client.post(f"/v1/runs/{run_id}/ask", json=payload)
            return resp.status_code, resp.json()

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        fut_region = pool.submit(worker, req_region)
        fut_product = pool.submit(worker, req_product)
        status_region, body_region = fut_region.result(timeout=60)
        status_product, body_product = fut_product.result(timeout=60)

    assert status_region == 200
    assert status_product == 200
    assert body_region["question"] == req_region["question"]
    assert body_product["question"] == req_product["question"]
    _assert_all_accepted_findings_valid(body_region)
    _assert_all_accepted_findings_valid(body_product)

    region_dims = {
        item["candidate"]["scope"]["dimension"]
        for item in body_region["accepted_findings"]
        if item["candidate"]["scope"]["dimension"] is not None
    }
    product_dims = {
        item["candidate"]["scope"]["dimension"]
        for item in body_product["accepted_findings"]
        if item["candidate"]["scope"]["dimension"] is not None
    }
    assert region_dims == {"Region"}
    assert product_dims == {"Product"}


def _dockerignore_rule_to_regex(pattern: str) -> re.Pattern[str]:
    cleaned = pattern.rstrip("/")
    if cleaned == "*":
        return re.compile(r"^.*$")
    parts: list[str] = ["^"]
    idx = 0
    length = len(cleaned)
    while idx < length:
        if cleaned.startswith("**/", idx):
            parts.append(r"(?:.+/)?")
            idx += 3
        elif cleaned.startswith("/**", idx):
            parts.append(r"(?:/.*)?")
            idx += 3
        elif cleaned.startswith("**", idx):
            parts.append(r".*")
            idx += 2
        elif cleaned[idx] == "*":
            parts.append(r"[^/]*")
            idx += 1
        elif cleaned[idx] == "?":
            parts.append(r"[^/]")
            idx += 1
        elif cleaned[idx] == "[":
            end = cleaned.find("]", idx + 1)
            if end != -1:
                parts.append(cleaned[idx : end + 1])
                idx = end + 1
            else:
                parts.append(re.escape(cleaned[idx]))
                idx += 1
        else:
            parts.append(re.escape(cleaned[idx]))
            idx += 1
    parts.append("$")
    return re.compile("".join(parts))


def _is_dockerignored(rules: list[tuple[bool, re.Pattern[str]]], rel_path: str) -> bool:
    ignored = False
    for negated, regex in rules:
        if regex.match(rel_path):
            ignored = not negated
    return ignored


def test_dockerignore_excludes_secrets_and_includes_required_runtime_files():
    dockerignore_path = Path(__file__).resolve().parents[1] / ".dockerignore"
    assert dockerignore_path.is_file()

    rules: list[tuple[bool, re.Pattern[str]]] = []
    for raw_line in dockerignore_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        negated = line.startswith("!")
        pattern = line[1:].strip() if negated else line
        rules.append((negated, _dockerignore_rule_to_regex(pattern)))

    must_exclude = [
        ".env",
        ".env.local",
        "src/.env",
        "examples/.env.production",
        "examples/.aws/credentials",
        "src/.pytest_cache/v/cache/nodeids",
        "src/bi_analyst/notes.txt",
        "server.key",
        "src/bi_analyst/private.key",
        "examples/nested/secret.key",
        "credentials.json",
        "src/credentials.json",
        "secrets.toml",
        ".streamlit/secrets.toml",
        ".streamlit/.env",
        "live_config.json",
        "examples/evaluation/live_config.json",
        "examples/evaluation/live_config.m5_01.json",
    ]
    for path in must_exclude:
        assert _is_dockerignored(rules, path), f"Expected .dockerignore to exclude {path}"

    must_include = [
        "src/bi_analyst/api.py",
        "examples/sales.csv",
        "examples/business_config.json",
        "examples/evaluation/acceptance_manifest.json",
        "examples/evaluation/live_config.example.json",
        "examples/evaluation/fixtures/offsetting.csv",
        ".streamlit/config.toml",
    ]
    for path in must_include:
        assert not _is_dockerignored(rules, path), f"Expected .dockerignore to include {path}"


def test_custom_base_url_sensitive_text_rejected_in_demo_and_ask(tmp_path, monkeypatch):
    monkeypatch.setenv("BI_ANALYST_API_KEY", "dummy-api-key-for-offline-test")

    app = create_app(runtime_dir=tmp_path / "runtime")
    client = TestClient(app)

    monkeypatch.setenv("BI_ANALYST_LLM_BASE_URL", "https://llm.example.com/v1")
    seeded = client.post(
        "/v1/demo/runs",
        json={"policy_mode": "interactive_agent", "enable_live": True, "provider_id": "custom"},
    )
    assert seeded.status_code == 200
    run_id = seeded.json()["run_id"]

    monkeypatch.setenv("BI_ANALYST_LLM_BASE_URL", "https://llm.example.com/leak@example.test")
    bad_demo = client.post(
        "/v1/demo/runs",
        json={"policy_mode": "interactive_agent", "enable_live": True, "provider_id": "custom"},
    )
    assert bad_demo.status_code == 422
    assert bad_demo.json()["error"]["code"] == "SENSITIVE_TEXT"
    assert "leak@example.test" not in bad_demo.text

    bad_ask = client.post(
        f"/v1/runs/{run_id}/ask",
        json={"mode": "agent_live", "provider_id": "custom", "model": "gpt-4o-mini"},
    )
    assert bad_ask.status_code == 422
    assert bad_ask.json()["error"]["code"] == "SENSITIVE_TEXT"
    assert "leak@example.test" not in bad_ask.text

