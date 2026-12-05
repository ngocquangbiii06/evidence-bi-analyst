"""The MCP server exposes the same three read-only tools, with the same evidence, and nothing else."""

import json
import sys
from pathlib import Path

import anyio
import pytest
from mcp import Client, StdioServerParameters

from bi_analyst.analytics import Analytics
from bi_analyst.contracts import AnalysisRequest, BusinessContract, DataPolicy, Period
from bi_analyst.data import load_csv
from bi_analyst.errors import BIError
from bi_analyst.mcp_server import build_server, load_engine

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"
PREVIOUS = {"start": "2026-01-01", "end": "2026-02-01"}
CURRENT = {"start": "2026-02-01", "end": "2026-03-01"}


def _direct_engine() -> Analytics:
    contract = BusinessContract.model_validate_json(
        (EXAMPLES / "business_config.json").read_text(encoding="utf-8")
    )
    return Analytics(
        load_csv(EXAMPLES / "sales.csv", DataPolicy(dataset_class="synthetic")), contract
    )


def _request() -> AnalysisRequest:
    return AnalysisRequest(
        metric_id="Revenue", previous=Period(**PREVIOUS), current=Period(**CURRENT)
    )


def _call(name: str, arguments: dict | None = None):
    server = build_server(load_engine())

    async def run():
        async with Client(server) as client:
            return await client.call_tool(name, arguments or {})

    return anyio.run(run)


def _list_tools():
    server = build_server(load_engine())

    async def run():
        async with Client(server) as client:
            return (await client.list_tools()).tools

    return anyio.run(run)


def _error_text(result) -> str:
    assert result.is_error
    return " ".join(block.text for block in result.content if hasattr(block, "text"))


def _write(path: Path, value: dict) -> Path:
    path.write_text(json.dumps(value), encoding="utf-8")
    return path


def test_server_exposes_only_read_only_tools():
    tools = {tool.name: tool for tool in _list_tools()}
    assert set(tools) == {
        "describe_dataset",
        "aggregate_metric",
        "compare_periods",
        "breakdown_change",
    }
    for tool in tools.values():
        assert tool.annotations.read_only_hint is True
        assert tool.annotations.destructive_hint is False
        assert tool.annotations.open_world_hint is False


def test_compare_periods_matches_direct_analytics_evidence():
    result = _call(
        "compare_periods",
        {
            "metric_id": "Revenue",
            "previous_start": PREVIOUS["start"],
            "previous_end": PREVIOUS["end"],
            "current_start": CURRENT["start"],
            "current_end": CURRENT["end"],
        },
    )
    assert not result.is_error
    expected = _direct_engine().compare_periods(_request())
    assert result.structured_content == expected
    assert result.structured_content["evidence_id"].startswith("EV_")


def test_breakdown_change_matches_direct_analytics_and_reconciles():
    result = _call(
        "breakdown_change",
        {
            "metric_id": "Revenue",
            "dimension": "Region",
            "previous_start": PREVIOUS["start"],
            "previous_end": PREVIOUS["end"],
            "current_start": CURRENT["start"],
            "current_end": CURRENT["end"],
        },
    )
    assert not result.is_error
    expected = _direct_engine().breakdown_change(_request(), "Region")
    assert result.structured_content == expected
    assert result.structured_content["data"]["numerical_validation"] == "passed"


def test_aggregate_metric_with_filter_matches_direct_analytics():
    result = _call(
        "aggregate_metric",
        {
            "metric_id": "Revenue",
            "start": CURRENT["start"],
            "end": CURRENT["end"],
            "filters": {"Region": ["North"]},
        },
    )
    assert not result.is_error
    expected = _direct_engine().aggregate_metric(
        "Revenue", Period(**CURRENT), {"Region": ["North"]}
    )
    assert result.structured_content == expected


def test_describe_dataset_returns_schema_but_no_rows():
    result = _call("describe_dataset")
    assert not result.is_error
    body = result.structured_content
    assert body["metrics"] == [{"id": "Revenue", "unit": "VND", "scale": 0, "type": "additive"}]
    assert body["dimensions"] == ["Region", "Product"]
    assert body["coverage"] == {"start": "2026-01-01", "end": "2026-03-01"}
    assert body["dataset_class"] == "synthetic"
    assert len(body["dataset_hash"]) == 64
    assert "rows" not in body and "North" not in json.dumps(body)


def test_unknown_dimension_returns_coded_tool_error():
    result = _call(
        "breakdown_change",
        {
            "metric_id": "Revenue",
            "dimension": "Customer",
            "previous_start": PREVIOUS["start"],
            "previous_end": PREVIOUS["end"],
            "current_start": CURRENT["start"],
            "current_end": CURRENT["end"],
        },
    )
    text = _error_text(result)
    assert "UNKNOWN_DIMENSION" in text
    assert "Traceback" not in text


def test_reversed_period_returns_invalid_request():
    result = _call(
        "aggregate_metric", {"metric_id": "Revenue", "start": "2026-03-01", "end": "2026-02-01"}
    )
    assert "INVALID_REQUEST" in _error_text(result)


def test_overlapping_periods_return_invalid_request():
    result = _call(
        "compare_periods",
        {
            "metric_id": "Revenue",
            "previous_start": "2026-01-01",
            "previous_end": "2026-02-15",
            "current_start": "2026-02-01",
            "current_end": "2026-03-01",
        },
    )
    assert "INVALID_REQUEST" in _error_text(result)


def test_metric_outside_policy_allowlist_is_refused(tmp_path):
    policy = _write(
        tmp_path / "policy.json",
        {"dataset_class": "synthetic", "approved_metrics": ["Margin"]},
    )
    engine = load_engine(EXAMPLES / "sales.csv", EXAMPLES / "business_config.json", policy)

    async def run():
        async with Client(build_server(engine)) as client:
            return await client.call_tool(
                "aggregate_metric",
                {"metric_id": "Revenue", "start": CURRENT["start"], "end": CURRENT["end"]},
            )

    assert "METRIC_NOT_APPROVED" in _error_text(anyio.run(run))


def _call_with_policy(tmp_path, policy: dict, name: str, arguments: dict):
    engine = load_engine(
        EXAMPLES / "sales.csv",
        EXAMPLES / "business_config.json",
        _write(tmp_path / "policy.json", policy),
    )

    async def run():
        async with Client(build_server(engine)) as client:
            return await client.call_tool(name, arguments)

    return anyio.run(run)


def test_filter_dimension_outside_policy_allowlist_is_refused(tmp_path):
    result = _call_with_policy(
        tmp_path,
        {"dataset_class": "public", "approved_dimensions": ["Product"]},
        "aggregate_metric",
        {
            "metric_id": "Revenue",
            "start": CURRENT["start"],
            "end": CURRENT["end"],
            "filters": {"Region": ["North"]},
        },
    )
    assert "DIMENSION_NOT_APPROVED" in _error_text(result)


def test_breakdown_dimension_outside_policy_allowlist_is_refused(tmp_path):
    result = _call_with_policy(
        tmp_path,
        {"dataset_class": "public", "approved_dimensions": ["Product"]},
        "breakdown_change",
        {
            "metric_id": "Revenue",
            "dimension": "Region",
            "previous_start": PREVIOUS["start"],
            "previous_end": PREVIOUS["end"],
            "current_start": CURRENT["start"],
            "current_end": CURRENT["end"],
        },
    )
    assert "DIMENSION_NOT_APPROVED" in _error_text(result)


def test_public_dataset_is_served(tmp_path):
    result = _call_with_policy(
        tmp_path,
        {"dataset_class": "public"},
        "aggregate_metric",
        {"metric_id": "Revenue", "start": CURRENT["start"], "end": CURRENT["end"]},
    )
    assert not result.is_error


def test_dataset_hash_outside_policy_allowlist_is_refused(tmp_path):
    policy = _write(
        tmp_path / "policy.json",
        {"dataset_class": "synthetic", "approved_dataset_hashes": ["0" * 64]},
    )
    with pytest.raises(BIError) as caught:
        load_engine(EXAMPLES / "sales.csv", EXAMPLES / "business_config.json", policy)
    assert caught.value.code == "DATASET_NOT_APPROVED_FOR_MCP"


def test_unexpected_error_does_not_leak_details(monkeypatch):
    served = load_engine()

    def boom(*_args, **_kwargs):
        raise KeyError(r"C:\secret\path")

    monkeypatch.setattr(served.engine, "aggregate_metric", boom)

    async def run():
        async with Client(build_server(served)) as client:
            return await client.call_tool(
                "aggregate_metric",
                {"metric_id": "Revenue", "start": CURRENT["start"], "end": CURRENT["end"]},
            )

    text = _error_text(anyio.run(run))
    assert "secret" not in text and "Traceback" not in text
    assert "aggregate_metric" in text


@pytest.mark.parametrize("dataset_class", ["unknown", "confidential"])
def test_server_refuses_data_not_cleared_to_leave_the_machine(tmp_path, dataset_class):
    policy = _write(tmp_path / "policy.json", {"dataset_class": dataset_class})
    with pytest.raises(BIError) as caught:
        load_engine(EXAMPLES / "sales.csv", EXAMPLES / "business_config.json", policy)
    assert caught.value.code == "DATASET_NOT_APPROVED_FOR_MCP"


def test_custom_csv_without_policy_is_refused():
    with pytest.raises(BIError) as caught:
        load_engine(EXAMPLES / "sales.csv", EXAMPLES / "business_config.json", None)
    assert caught.value.code == "DATASET_NOT_APPROVED_FOR_MCP"


def test_server_refuses_unconfirmed_contract(tmp_path):
    contract = json.loads((EXAMPLES / "business_config.json").read_text(encoding="utf-8"))
    contract["confirmed"] = False
    policy = _write(tmp_path / "policy.json", {"dataset_class": "synthetic"})
    with pytest.raises(BIError) as caught:
        load_engine(EXAMPLES / "sales.csv", _write(tmp_path / "contract.json", contract), policy)
    assert caught.value.code == "CONTRACT_NOT_CONFIRMED"


def test_stdio_entry_point_serves_tools():
    params = StdioServerParameters(command=sys.executable, args=["-m", "bi_analyst.mcp_server"])

    async def run():
        async with Client(params) as client:
            tools = (await client.list_tools()).tools
            result = await client.call_tool(
                "compare_periods",
                {
                    "metric_id": "Revenue",
                    "previous_start": PREVIOUS["start"],
                    "previous_end": PREVIOUS["end"],
                    "current_start": CURRENT["start"],
                    "current_end": CURRENT["end"],
                },
            )
            return tools, result

    tools, result = anyio.run(run)
    assert len(tools) == 4
    assert not result.is_error
    assert result.structured_content["evidence_id"].startswith("EV_")
