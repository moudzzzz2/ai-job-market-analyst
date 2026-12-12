import { useCallback, useEffect, useRef, useState } from "react";
import { Link } from "react-router-dom";
import { api, ApiFailure, getReady, type Board, type ImportPreview, type Ready, type Run, type TestResult } from "./api";

const when = (s: string | null) => (s ? new Date(s).toLocaleString() : "never");
const errText = (e: unknown) => (e instanceof ApiFailure ? `${e.message}${e.error ? ` (request ${e.error.request_id})` : ""}` : "Cannot reach the local service.");

function Status() {
  const [ready, setReady] = useState<Ready | null>(null);
  const [offline, setOffline] = useState(false);
  useEffect(() => { getReady().then(setReady).catch(() => setOffline(true)); }, []);
  if (offline) return <p role="alert">Cannot reach the local service. Restart with <code>jma start</code>.</p>;
  if (!ready) return <p>Loading…</p>;
  const ai = ready.capabilities.openrouter.status;
  return (
    <p>
      Service {ready.ready ? "ready" : "NOT ready"} · schema v{ready.schema_version} ·{" "}
      {ai === "ok" ? "AI: OpenRouter key found." : "AI: no OpenRouter key. Collecting, searching and counting work without one."}
    </p>
  );
}

function Boards({ onChanged }: { onChanged: () => void }) {
  const [boards, setBoards] = useState<Board[] | null>(null);
  const [run, setRun] = useState<Run | null>(null);
  const [msg, setMsg] = useState<string | null>(null);
  const [url, setUrl] = useState("");
  const [employer, setEmployer] = useState("");
  const timer = useRef<number | null>(null);
  const [test, setTest] = useState<TestResult | null>(null);
  const [testing, setTesting] = useState(false);

  const load = useCallback(() => api<{ items: Board[] }>("/boards").then((r) => setBoards(r.items)).catch((e) => setMsg(errText(e))), []);
  useEffect(() => { load(); return () => { if (timer.current) window.clearTimeout(timer.current); }; }, [load]);
  useEffect(() => { const saved = sessionStorage.getItem("jma-run"); if (saved) poll(Number(saved)); }, []); // eslint-disable-line react-hooks/exhaustive-deps

  const poll = useCallback((id: number) => {
    api<Run>(`/runs/${id}`).then((r) => {
      setRun(r);
      if (r.status === "queued" || r.status === "running") { sessionStorage.setItem("jma-run", String(id)); timer.current = window.setTimeout(() => poll(id), 1000); }
      else { sessionStorage.removeItem("jma-run"); load(); onChanged(); }
    }).catch((e) => { setMsg(`${errText(e)} Retrying…`); timer.current = window.setTimeout(() => poll(id), 2000); });
  }, [load, onChanged]);

  const refresh = async (ids?: number[]) => {
    setMsg(null);
    try {
      const r = await api<{ run_id: number }>("/refresh", { method: "POST", body: { board_ids: ids ?? null } });
      poll(r.run_id);
    } catch (e) { setMsg(errText(e)); }
  };

  const runTest = async () => {
    setMsg(null); setTest(null); setTesting(true);
    try { setTest(await api<TestResult>("/boards/test", { method: "POST", body: { url } })); }
    catch (e) { setMsg(errText(e)); }
    finally { setTesting(false); }
  };

  const add = async (ev: React.FormEvent) => {
    ev.preventDefault();
    setMsg(null);
    try {
      const r = await api<{ created: boolean }>("/boards", { method: "POST", body: { url, employer: employer || null } });
      setMsg(r.created ? "Board added. Refresh to collect its listings." : "That board is already tracked.");
      setUrl(""); setEmployer(""); load();
    } catch (e) { setMsg(errText(e)); }
  };

  const busy = run?.status === "queued" || run?.status === "running";
  return (
    <section aria-labelledby="h-boards">
      <h2 id="h-boards">Employer boards</h2>
      <p>Refreshing collects public listings only. It makes no AI calls and costs nothing.</p>
      <button onClick={() => refresh()} disabled={busy}>{busy ? "Refreshing…" : "Refresh all boards"}</button>
      <div role="status" aria-live="polite">
        {run && <p>Run {run.id}: <strong>{run.status}</strong>{run.boards.map((b) => (
          <span key={b.board_id} className="chip">{b.employer}: {b.status}{b.counts ? ` (+${b.counts.new} new, ${b.counts.merged} merged, ${b.counts.changed} changed, ${b.counts.inactive} closed)` : ""}{b.error ? ` — ${b.error}` : ""}</span>
        ))}</p>}
        {msg && <p>{msg}</p>}
      </div>
      {!boards ? <p>Loading boards…</p> : (
        <table>
          <caption className="sr-only">Tracked employer boards</caption>
          <thead><tr><th>Employer</th><th>Provider</th><th>HQ</th><th>Active listings</th><th>Last successful sync</th><th>Status</th><th></th></tr></thead>
          <tbody>{boards.map((b) => (
            <tr key={b.id}>
              <td>{b.employer}</td><td>{b.provider}/{b.site}</td><td>{b.hq_country ?? "—"}</td>
              <td>{b.active_jobs > 0 ? <Link to={`/jobs?board_id=${b.id}`}>{b.active_jobs}</Link> : b.active_jobs}</td>
              <td>{when(b.last_success_at)}</td>
              <td>{b.stale ? <span title={b.last_error ?? ""}>STALE ({b.last_status}) — showing last good data{b.last_error ? `: ${b.last_error}` : ""}</span> : b.last_status ?? "not refreshed yet"}</td>
              <td><button onClick={() => refresh([b.id])} disabled={busy}>Retry / refresh</button></td>
            </tr>))}</tbody>
        </table>
      )}
      <form onSubmit={add}>
        <h3>Add a board</h3>
        <label>Careers-board link <input value={url} onChange={(e) => setUrl(e.target.value)} placeholder="https://boards.greenhouse.io/company" required size={44} /></label>{" "}
        <label>Employer name (optional) <input value={employer} onChange={(e) => setEmployer(e.target.value)} /></label>{" "}
        <button type="submit">Add board</button>{" "}
        <button type="button" onClick={runTest} disabled={!url || testing}>{testing ? "Testing…" : "Test connection"}</button>
      </form>
      <div role="status" aria-live="polite">{test && (test.ok
        ? <p>Reachable ({test.provider}/{test.site}{test.region !== "global" ? `, ${test.region}` : ""}): {test.postings} posting(s){test.complete ? "" : " — read incomplete"}{test.sample_titles?.length ? `, e.g. ${test.sample_titles.join("; ")}` : ""}. Nothing was saved.</p>
        : <p role="alert">Not reachable ({test.provider}/{test.site}): {test.error}</p>)}</div>
    </section>
  );
}

function ManualImport({ onChanged }: { onChanged: () => void }) {
  const empty = { employer: "", title: "", location: "", url: "", text: "" };
  const [f, setF] = useState(empty);
  const [preview, setPreview] = useState<ImportPreview | null>(null);
  const [msg, setMsg] = useState<{ text: string; jobId?: number } | null>(null);
  const op = useRef(crypto.randomUUID());
  const set = (k: keyof typeof empty) => (e: React.ChangeEvent<HTMLInputElement | HTMLTextAreaElement>) => { setF({ ...f, [k]: e.target.value }); setPreview(null); op.current = crypto.randomUUID(); };
  const [confirming, setConfirming] = useState(false);

  const doPreview = async (ev: React.FormEvent) => {
    ev.preventDefault(); setMsg(null);
    try { setPreview(await api<ImportPreview>("/imports/preview", { method: "POST", body: f })); }
    catch (e) { setMsg({ text: errText(e) }); }
  };
  const confirm = async () => {
    if (!preview || confirming) return;
    setConfirming(true);
    try {
      const r = await api<{ job_id: number; created: boolean }>("/imports", { method: "POST", body: { ...f, operation_id: op.current, preview_hash: preview.preview_hash } });
      setMsg({ text: r.created ? "Imported (user-maintained)." : "Already imported — opened the existing listing.", jobId: r.job_id });
      setF(empty); setPreview(null); op.current = crypto.randomUUID(); onChanged();
    } catch (e) { setMsg({ text: errText(e) }); }
    finally { setConfirming(false); }
  };

  return (
    <section aria-labelledby="h-import">
      <h2 id="h-import">Paste a listing</h2>
      <p>For employers on an unsupported careers system. Stays on this machine; labelled user-maintained.</p>
      <form onSubmit={doPreview}>
        <p><label>Employer <input value={f.employer} onChange={set("employer")} required /></label>{" "}
          <label>Title <input value={f.title} onChange={set("title")} required /></label></p>
        <p><label>Location <input value={f.location} onChange={set("location")} /></label>{" "}
          <label>Source URL (optional) <input value={f.url} onChange={set("url")} size={36} /></label></p>
        <p><label>Description<br /><textarea value={f.text} onChange={set("text")} rows={8} cols={70} required /></label></p>
        <button type="submit">Preview</button>
      </form>
      {preview && (
        <div role="region" aria-label="Import preview">
          <p>Parsed {preview.sections.length} section(s). Skills found: {preview.skills.join(", ") || "none"}.</p>
          {preview.duplicates.length > 0 && <p role="alert">Possible duplicate: {preview.duplicates.map((d) => (<Link key={d.job_id} to={`/jobs/${d.job_id}`}>{d.employer} — {d.title}</Link>))}</p>}
          <button onClick={confirm} disabled={confirming}>{confirming ? "Importing…" : "Confirm import"}</button>
        </div>
      )}
      <div role="status" aria-live="polite">{msg && <p>{msg.text} {msg.jobId && <Link to={`/jobs/${msg.jobId}`}>Open listing</Link>}</p>}</div>
    </section>
  );
}

export default function Setup() {
  const [tick, setTick] = useState(0);
  return (
    <>
      <h1>Setup and sources</h1>
      <Status key={tick} />
      <Boards onChanged={() => setTick((t) => t + 1)} />
      <ManualImport onChanged={() => setTick((t) => t + 1)} />
    </>
  );
}
