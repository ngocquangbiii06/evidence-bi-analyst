# AGENTS.md — Evidence-Driven AI BI Analyst

Follow Global Multi-Agent Playbook & `docs/plans/2026-12-02-innotech-interactive-agent.md`.

## Commands (Windows PowerShell 5.1 — never use `&&`)
- Check: `.\.venv\Scripts\python.exe -m ruff check .; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }; .\.venv\Scripts\python.exe -m pytest -q --tb=short`
- FastAPI dev: `.\.venv\Scripts\python.exe -m uvicorn bi_analyst.api:create_app --factory --host 127.0.0.1 --port 8030`
- Streamlit UI: `.\.venv\Scripts\python.exe -m streamlit run app.py --server.address 127.0.0.1 --server.port 8501 --browser.gatherUsageStats false`
- Docker demo: `docker compose up --build -d` (API `127.0.0.1:8030:8000`, UI `127.0.0.1:8501:8501`)

## Directory Ownership
- `src/bi_analyst/` — `runtime.py`, `analytics.py`, `finding_validation.py`, `security.py`, `provider.py`, `api.py`, `ui.py`, `bi.py`
- `examples/` — public synthetic demo CSV, contract, policy, and request configs
- `tests/` — offline pytest suite (440 baseline tests must remain green)

## Domain Guardrails (Non-Negotiable)
- **ISOLATION:** Work strictly inside `evidence-bi-analyst-public`; NEVER touch `../PBI`.
- **TRUST GUARANTEES:** Model never computes numbers; only `aggregate_metric`, `compare_periods`, `breakdown_change` exist; every numeric claim passes `finding_validation.py` against `EV_...` IDs.
- **CAUSAL ABSTENTION:** Causal "why/tại sao" questions must explicitly abstain.
- **EGRESS SAFETY:** Default policy remains `local_only` (zero network egress even if keys exist); `interactive_agent` mode still enforces `FORBIDDEN_TEXT` PII blocking, opaque `v0, v1...` tokens, and finite cost/call caps.
- **PORT ISOLATION:** FastAPI uses host port `8030` and Streamlit uses `8501`; never bind host `8000`.
- **WINDOWS SANDBOX TEMP:** Prefix pytest with `$env:TEMP = "$env:LOCALAPPDATA\Temp"; $env:TMP = "$env:LOCALAPPDATA\Temp"` so deep PBIR export paths stay under Windows 260-char MAX_PATH; never run `Remove-Item` without `-Confirm:$false`.
