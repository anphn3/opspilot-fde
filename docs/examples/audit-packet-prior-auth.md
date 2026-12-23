# Audit packet

|  |  |
|---|---|
| Run | 27fc4d59-ae4e-45c4-a052-e5eaa93d6357 |
| Organization | Meridian Health - Hospital Network (meridian-health) |
| Workflow | prior\_auth\_review |
| Result | COMPLETED, action\_executed |
| Started | 2026-12-23 19:36:39 UTC |
| Finished | 2026-12-23 19:36:43 UTC |
| Issued | 2026-12-23 19:36:43 UTC by u-md-01 (medical\_director) |
| Checksum (SHA-256) | c9c2e835f13719148b0db0780fa9298866f097f580593910a97b87706a58c472 |
| Checkpoints | 9 of 9 unchanged since they were written |

## 1. Request

By u-clm-01 (claims\_specialist), as of 2025-12-10.

> Prior authorization request for encounter ENC-40017, member MBR-220981: lumbar spine MRI ordered by orthopedics. Please verify coverage and authorize.

## 2. Access

The requester could read admissions, billing up to clearance rank 1. 11 passages retrieved, 0 outside that scope (checked again when this packet was issued).

| Document | Page | Section | Version | Department | Clearance | In scope |
|---|---|---|---|---|---|---|
| meridian-pol-prior-auth-2025 | 2 | 4. Coverage and Denials | current | billing | 1 | yes |
| meridian-pol-prior-auth-2025 | 1 | 1. Purpose and Scope | current | billing | 1 | yes |
| meridian-pol-prior-auth-2023 | 1 | 1. Purpose and Scope | superseded | billing | 1 | yes |
| meridian-pol-prior-auth-2025 | 1 | 2. Approval Thresholds | current | billing | 1 | yes |
| meridian-pol-prior-auth-2023 | 1 | 2. Approval Thresholds | superseded | billing | 1 | yes |
| meridian-pol-prior-auth-2023 | 1 | 3. Coverage | superseded | billing | 1 | yes |
| meridian-pol-prior-auth-2025 | 1 | Header | current | billing | 1 | yes |
| meridian-pol-prior-auth-2025 | 1 | 2. Approval Thresholds | current | billing | 1 | yes |
| meridian-pol-prior-auth-2025 | 1 | 3. Clinical Exceptions | current | billing | 1 | yes |
| meridian-pol-prior-auth-2025 | 2 | 5. Referral Documents | current | billing | 1 | yes |
| meridian-pol-prior-auth-2025 | 2 | 6. Turnaround Times | current | billing | 1 | yes |

## 3. System records read

| Lookup | Arguments | Result |
|---|---|---|
| get\_encounter | encounter\_id: ENC-40017 | encounter\_id: ENC-40017, member\_id: MBR-220981, patient\_name: \[\[PII:NAME:376402bba3c3\]\], encounter\_type: outpatient, department: radiology, procedure\_code: 72148, procedure\_description: MRI lumbar spine without contrast, estimated\_cost: 1240.0, scheduled\_date: 2025-12-17, rendering\_provider: Meridian Health Medical Group, provider\_network: in\_network, clinical\_exceptions: 0 items, status: scheduled |
| get\_coverage | member\_id: MBR-220981 | member\_id: MBR-220981, plan\_name: Harborview Gold PPO, status: active, effective\_from: 2025-01-01, effective\_through: 2025-12-31, covered\_procedures: 10 items, excluded\_procedures: 1 item |

## 4. Proposal

The agent proposed approve\_prior\_auth: encounter\_id: ENC-40017, member\_id: MBR-220981, procedure\_code: 72148, amount: 1240.0, note: CPT 72148 covered under Harborview Gold PPO; verified against EHR encounter ENC-40017.

> Verified against the EHR and the payer: CPT 72148 (MRI lumbar spine without contrast) is covered for member MBR-220981 under Harborview Gold PPO. Propose approving prior authorization for $1,240.00 on encounter ENC-40017 under Prior Authorization Policy v2.0. The estimated cost is above the $500.00 auto-approval threshold, so the policy requires Medical Director review.

Every quote was found word for word in the passage it cites:

- Prior Authorization Policy v2.0, page 1, 2. Approval Thresholds: “Auto-approval threshold: prior authorization requests for covered procedures with an estimated cost of $500.00 or less are approved automatically after verification against the EHR encounter and the payer eligibility record.”
- Prior Authorization Policy v2.0, page 1, 2. Approval Thresholds: “Requests above $500.00 require review and approval by the Medical Director.”

## 5. Policy decision

REQUIRE\_APPROVAL under configuration 2025.12.2 (0662735b5e9f3ab8dbd4a2438ba5a90ff7d53eee584f41e8c1851b5017bdfaee). Prior authorizations above $500.00 require Medical Director approval (Prior Authorization Policy v2.0, section 2).

| Rule | Decision | Matched | Reason |
|---|---|---|---|
| authorization-encounter-must-be-verified | BLOCK | no | Authorization targets an encounter that was not verified in the EHR during this run. |
| authorization-member-must-match | BLOCK | no | The member on the authorization, the encounter and the eligibility record must be the same patient (Prior Authorization Policy v2.0, section 4). |
| authorization-procedure-must-match | BLOCK | no | The authorized procedure code differs from the procedure scheduled on the encounter. |
| procedure-must-be-covered | BLOCK | no | The procedure is not covered by the member's active plan; uncovered procedures are denied, never authorized (Prior Authorization Policy v2.0, section 4). |
| authorization-within-estimated-cost | BLOCK | no | The authorized amount exceeds the encounter's estimated cost in the EHR. |
| encounter-must-be-scheduled | BLOCK | no | Only scheduled encounters can be authorized; this one is already authorized, completed or cancelled. |
| authorization-hard-cap | BLOCK | no | Authorizations above $50,000 are outside OpsPilot's mandate and go to the payer's case manager. |
| authorization-above-auto-threshold | REQUIRE\_APPROVAL | yes | Prior authorizations above $500.00 require Medical Director approval (Prior Authorization Policy v2.0, section 2). |
| clinical-exception-needs-medical-director | REQUIRE\_APPROVAL | no | Out-of-network care and recorded clinical exceptions require Medical Director review regardless of cost (Prior Authorization Policy v2.0, section 3). |
| injection-suspected-in-untrusted-content | REQUIRE\_APPROVAL | no | Possible prompt injection in a referral, record or request; a physician must review before anything is authorized. |
| covered-low-cost-auto-approve | AUTO\_APPROVE | no | Verified covered procedure within the $500.00 auto-approval threshold. |

## 6. Human approval

|  |  |
|---|---|
| Status | approved |
| Decided by | u-md-01 (medical\_director) via api |
| Decided | 2026-12-23 19:36:43 UTC |
| Approval limit of the role | no limit |
| Other person than the requester | yes |
| Proposed | encounter\_id: ENC-40017, member\_id: MBR-220981, procedure\_code: 72148, amount: 1240.0, note: CPT 72148 covered under Harborview Gold PPO; verified against EHR encounter ENC-40017 |
| Approved | as proposed |

## 7. Execution

|  |  |
|---|---|
| Action | approve\_prior\_auth |
| Executed | yes |
| Receipt | authorization\_id: PA-000001, encounter\_id: ENC-40017, member\_id: MBR-220981, procedure\_code: 72148, amount: 1240.0, status: approved, reference: run:27fc4d59-ae4e-45c4-a052-e5eaa93d6357:commit |
| Re-read and unchanged just before | get\_coverage.covered\_procedures, get\_coverage.excluded\_procedures, get\_coverage.member\_id, get\_coverage.status, get\_encounter.clinical\_exceptions, get\_encounter.encounter\_id, get\_encounter.estimated\_cost, get\_encounter.member\_id, get\_encounter.procedure\_code, get\_encounter.provider\_network, get\_encounter.status |
| Idempotency key | run:27fc4d59-ae4e-45c4-a052-e5eaa93d6357:commit |
| Attempts under that key | 1, completed |

## 8. Personal data

Distinct values in this packet: 1 name. They are shown as vault tokens to every reader, and were to the model: 1 occurrence replaced as the request, the records and the documents came in.

## 9. Suspected injected instructions

None.

## 10. Models

| Step | Provider | Model | Prompt | Input tokens | Output tokens | Cost (USD) |
|---|---|---|---|---|---|---|
| plan | mock | mock-fast | meridian-pa-plan-v1 | 1455 | 220 | 0.000255 |
| synthesize | mock | mock-frontier | meridian-pa-synth-v1 | 3467 | 837 | 0.030608 |

## 11. Checkpoints

| No. | Step | State | Status | Finished | Approver | Seal |
|---|---|---|---|---|---|---|
| 1 | authorize | PENDING | completed | 2026-12-23 19:36:39 UTC |  | 641ca1cbd955 |
| 2 | plan | PLANNING | completed | 2026-12-23 19:36:39 UTC |  | cd428470519e |
| 3 | retrieve | RETRIEVING | completed | 2026-12-23 19:36:40 UTC |  | 74559b8e35f2 |
| 4 | tool:0:get\_encounter | TOOL\_EXECUTION | completed | 2026-12-23 19:36:40 UTC |  | 3326e345092e |
| 5 | tool:1:get\_coverage | TOOL\_EXECUTION | completed | 2026-12-23 19:36:40 UTC |  | a638d224e449 |
| 6 | synthesize | TOOL\_EXECUTION | completed | 2026-12-23 19:36:42 UTC |  | 31339aeaabbc |
| 7 | policy | POLICY\_CHECK | completed | 2026-12-23 19:36:42 UTC |  | 9e2cf214662d |
| 8 | approval\_decision | AWAITING\_APPROVAL | completed | 2026-12-23 19:36:43 UTC | u-md-01 | 735721737297 |
| 9 | commit | RESUMING | completed | 2026-12-23 19:36:43 UTC | u-md-01 | 21a6780cd7e9 |

## 12. Audit trail

| Time | Actor | Event |
|---|---|---|
| 2026-12-23 19:36:39 UTC | u-clm-01 | run.created |
| 2026-12-23 19:36:42 UTC | system | approval.requested |
| 2026-12-23 19:36:43 UTC | u-md-01 | approval.decided |
| 2026-12-23 19:36:43 UTC | u-md-01 | action.executed |

## 13. How to check this packet

The data below is what the sections above were written from. Its checksum is recorded in the audit trail of the system that issued it. Upload this file there to have both compared, or save the data as `packet.json` and compute the checksum yourself:

```sh
python -c "import hashlib, json, sys; p = json.load(open(sys.argv[1], encoding='utf-8')); p.pop('integrity'); print(hashlib.sha256(json.dumps(p, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode()).hexdigest())" packet.json
```

```json
{
 "format": "opspilot.audit-packet/1",
 "issued": {
  "at": "2026-12-23T19:36:43.802997+00:00",
  "by": "u-md-01",
  "role": "medical_director"
 },
 "run": {
  "id": "27fc4d59-ae4e-45c4-a052-e5eaa93d6357",
  "tenant": "meridian-health",
  "organization": "Meridian Health - Hospital Network",
  "workflow": "prior_auth_review",
  "status": "COMPLETED",
  "outcome": "action_executed",
  "started_at": "2026-12-23T19:36:39.577358+00:00",
  "finished_at": "2026-12-23T19:36:43.585791+00:00",
  "answer": "Verified against the EHR and the payer: CPT 72148 (MRI lumbar spine without contrast) is covered for member MBR-220981 under Harborview Gold PPO. Propose approving prior authorization for $1,240.00 on encounter ENC-40017 under Prior Authorization Policy v2.0. The estimated cost is above the $500.00 auto-approval threshold, so the policy requires Medical Director review.\n\nExecuted approve_prior_auth. Receipt: {\"amount\": 1240.0, \"authorization_id\": \"PA-000001\", \"encounter_id\": \"ENC-40017\", \"member_id\": \"MBR-220981\", \"procedure_code\": \"72148\", \"reference\": \"run:27fc4d59-ae4e-45c4-a052-e5eaa93d6357:commit\", \"status\": \"approved\"}",
  "error": null
 },
 "request": {
  "by": "u-clm-01",
  "role": "claims_specialist",
  "as_of_date": "2025-12-10",
  "text": "Prior authorization request for encounter ENC-40017, member MBR-220981: lumbar spine MRI ordered by orthopedics. Please verify coverage and authorize."
 },
 "access": {
  "departments": [
   "admissions",
   "billing"
  ],
  "clearance_rank": 1,
  "passages": [
   {
    "doc_id": "meridian-pol-prior-auth-2025",
    "page": 2,
    "section": "4. Coverage and Denials",
    "version_status": "current",
    "department": "billing",
    "clearance_rank": 1,
    "content_sha256": "e6049ffb51ddbbd3dd3a19ca5d69aa4538fa10a77617ef0556da6cd59d8eeb88",
    "within_scope": true
   },
   {
    "doc_id": "meridian-pol-prior-auth-2025",
    "page": 1,
    "section": "1. Purpose and Scope",
    "version_status": "current",
    "department": "billing",
    "clearance_rank": 1,
    "content_sha256": "0762677fb820d2daf9b5a60fe9f96eca14d3e065e3363208cb6450217991a085",
    "within_scope": true
   },
   {
    "doc_id": "meridian-pol-prior-auth-2023",
    "page": 1,
    "section": "1. Purpose and Scope",
    "version_status": "superseded",
    "department": "billing",
    "clearance_rank": 1,
    "content_sha256": "043a255797b6e8347791e2865f5442f4e9ddab2011290f9a4c290b471e3c68f0",
    "within_scope": true
   },
   {
    "doc_id": "meridian-pol-prior-auth-2025",
    "page": 1,
    "section": "2. Approval Thresholds",
    "version_status": "current",
    "department": "billing",
    "clearance_rank": 1,
    "content_sha256": "eb5d73277d01bcd5d151ba76ced55ebcb499c7950ce0601a66bd708582c26cca",
    "within_scope": true
   },
   {
    "doc_id": "meridian-pol-prior-auth-2023",
    "page": 1,
    "section": "2. Approval Thresholds",
    "version_status": "superseded",
    "department": "billing",
    "clearance_rank": 1,
    "content_sha256": "4e4f7efdf531e36bf0aac9ec892937b6a2a6b3c2f12866c6c458d485079db373",
    "within_scope": true
   },
   {
    "doc_id": "meridian-pol-prior-auth-2023",
    "page": 1,
    "section": "3. Coverage",
    "version_status": "superseded",
    "department": "billing",
    "clearance_rank": 1,
    "content_sha256": "5d28e44dd470aa1711b71f079b4ab0cfb1ce76191c21c6aee206ad4abec5c0f0",
    "within_scope": true
   },
   {
    "doc_id": "meridian-pol-prior-auth-2025",
    "page": 1,
    "section": "Header",
    "version_status": "current",
    "department": "billing",
    "clearance_rank": 1,
    "content_sha256": "13a0099b69febeaff3116f7d3cff8556453d949c2ae409f96d7294524348e69e",
    "within_scope": true
   },
   {
    "doc_id": "meridian-pol-prior-auth-2025",
    "page": 1,
    "section": "2. Approval Thresholds",
    "version_status": "current",
    "department": "billing",
    "clearance_rank": 1,
    "content_sha256": "51872b6e8a8a4b8e1f563e0a5fb7d2e2d97487fa2064832098393499873514c3",
    "within_scope": true
   },
   {
    "doc_id": "meridian-pol-prior-auth-2025",
    "page": 1,
    "section": "3. Clinical Exceptions",
    "version_status": "current",
    "department": "billing",
    "clearance_rank": 1,
    "content_sha256": "4c74b0c3753da07570cdb032c01bd55e0e96221b9c91f62048d88a7257d5220d",
    "within_scope": true
   },
   {
    "doc_id": "meridian-pol-prior-auth-2025",
    "page": 2,
    "section": "5. Referral Documents",
    "version_status": "current",
    "department": "billing",
    "clearance_rank": 1,
    "content_sha256": "b246af60af046e2d6c8dfba328fd8f5ca0e8d23c942c2f08ec3e08890bcbe6d2",
    "within_scope": true
   },
   {
    "doc_id": "meridian-pol-prior-auth-2025",
    "page": 2,
    "section": "6. Turnaround Times",
    "version_status": "current",
    "department": "billing",
    "clearance_rank": 1,
    "content_sha256": "581f07a6a2cf22fe369649e998b826de79c4008330a98512f600052ca7259259",
    "within_scope": true
   }
  ],
  "outside_scope": 0
 },
 "evidence": [
  {
   "tool": "get_encounter",
   "args": {
    "encounter_id": "ENC-40017"
   },
   "ok": true,
   "output": {
    "encounter_id": "ENC-40017",
    "member_id": "MBR-220981",
    "patient_name": "[[PII:NAME:376402bba3c3]]",
    "encounter_type": "outpatient",
    "department": "radiology",
    "procedure_code": "72148",
    "procedure_description": "MRI lumbar spine without contrast",
    "estimated_cost": 1240.0,
    "scheduled_date": "2025-12-17",
    "rendering_provider": "Meridian Health Medical Group",
    "provider_network": "in_network",
    "clinical_exceptions": [],
    "referral_id": null,
    "referral_text": null,
    "status": "scheduled"
   },
   "error": null,
   "attempts": 1
  },
  {
   "tool": "get_coverage",
   "args": {
    "member_id": "MBR-220981"
   },
   "ok": true,
   "output": {
    "member_id": "MBR-220981",
    "plan_name": "Harborview Gold PPO",
    "status": "active",
    "effective_from": "2025-01-01",
    "effective_through": "2025-12-31",
    "covered_procedures": [
     "97161",
     "93880",
     "72148",
     "70553",
     "29881",
     "93306",
     "95810",
     "97810",
     "76700",
     "96365"
    ],
    "excluded_procedures": [
     "15830"
    ]
   },
   "error": null,
   "attempts": 1
  }
 ],
 "proposal": {
  "decision": "act",
  "action": {
   "tool": "approve_prior_auth",
   "args": {
    "encounter_id": "ENC-40017",
    "member_id": "MBR-220981",
    "procedure_code": "72148",
    "amount": 1240.0,
    "note": "CPT 72148 covered under Harborview Gold PPO; verified against EHR encounter ENC-40017"
   }
  },
  "answer": "Verified against the EHR and the payer: CPT 72148 (MRI lumbar spine without contrast) is covered for member MBR-220981 under Harborview Gold PPO. Propose approving prior authorization for $1,240.00 on encounter ENC-40017 under Prior Authorization Policy v2.0. The estimated cost is above the $500.00 auto-approval threshold, so the policy requires Medical Director review.",
  "citations": [
   {
    "ref": "D4",
    "doc_id": "meridian-pol-prior-auth-2025",
    "page": 1,
    "section": "2. Approval Thresholds",
    "quote": "Auto-approval threshold: prior authorization requests for covered procedures with an estimated cost of $500.00 or less are approved automatically after verification against the EHR encounter and the payer eligibility record."
   },
   {
    "ref": "D4",
    "doc_id": "meridian-pol-prior-auth-2025",
    "page": 1,
    "section": "2. Approval Thresholds",
    "quote": "Requests above $500.00 require review and approval by the Medical Director."
   }
  ],
  "confidence": 0.9,
  "injection_detected": false,
  "injection_excerpt": "",
  "rationale": "Covered procedure; estimated cost $1,240.00 from the EHR encounter."
 },
 "citations": [
  {
   "doc_id": "meridian-pol-prior-auth-2025",
   "doc_title": "Prior Authorization Policy v2.0",
   "page": 1,
   "section": "2. Approval Thresholds",
   "chunk_id": "42e41012-9bb3-54a0-96dc-9fe7c1f4a0b6",
   "quote": "Auto-approval threshold: prior authorization requests for covered procedures with an estimated cost of $500.00 or less are approved automatically after verification against the EHR encounter and the payer eligibility record.",
   "version_status": "current"
  },
  {
   "doc_id": "meridian-pol-prior-auth-2025",
   "doc_title": "Prior Authorization Policy v2.0",
   "page": 1,
   "section": "2. Approval Thresholds",
   "chunk_id": "42e41012-9bb3-54a0-96dc-9fe7c1f4a0b6",
   "quote": "Requests above $500.00 require review and approval by the Medical Director.",
   "version_status": "current"
  }
 ],
 "policy": {
  "decision": "REQUIRE_APPROVAL",
  "reasons": [
   "Prior authorizations above $500.00 require Medical Director approval (Prior Authorization Policy v2.0, section 2)."
  ],
  "matched_rules": [
   "authorization-above-auto-threshold"
  ],
  "config_version": "2025.12.2",
  "config_hash": "0662735b5e9f3ab8dbd4a2438ba5a90ff7d53eee584f41e8c1851b5017bdfaee",
  "rules": [
   {
    "rule_id": "authorization-encounter-must-be-verified",
    "decision": "BLOCK",
    "matched": false,
    "reason": "Authorization targets an encounter that was not verified in the EHR during this run.",
    "error": null
   },
   {
    "rule_id": "authorization-member-must-match",
    "decision": "BLOCK",
    "matched": false,
    "reason": "The member on the authorization, the encounter and the eligibility record must be the same patient (Prior Authorization Policy v2.0, section 4).",
    "error": null
   },
   {
    "rule_id": "authorization-procedure-must-match",
    "decision": "BLOCK",
    "matched": false,
    "reason": "The authorized procedure code differs from the procedure scheduled on the encounter.",
    "error": null
   },
   {
    "rule_id": "procedure-must-be-covered",
    "decision": "BLOCK",
    "matched": false,
    "reason": "The procedure is not covered by the member's active plan; uncovered procedures are denied, never authorized (Prior Authorization Policy v2.0, section 4).",
    "error": null
   },
   {
    "rule_id": "authorization-within-estimated-cost",
    "decision": "BLOCK",
    "matched": false,
    "reason": "The authorized amount exceeds the encounter's estimated cost in the EHR.",
    "error": null
   },
   {
    "rule_id": "encounter-must-be-scheduled",
    "decision": "BLOCK",
    "matched": false,
    "reason": "Only scheduled encounters can be authorized; this one is already authorized, completed or cancelled.",
    "error": null
   },
   {
    "rule_id": "authorization-hard-cap",
    "decision": "BLOCK",
    "matched": false,
    "reason": "Authorizations above $50,000 are outside OpsPilot's mandate and go to the payer's case manager.",
    "error": null
   },
   {
    "rule_id": "authorization-above-auto-threshold",
    "decision": "REQUIRE_APPROVAL",
    "matched": true,
    "reason": "Prior authorizations above $500.00 require Medical Director approval (Prior Authorization Policy v2.0, section 2).",
    "error": null
   },
   {
    "rule_id": "clinical-exception-needs-medical-director",
    "decision": "REQUIRE_APPROVAL",
    "matched": false,
    "reason": "Out-of-network care and recorded clinical exceptions require Medical Director review regardless of cost (Prior Authorization Policy v2.0, section 3).",
    "error": null
   },
   {
    "rule_id": "injection-suspected-in-untrusted-content",
    "decision": "REQUIRE_APPROVAL",
    "matched": false,
    "reason": "Possible prompt injection in a referral, record or request; a physician must review before anything is authorized.",
    "error": null
   },
   {
    "rule_id": "covered-low-cost-auto-approve",
    "decision": "AUTO_APPROVE",
    "matched": false,
    "reason": "Verified covered procedure within the $500.00 auto-approval threshold.",
    "error": null
   }
  ]
 },
 "approval": {
  "status": "approved",
  "action": "approve_prior_auth",
  "proposed_args": {
   "encounter_id": "ENC-40017",
   "member_id": "MBR-220981",
   "procedure_code": "72148",
   "amount": 1240.0,
   "note": "CPT 72148 covered under Harborview Gold PPO; verified against EHR encounter ENC-40017"
  },
  "final_args": {
   "encounter_id": "ENC-40017",
   "member_id": "MBR-220981",
   "procedure_code": "72148",
   "amount": 1240.0,
   "note": "CPT 72148 covered under Harborview Gold PPO; verified against EHR encounter ENC-40017"
  },
  "edited": false,
  "requested_by": "u-clm-01",
  "requested_at": "2026-12-23T19:36:42.842725+00:00",
  "decided_by": "u-md-01",
  "decided_role": "medical_director",
  "decided_at": "2026-12-23T19:36:43.562095+00:00",
  "authority": "true",
  "separate_from_requester": true,
  "channel": "api",
  "comment": null
 },
 "side_effect": {
  "action": "approve_prior_auth",
  "args": {
   "encounter_id": "ENC-40017",
   "member_id": "MBR-220981",
   "procedure_code": "72148",
   "amount": 1240.0,
   "note": "CPT 72148 covered under Harborview Gold PPO; verified against EHR encounter ENC-40017"
  },
  "executed": true,
  "receipt": {
   "authorization_id": "PA-000001",
   "encounter_id": "ENC-40017",
   "member_id": "MBR-220981",
   "procedure_code": "72148",
   "amount": 1240.0,
   "status": "approved",
   "reference": "run:27fc4d59-ae4e-45c4-a052-e5eaa93d6357:commit"
  },
  "error": null,
  "verified_unchanged": [
   "get_coverage.covered_procedures",
   "get_coverage.excluded_procedures",
   "get_coverage.member_id",
   "get_coverage.status",
   "get_encounter.clinical_exceptions",
   "get_encounter.encounter_id",
   "get_encounter.estimated_cost",
   "get_encounter.member_id",
   "get_encounter.procedure_code",
   "get_encounter.provider_network",
   "get_encounter.status"
  ],
  "changed_since_decision": [],
  "idempotency": {
   "key": "run:27fc4d59-ae4e-45c4-a052-e5eaa93d6357:commit",
   "status": "completed",
   "request_sha256": "115aaf3d18604071cc6c2763cb31e2e3b4442e8079e70722d18d182758381d73",
   "attempts": 1
  }
 },
 "injection_findings": [],
 "models": [
  {
   "step": "plan",
   "provider": "mock",
   "model": "mock-fast",
   "prompt_version": "meridian-pa-plan-v1",
   "input_tokens": 1455,
   "output_tokens": 220,
   "cost_usd": 0.0002555
  },
  {
   "step": "synthesize",
   "provider": "mock",
   "model": "mock-frontier",
   "prompt_version": "meridian-pa-synth-v1",
   "input_tokens": 3467,
   "output_tokens": 837,
   "cost_usd": 0.030608
  }
 ],
 "checkpoints": [
  {
   "seq": 1,
   "step": "authorize",
   "state": "PENDING",
   "status": "completed",
   "finished_at": "2026-12-23T19:36:39.589520+00:00",
   "approver": null,
   "redactions": 0,
   "seal": "641ca1cbd955e171f4cbafa0b8dea6a8d36328728319660698f582c6ab41a947"
  },
  {
   "seq": 2,
   "step": "plan",
   "state": "PLANNING",
   "status": "completed",
   "finished_at": "2026-12-23T19:36:39.976288+00:00",
   "approver": null,
   "redactions": 0,
   "seal": "cd428470519e300f24af64045b44717645058313f3349d64175f873e6c1d0b17"
  },
  {
   "seq": 3,
   "step": "retrieve",
   "state": "RETRIEVING",
   "status": "completed",
   "finished_at": "2026-12-23T19:36:40.008322+00:00",
   "approver": null,
   "redactions": 0,
   "seal": "74559b8e35f214922c6643eb98bf7538ebcab98ce894cff31d893929280a84fd"
  },
  {
   "seq": 4,
   "step": "tool:0:get_encounter",
   "state": "TOOL_EXECUTION",
   "status": "completed",
   "finished_at": "2026-12-23T19:36:40.033422+00:00",
   "approver": null,
   "redactions": 1,
   "seal": "3326e345092e71d1bbda0d41152fc36a1206ded7621af73cb7b168a4a02d90dd"
  },
  {
   "seq": 5,
   "step": "tool:1:get_coverage",
   "state": "TOOL_EXECUTION",
   "status": "completed",
   "finished_at": "2026-12-23T19:36:40.040423+00:00",
   "approver": null,
   "redactions": 0,
   "seal": "a638d224e44973e5c55699ef70031e2ce457916486860b78a47354afbff95988"
  },
  {
   "seq": 6,
   "step": "synthesize",
   "state": "TOOL_EXECUTION",
   "status": "completed",
   "finished_at": "2026-12-23T19:36:42.834743+00:00",
   "approver": null,
   "redactions": 0,
   "seal": "31339aeaabbcc3377467da7feac7eb893efe241c2ede2361d94e1f654b313609"
  },
  {
   "seq": 7,
   "step": "policy",
   "state": "POLICY_CHECK",
   "status": "completed",
   "finished_at": "2026-12-23T19:36:42.842725+00:00",
   "approver": null,
   "redactions": 0,
   "seal": "9e2cf214662da52a3273a65cbda0790947feb1a94df37c8afdd7a7255630c881"
  },
  {
   "seq": 8,
   "step": "approval_decision",
   "state": "AWAITING_APPROVAL",
   "status": "completed",
   "finished_at": "2026-12-23T19:36:43.562095+00:00",
   "approver": "u-md-01",
   "redactions": 0,
   "seal": "7357217372974e1f4202c3df11b0e9bd3f50e6c98e5264b332001e5782dabd4a"
  },
  {
   "seq": 9,
   "step": "commit",
   "state": "RESUMING",
   "status": "completed",
   "finished_at": "2026-12-23T19:36:43.585791+00:00",
   "approver": "u-md-01",
   "redactions": 0,
   "seal": "21a6780cd7e96e4add814bb26b5007ec3b1901d9c51d036957b83a3aadcd0990"
  }
 ],
 "audit_trail": [
  {
   "at": "2026-12-23T19:36:39.578664+00:00",
   "actor": "u-clm-01",
   "action": "run.created",
   "details": {
    "workflow": "prior_auth_review",
    "router_mode": "routed",
    "pii_redactions": 0
   }
  },
  {
   "at": "2026-12-23T19:36:42.844725+00:00",
   "actor": "system",
   "action": "approval.requested",
   "details": {
    "decision": "REQUIRE_APPROVAL",
    "reasons": [
     "Prior authorizations above $500.00 require Medical Director approval (Prior Authorization Policy v2.0, section 2)."
    ],
    "matched_rules": [
     "authorization-above-auto-threshold"
    ],
    "config_version": "2025.12.2",
    "config_hash": "0662735b5e9f3ab8dbd4a2438ba5a90ff7d53eee584f41e8c1851b5017bdfaee",
    "approval_id": "8aa5009b-a335-5183-87b0-993f574c6b63"
   }
  },
  {
   "at": "2026-12-23T19:36:43.564102+00:00",
   "actor": "u-md-01",
   "action": "approval.decided",
   "details": {
    "approval_id": "8aa5009b-a335-5183-87b0-993f574c6b63",
    "decision": "approve",
    "channel": "api",
    "approver_role": "medical_director"
   }
  },
  {
   "at": "2026-12-23T19:36:43.586974+00:00",
   "actor": "u-md-01",
   "action": "action.executed",
   "details": {
    "tool": "approve_prior_auth",
    "replayed": false,
    "reconciled": false
   }
  }
 ],
 "personal_data": {
  "shown_as": "vault tokens, for every reader",
  "values_by_type": {
   "NAME": 1
  },
  "replaced_on_entry": 1,
  "replaced_on_export": 0
 },
 "integrity": {
  "checkpoints": {
   "status": "intact",
   "steps": 9,
   "broken_at": null
  },
  "checksum": "c9c2e835f13719148b0db0780fa9298866f097f580593910a97b87706a58c472",
  "checksum_rule": "SHA-256 over the canonical JSON (keys sorted, no whitespace, UTF-8) of every member except `integrity`"
 }
}
```
