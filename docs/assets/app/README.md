# How the README screenshots were captured

All images use the synthetic demo dataset `examples/sales.csv` (8 rows). No API keys were set and no LLM call was made.

| File | What it shows | How | Date |
|---|---|---|---|
| `streamlit-agent-trace.png` | Streamlit tab 2, Offline Replay `full_breakdown`: tool calls, `EV_...` evidence, four-gate validator results | `python -m streamlit run app.py --server.address 127.0.0.1 --server.port 8501 --server.headless true --browser.gatherUsageStats false`; headless Edge driven over the DevTools protocol (open tab 2, click "Chạy Interactive Agent", scroll to the run overview, 1280x1700 viewport) | 2026-12-05 |
| `api-swagger.png` | FastAPI Swagger UI | `python -m uvicorn bi_analyst.api:create_app --factory --host 127.0.0.1 --port 8030`; `msedge --headless --window-size=1280,900 --virtual-time-budget=20000 --screenshot=... http://127.0.0.1:8030/docs` | 2026-12-05 |
| `powerbi-business-overview.jpg` | Page 1 of the generated Power BI report | Existing verification screenshot `deliverables/verification/dashboard_refresh_r3/media_r19_20260929/r19_page1_business_overview.jpg`, resized to max 1280 px wide | existing file |

SHA-256:

```
d51cd60c383070584e654fe36b5b70570c34d71a2c4734dc43cbe299da74239a  streamlit-agent-trace.png
cb295d5b5a25f3ba4a99570a8e8251bc3c3fb7f4625947431703eaaf63f3693a  api-swagger.png
281d43de6f1e49e7da194c4545fcd142aa59a9a88afa8d3bac38e7a6dd48577f  powerbi-business-overview.jpg
```
