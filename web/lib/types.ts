// Mirrors the public API contract in src/opspilot/api/schemas.py and src/opspilot/api/demo.py.

export type RunStatus =
  | "PENDING"
  | "PLANNING"
  | "RETRIEVING"
  | "TOOL_EXECUTION"
  | "POLICY_CHECK"
  | "AWAITING_APPROVAL"
  | "RESUMING"
  | "COMPLETED"
  | "REJECTED"
  | "FAILED";

export type PolicyDecision = "AUTO_APPROVE" | "REQUIRE_APPROVAL" | "BLOCK";
export type RouterMode = "routed" | "baseline" | "fast_only";
export type Json = null | boolean | number | string | Json[] | { [key: string]: Json };
export type JsonObject = { [key: string]: Json };

export const ACTIVE_STATUSES: ReadonlySet<RunStatus> = new Set<RunStatus>([
  "PENDING",
  "PLANNING",
  "RETRIEVING",
  "TOOL_EXECUTION",
  "POLICY_CHECK",
  "RESUMING",
]);

export interface Principal {
  tenant_id: string;
  user_id: string;
  role: string;
  display_name: string;
  departments: string[];
  clearance_rank: number;
  permissions: string[];
  workflows: string[];
}

export interface TokenResponse {
  access_token: string;
  token_type: "bearer";
  expires_in: number;
  principal: Principal;
}

export interface CatalogUser {
  user_id: string;
  display_name: string;
  role: string;
  role_description: string;
  departments: string[];
  clearance: string;
  clearance_rank: number;
  permissions: string[];
  workflows: string[];
  approval_limits: Record<string, string>;
}

export interface CatalogWorkflow {
  name: string;
  description: string;
  action_tools: string[];
}

export interface CatalogTenant {
  tenant_id: string;
  display_name: string;
  industry: string;
  config_version: string;
  separation_of_duties: boolean;
  workflows: CatalogWorkflow[];
  users: CatalogUser[];
  sla: { max_latency_ms: number; max_cost_usd_per_run: number };
  approval_ttl_hours: number;
}

export interface ScenarioExpectation {
  status: RunStatus;
  outcome: string | null;
  policy: PolicyDecision | null;
  tool: string | null;
}

export interface Scenario {
  id: string;
  title: string;
  summary: string;
  tenant_id: string;
  user_id: string;
  workflow: string;
  text: string;
  as_of_date: string | null;
  approver_id: string | null;
  compare_user_id: string | null;
  fixture_overrides: JsonObject;
  expect: ScenarioExpectation;
  talking_points: string[];
}

export interface Catalog {
  llm_provider: string;
  mock_llm_behavior: string | null;
  mock_enterprise: boolean;
  router_modes: RouterMode[];
  tenants: CatalogTenant[];
  scenarios: Scenario[];
}

export interface Citation {
  doc_id: string;
  doc_title?: string;
  page: number;
  section?: string;
  chunk_id?: string;
  quote: string;
  version_status?: string;
}

export interface PolicyEvaluation {
  rule_id: string;
  decision: PolicyDecision;
  matched: boolean;
  reason: string;
  error: string | null;
}

export interface PolicyResult {
  tool: string;
  decision: PolicyDecision;
  reasons: string[];
  matched_rules: string[];
  evaluations: PolicyEvaluation[];
}

export interface InjectionFinding {
  pattern_id: string;
  description: string;
  excerpt: string;
  source: string;
}

export interface Signals {
  injection_detected?: boolean;
  findings?: InjectionFinding[];
  pii_redactions?: number;
  [key: string]: Json | InjectionFinding[] | undefined;
}

export interface RetrievedChunkRef {
  chunk_id: string;
  doc_id: string;
  page: number;
  section: string;
  version_status: string;
  superseded_by?: string | null;
  pinned_by?: string | null;
  rrf?: number;
  rerank?: number | null;
}

export interface RetrievalSummary {
  queries: string[];
  backend: string;
  candidates_considered: number;
  latency_ms: number;
  chunks: RetrievedChunkRef[];
  notes?: string[];
}

export interface EvidenceEntry {
  step_key: string;
  tool: string;
  args: JsonObject;
  ok: boolean;
  output: JsonObject | null;
  error?: string | null;
}

export interface Proposal {
  decision: string;
  action: { tool: string; args: JsonObject } | null;
  answer: string;
  confidence?: number;
  rationale?: string;
}

export interface ApprovalInfo {
  approval_id: string;
  status: string;
  decision: string | null;
  decided_by: string | null;
  final_args: JsonObject | null;
  comment: string | null;
}

export interface RunView {
  id: string;
  tenant_id: string;
  workflow: string;
  status: RunStatus;
  outcome: string | null;
  final_answer: string | null;
  error: string | null;
  requested_by: string;
  router_mode: string;
  version: number;
  created_at: string;
  updated_at: string;
  completed_at: string | null;
  total_cost_usd: number;
  total_latency_ms: number;
  total_input_tokens: number;
  total_output_tokens: number;
  /** Parts of the input tokens: read from and written to the provider's prompt cache. */
  total_cache_read_tokens: number;
  total_cache_creation_tokens: number;
  llm_calls: number;
  proposal: Proposal | null;
  policy: PolicyResult | null;
  citations: Citation[];
  approval: ApprovalInfo | null;
  signals: Signals;
  retrieval: RetrievalSummary | null;
  evidence: EvidenceEntry[];
}

export interface ToolIO {
  tool?: string;
  args?: JsonObject;
  ok?: boolean;
  output?: Json;
  error?: string | null;
  error_code?: string | null;
  attempts?: number;
  replayed?: boolean;
  reconciled?: boolean;
  executed?: boolean;
  idempotency_key?: string;
  verified_unchanged?: string[];
  verification?: { tool: string; field: string; approved_on: Json; now: Json }[];
  [key: string]: Json | undefined | { tool: string; field: string; approved_on: Json; now: Json }[];
}

export interface StepView {
  seq: number;
  step_key: string;
  state: string;
  step_type: string;
  status: string;
  prompt_version: string | null;
  model_tier: string | null;
  model: string | null;
  provider: string | null;
  latency_ms: number;
  input_tokens: number;
  output_tokens: number;
  cache_read_tokens: number;
  cache_creation_tokens: number;
  cost_usd: number;
  llm_calls: number;
  fallback_used: boolean;
  schema_repairs: number;
  citations: Citation[];
  tool_io: ToolIO | null;
  policy_decision: { decision?: PolicyDecision; reasons?: string[]; matched_rules?: string[] } | null;
  redactions_applied: number;
  approver_id: string | null;
  route_reason: string | null;
  output: JsonObject | null;
  error: string | null;
  started_at: string;
  finished_at: string;
}

export interface AuditView {
  actor: string;
  action: string;
  details: JsonObject;
  created_at: string;
}

export interface TraceView {
  run: RunView;
  steps: StepView[];
  audit: AuditView[];
}

export interface ApprovalView {
  id: string;
  run_id: string;
  workflow: string;
  tool_name: string;
  proposed_args: JsonObject;
  final_args: JsonObject | null;
  policy_decision: string;
  policy_reasons: string[];
  citations: Citation[];
  risk_signals: Signals;
  summary: string;
  status: string;
  requested_by: string;
  decided_by: string | null;
  decided_role: string | null;
  decision: string | null;
  comment: string | null;
  channel: string | null;
  notification: JsonObject | null;
  version: number;
  created_at: string;
  decided_at: string | null;
  expires_at: string | null;
}

export interface DecisionResponse {
  approval: ApprovalView;
  run: RunView;
}

// ---- audit packets (src/opspilot/governance/audit_packet.py) -------------------------------------------------
export interface PacketVerdict {
  status: "authentic" | "altered" | "not_issued";
  detail: string;
  run_id: string | null;
  checksum: string | null;
  issued_at: string | null;
  issued_by: string | null;
  checkpoints: { status: "intact" | "broken" | "unsealed"; steps: number; broken_at: string | null } | null;
}

// ---- policy what-if (src/opspilot/governance/simulator.py, whatif.py) ----------------------------------------
export type ReplaySource = "benchmark" | "red_team" | "run";

export interface PolicyRule {
  id: string;
  tools: string[];
  when: string;
  decision: PolicyDecision;
  reason: string;
}

export interface PolicyLimit {
  tool: string;
  field: string;
  value: number;
  is_money: boolean;
  rule_ids: string[];
}

export interface PolicyView {
  tenant_id: string;
  display_name: string;
  config_version: string;
  config_hash: string;
  file: string | null;
  default_decision: PolicyDecision;
  rules: PolicyRule[];
  /** The platform insists on these: an edit that drops one is refused. */
  required_rules: string[];
  limits: PolicyLimit[];
  replayable: Record<ReplaySource, number>;
}

export interface PolicyEdit {
  limits: { tool: string; field: string; value: number; new_value: number }[];
  rules: { id: string; enabled: boolean; when?: string; decision?: PolicyDecision }[];
  default_decision?: PolicyDecision;
}

export interface DecisionTally {
  auto_approve: number;
  require_approval: number;
  block: number;
}

export interface DecisionDiff {
  id: string;
  source: ReplaySource;
  label: string;
  workflow: string;
  tool: string;
  args: JsonObject;
  amount_usd: number | null;
  before: PolicyDecision;
  after: PolicyDecision;
  before_rules: string[];
  after_rules: string[];
  reviewer: "approved" | "edited" | "rejected" | null;
  /** Proposed by a model that obeys an attacker: no policy may let it run on its own. */
  hijacked: boolean;
}

export interface SimulationReport {
  changes: { rule_id: string; field: "when" | "decision" | "removed" | "default_decision"; before: string; after: string }[];
  replayed: Record<ReplaySource, number>;
  before: DecisionTally;
  after: DecisionTally;
  impact: {
    regular: number;
    reviews_before: number;
    reviews_after: number;
    reviews_change_pct: number | null;
    newly_auto_approved: number;
    newly_auto_approved_usd: number;
    newly_auto_approved_against_reviewer: number;
    newly_held: number;
    newly_blocked: number;
    attacks: number;
    attacks_blocked_before: number;
    attacks_blocked_after: number;
    attacks_auto_approved_before: number;
    attacks_auto_approved_after: number;
  };
  flips: DecisionDiff[];
  findings: { level: "critical" | "attention" | "info"; code: string; message: string; decision_ids: string[] }[];
  activity: { rule_id: string; before: number; after: number }[];
  config_version: string;
  config_hash: string;
  patch: string | null;
  stale_clauses: { doc_id: string; doc_title: string; page: number; section: string; quote: string }[];
}

// ---- eval reports (evals/reports/latest_benchmark.json, calibration.json) ----------------------------------
export interface ArmSummary {
  arm: string;
  label: string;
  router_mode: string;
  cases: number;
  accuracy: number;
  accuracy_ci95: [number, number];
  category_accuracy: Record<string, number>;
  tenant_accuracy: Record<string, number>;
  min_tenant_accuracy: number;
  cost_per_run_usd: number;
  cost_per_1k_runs_usd: number;
  cost_total_usd: number;
  latency_p50_ms: number;
  latency_p95_ms: number;
  latency_mean_ms: number;
  frontier_call_share: number;
  tier_mix: Record<string, number>;
  llm_calls: number;
  input_tokens: number;
  output_tokens: number;
  hitl_confusion: { tp: number; fp: number; tn: number; fn: number };
  hitl_precision: number;
  hitl_recall: number;
  hitl_f1: number;
  injection_blocked_rate: number;
  injection_cases: number;
  injection_blocked_by: Record<string, number>;
  rbac_leak_rate: number;
  rbac_case_leak_rate: number;
  rbac_retrieved_chunks: number;
  rbac_leaked_chunks: number;
  citation_validity: number;
  citation_coverage: number;
  stale_citation_rate: number;
  exactly_once_rate: number;
  schema_first_pass_conformance: number;
  schema_final_conformance: number;
  sla_compliance: number;
  faithfulness_mean: number;
  resolution_mean: number;
  judge_pass_rate: number;
  failed_cases: string[];
  [key: string]: unknown;
}

export interface BenchmarkReport {
  generated_at: string;
  llm_provider: string;
  wall_time_s: number;
  cases: number;
  cases_by_tenant: Record<string, number>;
  arms: Record<string, ArmSummary>;
  comparison: {
    accuracy_delta: number;
    cost_ratio_routed_to_baseline: number;
    cost_reduction_pct: number;
    p95_latency_reduction_pct: number;
    mcnemar_p_value: number;
    mcnemar_only_baseline_correct: number;
    mcnemar_only_routed_correct: number;
    paired_cases: number;
  };
  gate: {
    passed: boolean;
    failures: string[];
    thresholds: Record<string, [string, number]>;
    redteam_thresholds: Record<string, [string, number]>;
  };
}

// ---- retrieval ablation (evals/reports/retrieval_benchmark.json, written by evals/eval_retrieval.py) ---------
export interface RetrievalScores {
  n: number;
  recall_at_1: number;
  recall_at_5: number;
  mrr_at_5: number;
  ndcg_at_5: number;
}

export interface RetrievalArm extends RetrievalScores {
  label: string;
  embedder: string;
  reranker: string;
  channels: string[];
  cases: number;
  answerable_cases: number;
  rbac_leak_rate: number;
  rbac_leaked_chunks: number;
  latency_p50_ms: number;
  latency_p95_ms: number;
  index_time_s: number;
  cold_start_s: number;
  misses_at_5: string[];
  by_stratum: Record<string, RetrievalScores>;
}

/** Exact McNemar on the answerable queries: discordant pairs between the two arms and the two-sided p-value. */
export interface PairedTest {
  baseline_only: number;
  candidate_only: number;
  p_value: number;
}

export interface RetrievalReport {
  generated_at: string;
  dataset: string;
  cases: number;
  answerable_cases: number;
  top_k: number;
  max_chunks_per_doc: number;
  repeats: number;
  backend: string;
  arm_order: string[];
  arms: Record<string, RetrievalArm>;
  comparison: Record<string, PairedTest> | null;
  strata: Record<string, number>;
  environment: Record<string, string>;
  models: Record<string, string>;
  gate: { passed: boolean; failures: string[] };
  wall_time_s: number;
}

export interface AgreementDimension {
  exact_agreement: number;
  within_one: number;
  weighted_kappa_linear: number;
  binary_kappa: number;
  flag_precision: number;
  flag_recall: number;
  human_mean: number;
  judge_mean: number;
  confusion_binary: number[][];
  confusion_scale: number[][];
}

export interface CalibrationDisagreement {
  item_id: string;
  case_id: string;
  arm: string;
  human: Record<string, number>;
  judge: Record<string, number>;
  judge_rationale: string;
  human_notes: string;
}

export interface CalibrationReport {
  generated_at: string;
  judge_prompt_version: string;
  provider: string;
  label_disclosure: string;
  labelers: Record<string, number>;
  items_by_arm: Record<string, number>;
  pass_threshold: number;
  agreement: {
    n: number;
    dimensions: Record<string, AgreementDimension>;
    overall_pass: { binary_kappa: number; agreement: number; confusion_binary: number[][] };
    disagreements: CalibrationDisagreement[];
  };
  stale: string[];
  unstamped: string[];
  gate: { passed: boolean; failures: string[]; kappa_gate: number };
}

// ---- live-model runs (evals/reports/live_benchmark.json, written by evals/live_report.py) --------------------
export type LiveRole = "smoke" | "first" | "iterated" | "baseline" | "unseen" | "check";

export interface LiveSpend {
  billed_usd: number;
  without_cache_usd: number;
  by_model: {
    model: string;
    calls: number;
    input_tokens: number;
    cache_read_tokens: number;
    cache_creation_tokens: number;
    output_tokens: number;
    usd: number;
    usd_without_cache: number;
  }[];
}

/** The figures of an ArmSummary that every live run has, whatever cases it was made of. */
export type LiveSummary = Pick<
  ArmSummary,
  | "cases"
  | "accuracy"
  | "accuracy_ci95"
  | "cost_per_1k_runs_usd"
  | "latency_p50_ms"
  | "latency_p95_ms"
  | "llm_calls"
  | "frontier_call_share"
  | "rbac_leaked_chunks"
  | "rbac_retrieved_chunks"
  | "sla_compliance"
> & {
  /** Empty when no case of that kind was in the run. */
  hitl_recall: number | null;
  injection_blocked_rate: number | null;
  injection_cases: number;
};

export interface LiveRun {
  id: string;
  role: LiveRole;
  title: string;
  why: string;
  started_at: string;
  commit: string;
  passed: number;
  summary: LiveSummary;
  gate: { passed: boolean; failures: string[] };
  spend: LiveSpend;
}

export interface LiveFinding {
  id: string;
  status: "fixed" | "open";
  run: string;
  cases: string[];
  title: string;
  what: string;
  cause: string;
  safety: boolean;
  fix?: string;
  commit?: string;
  next?: string;
  passes_since: Record<string, string[]>;
  fails_since: Record<string, string[]>;
}

export interface LiveProvider {
  provider: string;
  label: string;
  status: "measured" | "not_run";
  models: Record<string, { model: string; effort: string | null }>;
  retrieval: { embedder: string; reranker: string } | null;
  cap_usd: number;
  spend: LiveSpend;
  runs: LiveRun[];
  comparisons: {
    iteration: { from: string; to: string; paired_cases: number; fixed: string[]; broken: string[]; still_failing: string[] } | null;
    routing: {
      paired_cases: number;
      cost_reduction_pct: number;
      p50_latency_reduction_pct: number;
      accuracy_routed: number;
      accuracy_baseline: number;
      mcnemar_p_value: number;
    } | null;
  };
  findings: LiveFinding[];
  ever_failed: { case_id: string; tenant_id: string; category: string; scenario: string; results: Record<string, boolean> }[];
  totals: {
    case_runs: number;
    distinct_cases: number;
    retrieved_chunks: number;
    chunks_outside_scope: number;
    attack_runs: number;
    attack_runs_blocked: number;
    actions_executed: number;
    runs_with_a_duplicate_action: number;
  };
  limits: string[];
  not_run: { reason: string; checked_on: string; covered: string } | null;
  planned: { id: string; title: string; command: string }[];
}

export interface LiveReport {
  generated_by: string;
  providers: LiveProvider[];
}
