import { useCallback, useEffect, useRef, useState } from "react";
import { Link, useLocation, useNavigate, useParams } from "react-router-dom";
import { api, ApiFailure, errMsg, usd, type Operation, type StudyTask } from "./api";
import { FilterBar, useFilters } from "./filters";

const LIVE = ["queued", "running"];
const STAGES: Record<string, string> = { route: "Understanding the question", analyst: "Market analyst", researcher: "Evidence researcher", planner: "Study planner", reviewer: "Claims reviewer", validate: "Checking every claim" };

function Answer({ op, onChange }: { op: Operation; onChange: () => void }) {
  const r = op.result;
  const [saved, setSaved] = useState<Set<number>>(new Set());
  const [msg, setMsg] = useState<string | null>(null);
  const save = async (i: number) => {
    try { await api<StudyTask>("/study-tasks", { method: "POST", body: { operation_id: op.operation_id, action_index: i } }); setSaved((s) => new Set(s).add(i)); setMsg("Saved to your study list."); }
    catch (e) { setMsg(errMsg(e)); }
  };
  const act = async (path: string, body?: unknown) => { try { await api(`/questions/${op.operation_id}/${path}`, { method: "POST", body: body ?? {} }); onChange(); } catch (e) { setMsg(errMsg(e)); } };
  const [clar, setClar] = useState("");
  if (!r && !op.clarification && !op.uncertain_charges.length) return null;
  return (
    <div>
      {op.status === "needs_clarification" && op.clarification && (
        <form className="card" onSubmit={(e) => { e.preventDefault(); act("clarify", { answer: clar }); setClar(""); }}>
          <p><strong>{op.clarification}</strong></p>
          <label>Your answer <input value={clar} onChange={(e) => setClar(e.target.value)} maxLength={300} required size={40} /></label>{" "}
          <button className="primary" type="submit">Continue</button>
        </form>)}
      {op.status === "needs_decision" && <Charges op={op} onChange={onChange} act={act} />}
      {r && (<>
        <section className="card" aria-label="What this answer covers">
          <p><span className="badge">snapshot {r.snapshot_id}</span> <span className="badge">{r.intent.replace(/_/g, " ")}</span>{" "}
            {Object.entries(r.filters).filter(([k, v]) => k !== "snapshot_id" && v && !(Array.isArray(v) && !v.length) && v !== "any").map(([k, v]) => <span className="chip" key={k}>{k}: {Array.isArray(v) ? v.join(", ") : String(v)}</span>)}</p>
          {r.coverage_note && <p>{r.coverage_note.analyzable} of {r.coverage_note.in_scope} postings analysed · {r.coverage_note.employers} employers.</p>}
          {r.scope_notes.map((n) => <p className="muted" key={n}>{n}</p>)}
        </section>
        {r.unfinished.length > 0 && <div role="status" className="notice"><strong>Partial answer.</strong> What is shown below is verified; these steps did not run:<ul>{r.unfinished.map((u) => <li key={u}>{u}</li>)}</ul></div>}
        {r.interpretation.length > 0 && <section aria-labelledby="h-int"><h2 id="h-int">Reading of the evidence</h2>{r.interpretation.map((b, i) => <p key={i}>{b.text} <span className="muted">[{[...b.fact_ids, ...b.passage_ids].join(", ")}]</span></p>)}</section>}
        <section aria-labelledby="h-meas"><h2 id="h-meas">Measured demand</h2>
          <table><thead><tr><th>ID</th><th>Measure</th><th className="num">Postings</th><th className="num">Of</th><th className="num">Share</th><th className="num">Employers</th></tr></thead>
            <tbody>{r.measured_demand.map((f) => <tr key={f.id}><td className="mono">{f.id}</td><td>{f.label}{f.period !== "current" && <span className="chip">{f.period}</span>}</td><td className="num">{f.count}</td><td className="num">{f.of}</td><td className="num">{f.share_pct ?? "—"}{f.share_pct != null && "%"}</td><td className="num">{f.employers}</td></tr>)}</tbody></table></section>
        {r.employer_quotes.length > 0 && <section aria-labelledby="h-q"><h2 id="h-q">Employer wording</h2>
          {r.employer_quotes.map((q) => <div key={q.passage_id}><p className="muted"><span className="mono">{q.passage_id}</span> · {q.employer} · <span className="badge">{q.wording}</span> · <Link to={`/jobs/${q.job_id}`}>open the posting</Link> <span>(quoted from version {q.version_id})</span></p><div className="quote">{q.quote}</div></div>)}</section>}
        {r.study_actions.map((a, i) => (
          <section key={i} className="card" aria-label="Suggested practice"><h2 style={{ marginTop: 0 }}>{a.skill}</h2>
            <p><span className="badge ok">{a.label}</span></p><p><strong>Exercise.</strong> {a.exercise}</p><p><strong>Done when.</strong> {a.completion_test}</p>
            <p className="muted">Evidence: {[...a.fact_ids, ...a.passage_ids].join(", ")}</p>
            <button className="primary" onClick={() => save(i)} disabled={saved.has(i)}>{saved.has(i) ? "Saved" : "Save to study list"}</button> {saved.has(i) && <Link to="/study">Open study list</Link>}</section>))}
        {r.limitations && <p className="muted">Limits: {r.limitations}</p>}
        <p className="muted" aria-label="Usage">Model calls: {r.calls_used}/{op.max_calls} · cost {usd(r.cost_micro)}{r.agents.length > 0 && ` · ${r.agents.map((a) => `${a.agent.replace(/_/g, " ")} ×${a.calls}`).join(", ")}`}{r.agents[0] && ` · model ${r.agents[0].model_id}`}</p>
      </>)}
      <div role="status" aria-live="polite">{msg}</div>
    </div>
  );
}

function Charges({ op, onChange, act }: { op: Operation; onChange: () => void; act: (p: string) => Promise<void> }) {
  const [err, setErr] = useState<string | null>(null);
  const decide = async (id: number, charged: boolean) => { try { await api(`/ai/charges/${id}/resolve`, { method: "POST", body: { charged } }); onChange(); } catch (e) { setErr(errMsg(e)); } };
  return (
    <div role="alert" className="notice bad"><p><strong>A paid request may or may not have been charged.</strong> The connection dropped after it was sent. Nothing is re-sent until you decide. Check your OpenRouter activity page if unsure.</p>
      {op.uncertain_charges.map((c) => <p key={c.id}>Step {c.step_key} (held {usd(c.est_micro)}): <button onClick={() => decide(c.id, true)}>It was charged</button> <button onClick={() => decide(c.id, false)}>It was not charged</button></p>)}
      {op.uncertain_charges.length === 0 && <button className="primary" onClick={() => act("resume")}>Resume the question</button>}
      {err && <p>{err}</p>}</div>
  );
}

export default function Ask() {
  const { id } = useParams();
  const nav = useNavigate();
  const loc = useLocation();
  const [f, set, qs] = useFilters();
  const [q, setQ] = useState("");
  const [op, setOp] = useState<Operation | null>(null);
  const [past, setPast] = useState<Operation[]>([]);
  const [err, setErr] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const timer = useRef<number | null>(null);
  const key = useRef(crypto.randomUUID());

  const loadPast = useCallback(() => api<{ items: Operation[] }>("/questions").then((r) => setPast(r.items)).catch(() => undefined), []);
  const gen = useRef(0); // one polling chain at a time; any older chain stops itself
  const poll = useCallback((opId: string | number) => {
    const g = ++gen.current;
    if (timer.current) window.clearTimeout(timer.current);
    const tick = (): void => {
      api<Operation>(`/questions/${opId}`).then((o) => {
        if (g !== gen.current) return;
        setOp(o); setErr(null);
        if (LIVE.includes(o.status)) timer.current = window.setTimeout(tick, 700); else loadPast();
      }).catch((e) => {
        if (g !== gen.current) return;
        if (e instanceof ApiFailure && e.status === 404) { setErr("That answer does not exist."); return; }
        setErr(`${errMsg(e)} Retrying…`); timer.current = window.setTimeout(tick, 2000);
      });
    };
    tick();
  }, [loadPast]);
  useEffect(() => { loadPast(); }, [loadPast]);
  useEffect(() => {
    setOp(null); setErr(null);
    if (id) poll(id);
    return () => { gen.current++; if (timer.current) window.clearTimeout(timer.current); };
  }, [id, poll]);
  const act = async (opId: number, path: string) => { try { await api(`/questions/${opId}/${path}`, { method: "POST", body: {} }); poll(opId); } catch (e) { setErr(errMsg(e)); } };

  const submit = async (e: React.FormEvent) => {
    e.preventDefault(); setBusy(true); setErr(null);
    const filters = { countries: f.countries ? [f.countries] : [], presets: f.presets ? [f.presets] : [], roles: f.roles ? [f.roles] : [], seniority: f.seniority ? [f.seniority] : [], arrangement: f.arrangement ? [f.arrangement] : [], ...(f.remote ? { remote: f.remote } : {}) };
    try {
      const o = await api<Operation>("/questions", { method: "POST", body: { question: q, filters, ...(f.snapshot_id ? { snapshot_id: +f.snapshot_id } : {}), idempotency_key: key.current } });
      key.current = crypto.randomUUID(); nav({ pathname: `/ask/${o.operation_id}`, search: loc.search });
    } catch (x) { setErr(errMsg(x)); } finally { setBusy(false); }
  };
  const live = op && LIVE.includes(op.status);
  return (
    <>
      <h1>Ask the analyst</h1>
      <p className="muted">Counts come from SQL on a fixed snapshot. A model only helps with wording and planning, and every statement is checked against the postings. With AI off you still get the measured counts and quotations.</p>
      <form onSubmit={submit}>
        <FilterBar value={f} onChange={(p) => { set(p); key.current = crypto.randomUUID(); }} legend="Market for this question" />
        <label style={{ display: "block" }}>Your question<br /><textarea value={q} onChange={(e) => { setQ(e.target.value); key.current = crypto.randomUUID(); }} rows={3} maxLength={500} required style={{ width: "100%" }} placeholder="Should I learn RAG or fine-tuning for junior roles in the UAE?" /></label>
        <p className="muted">When a model is used, only the question, the counts, and short quoted passages leave this machine, never your files or keys. See <Link to="/settings">Settings</Link> for the allowance.</p>
        <button className="primary" type="submit" disabled={busy || !q.trim()}>{busy ? "Sending…" : "Ask"}</button>
      </form>
      {err && <p role="alert" className="notice bad">{err}</p>}
      {op && (<section aria-label="Answer">
        <h2>{op.question}</h2>
        {live && <p role="status" aria-live="polite">Working: {op.completed_stages.length ? STAGES[op.completed_stages[op.completed_stages.length - 1]] ?? op.completed_stages[op.completed_stages.length - 1] : "queued"}… <button onClick={() => act(op.operation_id, "cancel")}>Cancel</button></p>}
        {op.status === "failed" && <p role="alert" className="notice bad">This question failed: {op.error ?? "unknown error"}. <button onClick={() => act(op.operation_id, "resume")}>Retry</button></p>}
        {op.status === "cancelled" && <p className="notice">Cancelled. Ask again to run it fresh; completed steps were not charged twice.</p>}
        <Answer op={op} onChange={() => poll(op.operation_id)} />
      </section>)}
      {past.length > 0 && <section aria-labelledby="h-past"><h2 id="h-past">Earlier questions</h2>
        <ul className="plain">{past.map((p) => <li key={p.operation_id}><Link to={`/ask/${p.operation_id}`}>{p.question}</Link> <span className="badge">{p.status.replace(/_/g, " ")}</span> <span className="muted">snapshot {p.snapshot_id}</span></li>)}</ul></section>}
    </>
  );
}
