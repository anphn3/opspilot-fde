# Live verification: Anthropic

**Not run. $0.00 spent.** Checked last on 2026-12-24.

The API rejects the key in `.env`: `GET /v1/models`, which is free, answers 401 "invalid x-api-key". The key has the right length and format and was read correctly, so it has probably been revoked or belongs to a deleted workspace. No request that costs money was sent.

What is known without it: The adapter's requests, prompt caching, prices, refusals and error handling are tested against a stubbed SDK client, and every parameter it sends is checked against the installed SDK. How well the Claude models do these tasks is not known.

Models it would use: fast `claude-haiku-5-5` (low effort), frontier `claude-opus-5-5` (medium effort).

## To run it

Put a working key in `.env`, then run these in order. Each command stops before it would exceed its budget.

Smoke test:

```bash
LLM_PROVIDER=anthropic EMBEDDER_PROVIDER=fastembed RERANKER_PROVIDER=cross_encoder \
  python -m evals.run_eval --mode routed --case-ids nova-009,nova-010 --max-budget-usd 0.20 \
  --max-total-usd 2.30 --out evals/reports/live/anthropic --stem smoke
```

The same 45 cases as OpenAI:

```bash
LLM_PROVIDER=anthropic EMBEDDER_PROVIDER=fastembed RERANKER_PROVIDER=cross_encoder \
  python -m evals.run_eval --mode routed --stratified 45 --max-budget-usd 1.40 \
  --max-total-usd 2.30 --out evals/reports/live/anthropic --stem v1
```

Without routing, 12 hospital cases:

```bash
LLM_PROVIDER=anthropic EMBEDDER_PROVIDER=fastembed RERANKER_PROVIDER=cross_encoder \
  python -m evals.run_eval --mode baseline --no-judge --max-budget-usd 0.60 --case-ids meridian-001,meridian-002,meridian-003,meridian-006,meridian-007,meridian-008,meridian-010,meridian-011,meridian-012,meridian-013,meridian-014,meridian-015 \
  --max-total-usd 2.30 --out evals/reports/live/anthropic --stem frontier_only
```

Then `python -m evals.live_report` rewrites this page from the results. It names every failure that still needs an explanation in `evals/live_runs.yaml`.
