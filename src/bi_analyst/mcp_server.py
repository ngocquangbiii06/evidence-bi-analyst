"""Read-only MCP server over the three deterministic analytics tools.

Any MCP client (Claude Desktop, an IDE agent, another service) can call the same
tools the bounded agent uses. Python computes every number and each result carries
its evidence ID; the server has no write, file or network tool.

Results go to whatever model the client runs, which is usually a cloud LLM, so the
server only serves datasets whose policy classifies them as synthetic or public.
"""

from __future__ import annotations

import argparse
import os
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import ValidationError

from .analytics import Analytics
from .contracts import AnalysisRequest, BusinessContract, DataPolicy, Period
from .data import load_csv
from .errors import BIError

MCP_DATASET_CLASSES = frozenset({"synthetic", "public"})

READ_ONLY = ToolAnnotations(
    read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False
)

INSTRUCTIONS = (
    "Exact, read-only revenue analytics over one dataset. Call describe_dataset first to "
    "see metrics, dimensions and date coverage. Periods are [start, end) ISO dates. "
    "Quote numbers only from tool results and cite their evidence_id. The tools measure "
    "what changed and where; they cannot say why. Do not state causes."
)

Filters = dict[str, list[str | None]] | None


@dataclass(frozen=True)
class ServedDataset:
    engine: Analytics
    policy: DataPolicy


def _examples_dir() -> Path:
    configured = os.getenv("BI_ANALYST_EXAMPLES_DIR")
    candidates = [Path(configured)] if configured else []
    candidates += [Path(__file__).resolve().parents[2] / "examples", Path.cwd() / "examples"]
    for candidate in candidates:
        if (candidate / "sales.csv").is_file():
            return candidate
    raise BIError("EXAMPLES_UNAVAILABLE", "Synthetic demo examples directory is unavailable.")


def load_engine(
    csv_path: Path | None = None,
    contract_path: Path | None = None,
    policy_path: Path | None = None,
) -> ServedDataset:
    """Load one dataset. With no arguments, serve the bundled synthetic demo."""
    if csv_path is None:
        examples = _examples_dir()
        csv_path = examples / "sales.csv"
        contract_path = contract_path or examples / "business_config.json"
        policy = DataPolicy(dataset_class="synthetic")
    else:
        if contract_path is None:
            raise BIError("CONTRACT_REQUIRED", "A confirmed business contract is required.")
        policy = (
            DataPolicy.model_validate_json(Path(policy_path).read_text(encoding="utf-8"))
            if policy_path
            else DataPolicy()
        )
    if policy.dataset_class not in MCP_DATASET_CLASSES:
        raise BIError(
            "DATASET_NOT_APPROVED_FOR_MCP",
            "MCP results reach the client's model; only synthetic or public data is served.",
        )
    contract = BusinessContract.model_validate_json(Path(contract_path).read_text(encoding="utf-8"))
    if not contract.confirmed:
        raise BIError("CONTRACT_NOT_CONFIRMED", "Confirm the business contract before serving.")
    dataset = load_csv(Path(csv_path), policy)
    if policy.approved_dataset_hashes and dataset.sha256 not in policy.approved_dataset_hashes:
        raise BIError(
            "DATASET_NOT_APPROVED_FOR_MCP", "Dataset hash is not in the policy allowlist."
        )
    return ServedDataset(Analytics(dataset, contract), policy)


def _guarded(call: Callable[[], dict]) -> dict:
    try:
        return call()
    except BIError as error:
        raise ToolError(f"{error.code}: {error.message}") from None
    except ValidationError as error:
        detail = error.errors()[0].get("msg", "invalid input") if error.errors() else ""
        raise ToolError(f"INVALID_REQUEST: {detail}") from None


def _check_allowed(policy: DataPolicy, metric_id: str, dimensions: list[str]) -> None:
    if policy.approved_metrics and metric_id not in policy.approved_metrics:
        raise BIError("METRIC_NOT_APPROVED", "Metric is not approved by the data policy.")
    if policy.approved_dimensions and any(d not in policy.approved_dimensions for d in dimensions):
        raise BIError("DIMENSION_NOT_APPROVED", "Dimension is not approved by the data policy.")


def _request(
    metric_id: str,
    previous_start: str,
    previous_end: str,
    current_start: str,
    current_end: str,
    filters: Filters,
) -> AnalysisRequest:
    return AnalysisRequest(
        metric_id=metric_id,
        previous=Period(start=previous_start, end=previous_end),
        current=Period(start=current_start, end=current_end),
        filters=filters or {},
    )


def build_server(served: ServedDataset) -> MCPServer:
    engine, policy = served.engine, served.policy
    server = MCPServer(name="evidence-bi-analyst", instructions=INSTRUCTIONS)

    @server.tool(annotations=READ_ONLY)
    def describe_dataset() -> dict[str, Any]:
        """Metrics, dimensions, date coverage and dataset hash. Returns no rows."""
        contract = engine.contract
        coverage = contract.coverage
        return {
            "contract_id": contract.contract_id,
            "grain": contract.grain_description,
            "metrics": [
                {"id": m.id, "unit": m.unit, "scale": m.scale, "type": m.type}
                for m in contract.metrics
            ],
            "dimensions": list(contract.dimensions),
            "coverage": coverage.model_dump(mode="json") if coverage else None,
            "coverage_confirmed": contract.coverage_confirmed,
            "row_count": len(engine.dataset.frame),
            "dataset_hash": engine.dataset.sha256,
            "dataset_class": policy.dataset_class,
        }

    @server.tool(annotations=READ_ONLY)
    def aggregate_metric(
        metric_id: str, start: str, end: str, filters: Filters = None
    ) -> dict[str, Any]:
        """Exact total of an additive metric over [start, end), optionally filtered,
        e.g. filters={"Region": ["North"]}."""

        def run() -> dict:
            _check_allowed(policy, metric_id, list(filters or {}))
            return engine.aggregate_metric(metric_id, Period(start=start, end=end), filters or {})

        return _guarded(run)

    @server.tool(annotations=READ_ONLY)
    def compare_periods(
        metric_id: str,
        previous_start: str,
        previous_end: str,
        current_start: str,
        current_end: str,
        filters: Filters = None,
    ) -> dict[str, Any]:
        """Metric in two non-overlapping periods, with exact delta and growth %."""

        def run() -> dict:
            _check_allowed(policy, metric_id, list(filters or {}))
            return engine.compare_periods(
                _request(
                    metric_id, previous_start, previous_end, current_start, current_end, filters
                )
            )

        return _guarded(run)

    @server.tool(annotations=READ_ONLY)
    def breakdown_change(
        metric_id: str,
        dimension: str,
        previous_start: str,
        previous_end: str,
        current_start: str,
        current_end: str,
        filters: Filters = None,
    ) -> dict[str, Any]:
        """Change between two periods split by one dimension; segment deltas are checked
        to add up to the overall delta."""

        def run() -> dict:
            _check_allowed(policy, metric_id, [dimension, *(filters or {})])
            return engine.breakdown_change(
                _request(
                    metric_id, previous_start, previous_end, current_start, current_end, filters
                ),
                dimension,
            )

        return _guarded(run)

    return server


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        description="Serve the read-only analytics tools over MCP (stdio). "
        "With no arguments, serves the bundled synthetic demo."
    )
    parser.add_argument("--csv", type=Path, help="Dataset CSV (needs --contract and --policy).")
    parser.add_argument("--contract", type=Path, help="Confirmed business contract JSON.")
    parser.add_argument(
        "--policy", type=Path, help="Data policy JSON; dataset_class must be synthetic or public."
    )
    args = parser.parse_args(argv)
    build_server(load_engine(args.csv, args.contract, args.policy)).run("stdio")


if __name__ == "__main__":
    main()
