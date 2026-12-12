import { useCallback, useEffect, useState } from "react";
import { api, errMsg, usd, type AiSettings, type ModelInfo } from "./api";

export default function Settings() {
  const [s, setS] = useState<AiSettings | null>(null);
  const [models, setModels] = useState<ModelInfo[]>([]);
  const [model, setModel] = useState("");
  const [limit, setLimit] = useState("");
  const [tz, setTz] = useState("");
  const [enabled, setEnabled] = useState(false);
  const [msg, setMsg] = useState<{ ok: boolean; text: string } | null>(null);
  const load = useCallback(async () => {
    try {
      const [a, m] = await Promise.all([api<AiSettings>("/ai/settings"), api<{ items: ModelInfo[] }>("/ai/models?limit=200")]);
      setS(a); setModels(m.items); setModel(a.model_id ?? ""); setLimit(a.daily_limit_micro ? String(a.daily_limit_micro / 1_000_000) : ""); setTz(a.timezone); setEnabled(a.enabled);
    } catch (e) { setMsg({ ok: false, text: errMsg(e) }); }
  }, []);
  useEffect(() => { load(); }, [load]);
  const refresh = async () => { try { const r = await api<{ models: number }>("/ai/models/refresh", { method: "POST", body: {} }); setMsg({ ok: true, text: `Catalog updated: ${r.models} models.` }); load(); } catch (e) { setMsg({ ok: false, text: errMsg(e) }); } };
  const save = async (ev: React.FormEvent) => {
    ev.preventDefault();
    try {
      await api("/ai/settings", { method: "PUT", body: { revision: s!.revision, model_id: model || null, daily_limit_micro: Math.round(parseFloat(limit || "0") * 1_000_000), timezone: tz, enabled } });
      setMsg({ ok: true, text: "Settings saved." }); load();
    } catch (e) {
      setMsg({ ok: false, text: `${errMsg(e)} Your edits are kept; the current settings were reloaded, so save again.` });
      api<AiSettings>("/ai/settings").then(setS).catch(() => undefined); // fresh revision, form fields untouched
    }
  };
  if (!s) return <><h1>Settings</h1>{msg ? <p role="alert" className="notice bad">{msg.text}</p> : <p>Loading…</p>}</>;
  const left = Math.max(0, s.daily_limit_micro - s.allowance.spent - s.allowance.held - s.allowance.unresolved);
  const picked = models.find((m) => m.id === model);
  return (
    <>
      <h1>Settings</h1>
      <h2>AI and spending</h2>
      <p>Paid model calls are <strong>{s.enabled ? "on" : "off"}</strong>. Collecting, searching, counting and your study list never use a model.</p>
      <p>{s.openrouter.key_configured ? <span className="badge ok">OpenRouter key found in the environment</span> : <span className="badge warn">No OpenRouter key: start the app with OPENROUTER_API_KEY set. The key is never stored or shown.</span>}</p>
      <div className="grid">
        <div className="stat"><b>{usd(s.allowance.spent)}</b><span>spent on {s.day}</span></div>
        <div className="stat"><b>{usd(s.allowance.held)}</b><span>held for requests in flight</span></div>
        <div className="stat"><b>{usd(left)}</b><span>left of {usd(s.daily_limit_micro)} today</span></div>
        <div className="stat"><b>{s.max_calls_per_question}</b><span>model calls at most per question</span></div>
      </div>
      {s.unresolved_charges.length > 0 && <p className="notice bad" role="alert">{s.unresolved_charges.length} request(s) may have been charged. Decide them on the question's page; their estimate stays held in the meantime ({usd(s.allowance.unresolved)}).</p>}
      <form onSubmit={save} className="card">
        <p><button type="button" onClick={refresh}>Update model catalog</button> <span className="muted">{s.catalog.models} models{s.catalog.fetched_at ? `, fetched ${new Date(s.catalog.fetched_at).toLocaleString()}` : ", not fetched yet"}. Only models with structured output and a known price are listed.</span></p>
        <p><label>Model <select value={model} onChange={(e) => setModel(e.target.value)}><option value="">Choose a model</option>{models.map((m) => <option key={m.id} value={m.id}>{m.id}</option>)}</select></label>
          {picked && <span className="muted"> ${(picked.prompt_umtok / 1e6).toFixed(2)} per million input tokens, ${(picked.completion_umtok / 1e6).toFixed(2)} per million output.</span>}</p>
        <p><label>Daily limit (USD) <input inputMode="decimal" value={limit} onChange={(e) => setLimit(e.target.value)} size={8} /></label>{" "}
          <label>Timezone <input value={tz} onChange={(e) => setTz(e.target.value)} size={20} /></label></p>
        <p><label><input type="checkbox" checked={enabled} onChange={(e) => setEnabled(e.target.checked)} /> Allow paid model calls</label></p>
        <p className="muted">When on, a question sends this to OpenRouter: the question text, the counts for the chosen market, and short quoted passages from public postings. Nothing else leaves this machine. Before each call a worst-case cost is reserved against the day's limit, and the call is refused if it would exceed it.</p>
        <button className="primary" type="submit">Save</button>
      </form>
      <div role="status" aria-live="polite">{msg && <p className={`notice ${msg.ok ? "ok" : "bad"}`}>{msg.text}</p>}</div>
      <h2>Backup</h2>
      <p className="muted">Export and restore of your local data arrives with the operations stage (slice 6). Until then your data lives in the app data folder shown by <code>jma start</code>.</p>
    </>
  );
}
