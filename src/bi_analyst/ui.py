"""Single-user local experience with session-scoped storage and explicit semantics."""

from __future__ import annotations

import hashlib
import html
import io
import json
import os
import re
import uuid
import zipfile
from datetime import date
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from pathlib import Path
from typing import Any

import pandas as pd
import streamlit as st
from pydantic import ValidationError

from .bi import export_powerbi
from .contracts import (
    AnalysisRequest,
    BusinessContract,
    DataPolicy,
    Metric,
    Period,
    ValidatedAnalysisArtifact,
)
from .data import duplicate_counts, load_csv_bytes, read_csv_bytes
from .errors import BIError
from .provider import (
    OpenAICompatibleAdapter,
    RunBudgetLedger,
    available_live_providers,
    resolve_live_provider,
)
from .replay_fixtures import REPLAY_SCENARIOS, ReplayAdapter
from .runtime import AgentRunner
from .security import FORBIDDEN_TEXT, build_interactive_policy
from .semantics import propose_semantics
from .store import RunStore, cleanup_expired_sessions
from .workflow import analyze_deterministic, ingest_run

ROOT = Path(__file__).resolve().parents[2]

UNAVAILABLE = "Chưa đủ dữ liệu"


_VALIDATION_ISSUE_COPY = {
    "NO_DATA": (
        "CSV không có dòng dữ liệu.",
        "Bổ sung ít nhất một dòng dữ liệu rồi tạo phiên mới.",
    ),
    "SEMANTICS_UNCONFIRMED": (
        "Ý nghĩa nghiệp vụ chưa được xác nhận.",
        "Kiểm tra grain, Revenue, ngày và dimensions rồi xác nhận lại.",
    ),
    "SEMANTICS_INCOMPLETE": (
        "Mapping nghiệp vụ còn thiếu.",
        "Khai báo grain line-item, cột ngày và cột Revenue cộng được trước khi tiếp tục.",
    ),
    "MISSING_COLUMNS": (
        "Một hoặc nhiều cột đã mapping không có trong CSV.",
        "Chọn lại mapping theo header hiện có hoặc tải đúng CSV; ứng dụng không tự đoán cột thay thế.",
    ),
    "NULL_KEY": (
        "Khóa dòng hàng có giá trị thiếu.",
        "Bổ sung khóa cho các dòng bị thiếu hoặc chọn khóa dòng hàng đúng; không có row ID chi tiết để tự sửa.",
    ),
    "DUPLICATE_KEY": (
        "Khóa dòng hàng không duy nhất.",
        "Kiểm tra lại grain và các cột khóa. Policy hiện tại không tự gộp hoặc xóa dòng trùng.",
    ),
    "NO_ROW_KEY": (
        "Chưa khai báo khóa dòng hàng nên chưa chứng minh được tính duy nhất.",
        "Chọn các cột tạo thành khóa line-item nếu dataset có khóa đáng tin cậy.",
    ),
    "DUPLICATE_ROWS": (
        "Có các dòng nguồn giống hệt nhau.",
        "Đối chiếu nguồn và grain. Ứng dụng không tự xóa dòng trùng.",
    ),
    "DATE_PARSE_ERROR": (
        "Có giá trị ngày không khớp định dạng đã chọn.",
        "Chọn đúng định dạng ngày hoặc sửa giá trị trong CSV; ứng dụng không tự đổi ngày mơ hồ.",
    ),
    "NULL_DATE": (
        "Cột ngày phân tích có giá trị thiếu.",
        "Bổ sung ngày hợp lệ cho các dòng này trước khi phân tích hai kỳ.",
    ),
    "UNSUPPORTED_METRIC_TYPE": (
        "Metric không phải Revenue cộng được.",
        "Dùng mapping Revenue additive theo hợp đồng flagship.",
    ),
    "MONEY_PARSE_ERROR": (
        "Có giá trị Revenue sai định dạng, precision hoặc phạm vi.",
        "Sửa giá trị nguồn theo currency/scale đã xác nhận; ứng dụng không tự làm tròn hoặc ép kiểu.",
    ),
    "NEGATIVE_VALUES": (
        "Revenue có giá trị âm.",
        "Giữ nguyên nếu đây là returns theo policy hiện tại; không tự xóa giá trị âm.",
    ),
    "MONEY_OVERFLOW": (
        "Tổng Revenue vượt phạm vi số cố định được hỗ trợ.",
        "Kiểm tra unit/scale và dữ liệu nguồn trước khi tạo phiên mới.",
    ),
    "CURRENCY_MISMATCH": (
        "Giá trị currency không khớp đơn vị Revenue đã xác nhận.",
        "Chọn đúng currency hoặc sửa dữ liệu nguồn; một dataset chỉ dùng một currency.",
    ),
    "COVERAGE_UNKNOWN": (
        "Chưa xác nhận dữ liệu bao phủ đầy đủ khoảng khai báo.",
        "Chỉ chọn xác nhận coverage khi biết chắc dữ liệu đầy đủ; nếu chưa biết, giữ cảnh báo và không coi khoảng trống là zero.",
    ),
    "OUTSIDE_COVERAGE": (
        "Có bản ghi nằm ngoài khoảng coverage đã xác nhận.",
        "Đối chiếu khoảng coverage với nguồn rồi tạo phiên mới; không tự loại bản ghi.",
    ),
}


def _validation_issue_presentation(
    issue: dict, *, metric_null_policy: str = "reject"
) -> tuple[str, str, str, int, str]:
    """Return safe, actionable copy without inventing row-level diagnostics."""
    code = str(issue.get("code") or "UNKNOWN_ISSUE")
    severity = "warning" if issue.get("severity") == "warning" else "error"
    try:
        count = max(0, int(issue.get("count", 1)))
    except (TypeError, ValueError):
        count = 1
    if code == "NULL_METRIC":
        problem = "Revenue có giá trị thiếu."
        if metric_null_policy == "exclude":
            action = (
                "Policy exclude sẽ bỏ các amount thiếu khỏi phép cộng nhưng vẫn giữ limitation; "
                "không diễn giải chúng thành zero."
            )
        else:
            action = (
                "Policy reject hiện tại chặn phân tích. Bổ sung Revenue hợp lệ trong CSV; "
                "ứng dụng không tự thay null bằng zero."
            )
    else:
        problem, action = _VALIDATION_ISSUE_COPY.get(
            code,
            (
                "Hệ thống phát hiện một vấn đề chưa có hướng dẫn chuyên biệt.",
                "Không tự sửa dữ liệu. Xem mã và chi tiết kỹ thuật, rồi kiểm tra lại CSV và mappings.",
            ),
        )
    return code, problem, action, count, severity


def _analysis_status_presentation(status: str | None) -> tuple[str, str] | None:
    """Keep analytical sufficiency distinct from operational execution failures."""
    if status == "PARTIAL":
        return (
            "warning",
            "Phân tích hoàn thành một phần: các quan sát được chấp nhận và file JSON vẫn xem/tải được, nhưng còn thiếu nghĩa vụ nên chưa thể xuất Power BI đầy đủ.",
        )
    if status == "ABSTAINED":
        return (
            "warning",
            "Phân tích đã chạy nhưng bằng chứng hiện có chưa đủ để đưa ra kết luận được hỗ trợ.",
        )
    if status == "NEEDS_INPUT":
        return (
            "info",
            "Phân tích đang chờ một xác nhận về semantics hoặc phạm vi; đây không phải lỗi thực thi.",
        )
    if status in {"FAILED", "CANCELLED", "EXPIRED"}:
        return (
            "error",
            "Lượt chạy gặp lỗi vận hành, bị hủy hoặc hết hạn; không có kết luận được xác nhận.",
        )
    return None


def _export_unavailable_message(artifact: ValidatedAnalysisArtifact | None) -> str:
    if artifact is None:
        return "Chưa có analysis artifact hợp lệ khớp với lượt đang hiển thị nên không thể xuất Power BI."
    if artifact.execution_status != "succeeded":
        return "Lượt chạy chưa hoàn tất thành công nên không thể xuất Power BI."
    return {
        "partial": "Kết quả còn thiếu nghĩa vụ bắt buộc; vẫn có thể tải JSON, nhưng chưa thể xuất Power BI đầy đủ.",
        "abstained": "Bằng chứng chưa đủ cho kết luận; vẫn có thể tải JSON, nhưng không tạo dashboard có vẻ đã hoàn tất.",
        "needs_input": "Cần xác nhận thêm semantics hoặc phạm vi trước khi xuất Power BI đầy đủ.",
    }.get(
        artifact.sufficiency_status,
        "Chỉ analysis artifact completed mới đủ điều kiện xuất Power BI.",
    )


def _render_validation_report(validation: dict, contract: BusinessContract) -> None:
    readiness = validation.get("analysis_readiness")
    if readiness == "ready":
        st.success("Dữ liệu đã qua kiểm tra và sẵn sàng cho phân tích cục bộ.")
    else:
        st.error("Dữ liệu chưa sẵn sàng. Giữ nguyên các lỗi chặn và xử lý từng mục bên dưới.")
    null_policy = contract.metric("Revenue").null_policy
    for issue in validation.get("issues", []):
        code, problem, action, count, severity = _validation_issue_presentation(
            issue, metric_null_policy=null_policy
        )
        getattr(st, severity)(f"{code} · {problem} Số lượng: {count}.")
        st.caption("Cách xử lý: " + action)
    with st.expander("Mã và dữ liệu kiểm tra kỹ thuật", expanded=False):
        st.json(validation)


def _suggested_column_index(columns: list[str], suggestion: str | None) -> int | None:
    """Do not silently replace an unresolved semantic suggestion with the first column."""
    return columns.index(suggestion) if suggestion in columns else None


def _validated_artifact(report: dict, artifact_payload: object) -> ValidatedAnalysisArtifact | None:
    """Load the artifact only when it matches the analysis currently shown in the UI."""
    expected_fingerprint = report.get("validated_analysis_fingerprint")
    if not isinstance(expected_fingerprint, str) or not expected_fingerprint:
        return None
    if not isinstance(artifact_payload, dict):
        return None
    try:
        artifact = ValidatedAnalysisArtifact.model_validate(artifact_payload)
    except (TypeError, ValueError):
        return None
    return artifact if artifact.content_fingerprint == expected_fingerprint else None


def _root_comparison_result(artifact: ValidatedAnalysisArtifact | None) -> dict | None:
    """Select KPI evidence only by the validated artifact's explicit root IDs."""
    if artifact is None:
        return None
    for evidence_id in artifact.root_evidence_ids:
        result = artifact.evidence_registry.get(evidence_id)
        if result is None:
            result = next(
                (
                    item
                    for item in artifact.evidence_registry.values()
                    if isinstance(item, dict) and item.get("evidence_id") == evidence_id
                ),
                None,
            )
        if (
            isinstance(result, dict)
            and result.get("evidence_id") == evidence_id
            and result.get("tool") == "compare_periods"
            and isinstance(result.get("scope"), dict)
            and result["scope"].get("dimension") is None
        ):
            return result
    return None


def _plain_mapping(value: object) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    model_dump = getattr(value, "model_dump", None)
    if callable(model_dump):
        return model_dump(mode="json")
    return {}


def _plain_label(value: object, *, null_label: str = "(Thiếu giá trị)") -> str:
    """Return visible plain text while keeping null and empty strings distinct."""
    if value is None:
        return null_label
    text = str(value)
    if text == "":
        return "(Chuỗi rỗng)"
    return text


def _render_plain_text(value: object, *, null_label: str = "(Thiếu giá trị)") -> None:
    """Render dynamic labels without allowing Markdown links or emphasis."""
    st.text(_plain_label(value, null_label=null_label))


def _decimal(value: object) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None
    return number if number.is_finite() else None


def _format_number(value: object, *, scale: int, signed: bool = False) -> str:
    number = _decimal(value)
    if number is None:
        return UNAVAILABLE
    quantum = Decimal(1).scaleb(-scale)
    rounded = number.quantize(quantum, rounding=ROUND_HALF_UP)
    absolute = f"{abs(rounded):,.{scale}f}"
    localized = absolute.replace(",", "_").replace(".", ",").replace("_", ".")
    if rounded < 0:
        return "−" + localized
    if signed and rounded > 0:
        return "+" + localized
    return localized


def _format_money(value: object, *, unit: str, scale: int, signed: bool = False) -> str:
    formatted = _format_number(value, scale=scale, signed=signed)
    return formatted if formatted == UNAVAILABLE else f"{formatted} {_plain_label(unit)}"


def _format_percent(value: object, *, signed: bool = False) -> str:
    formatted = _format_number(value, scale=2, signed=signed)
    return formatted if formatted == UNAVAILABLE else formatted + "%"


def _observed_amount(bucket: object) -> object:
    values = _plain_mapping(bucket)
    if not values:
        return None
    status = values.get("status")
    is_observed = status in {None, "observed"}
    is_confirmed_zero = status == "known_zero" and values.get("coverage_confirmed") is True
    if not (is_observed or is_confirmed_zero):
        return None
    return values.get("amount")


def _observed_group_value(row: dict[str, Any], field: str) -> object:
    status = row.get(f"{field}_status")
    is_observed = status in {None, "observed"}
    is_confirmed_zero = (
        status == "known_zero" and row.get(f"{field}_coverage_confirmed") is True
    )
    if not (is_observed or is_confirmed_zero):
        return None
    return row.get(field)


def _kpi_presentation(result: dict | None) -> list[tuple[str, str]]:
    """Format authoritative comparison fields without deriving missing values."""
    if result is None:
        return []
    scope = _plain_mapping(result.get("scope"))
    data = _plain_mapping(result.get("data"))
    unit = str(scope.get("unit") or "")
    try:
        scale = int(scope.get("scale", 0))
    except (TypeError, ValueError):
        scale = 0
    return [
        (
            "Kỳ trước",
            _format_money(_observed_amount(data.get("previous")), unit=unit, scale=scale),
        ),
        (
            "Kỳ hiện tại",
            _format_money(_observed_amount(data.get("current")), unit=unit, scale=scale),
        ),
        (
            "Chênh lệch",
            _format_money(data.get("delta"), unit=unit, scale=scale, signed=True),
        ),
        ("Tăng trưởng", _format_percent(data.get("growth_pct"), signed=True)),
    ]


def _period_label(period: object) -> str:
    values = _plain_mapping(period)
    start = _plain_label(values.get("start"), null_label=UNAVAILABLE)
    end = _plain_label(values.get("end"), null_label=UNAVAILABLE)
    return f"[{start}, {end})"


def _filter_label(filters: object) -> str:
    values = _plain_mapping(filters)
    if not values:
        return "Tất cả trong phạm vi dữ liệu đã xuất"
    parts = []
    for dimension in sorted(values, key=str):
        raw_items = values[dimension]
        items = raw_items if isinstance(raw_items, list) else [raw_items]
        rendered = ", ".join(_plain_label(item) for item in items)
        parts.append(f"{_plain_label(dimension)} = {rendered}")
    return "; ".join(parts)


def _scope_label(
    scope: object,
    *,
    is_root: bool = False,
    group_label: object = None,
    has_group: bool = False,
) -> str:
    """Produce a complete business label; never shorten filters or merge null with empty."""
    values = _plain_mapping(scope)
    metric = _plain_label(values.get("metric_id"), null_label=UNAVAILABLE)
    unit = _plain_label(values.get("unit"), null_label=UNAVAILABLE)
    scale = _plain_label(values.get("scale"), null_label=UNAVAILABLE)
    parts = [
        f"Chỉ số: {metric} · Đơn vị: {unit} · Scale: {scale}",
        f"Kỳ trước: {_period_label(values.get('previous'))}",
        f"Kỳ hiện tại: {_period_label(values.get('current'))}",
        f"Bộ lọc: {_filter_label(values.get('filters'))}",
    ]
    parts.append("Phạm vi gốc" if is_root else "Phạm vi phân tích")
    dimension = values.get("dimension")
    if dimension is not None and has_group:
        parts.append(f"Nhóm: {_plain_label(dimension)} = {_plain_label(group_label)}")
    elif dimension is not None:
        parts.append(f"Chiều phân tích: {_plain_label(dimension)}")
    return " · ".join(parts)


def _evidence_sections(
    artifact: ValidatedAnalysisArtifact | None,
) -> tuple[list[dict], list[dict]]:
    """Return root breakdowns in request order, then every non-root evidence record."""
    if artifact is None:
        return [], []
    root_ids = set(artifact.root_evidence_ids)
    dimension_order = {
        dimension: index for index, dimension in enumerate(artifact.root_request.dimensions)
    }
    root_breakdowns = [
        artifact.evidence_registry[evidence_id]
        for evidence_id in artifact.root_evidence_ids
        if evidence_id in artifact.evidence_registry
        and artifact.evidence_registry[evidence_id].get("tool") == "breakdown_change"
    ]
    root_breakdowns.sort(
        key=lambda result: (
            dimension_order.get(_plain_mapping(result.get("scope")).get("dimension"), 10_000),
            str(result.get("evidence_id", "")),
        )
    )
    narrowed = [
        result
        for evidence_id, result in artifact.evidence_registry.items()
        if evidence_id not in root_ids and isinstance(result, dict)
    ]
    narrowed.sort(
        key=lambda result: (
            str(_plain_mapping(result.get("scope")).get("dimension") or ""),
            _filter_label(_plain_mapping(result.get("scope")).get("filters")),
            str(result.get("tool", "")),
            str(result.get("evidence_id", "")),
        )
    )
    return root_breakdowns, narrowed


def _breakdown_presentation(result: dict) -> tuple[pd.DataFrame, pd.DataFrame]:
    scope = _plain_mapping(result.get("scope"))
    data = _plain_mapping(result.get("data"))
    unit = str(scope.get("unit") or "")
    try:
        scale = int(scope.get("scale", 0))
    except (TypeError, ValueError):
        scale = 0
    rows = []
    chart_rows = []
    contribution_available = data.get("contribution_null_reason") is None
    for raw_row in data.get("groups", []):
        row = _plain_mapping(raw_row)
        label = _plain_label(row.get("label"))
        previous = _observed_group_value(row, "previous")
        current = _observed_group_value(row, "current")
        delta = row.get("delta") if previous is not None and current is not None else None
        contribution = row.get("net_contribution_pct") if contribution_available else None
        rows.append(
            {
                "Nhóm": label,
                "Kỳ trước": _format_money(previous, unit=unit, scale=scale),
                "Kỳ hiện tại": _format_money(current, unit=unit, scale=scale),
                "Chênh lệch": _format_money(delta, unit=unit, scale=scale, signed=True),
                "Đóng góp vào biến động ròng (%)": _format_percent(
                    contribution, signed=True
                ),
            }
        )
        chart_delta = _decimal(delta)
        if chart_delta is not None:
            chart_rows.append({"Nhóm": label, "Chênh lệch": float(chart_delta)})
    columns = [
        "Nhóm",
        "Kỳ trước",
        "Kỳ hiện tại",
        "Chênh lệch",
        "Đóng góp vào biến động ròng (%)",
    ]
    return pd.DataFrame(rows, columns=columns), pd.DataFrame(
        chart_rows, columns=["Nhóm", "Chênh lệch"]
    )


def _accepted_findings(artifact: ValidatedAnalysisArtifact | None) -> list:
    """Return only findings whose verdict is part of the validated artifact."""
    if artifact is None:
        return []
    return [record for record in artifact.findings if record.validation.accepted is True]


def _can_export_report(report: dict, artifact_payload: object) -> bool:
    artifact = _validated_artifact(report, artifact_payload)
    return bool(
        artifact is not None
        and artifact.execution_status == "succeeded"
        and artifact.sufficiency_status == "completed"
    )


def _artifact_status(artifact: ValidatedAnalysisArtifact | None) -> str | None:
    if artifact is None:
        return None
    if artifact.execution_status == "succeeded":
        return {
            "completed": "COMPLETED",
            "partial": "PARTIAL",
            "abstained": "ABSTAINED",
            "needs_input": "NEEDS_INPUT",
        }[artifact.sufficiency_status]
    return {
        "failed": "FAILED",
        "cancelled": "CANCELLED",
        "expired": "EXPIRED",
    }[artifact.execution_status]


def _downloadable_artifact(report: dict, artifact_payload: object) -> dict | None:
    """Bind the downloadable authoritative artifact to the report currently on screen."""
    artifact = _validated_artifact(report, artifact_payload)
    if artifact is None:
        return None
    return artifact.model_dump(mode="json")


def show_report(report, artifact_payload: object = None):
    artifact = _validated_artifact(report, artifact_payload)
    overall = _root_comparison_result(artifact)
    status = _artifact_status(artifact)
    validated_artifact_present = artifact is not None
    if not validated_artifact_present:
        st.warning(
            "Báo cáo cũ hoặc thiếu validated analysis artifact. Chạy lại để chỉ hiển thị kết quả đã xác nhận."
        )
        st.info("Không hiển thị KPI, biểu đồ hoặc kết luận từ nguồn không còn khớp.")
        return

    st.subheader("Kết quả phân tích doanh thu")
    st.caption("Câu hỏi nghiệp vụ")
    _render_plain_text(artifact.root_request.question, null_label=UNAVAILABLE)
    summary_columns = st.columns(4)
    summary_columns[0].caption("Hai kỳ")
    summary_columns[0].text(
        f"{_period_label(artifact.root_request.previous)} → "
        f"{_period_label(artifact.root_request.current)}"
    )
    summary_columns[1].caption("Phạm vi gốc")
    summary_columns[1].text(_filter_label(artifact.root_scope.filters))
    summary_columns[2].caption("Chế độ")
    summary_columns[2].text(
        {
            "deterministic": "Python cục bộ (deterministic)",
            "test_adapter": "Adapter kiểm thử",
            "live_agent": "LLM agent đã ghi nhận",
        }[artifact.mode]
    )
    summary_columns[3].caption("Trạng thái")
    summary_columns[3].text(
        {
            "COMPLETED": "Hoàn tất",
            "PARTIAL": "Hoàn thành một phần",
            "ABSTAINED": "Chưa đủ bằng chứng",
            "NEEDS_INPUT": "Cần thêm xác nhận",
            "FAILED": "Lỗi vận hành",
            "CANCELLED": "Đã hủy",
            "EXPIRED": "Đã hết hạn",
        }.get(status, UNAVAILABLE)
    )
    _render_plain_text(_scope_label(artifact.root_scope, is_root=True))
    contract = artifact.confirmed_contract_snapshot
    if contract.coverage_confirmed and contract.coverage is not None:
        _render_plain_text(
            "Coverage do người cung cấp xác nhận: "
            + _period_label(contract.coverage)
            + ". Đây là xác nhận đầu vào, không phải kiểm chứng độc lập về độ đầy đủ."
        )
    else:
        st.warning(
            "Coverage chưa được người cung cấp xác nhận; khoảng trống không được diễn giải thành zero."
        )

    status_presentation = _analysis_status_presentation(status)
    if status_presentation:
        level, message = status_presentation
        getattr(st, level)(message)

    st.subheader("Tổng quan doanh thu")
    if overall:
        cols = st.columns(4)
        for column, (title, value) in zip(cols, _kpi_presentation(overall)):
            column.metric(title, value)
        for warning in overall.get("warnings", []):
            st.warning(
                {
                    "COVERAGE_UNKNOWN": "Chưa xác nhận dữ liệu đầy đủ cho hai kỳ.",
                    "PERIOD_LENGTHS_DIFFER": "Hai kỳ có số ngày khác nhau; đang so sánh tổng, chưa chuẩn hóa theo ngày.",
                }.get(warning, warning)
            )
    else:
        st.info("Không có bằng chứng so sánh kỳ ở phạm vi gốc; KPI không được suy ra.")

    root_breakdowns, narrowed_evidence = _evidence_sections(artifact)
    if root_breakdowns:
        st.subheader("Đóng góp theo phạm vi gốc")
        st.caption(
            "Mỗi dimension là một lát cắt độc lập của cùng biến động ròng; không cộng các bảng với nhau."
        )
        for result in root_breakdowns:
            scope = _plain_mapping(result.get("scope"))
            dimension = _plain_label(scope.get("dimension"), null_label=UNAVAILABLE)
            st.markdown("#### Đóng góp theo")
            _render_plain_text(dimension)
            _render_plain_text(_scope_label(scope, is_root=True))
            display, chart = _breakdown_presentation(result)
            st.dataframe(display, hide_index=True, width="stretch")
            if not chart.empty:
                st.bar_chart(chart, x="Nhóm", y="Chênh lệch", color="#0D9488")
            else:
                st.info("Không có chênh lệch quan sát để vẽ biểu đồ cho phạm vi này.")
            st.caption(
                "Đóng góp = 100 × chênh lệch nhóm / chênh lệch ròng; tỷ lệ có thể lớn hơn "
                "100%, âm, hoặc Chưa đủ dữ liệu khi mẫu số bằng 0. Đây không phải thị phần."
            )

    findings = _accepted_findings(artifact)
    st.subheader("Kết luận đã được chấp nhận")
    if not findings:
        st.info("Artifact không có kết luận nào đã vượt qua toàn bộ kiểm tra.")
    for finding in findings:
        candidate = finding.candidate
        claim_label = "Quan sát" if candidate.claim_type == "observation" else "Đóng góp"
        st.markdown(f"**{candidate.finding_id} · {claim_label}**")
        _render_plain_text(candidate.text, null_label=UNAVAILABLE)
        _render_plain_text(
            _scope_label(
                candidate.scope,
                is_root=candidate.evidence_id in set(artifact.root_evidence_ids),
                group_label=candidate.label,
                has_group=candidate.group_index is not None,
            )
        )

    if narrowed_evidence:
        st.subheader("Bằng chứng ở phạm vi thu hẹp")
        st.info(
            "Các số dưới đây thuộc phạm vi riêng đã ghi trong artifact; không thay thế KPI của phạm vi gốc."
        )
        for result in narrowed_evidence:
            scope = _plain_mapping(result.get("scope"))
            if result.get("tool") == "breakdown_change":
                st.markdown("#### Phân rã theo")
                _render_plain_text(scope.get("dimension"))
            else:
                st.markdown("#### So sánh hai kỳ")
            _render_plain_text(_scope_label(scope))
            if result.get("tool") == "breakdown_change":
                display, chart = _breakdown_presentation(result)
                st.dataframe(display, hide_index=True, width="stretch")
                if not chart.empty:
                    st.bar_chart(chart, x="Nhóm", y="Chênh lệch", color="#0D9488")
            elif result.get("tool") == "compare_periods":
                comparison = dict(_kpi_presentation(result))
                st.dataframe(
                    pd.DataFrame([comparison]), hide_index=True, width="stretch"
                )

    st.subheader("Giới hạn và phần còn thiếu")
    for limitation in artifact.limitations:
        st.warning(_plain_label(limitation))
    if artifact.obligations.missing:
        st.info(
            "Các nghĩa vụ chưa đủ bằng chứng: "
            + ", ".join(_plain_label(item) for item in artifact.obligations.missing)
        )
    for error in artifact.errors:
        st.error(_plain_label(error.message))
    if artifact.clarification_request:
        st.info(_plain_label(artifact.clarification_request))
    if not artifact.limitations and not artifact.obligations.missing and not artifact.errors:
        st.caption("Artifact không ghi nhận giới hạn bổ sung.")

    with st.expander("Bằng chứng kỹ thuật và file nguồn", expanded=False):
        st.caption(
            "Phần này giữ mã, validation, trace và usage để đối chiếu; nội dung không thay đổi kết luận ở trên."
        )
        for finding in findings:
            candidate = finding.candidate
            st.json(
                {
                    "finding_id": candidate.finding_id,
                    "evidence_id": candidate.evidence_id,
                    "scope": candidate.scope.model_dump(mode="json"),
                    "field_refs": candidate.field_refs,
                    "validation": finding.validation.model_dump(mode="json"),
                },
                expanded=False,
            )
        st.json(
            {
                "content_fingerprint": artifact.content_fingerprint,
                "dataset_hash": artifact.dataset_hash,
                "contract_fingerprint": artifact.contract_fingerprint,
                "root_evidence_ids": artifact.root_evidence_ids,
                "evidence_registry": artifact.evidence_registry,
                "investigation_trace": [
                    item.model_dump(mode="json") for item in artifact.investigation_trace
                ],
                "usage": artifact.usage.model_dump(mode="json"),
            },
            expanded=False,
        )
        downloadable_artifact = _downloadable_artifact(report, artifact_payload)
        st.download_button(
            "Tải validated analysis JSON",
            json.dumps(downloadable_artifact, ensure_ascii=False, indent=2),
            "validated_analysis.json",
            "application/json",
        )


_AGENT_MODE_REPLAY = "Replay (Offline · Zero API Key)"
_AGENT_MODE_LIVE = "Live (OpenAI / Groq / Gemini Compatible API)"
_TRUSTED_CODE_RE = re.compile(r"^[A-Z][A-Z0-9_]{0,63}$")
_VALID_AGENT_TOOLS = frozenset({"aggregate_metric", "compare_periods", "breakdown_change"})
_REJECTION_EVENTS = frozenset(
    {"finish_rejected", "action_rejected", "prediction_rejected", "invalid_action", "retry"}
)

_REPLAY_SCENARIO_MAP = {item["id"]: item for item in REPLAY_SCENARIOS}
_AGENT_PRESET_OPTIONS = ["full_breakdown", "hypothesis_revision", "causal_abstention", "custom"]
_AGENT_PRESET_LABELS = {
    "full_breakdown": "Full Revenue Breakdown (Completed)",
    "hypothesis_revision": "Contradicted Hypothesis Revision (H1 -> H2)",
    "causal_abstention": "Causal Abstention (Why / Tại sao)",
    "custom": "Custom Question (Auto-routed)",
}
_AGENT_DEFAULT_QUESTIONS = {
    "full_breakdown": _REPLAY_SCENARIO_MAP["full_breakdown"]["question"],
    "hypothesis_revision": _REPLAY_SCENARIO_MAP["hypothesis_revision"]["question"],
    "causal_abstention": _REPLAY_SCENARIO_MAP["causal_abstention"]["question"],
    "custom": "What changed in revenue between January and February across Region and Product?",
}

_AGENT_TAB_CSS = """
<style>
.bi-agent-hero {
    border-left: 3px solid #0F766E;
    padding: 0.25rem 0 0.25rem 1rem;
    margin: 0.25rem 0 1rem 0;
    font-family: "Plus Jakarta Sans", "IBM Plex Sans", "Segoe UI", system-ui, -apple-system, sans-serif;
}
.bi-agent-hero-title {
    font-size: 1.35rem;
    font-weight: 700;
    letter-spacing: -0.015em;
    line-height: 1.25;
    margin: 0 0 0.35rem 0;
}
.bi-agent-hero-desc {
    font-size: 0.94rem;
    line-height: 1.5;
    max-width: 74ch;
    opacity: 0.86;
    margin: 0 0 0.75rem 0;
}
.bi-agent-guardrails {
    display: flex;
    flex-wrap: wrap;
    gap: 0.45rem;
}
.bi-agent-guardrail-pill {
    display: inline-flex;
    align-items: center;
    padding: 0.24rem 0.62rem;
    border: 1px solid rgba(15, 118, 110, 0.34);
    background: rgba(15, 118, 110, 0.08);
    border-radius: 4px;
    font-size: 0.78rem;
    font-weight: 600;
    line-height: 1.3;
}
.bi-agent-policy-notice {
    border: 1px solid rgba(180, 83, 9, 0.38);
    border-left: 4px solid #B45309;
    background: rgba(180, 83, 9, 0.07);
    border-radius: 5px;
    padding: 0.7rem 0.9rem;
    margin: 0.4rem 0 0.8rem 0;
    font-size: 0.86rem;
    line-height: 1.5;
}
.bi-agent-section-head {
    font-size: 1.08rem;
    font-weight: 700;
    letter-spacing: -0.01em;
    margin: 1.35rem 0 0.45rem 0;
    padding-bottom: 0.3rem;
    border-bottom: 1px solid rgba(148, 163, 184, 0.32);
    font-family: "Plus Jakarta Sans", "IBM Plex Sans", "Segoe UI", system-ui, -apple-system, sans-serif;
}
.bi-agent-telemetry-grid {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(136px, 1fr));
    gap: 0.55rem;
    margin: 0.6rem 0 0.5rem 0;
}
.bi-agent-telemetry-cell {
    border: 1px solid rgba(148, 163, 184, 0.32);
    background: rgba(148, 163, 184, 0.05);
    border-radius: 5px;
    padding: 0.55rem 0.7rem;
}
.bi-agent-telemetry-label {
    font-size: 0.75rem;
    opacity: 0.74;
    margin-bottom: 0.22rem;
    line-height: 1.2;
}
.bi-agent-telemetry-value {
    font-family: "IBM Plex Mono", "JetBrains Mono", ui-monospace, SFMono-Regular, Consolas, monospace;
    font-variant-numeric: tabular-nums;
    font-size: 0.92rem;
    font-weight: 600;
    line-height: 1.3;
    word-break: break-word;
}
.bi-agent-meta-bar {
    display: flex;
    flex-wrap: wrap;
    gap: 0.85rem;
    font-size: 0.8rem;
    opacity: 0.8;
    margin: 0.25rem 0 0.8rem 0;
    font-family: "IBM Plex Mono", "JetBrains Mono", ui-monospace, SFMono-Regular, Consolas, monospace;
}
.bi-agent-status-badge {
    display: inline-block;
    padding: 0.14rem 0.48rem;
    border-radius: 4px;
    font-family: "IBM Plex Mono", "JetBrains Mono", ui-monospace, SFMono-Regular, Consolas, monospace;
    font-size: 0.82rem;
    font-weight: 700;
}
.bi-tone-teal {
    color: #0F766E;
    border: 1px solid rgba(15, 118, 110, 0.42);
    background: rgba(15, 118, 110, 0.1);
}
.bi-tone-amber {
    color: #B45309;
    border: 1px solid rgba(180, 83, 9, 0.42);
    background: rgba(180, 83, 9, 0.1);
}
.bi-tone-cobalt {
    color: #1D4ED8;
    border: 1px solid rgba(29, 78, 216, 0.42);
    background: rgba(29, 78, 216, 0.1);
}
.bi-tone-crimson {
    color: #B91C1C;
    border: 1px solid rgba(185, 28, 28, 0.42);
    background: rgba(185, 28, 28, 0.1);
}
.bi-tone-slate {
    border: 1px solid rgba(148, 163, 184, 0.45);
    background: rgba(148, 163, 184, 0.12);
}
.bi-agent-stage-strip {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 0.35rem;
    margin: 0.2rem 0 0.85rem 0;
    font-size: 0.78rem;
}
.bi-agent-stage-node {
    padding: 0.18rem 0.5rem;
    border: 1px solid rgba(148, 163, 184, 0.35);
    border-radius: 4px;
    background: rgba(148, 163, 184, 0.06);
    font-weight: 500;
}
.bi-agent-stage-sep {
    opacity: 0.55;
    font-family: "IBM Plex Mono", ui-monospace, monospace;
}
.bi-agent-timeline {
    border-left: 2px solid rgba(148, 163, 184, 0.35);
    margin-left: 0.45rem;
    padding-left: 1rem;
    display: flex;
    flex-direction: column;
    gap: 0.6rem;
}
.bi-agent-step {
    border: 1px solid rgba(148, 163, 184, 0.3);
    border-left-width: 3px;
    border-radius: 5px;
    padding: 0.65rem 0.85rem;
    background: rgba(148, 163, 184, 0.04);
}
.bi-agent-step.accent-teal { border-left-color: #0F766E; }
.bi-agent-step.accent-cobalt { border-left-color: #1D4ED8; }
.bi-agent-step.accent-amber { border-left-color: #B45309; }
.bi-agent-step.accent-crimson { border-left-color: #B91C1C; }
.bi-agent-step.accent-slate { border-left-color: #64748B; }
.bi-agent-step-head {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 0.4rem;
    margin-bottom: 0.35rem;
}
.bi-agent-step-num {
    font-family: "IBM Plex Mono", "JetBrains Mono", ui-monospace, SFMono-Regular, Consolas, monospace;
    font-variant-numeric: tabular-nums;
    font-size: 0.78rem;
    font-weight: 700;
    opacity: 0.72;
    min-width: 1.6rem;
}
.bi-agent-chip {
    display: inline-block;
    padding: 0.12rem 0.45rem;
    border-radius: 4px;
    font-family: "IBM Plex Mono", "JetBrains Mono", ui-monospace, SFMono-Regular, Consolas, monospace;
    font-size: 0.75rem;
    font-weight: 600;
    line-height: 1.35;
}
.bi-agent-step-reason {
    font-size: 0.88rem;
    line-height: 1.48;
    max-width: 78ch;
    margin: 0.15rem 0 0 0;
}
.bi-agent-step-hyp {
    margin: 0.35rem 0 0.1rem 0;
    padding: 0.35rem 0.6rem;
    border-left: 2px solid rgba(29, 78, 216, 0.45);
    background: rgba(29, 78, 216, 0.05);
    font-size: 0.84rem;
    line-height: 1.45;
    max-width: 76ch;
}
.bi-agent-chip-row {
    display: flex;
    flex-wrap: wrap;
    gap: 0.35rem;
    margin-top: 0.4rem;
}
.bi-agent-ledger-banner {
    border: 1px solid rgba(15, 118, 110, 0.35);
    border-left: 4px solid #0F766E;
    background: rgba(15, 118, 110, 0.06);
    border-radius: 5px;
    padding: 0.6rem 0.85rem;
    margin: 0.35rem 0 0.65rem 0;
    font-size: 0.86rem;
    line-height: 1.45;
}
.bi-agent-ledger-grid {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(280px, 1fr));
    gap: 0.65rem;
    margin: 0.4rem 0 0.5rem 0;
}
.bi-agent-ledger-card {
    border: 1px solid rgba(148, 163, 184, 0.32);
    border-top-width: 3px;
    border-radius: 5px;
    padding: 0.7rem 0.85rem;
    background: rgba(148, 163, 184, 0.04);
}
.bi-agent-ledger-card.accent-amber { border-top-color: #B45309; }
.bi-agent-ledger-card.accent-teal { border-top-color: #0F766E; }
.bi-agent-ledger-card.accent-cobalt { border-top-color: #1D4ED8; }
.bi-agent-ledger-card.accent-slate { border-top-color: #64748B; }
.bi-agent-kv {
    display: grid;
    grid-template-columns: 118px 1fr;
    gap: 0.25rem 0.5rem;
    font-size: 0.82rem;
    margin-top: 0.45rem;
}
.bi-agent-kv-key { opacity: 0.72; }
.bi-agent-kv-val {
    font-family: "IBM Plex Mono", "JetBrains Mono", ui-monospace, SFMono-Regular, Consolas, monospace;
    word-break: break-word;
}
.bi-agent-abstain {
    border: 1px solid rgba(180, 83, 9, 0.42);
    border-left: 4px solid #B45309;
    background: rgba(180, 83, 9, 0.08);
    border-radius: 5px;
    padding: 0.85rem 1rem;
    margin: 0.45rem 0 0.8rem 0;
}
.bi-agent-abstain-title {
    font-size: 0.98rem;
    font-weight: 700;
    margin: 0 0 0.35rem 0;
}
.bi-agent-abstain-body {
    font-size: 0.88rem;
    line-height: 1.5;
    max-width: 78ch;
    margin: 0 0 0.5rem 0;
}
.bi-agent-finding {
    border: 1px solid rgba(148, 163, 184, 0.32);
    border-left: 3px solid #0F766E;
    border-radius: 5px;
    padding: 0.72rem 0.9rem;
    margin-bottom: 0.6rem;
    background: rgba(148, 163, 184, 0.04);
}
.bi-agent-finding.rejected {
    border-left-color: #B45309;
}
.bi-agent-finding-text {
    font-size: 0.92rem;
    line-height: 1.5;
    max-width: 78ch;
    margin: 0.35rem 0;
}
.bi-agent-finding-scope {
    font-size: 0.79rem;
    opacity: 0.76;
    line-height: 1.4;
    margin-top: 0.35rem;
}
.bi-agent-empty {
    border: 1px dashed rgba(148, 163, 184, 0.45);
    border-radius: 5px;
    padding: 1rem 1.1rem;
    margin-top: 0.75rem;
    font-size: 0.88rem;
    line-height: 1.5;
    opacity: 0.86;
}
@media (prefers-color-scheme: dark) {
    .bi-tone-teal {
        color: #5EEAD4;
        border-color: rgba(94, 234, 212, 0.45);
        background: rgba(15, 118, 110, 0.24);
    }
    .bi-tone-amber {
        color: #FBBF24;
        border-color: rgba(251, 191, 36, 0.45);
        background: rgba(180, 83, 9, 0.24);
    }
    .bi-tone-cobalt {
        color: #93C5FD;
        border-color: rgba(147, 197, 253, 0.45);
        background: rgba(29, 78, 216, 0.24);
    }
    .bi-tone-crimson {
        color: #FCA5A5;
        border-color: rgba(252, 165, 165, 0.45);
        background: rgba(185, 28, 28, 0.24);
    }
    .bi-tone-slate {
        color: #E2E8F0;
        border-color: rgba(148, 163, 184, 0.45);
        background: rgba(51, 65, 85, 0.48);
    }
    .bi-agent-guardrail-pill {
        color: #5EEAD4;
        border-color: rgba(94, 234, 212, 0.42);
        background: rgba(15, 118, 110, 0.22);
    }
    .bi-agent-policy-notice,
    .bi-agent-abstain {
        border-color: rgba(251, 191, 36, 0.45);
        border-left-color: #FBBF24;
        background: rgba(180, 83, 9, 0.2);
    }
    .bi-agent-ledger-banner {
        border-color: rgba(94, 234, 212, 0.42);
        border-left-color: #5EEAD4;
        background: rgba(15, 118, 110, 0.2);
    }
    .bi-agent-step-hyp {
        border-left-color: #93C5FD;
        background: rgba(29, 78, 216, 0.2);
    }
    .bi-agent-telemetry-cell,
    .bi-agent-step,
    .bi-agent-ledger-card,
    .bi-agent-finding {
        background: rgba(30, 41, 59, 0.55);
        border-color: rgba(148, 163, 184, 0.35);
    }
}
</style>
"""


def _safe_ui_text(value: object, *, fallback: str = "[redacted]") -> str:
    text = str(value) if value is not None else ""
    if text and FORBIDDEN_TEXT.search(text):
        return fallback
    return text


def _html_safe(value: object, *, fallback: str = "[redacted]") -> str:
    return html.escape(_safe_ui_text(value, fallback=fallback), quote=True)


def _sync_agent_preset_question() -> None:
    preset = st.session_state.get("agent_replay_scenario", "full_breakdown")
    st.session_state["agent_persisted_preset"] = preset
    if preset != st.session_state.get("agent_last_preset"):
        st.session_state["agent_last_preset"] = preset
        if preset != "custom" and preset in _AGENT_DEFAULT_QUESTIONS:
            st.session_state["agent_question"] = _AGENT_DEFAULT_QUESTIONS[preset]


def _on_agent_question_change() -> None:
    preset = st.session_state.get("agent_persisted_preset", "full_breakdown")
    current_question = str(st.session_state.get("agent_question", "")).strip()
    if (
        preset != "custom"
        and preset in _AGENT_DEFAULT_QUESTIONS
        and current_question != _AGENT_DEFAULT_QUESTIONS[preset].strip()
    ):
        st.session_state["agent_persisted_preset"] = "custom"
        st.session_state["agent_last_preset"] = "custom"
        if st.session_state.get("agent_exec_mode", _AGENT_MODE_REPLAY) != _AGENT_MODE_LIVE:
            st.session_state["agent_replay_scenario"] = "custom"


def _clear_agent_run_state() -> None:
    for key in (
        "agent_run_id",
        "agent_artifact",
        "agent_state",
        "agent_report",
        "agent_mode_label",
    ):
        st.session_state.pop(key, None)


def _status_tone_class(status: str | None) -> str:
    if status == "COMPLETED":
        return "bi-tone-teal"
    if status in {"ABSTAINED", "PARTIAL"}:
        return "bi-tone-amber"
    if status == "NEEDS_INPUT":
        return "bi-tone-cobalt"
    if status in {"FAILED", "CANCELLED", "EXPIRED"}:
        return "bi-tone-crimson"
    return "bi-tone-slate"


def _prediction_tone(status: str | None) -> tuple[str, str]:
    if status == "supported_by_observation":
        return "bi-tone-teal", "accent-teal"
    if status == "contradicted":
        return "bi-tone-amber", "accent-amber"
    if status == "proposed":
        return "bi-tone-cobalt", "accent-cobalt"
    return "bi-tone-slate", "accent-slate"


def _gate_tone_class(state: str) -> str:
    if state == "passed":
        return "bi-tone-teal"
    if state == "failed":
        return "bi-tone-amber"
    return "bi-tone-slate"


def _find_agent_requested_dimension(
    raw_trace: list[Any],
    start_index: int,
    tool: str | None,
    artifact: ValidatedAnalysisArtifact,
) -> str | None:
    if tool != "breakdown_change":
        return None
    current = raw_trace[start_index]
    if isinstance(current, dict):
        raw_dim = current.get("dimension")
        if isinstance(raw_dim, str) and raw_dim in artifact.confirmed_contract_snapshot.dimensions:
            return raw_dim
    for follow in raw_trace[start_index + 1 :]:
        if not isinstance(follow, dict):
            continue
        follow_event = follow.get("event")
        if follow_event == "tool_completed" and follow.get("tool") == "breakdown_change":
            eid = follow.get("evidence_id")
            if isinstance(eid, str) and eid in artifact.evidence_registry:
                dim = artifact.evidence_registry[eid].get("scope", {}).get("dimension")
                if isinstance(dim, str):
                    return dim
            break
        if follow_event in {"tool_requested", "finish", "ask"}:
            break
    return None


def _build_agent_trace_steps(
    artifact: ValidatedAnalysisArtifact,
    agent_state: dict[str, Any] | None,
) -> list[dict[str, Any]]:
    """Build ordered step-by-step audit cards combining runtime trace, predictions, and validator outcome."""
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

    predictions_by_id: dict[str, dict[str, Any]] = {}
    if isinstance(agent_state, dict) and isinstance(agent_state.get("predictions"), list):
        for item in agent_state["predictions"]:
            if isinstance(item, dict) and isinstance(item.get("prediction_id"), str):
                predictions_by_id[item["prediction_id"]] = item

    steps: list[dict[str, Any]] = []
    raw_trace = agent_state.get("trace") if isinstance(agent_state, dict) else None
    if isinstance(raw_trace, list) and raw_trace:
        for idx, entry in enumerate(raw_trace):
            if not isinstance(entry, dict):
                continue
            raw_event = str(entry.get("event") or "unknown")
            event = "rejection" if raw_event in _REJECTION_EVENTS else raw_event
            raw_tool = entry.get("tool")
            tool = raw_tool if raw_tool in _VALID_AGENT_TOOLS else None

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
            pred = predictions_by_id.get(prediction_id) if prediction_id else None
            supersedes = (
                entry.get("supersedes")
                if isinstance(entry.get("supersedes"), str)
                else (pred.get("supersedes") if isinstance(pred, dict) else None)
            )
            prediction_status: str | None = None
            if event == "prediction_checked" and isinstance(entry.get("status"), str):
                prediction_status = entry["status"]
            elif event == "prediction_proposed":
                prediction_status = "proposed"

            # Synthesize reason and hypothesis strictly from typed fields;
            # never expose raw model-authored entry["reason"], entry["hypothesis"], or ask text.
            reason: str | None = None
            hypothesis: str | None = None
            raw_code = entry.get("code")
            trusted_code = (
                raw_code
                if isinstance(raw_code, str) and _TRUSTED_CODE_RE.fullmatch(raw_code)
                else None
            )

            if event == "tool_requested":
                if tool == "compare_periods":
                    reason = "Requested compare_periods."
                elif tool == "breakdown_change":
                    dim = _find_agent_requested_dimension(raw_trace, idx, tool, artifact)
                    reason = (
                        f"Requested breakdown_change on {dim}."
                        if dim
                        else "Requested breakdown_change."
                    )
                elif tool == "aggregate_metric":
                    reason = "Requested aggregate_metric."
                else:
                    reason = "Requested analytical tool."
                if isinstance(pred, dict) and prediction_id:
                    pred_dim = pred.get("dimension")
                    pred_token = pred.get("label_token")
                    pred_expected = pred.get("expected")
                    hypothesis = f"Hypothesis {prediction_id}: {pred_dim} {pred_token} ({pred_expected})"
            elif event == "tool_completed":
                if tool and evidence_ids:
                    reason = f"Completed {tool} ({', '.join(evidence_ids)})."
                elif tool:
                    reason = f"Completed {tool}."
                else:
                    reason = "Completed analytical tool."
            elif event == "prediction_proposed":
                if isinstance(pred, dict) and prediction_id:
                    pred_dim = pred.get("dimension")
                    pred_token = pred.get("label_token")
                    pred_expected = pred.get("expected")
                    reason = (
                        f"Revised {prediction_id} superseding {supersedes} on {pred_dim} "
                        f"({pred_token}: {pred_expected})."
                        if supersedes
                        else f"Proposed {prediction_id} on {pred_dim} ({pred_token}: {pred_expected})."
                    )
                    hypothesis = f"{prediction_id}: {pred_dim} {pred_token} -> {pred_expected}"
                elif prediction_id:
                    reason = (
                        f"Revised {prediction_id} superseding {supersedes}."
                        if supersedes
                        else f"Proposed {prediction_id}."
                    )
                else:
                    reason = "Proposed structured prediction."
            elif event == "prediction_checked":
                if prediction_id and evidence_ids:
                    reason = (
                        f"Checked {prediction_id}: {prediction_status} against {evidence_ids[0]}."
                    )
                elif prediction_id:
                    reason = f"Checked {prediction_id}: {prediction_status}."
                else:
                    reason = "Checked structured prediction against evidence."
            elif event == "ask":
                reason = "Clarification requested on semantic or scope ambiguity."
            elif event == "finish":
                reason = "Completed investigation citing verified root evidence."
            elif trusted_code is not None:
                reason = f"{raw_event}: {trusted_code}"
            else:
                reason = f"Recorded {raw_event} event."

            steps.append(
                {
                    "step_index": len(steps) + 1,
                    "event": event,
                    "raw_event": raw_event,
                    "tool": tool,
                    "reason": reason,
                    "hypothesis": hypothesis,
                    "prediction_id": prediction_id,
                    "prediction_status": prediction_status,
                    "supersedes": supersedes,
                    "evidence_ids": evidence_ids,
                    "finding_ids": _findings_for(evidence_ids),
                }
            )
    else:
        for trace_event in artifact.investigation_trace:
            steps.append(
                {
                    "step_index": len(steps) + 1,
                    "event": trace_event.kind,
                    "raw_event": trace_event.kind,
                    "tool": trace_event.tool,
                    "reason": f"Recorded {trace_event.kind} trace event.",
                    "hypothesis": None,
                    "prediction_id": None,
                    "prediction_status": None,
                    "supersedes": None,
                    "evidence_ids": list(trace_event.evidence_ids),
                    "finding_ids": list(trace_event.finding_ids),
                }
            )

    status = _artifact_status(artifact) or "UNKNOWN"
    accepted_count = len(artifact.accepted_finding_ids)
    rejected_count = len(artifact.rejected_finding_ids)
    if artifact.goal_disposition == "unsupported_causal":
        verdict_reason = (
            f"Causal goal gate -> ABSTAINED (unsupported_causal): 0 accepted root findings; "
            f"4-gate validator blocked {rejected_count} root candidates (CAUSAL_GOAL_OUTSIDE_SCOPE)."
        )
    elif status == "ABSTAINED":
        verdict_reason = (
            f"4-gate finding_validation.py -> {status} ({artifact.goal_disposition}): "
            f"0 accepted root findings because evidence was insufficient to fulfill root obligations."
        )
    elif artifact.execution_status != "succeeded":
        error_codes = ", ".join(err.code for err in artifact.errors) or artifact.execution_status
        verdict_reason = f"Execution ended with {status} ({error_codes}); 0 accepted findings."
    else:
        verdict_reason = (
            f"4-gate finding_validation.py -> {status} ({artifact.goal_disposition}): "
            f"{accepted_count} accepted, {rejected_count} rejected across numerical, "
            "evidence_linkage, scope, and interpretation gates."
        )
    steps.append(
        {
            "step_index": len(steps) + 1,
            "event": "claim_validation",
            "raw_event": "claim_validation",
            "tool": None,
            "reason": verdict_reason,
            "hypothesis": None,
            "prediction_id": None,
            "prediction_status": status,
            "supersedes": None,
            "evidence_ids": list(artifact.root_evidence_ids),
            "finding_ids": list(artifact.accepted_finding_ids),
        }
    )
    return steps


def _render_agent_header() -> None:
    st.markdown(_AGENT_TAB_CSS, unsafe_allow_html=True)
    guardrails = [
        "3 Deterministic Read-Only Tools",
        "Opaque v0, v1... Egress",
        "4-Gate finding_validation.py",
        "EN / VI Causal Abstention",
    ]
    pills = "".join(
        f'<span class="bi-agent-guardrail-pill">{_html_safe(item)}</span>' for item in guardrails
    )
    st.markdown(
        f"""
        <div class="bi-agent-hero">
            <div class="bi-agent-hero-title">Interactive AI Agent</div>
            <p class="bi-agent-hero-desc">
                Trình điều tra BI giới hạn bước với hai chế độ: <strong>Replay</strong> chạy kịch bản
                tất định offline không cần API key, hoặc <strong>Live</strong> gọi model tương thích
                OpenAI / Groq / Gemini trên token ẩn danh. Mọi con số chỉ được tính bằng Python cục bộ
                và đi qua 4 cổng kiểm định độc lập trước khi xuất bản.
            </p>
            <div class="bi-agent-guardrails">{pills}</div>
        </div>
        """,
        unsafe_allow_html=True,
    )


def _render_agent_telemetry(
    artifact: ValidatedAnalysisArtifact,
    *,
    run_id: str,
    mode_label: str,
) -> None:
    status = _artifact_status(artifact) or "UNKNOWN"
    usage = artifact.usage
    sufficiency = artifact.sufficiency_status or "N/A"
    is_offline_replay = mode_label.startswith("Replay") or artifact.mode != "live_agent"
    calls_label = "Replay Steps (0 LLM Calls)" if is_offline_replay else "Model Calls"
    model_calls = str(usage.model_calls) if usage.model_calls is not None else "N/A"
    tool_calls = str(usage.tool_calls) if usage.tool_calls is not None else "N/A"
    if is_offline_replay:
        tokens_text = "N/A (offline)"
        cost_text = "N/A (offline)"
    else:
        if usage.input_tokens is not None and usage.output_tokens is not None:
            tokens_text = f"{usage.input_tokens:,} / {usage.output_tokens:,}"
        elif usage.input_tokens is not None:
            tokens_text = f"{usage.input_tokens:,} / N/A"
        elif usage.output_tokens is not None:
            tokens_text = f"N/A / {usage.output_tokens:,}"
        else:
            tokens_text = "N/A"
        cost_text = f"${usage.cost_usd:.4f}" if usage.cost_usd is not None else "N/A"
    elapsed_text = f"{usage.elapsed_seconds:.2f}s" if usage.elapsed_seconds is not None else "N/A"
    status_badge = (
        f'<span class="bi-agent-status-badge {_status_tone_class(status)}">'
        f"{_html_safe(status)}</span>"
    )
    cells = [
        ("Verdict", status_badge, True),
        ("Sufficiency", sufficiency, False),
        ("Goal Disposition", artifact.goal_disposition, False),
        (calls_label, model_calls, False),
        ("Tool Calls", tool_calls, False),
        ("Input / Output Tokens", tokens_text, False),
        ("Cost USD", cost_text, False),
        ("Elapsed", elapsed_text, False),
    ]
    cells_html = "".join(
        (
            '<div class="bi-agent-telemetry-cell">'
            f'<div class="bi-agent-telemetry-label">{_html_safe(label)}</div>'
            f'<div class="bi-agent-telemetry-value">{value if is_html else _html_safe(value)}</div>'
            "</div>"
        )
        for label, value, is_html in cells
    )
    st.markdown('<div class="bi-agent-section-head">Tổng quan lượt chạy</div>', unsafe_allow_html=True)
    st.markdown(f'<div class="bi-agent-telemetry-grid">{cells_html}</div>', unsafe_allow_html=True)
    st.markdown(
        '<div class="bi-agent-meta-bar">'
        f"<span>Mode: {_html_safe(mode_label)}</span>"
        f"<span>Run: {_html_safe(run_id[:12])}</span>"
        f"<span>Artifact SHA: {_html_safe(artifact.content_fingerprint[:12])}</span>"
        f"<span>Period: {_html_safe(_period_label(artifact.root_request.previous))} -&gt; "
        f"{_html_safe(_period_label(artifact.root_request.current))}</span>"
        "</div>",
        unsafe_allow_html=True,
    )


def _render_agent_timeline(
    steps: list[dict[str, Any]],
    artifact: ValidatedAnalysisArtifact,
) -> None:
    st.markdown(
        '<div class="bi-agent-section-head">Biên bản thực thi theo từng bước (Pipeline Trace)</div>',
        unsafe_allow_html=True,
    )
    stages = [
        "Hypothesis",
        "Tool Call",
        "Evidence EV_...",
        "Prediction Check / Revision",
        "Claim Validator",
        "Final Verdict / Abstention",
    ]
    stage_html = '<span class="bi-agent-stage-sep">&gt;</span>'.join(
        f'<span class="bi-agent-stage-node">{_html_safe(stage)}</span>' for stage in stages
    )
    st.markdown(f'<div class="bi-agent-stage-strip">{stage_html}</div>', unsafe_allow_html=True)

    run_status = _artifact_status(artifact)
    cards: list[str] = []
    for step in steps:
        event = str(step["event"])
        pred_status = step.get("prediction_status")
        if event == "tool_requested":
            accent, event_tone = "accent-cobalt", "bi-tone-cobalt"
        elif event == "tool_completed":
            accent, event_tone = "accent-teal", "bi-tone-teal"
        elif event == "prediction_proposed":
            accent, event_tone = "accent-cobalt", "bi-tone-cobalt"
        elif event == "prediction_checked":
            event_tone, accent = _prediction_tone(pred_status)
        elif event == "finish":
            if run_status == "ABSTAINED":
                accent, event_tone = "accent-amber", "bi-tone-amber"
            else:
                accent, event_tone = "accent-teal", "bi-tone-teal"
        elif event == "rejection":
            accent, event_tone = "accent-crimson", "bi-tone-crimson"
        elif event == "claim_validation":
            if run_status == "COMPLETED":
                accent, event_tone = "accent-teal", "bi-tone-teal"
            elif run_status in {"ABSTAINED", "PARTIAL"}:
                accent, event_tone = "accent-amber", "bi-tone-amber"
            elif run_status in {"FAILED", "CANCELLED", "EXPIRED"}:
                accent, event_tone = "accent-crimson", "bi-tone-crimson"
            else:
                accent, event_tone = "accent-slate", "bi-tone-slate"
        else:
            accent, event_tone = "accent-slate", "bi-tone-slate"

        badges = [
            f'<span class="bi-agent-step-num">{step["step_index"]:02d}</span>',
            f'<span class="bi-agent-chip {event_tone}">{_html_safe(event)}</span>',
        ]
        if step.get("tool"):
            badges.append(
                f'<span class="bi-agent-chip bi-tone-slate">{_html_safe(step["tool"])}</span>'
            )
        if step.get("prediction_id"):
            badges.append(
                f'<span class="bi-agent-chip bi-tone-cobalt">{_html_safe(step["prediction_id"])}</span>'
            )
        if step.get("supersedes"):
            badges.append(
                f'<span class="bi-agent-chip bi-tone-amber">'
                f'supersedes {_html_safe(step["supersedes"])}</span>'
            )
        if pred_status and event in {"prediction_checked", "claim_validation"}:
            status_cls = (
                _status_tone_class(pred_status)
                if event == "claim_validation"
                else _prediction_tone(pred_status)[0]
            )
            badges.append(
                f'<span class="bi-agent-chip {status_cls}">{_html_safe(pred_status)}</span>'
            )

        body_parts: list[str] = []
        if step.get("hypothesis"):
            body_parts.append(
                f'<div class="bi-agent-step-hyp"><strong>Hypothesis:</strong> '
                f'{_html_safe(step["hypothesis"])}</div>'
            )
        if step.get("reason"):
            body_parts.append(
                f'<p class="bi-agent-step-reason">{_html_safe(step["reason"])}</p>'
            )

        chips: list[str] = [
            f'<span class="bi-agent-chip bi-tone-teal">{_html_safe(eid)}</span>'
            for eid in step.get("evidence_ids", [])
        ]
        chips.extend(
            f'<span class="bi-agent-chip bi-tone-slate">{_html_safe(fid)}</span>'
            for fid in step.get("finding_ids", [])
        )
        if chips:
            body_parts.append(f'<div class="bi-agent-chip-row">{"".join(chips)}</div>')

        cards.append(
            f'<div class="bi-agent-step {accent}">'
            f'<div class="bi-agent-step-head">{"".join(badges)}</div>'
            f'{"".join(body_parts)}'
            "</div>"
        )
    st.markdown(f'<div class="bi-agent-timeline">{"".join(cards)}</div>', unsafe_allow_html=True)


def _load_demo_local_label_map() -> dict[str, dict[str, str]]:
    """Build local dimension -> token -> raw_label bridge matching PayloadBuilder sorting."""
    try:
        sales_path = ROOT / "examples" / "sales.csv"
        contract_path = ROOT / "examples" / "business_config.json"
        contract = BusinessContract.model_validate_json(contract_path.read_text(encoding="utf-8"))
        policy = DataPolicy(dataset_class="synthetic")
        raw_bytes = read_csv_bytes(sales_path, policy)
        dataset = load_csv_bytes(raw_bytes, policy)
    except (BIError, ValidationError, OSError):
        return {}
    token_map: dict[str, dict[str, str]] = {}
    for dimension, column in contract.dimensions.items():
        if column not in dataset.frame.columns:
            continue
        values = {
            None if value in contract.null_tokens else value
            for value in dataset.frame[column]
        }
        sorted_values = sorted(values, key=lambda v: (v is not None, v or ""))
        token_map[dimension] = {
            f"v{index}": _plain_label(value)
            for index, value in enumerate(sorted_values)
        }
    return token_map


def _format_local_token_label(
    dimension: object,
    token: object,
    local_labels: dict[str, dict[str, str]] | None,
) -> str:
    token_str = str(token) if token is not None else "?"
    dim_str = str(dimension) if dimension is not None else ""
    raw_label = (local_labels or {}).get(dim_str, {}).get(token_str)
    if raw_label is not None:
        return f"{token_str} · {raw_label} (local label, never sent)"
    return token_str


def _render_hypothesis_ledger(
    predictions: list[dict[str, Any]],
    *,
    local_labels: dict[str, dict[str, str]] | None = None,
) -> None:
    if not predictions:
        return
    resolved_labels = _load_demo_local_label_map() if local_labels is None else local_labels
    st.markdown(
        '<div class="bi-agent-section-head">Sổ theo dõi &amp; tự hiệu chỉnh giả thuyết (Hypothesis Ledger)</div>',
        unsafe_allow_html=True,
    )
    by_id = {
        str(item.get("prediction_id")): item
        for item in predictions
        if isinstance(item, dict) and item.get("prediction_id")
    }
    revisions = [item for item in predictions if isinstance(item, dict) and item.get("supersedes")]
    for rev in revisions:
        old_id = str(rev["supersedes"])
        new_id = str(rev.get("prediction_id") or "")
        old_item = by_id.get(old_id, {})
        old_token = _format_local_token_label(
            old_item.get("dimension") or rev.get("dimension"),
            old_item.get("label_token", "?"),
            resolved_labels,
        )
        old_status = old_item.get("status", "unknown")
        new_token = _format_local_token_label(
            rev.get("dimension"),
            rev.get("label_token", "?"),
            resolved_labels,
        )
        new_status = rev.get("status", "unknown")
        st.markdown(
            '<div class="bi-agent-ledger-banner">'
            f"<strong>Self-Correction Chain:</strong> "
            f'<code>{_html_safe(old_id)}</code> (<code>{_html_safe(old_token)}</code> · '
            f'<code>{_html_safe(old_status)}</code>) -&gt; '
            f'<code>{_html_safe(new_id)}</code> (<code>{_html_safe(new_token)}</code> · '
            f'<code>{_html_safe(new_status)}</code>, <code>supersedes {_html_safe(old_id)}</code>)'
            "</div>",
            unsafe_allow_html=True,
        )

    cards: list[str] = []
    for item in predictions:
        if not isinstance(item, dict):
            continue
        pid = str(item.get("prediction_id") or "H?")
        status = str(item.get("status") or "proposed")
        tone_cls, accent_cls = _prediction_tone(status)
        supersedes = item.get("supersedes")
        token_display = _format_local_token_label(
            item.get("dimension"),
            item.get("label_token"),
            resolved_labels,
        )
        ev_chips = "".join(
            f'<span class="bi-agent-chip bi-tone-teal">{_html_safe(eid)}</span>'
            for eid in (item.get("evidence_ids") or [])
        ) or '<span class="bi-agent-chip bi-tone-slate">Chưa đối chiếu</span>'
        supersedes_badge = (
            f'<span class="bi-agent-chip bi-tone-amber">supersedes {_html_safe(supersedes)}</span>'
            if supersedes
            else ""
        )
        cards.append(
            f'<div class="bi-agent-ledger-card {accent_cls}">'
            '<div class="bi-agent-step-head">'
            f'<span class="bi-agent-chip bi-tone-cobalt">{_html_safe(pid)}</span>'
            f'<span class="bi-agent-chip {tone_cls}">{_html_safe(status)}</span>'
            f"{supersedes_badge}"
            "</div>"
            '<div class="bi-agent-kv">'
            f'<div class="bi-agent-kv-key">Dimension</div><div class="bi-agent-kv-val">{_html_safe(item.get("dimension"))}</div>'
            f'<div class="bi-agent-kv-key">Opaque Token</div><div class="bi-agent-kv-val">{_html_safe(token_display)}</div>'
            f'<div class="bi-agent-kv-key">Expected</div><div class="bi-agent-kv-val">{_html_safe(item.get("expected"))}</div>'
            f'<div class="bi-agent-kv-key">Supersedes</div><div class="bi-agent-kv-val">{_html_safe(supersedes or "—")}</div>'
            "</div>"
            f'<div class="bi-agent-chip-row">{ev_chips}</div>'
            "</div>"
        )
    st.markdown(f'<div class="bi-agent-ledger-grid">{"".join(cards)}</div>', unsafe_allow_html=True)
    st.caption(
        "Nhãn nghiệp vụ gốc được giữ cục bộ trên máy; agent chỉ đăng ký và kiểm định trên token ẩn danh (v0, v1...)."
    )


def _render_finding_card(
    record: Any,
    artifact: ValidatedAnalysisArtifact,
    *,
    rejected: bool = False,
) -> None:
    candidate = record.candidate
    validation = record.validation
    claim_label = "Quan sát" if candidate.claim_type == "observation" else "Đóng góp"
    gates = [
        ("numerical", validation.numerical),
        ("evidence_linkage", validation.evidence_linkage),
        ("scope", validation.scope),
        ("interpretation", validation.interpretation),
    ]
    gate_chips = "".join(
        f'<span class="bi-agent-chip {_gate_tone_class(state)}">'
        f"{_html_safe(name)}: {_html_safe(state)}</span>"
        for name, state in gates
    )
    scope_text = _scope_label(
        candidate.scope,
        is_root=candidate.evidence_id in set(artifact.root_evidence_ids),
        group_label=candidate.label,
        has_group=candidate.group_index is not None,
    )
    reasons_html = ""
    if validation.reasons:
        reason_chips = "".join(
            f'<span class="bi-agent-chip bi-tone-amber">{_html_safe(code)}</span>'
            for code in validation.reasons
        )
        reasons_html = f'<div class="bi-agent-chip-row">{reason_chips}</div>'
    card_cls = "bi-agent-finding rejected" if rejected else "bi-agent-finding"
    st.markdown(
        f'<div class="{card_cls}">'
        '<div class="bi-agent-step-head">'
        f'<span class="bi-agent-chip bi-tone-cobalt">{_html_safe(candidate.finding_id)}</span>'
        f'<span class="bi-agent-chip bi-tone-slate">{_html_safe(claim_label)}</span>'
        f'<span class="bi-agent-chip bi-tone-teal">{_html_safe(candidate.evidence_id)}</span>'
        "</div>"
        f'<div class="bi-agent-chip-row">{gate_chips}</div>'
        f'<div class="bi-agent-finding-text">{_html_safe(candidate.text)}</div>'
        f"{reasons_html}"
        f'<div class="bi-agent-finding-scope">{_html_safe(scope_text)}</div>'
        "</div>",
        unsafe_allow_html=True,
    )


def _render_agent_findings_and_breakdowns(artifact: ValidatedAnalysisArtifact) -> None:
    status = _artifact_status(artifact) or "UNKNOWN"
    accepted = _accepted_findings(artifact)
    rejected = [record for record in artifact.findings if not record.validation.accepted]

    st.markdown(
        '<div class="bi-agent-section-head">Kiểm định 4 cổng &amp; Kết luận (4-Gate Claim Validator)</div>',
        unsafe_allow_html=True,
    )

    if artifact.goal_disposition == "unsupported_causal" or status == "ABSTAINED":
        is_causal = artifact.goal_disposition == "unsupported_causal"
        missing_text = ", ".join(artifact.obligations.missing) or (
            "goal.causal_explanation" if is_causal else "unfulfilled_root_obligations"
        )
        limitation_items = "".join(
            f"<li>{_html_safe(item)}</li>" for item in artifact.limitations
        )
        reason_chip = (
            '<span class="bi-agent-chip bi-tone-amber">CAUSAL_GOAL_OUTSIDE_SCOPE</span>'
            if is_causal
            else '<span class="bi-agent-chip bi-tone-amber">INSUFFICIENT_EVIDENCE</span>'
        )
        abstain_title = (
            "Từ chối kết luận nhân quả — không xuất bản kết luận gốc được chấp nhận"
            if is_causal
            else "Chưa đủ bằng chứng định lượng — từ chối xuất bản kết luận gốc"
        )
        abstain_body = (
            "Câu hỏi yêu cầu giải thích nguyên nhân (<em>why / tại sao</em>). Đóng góp kế toán từ "
            "dữ liệu doanh số không chứng minh được quan hệ nhân quả bên ngoài, nên hệ thống chủ động "
            "từ chối kết luận với <code>accepted_finding_ids = []</code> và giữ nguyên toàn bộ bằng chứng "
            "mô tả để đối soát."
            if is_causal
            else "Bằng chứng thu thập được chưa đáp ứng đủ nghĩa vụ phân tích ở phạm vi gốc, nên hệ thống "
            "giữ <code>accepted_finding_ids = []</code> thay vì suy diễn kết luận."
        )
        st.markdown(
            '<div class="bi-agent-abstain">'
            '<div class="bi-agent-step-head">'
            '<span class="bi-agent-status-badge bi-tone-amber">ABSTAINED</span>'
            f'<span class="bi-agent-chip bi-tone-amber">{_html_safe(artifact.goal_disposition)}</span>'
            f"{reason_chip}"
            "</div>"
            f'<div class="bi-agent-abstain-title">{abstain_title}</div>'
            f'<p class="bi-agent-abstain-body">{abstain_body}</p>'
            f'<div class="bi-agent-kv">'
            f'<div class="bi-agent-kv-key">Accepted Root</div><div class="bi-agent-kv-val">0 / {len(artifact.findings)} (accepted_finding_ids = [])</div>'
            f'<div class="bi-agent-kv-key">Missing Goal</div><div class="bi-agent-kv-val">{_html_safe(missing_text)}</div>'
            "</div>"
            f"<ul>{limitation_items}</ul>"
            "</div>",
            unsafe_allow_html=True,
        )
        if rejected:
            with st.expander(
                f"Xem {len(rejected)} ứng viên kết luận bị chặn bởi 4-Gate Validator",
                expanded=False,
            ):
                for record in rejected:
                    _render_finding_card(record, artifact, rejected=True)
        return

    if artifact.errors:
        for err in artifact.errors:
            st.error(f"{err.code}: {_safe_ui_text(err.message)}")

    if not accepted:
        st.info("Lượt chạy không có kết luận nào vượt qua đủ 4 cổng kiểm định.")
    else:
        for record in accepted:
            _render_finding_card(record, artifact, rejected=False)

    if rejected:
        with st.expander(
            f"Xem {len(rejected)} ứng viên kết luận không được chấp nhận",
            expanded=False,
        ):
            for record in rejected:
                _render_finding_card(record, artifact, rejected=True)

    root_breakdowns, narrowed_evidence = _evidence_sections(artifact)
    if root_breakdowns:
        st.markdown(
            '<div class="bi-agent-section-head">Phân rã đóng góp theo chiều đã xác minh</div>',
            unsafe_allow_html=True,
        )
        st.caption(
            "Mỗi dimension là một lát cắt độc lập của cùng biến động ròng; không cộng các bảng với nhau."
        )
        for result in root_breakdowns:
            scope = _plain_mapping(result.get("scope"))
            dimension = _plain_label(scope.get("dimension"), null_label=UNAVAILABLE)
            st.markdown("#### Phân rã theo")
            _render_plain_text(dimension)
            _render_plain_text(_scope_label(scope, is_root=True))
            display, chart = _breakdown_presentation(result)
            st.dataframe(display, hide_index=True, width="stretch")
            if not chart.empty:
                st.bar_chart(chart, x="Nhóm", y="Chênh lệch", color="#0D9488")
    if narrowed_evidence:
        with st.expander("Bằng chứng ở phạm vi thu hẹp (Narrowed Scope)", expanded=False):
            for result in narrowed_evidence:
                scope = _plain_mapping(result.get("scope"))
                _render_plain_text(_scope_label(scope))
                if result.get("tool") == "breakdown_change":
                    display, _ = _breakdown_presentation(result)
                    st.dataframe(display, hide_index=True, width="stretch")

    if artifact.limitations or artifact.obligations.missing or artifact.clarification_request:
        with st.expander("Giới hạn và nghĩa vụ còn thiếu", expanded=False):
            for limitation in artifact.limitations:
                st.caption("• " + _safe_ui_text(limitation))
            if artifact.obligations.missing:
                st.caption(
                    "Nghĩa vụ còn thiếu: "
                    + ", ".join(_safe_ui_text(item) for item in artifact.obligations.missing)
                )
            if artifact.sufficiency_status == "needs_input" or artifact.clarification_request:
                st.info(
                    "Semantic or scope clarification is required before quantitative conclusions can be finalized."
                )


def _render_interactive_agent_tab(store: RunStore) -> None:
    _render_agent_header()
    st.caption(
        "Tab này luôn dùng dataset giả lập examples/sales.csv; nguồn dữ liệu ở sidebar chỉ áp dụng cho Tab 1."
    )

    exec_mode = st.radio(
        "Chế độ thực thi Interactive Agent",
        [_AGENT_MODE_REPLAY, _AGENT_MODE_LIVE],
        key="agent_exec_mode",
        horizontal=True,
    )
    is_live = exec_mode == _AGENT_MODE_LIVE

    selected_scenario = str(st.session_state.get("agent_persisted_preset", "full_breakdown"))
    selected_provider = "openai"
    live_model = ""
    live_max_cost = 0.50

    if not is_live:
        if "agent_persisted_preset" not in st.session_state:
            st.session_state["agent_persisted_preset"] = "full_breakdown"
        if "agent_replay_scenario" not in st.session_state:
            st.session_state["agent_replay_scenario"] = st.session_state["agent_persisted_preset"]
        selected_scenario = st.selectbox(
            "Kịch bản Replay",
            options=_AGENT_PRESET_OPTIONS,
            format_func=lambda key: _AGENT_PRESET_LABELS.get(key, key),
            key="agent_replay_scenario",
            on_change=_sync_agent_preset_question,
        )
        st.session_state["agent_persisted_preset"] = selected_scenario
        if selected_scenario in _REPLAY_SCENARIO_MAP:
            st.caption(_REPLAY_SCENARIO_MAP[selected_scenario]["description"])
        else:
            st.caption(
                "Tự động điều tuyến offline dựa trên câu hỏi tùy chỉnh (hỗ trợ cả câu hỏi nhân quả và giả thuyết)."
            )
        if "agent_last_preset" not in st.session_state:
            st.session_state["agent_last_preset"] = selected_scenario
        if "agent_question" not in st.session_state:
            st.session_state["agent_question"] = _AGENT_DEFAULT_QUESTIONS[selected_scenario]
        elif selected_scenario != st.session_state.get("agent_last_preset"):
            st.session_state["agent_last_preset"] = selected_scenario
            if selected_scenario != "custom":
                st.session_state["agent_question"] = _AGENT_DEFAULT_QUESTIONS[selected_scenario]
    else:
        if "agent_question" not in st.session_state:
            st.session_state["agent_question"] = _AGENT_DEFAULT_QUESTIONS["full_breakdown"]
        st.markdown(
            '<div class="bi-agent-policy-notice">'
            "<strong>Chính sách Egress cho chế độ Live:</strong> Chỉ chạy trên dataset giả lập "
            '(<code>dataset_class="synthetic"</code>), mã hóa nhãn thành token ẩn danh '
            "(<code>v0, v1...</code>), chặn mẫu nhạy cảm (email/credential/key) bằng FORBIDDEN_TEXT "
            "và áp dụng giới hạn chi phí/số lượt gọi hữu hạn. API key chỉ được đọc từ biến môi trường "
            "gắn với nhà cung cấp được máy chủ cho phép."
            "</div>",
            unsafe_allow_html=True,
        )
        try:
            providers = available_live_providers()
        except BIError as error:
            _clear_agent_run_state()
            safe_msg = _safe_ui_text(
                error.message, fallback="Cấu hình nhà cung cấp Live không hợp lệ."
            )
            st.error(f"{error.code}: {safe_msg}")
            return
        if (
            "agent_live_provider" in st.session_state
            and st.session_state["agent_live_provider"] not in providers
        ):
            st.session_state.pop("agent_live_provider", None)
        cfg_left, cfg_right = st.columns(2)
        with cfg_left:
            selected_provider = st.selectbox(
                "Nhà cung cấp Live (Allowlisted)",
                options=list(providers.keys()),
                format_func=lambda k: providers[k]["label"],
                key="agent_live_provider",
            )
            live_model = st.text_input(
                "Model ID",
                value=os.getenv("BI_ANALYST_LLM_MODEL", "gpt-4o-mini"),
                placeholder="gpt-4o-mini / llama-3.3-70b-versatile / gemini-2.5-flash",
                key="agent_live_model",
            )
        with cfg_right:
            live_max_cost = st.number_input(
                "Giới hạn chi phí tối đa (USD)",
                min_value=0.01,
                max_value=10.0,
                value=0.50,
                step=0.05,
                format="%.2f",
                key="agent_live_max_cost",
            )
        selected_spec = providers[selected_provider]
        st.caption(
            f"Endpoint: {selected_spec['endpoint']} · Credential Env Var: {selected_spec['api_key_env']}"
        )
        candidate_sensitive = [
            live_model,
            st.session_state.get("agent_question", ""),
        ]
        if (
            not any(
                FORBIDDEN_TEXT.search(text)
                for text in candidate_sensitive
                if isinstance(text, str)
            )
            and not os.getenv(selected_spec["api_key_env"], "").strip()
        ):
            st.info(
                f"Biến môi trường {selected_spec['api_key_env']} chưa được cấu hình trong tiến trình UI này. "
                "Khi chạy bằng Docker Compose, chế độ Live nên được thực thi qua API tại "
                "http://127.0.0.1:8030/docs."
            )

    agent_question = st.text_area(
        "Câu hỏi cho Interactive Agent",
        key="agent_question",
        height=88,
        on_change=_on_agent_question_change,
    )
    date_cols = st.columns(4)
    prev_start = date_cols[0].date_input("Kỳ trước · từ", date(2026, 1, 1), key="agent_prev_start")
    prev_end = date_cols[1].date_input(
        "Kỳ trước · đến (loại trừ)", date(2026, 2, 1), key="agent_prev_end"
    )
    curr_start = date_cols[2].date_input(
        "Kỳ hiện tại · từ", date(2026, 2, 1), key="agent_curr_start"
    )
    curr_end = date_cols[3].date_input(
        "Kỳ hiện tại · đến (loại trừ)", date(2026, 3, 1), key="agent_curr_end"
    )
    agent_dimensions = st.multiselect(
        "Chiều phân tích",
        options=["Region", "Product"],
        default=["Region", "Product"],
        key="agent_dimensions",
    )

    if st.button("Chạy Interactive Agent", type="primary", key="agent_launch_btn"):
        sensitive_inputs: list[str] = [agent_question, *agent_dimensions]
        if is_live:
            sensitive_inputs.append(live_model)
        if any(FORBIDDEN_TEXT.search(text) for text in sensitive_inputs if isinstance(text, str)):
            _clear_agent_run_state()
            st.error(
                "SENSITIVE_TEXT: Câu hỏi chứa nội dung nhạy cảm (email/token/key) nên đã bị chặn cục bộ."
            )
            return
        if not agent_question.strip():
            st.warning("Vui lòng nhập câu hỏi nghiệp vụ trước khi chạy Interactive Agent.")
            return
        if prev_end <= prev_start:
            st.warning("Kỳ trước không hợp lệ: ngày kết thúc (loại trừ) phải sau ngày bắt đầu.")
            return
        if curr_end <= curr_start:
            st.warning("Kỳ hiện tại không hợp lệ: ngày kết thúc (loại trừ) phải sau ngày bắt đầu.")
            return
        if max(prev_start, curr_start) < min(prev_end, curr_end):
            st.warning(
                "Hai khoảng thời gian đang chồng lặp: kỳ trước và kỳ hiện tại không được giao nhau."
            )
            return
        try:
            analysis_request = AnalysisRequest(
                question=agent_question.strip(),
                metric_id="Revenue",
                previous=Period(start=prev_start, end=prev_end),
                current=Period(start=curr_start, end=curr_end),
                dimensions=list(agent_dimensions),
            )
            sales_path = ROOT / "examples" / "sales.csv"
            contract_path = ROOT / "examples" / "business_config.json"
            contract = BusinessContract.model_validate_json(
                contract_path.read_text(encoding="utf-8")
            )
            raw_bytes = read_csv_bytes(sales_path, DataPolicy(dataset_class="synthetic"))
            dataset_hash = hashlib.sha256(raw_bytes).hexdigest()

            agent_store = RunStore(
                root=store.root / "interactive_agent",
                owner=st.session_state.owner,
            )

            if is_live:
                spec = resolve_live_provider(selected_provider)
                if not live_model.strip():
                    raise BIError("MODEL_REQUIRED", "Choose an explicit API model before running.")
                policy = build_interactive_policy(
                    dataset_hash,
                    contract,
                    live=True,
                    approved_endpoint=spec["endpoint"],
                    max_cost_usd=float(live_max_cost),
                )
                agent_run_id = ingest_run(raw_bytes, contract, policy, agent_store)
                ledger = RunBudgetLedger.open_or_create(
                    agent_store._path(agent_run_id) / "live_budget_ledger.json",
                    max_model_calls=policy.max_model_calls,
                    max_cost_usd=policy.max_cost_usd,
                    input_usd_per_million=policy.input_usd_per_million,
                    output_usd_per_million=policy.output_usd_per_million,
                )
                adapter: Any = OpenAICompatibleAdapter(
                    model=live_model.strip(),
                    provider_id=spec["id"],
                    base_url=spec["base_url"],
                    api_key_env=spec["api_key_env"],
                    purpose="analysis",
                    budget_ledger=ledger,
                )
                mode_label = f"Live · {adapter.model}"
            else:
                effective_scenario = selected_scenario
                if (
                    effective_scenario != "custom"
                    and effective_scenario in _AGENT_DEFAULT_QUESTIONS
                    and agent_question.strip()
                    != _AGENT_DEFAULT_QUESTIONS[effective_scenario].strip()
                ):
                    effective_scenario = "custom"
                    st.session_state["agent_persisted_preset"] = "custom"
                    st.session_state["agent_last_preset"] = "custom"
                policy = build_interactive_policy(dataset_hash, contract, live=False)
                scenario_arg = None if effective_scenario == "custom" else effective_scenario
                adapter = ReplayAdapter(scenario_id=scenario_arg)
                mode_label = (
                    f"Replay · {_AGENT_PRESET_LABELS.get(effective_scenario, effective_scenario)}"
                )
                agent_run_id = ingest_run(raw_bytes, contract, policy, agent_store)

            with st.spinner("Đang thực thi Interactive Agent và đối soát 4 cổng kiểm định..."):
                agent_report = AgentRunner(agent_store, adapter).run(
                    agent_run_id, analysis_request
                )
            artifact_payload = agent_store.read(agent_run_id, "validated_analysis.json")
            artifact = ValidatedAnalysisArtifact.model_validate(artifact_payload)
            try:
                agent_state = agent_store.read(agent_run_id, "agent_state.json")
            except BIError:
                agent_state = None
            st.session_state["agent_run_id"] = agent_run_id
            st.session_state["agent_artifact"] = artifact.model_dump(mode="json")
            st.session_state["agent_state"] = agent_state
            st.session_state["agent_report"] = agent_report
            st.session_state["agent_mode_label"] = mode_label
        except BIError as error:
            _clear_agent_run_state()
            safe_msg = _safe_ui_text(
                error.message, fallback="Yêu cầu bị từ chối theo chính sách an toàn."
            )
            st.error(f"{error.code}: {safe_msg}")
            return
        except (ValidationError, OSError):
            _clear_agent_run_state()
            st.error("Tham số câu hỏi, khoảng thời gian hoặc dữ liệu demo không hợp lệ.")
            return

    if "agent_artifact" not in st.session_state:
        st.markdown(
            '<div class="bi-agent-empty">'
            "Chọn một kịch bản <strong>Replay</strong> (hoặc bật <strong>Live</strong>) rồi nhấn "
            "<strong>Chạy Interactive Agent</strong> để xem toàn bộ trace thực thi, "
            "sổ tự hiệu chỉnh giả thuyết và kết quả kiểm định 4 cổng."
            "</div>",
            unsafe_allow_html=True,
        )
        return

    try:
        artifact = ValidatedAnalysisArtifact.model_validate(st.session_state["agent_artifact"])
    except (ValidationError, TypeError, ValueError):
        st.warning("Artifact của lượt chạy Interactive Agent không hợp lệ. Hãy chạy lại.")
        return

    agent_state = st.session_state.get("agent_state")
    agent_run_id = str(st.session_state.get("agent_run_id") or "")
    mode_label = str(st.session_state.get("agent_mode_label") or "Replay")
    predictions = (
        agent_state.get("predictions", [])
        if isinstance(agent_state, dict) and isinstance(agent_state.get("predictions"), list)
        else []
    )
    trace_steps = _build_agent_trace_steps(artifact, agent_state)
    local_labels = _load_demo_local_label_map() if predictions else None

    _render_agent_telemetry(artifact, run_id=agent_run_id, mode_label=mode_label)
    _render_agent_timeline(trace_steps, artifact)
    _render_hypothesis_ledger(predictions, local_labels=local_labels)
    _render_agent_findings_and_breakdowns(artifact)

    trace_bundle = {
        "run_id": agent_run_id,
        "mode_label": mode_label,
        "status": _artifact_status(artifact),
        "goal_disposition": artifact.goal_disposition,
        "sufficiency_status": artifact.sufficiency_status,
        "predictions": predictions,
        "steps": trace_steps,
        "validated_artifact": artifact.model_dump(mode="json"),
    }
    st.download_button(
        "Tải Agent Trace & Validated Artifact JSON",
        json.dumps(trace_bundle, ensure_ascii=False, indent=2),
        "agent_trace_artifact.json",
        "application/json",
        key="agent_download_btn",
    )


def _render_local_workflow(store: RunStore, *, source: str, running: bool) -> None:
    uploaded = None
    if source == "Upload CSV":
        uploaded = st.file_uploader("CSV UTF-8, tối đa 50 MiB", type=["csv"])
        if uploaded is None:
            st.info("Chọn CSV để bắt đầu. Chưa có dữ liệu nào được gửi tới LLM.")
            return
    raw = (ROOT / "examples/sales.csv").read_bytes() if uploaded is None else uploaded.getvalue()
    policy = DataPolicy(dataset_class="synthetic" if uploaded is None else "unknown")
    configured_policy = os.getenv("BI_ANALYST_POLICY")
    if configured_policy:
        try:
            with Path(configured_policy).open("rb") as config_stream:
                config_bytes = config_stream.read(65_537)
            if len(config_bytes) > 65_536:
                raise ValueError("Policy too large")
            policy = DataPolicy.model_validate_json(config_bytes)
        except (OSError, ValueError):
            st.error("Policy backend chưa hợp lệ hoặc không đọc được.")
            return
    try:
        dataset = load_csv_bytes(raw, policy)
    except BIError as error:
        st.error(error.code + ": " + error.message)
        return
    columns = list(dataset.frame.columns)
    if not len(dataset.frame):
        st.error("CSV chỉ có header, chưa có dữ liệu để phân tích.")
        return
    st.subheader("1 · Xác nhận ý nghĩa dữ liệu")
    if st.session_state.get("proposal_hash") != dataset.sha256:
        st.session_state.semantic_proposal = propose_semantics(dataset)
        st.session_state.proposal_hash = dataset.sha256
    proposal = st.session_state.semantic_proposal
    suggested = proposal["mappings"]
    st.caption(
        f"{len(dataset.frame):,} dòng · {len(columns)} cột. Gợi ý local dựa trên tên cột và profile; cần bạn xác nhận."
    )
    with st.expander("Bằng chứng cho đề xuất và những điều chưa biết"):
        st.json(proposal)
    st.button("LLM đề xuất mappings — chưa bật", disabled=True)
    st.caption("Đã đánh giá riêng; chưa bật trong ứng dụng. Mapping hiện tại chỉ dùng gợi ý local.")

    with st.form("semantics"):
        left, right = st.columns(2)
        with left:
            date_column = st.selectbox(
                "Cột ngày phân tích",
                columns,
                index=_suggested_column_index(columns, suggested["date_column"]),
                placeholder="Chọn cột ngày",
            )
            date_formats = ["%Y-%m-%d", "%d/%m/%Y", "%m/%d/%Y"]
            date_format = st.selectbox(
                "Định dạng ngày",
                date_formats,
                index=_suggested_column_index(date_formats, suggested["date_format"]),
                placeholder="Chọn định dạng ngày",
                help="Ví dụ: 2026-09-25 dùng %Y-%m-%d; 25/09/2026 dùng %d/%m/%Y. Ứng dụng không tự đoán ngày mơ hồ.",
            )
            key_columns = st.multiselect(
                "Khóa dòng hàng", columns, default=suggested["row_key_columns"]
            )
            grain = st.text_input(
                "Một dòng đại diện cho gì?",
                value="",
                placeholder="Ví dụ: một line-item của đơn hàng; Revenue thuộc line-item đó",
                help="Mô tả đơn vị nghiệp vụ của đúng một dòng để kiểm tra khóa và dòng trùng.",
            )
        with right:
            revenue_column = st.selectbox(
                "Cột doanh thu đã tính",
                columns,
                index=_suggested_column_index(columns, suggested["metric_column"]),
                placeholder="Chọn cột Revenue đã tính",
            )
            currency = st.selectbox(
                "Đồng tiền",
                ["VND", "USD", "EUR"],
                help="Chọn đơn vị của toàn bộ cột Revenue. Flagship không quy đổi nhiều currency.",
            )
            scale = st.number_input(
                "Số chữ số thập phân được phép",
                min_value=0,
                max_value=4,
                value=0 if currency == "VND" else 2,
            )
            grouping = st.multiselect(
                "Phân tích theo nhóm",
                columns,
                default=suggested["dimension_columns"],
            )
        coverage = st.checkbox(
            "Tôi xác nhận dữ liệu đầy đủ trong khoảng khai báo",
            value=uploaded is None,
            help="Chỉ xác nhận khi nguồn có đủ mọi dòng trong [ngày đầu, ngày kết thúc). Min/max ngày không tự chứng minh coverage.",
        )
        c1, c2 = st.columns(2)
        coverage_start = c1.date_input("Ngày đầu dữ liệu đầy đủ", value=date(2026, 1, 1))
        coverage_end = c2.date_input(
            "Ngày kết thúc (không bao gồm ngày này)", value=date(2026, 3, 1)
        )
        confirmed = st.checkbox("Tôi xác nhận grain, cách tính doanh thu và mappings ở trên")
        submitted = st.form_submit_button(
            "Kiểm tra dữ liệu và tạo phiên", type="primary", disabled=running
        )
    if key_columns:
        stats = duplicate_counts(
            list(dataset.frame[key_columns].itertuples(index=False, name=None))
        )
        st.caption(
            f"Khóa đề xuất: {stats['duplicated_groups']} nhóm trùng; {stats['involved_rows']} dòng thuộc nhóm trùng; {stats['excess_rows']} dòng dư."
        )
    if submitted:
        if not confirmed:
            st.warning("Cần xác nhận ý nghĩa dữ liệu trước khi phân tích.")
        elif (
            not grain.strip()
            or date_column is None
            or date_format is None
            or revenue_column is None
            or not grouping
        ):
            st.warning(
                "Chọn rõ cột ngày, định dạng ngày, Revenue, ít nhất một chiều phân tích và grain trước khi xác nhận."
            )
        else:
            try:
                dimensions = {
                    column
                    if column.isascii() and column.isidentifier()
                    else f"Group{i + 1}": column
                    for i, column in enumerate(grouping)
                }
                contract = BusinessContract(
                    confirmed=True,
                    grain_description=grain,
                    row_key_columns=key_columns,
                    date_column=date_column,
                    date_format=date_format,
                    metrics=[
                        Metric(id="Revenue", column=revenue_column, unit=currency, scale=scale)
                    ],
                    dimensions=dimensions,
                    coverage=Period(start=coverage_start, end=coverage_end) if coverage else None,
                    coverage_confirmed=coverage,
                )
                # A separately prepared operator policy is required for cloud. Semantic confirmation never enables it.
                run_id = ingest_run(
                    raw,
                    contract,
                    policy,
                    store,
                    policy_path=Path(configured_policy) if configured_policy else None,
                )
                store.write(run_id, "semantic_proposal.json", proposal)
                st.session_state.run_id = run_id
                st.session_state.contract = contract.model_dump(mode="json")
                st.session_state.source_hash = dataset.sha256
                st.session_state.pop("report", None)
                st.session_state.pop("export_zip", None)
                st.session_state.pop("bi_plan", None)
            except (BIError, ValidationError, OSError):
                st.error(
                    "Cấu hình dữ liệu hoặc policy chưa hợp lệ. Kiểm tra các trường và quyền đọc cấu hình."
                )
    if "run_id" not in st.session_state:
        return
    if dataset.sha256 != st.session_state.get("source_hash"):
        st.warning("Nguồn CSV đã thay đổi. Tạo phiên mới trước khi phân tích tiếp.")
        return
    run_id = st.session_state.run_id
    try:
        manifest = store.manifest(run_id)
    except BIError as error:
        for state_key in ["run_id", "report", "request", "export_zip", "bi_plan"]:
            st.session_state.pop(state_key, None)
        st.warning(error.message + " Tạo phiên mới để tiếp tục.")
        return
    st.sidebar.caption(
        "Phiên được giữ đến khi xóa."
        if manifest["saved"]
        else "Phiên tạm · hết hạn " + manifest["expires_at"]
    )
    if st.sidebar.button("Giữ phiên đến khi tự xóa", disabled=running or manifest["saved"]):
        store.update(run_id, saved=True)
        st.rerun()
    st.sidebar.caption(
        "Sau khi đóng trình duyệt, khôi phục hoặc xóa phiên đã giữ qua CLI trên máy này; xem hướng dẫn Saved runs trong README."
    )
    if st.sidebar.button("Xóa bản sao của phiên trong ứng dụng", disabled=running):
        store.delete(run_id)
        for state_key in ["run_id", "report", "request", "export_zip", "bi_plan"]:
            st.session_state.pop(state_key, None)
        st.rerun()
    st.sidebar.caption("Xóa phiên không xóa CSV nguồn, file đã tải xuống hoặc bản backup của máy.")
    validation = store.read(run_id, "validation_report.json")
    contract = BusinessContract.model_validate(st.session_state.contract)
    _render_validation_report(validation, contract)
    if validation["analysis_readiness"] != "ready":
        return
    st.subheader("2 · Đặt câu hỏi và chọn hai kỳ")
    local_mode = "Phân tích cục bộ bằng Python"
    unavailable_mode = "LLM agent — chưa bật trong ứng dụng"
    mode = st.radio(
        "Cách phân tích",
        [local_mode, unavailable_mode],
        help="Workflow deterministic chạy trên máy này và không gọi LLM.",
    )
    st.caption("LLM agent: Đã đánh giá riêng; chưa bật trong ứng dụng.")
    with st.form("analysis"):
        question = st.text_area(
            "Câu hỏi nghiệp vụ", "Doanh thu thay đổi thế nào và nhóm nào đóng góp nhiều nhất?"
        )
        cols = st.columns(4)
        previous_start = cols[0].date_input("Kỳ trước · từ", date(2026, 1, 1))
        previous_end = cols[1].date_input("Kỳ trước · đến, loại trừ", date(2026, 2, 1))
        current_start = cols[2].date_input("Kỳ hiện tại · từ", date(2026, 2, 1))
        current_end = cols[3].date_input("Kỳ hiện tại · đến, loại trừ", date(2026, 3, 1))
        launch = st.form_submit_button(
            "Chạy phân tích", type="primary", disabled=running or mode != local_mode
        )
    if launch:
        try:
            request = AnalysisRequest(
                question=question,
                metric_id="Revenue",
                previous=Period(start=previous_start, end=previous_end),
                current=Period(start=current_start, end=current_end),
                dimensions=list(contract.dimensions),
            )
            st.session_state.request = request.model_dump(mode="json")
            st.session_state.pop("report", None)
            st.session_state.pop("bi_plan", None)
            st.session_state.pop("export_zip", None)
            if mode == local_mode:
                with st.spinner("Đang tính và đối soát..."):
                    st.session_state.report = analyze_deterministic(run_id, store, request)
        except (BIError, ValidationError) as error:
            st.error(
                error.message
                if isinstance(error, BIError)
                else "Hai khoảng thời gian chưa hợp lệ hoặc đang chồng lặp."
            )
    if "report" in st.session_state:
        try:
            artifact_payload = store.read(run_id, "validated_analysis.json")
        except BIError:
            artifact_payload = None
        show_report(st.session_state.report, artifact_payload)
        st.subheader("3 · Chuyển sang Power BI")
        export_eligible = _can_export_report(st.session_state.report, artifact_payload)
        if not export_eligible:
            st.info(_export_unavailable_message(_validated_artifact(st.session_state.report, artifact_payload)))
        st.caption(
            "Gói project chứa dữ liệu của phạm vi phân tích. Chỉ lưu/chia sẻ với người có quyền xem dữ liệu."
        )
        st.caption("Bố cục Power BI dùng template cố định; không gửi câu hỏi chọn layout tới LLM.")
        if st.button("Tạo Power BI project", disabled=running or not export_eligible):
            try:
                dest = store._path(run_id) / ("powerbi_" + uuid.uuid4().hex[:8])
                request = AnalysisRequest.model_validate(st.session_state.request)
                export_powerbi(run_id, store, dest, request)
                buffer = io.BytesIO()
                with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
                    for path in dest.rglob("*"):
                        if path.is_file():
                            archive.write(path, path.relative_to(dest).as_posix())
                st.session_state.export_zip = buffer.getvalue()
                st.success(
                    "Đã tạo project. Giải nén, mở EvidenceBI.pbip và Refresh trong Power BI Desktop."
                )
            except BIError as error:
                st.error(error.message)
        if "export_zip" in st.session_state:
            st.download_button(
                "Tải Power BI project (.zip)",
                st.session_state.export_zip,
                "EvidenceBI_PowerBI.zip",
                "application/zip",
            )


def main():
    st.set_page_config(page_title="Evidence BI Analyst", page_icon="📊", layout="wide")
    st.title("Evidence BI Analyst")
    st.caption("Phân tích có bằng chứng · Xác nhận định nghĩa dữ liệu · Xuất Power BI")
    if "owner" not in st.session_state:
        st.session_state.owner = uuid.uuid4().hex
    store = RunStore(owner=st.session_state.owner)
    cleanup_expired_sessions(store.root)
    st.sidebar.header("Môi trường")
    st.sidebar.success("Ứng dụng local · 127.0.0.1")
    running = "job" in st.session_state and not st.session_state.job.done()
    st.sidebar.caption(
        "Dữ liệu doanh nghiệp thật mặc định không được gửi cloud. File export có thể chứa dữ liệu của phiên."
    )
    source = st.sidebar.radio("Nguồn dữ liệu", ["Dữ liệu sales giả lập", "Upload CSV"])
    tab_local, tab_agent = st.tabs(
        [
            "Phân tích cục bộ & Xuất Power BI",
            "Interactive AI Agent (Replay / Live)",
        ]
    )
    with tab_local:
        _render_local_workflow(store, source=source, running=running)
    with tab_agent:
        _render_interactive_agent_tab(store)
