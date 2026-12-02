# Wave Plan: BI Analyst Agent — Interactive FastAPI, Trace UI & Docker Demo

## Goal & Exit Criteria
Turn the CLI-only bounded BI agent into an interactive **FastAPI microservice + Streamlit Agent Trace UI + Docker Compose demo** on `feat/innotech-interactive-agent`, tailored for Innotech's Multi-Agent AI Platform stack:
1. Support zero-key `Replay` mode (3 deterministic multi-step traces running through real `AgentRunner`: full revenue breakdown, contradicted hypothesis revision `H1 -> H2`, and causal "why/tại sao" abstention) plus opt-in `Live` OpenAI-compatible mode.
2. Expose FastAPI microservice (`GET /health`, `POST /v1/demo/runs`, `POST /v1/runs/{run_id}/ask`, `GET /v1/runs/{run_id}/trace`) returning structured step traces, `EV_...` evidence IDs, validated findings, sufficiency status, and token/latency metadata.
3. Add **"Interactive AI Agent (Replay / Live)"** tab/mode in `src/bi_analyst/ui.py` + `Dockerfile` + `compose.yaml` (`127.0.0.1:8030:8000` API + `127.0.0.1:8501:8501` UI), keeping all 440 baseline tests green.

## Verification / Eval Criteria
- All 440 original tests + new `tests/test_interactive_agent.py`, `tests/test_api.py`, and updated `tests/test_ui.py` pass; `ruff check .` exits `0`.
- Default `local_only` policy makes zero network egress even when `OPENAI_API_KEY` or `GROQ_API_KEY` is present in env.
- `interactive_agent` enforces confirmed semantics, `FORBIDDEN_TEXT` PII blocking, opaque `v0, v1...` label tokenization, and finite call/cost caps.
- Every numeric claim returned by `/v1/runs/{run_id}/ask` passes `finding_validation.py`.
- Real Docker Compose smoke test passes on `127.0.0.1:8030/health` and `POST /v1/demo/runs` -> `POST /v1/runs/{run_id}/ask` (`agent_replay`).

## Wave Schedule Table

| ID | Depends on | Write Scope | Instance + Model + Options | Done |
|---|---|---|---|---|
| W0 | — | `.venv` bootstrap (`py -3.12 -m venv .venv`, install `requirements.lock`, `fastapi>=0.115,<1`, `uvicorn>=0.30,<1`, editable `-e ".[dev,ui]"`) + baseline 440-test run | Orchestrator (`antigravity_2` / `gemini-pro-orchestrator` `thought_level: "high"`) | - [x] |
| B1 | W0 | `pyproject.toml`, `src/bi_analyst/contracts.py`, `src/bi_analyst/security.py`, `src/bi_analyst/provider.py`, `src/bi_analyst/replay_fixtures.py`, `tests/test_interactive_agent.py` | Worker (`antigravity_2` / `gemini-4-neon` `thought_level: "xhigh"`) | - [x] |
| B2 | B1 | `src/bi_analyst/api.py`, `tests/test_api.py` | Worker (`antigravity_antiquabi` / `gemini-4-neon` `thought_level: "xhigh"`) | - [ ] |
| B3a | B1, B2 | `src/bi_analyst/ui.py`, `tests/test_ui.py` (`frontend-design` skill) | Worker (`antigravity_antigravityprooci` / `gemini-4-neon` `thought_level: "xhigh"`) | - [ ] |
| B3b | B2 | `Dockerfile`, `compose.yaml`, `.env.example`, `README.md` + Docker smoke (`8030`/`8501`) | Worker (`claudeAgent` / `claude-sonnet-5-5` `effort: "high"`) | - [ ] |
| B4 | B3a, B3b | Parallel Read-only review (`gpt-6.2-astra` `xhigh` + `claude-opus-5-5` `high`) -> max 2 fix rounds -> `docs/overnight-report.md` | Reviewers (`codex` / `gpt-6.2-astra` `xhigh` + `claudeAgent` / `claude-opus-5-5` `high`) | - [ ] |

### Task Details
- **W0:** Bootstrap `.venv` in `evidence-bi-analyst-public` (check Python 3.12+ first), install `requirements.lock` + `fastapi>=0.115,<1` `uvicorn>=0.30,<1` + editable package (`pip install --no-deps -e .`), update `requirements.lock` / `pyproject.toml` cleanly, and verify baseline 440+ passed + Ruff clean.
- **B1 (TDD):** Preserve default `local_only` and M5 `demo_cloud` behavior 100% intact; add opt-in `interactive_agent` policy mode (enforces confirmed semantics, `FORBIDDEN_TEXT` PII block, opaque label tokens `v0, v1...`, finite call/cost caps, without requiring pre-pinned `question_hash`); implement offline `ReplayAdapter` (3 deterministic multi-step traces through real `AgentRunner`: full revenue breakdown, contradicted hypothesis revision `H1 -> H2`, and causal "why/tại sao" abstention) + `OpenAICompatibleAdapter` (supports OpenAI/Groq/Gemini compatible tool-calling APIs via env key + base URL).
- **B2 (TDD):** FastAPI service (`GET /health`, `POST /v1/demo/runs` seeding `examples/` demo dataset + confirmed contract, `POST /v1/runs/{run_id}/ask` supporting `deterministic | agent_replay | agent_live`, `GET /v1/runs/{run_id}/trace`) returning full structured step trace (`predictions`, tool calls, `EV_...` evidence IDs, validated findings, sufficiency status, token/latency metrics) with PII-safe 422 error handling and rich OpenAPI `/docs` schemas/examples.
- **B3a:** Add **"Interactive AI Agent (Replay / Live)"** tab/mode in `src/bi_analyst/ui.py` (using `frontend-design` skill) visualizing step-by-step `Hypothesis -> Tool Call -> Evidence EV_... -> Claim Validator -> Result/Abstention` alongside existing deterministic & PBIP export flows; extend `tests/test_ui.py` keeping all 23 existing UI tests passing.
- **B3b:** Add non-root `Dockerfile` + `compose.yaml` (`127.0.0.1:8030:8000` API + `127.0.0.1:8501:8501` UI, offline-safe default) + `.env.example`; update `README.md` with Innotech-ready architecture & 60-second Docker demo; build & smoke-test container `/health` and `/v1/demo/runs` -> `/ask` (`agent_replay`), then `docker compose down`.
- **B4:** Parallel cross-family Read-Only review (`codex` `gpt-6.2-astra` `xhigh` for code/security/invariants + `claudeAgent` `claude-opus-5-5` `high` for Streamlit UX, `/docs`, and Innotech `README.md`), max 2 rounds, then write `docs/overnight-report.md`.

## Review Focus
1. All 440+ original baseline tests still pass untouched.
2. Default `local_only` mode makes zero network calls even if `OPENAI_API_KEY` or `GROQ_API_KEY` is set.
3. `interactive_agent` blocks raw dimension labels from egress via opaque `v0, v1...` tokens and blocks `FORBIDDEN_TEXT`.
4. Every numeric claim returned by `/v1/runs/{run_id}/ask` is verified by `finding_validation.py`.
5. Docker smoke test passes on `127.0.0.1:8030` and `127.0.0.1:8501`.

## Handoff
- Branch / worktree / code HEAD: feat/innotech-interactive-agent / root checkout / B1 committed
- Xong / đang dở (file:hàm): W0 & B1 complete (contracts.py, security.py:build_interactive_policy, replay_fixtures.py:ReplayAdapter, provider.py:OpenAICompatibleAdapter, tests/test_interactive_agent.py); launching B2 next
- Lệnh check gần nhất + kết quả: ruff check . (0 errors); pytest tests/test_interactive_agent.py tests/test_agent_security.py (89 passed) + test_data/test_stages (39 passed)
- Quyết định đã chốt / hướng đã fail: ori & quabi hit Neon quota -> switched to antigravity_2 (ultrababi) gemini-4-neon xhigh; FastAPI 8030, Streamlit 8501
- Số vòng review & debug đã dùng: 0 review rounds, 1 debug round (W0 Windows MAX_PATH temp prefix)
- Họ model đã viết code: Gemini (gemini-pro-orchestrator for W0, gemini-4-neon xhigh for B1)
- Bước kế tiếp (chỉ 1): Execute B2 (src/bi_analyst/api.py, tests/test_api.py) on antigravity_2 / gemini-4-neon xhigh
