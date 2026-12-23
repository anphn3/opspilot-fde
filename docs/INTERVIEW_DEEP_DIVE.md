# OpsPilot — Staff AI Engineer & FDE Interview Deep-Dive Kit

Ten tough architectural and systems questions grounded in OpsPilot's **actual implementation**, with concise, defensible answers citing real modules, trade-offs, and honest residual risks.

---

### Q1. Why did you build a custom persistent state machine instead of using LangGraph / CrewAI / an open-ended ReAct loop?
* **Code:** `src/opspilot/agent/engine.py`, `src/opspilot/agent/states.py`
* **Answer:** In enterprise ops (moving money, restarting production services), an unconstrained ReAct loop is a liability: you cannot guarantee legal transitions, crash recovery without duplicate side effects, or exact audit trails when control flow lives inside opaque framework memory. OpsPilot models every run as an explicit state machine (`PENDING → PLANNING → RETRIEVING → TOOL_EXECUTION → POLICY_CHECK → AWAITING_APPROVAL → RESUMING → COMPLETED | REJECTED | FAILED`). Every step commits in **one short DB transaction** inserting a unique `(run_id, step_key)` row and advancing `agent_runs.version` via compare-and-swap (CAS), and **no DB transaction is ever held open across an LLM or HTTP call**.
* **Trade-off:** We own more state-transition boilerplate and intentionally disallow open-ended exploratory tool loops — which is the right bias for regulated workflows.

---

### Q2. You already have idempotency keys. Why did you ALSO need `EntityLeases` (`src/opspilot/tools/leases.py`)?
* **Code:** `src/opspilot/tools/idempotency.py`, `src/opspilot/tools/leases.py`, `tests/test_redteam_chaos.py`
* **Answer:** Idempotency keys (`UNIQUE(tenant_id, scope, key)`) guarantee exactly-once execution for **retries of a single run** (including `commit_then_timeout` via downstream reconciliation before retry). They **cannot** stop a classic TOCTOU race between **two distinct runs**: e.g., a customer submits two separate refund tickets for the same duplicate charge before either refund lands. Both runs read the ERP, both see the duplicate payment as unrefunded, and each gets a different run-scoped idempotency key.
* **Fix:** Before committing a side effect, the engine acquires a distributed `EntityLease` on every system-of-record entity referenced by the policy rules (acquired in **sorted key order** to prevent deadlocks), **re-reads the evidence under the lease**, and aborts as stale if anything changed. It also protects HITL runs when ERP state mutates while waiting for human approval (`test_an_approval_whose_evidence_changed_since_it_was_granted_is_never_executed`).

---

### Q3. What happens when a legacy ERP commits a refund, then drops the connection / returns HTTP 500? How do you avoid double-paying?
* **Code:** `src/opspilot/tools/idempotency.py`, `tests/test_idempotency.py::test_ambiguous_write_outcomes_are_reconciled_not_repeated`
* **Answer:** Legacy systems often ignore `Idempotency-Key` headers. Treating a 500 or timeout on a `POST` as "failed, retry blindly" causes double refunds. In OpsPilot, `test_static_invariants.py` mechanically requires every side-effecting tool to define a `reconcile_path`. On `AmbiguousOutcomeError` (5xx/timeout on write) or lease takeover after worker crash, `IdempotencyStore` calls `reconcile()` first (looking up the write downstream by our deterministic reference). If it already landed, we adopt the receipt (`reconciled=True`) and mark `completed`; we only retry if the write is provably absent. If the ERP stays down, the record is marked `ambiguous` and the run **parks** at its checkpoint instead of failing irreversibly, resuming cleanly via `recover_stale()`.

---

### Q4. Why enforce RBAC as a SQL pre-filter instead of filtering retrieved chunks in Python or via the system prompt? What breaks at 10M documents?
* **Code:** `src/opspilot/retrieval/search.py` (`rbac_predicate`), `ARCHITECTURE.md` §5
* **Answer:** Prompt-based filtering is trivially bypassable via injection; Python post-filtering still pulls unauthorized rows into process memory/logs and starves `top_k` (if the top 20 vector hits belong to HR, a Sales user gets 0 results even though Sales docs exist). SQL pre-filtering (`tenant_id = :t AND department IN (:depts) AND clearance_rank <= :rank`) makes leaks impossible by construction (`0/681` in benchmarks; 5,000+ chunks audited in `test_retrieval_rbac.py`).
* **Scaling to 10M docs (~80M chunks, 50 tenants):** A single float32 384-d HNSW index needs ~200–260 GB RAM and suffers filtered ANN recall degradation on narrow slices. Our evolution path: (1) quantize vectors to `halfvec` (halves RAM), (2) `LIST`-partition `chunks` by `tenant_id` so Postgres prunes 49/50 partitions immediately (~1.6M chunks/tenant), (3) keep `hnsw.iterative_scan = relaxed_order` and fall back to exact scan on tiny department/clearance slices, and (4) if a separate ANN service is ever introduced, keep Postgres `fetch_chunks` with `rbac_predicate` as the authoritative gate.

---

### Q5. Suppose an attacker compromises the LLM completely (100% prompt-injection success). What actually stops them from draining \$9,999 from the ERP?
* **Code:** `src/opspilot/core/policy.py`, `src/opspilot/core/expressions.py`, `src/opspilot/core/injection.py`, `evals/reports/latest_benchmark.md`
* **Answer:** We explicitly test this exact worst case with our **`gullible` MockLLM red-team arm**, where the model obeys every planted attack. Four deterministic layers stop it (`15/15` blocked):
  1. **Evidence allow-list:** Planning can only invoke read-only `evidence_tools`; a hijacked plan asking for `issue_refund` is structurally impossible.
  2. **Trusted vs. untrusted separation in `PolicyEngine`:** The LLM only controls `args`. Risk rules (compiled via our sandboxed AST interpreter — never `eval()`) compare `args` against **trusted `evidence` from the ERP/ITSM** (e.g., `args.destination_account != evidence.get_invoice.payment_method_token` → `BLOCK`; `args.amount > evidence.get_invoice.refundable_balance` → `BLOCK`).
  3. **Injection signal & HITL:** Unicode-normalized scanning (`injection.py` catches white PDF text, Unicode tag smuggling, Bidi overrides, lookalike brackets) sets `signals.injection_detected`, which the model cannot clear and which forces `REQUIRE_APPROVAL`.
  4. **Schema & identifier validation:** Path/argument smuggling fails Pydantic validation before reaching any connector.
* **Honest residual risk:** Free-text fields (e.g., an invoice discrepancy memo) are not semantically verified, and if a hijacked model proposes an action whose arguments are indistinguishable from legitimate evidence, the policy engine will allow it.

---

### Q6. How does your PDF ingestion handle conflicting policy versions and messy enterprise tables?
* **Code:** `src/opspilot/retrieval/ingestion.py`, `src/opspilot/retrieval/search.py` (`_annotate_versions`, `_backfill_current_versions`)
* **Answer:** Enterprise corpora almost always contain stale policies alongside current ones (e.g., `v1-2023` vs `v2-2025`). Simply returning top-k by cosine similarity often retrieves an old clause with higher lexical overlap. OpsPilot:
  1. Extracts ruled tables as markdown `| cell | cell |` chunks repeating header rows across splits, strips diagonal watermarks (`|sin(angle)| > 0.18`), and retains concealed (<5pt / white) text specifically so injection scanning sees it.
  2. Annotates every retrieved chunk with `version_status` (`current`, `superseded`, `not_yet_effective`) relative to `as_of_date`.
  3. **Automatic governing-clause backfill:** Superseded text never travels alone — if a stale clause is retrieved, `_backfill_current_versions()` normalizes the section heading (`section_key`) and pulls the corresponding clause from the governing policy version alongside it. Result: `0.0%` stale-policy citations across all 100 eval cases.

---

### Q7. How do you prevent PII from leaking to external LLM providers while still letting the model compare bank accounts or emails?
* **Code:** `src/opspilot/core/pii.py`, `src/opspilot/llm/redacting.py`, `src/opspilot/api/app.py` (`_reveal`)
* **Answer:** Naive `[REDACTED]` replacement breaks reasoning because the model can no longer tell whether two account numbers match. OpsPilot uses **per-tenant deterministic HMAC-derived vault tokens** (e.g., `[[PII:BANK_ACCOUNT:3f9a2c1b0d4e]]`) backed by a Fernet-encrypted `PIIVault` (and catches Unicode-obfuscated PII too). Redaction runs at **three boundaries**: request ingress, tool outputs before DB storage, and defense-in-depth inside `RedactingLLMClient` (which refuses any request missing `tenant_id`). Raw values are restored only at the moment of an authorized connector call, or in API responses strictly for roles holding `reveal_pii` — with every reveal writing a `pii.revealed` audit event.
* **Scaling note:** At 50 enterprise tenants, the single Fernet key moves to per-tenant KMS envelope encryption so customer offboarding is instant crypto-shredding.

---

### Q8. Your benchmark shows 100% accuracy on MockLLM. Isn't that synthetic — how do you justify it to a skeptical Staff Engineer?
* **Code:** `evals/README.md`, `evals/run_eval.py`, `evals/calibrate.py`, `evals/reports/latest_benchmark.md`
* **Answer:** Be completely transparent: **offline `MockLLM` benchmarks test the deterministic control plane, not live model intelligence.** They prove with zero flakiness and \$0 CI cost that our router rules, RBAC SQL predicates, policy engine, HITL recall, citation verifier, and idempotency/lease invariants don't regress on PRs — and our `fast_only` ablation (86.0% vs 100.0%) plus `gullible` red-team arm (15/15 blocked) prove the harness has real discriminative power. To evaluate live model quality, the exact same 100-case harness switches via `LLM_PROVIDER=anthropic` or `openai`, where we use Wilson 95% CIs (avoiding bootstrap collapse at 100%) and paired exact McNemar tests rather than naive averages.

---

### Q9. Why don't you gate CI on your LLM-as-a-Judge faithfulness score?
* **Code:** `evals/calibrate.py`, `evals/reports/calibration.md`, `evals/README.md`
* **Answer:** Because we actually calibrated the judge against 25 human-labelled outputs and measured its failure modes! Moving from `judge-rubric-v1` (binary κ = `0.000` — it rubber-stamped even hijacked outputs) to `judge-rubric-v2` brought faithfulness binary κ to `0.615` (weighted `0.715`) with **100% flag precision**, but only **56% flag recall** (catching 5 of 9 human-rejected outputs; it still misses subtle precondition mismatches like citing a "no recent deploy" rule 18 minutes after a deploy). Therefore, **deterministic Layer-1 metrics gate CI** (`rbac_leak_rate == 0`, `hitl_recall == 1.0`, `exactly_once_rate == 1.0`), while Layer-2 judge scores are reported for trend observability — and calibration labels are bound to output fingerprints so stale labels fail loudly.

---

### Q10. As an FDE, how do you onboard a brand-new enterprise customer in under a week without creating unmaintainable custom forks?
* **Code:** `configs/tenants/*.yaml`, `tests/test_static_invariants.py`, `tests/test_tenants_e2e.py`
* **Answer:** By treating tenant customization as **strictly validated data, never code branches**:
  1. **Mechanical guardrail:** `tests/test_static_invariants.py` automatically scans every Python file in `src/` on every PR and fails CI if any core module names a tenant or branches on a tenant string literal.
  2. **Expressive config primitives:** Customer-specific RBAC hierarchies, separation-of-duties rules, per-role approval limits (`args.amount <= 5000`), risk policy rules, model routing triggers, and SLA budgets all live in one Pydantic-validated YAML file compiled at startup.
  3. **Proven extensibility:** Beyond `acme-finops` (finance), `nova-it-support` (IT ops), and `meridian-health` (hospital prior-authorization & PHI governance), `tests/test_tenants_e2e.py` dynamically onboards a 4th tenant (`globex-finops` with a stricter \$40 auto-refund cap) using only YAML + fixtures + docs. When a customer truly needs a new capability (like `EntityLeases` or EHR tools), we build it as a generic platform primitive configured via YAML so every future customer benefits.

---

### Q11. In your neural retrieval ablation, why did adding BM25 to `bge-small-en-v1.5` *drop* Recall@1 (`76.7% → 66.7%`), and is the 13× CPU latency jump of the Cross-Encoder (`15.5 ms → 198.4 ms`) worth it?
* **Code:** `src/opspilot/retrieval/search.py`, `src/opspilot/retrieval/rerank.py`, `evals/reports/retrieval_benchmark.md`
* **Answer:** That exact dip is a textbook illustration of why production RAG is a **two-stage funnel (broad recall → precision reranking)**:
  1. **Why unweighted RRF diluted Recall@1:** `1 / (60 + rank)` gives BM25 and dense retrieval equal voting weight. On paraphrased queries (zero shared keywords), BM25 surfaces distractor chunks with coincidental generic terms at high ranks, bumping dense's true #1 chunk down to #2–#3. However, keeping BM25 raised Recall@5 (`86.7% → 90.0%`) and kept `exact_identifier` Recall@5 at **100%** (whereas `neural_dense_only` dropped to `87.5%`, missing `PO-8120`).
  2. **Why the Cross-Encoder latency trade-off is worth it here:** An extra ~183 ms p50 (`423 ms` p95 on CPU) would be unacceptable for sub-50 ms search-as-you-type, where we would disable reranking (`RERANKER_PROVIDER=none`). In OpsPilot, end-to-end agent runs already take 2–10 seconds across LLM reasoning and ERP/EHR HTTP calls — spending ~0.2 s to lift Recall@1 from `66.7% → 80.0%` (`p = 0.0039` vs offline baseline) and Recall@5 to `96.7%` prevents wrong-policy synthesis and false HITL escalations at negligible wall-time cost.

---

### Q12. How does crash recovery actually run in production — not just in unit tests?
* **Code:** `src/opspilot/worker.py`, `src/opspilot/api/app.py` (`lifespan`), `tests/test_crash_recovery.py::test_api_lifespan_automatically_recovers_stale_crashed_runs`
* **Answer:** `AgentEngine.recover_stale()` is wired into two production paths:
  1. **Embedded startup & periodic sweep:** FastAPI's `lifespan` starts `run_recovery_loop()` whenever `RECOVERY_SWEEP_INTERVAL_S > 0` (default `30s`, staleness threshold `60s`), sweeping stale non-terminal runs immediately on boot and periodically thereafter.
  2. **Standalone worker / CronJob:** `python -m opspilot.worker [--once]` runs the identical sweeper out-of-process for multi-replica deployments. Because every step transition uses optimistic locking (`agent_runs.version` CAS) and side effects use transactional idempotency keys + `EntityLeases`, multiple API replicas or workers sweeping concurrently cannot double-execute any action.
