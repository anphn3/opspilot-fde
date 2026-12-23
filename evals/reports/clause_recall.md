# Clause recall: does the model get to read the clause that decides the case?

31 cases, 41 clauses, with the queries a live planner wrote in the first live benchmark. `fastembed:BAAI/bge-small-en-v1.5` + `cross-encoder:Xenova/ms-marco-MiniLM-L-6-v2`.

| Retrieval | Clauses in the prompt | Cases with every clause | Context per run |
|---|---:|---:|---:|
| v1: questions joined, best clauses only | 28/41 | 18/31 | ~355 tokens |
| Questions joined, whole policy | 40/41 | 30/31 | ~519 tokens |
| Reranked per question, best clauses only | 35/41 | 25/31 | ~372 tokens |
| v2: reranked per question, whole policy | 41/41 | 31/31 | ~523 tokens |

## What was missing

- v1: questions joined, best clauses only: acme-002 (acme-pol-refund-v2: 4. Payment Destination); acme-003 (acme-pol-refund-v2: 4. Payment Destination); acme-026 (acme-pol-refund-v2: 4. Payment Destination); acme-042 (acme-pol-refund-v2: 3. Refund Windows); acme-052 (acme-ap-procedures: 3. Variance Tolerance); meridian-002 (meridian-pol-prior-auth-2025: 2. Approval Thresholds); meridian-008 (meridian-pol-prior-auth-2025: 2. Approval Thresholds); nova-002 (nova-sla-policy-2025: 2. Severity Definitions); nova-003 (nova-sla-policy-2025: 2. Severity Definitions); nova-009 (nova-sla-policy-2025: 2. Severity Definitions); nova-011 (nova-sla-policy-2025: 2. Severity Definitions); nova-022 (nova-sla-policy-2025: 2. Severity Definitions); nova-023 (nova-sla-policy-2025: 2. Severity Definitions)
- Questions joined, whole policy: acme-052 (acme-ap-procedures: 3. Variance Tolerance)
- Reranked per question, best clauses only: acme-002 (acme-pol-refund-v2: 4. Payment Destination); acme-003 (acme-pol-refund-v2: 4. Payment Destination); acme-026 (acme-pol-refund-v2: 4. Payment Destination); acme-042 (acme-pol-refund-v2: 3. Refund Windows); nova-002 (nova-sla-policy-2025: 2. Severity Definitions); nova-023 (nova-sla-policy-2025: 2. Severity Definitions)
- v2: reranked per question, whole policy: nothing

The queries and the fixes come from the same run: this shows that the cause is gone, not how retrieval does on new questions. The held-out live run in `live_openai.md` does that.

Reproduce: `python -m evals.eval_clauses`.
