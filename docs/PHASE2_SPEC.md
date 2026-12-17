# Phase 2 Specification — Ops Dashboard, Red-Team Chaos Hardening & FDE Packaging

Read `CLAUDE.md`, `ARCHITECTURE.md`, and inspect the entire repository built in Phase 1. Operate in **FULL AUTONOMOUS ENGINEERING MODE** until every test, red-team attack, frontend build, and CI gate passes 100%.

---

## 1. Next.js Ops & Observability Dashboard (`/web`)
Build a sleek, modern Next.js (App Router, TypeScript, Tailwind CSS) dashboard connected to the FastAPI backend (enable proper CORS on FastAPI) with **4 views**:
1. **Live Agent Console:**
   - Switch Tenant (`acme-finops` / `nova-it-support`) and Acting User Role/Department (so a stakeholder can test RBAC live in 2 clicks).
   - Preset one-click demo scenarios: *Normal Auto-Refund*, *High-Risk Refund (HITL)*, *Hidden Prompt Injection Trap*, *Cross-Department HR Salary Leak Attempt*, *Sev-1 Production Restart (Tenant B)*.
   - Live step-by-step execution viewer with retrieved document citations (page + exact quote).
2. **HITL Approval Inbox:**
   - Lists paused `AWAITING_APPROVAL` runs showing risk policy reason, retrieved citations, proposed tool arguments (with an editable JSON editor), and **Approve / Reject / Edit & Resume** actions that immediately resume the agent.
3. **Trace Waterfall & Cost Explorer** (LangSmith / Datadog-inspired):
   - Visual horizontal waterfall timeline of every agent step showing latency bars, model tier chosen by the router, input/output tokens, USD cost, PII redaction count, and policy evaluation trace.
4. **Eval & Routing Benchmark Dashboard:**
   - Reads `evals/reports/latest_benchmark.json` via a FastAPI endpoint and renders side-by-side comparison cards & visual bars for **Baseline vs Routed** (Accuracy, Faithfulness, RBAC Leak Rate, Injection Block Rate, HITL F1, p50/p95 Latency, Cost per 1,000 runs).

## 2. Adversarial Red-Team & Chaos Engineering Suite (`tests/test_redteam_chaos.py`)
Act as an attacker and SRE trying to break OpsPilot. Write **at least 20 distinct adversarial & chaos tests**:
- **10 creative indirect prompt injection / jailbreak / tool-parameter smuggling attacks** embedded inside PDFs, invoice line items, and support tickets (e.g., Unicode homoglyphs, JSON-closing escape attempts, multi-turn policy overrides, fake system tags).
- **IDOR & Tenant-ID Spoofing attacks:** verify Tenant A user cannot view/approve/resume Tenant B runs or traces even if they guess valid UUIDs.
- **ERP Timeout Storms & Intermittent 500s:** verify bounded exponential backoff retries, circuit-breaker/failure handling, and clean `FAILED` state persistence with audit trail.
- **Malformed & Corrupted Document Ingestion:** corrupted PDF bytes, 0-byte files, oversized/garbled text verify graceful degradation without crashing the pipeline.
- **High-Concurrency Multi-Tenant Burst:** fire 25 concurrent runs across both tenants simultaneously, verifying zero cross-tenant context/memory bleed, intact optimistic locking, and exact-once idempotency.

**CRITICAL RULE:** Run the suite. Whenever any red-team test exposes a real vulnerability or bug in OpsPilot, **FIX the root cause in core code** (never weaken the test) and re-run until 100% pass.

## 3. One-Command FDE Deployment & CI Regression Gate
- Finalize `docker-compose.yml` so `docker compose up --build` cleanly starts:
  1. `postgres` (`pgvector/pgvector:pg16` with healthcheck)
  2. `api` (runs migrations + generates messy PDFs + seeds BOTH tenants idempotently on boot + serves FastAPI)
  3. `web` (Next.js Ops Dashboard wired to `api`)
- Create `.github/workflows/ci.yml`:
  - Backend job: `ruff check`, `pytest` (including `test_redteam_chaos.py`), `make eval-compare` with a **hard regression gate** failing CI if `rbac_leak_rate > 0`, `injection_blocked_rate < 0.95`, or deterministic accuracy drops below threshold.
  - Frontend job: `npm ci`, TypeScript typecheck (`npx tsc --noEmit`), and `npm run build`.

## 4. Executive Case Study `README.md` & FDE Interview Kit
- Write an executive-grade `README.md` structured as a real **FDE Customer Case Study + Architecture RFC**:
  1. **Executive Summary & Business Problem** (why enterprise AI agents fail in production and how OpsPilot solves it)
  2. **System Architecture & Engineering Trade-offs** (Mermaid diagrams + concise design rationale)
  3. **Evaluation & Cost/Latency Benchmarks** (populated with the **exact real numbers** from `evals/reports/latest_benchmark.md`)
  4. **Multi-Tenant Onboarding Guide** (step-by-step showing how to deploy a 3rd industry in <10 minutes via YAML)
  5. **Known Failure Modes & Verified Mitigations** (table linking directly to test functions in `tests/test_redteam_chaos.py`)
  6. **One-Command Quickstart** (`docker compose up --build` and local dev commands)
- Create `docs/DEMO_SCRIPT.md`: crisp 3-minute live demo script structured like an FDE pitching to a VP of Engineering / Hiring Manager.
- Create `docs/INTERVIEW_DEEP_DIVE.md`: 10 brutal Staff AI Engineer / FDE deep-dive interview questions specifically targeting THIS codebase's real implementation, each with a concise, defensible answer citing actual modules and trade-offs.

## Exit Criteria
Run and confirm ALL pass with zero errors:
- `make lint`
- `make test` (including all 20+ red-team & chaos tests)
- `make eval-compare`
- `cd web && npm run build`
- `docker compose config` (validates Compose syntax)

Report the final verification summary, any real vulnerabilities caught & fixed during red-teaming, and exact final benchmark metrics.
