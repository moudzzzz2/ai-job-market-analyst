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
const getToken = () => (token ??= fetch("/api/v1/session").then((r) => r.json()).then((j) => j.token as string));

export async function api<T>(path: string, init: { method?: string; body?: unknown; headers?: Record<string, string> } = {}): Promise<T> {
  const method = init.method ?? "GET";
  const headers: Record<string, string> = { ...(init.headers ?? {}) };
  if (method !== "GET") {
    headers["x-jma-token"] = await getToken();
    headers["content-type"] = "application/json";
  }
  const r = await fetch(`/api/v1${path}`, { method, headers, body: init.body === undefined ? undefined : JSON.stringify(init.body) });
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
