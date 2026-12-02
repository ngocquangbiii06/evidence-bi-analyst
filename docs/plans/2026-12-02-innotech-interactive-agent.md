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
| W0 | — | `.venv` bootstrap (`py -3.12 -m venv .venv`, install `requirements.lock`, `fastapi>=0.115,<1`, `uvicorn>=0.30,<1`, editable `-e ".[dev,ui]"`) + baseline 440-test run | Orchestrator (`antigravity_2` / `gemini-pro-orchestrator` `thought_level: "high"`) | - [ ] |
| B1 | W0 | `pyproject.toml`, `src/bi_analyst/contracts.py`, `src/bi_analyst/security.py`, `src/bi_analyst/provider.py`, `src/bi_analyst/replay_fixtures.py`, `tests/test_interactive_agent.py` | Worker (`antigravity_antigravityprooci` / `gemini-4-neon` `thought_level: "xhigh"`) | - [ ] |
| B2 | B1 | `src/bi_analyst/api.py`, `tests/test_api.py` | Worker (`antigravity_antiquabi` / `gemini-4-neon` `thought_level: "xhigh"`) | - [ ] |
| B3 | B1, B2 | `src/bi_analyst/ui.py`, `Dockerfile`, `compose.yaml`, `.env.example`, `README.md`, `tests/test_ui.py` | Worker (`claudeAgent` / `claude-sonnet-5-5` `effort: "high"`) | - [ ] |
| B4 | B3 | Read-only review -> fixes -> `docs/overnight-report.md` | Reviewer (`codex` / `gpt-6.2-astra` `reasoningEffort: "xhigh"`) | - [ ] |

### Task Details
- **W0:** Bootstrap `.venv` in `evidence-bi-analyst-public` (check Python 3.12+ first), install `requirements.lock` + `fastapi>=0.115,<1` `uvicorn>=0.30,<1` + editable package (`pip install --no-deps -e .`), update `requirements.lock` / `pyproject.toml` cleanly, and verify baseline 440 passed + Ruff clean.
- **B1 (TDD):** Preserve default `local_only` and M5 `demo_cloud` behavior 100% intact; add opt-in `interactive_agent` policy mode (enforces confirmed semantics, `FORBIDDEN_TEXT` PII block, opaque label tokens `v0, v1...`, finite call/cost caps, without requiring pre-pinned `question_hash`); implement offline `ReplayAdapter` (3 deterministic multi-step traces through real `AgentRunner`: full revenue breakdown, contradicted hypothesis revision `H1 -> H2`, and causal "why/tại sao" abstention) + `OpenAICompatibleAdapter` (supports OpenAI/Groq/Gemini compatible tool-calling APIs via env key + base URL).
- **B2 (TDD):** FastAPI service (`GET /health`, `POST /v1/demo/runs` seeding `examples/` demo dataset + confirmed contract, `POST /v1/runs/{run_id}/ask` supporting `deterministic | agent_replay | agent_live`, `GET /v1/runs/{run_id}/trace`) returning full structured step trace (`predictions`, tool calls, `EV_...` evidence IDs, validated findings, sufficiency status, token/latency metrics) with PII-safe 422 error handling.
- **B3:** Add **"Interactive AI Agent (Replay / Live)"** tab/mode in `src/bi_analyst/ui.py` visualizing step-by-step `Hypothesis -> Tool Call -> Evidence EV_... -> Claim Validator -> Result/Abstention` alongside existing deterministic & PBIP export flows; add `Dockerfile` + `compose.yaml` (`127.0.0.1:8030:8000` API + `127.0.0.1:8501:8501` UI, offline-safe default) + `.env.example`; update `README.md`; build & smoke-test container `/health` and `/v1/demo/runs` -> `/ask` (`agent_replay`), then `docker compose down`.
- **B4:** Independent cross-family review (`codex` `gpt-6.2-astra` `xhigh`), max 2 rounds, then write `docs/overnight-report.md`.

## Review Focus
1. All 440 original baseline tests still pass untouched.
2. Default `local_only` mode makes zero network calls even if `OPENAI_API_KEY` or `GROQ_API_KEY` is set.
3. `interactive_agent` blocks raw dimension labels from egress via opaque `v0, v1...` tokens and blocks `FORBIDDEN_TEXT`.
4. Every numeric claim returned by `/v1/runs/{run_id}/ask` is verified by `finding_validation.py`.
5. Docker smoke test passes on `127.0.0.1:8030`.

## Handoff
- Branch / worktree / code HEAD: feat/innotech-interactive-agent / root checkout / kickoff committed
- Xong / đang dở (file:hàm): Kickoff setup complete (`AGENTS.md`, `CLAUDE.md`, `.githooks`, Wave plan); `W0` `.venv` bootstrap & baseline check pending
- Lệnh check gần nhất + kết quả: Not yet run in this kickoff
- Quyết định đã chốt / hướng đã fail: FastAPI port 8030, Streamlit port 8501; never touch `../PBI`
- Số vòng review và debug đã dùng: 0 review rounds, 0 debug rounds
- Họ model đã viết code: Kickoff setup only
- Bước kế tiếp (chỉ 1): Execute W0 `.venv` bootstrap & 440-test baseline check, then launch B1
