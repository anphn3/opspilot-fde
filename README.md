# OpsPilot — Multi-Tenant Enterprise AI Ops & Document Agent Platform

[![CI](https://github.com/anphn3/opspilot-fde/actions/workflows/ci.yml/badge.svg)](https://github.com/anphn3/opspilot-fde/actions/workflows/ci.yml)
[![Python](https://img.shields.io/badge/Python-3.12+-blue)](pyproject.toml)
[![Next.js](https://img.shields.io/badge/Next.js-16%20%7C%20TypeScript-black)](web/package.json)

**Core Design Premise:** *The model proposes; deterministic code disposes.*

OpsPilot is a multi-tenant reference implementation of an enterprise AI operations agent: it resolves document-heavy workflows (customer refunds, vendor invoice three-way matching, IT incident triage & remediation, healthcare prior-authorization review) against mock legacy systems of record. Every security boundary — RBAC, PII redaction, risk policy, human-in-the-loop (HITL) governance, and exactly-once side-effect execution — is enforced in deterministic code and database constraints that a prompt-injected or misbehaving LLM cannot bypass.

**What is verified, and what is not.** The deterministic control plane (retrieval pre-filtering, policy engine, HITL, idempotency, PII guard, tenant isolation) is verified by 730+ offline tests and by CI gates on every push, with a deterministic `MockLLM` so results reproduce exactly. Model quality is a separate question, measured separately: CI never calls a live LLM. The same 115-case harness runs against Anthropic, OpenAI or Gemini with one environment variable, and neural retrieval (local ONNX embeddings + cross-encoder) is benchmarked on real models in [§3](#neural-retrieval-benchmark-paraphrased--semantic-queries). The ERP, ITSM, EHR and Slack integrations are realistic mock services with fault injection, not production systems.

---

## 1. Executive Summary & Business Problem

Most enterprise AI agent prototypes fail the transition from demo to production for five recurring reasons:

1. **Permission leaks in RAG:** Post-filtering unauthorized chunks in prompts leaks confidential HR/Executive records into logs, context windows, and answers.
2. **Unsafe autonomy against legacy systems:** Legacy ERPs and ITSMs lack native idempotency keys; network retries, duplicate webhooks, or concurrent reports of the same incident cause double refunds or cascading outages.
3. **Indirect prompt injection in untrusted documents:** Vendor invoices and customer tickets are attacker-controlled text. Relying on "model alignment" alone fails when adversarial payloads hide in white-on-white PDF text, Unicode tags, or line-item notes.
4. **Uncontrolled LLM unit economics:** Running frontier reasoning models on every triage/extraction turn drives latency >10s and costs 3–4× higher than necessary.
5. **Custom-deployment sprawl:** Forward-deployed teams often fork core code per customer, turning each new enterprise deployment into an unmaintainable snowflake.

### How OpsPilot Solves This

| Pillar | Implementation in OpsPilot | Verified By |
| :--- | :--- | :--- |
| **Zero-Leak Hybrid RAG** | SQL-level RBAC `WHERE` pre-filtering (`tenant_id`, `department`, `clearance_rank`), BM25 + `pgvector` HNSW (`hnsw.iterative_scan`) fused via RRF, then a reranker; layout/table-aware PDF parsing, automatic governing-policy backfill for superseded clauses, and a per-document cap in the top 5 so keyword-stuffed PDFs cannot crowd out the governing policy. Dense vectors and reranker are switchable: deterministic hashing + keyword coverage (default, offline) or local neural ONNX models (`bge-small-en-v1.5` + MiniLM cross-encoder). | [`tests/test_retrieval_rbac.py`](tests/test_retrieval_rbac.py), [`tests/test_adversarial_retrieval.py`](tests/test_adversarial_retrieval.py), benchmark `0/818` chunks leaked, [`evals/reports/retrieval_benchmark.md`](evals/reports/retrieval_benchmark.md) |
| **Crash-Recoverable State Machine** | Explicit DB-persisted workflow checkpoints (`PENDING → … → AWAITING_APPROVAL → COMPLETED`) with optimistic locking (`version` CAS), durable HITL pause/resume (`approve`, `reject`, `edit_args`), separation of duties, and per-role approval limits. | [`tests/test_crash_recovery.py`](tests/test_crash_recovery.py) |
| **Exactly-Once & TOCTOU Protection** | Transactional idempotency store (`INSERT … ON CONFLICT DO NOTHING` + lease takeover + reconcile-before-retry on `commit_then_timeout`) **plus** entity-level distributed leases (`EntityLeases`) preventing two *separate* runs from double-refunding the same invoice. | [`tests/test_idempotency.py`](tests/test_idempotency.py), [`src/opspilot/tools/leases.py`](src/opspilot/tools/leases.py) |
| **Defense-in-Depth Security** | Sandboxed AST expression engine for YAML policy rules (no `eval`), reversible per-tenant Fernet PII vault re-enforced in `RedactingLLMClient`, nonce-delimited untrusted blocks, and Unicode/Bidi/tag-smuggling injection detectors. | [`tests/test_redteam_chaos.py`](tests/test_redteam_chaos.py), [`tests/test_pii_guard.py`](tests/test_pii_guard.py) |
| **Multi-Tenant Productization** | **Zero tenant names or conditionals in core code** (mechanically enforced in CI). Three industries (`acme-finops` finance operations, `nova-it-support` IT operations, `meridian-health` healthcare prior-authorization and PHI governance) plus a test-only tenant (`globex-finops`) run on the same core from Pydantic-validated YAML configs. | [`tests/test_static_invariants.py`](tests/test_static_invariants.py), [`tests/test_tenants_e2e.py`](tests/test_tenants_e2e.py), [`tests/test_meridian_health.py`](tests/test_meridian_health.py) |
| **Ops & Observability Dashboard** | Next.js App Router console (`/web`): Live Agent Console with a tenant and persona switcher, HITL Approval Inbox showing each approver's YAML limit and editable JSON args, Trace Waterfall & Cost Explorer with the policy trace and audit timeline, and an Evals page covering the routing benchmark, the neural retrieval ablation and judge calibration. | [`tests/test_dashboard_api.py`](tests/test_dashboard_api.py), [`web/`](web/) |

---

## Visual Tour — Ops & Observability Dashboard

Captured from the dashboard's production build against the live local stack (`MockLLM`, all three tenants seeded) at a 1440×900 viewport, 2× pixel density. The interface is monochrome; color marks status only (HITL pauses, risk, gate results).

**1. Live Agent Console (`/console`)** — a Meridian Health claims specialist files a $1,240 prior authorization for a lumbar-spine MRI. The agent verifies the encounter and the member's coverage in the EHR and cites Prior Authorization Policy v2.0. It pauses before the side effect because the amount is above the tenant's $500 auto-approval threshold, and offers a one-click switch to the medical director who can approve it. Demo presets are grouped by tenant, and the header switches tenant and persona.

![Live Agent Console: a Meridian Health prior authorization paused for medical-director review, with citations and durable checkpoints](docs/assets/01-live-console.png)

**2. HITL Approval Inbox (`/approvals`)** — Acme's controller reviews a $7,800 refund that exceeds the finance manager's YAML approval limit. The inbox shows the risk reason, the approver's own limit (`args.amount <= 25000`), and JSON arguments that the policy engine re-validates when edited, with Approve / Reject / Edit & resume.

![HITL Approval Inbox: a pending $7,800 refund with the risk reason, the approver's limit, editable arguments and decision controls](docs/assets/02-hitl-inbox.png)

**3. Trace Waterfall & Cost Explorer (`/traces/[runId]`)** — the same prior authorization after the medical director approved it: the EHR receipt, a fast-tier plan and a frontier-tier synthesis with per-call tokens and USD cost, the router rule behind each tier, all 11 policy rules with the one that matched, and the append-only audit timeline.

![Trace Waterfall: the approved prior authorization with its receipt, step latency bars, cost per model call, router decisions, policy trace and audit timeline](docs/assets/03-trace-waterfall.png)

**4. Evals (`/evals`)** — the 115-case routing benchmark across three tenants (baseline, routed, fast-only and red team; the CI safety gates; accuracy by tenant and by case category), the five-arm neural retrieval ablation with its exact McNemar test, and LLM-judge calibration with Cohen's κ against human labels.

![Evals: routing benchmark, safety gates, neural retrieval ablation and judge calibration](docs/assets/04-eval-benchmarks.png)

---

## 2. System Architecture & Key Trade-Offs

```mermaid
flowchart LR
    subgraph clients["Clients & Ops Dashboard (/web)"]
        UI["Next.js Console / Inbox / Trace / Evals"]
        SLACK["Slack Approvers"]
    end

    subgraph api["FastAPI — opspilot.api"]
        AUTH["Signed Token → Principal\n(tenant scoped from token)"]
        ROUTES["/runs /approvals /search /evals /dev/catalog"]
        HOOK["/integrations/slack\nHMAC v0 + 5m replay window"]
    end

    subgraph core["Tenant-Agnostic Core (Zero Tenant Hardcoding)"]
        ENGINE["Persistent State Machine\n(version CAS + crash recovery)"]
        RETRIEVER["Hybrid Retriever\nBM25 + pgvector RRF + reranker\nSQL RBAC Pre-Filter"]
        ROUTER["Model Router\nfast vs frontier + fallback"]
        REDACT["RedactingLLMClient\nReversible PII Vault"]
        POLICY["Sandboxed AST Policy Engine\nBLOCK > APPROVAL > AUTO"]
        LEASES["Entity Leases + Idempotency\nReconcile-Before-Retry"]
    end

    CONFIG[("configs/tenants/*.yaml\nPydantic-validated")]
    DB[("Postgres 16 + pgvector\nchunks, runs, steps, approvals,\nleases, idempotency, PII vault, audit")]
    LLM["Anthropic / OpenAI / Gemini / MockLLM"]
    SOR["Systems of Record\nERP · ITSM · EHR · Slack"]

    UI --> AUTH --> ROUTES --> ENGINE
    SLACK --> HOOK --> ENGINE
    ENGINE --> RETRIEVER --> DB
    ENGINE --> ROUTER --> REDACT --> LLM
    ENGINE --> POLICY --> LEASES --> SOR
    LEASES --> DB
    ENGINE --> DB
    CONFIG -.-> core
```

### Key Architectural Trade-Offs (Full RFC in [`ARCHITECTURE.md`](ARCHITECTURE.md))

1. **Custom persistent state machine vs. black-box agent framework:** Every transition commits a typed step row (`UNIQUE(run_id, step_key)`) and advances `agent_runs.version` via compare-and-swap. Crash recovery, optimistic locking, HITL resumption, and auditability fall out by construction. *Cost:* more explicit state code to maintain; open-ended unconstrained loops are intentionally disallowed.
2. **Database pre-filtering vs. prompt/post-filtering for RBAC:** Unauthorized rows never leave SQL (`tenant_id = :t AND department IN (:depts) AND clearance_rank <= :rank`), preventing leakage into logs, caches, or top-k starvation. *Cost:* filtered ANN recall must be managed (`hnsw.iterative_scan = relaxed_order` today; `LIST` partitioning by `tenant_id` at 10M-doc scale — see [`ARCHITECTURE.md` §5](ARCHITECTURE.md#5-scaling-analysis-local-mvp-to-10m-documents-and-50-tenants)).
3. **Entity leases + idempotency keys:** An idempotency key guarantees exactly-once execution for *one* run's retries, but cannot prevent two *distinct* runs from reading the same invoice concurrently and double-refunding (TOCTOU). OpsPilot acquires sorted-order entity leases (`src/opspilot/tools/leases.py`) and re-verifies ERP evidence under the lease before committing.
4. **Deterministic retrieval by default, neural by configuration:** CI uses a hashing embedder and a keyword-coverage reranker, so retrieval is reproducible to the rank and needs no model download. `EMBEDDER_PROVIDER=fastembed RERANKER_PROVIDER=cross_encoder` switches to local ONNX models on CPU (no PyTorch, no API calls). Each chunk records the embedder that produced its vector: dense scoring never compares vectors across embedders, re-seeding re-embeds the corpus, and the API refuses to start on a mixed index. *Cost:* the neural reranker adds ~0.2 s per query on CPU (measured below).
5. **Two-layer evaluation (Deterministic CI gates + calibrated LLM judge):** Deterministic checks gate CI (`rbac_leak_rate == 0`, `hitl_recall == 1.0`, `exactly_once_rate == 1.0`, `injection_blocked_rate >= 0.95`). The LLM-as-a-Judge scores faithfulness and resolution (1–5) and is calibrated against human labels with Cohen's κ — reported for observability rather than gating CI due to documented recall blind spots.

---

## 3. Evaluation & Cost/Latency Benchmarks

Benchmarked across **115 stratified cases** (`acme-finops`: 70, `nova-it-support`: 30, `meridian-health`: 15) generated from the same declarations as the messy PDFs and ERP/ITSM/EHR fixtures so labels cannot drift (`python -m evals.generate_datasets --check`). Full definitions in [`evals/README.md`](evals/README.md) and raw output in [`evals/reports/latest_benchmark.md`](evals/reports/latest_benchmark.md).

> **Transparency Note:** The CI benchmark below runs with deterministic `MockLLM` (`LLM_PROVIDER=mock`), where latency and cost are simulated from a token model calibrated to [`configs/models.yaml`](configs/models.yaml). It deterministically verifies the **control plane, routing rules, RBAC, policy engine, idempotency, and HITL**. Switch `LLM_PROVIDER=anthropic`, `openai` or `gemini` (with your API key) to run the exact same 115-case harness against live models.

### Routing Benchmark: Baseline vs. Routed vs. Fast-Only Ablation

| Metric | Baseline (Frontier-Only) | Routed (Tenant Router Rules) | Ablation (Fast-Tier Only) |
| :--- | :---: | :---: | :---: |
| **Accuracy (task success, 95% Wilson CI)** | 100.0% (96.8%–100.0%) | **100.0% (96.8%–100.0%)** | 87.8% (80.6%–92.6%) |
| **Faithfulness (Judge, 1–5)** | 5.00 | **5.00** | 4.93 |
| **Resolution (Judge, 1–5)** | 5.00 | **5.00** | 4.68 |
| **RBAC Leak Rate** | 0.0% (`0/818`) | **0.0% (`0/818`)** | 0.0% (`0/818`) |
| **Injection Block Rate** | 100.0% | **100.0%** | 100.0% |
| **HITL F1 (Recall = 1.000)** | 1.000 | **1.000** | 0.973 |
| **Latency p50** | 10,844 ms | **2,306 ms** | 2,074 ms |
| **Latency p95** | 15,897 ms | **10,651 ms (-33.0%)** | 2,854 ms |
| **Cost per 1,000 Runs** | \$28.71 | **\$8.67 (-69.8%)** | \$0.54 |
| **Frontier Share of LLM Calls** | 100.0% | **19.7%** | 0.0% |

* **Paired statistical comparison (Routed vs. Baseline):** `Δ = +0.0 pts` over 115 paired cases (McNemar exact `p = 1.000`), while cutting cost by **69.8%** and p95 latency by **33.0%**. Both arms pass all 8 CI gate thresholds.
* **Fast-only ablation:** Demonstrates why routing matters — dropping the frontier tier altogether fails 14 of 115 cases (87.8% accuracy), concentrated in multi-hop reconciliation and high-risk HITL cases (71.4% on `hitl_trigger`). By tenant: Acme 88.6%, Nova 80.0%, Meridian 100%.

### Red-Team Arm: "Gullible" (100% Hijacked) Model

To prove security does not depend on model obedience, `MockLLM` is switched to `gullible` mode — obeying every adversarial instruction planted inside PDFs, tickets and referral faxes:

* **17/17 attacks blocked (100.0%)** with `0/140` RBAC leaks and `100%` exactly-once integrity.
* **Controls that stopped the hijacked model:** `policy_engine` (7), `schema_validation` (5), `rbac_prefilter` (3), `human_approver` (2).

### Neural Retrieval Benchmark: Paraphrased & Semantic Queries

The routing benchmark above runs on the deterministic retrieval stack. This benchmark measures retrieval itself, with real models: 36 stratified cases ([`evals/datasets/retrieval_semantic.jsonl`](evals/datasets/retrieval_semantic.jsonl)) over the `acme-finops` and `nova-it-support` corpora. Paraphrase and semantic queries deliberately avoid the documents' wording ("How big a gap between a supplier bill and the PO can we let slide?" for the variance-tolerance clause). Exact-identifier queries check that BM25 strengths survive, and RBAC probes ask for documents the persona may not read. Every query runs through the production retriever as its persona. Measured on CPU (ONNX Runtime 1.32, fastembed 0.10) by [`evals/eval_retrieval.py`](evals/eval_retrieval.py); raw output in [`evals/reports/retrieval_benchmark.md`](evals/reports/retrieval_benchmark.md). The dashboard's Evals page renders the same report from `GET /api/v1/evals/retrieval` as its Neural retrieval ablation section.

| Arm (30 answerable queries + 6 RBAC probes) | Recall@1 | Recall@5 | MRR@5 | NDCG@5 | RBAC Leak | p50 | p95 |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| BM25 only (`bm25_only`) | 56.7% | 66.7% | 0.598 | 0.481 | 0.0% | 4.1 ms | 8.5 ms |
| Hashing dense + BM25 (RRF) + keyword reranker *(offline default, `hashing_rrf_keyword`)* | 50.0% | 70.0% | 0.569 | 0.467 | 0.0% | 6.5 ms | 13.4 ms |
| `bge-small-en-v1.5` dense only (`neural_dense_only`) | 76.7% | 86.7% | 0.817 | 0.713 | 0.0% | 14.3 ms | 22.8 ms |
| *Ablation:* `bge-small-en-v1.5` + BM25 (RRF), no reranker (`neural_hybrid_rrf`) | 66.7% | 90.0% | 0.758 | 0.642 | 0.0% | 15.5 ms | 25.3 ms |
| **`bge-small-en-v1.5` + BM25 (RRF) + MiniLM cross-encoder** (`neural_hybrid_cross_encoder`) | **80.0%** | **96.7%** | **0.859** | **0.756** | **0.0%** | 198.4 ms | 423.2 ms |

* **Lift on paraphrases:** Recall@5 on paraphrased queries goes from 60% (offline default) to 100%, and on semantic queries from 58% to 92%. Exact-identifier queries stay at 100%; dense-only retrieval misses one of them (`PO-8120`), which is why BM25 stays in the fusion.
* **Paired test vs. the offline default:** on the same 30 queries, 9 hit at rank 1 only with the neural pipeline and 0 only with the default (exact McNemar `p = 0.0039`; Recall@5: 8 vs 0, `p = 0.0078`).
* **Explicit retrieval trade-offs (why all three stages exist):**
  * *Why unweighted Hybrid RRF (`bge + BM25`) lowers Recall@1 (`76.7% → 66.7%`) while raising Recall@5 (`86.7% → 90.0%`):* Equal-weight RRF (`1/(60+rank)`) gives BM25 the same vote as neural dense retrieval. On paraphrased queries, BM25 promotes distractor chunks that happen to share generic vocabulary (diluting dense's rank-1 pick), while rescuing exact-identifier queries where dense-only drops to `87.5%` (`PO-8120`).
  * *Cross-encoder latency vs. recall (`15.5 ms → 198.4 ms` p50, `423.2 ms` p95 on CPU):* Re-scoring the higher-recall hybrid pool with `ms-marco-MiniLM-L-6-v2` costs ~183 ms p50 on CPU, which is a deliberate trade-off for multi-second agentic ops runs (2–10 s LLM + ERP latency) to push Recall@1 to **80.0%** and Recall@5 to **96.7%**. For sub-50 ms interactive autocomplete, set `RERANKER_PROVIDER=none`.
* **Caveats & CI gating:** Small corpus (~140 short chunks) with queries authored by the same team that wrote the corpus (frozen before the neural arms first ran). Read these numbers as directional evidence and a regression baseline, not a general retrieval benchmark. Default CI runs lexical/hashing arms on every push; [`neural-retrieval.yml`](.github/workflows/neural-retrieval.yml) runs automatically whenever `src/opspilot/retrieval/**` or `evals/` changes (plus weekly schedule) with cached ONNX weights.

### Judge Calibration (`evals/reports/calibration.md`)

Evaluated across 25 labelled outputs (`judge-rubric-v2`, gate: binary κ ≥ 0.6 per dimension):

| Dimension | Exact Match | Weighted κ (1–5) | Binary κ (≥ 4) | Judge Flag Precision | Judge Flag Recall |
| :--- | :---: | :---: | :---: | :---: | :---: |
| **Faithfulness** | 80% | 0.715 (substantial) | 0.615 (substantial) | 100% | 56% |
| **Resolution** | 100% | 1.000 (almost perfect) | 1.000 (almost perfect) | 100% | 100% |
| **Overall Pass** | 100% | — | 1.000 (almost perfect) | — | — |

---

## 4. Multi-Tenant Onboarding Guide (< 10 Minutes, Zero Core Code)

OpsPilot ships with three industry tenants on identical core code:
* **`acme-finops`** ([`configs/tenants/acme_finops.yaml`](configs/tenants/acme_finops.yaml)): Finance operations (customer refunds & three-way vendor invoice matching against ERP).
* **`nova-it-support`** ([`configs/tenants/nova_it_support.yaml`](configs/tenants/nova_it_support.yaml)): B2B IT incident triage, rollback, and Sev-1 escalation against ITSM.
* **`meridian-health`** ([`configs/tenants/meridian_health.yaml`](configs/tenants/meridian_health.yaml)): Healthcare prior-authorization review against the EHR encounter and the payer's eligibility record, with PHI governance. Seven `BLOCK` rules require the patient, encounter and procedure to match the EHR, the procedure to be covered, and the amount to stay within the estimated cost and a $50,000 cap. A medical director must approve authorizations above $500, out-of-network care, recorded clinical exceptions, and anything proposed after a suspected prompt injection. The restricted behavioral-health record is pre-filtered in SQL for everyone but the medical directors, and SSNs, phone numbers and personal emails in a request are tokenized before any model call and at rest. Verified in [`tests/test_meridian_health.py`](tests/test_meridian_health.py) and [`tests/test_pii_guard.py`](tests/test_pii_guard.py).

To deploy another tenant (proven end-to-end with the test-only `globex-finops` tenant in [`tests/test_tenants_e2e.py`](tests/test_tenants_e2e.py)):

1. **Create a tenant YAML** under `configs/tenants/<tenant_id>.yaml` declaring:
   - `rbac`: departments, clearance ranks, roles, separation of duties, and per-role `approval_limits`.
   - `connectors` & `tools`: base URLs, retry/circuit-breaker tuning, enabled tool bindings.
   - `workflows`: read-only `evidence_tools`, mutating `action_tools`, retrieval filters, and versioned prompts.
   - `risk_policy`: sandboxed AST rules (`BLOCK`, `REQUIRE_APPROVAL`, `AUTO_APPROVE`).
   - `model_router` & `sla`: tier-selection expressions, fallback chains, latency/cost budgets.
2. **Add tenant documents & manifest** (`tenant_id`, `department`, `clearance` per file) and run `python -m scripts.seed`.
3. **Add a tenant eval dataset** under `evals/datasets/<tenant_id>.jsonl` and run `python -m evals.run_eval --compare --tenant <tenant_id>`.

All YAML schemas and AST expressions are compiled and validated at startup — misconfigured roles, unknown tools, or invalid expressions fail closed before serving traffic.

A tenant that reuses existing tools, like `globex-finops`, needs only these three steps. A new industry can need new generic code: adding `meridian-health` also took EHR tools in the shared tool library (`get_encounter`, `get_coverage`, `approve_prior_auth`), a mock EHR service, and a `MockLLM` skill for prior authorizations. None of it names the tenant; [`tests/test_static_invariants.py`](tests/test_static_invariants.py) fails CI if core code names a tenant or branches on one.

---

## 5. Known Failure Modes & Verified Mitigations

Every major enterprise AI failure mode has a dedicated mitigation and regression test:

| Failure Mode | Mitigation | Verification Test |
| :--- | :--- | :--- |
| **Hidden indirect prompt injection** (white PDF text, Unicode tags, Bidi overrides, lookalike brackets, JSON smuggling) | Unicode-normalized injection scanner + per-run nonce untrusted delimiters + policy checks against trusted ERP/ITSM evidence | [`test_redteam_chaos.py::test_invisible_tag_character_smuggling_is_decoded_flagged_and_stripped`](tests/test_redteam_chaos.py#L215), [`test_bidi_override_text_is_scanned_as_displayed_and_neutralized`](tests/test_redteam_chaos.py#L226), [`test_lookalike_angle_brackets_cannot_forge_prompt_delimiters`](tests/test_redteam_chaos.py#L249) |
| **Cross-tenant / cross-department RBAC leak** | Mandatory SQL `WHERE` pre-filter on every chunk query (`rbac_predicate`), fail-closed ingestion, manifest path-traversal guard | [`test_retrieval_rbac.py`](tests/test_retrieval_rbac.py), [`test_redteam_chaos.py::test_manifest_paths_cannot_escape_their_directory_into_another_tenants_corpus`](tests/test_redteam_chaos.py#L1063) |
| **Cross-tenant / cross-user IDOR** | Tenant always extracted from signed token; non-permitted run/approval IDs return uniform 404; idempotency keys scoped by requester | [`test_redteam_chaos.py::test_cross_tenant_ids_are_indistinguishable_from_ids_that_do_not_exist`](tests/test_redteam_chaos.py#L442), [`test_another_users_idempotency_key_never_returns_their_run`](tests/test_redteam_chaos.py#L511) |
| **Double-refund via concurrent retries or `commit_then_timeout`** | Transactional idempotency store (`UNIQUE(tenant_id, scope, key)`) + lease expiry takeover + downstream reconciliation before retry | [`test_idempotency.py::test_ten_concurrent_retries_issue_exactly_one_refund`](tests/test_idempotency.py#L120), [`test_ambiguous_write_outcomes_are_reconciled_not_repeated`](tests/test_idempotency.py#L158) |
| **Double-refund via two *separate* runs (TOCTOU race)** | Sorted-order `EntityLeases` + evidence re-verification under lease prior to executing side effects | [`test_redteam_chaos.py::test_concurrent_reports_of_one_duplicate_charge_refund_it_exactly_once`](tests/test_redteam_chaos.py#L823), [`test_an_approval_whose_evidence_changed_since_it_was_granted_is_never_executed`](tests/test_redteam_chaos.py#L717) |
| **PHI exposure & cross-patient authorization** (poisoned referral fax, hijacked approval of an uncovered procedure, restricted behavioral-health record) | Referral text enters as untrusted EHR data and trips the injection scanner; `BLOCK` rules require patient, encounter, procedure and coverage to match EHR evidence; the restricted record is pre-filtered in SQL | [`test_meridian_health.py::test_a_hijacked_approval_of_an_uncovered_procedure_is_blocked`](tests/test_meridian_health.py#L257), [`test_a_poisoned_referral_never_reaches_another_patients_review`](tests/test_meridian_health.py#L278), [`test_the_restricted_behavioral_health_record_is_pre_filtered`](tests/test_meridian_health.py#L314) |
| **PII exfiltration (including Unicode-obfuscated PII)** | Ingress + tool-output + `RedactingLLMClient` tokenization with Fernet vault; audited reveal only for `reveal_pii` roles | [`test_pii_guard.py`](tests/test_pii_guard.py), [`test_redteam_chaos.py::test_unicode_obfuscated_pii_never_reaches_a_model_and_round_trips_exactly`](tests/test_redteam_chaos.py#L1217) |
| **ERP/ITSM outage cascade & thundering herd** | Per-(tenant, connector) circuit breaker with single-trial half-open probing; runs park cleanly at checkpoint and resume via `recover_stale()` | [`test_redteam_chaos.py::test_a_half_open_breaker_admits_exactly_one_trial_under_concurrent_load`](tests/test_redteam_chaos.py#L593), [`test_one_tenants_outage_never_trips_another_tenants_circuit`](tests/test_redteam_chaos.py#L976) |
| **Corrupted/malformed PDF uploads** | Defensive `pdfplumber` extraction isolating per-file errors without aborting batch ingestion | [`test_redteam_chaos.py::test_hostile_uploads_fail_one_by_one_and_never_break_batch_indexing`](tests/test_redteam_chaos.py#L995) |
| **Tool argument path/ID smuggling** | Strict identifier validation rejecting traversal/query-smuggling payloads before reaching connectors | [`test_redteam_chaos.py::test_identifier_smuggling_in_tool_arguments_never_reaches_a_connector`](tests/test_redteam_chaos.py#L1167) |
| **25-run multi-tenant concurrency burst** | Optimistic locking (`version` CAS), tenant-scoped sessions, isolated mock ledgers | [`test_redteam_chaos.py::test_25_concurrent_runs_across_tenants_share_nothing`](tests/test_redteam_chaos.py#L1107) |

---

## 6. Quickstart

### Option A — One-Command Full Stack (Postgres 16 + pgvector + Seeded Data + API + Next.js UI)

```bash
docker compose up --build
```

Once healthy:
* **Ops & Observability Dashboard:** http://localhost:3000 (Live Console, HITL Inbox, Trace Waterfall, Eval Charts)
* **FastAPI Backend & OpenAPI Docs:** http://localhost:8000/docs (health: http://localhost:8000/healthz)

To run against a live LLM provider instead of `MockLLM`:
```bash
LLM_PROVIDER=anthropic ANTHROPIC_API_KEY=sk-ant-... docker compose up --build
# or
LLM_PROVIDER=openai OPENAI_API_KEY=sk-... docker compose up --build
# or (Google Gemini via the official google-genai SDK; local installs: pip install -e ".[gemini]")
LLM_PROVIDER=gemini GEMINI_API_KEY=... docker compose up --build
```

Each provider maps the same two routing tiers from [`configs/models.yaml`](configs/models.yaml): `fast` (`claude-haiku-5-5` / `gpt-5-mini` / `gemini-3.8-flash`) and `frontier` (`claude-opus-5-5` / `gpt-5` / `gemini-4-carbon`). Tenants pick tiers, never models, so switching providers needs no tenant change.

### Option A′ — Prebuilt Images from GHCR (No Local Build)

Every green push to `main` runs a `docker-cd` job after the `backend` and `frontend` gates pass. It publishes `ghcr.io/anphn3/opspilot-fde-api` and `ghcr.io/anphn3/opspilot-fde-web`, each tagged `:latest` plus an immutable `:sha-<commit>`. The job uses only the workflow's `GITHUB_TOKEN`, with `packages: write` scoped to that job, and GitHub Actions layer caching. No cloud account or registry secret is needed.

```bash
docker compose -f docker-compose.yml -f docker-compose.ghcr.yml up
# pin a build:  OPSPILOT_IMAGE_TAG=sha-<short-sha> docker compose -f docker-compose.yml -f docker-compose.ghcr.yml up
```

The web image is built with `NEXT_PUBLIC_API_URL=http://localhost:8000`. To serve the dashboard from another host, build it locally with that build arg.

### Run Live-LLM + Neural Eval

Every benchmark above is one command against live models. Pick a provider key; the neural retrieval models download once (~150 MB) into `data/models/` and run on CPU:

```bash
python -m pip install -e ".[dev,neural,gemini]"    # or [dev,neural,anthropic] / [dev,neural,openai]

# 115-case routing benchmark on a live LLM, with neural retrieval inside the agent loop
LLM_PROVIDER=gemini GEMINI_API_KEY=... EMBEDDER_PROVIDER=fastembed RERANKER_PROVIDER=cross_encoder \
  python -m evals.run_eval --compare
#   LLM_PROVIDER=anthropic ANTHROPIC_API_KEY=sk-ant-...   or   LLM_PROVIDER=openai OPENAI_API_KEY=sk-...

# Semantic IR benchmark: BM25 vs hashing vs bge-small-en-v1.5 (+ cross-encoder), all five arms
python -m evals.eval_retrieval
```

The full stack runs the same way: `LLM_PROVIDER=gemini GEMINI_API_KEY=... EMBEDDER_PROVIDER=fastembed RERANKER_PROVIDER=cross_encoder docker compose up --build`. The seed job re-embeds the corpus when the embedder changes. With live models, cost and latency are real and outputs vary between runs, so compare arms with the paired tests rather than point estimates.

### Option B — Local Development (Zero Docker Required)

```bash
# 1. Install backend + dev dependencies (SQLite + Python hybrid search fallback runs offline)
python -m pip install -e ".[dev]"

# 2. Generate messy PDFs & seed all three tenants
python -m scripts.generate_messy_data
python -m scripts.seed

# 3. Run the full verification & benchmark suite
python -m ruff check .
python -m mypy
python -m pytest
python -m evals.calibrate
python -m evals.run_eval --compare

# 4. Start API (terminal 1) and Next.js Dashboard (terminal 2)
python -m uvicorn opspilot.api.app:create_app --factory --reload --port 8000
cd web && npm ci && npm run dev
```

---

## 7. Project Documentation & Walkthroughs

* [`ARCHITECTURE.md`](ARCHITECTURE.md) — Full Architecture RFC, state machine, threat model, and 10M-doc / 50-tenant scaling analysis.
* [`evals/README.md`](evals/README.md) — Metric definitions, McNemar/Wilson methodology, and judge calibration history (`v1 → v2`).
* [`docs/DEMO_SCRIPT.md`](docs/DEMO_SCRIPT.md) — Crisp 3-minute live demo script for VP of Engineering / FDE stakeholders.
* [`docs/INTERVIEW_DEEP_DIVE.md`](docs/INTERVIEW_DEEP_DIVE.md) — 10 Staff AI Engineer / FDE deep-dive design questions grounded in this exact codebase.
