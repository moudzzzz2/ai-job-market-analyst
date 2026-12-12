import { useEffect, useState } from "react";
import { Link } from "react-router-dom";
import { api, errMsg, type StudyTask } from "./api";

function Task({ t, onSaved }: { t: StudyTask; onSaved: (t: StudyTask) => void }) {
  const [note, setNote] = useState(t.note);
  const [msg, setMsg] = useState<string | null>(null);
  const patch = async (body: { status?: string; note?: string }) => {
    try { onSaved(await api<StudyTask>(`/study-tasks/${t.id}`, { method: "PATCH", body })); setMsg("Saved."); } catch (e) { setMsg(errMsg(e)); }
  };
  return (
    <article className="card" aria-label={t.skill}>
      <h2 style={{ marginTop: 0 }}>{t.skill} <span className={`badge ${t.status === "done" ? "ok" : ""}`}>{t.status}</span></h2>
      <p className="muted">From: <Link to={`/ask/${t.operation_id}`}>{t.question}</Link> · snapshot {t.snapshot_id}</p>
      <p><span className="badge ok">{t.label}</span></p>
      <p><strong>Project.</strong> {t.exercise}</p><p><strong>Definition of done.</strong> {t.completion_test}</p>
      <details><summary>Evidence kept with this task ({t.facts.length} measures, {t.quotes.length} quotations)</summary>
        <ul className="plain">{t.facts.map((f) => <li key={f.id}>{f.label}: {f.count} of {f.of} postings, {f.employers} employers</li>)}</ul>
        {t.quotes.map((q) => <div key={q.passage_id}><p className="muted">{q.employer} · {q.wording} · <Link to={`/jobs/${q.job_id}`}>posting</Link> (quoted from version {q.version_id}; the page shows the latest)</p><div className="quote">{q.quote}</div></div>)}
        <p className="muted">These quotations are stored here, so they stay readable after the listing closes.</p></details>
      <div className="row">
        {(["todo", "doing", "done"] as const).map((s) => <button key={s} aria-pressed={t.status === s} className={t.status === s ? "primary" : ""} onClick={() => patch({ status: s })}>{s === "todo" ? "To do" : s === "doing" ? "In progress" : "Done"}</button>)}
      </div>
      <p><label>Notes (kept on this machine)<br /><textarea value={note} onChange={(e) => setNote(e.target.value)} rows={2} maxLength={2000} style={{ width: "100%" }} /></label>
        <button onClick={() => patch({ note })} disabled={note === t.note}>Save note</button></p>
      <div role="status" aria-live="polite">{msg}</div>
    </article>
  );
}

export default function Study() {
  const [items, setItems] = useState<StudyTask[] | null>(null);
  const [err, setErr] = useState<string | null>(null);
  useEffect(() => { api<{ items: StudyTask[] }>("/study-tasks").then((r) => setItems(r.items)).catch((e) => setErr(errMsg(e))); }, []);
  return (
    <>
      <h1>Study list</h1>
      {err && <p role="alert" className="notice bad">{err}</p>}
      {!items && !err && <p>Loading…</p>}
      {items && items.length === 0 && <p>No saved tasks yet. Ask a study question on <Link to="/ask">Ask the analyst</Link>; when the evidence supports it, you can save the suggested practice here.</p>}
      {items?.map((t) => <Task key={t.id} t={t} onSaved={(n) => setItems((cur) => cur && cur.map((x) => (x.id === n.id ? n : x)))} />)}
    </>
  );
}
