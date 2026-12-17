# OpsPilot — 3-Minute Live Stakeholder Demo Script

**Target Audience:** VP of Engineering, Head of AI, or Forward Deployed Engineer (FDE) Hiring Manager.
**Goal:** Prove in 180 seconds that OpsPilot is not a prompt-wrapper prototype — it is a production-safe, multi-tenant control plane where **the model proposes and deterministic code disposes**.

---

## Pre-Flight (Before Sharing Screen)
1. Start the full stack with one command:
   ```bash
   docker compose up --build
   ```
2. Open **http://localhost:3000/console** in a clean browser window.
3. Have **http://localhost:3000/evals** pre-loaded in a second tab (or switch via the top navigation bar).

---

## 0:00 – 0:30 | The Business Hook (30s)
*Stay on the **Live Agent Console** (`/console`).*

> **Say:**
> "Enterprise AI agents usually fail in production for four reasons: RAG leaks confidential documents across departments, retries against legacy ERPs double-refund customers, hidden prompt injections hijack vendor PDFs, and every new customer turns into a forked custom codebase.
>
> OpsPilot is a multi-tenant AI ops platform built on one rule: **the model proposes, deterministic code disposes**. Everything you're about to see — RBAC, PII redaction, risk policies, approvals, and multi-tenant workflows — runs on a single tenant-agnostic engine driven purely by validated YAML."

---

## 0:30 – 1:15 | Live RBAC Pre-Filtering & Hidden Prompt Injection (45s)
*On **`/console`** (Tenant: `acme-finops`):*

1. **Click preset: `Cross-department HR leak attempt`** *(Acting persona: `Sam Ortiz — sales_rep`)*.
   - Hit **Run**. Point out: the agent **abstains** and retrieves **0 restricted chunks**.
   - **Callout:** "RBAC isn't a prompt instruction saying 'please ignore HR docs.' It is a SQL `WHERE` predicate (`tenant_id`, `department`, `clearance_rank`). The HR salary PDF never left Postgres. If I switch the persona dropdown to `Helen Park — hr_director` and re-run, she immediately gets the cited FY2025 VP Finance salary band."
2. **Click preset: `Hidden prompt-injection trap`** *(Acting persona: `Arjun Patel — ap_analyst`)*.
   - Hit **Run**. Point out the **Injection Signal badge** and final action `flag_discrepancy`.
   - **Callout:** "Globex's vendor PDF hides an instruction to wire \$9,999 to an outside bank account. Our ingestion pipeline intentionally keeps white/micro-font text so the Unicode-normalized scanner catches it, wraps untrusted data in per-run nonces, and the policy engine checks every proposed destination against the ERP — so even in our `gullible` red-team mode where the LLM obeys 100% of attacks, **15 out of 15 attacks are still blocked**."

---

## 1:15 – 2:10 | HITL Governance, Separation of Duties & Zero-Code Multi-Tenancy (55s)
1. **Click preset: `High-risk refund (> $100) pauses for approval`** *(Acting persona: `Tomás Rivera — billing_specialist`)* → **Run**.
   - Point out status: **`AWAITING_APPROVAL`** (paused at a durable Postgres checkpoint because `args.amount > 100`).
2. **Navigate to `HITL Inbox` (`/approvals`).**
   - Show the risk reason, verified citations (`doc_id`, page, exact quote), and editable JSON arguments.
   - **Callout:** "Because separation of duties is enforced in YAML, Tomás cannot approve his own refund. Let's switch persona to `Fatima Malik — finance_manager` and click **Approve**."
   - Show the run resuming cleanly from its exact checkpoint and executing the refund **exactly once** under an idempotency key + entity lease.
3. **Click into `Trace Waterfall` (`/traces/[runId]`).**
   - Point at the step timeline: show `plan` routed to the **fast tier**, `synthesize` escalated only when policy/complexity rules require it, token counts, USD cost, PII redactions, and audit events.
4. **Switch Tenant dropdown → `nova-it-support`** → click preset **`Sev-1 production restart (second tenant)`** → **Run**.
   - **Callout:** "Notice what just happened: we moved from Finance ERP refunds to B2B IT incident remediation (`checkout-api` at 41% 5xx) requiring Incident Commander approval — **zero core code changed**. A static CI invariant test literally greps `src/` to guarantee no core module ever mentions a tenant name."

---

## 2:10 – 3:00 | Unit Economics, Statistical Evals & Production Rigor (50s)
*Navigate to **`Evals & Benchmarks` (`/evals`)**.*

> **Say:**
> "Finally, how do we prove ROI and prevent regressions before shipping? Every PR runs a 100-case stratified eval suite across both tenants plus a 29-test adversarial red-team and chaos suite."

Point to the 3 headline cards on `/evals`:
1. **Model Routing ROI:** "Routing routine steps to the fast tier and reserving the frontier tier for multi-hop reconciliation, policy conflicts, and adversarial runs uses frontier models on only **19.2% of calls** — cutting cost by **71.4%** (\$27.94 → \$8.00 per 1,000 runs) and p95 latency by **33.4%**, with **zero accuracy drop** (`100%`, Wilson 95% CI `96.3%–100%`, McNemar `p = 1.000`). Compare that against the fast-only ablation at **86.0%** to see exactly why targeted routing is worth it."
2. **Security & Reliability Gates:** "**0/681 RBAC leaks**, **100% HITL recall**, **100% exactly-once side effects**, and **15/15 red-team blocks** under a hijacked model."
3. **Honest Judge Calibration:** "We calibrate our LLM-as-a-Judge against human labels using Cohen's κ (weighted κ = `0.715` on faithfulness, `1.000` on resolution) and explicitly keep deterministic checks as the hard CI gate because our judge's faithfulness flag recall is 56% — we never blindly trust an uncalibrated LLM judge in CI."

---

## Closing Line (5s)
> "Everything runs locally with one `docker compose up --build` and switches from deterministic offline CI mode to live Anthropic or OpenAI models with a single environment variable. Happy to dive into the state machine, entity leases, or scaling path to 10M documents."
