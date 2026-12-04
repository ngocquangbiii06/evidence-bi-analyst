# Overnight Delivery Report — Interactive AI Agent, FastAPI & Trace UI

- **Branch:** `feat/innotech-interactive-agent` (local only; **not** pushed or merged to `main`)
- **Base commit:** `30ef14c` (`chore: initialize t3 multi-agent kickoff and wave plan`)
- **Status:** Ready for human review

## 1. Delivered Capabilities

1. **Interactive Policy & Adapters (`W0`, `B1`)**
   - Preserved default `local_only` policy (`external_llm_enabled=False`, zero network egress even when provider keys exist in env) and M5 `demo_cloud` invariants.
   - Added opt-in `interactive_agent` policy mode enforcing confirmed business semantics, `FORBIDDEN_TEXT` pattern blocking, opaque `v0, v1...` dimension tokens (`PayloadBuilder.tokenize_question`), and finite model/tool/token/cost limits backed by persistent per-run `RunBudgetLedger`.
   - Added offline deterministic `ReplayAdapter` (`full_breakdown`, `hypothesis_revision` `H1 -> H2`, `causal_abstention`) running through real `AgentRunner` + 3 deterministic tools + 4-gate `finding_validation.py`.
   - Added `OpenAICompatibleAdapter` bound 1:1 to server-approved providers (`openai`, `groq`, `gemini`, plus operator-configured `custom` via `BI_ANALYST_LLM_BASE_URL` -> `BI_ANALYST_API_KEY`) with redirects disabled and no cross-provider credential fallback.
2. **FastAPI Microservice (`B2`)**
   - `GET /health`, `POST /v1/demo/runs`, `POST /v1/runs/{run_id}/ask`, `GET /v1/runs/{run_id}/trace` with Pydantic schemas, OpenAPI `/docs` Try-It-Out examples (`deterministic` + 3 `agent_replay` scenarios), per-run serialization lock, `409 STALE_RUN` fingerprint guard, and `finding_validation.py` re-verification before response emission.
3. **Streamlit Trace UI & Container Demo (`B3a`, `B3b`)**
   - Added Tab 2 (`Interactive AI Agent (Replay / Live)`) in `src/bi_analyst/ui.py` alongside the untouched Tab 1 deterministic + PBIP export workflow.
   - Visualizes `Hypothesis -> Tool Call -> Evidence EV_... -> Claim Validator -> Result / Abstention` with local token-to-label bridging in the H1→H2 ledger and typed step descriptions.
   - Added non-root `Dockerfile` (`appuser`, UID `10001`), deny-by-default `.dockerignore`, `.env.example`, `compose.yaml` (`127.0.0.1:8030:8000` API + `127.0.0.1:8501:8501` UI), and updated `README.md`.

## 2. Commits on `feat/innotech-interactive-agent`

| Commit | Wave | Summary |
|---|---|---|
| `db5de31` | W0 | Bootstrap Python 3.12 `.venv` with FastAPI/Uvicorn and verify baseline (`442` tests green) |
| `78898e3` | B1 | Add `interactive_agent` policy, `ReplayAdapter`, and `OpenAICompatibleAdapter` |
| `3dea6e9` | B2 | Add FastAPI interactive agent endpoints and `tests/test_api.py` |
| `48c730c` | B3 | Add Streamlit Agent Trace UI (`B3a`), Docker Compose stack & `README.md` (`B3b`) |
| `0c30043` | B4 (R1) | Resolve Round 1 P0/P1 findings (provider allowlist, question tokenization, ledger, locks, UI/docs) |
| HEAD | B4 (R2) | Close Round 2 edge cases (`security.py`, `provider.py`, `ui.py`, `.dockerignore`) + overnight report |

## 3. Verification & Gate Results

- **Static Analysis (`ruff check .`):** `0` errors (`All checks passed!`) after final code & test edits.
- **Full Automated Pytest Suite:**
  - Command: `$env:TEMP = "$env:LOCALAPPDATA\Temp"; $env:TMP = "$env:LOCALAPPDATA\Temp"; .\.venv\Scripts\python.exe -m pytest -q --tb=short`
  - Result: **`519 passed, 0 failed`** in `1013.05s` (retaining all 440+ V1 baseline tests plus new interactive agent, FastAPI, Trace UI, and Round 2 regression tests).
- **Real Docker Compose Smoke Test (`127.0.0.1:8030` + `127.0.0.1:8501`):**
  - Rebuilt images with final `.dockerignore` (`171.90kB` build context); verified `GET /health` (`status=ok`, `default_policy_mode=local_only`), `GET /docs` (`200`), UI `GET /_stcore/health` (`200`).
  - Verified unapproved live endpoint rejection (`403 ENDPOINT_DENIED` on `https://evil.example/v1`), all 3 `agent_replay` scenarios (`full_breakdown` -> 5 accepted findings, `hypothesis_revision` -> `H1` contradicted / `H2` supersedes `H1`, Vietnamese causal `"Tại sao..."` -> `ABSTAINED` / `unsupported_causal` with 0 findings), `GET /v1/runs/{run_id}/trace` (`200`), and clean container filesystem (`/app/examples/sales.csv` & `/app/.streamlit/config.toml` present; `/app/.env` & `/app/src/.pytest_cache` absent).
  - Torn down cleanly via `docker compose down` (`0` remaining containers).

## 4. Independent Cross-Family Review Log (2/2 Rounds Cap)

- **Round 1 (`codex` / `gpt-6.2-astra` `xhigh` + `claudeAgent` / `claude-opus-5-5` `high` on `48c730c`):**
  - Caught 1 P0 (arbitrary live destination URL selection) and 13 total P1 items across provider 1:1 credential binding, question label tokenization, `FORBIDDEN_TEXT` coverage, typed-only trace prose, durable `RunBudgetLedger`, per-run concurrency lock + `STALE_RUN`, `.dockerignore` allowlist, Streamlit Replay telemetry labels, `H1 -> H2` local label mapping, and preset auto-switch to `custom`. All resolved in `0c30043`.
- **Round 2 Re-audit (`codex` / `gpt-6.2-astra` `xhigh` + `claudeAgent` / `claude-opus-5-5` `high` on `0c30043`):**
  - `B4-Opus R2`: Confirmed **5/5 UX & Docs P1s RESOLVED**, P2 polish coherent, zero P0/Tab 1 regressions.
  - `B4-Codex R2`: Confirmed **Round 1 P0 RESOLVED** and **5/8 items RESOLVED** (`0` P0 regressions); identified **3 remaining surgical P1 edge cases** (items 3, 4, 8).
  - Applied surgical inline fixes directly per Playbook §6 without opening a 3rd review round:
    1. `src/bi_analyst/security.py`: Checked `AMBIGUOUS_LABEL_MENTION` before English `"A"` article preservation and restricted `"A"` skipping strictly to sentence-start articles not followed by comparison connectors (`Compare A with B.` -> `Compare Product:v0 with Product:v1.`).
    2. `src/bi_analyst/provider.py` & `src/bi_analyst/ui.py`: Added `FORBIDDEN_TEXT` validation in `_validate_https_base_url` (after HTTPS/userinfo checks so userinfo stays `ENDPOINT_DENIED`) and `resolve_live_provider`, and guarded `ui.py` live key availability check with `FORBIDDEN_TEXT` + `BIError` handling around `available_live_providers()`.
    3. `.dockerignore`: Replaced recursive `!**` inclusions under `src/` and `examples/` with explicit extension/directory rules plus `**/.*` and `**/.*/**` dot-path exclusions.

## 5. Deferred Backlog & Items Awaiting Human Decision

- **P2 Backlog (non-blocking):**
  - `README.md` Automated Tests table currently states the V1 reference (`440 passed, 2 skipped`) while noting interactive/API/UI suites run on top; optionally update table text if a branch-total snapshot is desired, and optionally embed a Tab 2 Agent Trace screenshot.
  - Live `OpenAICompatibleAdapter` is mock-tested via `httpx.MockTransport`; live SaaS provider evaluation (`openai` / `groq` / `gemini`) with a real key remains opt-in for human testing.
- **Awaiting Human Approval:**
  - Review changes on `feat/innotech-interactive-agent`, approve any merge/push to `main`, or test Live mode manually via Docker Compose / `http://127.0.0.1:8030/docs`.
