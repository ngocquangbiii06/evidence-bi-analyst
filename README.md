<div align="center">

# Evidence-Driven AI BI Analyst

**A local-first analytics agent that explains Revenue changes only with traceable evidence, and abstains when the data cannot support a cause.**

An LLM can explain a revenue drop fluently and still invent the numbers or the reason. Here the model never computes anything: Python does, and every finding must pass a deterministic check before it is accepted.

**Python 3.12 · FastAPI · Streamlit · MCP · Pydantic · Pandas · Power BI (PBIP / TMDL / DAX) · Docker Compose · Pytest · Ruff**

[See it](#see-it-in-action) · [Design](#system-design) · [Results](#results) · [Limitations](#limitations) · [Run it](#run-it)

</div>

## From fluent answers to checkable findings

Ask an LLM why revenue changed and it will answer confidently, sometimes with numbers or causes it
made up. For a business analyst that is worse than no answer, because nobody can tell which sentences
are measured and which are guessed.

This project answers with a pipeline instead of a chat reply: a CSV is profiled and its meaning is
confirmed by a human, a bounded agent (offline replay or an opt-in live LLM) picks among three
read-only deterministic tools, each result is stored under a content-hashed `EV_...` evidence ID, and a
four-gate validator accepts a finding only if it ties back to that evidence and the confirmed scope.
Causal "why / tại sao" questions get an explicit abstention. It is a portfolio project built with AI
coding assistants under a written plan; the live evaluation covers a small synthetic scenario set and
shows the guardrails hold on those cases, not that the agent is correct in general.

## See it in action

<table>
  <tr><th>Agent trace (Streamlit)</th><th>REST API (FastAPI)</th><th>Power BI report</th></tr>
  <tr>
    <td><img src="docs/assets/app/streamlit-agent-trace.png" width="260" alt="Streamlit Interactive AI Agent tab showing an offline replay: compare_periods and breakdown_change tool calls, EV_ evidence IDs, and the four-gate claim validator accepting 5 findings" /></td>
    <td><img src="docs/assets/app/api-swagger.png" width="260" alt="FastAPI Swagger UI listing /health, /v1/demo/runs, /v1/runs/{run_id}/ask and the trace endpoint, with the trust architecture summary" /></td>
    <td><img src="docs/assets/app/powerbi-business-overview.jpg" width="260" alt="Page 1 of the generated Power BI report: business overview of observed Revenue change by Region and Product" /></td>
  </tr>
</table>

<p align="center"><sub>Captured 2026-12-05 from the local Streamlit and FastAPI servers (offline replay, no API key), synthetic demo data; the Power BI image is the existing verification screenshot, resized.
<a href="docs/assets/app/README.md">How these were captured</a>.</sub></p>

## System design

```mermaid
flowchart LR
    CSV[CSV file] --> PROF[Profile and human-confirmed contract]
    PROF --> AGENT["Bounded agent loop<br/>runtime.py<br/>replay or live"]
    AGENT -->|one structured action| TOOLS["3 deterministic tools<br/>analytics.py<br/>aggregate_metric, compare_periods, breakdown_change"]
    TOOLS --> EV[("EV_... evidence store<br/>content-hashed IDs")]
    EV --> AGENT
    EV --> VAL{{"4-gate finding validation<br/>finding_validation.py<br/>numerical, evidence_linkage, scope, interpretation"}}
    VAL -->|accepted or rejected, or abstained| OUT[Validated findings and limits]
    OUT --> API["FastAPI :8030"]
    OUT --> UI["Streamlit UI :8501"]
    OUT --> PBI["Power BI PBIP export<br/>bi.py"]
    TOOLS -.same tools, read-only.-> MCP["MCP server<br/>mcp_server.py"]
```

The model only proposes the next action as structured output; it cannot run code, SQL or free-form
calculations. Python owns every number and every evidence ID, the validator owns what may be called a
finding, and the egress policy (`security.py`, default `local_only`) owns what may leave the machine.
The MCP server exposes the same read-only tools to other clients, but the four-gate validation runs
only in this project's own agent loop.

## In short

- **The model never computes.** It can only submit one structured action at a time (forced function
  calling against a JSON schema, re-validated in Python) choosing among three read-only tools:
  `aggregate_metric`, `compare_periods`, `breakdown_change`. Python computes every number.
- **Every finding is checked before it is accepted.** A deterministic validator ties each finding to
  an evidence ID and to the confirmed scope; findings that fail are marked rejected, never accepted.
- **It declines what the data cannot support.** Causal "why / tại sao" questions get an explicit
  abstention instead of an invented reason.
- **It runs with zero API keys.** Deterministic and Offline Replay modes need no key and make no
  LLM call. External LLM access is opt-in, per run.
- **The result is exported as a Power BI project** (PBIP/TMDL), and the report's DAX is reconciled
  against the Python results.

## Results

| Check | Result |
|---|---|
| Automated tests, V1 baseline | 440 passed, 2 skipped (Windows symlink privilege); interactive agent, FastAPI and Trace UI tests are added on top |
| Live LLM evaluation (OpenAI API, fixed budget cap) | tool choice 81/81 · tool numbers 276/276 · required abstention 6/6 · unsupported claims 0/81 |
| Measured LLM cost of that evaluation | about $0.03 (cap $4.50) |
| Power BI vs Python reconciliation | 7/7 DAX contexts, 35 values |

The test count is the V1 final baseline, not a total for this branch: the branch adds
[`tests/test_interactive_agent.py`](tests/test_interactive_agent.py),
[`tests/test_api.py`](tests/test_api.py) and Trace UI cases in
[`tests/test_ui.py`](tests/test_ui.py). The
live evaluation ran the OpenAI Responses API agent from the CLI harness on a small synthetic
scenario set. It shows the guardrails hold on those cases, not that the agent is correct in general,
and it does not cover the newer OpenAI-compatible live adapter used by the API. Details and hashes:
[`docs/RELEASE_EVIDENCE_INDEX.md`](docs/RELEASE_EVIDENCE_INDEX.md).

## Three execution modes

| Mode | API `mode` | What chooses the next action | API key | LLM network calls |
|---|---|---|---|---|
| Deterministic Python pipeline | `deterministic` | Fixed Python workflow | none | none |
| Interactive AI Agent, Offline Replay | `agent_replay` | Scripted deterministic adapter with 3 traces | none | none |
| Interactive AI Agent, Live (opt-in) | `agent_live` | An LLM over an OpenAI-compatible HTTPS API (allowlisted providers, mock-tested) | required | to the one approved endpoint |

Replay is not a model and is not presented as one: it is a scripted stand-in that goes through the
real `AgentRunner`, the real tools, the real hypothesis ledger and the real validator. The three
traces are:

| `replay_scenario` | What it demonstrates | Observed on the demo data |
|---|---|---|
| `full_breakdown` | Period comparison, then a breakdown by every requested dimension | `COMPLETED`, 3 evidence records, 5 findings accepted |
| `hypothesis_revision` | Hypothesis `H1` (North moved most) is contradicted by computed evidence and replaced by `H2` | `H1` contradicted; `H2` supersedes `H1` and is supported |
| `causal_abstention` | An English / Vietnamese "why" question | `ABSTAINED` (`unsupported_causal`), 0 findings accepted |

## Run it

Docker Compose (below, no API key needed) or [local development](#local-development-windows-powershell) with a virtualenv.

## Docker Compose demo (~60s after first build)

Needs Docker with Compose v2. The first build downloads the base image and Python packages, so it
takes longer than later starts. No `.env` file and no API key are required.

```powershell
docker compose up --build -d
```

- Swagger UI: <http://127.0.0.1:8030/docs>
- Streamlit Agent Trace + Power BI UI: <http://127.0.0.1:8501>

Both ports are published on `127.0.0.1` only. The containers run as a non-root user (uid `10001`).
The demo seeds an 8-row synthetic dataset ([`examples/sales.csv`](examples/sales.csv): revenue
1,000 → 600 VND, South −250, North −150). It is a different, smaller dataset than the one behind the
Power BI figures further down.

### PowerShell

```powershell
$api = "http://127.0.0.1:8030"

# Service health (default_policy_mode is local_only)
Invoke-RestMethod "$api/health"

# Seed a synthetic demo run (interactive_agent policy, external LLM disabled)
$run = Invoke-RestMethod -Method Post -Uri "$api/v1/demo/runs" -ContentType "application/json" -Body "{}"

# Helper: send UTF-8 bytes so Vietnamese text survives Windows PowerShell 5.1
function Invoke-Replay($scenario, $question) {
    $json = @{ mode = "agent_replay"; replay_scenario = $scenario; question = $question } | ConvertTo-Json
    Invoke-RestMethod -Method Post -Uri "$api/v1/runs/$($run.run_id)/ask" `
        -ContentType "application/json; charset=utf-8" `
        -Body ([System.Text.Encoding]::UTF8.GetBytes($json))
}

# 1. Full breakdown
$full = Invoke-Replay "full_breakdown" "What changed in revenue between January and February, and which region and product contributed most?"
$full | Select-Object status, sufficiency_status, goal_disposition
$full.accepted_findings | ForEach-Object { $_.candidate.evidence_id }

# 2. Contradicted hypothesis H1, revised to H2
$revision = Invoke-Replay "hypothesis_revision" "Did North drive the largest revenue change between January and February? Reconcile Region and Product."
$revision.predictions | Format-Table prediction_id, label_token, status, supersedes

# 3. Causal abstention, English and Vietnamese
$why = Invoke-Replay "causal_abstention" "Why did revenue drop in February, and tại sao khu vực South giảm mạnh?"
$why | Select-Object status, goal_disposition
$why.accepted_findings.Count   # 0

# Persisted step trace of the latest analysis on this run
$trace = Invoke-RestMethod "$api/v1/runs/$($run.run_id)/trace"
$trace.steps | Format-Table step_index, event, tool, reason
```

### curl (bash, Git Bash, macOS, Linux)

```bash
API=http://127.0.0.1:8030
curl -s $API/health

RUN_ID=$(curl -s -X POST $API/v1/demo/runs -H 'Content-Type: application/json' -d '{}' \
  | sed -E 's/.*"run_id":"([a-f0-9]{32})".*/\1/')

curl -s -X POST $API/v1/runs/$RUN_ID/ask -H 'Content-Type: application/json' \
  -d '{"mode":"agent_replay","replay_scenario":"full_breakdown","question":"What changed in revenue between January and February, and which region and product contributed most?"}'

curl -s -X POST $API/v1/runs/$RUN_ID/ask -H 'Content-Type: application/json' \
  -d '{"mode":"agent_replay","replay_scenario":"hypothesis_revision","question":"Did North drive the largest revenue change between January and February? Reconcile Region and Product."}'

curl -s -X POST $API/v1/runs/$RUN_ID/ask -H 'Content-Type: application/json' \
  -d '{"mode":"agent_replay","replay_scenario":"causal_abstention","question":"Why did revenue drop in February?"}'

curl -s $API/v1/runs/$RUN_ID/trace
```

Stop the demo:

```powershell
docker compose down
```

| Endpoint | Purpose |
|---|---|
| `GET /health` | Liveness, default policy mode, supported modes |
| `POST /v1/demo/runs` | Seed a run from the synthetic dataset and confirmed business contract |
| `POST /v1/runs/{run_id}/ask` | Run `deterministic`, `agent_replay` or `agent_live`; returns steps, predictions, `EV_...` evidence, accepted and rejected findings, usage |
| `GET /v1/runs/{run_id}/trace` | Read the persisted trace and validation summary |

### Optional: Live mode

Live mode sends data to an external provider and can cost money, so it is off until you ask for it
twice: when creating the run and when asking.

```powershell
if (-not (Test-Path .env)) { Copy-Item .env.example .env }
# Edit .env: fill in one provider key. Never commit this file.
docker compose up -d

$create = @{ policy_mode = "interactive_agent"; enable_live = $true; provider_id = "openai"
             base_url = "https://api.openai.com/v1"; max_cost_usd = 0.10 } | ConvertTo-Json
$live = Invoke-RestMethod -Method Post -Uri "http://127.0.0.1:8030/v1/demo/runs" -ContentType "application/json" -Body $create

$ask = @{ mode = "agent_live"; provider_id = "openai"; model = "<model-id>"; api_key_env = "OPENAI_API_KEY"
          question = "What changed in revenue between January and February?" } | ConvertTo-Json
Invoke-RestMethod -Method Post -Uri "http://127.0.0.1:8030/v1/runs/$($live.run_id)/ask" -ContentType "application/json" -Body $ask
```

| `provider_id` | `base_url` | `api_key_env` |
|---|---|---|
| `openai` | `https://api.openai.com/v1` | `OPENAI_API_KEY` |
| `groq` | `https://api.groq.com/openai/v1` | `GROQ_API_KEY` |
| `gemini` | `https://generativelanguage.googleapis.com/v1beta/openai` | `GEMINI_API_KEY` |
| `custom` | the server's `BI_ANALYST_LLM_BASE_URL` | `BI_ANALYST_API_KEY` |

Each allowlisted provider (`openai` -> `OPENAI_API_KEY`, `groq` -> `GROQ_API_KEY`, `gemini` ->
`GEMINI_API_KEY`, plus the optional server-configured `BI_ANALYST_LLM_BASE_URL` ->
`BI_ANALYST_API_KEY`) is strictly bound 1:1 to its own credential variable, with zero cross-provider
fallback. Unapproved URLs or mismatched key variables fail closed with `403 ENDPOINT_DENIED`, and
missing credentials return `400 API_KEY_MISSING`.

The `custom` provider is optional and is set up by the server operator, not by the API caller. Set
both variables in the API process before it starts, then use `provider_id = "custom"`,
`api_key_env = "BI_ANALYST_API_KEY"` and that same URL as `base_url`. [`compose.yaml`](compose.yaml)
does not forward `BI_ANALYST_API_KEY`, so this example starts the API locally:

```powershell
$env:BI_ANALYST_LLM_BASE_URL = "https://llm.example.com/v1"   # your endpoint
$env:BI_ANALYST_API_KEY = Read-Host "Custom endpoint key"
.\.venv\Scripts\python.exe -m uvicorn bi_analyst.api:create_app --factory --host 127.0.0.1 --port 8030
```

Under Docker Compose, provider keys are passed only to the `api` container, so use Live mode through
<http://127.0.0.1:8030/docs> or the requests above. The Streamlit `ui` container
(`127.0.0.1:8501`) runs Replay and Deterministic modes offline and displays an explicit notice if
Live mode is selected without keys in the UI container.

The live adapter is covered by offline tests with a mocked HTTP transport; it has not been evaluated
against these providers, and model support for forced tool calling varies. The cost cap is computed
from the token rates in the run policy (defaults: $0.15 input, $0.60 output per million), not from
your provider's price list.

## MCP server: use the tools from any MCP client

The same three deterministic tools, plus `describe_dataset`, are available over the
[Model Context Protocol](https://modelcontextprotocol.io) (stdio), so Claude Desktop, an IDE agent
or another service can call them directly.

```powershell
.\.venv\Scripts\python.exe -m pip install -e ".[mcp]"
.\.venv\Scripts\bi-analyst-mcp.exe          # serves the bundled synthetic demo
```

The demo needs the repository's `examples/` folder, so install editable (`-e`) or set
`BI_ANALYST_EXAMPLES_DIR`.

Claude Desktop (`claude_desktop_config.json`), with the path to your checkout:

```json
{
  "mcpServers": {
    "evidence-bi-analyst": {
      "command": "C:\\path\\to\\evidence-bi-analyst-public\\.venv\\Scripts\\bi-analyst-mcp.exe"
    }
  }
}
```

Then ask, for example, "Compare Revenue for January and February 2026 by Region and cite the evidence IDs."

| Property | How it holds |
|---|---|
| Read-only | Four tools, all annotated read-only and closed-world. No write, file, SQL or network tool. |
| Same numbers as the agent | Each MCP result equals the direct `Analytics` call, including its `EV_...` evidence ID (tested). |
| Data that may leave the machine | Results go to the client's model, usually a cloud LLM. The server refuses to start unless the data policy declares the dataset `synthetic` or `public` (a declaration by whoever writes the policy, not a check of the data), and refuses an unconfirmed contract. If `approved_dataset_hashes` is set, the CSV must match one of them. Labels are **not** tokenized here. |
| Policy allowlists | Non-empty `approved_metrics` and `approved_dimensions` are enforced per call, including filter dimensions; an empty list allows all. |
| Errors | Known failures return coded errors (`UNKNOWN_DIMENSION`, `INVALID_REQUEST`, ...); anything unexpected returns only "Error executing tool &lt;name&gt;". No stack traces or paths reach the client (tested). |

Custom data: `bi-analyst-mcp --csv data.csv --contract contract.json --policy policy.json`.

**Limit:** the client's model writes the final answer. The server tells it to cite evidence IDs
and not to state causes, but the four-gate finding validation and the causal-abstention gate run
only in this project's own agent loop, not in the client.

## Architecture & trust guarantees

| Guarantee | How it is enforced |
|---|---|
| The LLM never computes numbers | Only three read-only deterministic tools exist: `aggregate_metric`, `compare_periods`, `breakdown_change`. There is no code execution, SQL or free-form calculation path. |
| Evidence is tamper-evident | Each tool result gets an `EV_...` ID derived from a hash of its content, dataset and contract revision. Edited or stale evidence no longer matches its ID. |
| Four-gate finding validation | [`finding_validation.py`](src/bi_analyst/finding_validation.py) must pass `numerical`, `evidence_linkage`, `scope` and `interpretation` for a finding to be accepted. The API re-runs the check on accepted findings before returning them from `/ask`. |
| No egress by default | The default data policy is `local_only`: no external LLM call, even when keys are present in the environment. The demo endpoint seeds an `interactive_agent` policy with external LLM disabled unless `enable_live` is set. |
| Labels are tokenized before egress | In agent payloads, dimension values appear as opaque tokens (`v0`, `v1`, ...). Dimension labels named in your question are resolved locally to `<Dimension>:<token>` references (`Region:v0`); a label that is ambiguous across dimensions is rejected. Live mode still sends the rest of your question text, plus aggregated numbers. |
| Credentials bound to one provider | `openai`, `groq`, `gemini` and the optional server-configured `custom` endpoint each read only their own key variable. There is no cross-provider fallback; an unapproved URL or mismatched variable fails closed. |
| Model prose is not echoed | Public endpoints sanitize model-written trace prose, replacing it with typed step summaries. |
| Sensitive-pattern blocking | `FORBIDDEN_TEXT` rejects email addresses, credential-shaped strings and key material in questions and outbound payloads. It is a pattern filter, not a full PII detector. |
| Bounded agent loop | Interactive runs have finite model-call, tool-call, output-token and run-time limits; live runs also need a finite cost cap. A per-run `RunBudgetLedger` caps cumulative live calls and cost across repeated `/ask` requests. |
| Self-correcting hypothesis ledger | The agent registers structured predictions and Python grades them against computed evidence (`supported_by_observation`, `contradicted`, `inconclusive`). A revision needs a new ID that supersedes the old one (`H1 -> H2`). A revision made after seeing the data is a corrected observation, not an independent test. |
| Bilingual causal abstention | A deterministic EN / VI gate (`why`, `cause`, `tại sao`, `vì sao`, `nguyên nhân`, `lý do`) marks the goal `unsupported_causal`; descriptive evidence is collected but no root finding is accepted. |

Failure modes and their expected behavior are listed in
[`docs/SECURITY_AND_FAILURE_MODES.md`](docs/SECURITY_AND_FAILURE_MODES.md).

---

## Power BI report dataset & observed findings (separate from Docker demo)

These figures come from the synthetic dataset embedded in the Power BI report (revenue +60,000 VND).
The Docker Compose demo seeds [`examples/sales.csv`](examples/sales.csv) instead (revenue
1,000 -> 600 VND), so the two sets of numbers are not expected to match.

> **Business Question**: Did observed Revenue change between the baseline period `2026-01-01` to `2026-02-01` and the comparison period `2026-02-01` to `2026-03-01`, and how do Region and Product segment movements account for that change?

Native screenshots are kept as verification records and are not presented as proof for a different generated revision.

### Three Observed Facts (Synthetic Demonstration)

1. **Overall Revenue Growth**: Total observed revenue increased from **943,363 VND** to **1,003,363 VND**, representing a net change of **+60,000 VND** (+6.36%).
2. **Regional Divergence**: The **North** region expanded by **+122,000 VND**, which was partially offset by contractions in **South** (**−42,000 VND**) and **West** (**−20,000 VND**), exactly accounting for the +60,000 VND net movement.
3. **Product Composition**: The **Anchor** product drove **+80,000 VND** in growth, while **Growth** (**−15,000 VND**) and **Stable** (**−5,000 VND**) softened, reconciling to the identical +60,000 VND delta.

### Analytical Limitation

> [!WARNING]
> **No Causal Claim**: Observed accounting contributions do not establish external causation, price elasticity, marketing effectiveness, or long-term trends. As noted on the dashboard: *mới quan sát hai kỳ dữ liệu, chưa đủ điều kiện kết luận xu hướng dài hạn*. Further investigation requires domain context.

---

## Power BI report

Open [`deliverables/PowerBI_Demo_Refresh_R19_allcorrect_scopeinvert_tmdl/EvidenceBI.pbip`](deliverables/PowerBI_Demo_Refresh_R19_allcorrect_scopeinvert_tmdl/EvidenceBI.pbip) in Power BI Desktop and press Refresh. The model loads embedded data; no cloud connection is needed.

The report is a PBIP project (PBIR report + TMDL semantic model) generated by [`src/bi_analyst/bi.py`](src/bi_analyst/bi.py). Its DAX results were reconciled against the Python results (7/7 contexts, 35 values), and both pages were checked in Power BI Desktop, including click interactions. Second page: [evidence and scope](deliverables/verification/dashboard_refresh_r3/media_r19_20260929/r19_page2_evidence_scope.jpg).

The V1 Streamlit UI was also walked through in a browser: analysis and export, the confirmation guard, and abstention on causal questions in English and Vietnamese. Full records for both: [`docs/VERIFICATION_NOTES.md`](docs/VERIFICATION_NOTES.md).

---

## Stack & file map

**Stack:** Python 3.12, FastAPI, Uvicorn, Pydantic, Pandas, httpx, OpenAI Responses API and
OpenAI-compatible Chat Completions, Streamlit, Docker Compose, Power BI (PBIP, TMDL, DAX), Pytest,
Ruff, GitHub Actions.

| Path | Responsibility |
|---|---|
| [`src/bi_analyst/api.py`](src/bi_analyst/api.py) | FastAPI service, typed responses, safe error mapping |
| [`src/bi_analyst/runtime.py`](src/bi_analyst/runtime.py) | Bounded observe / act agent loop |
| [`src/bi_analyst/provider.py`](src/bi_analyst/provider.py) | Structured action schema and LLM adapters |
| [`src/bi_analyst/replay_fixtures.py`](src/bi_analyst/replay_fixtures.py) | Offline replay adapter and its 3 scenarios |
| [`src/bi_analyst/analytics.py`](src/bi_analyst/analytics.py) | The three deterministic tools |
| [`src/bi_analyst/mcp_server.py`](src/bi_analyst/mcp_server.py) | Read-only MCP server over the same tools |
| [`src/bi_analyst/finding_validation.py`](src/bi_analyst/finding_validation.py) | Four-gate claim validation |
| [`src/bi_analyst/security.py`](src/bi_analyst/security.py) | Egress policy, label tokenization, sensitive-pattern blocking |
| [`src/bi_analyst/ui.py`](src/bi_analyst/ui.py) · [`app.py`](app.py) | Streamlit UI and launcher |
| [`src/bi_analyst/bi.py`](src/bi_analyst/bi.py) | Power BI PBIP export |
| [`Dockerfile`](Dockerfile) · [`compose.yaml`](compose.yaml) | Non-root image; API and UI services on loopback ports |
| [`.dockerignore`](.dockerignore) | Deny-by-default build context; secret and cache files are excluded |
| [`.env.example`](.env.example) | Optional live-mode settings, all keys empty |

**Development note:** built with AI coding assistants under a written plan, with independent review
passes and tests required before each step was accepted; the planning and review records are kept in
[`docs/`](docs/).

---

## Local development (Windows PowerShell)

Requires Python 3.12+. After dependencies are installed, the default modes run locally with no cloud LLM or telemetry calls.

### 1. Setup environment

```powershell
py -3 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.lock
.\.venv\Scripts\python.exe -m pip install --no-deps -e .
```

### 2. Run test suite & linter

```powershell
$env:TEMP = "$env:LOCALAPPDATA\Temp"; $env:TMP = "$env:LOCALAPPDATA\Temp"
.\.venv\Scripts\python.exe -m pytest -q --tb=short
.\.venv\Scripts\ruff.exe check .
```

*V1 final baseline*: **440 passed, 2 skipped** (Windows symlink privileges documented), **0 failed**, all Ruff checks passed ([record](docs/RELEASE_EVIDENCE_INDEX.md)). On this branch `pytest -q` also runs the interactive agent, FastAPI and Trace UI tests (`test_interactive_agent.py`, `test_api.py`, `test_ui.py`), so its totals are higher than the baseline.

### 3. Launch the API (FastAPI)

```powershell
.\.venv\Scripts\python.exe -m uvicorn bi_analyst.api:create_app --factory --host 127.0.0.1 --port 8030
```

### 4. Launch the UI (Streamlit)

```powershell
.\.venv\Scripts\python.exe -m streamlit run app.py --server.address 127.0.0.1 --server.port 8501 --browser.gatherUsageStats false
```

## Limitations

- The causal-question gate is keyword-based: some rephrasings are not caught, and a few descriptive questions containing the same words are declined (fail-safe).
- The live evaluation covers a small synthetic scenario set.
- The API has no authentication: anyone who can reach it can create live runs against an allowlisted provider and spend its configured key. The budget ledger is per run, not a global spend limit. Keep the API bound to loopback; do not expose it to a network.
- The Compose demo keeps runs in temporary container storage: `docker compose down` discards them, and the API and UI containers do not share runs.
- On page 2 of the report, long table cells are truncated.

---

## Scope & Boundaries

- **Single Additive Metric**: Supported exclusively for `Revenue`.
- **Two Explicit Periods**: Non-overlapping baseline and comparison intervals.
- **Fixed Dimensions**: `Region` and `Product`.
- **Bounded Deterministic Tools**: Analytical agent calls strictly 3 deterministic read-only tools; no arbitrary free-form code execution or dynamic layout hallucination.
- **Application LLM Policy**: Default is `OFF`/`local_only`. External cloud API calls are disabled unless a run is explicitly created for Live mode.

For the public evidence map and current release limitations, refer to [`docs/RELEASE_EVIDENCE_INDEX.md`](docs/RELEASE_EVIDENCE_INDEX.md).
