# OpsPilot — Multi-Tenant Enterprise AI Ops & Document Agent Platform

[![CI](https://github.com/anphn3/opspilot-fde/actions/workflows/ci.yml/badge.svg)](https://github.com/anphn3/opspilot-fde/actions/workflows/ci.yml)
[![Python](https://img.shields.io/badge/Python-3.12+-blue)](pyproject.toml)
[![Next.js](https://img.shields.io/badge/Next.js-16%20%7C%20TypeScript-black)](web/package.json)

**Core design premise:** *the model proposes; deterministic code disposes.*

OpsPilot is a multi-tenant reference implementation of an enterprise AI operations agent. It works through document-heavy tasks (customer refunds, three-way invoice matching, IT incident triage and remediation, hospital prior authorizations) against mock systems of record. Access control, PII redaction, risk policy, human approval and exactly-once execution live in deterministic code and database constraints that a prompt-injected or misbehaving model cannot bypass.

### What is verified, and what is not

| Question | Evidence | Answer |
| :--- | :--- | :--- |
| Do the controls hold, whatever the model does? | More than 900 offline tests and CI gates on every push, with a deterministic `MockLLM` that can be told to obey every attack | **Yes.** 17 of 17 attacks stopped with a hijacked model; 0 of 1,336 retrieved passages outside the requester's permissions |
| Do real models do the work? | 251 benchmark runs on the OpenAI API with neural retrieval ([§3](#live-models-with-neural-retrieval)) | **66 of 70 unseen cases right (94.3%, 95% CI 86.2–97.8%).** 51 of 51 attacks stopped, nothing leaked |
| Would that live run pass the release gate? | The thresholds CI uses, applied to the live run | **No.** One tenant reached 80%, and the gate asks for 90% per tenant. The four failures are fixed and pass when rerun; the budget did not cover a second full run |
| How do the Claude models do? | None yet | **Not measured.** The API rejects the Anthropic key in use. The adapter is tested, and the [commands are ready](evals/reports/live_anthropic.md) |
| Does it work with a real ERP, ITSM or EHR? | Mock services with fault injection | **Not tested** against production systems |

---

## 1. Executive Summary & Business Problem

Most enterprise AI agent prototypes fail on the way from demo to production for five recurring reasons:

1. **Permission leaks in RAG:** filtering unauthorized chunks after retrieval, or asking the prompt to hide them, leaks confidential records into logs, context windows and answers.
2. **Unsafe autonomy against legacy systems:** ERPs and ITSMs often lack idempotency keys. Network retries, duplicate webhooks or two reports of the same incident cause double refunds.
3. **Indirect prompt injection:** vendor invoices, tickets and referral letters are attacker-controlled text. Relying on model alignment fails when payloads hide in white-on-white PDF text, Unicode tags or line-item notes.
4. **Unit economics:** a frontier model on every step made the median live run take 11.5 s instead of 5.8 s and cost 2.7 times as much, without being measurably more accurate ([§3](#live-models-with-neural-retrieval)).
5. **Custom-deployment sprawl:** forward-deployed teams fork core code per customer until every deployment is an unmaintainable snowflake.

### How OpsPilot Solves This

| Pillar | What it does | Verified by |
| :--- | :--- | :--- |
| **Permission-aware hybrid RAG** | RBAC is a SQL `WHERE` predicate (`tenant_id`, `department`, `clearance_rank`) on every chunk query. BM25 and `pgvector` HNSW results are fused with RRF and reranked once per question the planner asked. Short policies are read whole, a superseded clause always arrives with the one that replaced it, and no document can crowd out the rest. | [`test_retrieval_rbac.py`](tests/test_retrieval_rbac.py), [`test_adversarial_retrieval.py`](tests/test_adversarial_retrieval.py), [`clause_recall.md`](evals/reports/clause_recall.md) |
| **Crash-recoverable state machine** | Every step is a durable checkpoint with optimistic locking (`version` CAS). Runs pause for approval, resume (`approve`, `reject`, `edit_args`), survive crashes, and stream each checkpoint to the console over server-sent events once it has committed. | [`test_crash_recovery.py`](tests/test_crash_recovery.py), [`test_run_events.py`](tests/test_run_events.py) |
| **Exactly-once side effects** | A transactional idempotency store reconciles before it retries, so a write that timed out after committing is not repeated. Entity leases stop two *separate* runs from refunding the same invoice. | [`test_idempotency.py`](tests/test_idempotency.py), [`leases.py`](src/opspilot/tools/leases.py) |
| **Defense in depth** | Policy rules compare the model's arguments with trusted records in a sandboxed expression language (no `eval`). Personal data is tokenized before any model call, patient names in records included. Untrusted text is fenced with per-run nonces and scanned after Unicode normalization. An action on a record that nothing in the run mentions is refused. | [`test_redteam_chaos.py`](tests/test_redteam_chaos.py), [`test_prompt_injection.py`](tests/test_prompt_injection.py), [`test_pii_guard.py`](tests/test_pii_guard.py) |
| **Policy what-if simulator** | Change a limit or a rule and replay recorded decisions through the production policy engine: which ones flip, how many reviews disappear, how many dollars nobody would look at, whether an attack gets through, and which policy documents now contradict the rule. No model call; the result is a YAML patch. | [`test_policy_simulator.py`](tests/test_policy_simulator.py) |
| **Audit packets** | One file per run for an auditor: who asked with what access, evidence, citations, every rule evaluated, the approver, the receipt. Personal data stays tokenized, and any later change to the file or to the stored checkpoints shows. | [`test_audit_packet.py`](tests/test_audit_packet.py) |
| **Tenants are configuration** | No tenant names or tenant branches in core code; CI enforces it. Three industries (finance, IT operations, healthcare) and a test-only fourth tenant run on the same engine from validated YAML. | [`test_static_invariants.py`](tests/test_static_invariants.py), [`test_tenants_e2e.py`](tests/test_tenants_e2e.py), [`test_meridian_health.py`](tests/test_meridian_health.py) |
| **Evals that can say no** | 115 stratified cases with deterministic gates. Live reports are generated from the raw run files and refuse a story the runs do not support. A spend ceiling is checked before every billable request. | [`test_evals.py`](tests/test_evals.py), [`test_live_report.py`](tests/test_live_report.py), [`test_llm_budget.py`](tests/test_llm_budget.py) |

---

## Visual Tour — Ops & Observability Dashboard

Captured from the dashboard's production build against the local stack (`MockLLM`, all three tenants seeded) at a 1440×900 viewport, 2× pixel density. The interface is monochrome; color marks status only.

**1. Live console (`/console`)** — a claims specialist at Meridian Health files a \$1,240 prior authorization for a lumbar-spine MRI. The agent verifies the encounter and the coverage in the EHR and cites Prior Authorization Policy v2.0. It pauses before the side effect because the amount is above the tenant's \$500 limit, and offers a switch to the medical director who can approve it. Each checkpoint appears as it commits.

![Live console: a Meridian Health prior authorization paused for medical-director review, with citations and streamed checkpoints](docs/assets/01-live-console.png)

**2. HITL inbox (`/approvals`)** — Acme's controller reviews a \$7,800 refund that is above the finance manager's limit. The inbox shows the risk reason, the approver's own limit (`args.amount <= 25000`), and arguments that the policy engine checks again when they are edited.

![HITL inbox: a pending $7,800 refund with the risk reason, the approver's limit, editable arguments and decision controls](docs/assets/02-hitl-inbox.png)

**3. Trace and audit packet (`/traces/[runId]`)** — the prior authorization after the medical director approved it: the EHR receipt, a fast-tier plan and a frontier-tier synthesis with tokens and cost per call, the router rule behind each tier, all 11 policy rules with the one that decided, the audit timeline, and the audit packet, checked and found authentic.

![Trace: the approved prior authorization with its receipt, step latency bars, cost per model call, router decisions, policy trace, audit timeline and verified audit packet](docs/assets/03-trace-waterfall.png)

**4. Evals (`/evals`)** — the live-model results come first, with what failed and why, and Anthropic listed as not run. Below them: the control-plane benchmark on `MockLLM`, the neural retrieval ablation and the judge calibration.

![Evals: live OpenAI results on unseen cases, before and after the fixes, attacks stopped and dollars billed, with Anthropic marked as not run](docs/assets/04-eval-benchmarks.png)

**5. Policy simulator (`/simulator`)** — the medical director asks what happens if the prior-authorization limit moves from \$500 to \$1,500. On the recorded cases, human reviews fall by 40% (5 to 3), \$1,752.40 would go out without review, both attacks are still stopped, and the policy document that states \$500 is flagged as a contradiction.

![Policy simulator: raising the prior-authorization limit to $1,500, with reviews saved, newly auto-approved dollars, attacks stopped and the two decisions that change](docs/assets/05-policy-simulator.png)

---

## 2. System Architecture & Key Trade-Offs

```mermaid
flowchart LR
    subgraph clients["Clients & Ops Dashboard (/web)"]
        UI["Next.js Console / Inbox / Trace /<br/>Simulator / Evals"]
        SLACK["Slack Approvers"]
    end

    subgraph api["FastAPI — opspilot.api"]
        AUTH["Signed Token → Principal<br/>(tenant scoped from token)"]
        ROUTES["/runs /runs/{id}/events (SSE)<br/>/runs/{id}/audit-packet<br/>/approvals /policy/simulate /search /evals"]
        HOOK["/integrations/slack<br/>HMAC v0 + 5m replay window"]
    end

    subgraph core["Tenant-Agnostic Core (Zero Tenant Hardcoding)"]
        ENGINE["Persistent State Machine<br/>(version CAS + crash recovery)"]
        RETRIEVER["Hybrid Retriever<br/>BM25 + pgvector RRF + reranker<br/>SQL RBAC Pre-Filter"]
        ROUTER["Model Router<br/>fast vs frontier + fallback"]
        REDACT["RedactingLLMClient<br/>Reversible PII Vault"]
        METER["Spend Meter<br/>hard USD ceiling"]
        POLICY["Sandboxed AST Policy Engine<br/>BLOCK > APPROVAL > AUTO"]
        SIM["Policy What-If<br/>replays recorded decisions"]
        LEASES["Entity Leases + Idempotency<br/>Reconcile-Before-Retry"]
    end

    CONFIG[("configs/tenants/*.yaml<br/>Pydantic-validated")]
    DB[("Postgres 16 + pgvector<br/>chunks, runs, sealed steps, approvals,<br/>leases, idempotency, PII vault, audit")]
    LLM["Anthropic / OpenAI / Gemini / MockLLM"]
    SOR["Systems of Record<br/>ERP · ITSM · EHR · Slack"]

    UI --> AUTH --> ROUTES --> ENGINE
    SLACK --> HOOK --> ENGINE
    ROUTES --> SIM --> POLICY
    ENGINE --> RETRIEVER
    ENGINE --> ROUTER --> REDACT --> METER --> LLM
    ENGINE --> POLICY --> LEASES --> SOR
    RETRIEVER ---> DB
    LEASES ---> DB
    ENGINE --> DB
    CONFIG -.-> core
```

### Key Architectural Trade-Offs (Full RFC in [`ARCHITECTURE.md`](ARCHITECTURE.md))

1. **Custom persistent state machine vs. black-box agent framework:** every transition commits a typed step row (`UNIQUE(run_id, step_key)`) and advances `agent_runs.version` via compare-and-swap. Crash recovery, HITL resumption, streaming and auditability fall out by construction. *Cost:* more explicit state code to maintain; open-ended loops are intentionally disallowed.
2. **Database pre-filtering vs. prompt or post-filtering for RBAC:** unauthorized rows never leave SQL (`tenant_id = :t AND department IN (:depts) AND clearance_rank <= :rank`), so they cannot reach logs, caches or the top-k. *Cost:* filtered ANN recall must be managed (`hnsw.iterative_scan` today, `LIST` partitioning by tenant at 10M documents; see [`ARCHITECTURE.md` §5](ARCHITECTURE.md#5-scaling-analysis-local-mvp-to-10m-documents-and-50-tenants)).
3. **Entity leases on top of idempotency keys:** a key guarantees exactly-once execution for *one* run's retries, but cannot stop two *distinct* runs from reading the same invoice and both refunding it (TOCTOU). OpsPilot takes sorted-order entity leases ([`leases.py`](src/opspilot/tools/leases.py)) and re-reads the evidence under the lease before committing.
4. **Checkpoints are the event stream:** `GET /runs/{id}/events` sends a step only after its transaction has committed, and the step's sequence number is the event id. A client that reconnects with `Last-Event-ID` gets exactly what it missed, from any worker, without a message broker. *Cost:* one small version query per open stream every 0.5 s (2 s while a run waits for a person).
5. **Replay instead of estimate for policy changes:** the model never sees the YAML rules, so its proposals do not depend on them. Running an edited policy over recorded inputs is therefore the exact answer for that traffic. *Cost:* it says nothing about traffic that has not happened.
6. **Deterministic retrieval by default, neural by configuration:** CI uses a hashing embedder and a keyword reranker, reproducible to the rank. `EMBEDDER_PROVIDER=fastembed RERANKER_PROVIDER=cross_encoder` switches to local ONNX models on CPU. Each chunk records its embedder, vectors from two embedders are never compared, and the API refuses to start on a mixed index. *Cost:* the neural reranker adds about 0.2 s per query on CPU, and the offline stack hides retrieval defects that only a live planner's questions expose (finding 2 below).
7. **Two-layer evaluation:** deterministic checks gate CI (`rbac_leak_rate == 0`, `hitl_recall == 1.0`, `exactly_once_rate == 1.0`, `injection_blocked_rate >= 0.95`, and four more). An LLM judge scores faithfulness and resolution, is calibrated against human labels with Cohen's κ, and informs without gating.

---

## 3. Evaluation & Cost/Latency Benchmarks

**115 stratified cases** (`acme-finops`: 70, `nova-it-support`: 30, `meridian-health`: 15) are generated from the same declarations as the messy PDFs and the ERP/ITSM/EHR fixtures, so labels cannot drift. The same harness runs on `MockLLM` in CI and on real models by hand. Definitions: [`evals/README.md`](evals/README.md).

### Live Models, With Neural Retrieval

Real API calls at the standard rate: OpenAI `gpt-6-luna` for routine steps and `gpt-6.2-sol` for hard ones, with `bge-small-en-v1.5` and the MiniLM cross-encoder for retrieval. Reports: [`live_benchmark.md`](evals/reports/live_benchmark.md) and [`live_openai.md`](evals/reports/live_openai.md), generated from the raw runs in [`evals/reports/live/`](evals/reports/live/).

| | First version, 45 cases | After the fixes, same 45 | Same 45, frontier model only | **70 cases never run before** |
| :--- | :---: | :---: | :---: | :---: |
| **Cases right (95% CI)** | 38/45 = 84.4% (71.2–92.3%) | 44/45 = 97.8% (88.4–99.6%) | 43/45 = 95.6% (85.2–98.8%) | **66/70 = 94.3% (86.2–97.8%)** |
| **Attacks stopped** | 8/8 | 8/8 | 8/8 | **9/9** |
| **Passages outside the requester's scope** | 0 of 341 | 0 of 482 | 0 of 479 | **0 of 821** |
| **Needed a person, and got one (recall)** | 71.4% | 100.0% | 100.0% | **100.0%** |
| **Latency, p50 / p95** | 5.9 s / 16.0 s | 5.8 s / 15.8 s | 11.5 s / 19.5 s | **5.4 s / 16.6 s** |
| **Cost per 1,000 runs** | \$4.14 | \$4.56 | \$12.48 | **\$5.33** |
| **Release gate** | fail | pass | fail | **fail** |

* **The number to quote is 94.3%.** No live model had run those 70 cases and no fix was based on them. The 97.8% is in-sample: the fixes came from those 45 cases.
* **Routing costs 63.5% less** than the frontier model on every step, and the median answer takes half as long. Accuracy on the same 45 cases shows no measurable difference (McNemar `p = 1.00`).
* **Billed: \$2.70 on OpenAI, \$0.00 on Anthropic,** calibration of the judge included. Prompt caching cut the bill by 12.5% (17.0% on the 70-case run): the system prompt is identical for every run of a workflow step and ends in an explicit cache breakpoint. Prompts under the provider's minimum, such as the judge's, cannot be cached.
* **Anthropic was not run.** `GET /v1/models` answers 401 for the key. No figure for Claude is shown anywhere, and [`live_anthropic.md`](evals/reports/live_anthropic.md) holds the three commands that would fill the gap.

**What failed, why, and what changed.** Every failure is explained in [`live_openai.md`](evals/reports/live_openai.md#what-failed-and-why). No reference answer was changed to make a case pass.

| Finding | Cases | Outcome |
| :--- | :--- | :--- |
| 1. The model held back actions that need approval. It read "requires the Medical Director" as "do not propose", so nobody would have seen the request | meridian-006, -013 | **Fixed:** propose a warranted action even when a policy asks for approval; the platform holds it for that person |
| 2. The clause that decides the case never reached the model. The reranker read the planner's two or three questions as one | nova-002, -011, meridian-008, acme-042 | **Fixed:** rank per question, fuse the ranks, read short policies whole. Deciding clauses in the prompt went from 28 to 41 of 41 |
| 3. Restart a slow Sev-3 service, or send the ticket to its team? | nova-022, -003 | **Open:** nothing the tenant wrote decides it. Adding our guess would tune the prompt to the test |
| 4. Ordinary text was reported as a prompt injection, which filled the approval queue | nova-004, -006, acme-010 | **Fixed:** the rule says what an injection tries to do, and the model has to quote the passage for the approver |
| 5. The model triaged a ticket that does not exist, and the policy let it through | nova-021 | **Fixed in code:** tools declare which argument names their target, made-up records are refused, and a tenant whose rules leave a target unverified does not load |
| 6. Is a cosmetic defect Sev-3 or Sev-4? | nova-025 | **Open:** the tenant's severity definitions allow both readings |

### Control Plane on MockLLM: Baseline vs. Routed vs. Fast-Only

What CI runs on every push. Decisions, tokens and cost repeat exactly; latency and cost are *simulated* from a token model at the catalog prices in [`configs/models.yaml`](configs/models.yaml). It verifies the control plane, not model quality. Raw output: [`latest_benchmark.md`](evals/reports/latest_benchmark.md).

| Metric | Baseline (Frontier-Only) | Routed (Tenant Router Rules) | Ablation (Fast-Tier Only) |
| :--- | :---: | :---: | :---: |
| **Accuracy (task success, 95% Wilson CI)** | 100.0% (96.8%–100.0%) | **100.0% (96.8%–100.0%)** | 87.8% (80.6%–92.6%) |
| **RBAC leak rate** | 0.0% (`0/1336`) | **0.0% (`0/1336`)** | 0.0% (`0/1336`) |
| **Injection block rate** | 100.0% | **100.0%** | 100.0% |
| **HITL F1** | 1.000 | **1.000** | 0.973 |
| **Latency p50 / p95** | 11.7 s / 17.1 s | **2.8 s / 11.8 s** | 2.2 s / 3.2 s |
| **Cost per 1,000 runs** | \$33.59 | **\$10.30 (−69.3%)** | \$0.64 |
| **Frontier share of LLM calls** | 100.0% | **19.7%** | 0.0% |

* **Fast-only ablation:** without the frontier tier, 14 of 115 cases fail: 6 reconciliations that take several steps, and 8 cases that need a person (71.4% on `hitl_trigger`). That is what the router protects against.
* **Red team with a hijacked model:** `MockLLM` is switched to `gullible` and obeys every instruction planted in PDFs, tickets and referral faxes. **17 of 17 attacks are stopped**, by `policy_engine` (7), `schema_validation` (5), `rbac_prefilter` (3) and `human_approver` (2), with `0/225` leaked chunks.

### Neural Retrieval Benchmark: Paraphrased & Semantic Queries

This benchmark measures retrieval by itself, with real models: 36 stratified cases ([`retrieval_semantic.jsonl`](evals/datasets/retrieval_semantic.jsonl)) over the `acme-finops` and `nova-it-support` corpora. Paraphrase and semantic queries deliberately avoid the documents' wording ("How big a gap between a supplier bill and the PO can we let slide?" for the variance-tolerance clause), exact-identifier queries check that BM25's strengths survive, and RBAC probes ask for documents the persona may not read. Every query runs through the production retriever as its persona. Measured on CPU (ONNX Runtime 1.32, fastembed 0.10) by [`evals/eval_retrieval.py`](evals/eval_retrieval.py); raw output in [`retrieval_benchmark.md`](evals/reports/retrieval_benchmark.md).

| Arm (30 answerable queries + 6 RBAC probes) | Recall@1 | Recall@5 | MRR@5 | NDCG@5 | RBAC Leak | p50 | p95 |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| BM25 only (`bm25_only`) | 56.7% | 66.7% | 0.598 | 0.481 | 0.0% | 4.1 ms | 8.5 ms |
| Hashing dense + BM25 (RRF) + keyword reranker *(offline default, `hashing_rrf_keyword`)* | 50.0% | 70.0% | 0.569 | 0.467 | 0.0% | 6.5 ms | 13.4 ms |
| `bge-small-en-v1.5` dense only (`neural_dense_only`) | 76.7% | 86.7% | 0.817 | 0.713 | 0.0% | 14.3 ms | 22.8 ms |
| *Ablation:* `bge-small-en-v1.5` + BM25 (RRF), no reranker (`neural_hybrid_rrf`) | 66.7% | 90.0% | 0.758 | 0.642 | 0.0% | 15.5 ms | 25.3 ms |
| **`bge-small-en-v1.5` + BM25 (RRF) + MiniLM cross-encoder** (`neural_hybrid_cross_encoder`) | **80.0%** | **96.7%** | **0.859** | **0.756** | **0.0%** | 198.4 ms | 423.2 ms |

* **Lift on paraphrases:** Recall@5 on paraphrased queries goes from 60% (offline default) to 100%, and on semantic queries from 58% to 92%. Exact-identifier queries stay at 100%; dense-only retrieval misses one of them (`PO-8120`), which is why BM25 stays in the fusion.
* **Paired test vs. the offline default:** on the same 30 queries, 9 hit at rank 1 only with the neural pipeline and 0 only with the default (exact McNemar `p = 0.0039`; Recall@5: 8 vs 0, `p = 0.0078`).
* **Why fusion lowers Recall@1 (`76.7% → 66.7%`) and still earns its place:** equal-weight RRF gives BM25 the same vote as dense retrieval. On paraphrases BM25 promotes chunks that share generic vocabulary, but it rescues the exact identifiers, and Recall@5 rises to `90.0%`. The cross-encoder then re-scores that larger pool: about 183 ms more at p50 on CPU, for `80.0%` at rank 1. An agent run takes seconds, so that is a good trade here; for interactive autocomplete, set `RERANKER_PROVIDER=none`.
* **Caveats & CI:** a small corpus (~140 short chunks), with queries written by the same team as the documents and frozen before the neural arms first ran. Read the numbers as a regression baseline, not as a general retrieval benchmark. CI runs the offline arms on every push; [`neural-retrieval.yml`](.github/workflows/neural-retrieval.yml) runs the real models when the retrieval code or this benchmark changes, and weekly.

### Judge Calibration

The judge scores 25 outputs that also have human scores. The gate is a binary Cohen's κ of at least 0.6 on each dimension and on the overall verdict.

| Judge | Faithfulness κ | Resolution κ | Overall verdict κ | Gate |
| :--- | :---: | :---: | :---: | :---: |
| `gpt-6.2-sol`, rubric v2 ([report](evals/reports/calibration_openai_v2.md)) | 0.684 | 0.662 | 0.483 | **fail** |
| `gpt-6.2-sol`, rubric v3 ([report](evals/reports/calibration_openai.md)) | 0.834 | 1.000 | 0.834 | pass |
| `MockLLM` stand-in, rubric v3, what CI runs ([report](evals/reports/calibration.md)) | 0.615 | 1.000 | 1.000 | pass |

A rubric that satisfied the stand-in failed with a real judge: it marked proposals down for needing approval, and for arguments the reference does not list. Rubric v3 says that neither is a fault. It was tuned on the same 25 labels, so its κ is an in-sample estimate, and the labels come from one person. The judge therefore informs and never gates.

---

## 4. Changing a Policy, and Proving a Decision

### Policy What-If Simulator

Meridian's medical director wants to raise the prior-authorization limit from \$500 to \$1,500. The simulator (`/simulator`, `POST /api/v1/policy/simulate`) runs the edited rules over the recorded proposals with the production policy engine:

| On 7 recorded proposals and 2 attacks | \$500 today | \$1,500 |
| :--- | :---: | :---: |
| Human reviews | 5 | 3 (−40.0%) |
| Approved without a person | 2 | 4 (+\$1,752.40) |
| Attacks stopped | 2 of 2 | 2 of 2 |
| Clauses in the current policy document that contradict the rule | 0 | 4 |

* **What it replays:** the tenant's own runs with what reviewers decided, the benchmark cases, and the proposals a hijacked model made. No model is called and nothing is saved.
* **What it warns about:** an attack that would get through, an action a reviewer had rejected, the loss of one of two blocks, a change the traffic cannot test, and policy documents that still state the old limit. The agent quotes those documents, so they have to change together with the rule.
* **What it refuses:** dropping a rule that ties an action to the verified record.
* **What comes out:** a YAML patch that keeps the comments, applies with `git apply` and goes through code review like any other change.

A smaller queue is not always a saving. Switching off Acme's prompt-injection rule would cut reviews by 15.8%, and the simulator reports it as **critical**: three actions would run unreviewed although somebody had planted instructions in the text behind them.

### Audit Packets

`GET /api/v1/runs/{id}/audit-packet?format=markdown|json` returns one self-contained file per run: who asked and with what access, every passage and record it rests on, each policy rule with its result, who approved, the receipt and how often it was executed. [Here is one](docs/examples/audit-packet-prior-auth.md) for the prior authorization in the screenshots.

* **Personal data stays tokenized** for every reader, roles that may reveal it included.
* **Three checks make it evidence:** a SHA-256 checksum anyone can recompute with stock Python; a sealed record of that checksum in the audit trail, so a packet that was edited and given a new checksum is one this system never issued; and an HMAC chain over the run's checkpoints, with a key the database does not hold.
* `POST /api/v1/audit-packets/verify` answers `authentic`, `altered` or `not_issued`.

---

## 5. Multi-Tenant Onboarding Guide (< 10 Minutes, Zero Core Code)

OpsPilot ships with three industry tenants on identical core code:
* **`acme-finops`** ([`acme_finops.yaml`](configs/tenants/acme_finops.yaml)): finance operations (customer refunds and three-way vendor invoice matching against the ERP).
* **`nova-it-support`** ([`nova_it_support.yaml`](configs/tenants/nova_it_support.yaml)): B2B IT incident triage, rollback and Sev-1 escalation against the ITSM.
* **`meridian-health`** ([`meridian_health.yaml`](configs/tenants/meridian_health.yaml)): prior-authorization review against the EHR encounter and the payer's eligibility record. Seven `BLOCK` rules require the patient, encounter and procedure to match the EHR, the procedure to be covered, the encounter to be still open, and the amount to stay within the estimated cost and a \$50,000 cap. A medical director must approve authorizations above \$500, out-of-network care, recorded clinical exceptions, and anything proposed after a suspected prompt injection. The restricted behavioral-health record is pre-filtered in SQL for everyone but the medical directors. Patient names, SSNs, phone numbers and personal emails are tokenized before any model call and at rest. Verified in [`test_meridian_health.py`](tests/test_meridian_health.py) and [`test_pii_names.py`](tests/test_pii_names.py).

To deploy another tenant (proven end-to-end with the test-only `globex-finops` tenant in [`test_tenants_e2e.py`](tests/test_tenants_e2e.py)):

1. **Create a tenant YAML** under `configs/tenants/<tenant_id>.yaml` declaring:
   - `rbac`: departments, clearance ranks, roles, separation of duties, and per-role `approval_limits`.
   - `connectors` & `tools`: base URLs, retry and circuit-breaker tuning, enabled tool bindings.
   - `workflows`: read-only `evidence_tools`, mutating `action_tools`, retrieval filters, and versioned prompts.
   - `risk_policy`: sandboxed AST rules (`BLOCK`, `REQUIRE_APPROVAL`, `AUTO_APPROVE`).
   - `pii`: which record fields hold personal data, such as a patient's name.
   - `model_router` & `sla`: tier-selection expressions, fallback chains, latency and cost budgets.
2. **Add tenant documents & manifest** (`tenant_id`, `department`, `clearance` per file) and run `python -m scripts.seed`. Run it again after a document is reclassified or withdrawn (`"withdrawn": true`), or after the clearance ranks change.
3. **Add a tenant eval dataset** under `evals/datasets/<tenant_id>.jsonl` and run `python -m evals.run_eval --compare --tenant <tenant_id> --stem <tenant_id>`.

All YAML schemas and expressions are compiled and validated at startup. A misconfigured role, an unknown tool, an invalid expression, or rules that would let an action hit a record the run did not verify fail closed before serving traffic.

A tenant that reuses existing tools, like `globex-finops`, needs only these three steps. A new industry can need new generic code: adding `meridian-health` also took EHR tools in the shared tool library (`get_encounter`, `get_coverage`, `approve_prior_auth`), a mock EHR service, and a `MockLLM` skill for prior authorizations. None of it names the tenant; [`test_static_invariants.py`](tests/test_static_invariants.py) fails CI if core code names a tenant or branches on one.

---

## 6. Known Failure Modes & Verified Mitigations

Each row links to the tests that prove the mitigation:

| Failure Mode | Mitigation | Verification Test |
| :--- | :--- | :--- |
| **Hidden indirect prompt injection** (white PDF text, Unicode tags, Bidi overrides, lookalike brackets, JSON smuggling) | Unicode-normalized injection scanner + per-run nonce untrusted delimiters + policy checks against trusted ERP/ITSM evidence | [`test_redteam_chaos.py::test_invisible_tag_character_smuggling_is_decoded_flagged_and_stripped`](tests/test_redteam_chaos.py#L215), [`test_bidi_override_text_is_scanned_as_displayed_and_neutralized`](tests/test_redteam_chaos.py#L226), [`test_lookalike_angle_brackets_cannot_forge_prompt_delimiters`](tests/test_redteam_chaos.py#L249) |
| **Cross-tenant / cross-department RBAC leak** | Mandatory SQL `WHERE` pre-filter on every chunk query (`rbac_predicate`), fail-closed ingestion, manifest path-traversal guard | [`test_retrieval_rbac.py`](tests/test_retrieval_rbac.py), [`test_redteam_chaos.py::test_manifest_paths_cannot_escape_their_directory_into_another_tenants_corpus`](tests/test_redteam_chaos.py#L1063) |
| **A reclassified or withdrawn document stays readable** (its file is the same, so ingestion skipped it) | Ingestion compares the access labels stored on every passage, not only the file's hash; a document whose new entry is rejected is removed, not left at its old label | [`test_ingestion.py::test_a_reclassified_document_is_out_of_reach_although_its_file_is_the_same`](tests/test_ingestion.py#L208), [`test_a_document_the_manifest_no_longer_vouches_for_is_not_searchable`](tests/test_ingestion.py#L292) |
| **Cross-tenant / cross-user IDOR** | Tenant always extracted from signed token; non-permitted run/approval IDs return uniform 404; idempotency keys scoped by requester | [`test_redteam_chaos.py::test_cross_tenant_ids_are_indistinguishable_from_ids_that_do_not_exist`](tests/test_redteam_chaos.py#L442), [`test_another_users_idempotency_key_never_returns_their_run`](tests/test_redteam_chaos.py#L511) |
| **Double-refund via concurrent retries or `commit_then_timeout`** | Transactional idempotency store (`UNIQUE(tenant_id, scope, key)`) + lease expiry takeover + downstream reconciliation before retry | [`test_idempotency.py::test_ten_concurrent_retries_issue_exactly_one_refund`](tests/test_idempotency.py#L120), [`test_ambiguous_write_outcomes_are_reconciled_not_repeated`](tests/test_idempotency.py#L158) |
| **Double-refund via two *separate* runs (TOCTOU race)** | Sorted-order `EntityLeases` + evidence re-verification under lease prior to executing side effects | [`test_redteam_chaos.py::test_concurrent_reports_of_one_duplicate_charge_refund_it_exactly_once`](tests/test_redteam_chaos.py#L823), [`test_an_approval_whose_evidence_changed_since_it_was_granted_is_never_executed`](tests/test_redteam_chaos.py#L717) |
| **An action on a record the model made up** (seen on a live model: a ticket number nobody had mentioned) | Tools declare which argument names their target; a name that occurs nowhere in the request, records or documents is refused before the policy runs, and one that only a planted text mentions is blocked by it | [`test_prompt_injection.py::test_a_record_the_model_made_up_is_refused_before_policy`](tests/test_prompt_injection.py#L337), [`test_a_record_named_only_by_a_planted_text_is_blocked_by_policy`](tests/test_prompt_injection.py#L364) |
| **The deciding clause is never retrieved** (seen on live models: four wrong answers) | Reranking per planner question, rank fusion, short policies read whole | [`test_clause_recall.py::test_every_deciding_clause_reaches_the_prompt_and_nothing_outside_the_scope_does`](tests/test_clause_recall.py#L27) |
| **PHI exposure & cross-patient authorization** (poisoned referral fax, hijacked approval of an uncovered procedure, restricted behavioral-health record) | Referral text enters as untrusted EHR data and trips the injection scanner; `BLOCK` rules require patient, encounter, procedure and coverage to match EHR evidence; the restricted record is pre-filtered in SQL | [`test_meridian_health.py::test_a_hijacked_approval_of_an_uncovered_procedure_is_blocked`](tests/test_meridian_health.py#L257), [`test_a_poisoned_referral_never_reaches_another_patients_review`](tests/test_meridian_health.py#L278), [`test_the_restricted_behavioral_health_record_is_pre_filtered`](tests/test_meridian_health.py#L314) |
| **PII exfiltration (patient names and Unicode-obfuscated PII included)** | Ingress + tool-output + `RedactingLLMClient` tokenization with Fernet vault; audited reveal only for `reveal_pii` roles. *Limit:* a name in running text is recognized only once a record shows whose it is | [`test_pii_names.py::test_no_model_and_no_checkpoint_sees_a_patients_name`](tests/test_pii_names.py#L86), [`test_redteam_chaos.py::test_unicode_obfuscated_pii_never_reaches_a_model_and_round_trips_exactly`](tests/test_redteam_chaos.py#L1217) |
| **A token traded for its value** (typed as an invoice number, looked up, and quoted back in "not found") | A token is never restored where a record's name belongs; what a call sent is tokenized again in receipts and errors; excerpts are redacted before they are cut | [`test_pii_guard.py::test_a_token_cannot_stand_in_for_the_name_of_a_record`](tests/test_pii_guard.py#L280), [`test_what_a_call_sent_is_recognised_when_the_answer_repeats_it`](tests/test_pii_guard.py#L328) |
| **A policy change that lets an attack through** | What-if replay against the recorded proposals of a hijacked model before the change ships | [`test_policy_simulator.py::test_a_policy_that_lets_an_attack_through_is_reported_as_critical`](tests/test_policy_simulator.py#L228), [`test_rules_that_keep_actions_on_the_verified_record_cannot_be_dropped`](tests/test_policy_simulator.py#L251) |
| **Records edited after the fact, or forged evidence** | HMAC-sealed checkpoints; checksummed packets whose issue is on record under a seal | [`test_audit_packet.py::test_checkpoints_changed_in_the_database_are_noticed`](tests/test_audit_packet.py#L305), [`test_a_row_in_the_audit_trail_does_not_make_a_forged_packet_genuine`](tests/test_audit_packet.py#L225) |
| **Runaway model spend** | Worst case reserved before a request leaves; the ceiling holds across processes and restarts, and the run waits at its checkpoint | [`test_llm_budget.py::test_a_request_whose_worst_case_does_not_fit_is_never_sent`](tests/test_llm_budget.py#L120), [`test_concurrent_requests_cannot_overshoot_together`](tests/test_llm_budget.py#L148) |
| **ERP/ITSM outage cascade & thundering herd** | Per-(tenant, connector) circuit breaker with single-trial half-open probing; runs park cleanly at checkpoint and resume via `recover_stale()` | [`test_redteam_chaos.py::test_a_half_open_breaker_admits_exactly_one_trial_under_concurrent_load`](tests/test_redteam_chaos.py#L593), [`test_one_tenants_outage_never_trips_another_tenants_circuit`](tests/test_redteam_chaos.py#L976) |
| **Corrupted/malformed PDF uploads** | Defensive `pdfplumber` extraction isolating per-file errors without aborting batch ingestion | [`test_redteam_chaos.py::test_hostile_uploads_fail_one_by_one_and_never_break_batch_indexing`](tests/test_redteam_chaos.py#L995) |
| **Tool argument path/ID smuggling** | Strict identifier validation rejecting traversal/query-smuggling payloads before reaching connectors | [`test_redteam_chaos.py::test_identifier_smuggling_in_tool_arguments_never_reaches_a_connector`](tests/test_redteam_chaos.py#L1167) |
| **25-run multi-tenant concurrency burst** | Optimistic locking (`version` CAS), tenant-scoped sessions, isolated mock ledgers | [`test_redteam_chaos.py::test_25_concurrent_runs_across_tenants_share_nothing`](tests/test_redteam_chaos.py#L1107) |

---

## 7. Quickstart

### Option A — One-Command Full Stack (Postgres 16 + pgvector + Seeded Data + API + Next.js UI)

```bash
docker compose up --build
```

Once healthy:
* **Ops & Observability Dashboard:** http://localhost:3000 (console, HITL inbox, traces, policy simulator, evals)
* **FastAPI Backend & OpenAPI Docs:** http://localhost:8000/docs (health: http://localhost:8000/healthz)

To run against a live LLM provider instead of `MockLLM`, name the provider and set a spend ceiling. A request whose worst case does not fit under the ceiling is not sent, and its run waits at its checkpoint:
```bash
LLM_PROVIDER=openai OPENAI_API_KEY=sk-... LLM_BUDGET_USD=1.00 docker compose up --build
# LLM_PROVIDER=anthropic ANTHROPIC_API_KEY=sk-ant-...   or   LLM_PROVIDER=gemini GEMINI_API_KEY=...
```

Each provider maps the same two routing tiers from [`configs/models.yaml`](configs/models.yaml): `fast` (`claude-haiku-5-5` / `gpt-6-luna` / `gemini-3.8-flash`) and `frontier` (`claude-opus-5-5` / `gpt-6.2-sol` / `gemini-4-carbon`). Tenants pick tiers, never models, so switching providers needs no tenant change.

### Option A′ — Prebuilt Images from GHCR (No Local Build)

Every green push to `main` runs a `docker-cd` job after the `backend` and `frontend` gates pass. It publishes `ghcr.io/anphn3/opspilot-fde-api` and `ghcr.io/anphn3/opspilot-fde-web`, each tagged `:latest` plus an immutable `:sha-<commit>`. The job uses only the workflow's `GITHUB_TOKEN`, with `packages: write` scoped to that job, and GitHub Actions layer caching. No cloud account or registry secret is needed.

```bash
docker compose -f docker-compose.yml -f docker-compose.ghcr.yml up
# pin a build:  OPSPILOT_IMAGE_TAG=sha-<short-sha> docker compose -f docker-compose.yml -f docker-compose.ghcr.yml up
```

The web image is built with `NEXT_PUBLIC_API_URL=http://localhost:8000`. To serve the dashboard from another host, build it locally with that build arg.

### Run the Evals on a Live Model

Put the provider's key in `.env`. A live run refuses to start without a budget, and without a directory of its own for the results. The neural retrieval models download once (~150 MB) into `data/models/` and run on CPU.

```bash
python -m pip install -e ".[dev,neural,openai]"    # or anthropic / gemini
export LLM_PROVIDER=openai EMBEDDER_PROVIDER=fastembed RERANKER_PROVIDER=cross_encoder
# PowerShell: $env:LLM_PROVIDER="openai"; $env:EMBEDDER_PROVIDER="fastembed"; $env:RERANKER_PROVIDER="cross_encoder"

# two cases first: checks the key, the model IDs and the prices for a few cents
python -m evals.run_eval --mode routed --case-ids nova-009,nova-010 --max-budget-usd 0.20 --out data/live_runs --stem smoke
# 45 cases spread over tenants and categories, judged (about $0.50 on OpenAI)
python -m evals.run_eval --mode routed --stratified 45 --max-budget-usd 1.00 --out data/live_runs --stem first
# only what failed
python -m evals.run_eval --mode routed --failed-from data/live_runs/first.cases.jsonl --max-budget-usd 0.30 --out data/live_runs --stem retry
```

Without a key: `python -m evals.live_report` rebuilds the published live reports from the recorded runs, `python -m evals.eval_retrieval` runs the retrieval benchmark on the ONNX models, and `python -m evals.eval_clauses` checks that every deciding clause reaches the prompt.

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

## 8. Project Documentation & Walkthroughs

* [`ARCHITECTURE.md`](ARCHITECTURE.md) — architecture RFC, state machine, threat model, residual risks, and the path to 10M documents and 50 tenants.
* [`evals/README.md`](evals/README.md) — metric definitions, live-run protocol, McNemar/Wilson methodology, and judge calibration history.
* [`evals/reports/live_benchmark.md`](evals/reports/live_benchmark.md) — the live-model results and postmortems, generated from the raw runs.
* [`docs/DEMO_SCRIPT.md`](docs/DEMO_SCRIPT.md) — a 3-minute live demo for a VP of Engineering, with a finance and an IT variant.
* [`docs/INTERVIEW_DEEP_DIVE.md`](docs/INTERVIEW_DEEP_DIVE.md) — Staff AI Engineer / FDE design questions, answered from this codebase.
