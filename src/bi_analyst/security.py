"""Application-enforced egress policy; model text is never an authorization."""

from __future__ import annotations

import copy
import hashlib
import math
import re
import unicodedata
from dataclasses import dataclass
from typing import Literal

from .analytics import Analytics
from .contracts import AnalysisRequest, BusinessContract, DataPolicy, canonical, fingerprint
from .errors import BIError

FORBIDDEN_TEXT = re.compile(
    r"[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}|\b(?:sk-|Bearer\s+|AKIA)[A-Za-z0-9_-]{8,}|-----BEGIN [A-Z ]*PRIVATE KEY-----",
    re.I,
)


@dataclass(frozen=True)
class ReviewedEvaluationProfile:
    """Exact identity for a reviewed synthetic evaluation pinned in application code."""

    question_hash: str
    request_hash: str
    dataset_hash: str
    configuration_hash: str
    endpoint: str
    stage: str
    model: str
    budget_hash: str
    initial_hypothesis_hash: str | None = None


def _budget_hash(policy: DataPolicy) -> str:
    budget = {
        key: getattr(policy, key)
        for key in [
            "max_cost_usd",
            "input_usd_per_million",
            "output_usd_per_million",
            "max_output_tokens",
            "max_model_calls",
            "max_tool_calls",
            "max_run_seconds",
            "tool_timeout_seconds",
        ]
    }
    return fingerprint(budget)


# Intentionally empty until an exact synthetic question/config/route/model/budget profile
# is reviewed and pinned for M5. There is no user or adapter configuration hook for authority.
_REVIEWED_EVALUATION_PROFILES: frozenset[ReviewedEvaluationProfile] = frozenset()


class PayloadBuilder:
    """Reconstruct outgoing views from selected fields, never serialize raw state."""

    def __init__(
        self,
        engine: Analytics,
        request: AnalysisRequest,
        policy: DataPolicy,
        *,
        m5_reviewed_profile: ReviewedEvaluationProfile | None = None,
        m5_initial_hypothesis: str | None = None,
    ):
        self.engine = engine
        self.request = request
        self.policy = policy
        self.reviewed_question_authorized = False
        self.reviewed_question_profile: ReviewedEvaluationProfile | None = None
        self.interactive_question_authorized = False
        self._interactive_binding: tuple[str | None, str | None, str | None] | None = None
        self.m5_reviewed_profile = m5_reviewed_profile
        self.m5_initial_hypothesis = m5_initial_hypothesis
        self.policy_hash = fingerprint(policy)
        self.labels = {}
        for dimension, column in engine.contract.dimensions.items():
            values = {
                None if v in engine.contract.null_tokens else v
                for v in engine.dataset.frame[column]
            }
            self.labels[dimension] = {
                value: f"v{index}"
                for index, value in enumerate(
                    sorted(values, key=lambda v: (v is not None, v or ""))
                )
            }

    def tokenize_question(self, question: str) -> str:
        """Replace dataset dimension label mentions with opaque Dimension:vN tokens."""
        normalized_question = unicodedata.normalize("NFC", question)
        multi_index: dict[str, list[tuple[str, str, str]]] = {}
        single_index: dict[str, list[tuple[str, str, str]]] = {}
        distinct_labels: dict[tuple[bool, str], str] = {}

        for dimension, mapping in self.labels.items():
            for raw_label, token in mapping.items():
                if not isinstance(raw_label, str) or not raw_label:
                    continue
                label = unicodedata.normalize("NFC", raw_label)
                if len(label) == 1:
                    single_index.setdefault(label, []).append((dimension, label, token))
                    distinct_labels[(True, label)] = label
                else:
                    label_cf = label.casefold()
                    multi_index.setdefault(label_cf, []).append((dimension, label, token))
                    distinct_labels.setdefault((False, label_cf), label)

        if not distinct_labels:
            return normalized_question

        sorted_entries = sorted(
            distinct_labels.items(),
            key=lambda item: (-len(item[1]), item[0][0], item[1]),
        )
        alternatives: list[str] = []
        for (is_single, _key), label in sorted_entries:
            escaped = re.escape(label)
            alternatives.append(escaped if is_single else f"(?i:{escaped})")

        pattern = re.compile(r"(?<!\w)(?:" + "|".join(alternatives) + r")(?!\w)")

        def _preceding_dimension(prefix: str, candidate_dims: list[str]) -> str | None:
            for dim in sorted(candidate_dims, key=lambda d: (-len(d), d)):
                dim_pattern = rf"(?i)(?:^|(?<!\w)){re.escape(dim)}[:\s]+$"
                if re.search(dim_pattern, prefix):
                    return dim
            return None

        def _replace(match: re.Match[str]) -> str:
            matched_text = match.group(0)
            prefix = normalized_question[: match.start()]
            suffix = normalized_question[match.end() :]

            if len(matched_text) == 1:
                candidates = single_index.get(matched_text, [])
            else:
                candidates = multi_index.get(matched_text.casefold(), [])

            if not candidates:
                return matched_text

            candidate_dims = list(dict.fromkeys(dim for dim, _lbl, _tok in candidates))
            qualified_dim = _preceding_dimension(prefix, candidate_dims)

            if len(candidate_dims) > 1:
                if qualified_dim is None:
                    raise BIError(
                        "AMBIGUOUS_LABEL_MENTION",
                        "Question mentions a label shared across multiple dimensions; specify the dimension or filter explicitly.",
                    )
                filtered = [item for item in candidates if item[0] == qualified_dim]
            else:
                filtered = candidates

            if len(filtered) > 1:
                exact = [item for item in filtered if item[1] == matched_text]
                if len(exact) == 1:
                    filtered = exact
                else:
                    raise BIError(
                        "AMBIGUOUS_LABEL_MENTION",
                        "Question mentions a label shared across multiple dimensions; specify the dimension or filter explicitly.",
                    )

            if (
                matched_text == "A"
                and qualified_dim is None
                and (match.start() == 0 or bool(re.search(r"[.?!]\s+$", prefix)))
                and re.match(r"^\s+(?!(?:vs\.?|versus|with|and|or|to)\b)[a-z]", suffix)
            ):
                return matched_text

            dimension, _label, token = filtered[0]
            return f"{dimension}:{token}"

        return pattern.sub(_replace, normalized_question)

    def authorize_cloud(self):
        p = self.policy
        if p.mode == "demo_cloud":
            if not p.external_llm_enabled:
                raise BIError("EGRESS_DENIED", "External LLM requests are disabled by policy.")
            if "analysis" not in p.approved_stages:
                raise BIError("STAGE_DENIED", "Analysis is not approved for cloud processing.")
            if p.dataset_class not in {"synthetic", "public"}:
                raise BIError(
                    "DATA_CLASS_DENIED",
                    "This build only permits approved synthetic/public data for cloud use.",
                )
            if self.engine.dataset.sha256 not in p.approved_dataset_hashes:
                raise BIError(
                    "DATASET_NOT_APPROVED", "Dataset hash is not approved for cloud processing."
                )
            if p.approved_endpoint != "https://api.openai.com/v1/responses":
                raise BIError("ENDPOINT_DENIED", "No approved provider endpoint.")
            if self.request.metric_id not in p.approved_metrics:
                raise BIError("METRIC_DENIED", "The metric is not approved for external processing.")
            if not set(self.request.dimensions + list(self.request.filters)).issubset(
                p.approved_dimensions
            ):
                raise BIError(
                    "DIMENSION_DENIED",
                    "A requested dimension is not approved for external processing.",
                )
            if fingerprint(p) != self.policy_hash:
                raise BIError(
                    "POLICY_CHANGED",
                    "Policy changed during the run; restart with reviewed settings.",
                )
        elif p.mode == "interactive_agent":
            if not self.engine.contract.confirmed:
                raise BIError(
                    "SEMANTICS_UNCONFIRMED",
                    "Business semantics must be confirmed before interactive analysis.",
                )
            if "analysis" not in p.approved_stages:
                raise BIError(
                    "STAGE_DENIED", "Analysis is not approved for interactive processing."
                )
            if p.dataset_class not in {"synthetic", "public"}:
                raise BIError(
                    "DATA_CLASS_DENIED",
                    "Interactive agent only permits approved synthetic/public datasets.",
                )
            if self.engine.dataset.sha256 not in p.approved_dataset_hashes:
                raise BIError(
                    "DATASET_NOT_APPROVED",
                    "Dataset hash is not approved for interactive processing.",
                )
            if self.request.metric_id not in p.approved_metrics:
                raise BIError(
                    "METRIC_DENIED", "The metric is not approved for interactive processing."
                )
            if not set(self.request.dimensions + list(self.request.filters)).issubset(
                p.approved_dimensions
            ):
                raise BIError(
                    "DIMENSION_DENIED",
                    "A requested dimension is not approved for interactive processing.",
                )
            if FORBIDDEN_TEXT.search(self.request.question):
                raise BIError(
                    "SENSITIVE_TEXT",
                    "Question contains potentially sensitive content; redact it locally.",
                )
            self.tokenize_question(self.request.question)
            if p.external_llm_enabled:
                if not p.approved_endpoint or not p.approved_endpoint.startswith("https://"):
                    raise BIError("ENDPOINT_DENIED", "No approved HTTPS provider endpoint.")
                if not (
                    math.isfinite(p.max_cost_usd)
                    and math.isfinite(p.input_usd_per_million)
                    and math.isfinite(p.output_usd_per_million)
                    and p.max_cost_usd > 0
                    and p.input_usd_per_million > 0
                    and p.output_usd_per_million > 0
                ):
                    raise BIError(
                        "BUDGET_REQUIRED",
                        "Configure a finite budget and model token rates before live calls.",
                    )
            if fingerprint(p) != self.policy_hash:
                raise BIError(
                    "POLICY_CHANGED",
                    "Policy changed during the run; restart with reviewed settings.",
                )
        else:
            raise BIError("EGRESS_DENIED", "External LLM requests are disabled by policy.")

    def authorize_reviewed_evaluation(self, *, endpoint: str | None, stage: str | None, model: str | None):
        """Require an exact app-controlled review profile before raw-question egress."""
        if FORBIDDEN_TEXT.search(self.request.question):
            raise BIError(
                "SENSITIVE_TEXT", "Question contains potentially sensitive content; redact it locally."
            )
        if self.policy.mode == "interactive_agent":
            if self.policy.dataset_class not in {"synthetic", "public"}:
                raise BIError(
                    "DATA_CLASS_DENIED",
                    "Interactive agent only permits approved synthetic/public datasets.",
                )
            if not self.policy.allow_question:
                raise BIError(
                    "EVALUATION_NOT_APPROVED",
                    "Question processing is disabled by the active policy.",
                )
            if stage not in self.policy.approved_stages:
                raise BIError(
                    "STAGE_DENIED",
                    "Stage is not approved by the active policy.",
                )
            if endpoint is not None:
                if not self.policy.external_llm_enabled:
                    raise BIError("EGRESS_DENIED", "External LLM requests are disabled by policy.")
                if endpoint != self.policy.approved_endpoint:
                    raise BIError(
                        "ENDPOINT_DENIED",
                        "Provider endpoint is not approved by the active policy.",
                    )
                if not isinstance(model, str) or not model.strip():
                    raise BIError("MODEL_REQUIRED", "Choose an explicit API model before running.")
                if FORBIDDEN_TEXT.search(model):
                    raise BIError(
                        "SENSITIVE_TEXT",
                        "Model identifier contains potentially sensitive content.",
                    )
                if len(model) > 100 or any(
                    ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in model
                ):
                    raise BIError("MODEL_REQUIRED", "Choose an explicit API model before running.")
            self.tokenize_question(self.request.question)
            self.interactive_question_authorized = True
            self._interactive_binding = (endpoint, stage, model)
            return
        if self.policy.dataset_class != "synthetic":
            raise BIError(
                "DATA_CLASS_DENIED",
                "Reviewed question evaluation is limited to synthetic datasets.",
            )
        if not self.policy.allow_question:
            raise BIError(
                "EVALUATION_NOT_APPROVED",
                "Raw questions require an exact reviewed synthetic evaluation profile.",
            )
        if endpoint != self.policy.approved_endpoint or stage not in self.policy.approved_stages:
            raise BIError(
                "EVALUATION_NOT_APPROVED",
                "Provider endpoint or stage is not approved by the active policy.",
            )
        expected = ReviewedEvaluationProfile(
            question_hash=hashlib.sha256(self.request.question.encode("utf-8")).hexdigest(),
            request_hash=fingerprint(self.request),
            dataset_hash=self.engine.dataset.sha256,
            configuration_hash=fingerprint(
                {
                    "contract": self.engine.contract.model_dump(mode="json"),
                    "policy": self.policy.model_dump(mode="json"),
                }
            ),
            endpoint=endpoint or "",
            stage=stage or "",
            model=model or "",
            budget_hash=_budget_hash(self.policy),
            initial_hypothesis_hash=(
                hashlib.sha256(self.m5_initial_hypothesis.encode("utf-8")).hexdigest()
                if self.m5_initial_hypothesis is not None
                else None
            ),
        )
        if expected not in _REVIEWED_EVALUATION_PROFILES and expected != self.m5_reviewed_profile:
            raise BIError(
                "EVALUATION_NOT_APPROVED",
                "Question, dataset, configuration, endpoint, stage, model or budget has no exact app-pinned review.",
            )
        self.reviewed_question_authorized = True
        self.reviewed_question_profile = expected

    def encode_filters(self, filters: dict) -> dict:
        result = {}
        for dim, values in filters.items():
            if dim not in self.labels:
                raise BIError("INVALID_FILTER", "Filter dimension is not available.")
            try:
                result[dim] = [self.labels[dim][value] for value in values]
            except KeyError:
                raise BIError("INVALID_FILTER", "Filter value is not in the dataset.") from None
        return result

    def decode_filters(self, filters: list[dict]) -> dict:
        result = {}
        for item in filters:
            dim = item["dimension"]
            if dim not in self.request.dimensions and dim not in self.request.filters:
                raise BIError(
                    "FILTER_SCOPE_DENIED", "Agent cannot access an unrequested dimension."
                )
            inverse = {token: label for label, token in self.labels.get(dim, {}).items()}
            if dim in result or not item["values"] or any(v not in inverse for v in item["values"]):
                raise BIError("INVALID_FILTER", "Agent filter tokens are invalid.")
            result[dim] = [inverse[v] for v in item["values"]]
        # Agent can narrow a user filter, never widen or erase it.
        for dim, original in self.request.filters.items():
            if dim in result and not set(result[dim]).issubset(original):
                raise BIError("FILTER_SCOPE_DENIED", "Agent attempted to widen the user scope.")
            result.setdefault(dim, original)
        return result

    def result_view(self, result: dict) -> dict:
        body = {key: value for key, value in result.items() if key != "evidence_id"}
        if result.get("evidence_id") != "EV_" + fingerprint(body)[:24]:
            raise BIError("STALE_EVIDENCE", "Evidence content does not match its identifier.")
        if result["dataset_hash"] != self.engine.dataset.sha256 or result[
            "contract_fingerprint"
        ] != fingerprint(self.engine.contract):
            raise BIError(
                "STALE_EVIDENCE", "Tool evidence belongs to a different data or contract revision."
            )
        scope = result["scope"]
        if scope["metric_id"] != self.request.metric_id:
            raise BIError("METRIC_DENIED", "Evidence metric is outside the request scope.")
        dim = scope.get("dimension")
        if dim and dim not in self.request.dimensions:
            raise BIError("DIMENSION_DENIED", "Evidence dimension is outside the request scope.")
        # Explicit typed numeric fields only. Never pass arbitrary strings returned by tools.
        data = result["data"]

        def aggregate(value):
            return {
                k: value[k]
                for k in [
                    "amount",
                    "row_count",
                    "valid_count",
                    "excluded_null_count",
                    "status",
                    "coverage_confirmed",
                ]
            }

        def comparison(value):
            return {
                "previous": aggregate(value["previous"]),
                "current": aggregate(value["current"]),
                "delta": value["delta"],
                "growth_pct": value["growth_pct"],
            }

        if result["tool"] == "aggregate_metric":
            outgoing = aggregate(data)
        elif result["tool"] == "compare_periods":
            outgoing = comparison(data)
        elif result["tool"] == "breakdown_change":
            outgoing = {
                "overall": comparison(data["overall"]),
                "groups": [
                    {
                        "label": self.labels[dim][row["label"]],
                        **{
                            k: row[k]
                            for k in [
                                "previous",
                                "current",
                                "delta",
                                "net_contribution_pct",
                                "previous_rows",
                                "current_rows",
                            ]
                        },
                    }
                    for row in data["groups"]
                ],
            }
        else:
            raise BIError("TOOL_DENIED", "Evidence from an unregistered tool is not allowed.")
        safe_scope = {
            k: scope[k]
            for k in ["metric_id", "unit", "scale", "previous", "current", "period", "dimension"]
            if k in scope
        }
        safe_scope["filters"] = self.encode_filters(scope.get("filters", {}))
        return {
            "evidence_id": result["evidence_id"],
            "tool": result["tool"],
            "scope": safe_scope,
            "data": outgoing,
            "coverage_warning": "COVERAGE_UNKNOWN" in result["warnings"],
        }

    def build(
        self,
        results: list[dict],
        *,
        feedback_code: str | None = None,
        feedback_details: dict | None = None,
        predictions: list[dict] | None = None,
    ) -> dict:
        self.authorize_cloud()
        request = self.request
        raw_question = (
            request.question
            if self.policy.allow_question
            else "Investigate the change in the selected metric between the specified periods."
        )
        if FORBIDDEN_TEXT.search(raw_question):
            raise BIError(
                "SENSITIVE_TEXT",
                "Question contains potentially sensitive content; redact it locally.",
            )
        question = raw_question
        if self.policy.allow_question:
            if self.policy.mode == "interactive_agent":
                if not self.interactive_question_authorized or self._interactive_binding is None:
                    raise BIError(
                        "EVALUATION_NOT_APPROVED",
                        "Interactive question requires authorization before payload construction.",
                    )
                endpoint, stage, model = self._interactive_binding
                # Recompute at the final serialization boundary to catch request/policy mutation.
                self.authorize_reviewed_evaluation(
                    endpoint=endpoint, stage=stage, model=model
                )
                question = self.tokenize_question(request.question)
            else:
                profile = self.reviewed_question_profile
                if not self.reviewed_question_authorized or profile is None:
                    raise BIError(
                        "EVALUATION_NOT_APPROVED",
                        "Raw questions require an exact reviewed synthetic evaluation profile.",
                    )
                # Recompute at the final serialization boundary to catch request/policy mutation.
                self.authorize_reviewed_evaluation(
                    endpoint=profile.endpoint, stage=profile.stage, model=profile.model
                )
        payload = {
            "task": question,
            "metric": {
                "id": request.metric_id,
                "type": "additive",
                "unit": self.engine.contract.metric(request.metric_id).unit,
            },
            "previous": request.previous.model_dump(mode="json"),
            "current": request.current.model_dump(mode="json"),
            "dimensions": [
                {"id": d, "cardinality": len(self.labels[d])} for d in request.dimensions
            ],
            "filters": self.encode_filters(request.filters),
            "observations": [self.result_view(r) for r in results],
            "feedback_code": feedback_code,
            "feedback_details": feedback_details,
        }
        if self.m5_initial_hypothesis is not None:
            if not self.reviewed_question_authorized or self.m5_reviewed_profile is None:
                raise BIError("EVALUATION_NOT_APPROVED", "Initial hypothesis has no M5 review.")
            payload["initial_hypothesis"] = self.m5_initial_hypothesis
            # E04 deliberately names a real group while evidence uses opaque labels.  The
            # reviewed synthetic bridge lets the model bind that name to the stable token
            # without sending any observed outcome or oracle value.  Keep this scoped to
            # the hypothesis' named dimension; ordinary payloads remain fully tokenized.
            hypothesis_dimensions = {
                dimension: {
                    str(label): token
                    for label, token in labels.items()
                    if label is not None
                }
                for dimension, labels in self.labels.items()
                if any(
                    label is not None
                    and isinstance(label, str)
                    and label in self.m5_initial_hypothesis
                    for label in labels
                )
            }
            if not hypothesis_dimensions:
                raise BIError(
                    "EVALUATION_SPEC_INVALID",
                    "Initial hypothesis does not identify a reviewed label dimension.",
                )
            payload["hypothesis_protocol"] = {
                "label_token_map": hypothesis_dimensions,
                "structured_prediction_events": {
                    "initial_registration": (
                        "Register the named initial hypothesis as one structured Prediction "
                        "with expected=largest_absolute_change before or while investigating "
                        "its root dimension."
                    ),
                    "revision": (
                        "After the root-dimension observation checks the prediction, if its "
                        "status is contradicted, register a new Prediction id that supersedes "
                        "the contradicted one and uses the observed label token."
                    ),
                    "runtime_enforcement": (
                        "The runtime records prediction_proposed and prediction_checked events; "
                        "do not claim a status or revise without checked evidence."
                    ),
                },
            }
        if predictions is not None:
            from .hypotheses import prediction_view

            payload["checked_predictions"] = prediction_view(predictions, self)
        serialized = canonical(payload)
        if len(serialized.encode()) > self.policy.max_payload_bytes:
            raise BIError(
                "PAYLOAD_LIMIT", "Approved context exceeds the payload limit; use a narrower scope."
            )
        if FORBIDDEN_TEXT.search(serialized):
            raise BIError(
                "SENSITIVE_TEXT", "Potentially sensitive text was blocked at the outbound boundary."
            )
        return copy.deepcopy(payload)


def build_interactive_policy(
    dataset_hash: str,
    contract: BusinessContract,
    *,
    live: bool = False,
    approved_endpoint: str | None = None,
    max_cost_usd: float = 0.50,
    input_usd_per_million: float = 0.15,
    output_usd_per_million: float = 0.60,
    dataset_class: Literal["synthetic", "public"] = "synthetic",
) -> DataPolicy:
    """Build an opt-in interactive_agent policy; defaults to offline Replay (zero egress)."""
    return DataPolicy(
        policy_id="interactive-live" if live else "interactive-replay",
        mode="interactive_agent",
        external_llm_enabled=live,
        dataset_class=dataset_class,
        approved_dataset_hashes=[dataset_hash],
        approved_endpoint=approved_endpoint if live else None,
        approved_metrics=[metric.id for metric in contract.metrics],
        approved_dimensions=list(contract.dimensions),
        allow_question=True,
        approved_stages=["analysis"],
        max_tool_calls=12,
        max_model_calls=16,
        max_output_tokens=1200,
        max_cost_usd=max_cost_usd if live else 0.0,
        input_usd_per_million=input_usd_per_million if live else 0.0,
        output_usd_per_million=output_usd_per_million if live else 0.0,
    )
