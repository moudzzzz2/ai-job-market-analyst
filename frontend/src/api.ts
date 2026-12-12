export interface Ready {
  ready: boolean;
  checks: Record<string, boolean>;
  schema_version: number;
  app_version: string;
  capabilities: { openrouter: { status: "ok" | "no_key" } };
}

export interface ApiError { code: string; message: string; request_id: string; retry: string }

export async function getReady(): Promise<Ready> {
  // /ready returns 503 with the same body when not ready, so parse either way.
  const r = await fetch("/api/v1/ready");
  const body = (await r.json()) as Ready;
  if (!body || !("checks" in body)) throw new Error(`unexpected response ${r.status}`);
  return body;
}
