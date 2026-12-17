# CLAUDE.md — OpsPilot Engineering Rules & Invariants

## Mission
We are building **OpsPilot**, a production-grade, multi-tenant **Enterprise AI Ops & Document Agent** platform designed to demonstrate the intersection of **AI Engineering** (hybrid RAG, stateful agents, statistical evals, cost/latency model routing, guardrails) and **Forward Deployed Engineering (FDE)** (messy enterprise data, strict RBAC, HITL governance, idempotent legacy integrations, zero-code-change multi-tenant onboarding).

## Tech Stack
- **Backend:** Python 3.12+, FastAPI, Pydantic v2, SQLAlchemy 2.0 (async), PostgreSQL + `pgvector`
  - Must also support a seamless local/CI test database mode (e.g., async SQLite with Python cosine/BM25 fallback OR Postgres when `DATABASE_URL` points to Postgres) so `pytest` passes 100% offline/without Docker AND runs with full Postgres+pgvector via `docker compose up`.
- **Agent Engine:** Explicit, custom persistent state machine stored in DB (no opaque black-box agent loops).
- **LLM Layer:** Provider-agnostic client supporting Anthropic, OpenAI, and a high-fidelity deterministic `MockLLM` mode (`LLM_PROVIDER=mock`) with realistic latency/token simulation and adversarial/policy test hooks so tests and CI run deterministically without paid API keys, while remaining 1-env-var switchable to live models.
- **Document Generation & Parsing:** `reportlab` or `fpdf2` for generating realistic messy multi-page PDFs (tables, discrepancies, embedded prompt injections) + `pypdf`/`pdfplumber` or `pymupdf` for layout/table-aware extraction with exact `(doc_id, page_number, section, exact_quote)` citations.
- **Frontend (Phase 2):** Next.js (App Router, TypeScript, Tailwind CSS) Ops & Observability Dashboard in `/web`.
- **Tooling:** `pytest`, `pytest-asyncio`, `httpx`, `ruff`, `docker-compose.yml`, GitHub Actions.

## Non-Negotiable Engineering & Security Invariants
1. **Strict Pre-Filtered RBAC:** Access control (`tenant_id`, `allowed_departments`, `min_clearance`) MUST ALWAYS be enforced at the database/retrieval query layer (`WHERE` clause pre-filtering). NEVER retrieve unauthorized documents and rely on LLM prompts to hide them. `rbac_leak_rate` MUST be `0.0%`.
2. **Reversible PII Redaction:** Personal/sensitive data (SSNs, credit cards, personal emails, phone numbers, bank accounts) MUST be redacted/tokenized BEFORE any payload is sent to an external LLM client.
3. **Zero Core Tenant Hardcoding:** Core engine modules (`src/opspilot/core/`, `src/opspilot/agent/`, `src/opspilot/retrieval/`) MUST NEVER contain `if tenant_id == ...` branches. All tenant behavior (prompts, tool bindings, RBAC policies, HITL thresholds, model routing tiers) MUST live in validated YAML files under `configs/tenants/*.yaml`.
4. **Transactional Idempotency & Optimistic Locking:**
   - Every mutating tool (`issue_refund`, `restart_service`, `escalate_incident`, etc.) MUST require and enforce an `idempotency_key` in the database so concurrent retries or duplicate webhooks execute the side effect **exact-once**.
   - Agent run checkpoints MUST use optimistic locking (`version` column) to prevent concurrent state corruption.
5. **Prompt Injection Isolation:** Untrusted document text, invoice notes, and user ticket bodies MUST be clearly delimited as untrusted data and NEVER allowed to override Risk Policy thresholds or invoke blocked/high-risk tools without Policy Engine + HITL approval.
6. **No Stubs / No Weakened Tests:** Never leave `TODO` placeholders, skipped tests, or weakened assertions. If a red-team or concurrency test fails, fix the root cause in core code.

## Specification Roadmap
- **Phase 1 Spec:** `docs/PHASE1_SPEC.md` — Architecture, Messy PDFs, Permission-Aware Hybrid RAG, Crash-Recoverable Stateful Agent, HITL Pause/Resume, Concurrency-Safe Idempotency, 100-Case Stratified Eval Harness, Model Router, and 2 YAML Tenants (`acme-finops` + `nova-it-support`).
- **Phase 2 Spec:** `docs/PHASE2_SPEC.md` — Next.js Ops Dashboard (Live Console, HITL Inbox, Trace Waterfall, Eval Charts), 20+ Adversarial Red-Team & Chaos Tests, One-Command Docker Compose, CI Regression Gate, Executive Case Study `README.md`, and Interview/Demo Docs.

## Standard Verification Commands (keep these working in `Makefile`)
- `make lint` — Run `ruff check` & formatting checks
- `make test` — Run full `pytest` suite (including security, concurrency, HITL, and red-team tests)
- `make seed` — Generate messy PDFs and seed both tenants
- `make eval-compare` — Run Baseline vs Routed 100-case benchmark and write `evals/reports/latest_benchmark.md` & `.json`
