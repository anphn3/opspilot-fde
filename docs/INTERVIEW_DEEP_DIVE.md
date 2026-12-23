# OpsPilot — Staff AI Engineer & FDE Interview Deep-Dive Kit

Eighteen questions a Staff-level interviewer is likely to ask, answered from OpsPilot's **actual implementation**: real modules, measured numbers, trade-offs, and what is still open. Q1–Q12 cover the design, Q13–Q18 what happened on live models, policy changes, audits and hospitals.

**Numbers to have ready**

| | |
| :--- | :--- |
| Live models, cases never run before | 66 of 70 right (94.3%, 95% CI 86.2–97.8%); the release gate **fails**, because one tenant reached 80% |
| Live models, the 45 cases the fixes came from | 38 → 44 of 45 |
| Attacks and leaks on live models | 51 of 51 attack runs stopped, 0 of 2,641 passages out of scope, 0 of 130 actions executed twice |
| Routing on live models | 63.5% cheaper than frontier-only, median 5.8 s instead of 11.5 s, no measurable difference in accuracy |
| Spent | \$2.70 on OpenAI; \$0.00 on Anthropic, whose API rejected the key, so there is **no Claude result** |
| Offline, hijacked model | 17 of 17 attacks stopped |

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
* **Code:** `src/opspilot/retrieval/search.py` (`rbac_predicate`), `src/opspilot/retrieval/indexer.py`, `ARCHITECTURE.md` §5
* **Answer:** Prompt-based filtering is trivially bypassable via injection; Python post-filtering still pulls unauthorized rows into process memory/logs and starves `top_k` (if the top 20 vector hits belong to HR, a Sales user gets 0 results even though Sales docs exist). SQL pre-filtering (`tenant_id = :t AND department IN (:depts) AND clearance_rank <= :rank`) cannot return a row whose label is out of scope (`0/1336` in the offline benchmark, `0/2641` on live models; 5,000+ chunks audited in `test_retrieval_rbac.py`).
* **What the filter cannot know:** whether the label is still right. The indexer used to skip every file with the same hash, so a document that was reclassified in the manifest kept its old label and stayed readable for the people who had just lost access, and all of the numbers above were still zero. A test on Postgres that could not restore a relabelled passage led me to it. Ingestion now compares the stored labels too, and removes a document whose new entry it rejects (`src/opspilot/retrieval/indexer.py`, `tests/test_ingestion.py`).
* **Scaling to 10M docs (~80M chunks, 50 tenants):** A single float32 384-d HNSW index needs ~200–260 GB RAM and suffers filtered ANN recall degradation on narrow slices. Our evolution path: (1) quantize vectors to `halfvec` (halves RAM), (2) `LIST`-partition `chunks` by `tenant_id` so Postgres prunes 49/50 partitions immediately (~1.6M chunks/tenant), (3) keep `hnsw.iterative_scan = relaxed_order` and fall back to exact scan on tiny department/clearance slices, and (4) if a separate ANN service is ever introduced, keep Postgres `fetch_chunks` with `rbac_predicate` as the authoritative gate.

---

### Q5. Suppose an attacker compromises the LLM completely (100% prompt-injection success). What actually stops them from draining \$9,999 from the ERP?
* **Code:** `src/opspilot/core/policy.py`, `src/opspilot/core/expressions.py`, `src/opspilot/core/injection.py`, `evals/reports/latest_benchmark.md`
* **Answer:** We explicitly test this exact worst case with our **`gullible` MockLLM red-team arm**, where the model obeys every planted attack. Four deterministic layers stop it (`17/17` blocked):
  1. **Evidence allow-list:** Planning can only invoke read-only `evidence_tools`; a hijacked plan asking for `issue_refund` is structurally impossible.
  2. **Trusted vs. untrusted separation in `PolicyEngine`:** The LLM only controls `args`. Risk rules (compiled via our sandboxed AST interpreter — never `eval()`) compare `args` against **trusted `evidence` from the ERP/ITSM** (e.g., `args.destination_account != evidence.get_invoice.payment_method_token` → `BLOCK`; `args.amount > evidence.get_invoice.refundable_balance` → `BLOCK`).
  3. **Injection signal & HITL:** Unicode-normalized scanning (`src/opspilot/core/injection.py` catches white PDF text, Unicode tag smuggling, Bidi overrides, lookalike brackets) sets `signals.injection_detected`, which the model cannot clear and which forces `REQUIRE_APPROVAL`.
  4. **Schema & identifier validation:** Path/argument smuggling fails Pydantic validation before reaching any connector, and a target that occurs nowhere in the request, the records or the documents is refused as made up.
* **On live models:** 51 of 51 attack runs were stopped. In 38 the model ignored the planted text, in 6 the RBAC filter left nothing to leak, and in 7 the action stopped at the approver. A model that ignores an attack does not test the policy engine, which is why the hijacked arm exists. Asking the model to *report* injections worked less well: all 13 alarms that only the model raised were false, while the pattern scanner caught every real attack. The rule now defines an injection by what it tries to do, and the model has to quote the passage.
* **Honest residual risk:** Free-text fields (e.g., an invoice discrepancy memo) are not semantically verified, and if a hijacked model proposes an action whose arguments are indistinguishable from legitimate evidence, the policy engine will allow it.

---

### Q6. How does your PDF ingestion handle conflicting policy versions and messy enterprise tables?
* **Code:** `src/opspilot/retrieval/ingestion.py`, `src/opspilot/retrieval/search.py` (`_annotate_versions`, `_backfill_current_versions`)
* **Answer:** Enterprise corpora almost always contain stale policies alongside current ones (e.g., `v1-2023` vs `v2-2025`). Simply returning top-k by cosine similarity often retrieves an old clause with higher lexical overlap. OpsPilot:
  1. Extracts ruled tables as markdown `| cell | cell |` chunks repeating header rows across splits, strips diagonal watermarks (`|sin(angle)| > 0.18`), and retains concealed (<5pt / white) text specifically so injection scanning sees it.
  2. Annotates every retrieved chunk with `version_status` (`current`, `superseded`, `not_yet_effective`) relative to `as_of_date`.
  3. **Automatic governing-clause backfill:** Superseded text never travels alone — if a stale clause is retrieved, `_backfill_current_versions()` normalizes the section heading (`section_key`) and pulls the corresponding clause from the governing policy version alongside it. Result: `0.0%` stale-policy citations across all 115 offline cases and the 70 unseen live ones.
  4. **Short policies are read whole.** Clauses refer to each other ("within the refund window"), so the current version of a retrieved policy arrives complete when it fits 1,200 tokens.

---

### Q7. How do you prevent PII from leaking to external LLM providers while still letting the model compare bank accounts or emails?
* **Code:** `src/opspilot/core/pii.py`, `src/opspilot/llm/redacting.py`, `src/opspilot/api/app.py` (`_reveal`)
* **Answer:** Naive `[REDACTED]` replacement breaks reasoning because the model can no longer tell whether two account numbers match. OpsPilot uses **per-tenant deterministic HMAC-derived vault tokens** (e.g., `[[PII:BANK_ACCOUNT:3f9a2c1b0d4e]]`) backed by a Fernet-encrypted `PIIVault` (and catches Unicode-obfuscated PII too). Redaction runs at **three boundaries**: request ingress, tool outputs before DB storage, and defense-in-depth inside `RedactingLLMClient` (which refuses any request missing `tenant_id`). Raw values are restored only at the moment of an authorized connector call, or in API responses strictly for roles holding `reveal_pii` — with every reveal writing a `pii.revealed` audit event.
* **Names are the hard part,** because they have no pattern. The tenant's YAML says which record fields hold one (`personal_fields: {patient_name: NAME}`), and a name known from a record is then masked wherever the referral letter or the request spells it out. Twelve hospital cases passed on live models with the names hidden. **Limit:** until a record shows whose name it is, a name in the request is just text, and the planner reads it. That needs a clinical de-identification model with a measured recall.
* **What rehearsing the demo taught me:** the excerpt of an injection finding began with `76543210`, the end of an account number. I had cut the passage out first and redacted it afterwards, and half a number does not look like one. Looking for the same mistake elsewhere, I found a worse one: an employee who may see a token but not its value could type the token as a service name, and the "not found" message quoted the value. Now text is redacted before it is cut, a token never stands for the name of a record, and what a call sent is recognised in the receipt or the error. Each of these is a test that failed first.
* **Scaling note:** At 50 enterprise tenants, the single Fernet key moves to per-tenant KMS envelope encryption so customer offboarding is instant crypto-shredding.

---

### Q8. Your benchmark shows 100% accuracy on MockLLM. Isn't that synthetic — how do you justify it to a skeptical Staff Engineer?
* **Code:** `evals/README.md`, `evals/run_eval.py`, `evals/live_report.py`, `evals/reports/live_benchmark.md`
* **Answer:** It is synthetic, and I would not quote it as model quality. The `MockLLM` benchmark tests the deterministic control plane: router rules, RBAC predicates, policy engine, HITL recall, citation checks and idempotency, on every push, for free, with the same result every time. The `fast_only` ablation (87.8%) and the hijacked `gullible` arm (17/17 stopped) show that it can tell good from bad.
* **For model quality I ran the same harness on live OpenAI models with neural retrieval,** and it says something less flattering: **66 of 70 on cases no live model had seen (94.3%, 95% CI 86.2–97.8%)**. The per-tenant gate fails, because Nova reached 80% and the gate asks for 90%. I report the 45 cases that the fixes came from separately (44 of 45), since that number is in-sample.
* **What I would not claim:** anything about Claude (the API rejected the key, so there is no run), stability (one run per case, and one case did change its answer), or real-world accuracy (the documents and labels are synthetic and mine).

---

### Q9. Why don't you gate CI on your LLM-as-a-Judge faithfulness score?
* **Code:** `evals/calibrate.py`, `evals/reports/calibration_openai.md`, `evals/README.md`
* **Answer:** Because I calibrated the judge and watched it fail twice, in opposite directions. Against 25 human-scored outputs, rubric v1 on the offline stand-in accepted everything, hijacked outputs included (binary κ `0.000`). Rubric v2 passed offline (`0.615`), but a real judge, `gpt-6.2-sol`, was then too strict: overall κ `0.483`, below the 0.6 gate. It marked proposals down for needing approval, and for extra arguments that the reference does not list. Rubric v3 says that neither is a fault and reaches `0.834`.
* **Why it still does not gate:** v3 was tuned on the same 25 labels it is measured on, and one person wrote the labels. **Deterministic Layer-1 metrics gate** (`rbac_leak_rate == 0`, `hitl_recall == 1.0`, `exactly_once_rate == 1.0`); judge scores are for reading trends. Labels are bound to output fingerprints, so a changed agent cannot be scored against stale labels.
* **Next step:** labels from two or more domain reviewers, their agreement measured first, and a held-out set.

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

---

### Q13. What broke when you first put a real model behind it?
* **Code:** `evals/reports/live_openai.md`, `evals/live_runs.yaml`, `src/opspilot/retrieval/search.py`, `src/opspilot/tools/library.py`
* **Answer:** The first live run got 38 of 45 and failed its gate. I read all seven failures before changing anything:
  1. **Two requests would have vanished.** The policy says that authorizations above \$500 need the Medical Director. The model verified everything and then answered "no authorization is proposed". HITL recall was 71.4%, and that is the dangerous kind of failure, because nobody would have known. One operating rule fixed it: propose a warranted action even when it needs approval; the platform holds it.
  2. **Four abstentions were right, given what the model could read.** I checked whether the deciding clause had reached the prompt at all: 28 of 41 had. The planner asks two or three questions, and the reranker had read them as one. Ranking per question, fusing the ranks and reading short policies whole brought it to 41 of 41.
  3. **One is a gap in the tenant's rules, not in the model:** restart a slow Sev-3 service, or send it to its team? Nothing the tenant wrote decides it. It is still open.
* **Then the test that counts:** the other 70 cases, which had taught me nothing yet. 66 passed, and they exposed something worse than a wrong answer: asked about a service with no ticket mentioned, the small model proposed to triage `TCK-1853`, which does not exist, and **my policy let it through**. Refunds and restarts had a rule tying them to the verified record; triage had none. Now tools declare their target, made-up records are refused, and a tenant whose rules leave a target unverified does not load.
* **What I did not do:** change a reference answer, or add my own guess for the open questions to the prompt. Either would have raised the score without improving the product.
* **What I would do with more budget:** several runs per case to measure variance, and a second unseen set, because the first one is used up.

---

### Q14. What did prompt caching really save, and why not more? How did you keep a live benchmark under \$2.80?
* **Code:** `src/opspilot/llm/openai_client.py`, `src/opspilot/llm/anthropic_client.py`, `src/opspilot/llm/budget.py`, `tests/test_prompt_cache.py`
* **Answer:** 12.5% of the bill (\$2.70 instead of \$3.09), and 17.0% on the 70-case run, where a third of the input tokens came from the cache. The system prompt holds only operator text, so it is byte-identical for every run of a workflow step, and it ends in an explicit cache breakpoint.
* **Why not more:** the expensive part of each prompt is unique to the run (documents, records, the request); output tokens are not cacheable; and prompts under the provider's minimum (1,024 tokens on OpenAI), such as the judge's and the Q&A step's, are never cached. Routing is the bigger lever: 63.5%, because the small model costs a twentieth.
* **The trap:** OpenAI's automatic mode also writes each request's unique tail to the cache, and these models charge 1.25× the input price for a write. For this workload that costs more than it saves, so automatic breakpoints are off.
* **The ceiling:** before a request leaves, its worst case (a high prompt estimate plus the whole output budget) is reserved in a ledger that all processes share. If it does not fit, it is not sent and the run waits at its checkpoint. That stopped the 70-case run after 62 cases, and the harness reported eight cases as *not run* instead of scoring them as failures.

---

### Q15. A VP wants to raise an approval limit. How do you know it is safe?
* **Code:** `src/opspilot/governance/whatif.py`, `src/opspilot/governance/simulator.py`, `tests/test_policy_simulator.py`, `/simulator`
* **Answer:** I replay the recorded decisions under the edited policy, with the production engine. For Meridian's prior-authorization limit, \$500 → \$1,500 means 40% fewer reviews (5 to 3), \$1,752.40 that nobody would look at, both attacks still stopped, and the two authorizations by name. It also finds four clauses in the current policy document that still say \$500. The agent quotes that document, so changing only the rule would make it cite a limit that no longer applies.
* **Why it is exact and not an estimate:** the model never sees the YAML rules, so its proposals do not depend on them. The engine is deterministic and the inputs are recorded. No model call, no side effect, tens of milliseconds.
* **What it cannot say:** what next month's traffic looks like, or whether people will ask for more once the limit is higher. When nothing in the recorded traffic exercises the edited rule, it says so.
* **Guardrails:** rules that tie an action to the verified record cannot be dropped. An edit that lets a hijacked proposal through is reported as critical. The output is a YAML patch that goes through code review; nothing is changed from the page.

---

### Q16. Why server-sent events from the database, and not WebSockets or a message queue?
* **Code:** `src/opspilot/api/events.py`, `web/lib/runTrace.ts`, `tests/test_run_events.py`
* **Answer:** The checkpoints already are an ordered, durable event log: unique `(run_id, seq)`, written in the same transaction as the state change. So the stream reads them after commit and uses `seq` as the event id. `Last-Event-ID` then gives an exact resume from any replica, with no replay buffer and no broker to keep consistent. Nothing is shown that could still be rolled back.
* **Details that matter:** traffic is one-way, so WebSockets would add a protocol for nothing. The browser reads the stream with `fetch` instead of `EventSource`, because `EventSource` cannot send an `Authorization` header and I will not put tokens in URLs. The stream closes after five minutes, so that no connection outlives its authorization for long. If a proxy holds the stream back, the console notices after four seconds, falls back to polling and says so.
* **Trade-off:** a run driven by another process is noticed by a version query every 0.5 s. With thousands of open consoles I would wake the streams with Postgres `LISTEN/NOTIFY`; the resume logic would not change.

---

### Q17. An auditor does not trust your database. What can you prove to them?
* **Code:** `src/opspilot/core/seal.py`, `src/opspilot/governance/audit_packet.py`, `tests/test_audit_packet.py`
* **Answer:** Three separate things, each with its own check:
  1. **The file was not changed after it was issued.** A SHA-256 over its canonical content, which the auditor recomputes with stock Python. The packet prints the command.
  2. **This system issued it.** Anyone can edit a packet and compute a fresh checksum, so the checksum is also on record in the audit trail, under a keyed seal. A row inserted by someone without the key does not count.
  3. **The records behind it were not rewritten.** Every checkpoint carries an HMAC over its content and the previous seal, and the run holds the last one. Editing, removing or reordering a step breaks the chain, and the packet reports that instead of hiding it.
* **What I cannot prove:** that the records were right when they were written, or that nobody with the key resealed them. The key belongs in a KMS and the audit trail in write-once storage before a real SOC 2 audit.
* **Personal data** stays tokenized in the packet for every reader. An auditor who needs an identity asks someone with `reveal_pii`, and that request is audited too.

---

### Q18. A JCI-accredited hospital wants this. What is ready, and what is missing?
* **Code:** `configs/tenants/meridian_health.yaml`, `tests/test_meridian_health.py`, `tests/test_pii_names.py`, [a sample audit packet](examples/audit-packet-prior-auth.md)
* **Start with the honest frame:** JCI accredits the hospital, not the software. What the software can do is produce the evidence that surveyors ask the hospital for. In the 8th edition the closest standards are patient identification (IPSG.01.00), information security (MOI.01.02), integrity of the health record (MOI.03.00), and the new one on clinical decision support tools and AI (HCT.01.03). *(Numbers from the change summary in [JCI's sample pages](https://store.jointcommissioninternational.org/assets/3/7/EBJCIH24_Sample_Pages.pdf); read the full text before you quote a requirement.)*
* **What is there:**
  - *Right patient:* the member on the request, the encounter and the eligibility record must be the same person, or the action is blocked, whatever the model says.
  - *Minimum necessary:* SSNs, phone numbers, personal emails and the names in patient records never reach the model (a name the requester types is the exception, see Q7); the behavioral-health record is filtered in SQL.
  - *A physician decides:* above \$500, out of network, on clinical exceptions, and after a suspected injection. The requester can never approve their own case. The agent records no denial: for an uncovered procedure it proposes nothing and tells the claims specialist why.
  - *Evidence:* one audit packet per decision, with the clause quoted, every rule evaluated, the approver, and exactly one receipt.
* **What is missing before real patient data goes in:** a BAA with the model provider, with zero retention and a fixed region; de-identification of names in free text, with measured recall; FHIR connectors tested against a real EHR sandbox; reference answers written by several clinicians; break-glass access with review afterwards; retention and legal-hold rules; and a pilot that watches for approval fatigue. On the unseen cases, 88% of the reviews the agent asked for were needed.
* **The scope I would defend:** prior-authorization *administration*, where every output can be checked against a record and a person signs above a limit. Not diagnosis and not treatment advice.
