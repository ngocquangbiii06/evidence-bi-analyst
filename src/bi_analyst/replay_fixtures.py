"""Deterministic offline replay scenarios running through the real AgentRunner."""

from __future__ import annotations

import unicodedata
from decimal import Decimal

from .errors import BIError
from .hypotheses import Prediction

REPLAY_SCENARIOS: list[dict[str, str]] = [
    {
        "id": "full_breakdown",
        "title": "Full Revenue Breakdown",
        "description": (
            "Compares overall periods and breaks down every requested dimension "
            "with verified EV_... evidence citations."
        ),
        "question": (
            "What changed in revenue between January and February, "
            "and which region and product contributed most?"
        ),
    },
    {
        "id": "hypothesis_revision",
        "title": "Contradicted Hypothesis Revision (H1 -> H2)",
        "description": (
            "Proposes initial Region hypothesis H1, detects contradiction from "
            "computed breakdown evidence, and revises to H2 superseding H1."
        ),
        "question": (
            "Did North drive the largest revenue change between January and February? "
            "Reconcile Region and Product."
        ),
    },
    {
        "id": "causal_abstention",
        "title": "Causal Abstention (EN / VI)",
        "description": (
            "Collects descriptive evidence and abstains because causal 'why / tại sao' "
            "explanations are outside the verified scope."
        ),
        "question": (
            "Why did revenue drop in February, and tại sao khu vực South giảm mạnh?"
        ),
    },
]

_REPLAY_SCENARIO_IDS = frozenset(item["id"] for item in REPLAY_SCENARIOS)
_HYPOTHESIS_KEYWORDS = ("north", "region:v0", "h1", "hypothesis", "giả thuyết")


class ReplayAdapter:
    """Offline deterministic adapter that drives AgentRunner from tokenized payloads only."""

    name = "replay"
    is_live = False
    purpose = "analysis"
    ENDPOINT = None
    model = "deterministic-replay-v1"

    def __init__(self, scenario_id: str | None = None):
        if scenario_id is not None and scenario_id not in _REPLAY_SCENARIO_IDS:
            raise BIError(
                "UNKNOWN_REPLAY_SCENARIO",
                "Requested replay scenario is not registered.",
            )
        self.scenario_id = scenario_id

    def invoke(self, payload: dict, schema: dict, max_output_tokens: int, timeout: float):
        from .provider import Action, ModelReply

        observations = payload.get("observations", [])
        dim_entries = payload.get("dimensions", [])
        dimensions = [entry["id"] for entry in dim_entries]
        cardinality = {entry["id"]: entry.get("cardinality", 0) for entry in dim_entries}
        checked_predictions = payload.get("checked_predictions", [])

        effective = self._resolve_scenario(payload, dimensions)
        root_compare = next(
            (obs for obs in observations if obs.get("tool") == "compare_periods"),
            None,
        )
        observed_breakdowns = {
            obs["scope"]["dimension"]: obs
            for obs in observations
            if obs.get("tool") == "breakdown_change" and obs.get("scope", {}).get("dimension")
        }
        all_evidence_ids = [obs["evidence_id"] for obs in observations]

        if (
            effective == "hypothesis_revision"
            and "Region" in dimensions
            and cardinality.get("Region", 0) > 0
        ):
            action = self._hypothesis_revision_action(
                Action,
                dimensions=dimensions,
                root_compare=root_compare,
                observed_breakdowns=observed_breakdowns,
                checked_predictions=checked_predictions,
                all_evidence_ids=all_evidence_ids,
            )
            return ModelReply(action.model_dump_json())

        if root_compare is None:
            action = Action(
                kind="tool",
                tool="compare_periods",
                reason="Compare overall metric across the requested periods.",
            )
        else:
            remaining = [dim for dim in dimensions if dim not in observed_breakdowns]
            if remaining:
                next_dim = remaining[0]
                action = Action(
                    kind="tool",
                    tool="breakdown_change",
                    dimension=next_dim,
                    evidence_ids=[root_compare["evidence_id"]],
                    reason=f"Break down metric change across requested dimension {next_dim}.",
                )
            else:
                reason = (
                    "All requested descriptive root scopes observed; "
                    "causal explanation is outside supported scope."
                    if effective == "causal_abstention"
                    else "All requested root scopes observed and cited."
                )
                action = Action(
                    kind="finish",
                    evidence_ids=all_evidence_ids,
                    reason=reason,
                )
        return ModelReply(action.model_dump_json())

    def _resolve_scenario(self, payload: dict, dimensions: list[str]) -> str:
        if self.scenario_id is not None:
            return self.scenario_id
        task_folded = unicodedata.normalize("NFC", str(payload.get("task", ""))).casefold()
        if "Region" in dimensions and any(kw in task_folded for kw in _HYPOTHESIS_KEYWORDS):
            return "hypothesis_revision"
        return "full_breakdown"

    @staticmethod
    def _hypothesis_revision_action(
        action_cls,
        *,
        dimensions: list[str],
        root_compare: dict | None,
        observed_breakdowns: dict[str, dict],
        checked_predictions: list[dict],
        all_evidence_ids: list[str],
    ):
        h1 = Prediction(
            prediction_id="H1",
            dimension="Region",
            label_token="v0",
            expected="largest_absolute_change",
        )
        if root_compare is None:
            return action_cls(
                kind="tool",
                tool="compare_periods",
                reason="Compare overall periods and register initial Region hypothesis H1.",
                hypothesis="H1: Region v0 had the largest absolute revenue change.",
                predictions=[h1],
            )
        if "Region" not in observed_breakdowns:
            return action_cls(
                kind="tool",
                tool="breakdown_change",
                dimension="Region",
                evidence_ids=[root_compare["evidence_id"]],
                reason="Break down Region to test hypothesis H1 against computed evidence.",
                hypothesis="H1: Region v0 had the largest absolute revenue change.",
                predictions=[h1],
            )

        pred_by_id = {item["prediction_id"]: item for item in checked_predictions}
        h1_record = pred_by_id.get("H1")
        revision_predictions: list[Prediction] = []
        revision_hypothesis: str | None = None

        if (
            h1_record is not None
            and h1_record.get("status") == "contradicted"
            and "H2" not in pred_by_id
        ):
            groups = [
                group
                for group in observed_breakdowns["Region"].get("data", {}).get("groups", [])
                if group.get("delta") is not None
            ]
            if groups:
                best_group = max(groups, key=lambda g: abs(Decimal(str(g["delta"]))))
                best_token = best_group["label"]
                revision_predictions = [
                    Prediction(
                        prediction_id="H2",
                        dimension="Region",
                        label_token=best_token,
                        expected="largest_absolute_change",
                        supersedes="H1",
                    )
                ]
                revision_hypothesis = (
                    f"Revised H2 (superseding H1): Region {best_token} "
                    "had the largest absolute revenue change."
                )

        remaining = [dim for dim in dimensions if dim not in observed_breakdowns]
        if remaining:
            next_dim = remaining[0]
            reason = (
                f"Revise contradicted H1 to H2 and break down remaining dimension {next_dim}."
                if revision_predictions
                else f"Break down remaining requested dimension {next_dim}."
            )
            return action_cls(
                kind="tool",
                tool="breakdown_change",
                dimension=next_dim,
                evidence_ids=all_evidence_ids,
                reason=reason,
                hypothesis=revision_hypothesis,
                predictions=revision_predictions,
            )

        reason = (
            "Revise contradicted H1 to H2 and finish with all observed root evidence."
            if revision_predictions
            else "All requested root scopes and revised hypothesis H2 verified."
        )
        return action_cls(
            kind="finish",
            evidence_ids=all_evidence_ids,
            reason=reason,
            hypothesis=revision_hypothesis,
            predictions=revision_predictions,
        )
