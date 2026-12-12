export interface Ready {
  ready: boolean;
  checks: Record<string, boolean>;
  schema_version: number;
  app_version: string;
  capabilities: { openrouter: { status: "ok" | "no_key" } };
}

export interface ApiError { code: string; message: string; request_id: string; retry: string }

export class ApiFailure extends Error {
  constructor(public status: number, public error: ApiError | null) {
    super(error?.message ?? `HTTP ${status}`);
  }
}

let token: Promise<string> | null = null;
const getToken = () => (token ??= fetch("/api/v1/session").then((r) => r.json()).then((j) => j.token as string).catch((e) => { token = null; throw e; }));

export async function api<T>(path: string, init: { method?: string; body?: unknown; headers?: Record<string, string> } = {}): Promise<T> {
  const method = init.method ?? "GET";
  const headers: Record<string, string> = { ...(init.headers ?? {}) };
  if (method !== "GET") {
    headers["x-jma-token"] = await getToken();
    headers["content-type"] = "application/json";
  }
  const send = () => fetch(`/api/v1${path}`, { method, headers, body: init.body === undefined ? undefined : JSON.stringify(init.body) });
  let r = await send();
  if (r.status === 403 && method !== "GET") { // the app may have restarted: fetch a fresh token once
    token = null; headers["x-jma-token"] = await getToken(); r = await send();
  }
  const data = await r.json().catch(() => null);
  if (!r.ok) throw new ApiFailure(r.status, data?.error ?? null);
  return data as T;
}

export async function getReady(): Promise<Ready> {
  // /ready returns 503 with the same body when not ready, so parse either way.
  const r = await fetch("/api/v1/ready");
  const body = (await r.json()) as Ready;
  if (!body || !("checks" in body)) throw new Error(`unexpected response ${r.status}`);
  return body;
}

export interface Board {
  id: number; provider: string; site: string; employer: string; hq_country: string | null;
  last_attempt_at: string | null; last_success_at: string | null; last_status: string | null;
  last_error: string | null; active_jobs: number; stale: boolean; origin: string;
}
export interface BoardRun { board_id: number; employer: string; status: string; counts: Record<string, number> | null; error: string | null }
export interface Run { id: number; status: string; boards: BoardRun[] }
export interface JobItem { id: number; employer: string; title: string; locations: string[] }
export interface JobList { count: number; items: JobItem[]; next_cursor: number | null }
export interface Segment { text: string; skill?: string; level?: string; evidence_id?: number }
export interface JobDetail {
  id: number; title: string; employer: string; active: boolean; url: string | null; version_no: number;
  fetched_at: string; published_at: string | null; locations: string[]; user_maintained: boolean;
  sections: { id: number; heading: string; kind: string; segments: Segment[] }[];
  skills: { evidence_id: number; skill: string; level: string; quote: string; section_id: number }[];
  sources: Source[]; meta: Record<string, string>;
}
export interface ImportPreview {
  normalized: Record<string, string>; preview_hash: string; skills: string[]; sections: string[];
  duplicates: { job_id: number; title: string; employer: string }[]; label: string;
}

export interface Source { id: number; provider: string; site: string; url: string | null; active: boolean; user_maintained: boolean; first_seen: string; last_seen: string; requisition_id: string | null }
export interface MergeCandidate { id: number; reason: string; employer: string; a_id: number; a_title: string; b_id: number; b_title: string; a_sources: Source[]; b_sources: Source[]; a_locations: string[]; b_locations: string[] }
export interface TestResult { ok: boolean; provider: string; site: string; region: string; error?: string; postings?: number; complete?: boolean; note?: string | null; sample_titles?: string[]; employer_guess?: string | null }

export const errMsg = (e: unknown) => (e instanceof ApiFailure ? e.message : "Cannot reach the local service.");

export interface Filters { roles: string[]; countries: string[]; presets: string[]; seniority: string[]; arrangement: string[]; remote: string; snapshot_id: number | null }
export interface Coverage {
  filters: Filters; snapshot_id: number | null; as_of: string; in_scope_jobs: number; analyzable_jobs: number;
  excluded_missing_description: number; employers_in_scope: number; employers_analyzable: number;
  published_range: (string | null)[]; refreshed_range: (string | null)[]; version_fetched_range: (string | null)[];
  stale_boards: { board_id: number; employer: string; status: string | null; last_success_at: string | null }[];
  sparse: boolean; sparse_thresholds: { min_jobs: number; min_employers: number }; withhold_recommendation: boolean;
  unlocated_jobs?: number; remote_eligible_only_jobs?: number; geo_version: string; taxonomy_version: string;
}
export interface SkillRow {
  skill: string; required: number; preferred: number; mentioned: number; any: number; negated_only: number;
  share_required: number; share_any: number; employers_any: number; employers_required: number; employers_preferred: number;
  top_employer: string; top_employer_jobs: number;
}
export interface Skills { coverage: Coverage; denominator: number; skills: SkillRow[]; ranked_recommendation_withheld: boolean }
export interface CohortJob { job_id: number; version_id: number; employer: string; title: string }
export interface Compare { a: Coverage; b: Coverage; overlap_jobs: number; notes: string[];
  skills: { skill: string; a: SkillRow; b: SkillRow }[] }
export interface Snapshot { id: number; created_at: string; kind: string; job_count: number }
export interface Geo { presets: Record<string, { label: string; countries: string[] }>; role_taxonomy: { families: string[]; seniority: string[] } }
export interface Trend { available: boolean; reason?: string; [k: string]: unknown }

export interface Fact { id: string; label: string; count: number; of: number; share_pct: number | null; employers: number; period: string; kind: string; job_ids: number[]; diff_pp?: number }
export interface Quote { passage_id: string; job_id: number; version_id: number; employer: string; quote: string; wording: string }
export interface Action { skill: string; exercise: string; completion_test: string; label: string; fact_ids: string[]; passage_ids: string[] }
export interface Answer {
  intent: string; snapshot_id: number; filters: Filters; measured_demand: Fact[]; employer_quotes: Quote[];
  interpretation: { text: string; fact_ids: string[]; passage_ids: string[] }[]; study_actions: Action[];
  coverage_note: { analyzable: number; in_scope: number; employers: number } | null; limitations: string;
  scope_notes: string[]; unfinished: string[]; agents: { agent: string; calls: number; cost_micro: number; model_id: string }[];
  calls_used: number; cost_micro: number;
}
export interface Operation {
  operation_id: number; kind: string; status: string; snapshot_id: number; question: string; intent: string | null;
  clarification: string | null; error: string | null; created_at: string; result: Answer | null;
  calls_used: number; max_calls: number; uncertain_charges: Charge[]; completed_stages: string[];
}
export interface Charge { id: number; operation_id: number; step_key: string; est_micro: number }
export interface AiSettings {
  revision: number; enabled: boolean; daily_limit_micro: number; timezone: string; model_id: string | null;
  model: { id: string; name: string; prompt_umtok: number; completion_umtok: number } | null; day: string;
  allowance: { spent: number; held: number; unresolved: number }; unresolved_charges: Charge[];
  openrouter: { key_configured: boolean }; catalog: { models: number; fetched_at: string | null }; max_calls_per_question: number;
}
export interface ModelInfo { id: string; name: string; prompt_umtok: number; completion_umtok: number; context_length: number }
export interface StudyTask {
  id: number; operation_id: number; skill: string; exercise: string; completion_test: string; label: string; question: string;
  facts: Fact[]; quotes: Quote[]; status: "todo" | "doing" | "done"; note: string; snapshot_id: number; created_at: string;
}
export interface Suggestion { id: number; field: string; job_id: number; title: string; employer: string; proposal: Record<string, unknown> & { quote?: string; family?: string; seniority?: string; reason?: string; proposals?: { skill: string; level: string; sentence: string; quote: string }[] } }
export const usd = (micro: number) => `$${(micro / 1_000_000).toFixed(micro < 10_000 ? 4 : 2)}`;

export interface BackupItem { file: string; created_at: string; size_bytes: number; schema_version: number; app_version: string; counts: Record<string, number>; sha256: string; path?: string }
export interface Drill { ok: boolean; kind: string; at: string; error?: string; counts?: Record<string, number> }
export interface Diagnostics {
  app_version: string; schema_version: number; latest_schema: number; sqlite_version: string; fts5: boolean;
  worker: { enabled: boolean; heartbeat_age_s: number | null }; queue: Record<string, number>;
  boards: { employer: string; provider: string; last_status: string | null; last_success_at: string | null }[];
  counts: Record<string, number>; database_bytes: number; retrieval_ms: number;
  agent_latency: { node: string; calls: number; avg_ms: number; max_ms: number }[]; unresolved_charges: number;
  integrity: { ok: boolean; integrity: boolean; foreign_keys: boolean; fts: boolean };
  last_backup: BackupItem | null; last_restore_drill: Drill | null;
}
