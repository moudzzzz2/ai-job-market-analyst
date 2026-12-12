import { useCallback, useEffect, useRef, useState } from "react";
import { api, errMsg, type BackupItem, type Diagnostics, type Drill } from "./api";

const mb = (n: number) => `${(n / 1_000_000).toFixed(1)} MB`;

export function Backups() {
  const [items, setItems] = useState<BackupItem[] | null>(null);
  const [dir, setDir] = useState("");
  const [drill, setDrill] = useState<Drill | null>(null);
  const [msg, setMsg] = useState<{ ok: boolean; text: string } | null>(null);
  const [busy, setBusy] = useState(false);
  const op = useRef(crypto.randomUUID());
  const load = useCallback(() => api<{ items: BackupItem[]; directory: string; last_restore_drill: Drill | null }>("/backups")
    .then((r) => { setItems(r.items); setDir(r.directory); setDrill(r.last_restore_drill); }).catch((e) => setMsg({ ok: false, text: errMsg(e) })), []);
  useEffect(() => { load(); }, [load]);
  const make = async () => {
    setBusy(true); setMsg(null);
    try {
      const b = await api<BackupItem>("/backup", { method: "POST", body: { operation_id: op.current } });
      op.current = crypto.randomUUID();
      setMsg({ ok: true, text: `Backup saved: ${b.path ?? b.file} (${mb(b.size_bytes)}, schema v${b.schema_version}).` });
      load();
    } catch (e) { setMsg({ ok: false, text: errMsg(e) }); } finally { setBusy(false); }
  };
  const newest = items?.[0];
  return (
    <section aria-labelledby="h-backup">
      <h2 id="h-backup">Backup and restore</h2>
      <p>A backup is one consistent copy of everything you have collected, your corrections, saved answers and study tasks. It never contains your OpenRouter key. Taken while the app is running; nothing pauses.</p>
      <button className="primary" onClick={make} disabled={busy}>{busy ? "Backing up…" : "Create a backup now"}</button>
      <div role="status" aria-live="polite">{msg && <p className={`notice ${msg.ok ? "ok" : "bad"}`}>{msg.text}</p>}</div>
      {!items ? <p>Loading…</p> : items.length === 0 ? <p className="muted">No backups yet. One is also made automatically before any upgrade.</p> : (
        <table><caption className="sr-only">Backups</caption>
          <thead><tr><th>Made</th><th className="num">Size</th><th>Schema</th><th>Holds</th></tr></thead>
          <tbody>{items.slice(0, 8).map((b) => <tr key={b.file}><td>{new Date(b.created_at).toLocaleString()}</td><td className="num">{mb(b.size_bytes)}</td><td>v{b.schema_version}</td>
            <td>{b.counts.jobs ?? 0} jobs, {b.counts.study_tasks ?? 0} tasks, {b.counts.ai_operations ?? 0} answers</td></tr>)}</tbody></table>)}
      <h3>To restore</h3>
      <p>Restoring replaces the data folder, so it runs from the terminal with the app stopped. It checks the backup first in a separate folder and keeps your current data beside it. Rehearse it any time; <code>--drill</code> changes nothing.</p>
      <pre className="card mono" style={{ overflowX: "auto" }}>{`jma restore --drill ${dir}/${newest?.file ?? "<backup file>"}\njma restore ${dir}/${newest?.file ?? "<backup file>"}`}</pre>
      <p>Last restore rehearsal: {drill ? <span className={`badge ${drill.ok ? "ok" : "bad"}`}>{drill.ok ? "passed" : "failed"} · {new Date(drill.at).toLocaleString()}{drill.error ? ` · ${drill.error}` : ""}</span> : "none yet"}</p>
    </section>
  );
}

export function Health() {
  const [d, setD] = useState<Diagnostics | null>(null);
  const [msg, setMsg] = useState<string | null>(null);
  const load = useCallback((full = false) => api<Diagnostics>(full ? "/diagnostics?full=true" : "/diagnostics").then(setD).catch((e) => setMsg(errMsg(e))), []);
  useEffect(() => { load(); }, [load]);
  const exportIt = async () => { try { const r = await api<{ path: string }>("/diagnostics/export", { method: "POST", body: {} }); setMsg(`Redacted diagnostics written to ${r.path}. It holds counts, versions and a log excerpt; no listing text and no keys.`); } catch (e) { setMsg(errMsg(e)); } };
  const rebuild = async () => { try { await api("/maintenance/rebuild-index", { method: "POST", body: {} }); setMsg("Search index rebuilt from the stored text."); load(); } catch (e) { setMsg(errMsg(e)); } };
  if (!d) return <section><h2>Status</h2>{msg ? <p role="alert" className="notice bad">{msg}</p> : <p>Loading…</p>}</section>;
  const ok = d.integrity.ok;
  return (
    <section aria-labelledby="h-health">
      <h2 id="h-health">Status</h2>
      <p><span className={`badge ${ok ? "ok" : "bad"}`}>{ok ? "database healthy" : "database needs attention"}</span> app {d.app_version} · schema v{d.schema_version}/{d.latest_schema} · SQLite {d.sqlite_version} · search index {d.integrity.fts ? "consistent" : "out of step"}</p>
      {!ok && <p role="alert" className="notice bad">A check failed (integrity {String(d.integrity.integrity)}, foreign keys {String(d.integrity.foreign_keys)}, search index {String(d.integrity.fts)}). Rebuild the index below; if it persists, restore the latest backup.</p>}
      <div className="grid">
        <div className="stat"><b>{d.counts.jobs ?? 0}</b><span>jobs · {d.counts.posting_versions ?? 0} archived versions</span></div>
        <div className="stat"><b>{mb(d.database_bytes)}</b><span>database size</span></div>
        <div className="stat"><b>{d.retrieval_ms} ms</b><span>search retrieval, just measured</span></div>
        <div className="stat"><b>{d.unresolved_charges}</b><span>uncertain paid requests</span></div>
      </div>
      <p>Worker: {d.worker.enabled ? (d.worker.heartbeat_age_s != null ? `heartbeat ${d.worker.heartbeat_age_s}s ago` : "no heartbeat yet") : "off"} · queue: {Object.entries(d.queue).map(([k, v]) => `${v} ${k}`).join(", ") || "empty"}</p>
      {d.agent_latency.length > 0 && <p>Agent latency (average / worst): {d.agent_latency.map((a) => `${a.node.replace(/_/g, " ")} ${a.avg_ms}/${a.max_ms} ms (${a.calls})`).join(" · ")}</p>}
      <table><caption className="sr-only">Last successful sync per board</caption><thead><tr><th>Board</th><th>Last status</th><th>Last success</th></tr></thead>
        <tbody>{d.boards.map((b) => <tr key={b.employer}><td>{b.employer}</td><td>{b.last_status ?? "not refreshed"}</td><td>{b.last_success_at ? new Date(b.last_success_at).toLocaleString() : "never"}</td></tr>)}</tbody></table>
      <div className="row"><button onClick={exportIt}>Export redacted diagnostics</button><button onClick={rebuild}>Rebuild search index</button><button onClick={() => load(true)}>Run full check</button></div>
      <div role="status" aria-live="polite">{msg && <p className="notice">{msg}</p>}</div>
    </section>
  );
}
