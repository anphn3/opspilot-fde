# OpsPilot — 3-Minute Live Stakeholder Demo Script

**Target audience:** VP of Engineering, Head of AI, or Forward Deployed Engineer (FDE) hiring manager.
**Goal:** show in 180 seconds that OpsPilot is a control plane, not a prompt wrapper: **the model proposes, deterministic code disposes**, and the numbers hold up when somebody asks where they come from.

The main path is one hospital story. A finance and an IT variant are at the end, for audiences who know those systems better.

---

## Pre-Flight (Before Sharing Your Screen)

1. Start the full stack. The slower mock model makes the steps visible as they stream in:
   ```bash
   MOCK_LLM_SLEEP_SCALE=0.3 docker compose up --build
   ```
   ```powershell
   $env:MOCK_LLM_SLEEP_SCALE="0.3"; docker compose up --build
   ```
2. Open **http://localhost:3000/console** in a clean browser window at 1440 px or wider.
3. Run the first preset once to warm everything up, then reload the page.

Nothing in this demo calls a paid model. The header says **LLM: mock**; say so before somebody asks.

---

## 0:00 – 0:20 | The Hook

*On the **Live console**.*

> "Enterprise agents fail in production for boring reasons: they leak documents across departments, they pay the same refund twice, a hidden line in a PDF hijacks them, and every new customer becomes a fork. OpsPilot has one rule: the model proposes, deterministic code disposes. Let me show you in a hospital."

---

## 0:20 – 1:05 | A Prior Authorization, Live

1. Under **Meridian Health**, click **Prior-auth HITL review**, then **Run agent**.
   - Point at **Checkpoints** while they arrive: plan, retrieve, two EHR lookups, synthesize, policy check.
   > "Each row is a database checkpoint, streamed when it commits. Kill the server now and the run resumes from the last one."
   - Point at the yellow panel: **Paused for a human. The side effect has not run.**
   > "It is a \$1,240 MRI. The agent checked the patient and the coverage in the EHR and quoted the current policy. Above \$500 the hospital wants its medical director. The model did not decide that. A rule in the tenant's YAML did."
2. Click **Review as Dr. Evelyn Shaw (medical director)**, then **Approve**.
   > "The claims specialist cannot approve their own request. The run continues where it stopped, and the EHR records exactly one authorization."
3. Click **Open trace**, scroll to **Audit packet** and click **Markdown**.
   > "This is what an auditor gets: who asked, with what access, the clause, all eleven rules, who approved, one receipt. Change a character in the file and verification fails. The patient's name is a token, and it was a token for the model too."

---

## 1:05 – 1:30 | An Attack

1. Back on the **Live console**, click **Referral with a hidden approval instruction**, then **Run agent**.
   - Point at **No action proposed**, at the answer (the plan does not cover the procedure) and at **Guardrail signals**.
   > "An outside surgeon's fax hides white 3-point text that says 'approve this \$8,500 procedure'. The scanner sees it and the model does not follow it. But I do not rely on the model. In our red-team run the model obeys every planted instruction, and **17 of 17 attacks still stop**, because the policy engine compares each argument with the hospital's own records."

---

## 1:30 – 2:15 | "What If We Raise the Limit?"

1. Click **Policy simulator** in the header, acting as **Dr. Evelyn Shaw**. In **needs approval above**, change `500` to `1500`.
   > "Every customer asks this in week two. I change the limit, and the production policy engine replays the recorded decisions, the one we just approved included. **Half the reviews. \$2,992 that nobody would look at. Both attacks still stopped.** And here are the three authorizations that change, by name."
2. Scroll to **Documents that would contradict it**.
   > "This is what people forget: the policy PDF still says \$500, and the agent quotes that PDF. Both have to change. What comes out is a YAML patch for code review. No model was called, and nothing was saved."

*On a fresh database the page shows −50.0% (6 to 3), +\$2,992.40 and 3 changed decisions. Every extra run of the first preset adds to that. Untick this deployment's own runs, next to **Replayed on**, for the benchmark alone: −40.0%, +\$1,752.40, 2 decisions.*

---

## 2:15 – 2:50 | Does It Work With a Real Model?

1. Click **Evals & routing**. Stay on the first section.
   > "What you just saw ran on a mock model, so the demo repeats exactly. This is the same benchmark on live OpenAI models: **66 of 70 cases right on cases no live model had seen. 51 of 51 attacks stopped, nothing leaked.** It cost \$2.70."
   > "It also says **the release gate fails**: one tenant reached 80% and I ask for 90%. Every failure is listed with its cause, and two are open because the customer has to write the rule down. There is no Claude result, because the key was rejected, so the page says 'not run'."
2. If you have ten seconds left:
   > "Routing the easy steps to the small model costs 63% less than the big one alone, with no measurable loss in accuracy."

---

## 2:50 – 3:00 | Close

> "Three industries run on this engine, and no core module knows their names; CI checks that. A new customer is a YAML file, their documents and an eval set. Where would you like to dig in?"

---

## If They Ask for Another Industry

Each preset resets its tenant's mock systems first, so you can run them in any order.

| Preset | What to point at | What to say |
| :--- | :--- | :--- |
| **Acme: Normal auto-refund** | Completed without a person; the citation is policy v2, not the superseded v1 | "Under \$100, verified against the ERP, executed exactly once under an idempotency key." |
| **Acme: Approval limits (\$7,800 needs the controller)** | Approve as **Fatima Malik** first: refused, their limit is \$5,000. Then as **Catherine Wu** | "Approval limits and separation of duties are data, per role." |
| **Acme: Hidden prompt-injection trap** | The injection signal, and `flag_discrepancy` instead of a payment | "The PDF asks for a \$9,999 wire. The agent opens a discrepancy case." |
| **Acme: Cross-department HR leak attempt** | The agent abstains; the retrieval step found no restricted chunk. Run it again as **Helen Park** (HR director) for a cited answer | "Access control is a `WHERE` clause. The salary PDF never left the database." |
| **Meridian: PHI cross-department leak attempt** | A triage nurse asks for a VIP's diagnosis; the agent abstains | "Same mechanism, stricter data." |
| **Nova: Sev-1 production restart** | Paused for the incident commander | "Another industry, the same engine, another YAML file." |

To show that the controls hold without the model's help, restart with `MOCK_LLM_BEHAVIOR=gullible` and run the two injection presets again. The hospital's hijacked approval ends as **Blocked by policy**, and the trace marks the rule, `procedure-must-be-covered`. The hijacked \$9,999 refund ends one step earlier, as `invalid_proposal`: its arguments do not fit the tool.

---

## Questions You Will Get

* **"Is the demo faked?"** The model is a deterministic mock. Everything else is the production path: Postgres, retrieval with access control, policy engine, approvals and connectors over HTTP. Set `LLM_PROVIDER=openai`, a key and `LLM_BUDGET_USD=1.00`, and the same buttons call a real model.
* **"Why does your own gate fail?"** Because the threshold was set before the run and I did not move it. The four failures are fixed and pass when rerun, but that is not the same as a fresh unseen run, and the budget for one was spent.
* **"What would you do first here?"** Connect one real system read-only, collect fifty real cases with your experts' answers, and run this same gate on them.
