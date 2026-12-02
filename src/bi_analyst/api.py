"""FastAPI microservice exposing bounded, evidence-validated BI investigations."""

from __future__ import annotations

import hashlib
import os
from datetime import date
from pathlib import Path
from typing import Any, Callable, Literal, Self

from fastapi import Body, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import Field, ValidationError, model_validator

from . import __version__
from .contracts import (
    AnalysisObligations,
    AnalysisRequest,
    AnalysisTraceEvent,
    AnalysisUsage,
    ArtifactFinding,
    BusinessContract,
    DataPolicy,
    GoalDisposition,
    Period,
    Schema,
    SufficiencyStatus,
    TrustedEvidenceCall,
    ValidatedAnalysisArtifact,
)
from .data import read_csv_bytes
from .errors import BIError
from .finding_validation import trusted_analysis_context, validate_candidate_findings
from .provider import OpenAICompatibleAdapter, _validate_https_base_url
from .replay_fixtures import REPLAY_SCENARIOS, ReplayAdapter
from .runtime import AgentRunner
from .security import FORBIDDEN_TEXT, build_interactive_policy
from .store import RunStore
from .workflow import analyze_deterministic, ingest_run

_API_TITLE = "Evidence-Driven AI BI Analyst API"
_API_SUMMARY = (
    "Bounded BI investigation microservice with deterministic evidence validation, "
    "opaque egress tokenization, and causal abstention."
)
_API_DESCRIPTION = """
Interactive microservice wrapper around the deterministic Evidence-Driven AI BI Analyst engine.

### Trust & Safety Architecture
1. **Three deterministic read-only tools only:** All numbers are computed outside the LLM by
   `aggregate_metric`, `compare_periods`, and `breakdown_change`. The model never calculates values.
2. **Independent 4-gate `finding_validation.py` verification:** Every published finding is verified
   across `numerical`, `evidence_linkage`, `scope`, and `interpretation` gates against immutable
   `EV_...` evidence records.
3. **Opaque egress tokenization & PII blocking:** Outbound payloads replace raw dimension labels
   with opaque tokens (`v0`, `v1`, ...) and block sensitive patterns via `FORBIDDEN_TEXT`. Default
   policy mode remains `local_only` (zero network egress).
4. **English / Vietnamese causal abstention:** Causal questions (`why`, `cause`, `tại sao`,
   `vì sao`, `nguyên nhân`, `lý do`) deterministically abstain with `goal_disposition="unsupported_causal"`
   and zero accepted root findings.
""".strip()

_OPENAPI_TAGS = [
    {
        "name": "System",
        "description": "Service liveness, default egress policy mode, and supported execution modes.",
    },
    {
        "name": "Interactive Runs",
        "description": "Seed synthetic demo runs and execute deterministic, replay, or live bounded investigations.",
    },
    {
        "name": "Audit & Trace",
        "description": "Inspect immutable validated analysis artifacts, structured step traces, and hypothesis ledgers.",
    },
]

_DEFAULT_PREVIOUS_PERIOD = Period(start=date(2026, 1, 1), end=date(2026, 2, 1))
_DEFAULT_CURRENT_PERIOD = Period(start=date(2026, 2, 1), end=date(2026, 3, 1))

_BI_ERROR_STATUS: dict[str, int] = {
    # 404 Not Found
    "INVALID_RUN_ID": 404,
    "RUN_UNAVAILABLE": 404,
    "ARTIFACT_UNAVAILABLE": 404,
    "ARTIFACT_MISSING": 404,
    # 422 Unprocessable Entity
    "SENSITIVE_TEXT": 422,
    "UNKNOWN_DIMENSION": 422,
    "INVALID_FILTER": 422,
    "UNKNOWN_METRIC": 422,
    "SEMANTICS_UNCONFIRMED": 422,
    "UNKNOWN_REPLAY_SCENARIO": 422,
    # 403 Forbidden
    "EGRESS_DENIED": 403,
    "DATA_CLASS_DENIED": 403,
    "DATASET_NOT_APPROVED": 403,
    "ENDPOINT_DENIED": 403,
    "STAGE_DENIED": 403,
    "METRIC_DENIED": 403,
    "DIMENSION_DENIED": 403,
    "EVALUATION_NOT_APPROVED": 403,
    "ACCESS_DENIED": 403,
    # 400 Bad Request
    "API_KEY_MISSING": 400,
    "MODEL_REQUIRED": 400,
    "BUDGET_REQUIRED": 400,
    "BUDGET_EXHAUSTED": 400,
    "PAYLOAD_LIMIT": 400,
    # 502 Bad Gateway
    "PROVIDER_TRANSIENT": 502,
    "PROVIDER_REJECTED": 502,
    "PROVIDER_FORMAT": 502,
    "PROVIDER_REFUSED_OR_INCOMPLETE": 502,
    "RESPONSE_LIMIT": 502,
}

_STATUS_BY_SUFFICIENCY: dict[str, str] = {
    "completed": "COMPLETED",
    "partial": "PARTIAL",
    "abstained": "ABSTAINED",
    "needs_input": "NEEDS_INPUT",
}

_STATUS_BY_EXECUTION: dict[str, str] = {
    "failed": "FAILED",
    "cancelled": "CANCELLED",
    "expired": "EXPIRED",
}

_VALID_TOOLS = frozenset({"aggregate_metric", "compare_periods", "breakdown_change"})

_REPLAY_SCENARIO_MAP = {item["id"]: item for item in REPLAY_SCENARIOS}

_ASK_OPENAPI_EXAMPLES: dict[str, dict[str, Any]] = {
    "full_breakdown": {
        "summary": "Full Revenue Breakdown (Offline Replay)",
        "description": _REPLAY_SCENARIO_MAP["full_breakdown"]["description"],
        "value": {
            "question": _REPLAY_SCENARIO_MAP["full_breakdown"]["question"],
            "mode": "agent_replay",
            "replay_scenario": "full_breakdown",
            "metric_id": "Revenue",
            "previous": {"start": "2026-01-01", "end": "2026-02-01"},
            "current": {"start": "2026-02-01", "end": "2026-03-01"},
            "dimensions": ["Region", "Product"],
        },
    },
    "hypothesis_revision": {
        "summary": "Contradicted Hypothesis Revision H1 -> H2 (Offline Replay)",
        "description": _REPLAY_SCENARIO_MAP["hypothesis_revision"]["description"],
        "value": {
            "question": _REPLAY_SCENARIO_MAP["hypothesis_revision"]["question"],
            "mode": "agent_replay",
            "replay_scenario": "hypothesis_revision",
            "metric_id": "Revenue",
            "previous": {"start": "2026-01-01", "end": "2026-02-01"},
            "current": {"start": "2026-02-01", "end": "2026-03-01"},
            "dimensions": ["Region", "Product"],
        },
    },
    "causal_abstention": {
        "summary": "Causal Abstention EN / VI (Offline Replay)",
        "description": _REPLAY_SCENARIO_MAP["causal_abstention"]["description"],
        "value": {
            "question": _REPLAY_SCENARIO_MAP["causal_abstention"]["question"],
            "mode": "agent_replay",
            "replay_scenario": "causal_abstention",
            "metric_id": "Revenue",
            "previous": {"start": "2026-01-01", "end": "2026-02-01"},
            "current": {"start": "2026-02-01", "end": "2026-03-01"},
            "dimensions": ["Region", "Product"],
        },
    },
}


class ValidationErrorDetail(Schema):
    loc: list[str] = Field(default_factory=list)
    msg: str
    type: str


class ErrorBody(Schema):
    code: str
    message: str
    details: list[ValidationErrorDetail] = Field(default_factory=list)


class ErrorResponse(Schema):
    error: ErrorBody


class HealthResponse(Schema):
    status: Literal["ok"] = "ok"
    service: Literal["evidence-bi-analyst"] = "evidence-bi-analyst"
    version: str
    default_policy_mode: Literal["local_only"] = "local_only"
    supported_modes: list[Literal["deterministic", "agent_replay", "agent_live"]]


class ReplayScenarioInfo(Schema):
    id: str
    title: str
    description: str
    question: str


class DemoRunRequest(Schema):
    policy_mode: Literal["interactive_agent", "local_only"] = "interactive_agent"
    enable_live: bool = False
    base_url: str = "https://api.openai.com/v1"
    max_cost_usd: float = Field(default=0.50, gt=0, le=10)


class DemoRunResponse(Schema):
    run_id: str
    status: str
    dataset_hash: str
    contract_id: str
    policy_mode: Literal["local_only", "demo_cloud", "restricted_cloud", "interactive_agent"]
    external_llm_enabled: bool
    available_dimensions: list[str]
    default_period_previous: Period
    default_period_current: Period
    replay_scenarios: list[ReplayScenarioInfo]


class AskRequest(Schema):
    question: str = Field(
        default=(
            "What changed in revenue between January and February, "
            "and which region and product contributed most?"
        ),
        min_length=1,
        max_length=2000,
    )
    mode: Literal["deterministic", "agent_replay", "agent_live"] = "agent_replay"
    replay_scenario: Literal["full_breakdown", "hypothesis_revision", "causal_abstention"] | None = (
        None
    )
    metric_id: str = "Revenue"
    previous: Period = Field(default_factory=lambda: Period(start=date(2026, 1, 1), end=date(2026, 2, 1)))
    current: Period = Field(default_factory=lambda: Period(start=date(2026, 2, 1), end=date(2026, 3, 1)))
    dimensions: list[str] = Field(default_factory=lambda: ["Region", "Product"], max_length=20)
    filters: dict[str, list[str | None]] = Field(default_factory=dict, max_length=20)
    model: str | None = None
    base_url: str | None = None
    api_key_env: str = Field(default="OPENAI_API_KEY", pattern=r"^[A-Z][A-Z0-9_]{1,63}$")

    @model_validator(mode="after")
    def validate_request_bounds(self) -> Self:
        if not self.question.strip():
            raise ValueError("Question must not be blank.")
        if max(self.previous.start, self.current.start) < min(self.previous.end, self.current.end):
            raise ValueError("Comparison periods must not overlap.")
        if len(set(self.dimensions)) != len(self.dimensions):
            raise ValueError("Requested dimensions must be unique.")
        return self


class PredictionRecord(Schema):
    prediction_id: str = Field(pattern=r"^H[1-9][0-9]{0,2}$")
    dimension: str
    label_token: str
    expected: Literal["decline", "increase", "largest_absolute_change"]
    supersedes: str | None = None
    filters: dict[str, list[str | None]] = Field(default_factory=dict)
    status: Literal["proposed", "supported_by_observation", "contradicted", "inconclusive"]
    evidence_ids: list[str] = Field(default_factory=list)
    validation: str


class TraceStep(Schema):
    step_index: int = Field(ge=1)
    event: str
    tool: Literal["aggregate_metric", "compare_periods", "breakdown_change"] | None = None
    reason: str | None = None
    hypothesis: str | None = None
    prediction_id: str | None = None
    prediction_status: str | None = None
    supersedes: str | None = None
    evidence_ids: list[str] = Field(default_factory=list)
    finding_ids: list[str] = Field(default_factory=list)


class AskResponse(Schema):
    run_id: str
    mode: Literal["deterministic", "agent_replay", "agent_live", "test_adapter"]
    status: str
    sufficiency_status: SufficiencyStatus | None
    goal_disposition: GoalDisposition
    question: str
    root_evidence_ids: list[str]
    evidence_registry: dict[str, dict[str, Any]]
    findings: list[ArtifactFinding]
    accepted_findings: list[ArtifactFinding]
    rejected_findings: list[ArtifactFinding]
    predictions: list[PredictionRecord]
    steps: list[TraceStep]
    investigation_trace: list[AnalysisTraceEvent]
    obligations: AnalysisObligations
    limitations: list[str]
    clarification_request: str | None
    usage: AnalysisUsage
    validated_analysis_fingerprint: str


class TraceResponse(Schema):
    run_id: str
    mode: Literal["deterministic", "agent_replay", "agent_live", "test_adapter"]
    status: str
    sufficiency_status: SufficiencyStatus | None
    goal_disposition: GoalDisposition
    predictions: list[PredictionRecord]
    steps: list[TraceStep]
    investigation_trace: list[AnalysisTraceEvent]
    root_evidence_ids: list[str]
    accepted_finding_ids: list[str]
    rejected_finding_ids: list[str]
    limitations: list[str]
    usage: AnalysisUsage
    validated_analysis_fingerprint: str


_ERROR_RESPONSES: dict[int | str, dict[str, Any]] = {
    400: {"model": ErrorResponse, "description": "Bad request, missing key/model, or budget limit."},
    403: {"model": ErrorResponse, "description": "Policy, egress, endpoint, or scope authorization denied."},
    404: {"model": ErrorResponse, "description": "Run identifier or artifact not found."},
    422: {"model": ErrorResponse, "description": "Validation failure, sensitive PII text, or domain error."},
    502: {"model": ErrorResponse, "description": "Upstream provider transport, rejection, or format error."},
}


def _examples_dir() -> Path:
    configured = os.getenv("BI_ANALYST_EXAMPLES_DIR")
    if configured:
        candidate = Path(configured)
        if candidate.is_dir():
            return candidate
    repo_examples = Path(__file__).resolve().parents[2] / "examples"
    if repo_examples.is_dir():
        return repo_examples
    cwd_examples = Path.cwd() / "examples"
    if cwd_examples.is_dir():
        return cwd_examples
    raise BIError("EXAMPLES_UNAVAILABLE", "Synthetic demo examples directory is unavailable.")


def _safe_message(message: str, fallback: str = "Request failed safely.") -> str:
    if not message or FORBIDDEN_TEXT.search(message):
        return fallback
    return message


def _safe_optional_text(value: object) -> str | None:
    if not isinstance(value, str) or not value:
        return None
    if FORBIDDEN_TEXT.search(value):
        return "[redacted]"
    return value


def _sanitize_validation_errors(errors: list[dict[str, Any]]) -> list[dict[str, Any]]:
    details: list[dict[str, Any]] = []
    for item in errors:
        raw_loc = item.get("loc", ())
        safe_loc = [
            "[redacted]" if FORBIDDEN_TEXT.search(str(part)) else str(part)
            for part in raw_loc
        ]
        raw_msg = str(item.get("msg", "Invalid request field."))
        safe_msg = _safe_message(raw_msg, fallback="Invalid request field.")
        err_type = str(item.get("type", "validation_error"))
        details.append({"loc": safe_loc, "msg": safe_msg, "type": err_type})
    return details


def _check_ask_sensitive_text(ask: AskRequest) -> None:
    if FORBIDDEN_TEXT.search(ask.question):
        raise BIError(
            "SENSITIVE_TEXT",
            "Question contains potentially sensitive content; redact it locally.",
        )
    if FORBIDDEN_TEXT.search(ask.metric_id) or any(
        FORBIDDEN_TEXT.search(dim) for dim in ask.dimensions
    ):
        raise BIError(
            "SENSITIVE_TEXT",
            "Request contains potentially sensitive content; redact it locally.",
        )
    for dim, values in ask.filters.items():
        if FORBIDDEN_TEXT.search(dim) or any(
            isinstance(value, str) and FORBIDDEN_TEXT.search(value) for value in values
        ):
            raise BIError(
                "SENSITIVE_TEXT",
                "Request filters contain potentially sensitive content; redact them locally.",
            )


def _artifact_status(artifact: ValidatedAnalysisArtifact) -> str:
    if artifact.execution_status == "succeeded":
        if artifact.sufficiency_status is None:
            raise BIError("INVALID_ARTIFACT", "Succeeded artifact is missing sufficiency status.")
        return _STATUS_BY_SUFFICIENCY[artifact.sufficiency_status]
    return _STATUS_BY_EXECUTION[artifact.execution_status]


def _resolve_api_mode(
    artifact: ValidatedAnalysisArtifact,
    agent_state: dict[str, Any] | None,
) -> Literal["deterministic", "agent_replay", "agent_live", "test_adapter"]:
    if artifact.mode == "deterministic":
        return "deterministic"
    if artifact.mode == "live_agent":
        return "agent_live"
    if agent_state is not None and agent_state.get("adapter") == "replay":
        return "agent_replay"
    return "test_adapter"


def _load_matching_agent_state(
    store: RunStore,
    run_id: str,
    artifact: ValidatedAnalysisArtifact,
) -> dict[str, Any] | None:
    if artifact.mode == "deterministic":
        return None
    try:
        raw_state = store.read(run_id, "agent_state.json")
    except BIError as error:
        if error.code == "ARTIFACT_UNAVAILABLE":
            return None
        raise
    if not isinstance(raw_state, dict):
        return None
    snapshot = raw_state.get("snapshot")
    if isinstance(snapshot, dict) and snapshot.get("request") == artifact.root_request_fingerprint:
        return raw_state
    return None


def _load_trusted_evidence_calls(
    store: RunStore,
    run_id: str,
    artifact: ValidatedAnalysisArtifact,
    agent_state: dict[str, Any] | None,
) -> dict[str, Any] | None:
    if artifact.mode == "deterministic":
        try:
            raw_exec = store.read(run_id, "deterministic_execution.json")
        except BIError:
            return None
        if isinstance(raw_exec, dict):
            calls = raw_exec.get("trusted_evidence_calls")
            if isinstance(calls, dict):
                return calls
        return None
    if agent_state is None:
        return None
    calls = agent_state.get("trusted_evidence_calls")
    if not isinstance(calls, dict):
        return None
    conflicts = set(agent_state.get("trusted_evidence_conflicts") or [])
    if not conflicts:
        return calls
    return {eid: call for eid, call in calls.items() if eid not in conflicts}


def _verify_accepted_findings(
    artifact: ValidatedAnalysisArtifact,
    trusted_evidence_calls: dict[str, Any] | None,
) -> tuple[list[ArtifactFinding], list[ArtifactFinding]]:
    accepted = [record for record in artifact.findings if record.validation.accepted]
    rejected = [record for record in artifact.findings if not record.validation.accepted]
    if [record.candidate.finding_id for record in accepted] != artifact.accepted_finding_ids:
        raise BIError(
            "FINDING_VALIDATION_FAILED",
            "Accepted finding IDs do not match validated artifact verdicts.",
        )
    for record in accepted:
        v = record.validation
        if not (
            v.accepted is True
            and v.numerical == "passed"
            and v.evidence_linkage == "passed"
            and v.scope == "passed"
            and v.interpretation == "passed"
            and record.candidate.evidence_id in artifact.evidence_registry
        ):
            raise BIError(
                "FINDING_VALIDATION_FAILED",
                "Accepted finding did not satisfy all four finding validation gates.",
            )
    if accepted:
        if not isinstance(trusted_evidence_calls, dict):
            raise BIError(
                "FINDING_VALIDATION_FAILED",
                "Trusted evidence call context is unavailable for finding validation.",
            )
        try:
            checked_calls = {
                eid: TrustedEvidenceCall.model_validate(call)
                for eid, call in trusted_evidence_calls.items()
            }
            context = trusted_analysis_context(
                artifact.dataset_hash,
                artifact.confirmed_contract_snapshot,
                artifact.root_request,
                checked_calls,
            )
        except (ValidationError, TypeError, ValueError):
            raise BIError(
                "FINDING_VALIDATION_FAILED",
                "Trusted analysis context failed validation during finding verification.",
            ) from None
        rechecked = validate_candidate_findings(
            [record.candidate for record in accepted],
            list(artifact.evidence_registry.values()),
            context,
        )
        if len(rechecked) != len(accepted):
            raise BIError(
                "FINDING_VALIDATION_FAILED",
                "Independent finding validation count mismatch.",
            )
        for record, fresh in zip(accepted, rechecked):
            fresh_v = fresh.get("validation", {})
            if not (
                fresh_v.get("accepted") is True
                and fresh_v.get("numerical") == "passed"
                and fresh_v.get("evidence_linkage") == "passed"
                and fresh_v.get("scope") == "passed"
                and fresh_v.get("interpretation") == "passed"
                and record.candidate.evidence_id in artifact.evidence_registry
            ):
                raise BIError(
                    "FINDING_VALIDATION_FAILED",
                    "Accepted finding failed independent finding_validation re-check.",
                )
    return accepted, rejected


def _parse_predictions(agent_state: dict[str, Any] | None) -> list[PredictionRecord]:
    if agent_state is None:
        return []
    raw_predictions = agent_state.get("predictions")
    if not isinstance(raw_predictions, list):
        return []
    return [PredictionRecord.model_validate(item) for item in raw_predictions]


def _build_steps(
    artifact: ValidatedAnalysisArtifact,
    agent_state: dict[str, Any] | None,
    predictions: list[PredictionRecord],
) -> list[TraceStep]:
    findings_by_evidence: dict[str, list[str]] = {}
    for record in artifact.findings:
        findings_by_evidence.setdefault(record.candidate.evidence_id, []).append(
            record.candidate.finding_id
        )

    def _findings_for(eids: list[str]) -> list[str]:
        collected: list[str] = []
        for eid in eids:
            collected.extend(findings_by_evidence.get(eid, []))
        return list(dict.fromkeys(collected))

    predictions_by_id = {pred.prediction_id: pred for pred in predictions}
    steps: list[TraceStep] = []

    if agent_state is not None and isinstance(agent_state.get("trace"), list):
        for entry in agent_state["trace"]:
            if not isinstance(entry, dict):
                continue
            event_name = str(entry.get("event") or "unknown")
            raw_tool = entry.get("tool")
            tool = raw_tool if raw_tool in _VALID_TOOLS else None

            raw_single_eid = entry.get("evidence_id")
            if isinstance(raw_single_eid, str) and raw_single_eid in artifact.evidence_registry:
                evidence_ids = [raw_single_eid]
            else:
                evidence_ids = [
                    eid
                    for eid in (entry.get("evidence_ids") or [])
                    if isinstance(eid, str) and eid in artifact.evidence_registry
                ]

            prediction_id = (
                entry.get("prediction_id")
                if isinstance(entry.get("prediction_id"), str)
                else None
            )
            supersedes = (
                entry.get("supersedes")
                if isinstance(entry.get("supersedes"), str)
                else (
                    predictions_by_id[prediction_id].supersedes
                    if prediction_id in predictions_by_id
                    else None
                )
            )
            prediction_status: str | None = None
            if event_name == "prediction_checked" and isinstance(entry.get("status"), str):
                prediction_status = entry["status"]
            elif event_name == "prediction_proposed":
                prediction_status = "proposed"

            reason = _safe_optional_text(entry.get("reason"))
            if reason is None:
                if event_name == "ask" and artifact.clarification_request:
                    reason = _safe_optional_text(artifact.clarification_request)
                elif isinstance(entry.get("code"), str):
                    reason = _safe_optional_text(entry["code"])
                elif event_name == "prediction_proposed" and prediction_id:
                    reason = (
                        f"Revised prediction {prediction_id} superseding {supersedes}."
                        if supersedes
                        else f"Proposed prediction {prediction_id}."
                    )
                elif event_name == "prediction_checked" and prediction_id:
                    reason = f"Checked prediction {prediction_id}: {prediction_status}."
                elif event_name == "tool_completed" and tool:
                    reason = f"Completed {tool}."
                elif event_name == "finish":
                    reason = "Finished investigation with cited evidence."

            steps.append(
                TraceStep(
                    step_index=len(steps) + 1,
                    event=event_name,
                    tool=tool,
                    reason=reason,
                    hypothesis=_safe_optional_text(entry.get("hypothesis")),
                    prediction_id=prediction_id,
                    prediction_status=prediction_status,
                    supersedes=supersedes,
                    evidence_ids=evidence_ids,
                    finding_ids=_findings_for(evidence_ids),
                )
            )
        return steps

    for trace_event in artifact.investigation_trace:
        reason: str | None = None
        if trace_event.tool == "compare_periods":
            reason = "Deterministic overall period comparison."
        elif trace_event.tool == "breakdown_change":
            dimension = None
            for eid in trace_event.evidence_ids:
                dimension = (
                    artifact.evidence_registry.get(eid, {}).get("scope", {}).get("dimension")
                )
                if dimension:
                    break
            reason = (
                f"Deterministic breakdown by {dimension}."
                if dimension
                else "Deterministic dimension breakdown."
            )
        elif trace_event.tool == "aggregate_metric":
            reason = "Deterministic metric aggregation."
        else:
            reason = f"Recorded {trace_event.kind} event."

        steps.append(
            TraceStep(
                step_index=len(steps) + 1,
                event=trace_event.kind,
                tool=trace_event.tool,
                reason=reason,
                evidence_ids=list(trace_event.evidence_ids),
                finding_ids=list(trace_event.finding_ids),
            )
        )
    return steps


def create_app(runtime_dir: Path | None = None) -> FastAPI:
    """Create the FastAPI application (compatible with uvicorn --factory)."""
    app = FastAPI(
        title=_API_TITLE,
        version=__version__,
        summary=_API_SUMMARY,
        description=_API_DESCRIPTION,
        openapi_tags=_OPENAPI_TAGS,
    )
    app.state.runtime_dir = runtime_dir
    app.state.live_adapter_factory: Callable[..., Any] | None = None

    def _get_store() -> RunStore:
        return RunStore(root=app.state.runtime_dir, owner="api")

    @app.exception_handler(BIError)
    async def _handle_bi_error(_request: Request, exc: BIError) -> JSONResponse:
        status_code = _BI_ERROR_STATUS.get(exc.code, 400)
        payload = ErrorResponse(
            error=ErrorBody(
                code=exc.code,
                message=_safe_message(exc.message),
                details=[],
            )
        )
        return JSONResponse(status_code=status_code, content=payload.model_dump(mode="json"))

    @app.exception_handler(RequestValidationError)
    async def _handle_validation_error(
        _request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        details = [
            ValidationErrorDetail(**item) for item in _sanitize_validation_errors(list(exc.errors()))
        ]
        payload = ErrorResponse(
            error=ErrorBody(
                code="VALIDATION_ERROR",
                message="Request validation failed.",
                details=details,
            )
        )
        return JSONResponse(status_code=422, content=payload.model_dump(mode="json"))

    @app.get(
        "/health",
        tags=["System"],
        response_model=HealthResponse,
        summary="Service health and policy defaults",
    )
    def health() -> HealthResponse:
        return HealthResponse(
            status="ok",
            service="evidence-bi-analyst",
            version=__version__,
            default_policy_mode="local_only",
            supported_modes=["deterministic", "agent_replay", "agent_live"],
        )

    @app.post(
        "/v1/demo/runs",
        tags=["Interactive Runs"],
        response_model=DemoRunResponse,
        responses=_ERROR_RESPONSES,
        summary="Seed a synthetic sales demo run",
    )
    def create_demo_run(
        payload: DemoRunRequest | None = Body(default=None),
    ) -> DemoRunResponse:
        req = payload or DemoRunRequest()
        examples_dir = _examples_dir()
        sales_csv = examples_dir / "sales.csv"
        contract_path = examples_dir / "business_config.json"

        contract = BusinessContract.model_validate_json(contract_path.read_text(encoding="utf-8"))
        base_policy = DataPolicy(dataset_class="synthetic")
        raw_bytes = read_csv_bytes(sales_csv, base_policy)
        dataset_hash = hashlib.sha256(raw_bytes).hexdigest()

        if req.policy_mode == "local_only":
            policy = base_policy
        else:
            approved_endpoint: str | None = None
            if req.enable_live:
                cleaned_base = _validate_https_base_url(req.base_url)
                approved_endpoint = (
                    cleaned_base
                    if cleaned_base.endswith("/chat/completions")
                    else f"{cleaned_base}/chat/completions"
                )
            policy = build_interactive_policy(
                dataset_hash,
                contract,
                live=req.enable_live,
                approved_endpoint=approved_endpoint,
                max_cost_usd=req.max_cost_usd,
            )

        store = _get_store()
        run_id = ingest_run(sales_csv, contract, policy, store)
        manifest = store.manifest(run_id)
        return DemoRunResponse(
            run_id=run_id,
            status=str(manifest["status"]),
            dataset_hash=str(manifest["dataset_hash"]),
            contract_id=contract.contract_id,
            policy_mode=policy.mode,
            external_llm_enabled=policy.external_llm_enabled,
            available_dimensions=list(contract.dimensions),
            default_period_previous=_DEFAULT_PREVIOUS_PERIOD,
            default_period_current=_DEFAULT_CURRENT_PERIOD,
            replay_scenarios=[ReplayScenarioInfo(**item) for item in REPLAY_SCENARIOS],
        )

    @app.post(
        "/v1/runs/{run_id}/ask",
        tags=["Interactive Runs"],
        response_model=AskResponse,
        responses=_ERROR_RESPONSES,
        summary="Execute a bounded BI investigation on an ingested run",
    )
    def ask_run(
        run_id: str,
        request: Request,
        ask: AskRequest = Body(..., openapi_examples=_ASK_OPENAPI_EXAMPLES),
    ) -> AskResponse:
        _check_ask_sensitive_text(ask)
        store = _get_store()
        store.manifest(run_id)

        analysis_request = AnalysisRequest(
            question=ask.question,
            metric_id=ask.metric_id,
            previous=ask.previous,
            current=ask.current,
            dimensions=ask.dimensions,
            filters=ask.filters,
        )

        if ask.mode == "deterministic":
            analyze_deterministic(run_id, store, analysis_request)
        elif ask.mode == "agent_replay":
            AgentRunner(store, ReplayAdapter(scenario_id=ask.replay_scenario)).run(
                run_id, analysis_request
            )
        else:
            stored_policy = DataPolicy.model_validate(store.read(run_id, "data_policy.json"))
            if stored_policy.mode == "local_only" or not stored_policy.external_llm_enabled:
                raise BIError("EGRESS_DENIED", "External LLM requests are disabled by policy.")
            factory = getattr(request.app.state, "live_adapter_factory", None)
            if factory is None:
                factory = OpenAICompatibleAdapter
            adapter = factory(
                model=ask.model,
                base_url=ask.base_url or stored_policy.approved_endpoint,
                api_key_env=ask.api_key_env,
                purpose="analysis",
            )
            AgentRunner(store, adapter).run(run_id, analysis_request)

        try:
            artifact = ValidatedAnalysisArtifact.model_validate(
                store.read(run_id, "validated_analysis.json")
            )
        except ValidationError:
            raise BIError(
                "INVALID_ARTIFACT", "Validated analysis artifact failed contract validation."
            ) from None

        if artifact.execution_status != "succeeded" and artifact.errors:
            first_error = artifact.errors[0]
            raise BIError(first_error.code, first_error.message)

        agent_state = _load_matching_agent_state(store, run_id, artifact)
        trusted_calls = _load_trusted_evidence_calls(store, run_id, artifact, agent_state)
        accepted_findings, rejected_findings = _verify_accepted_findings(artifact, trusted_calls)
        predictions = _parse_predictions(agent_state)
        steps = _build_steps(artifact, agent_state, predictions)

        return AskResponse(
            run_id=run_id,
            mode=_resolve_api_mode(artifact, agent_state),
            status=_artifact_status(artifact),
            sufficiency_status=artifact.sufficiency_status,
            goal_disposition=artifact.goal_disposition,
            question=artifact.root_request.question,
            root_evidence_ids=list(artifact.root_evidence_ids),
            evidence_registry=dict(artifact.evidence_registry),
            findings=list(artifact.findings),
            accepted_findings=accepted_findings,
            rejected_findings=rejected_findings,
            predictions=predictions,
            steps=steps,
            investigation_trace=list(artifact.investigation_trace),
            obligations=artifact.obligations,
            limitations=list(artifact.limitations),
            clarification_request=artifact.clarification_request,
            usage=artifact.usage,
            validated_analysis_fingerprint=artifact.content_fingerprint,
        )

    @app.get(
        "/v1/runs/{run_id}/trace",
        tags=["Audit & Trace"],
        response_model=TraceResponse,
        responses=_ERROR_RESPONSES,
        summary="Read the persisted investigation trace and validation summary",
    )
    def get_run_trace(run_id: str) -> TraceResponse:
        store = _get_store()
        store.manifest(run_id)
        try:
            artifact = ValidatedAnalysisArtifact.model_validate(
                store.read(run_id, "validated_analysis.json")
            )
        except ValidationError:
            raise BIError(
                "INVALID_ARTIFACT", "Validated analysis artifact failed contract validation."
            ) from None

        agent_state = _load_matching_agent_state(store, run_id, artifact)
        predictions = _parse_predictions(agent_state)
        steps = _build_steps(artifact, agent_state, predictions)

        return TraceResponse(
            run_id=run_id,
            mode=_resolve_api_mode(artifact, agent_state),
            status=_artifact_status(artifact),
            sufficiency_status=artifact.sufficiency_status,
            goal_disposition=artifact.goal_disposition,
            predictions=predictions,
            steps=steps,
            investigation_trace=list(artifact.investigation_trace),
            root_evidence_ids=list(artifact.root_evidence_ids),
            accepted_finding_ids=list(artifact.accepted_finding_ids),
            rejected_finding_ids=list(artifact.rejected_finding_ids),
            limitations=list(artifact.limitations),
            usage=artifact.usage,
            validated_analysis_fingerprint=artifact.content_fingerprint,
        )

    return app
