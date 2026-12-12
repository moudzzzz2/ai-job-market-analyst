import { useEffect, useRef, useState } from "react";
import { Link, useNavigate, useParams, useSearchParams } from "react-router-dom";
import { api, ApiFailure, type JobDetail, type JobList, type MergeCandidate } from "./api";

function Duplicates({ onChanged }: { onChanged: () => void }) {
  const [items, setItems] = useState<MergeCandidate[]>([]);
  const [msg, setMsg] = useState<string | null>(null);
  const load = () => api<{ items: MergeCandidate[] }>("/merge-candidates").then((r) => setItems(r.items)).catch(() => setItems([]));
  useEffect(() => { load(); }, []);
  const decide = async (id: number, action: "merge" | "dismiss") => {
    try { await api(`/merge-candidates/${id}`, { method: "POST", body: { action } }); setMsg(action === "merge" ? "Merged." : "Dismissed."); await load(); onChanged(); }
    catch (e) { setMsg(e instanceof ApiFailure ? e.message : "Cannot reach the local service."); }
  };
  if (items.length === 0 && !msg) return null;
  return (
    <section aria-labelledby="h-dups">
      <h2 id="h-dups">Possible duplicates to review ({items.length})</h2>
      <div role="status" aria-live="polite">{msg}</div>
      <ul>{items.map((c) => (
        <li key={c.id}>
          {c.employer}: <Link to={`/jobs/${c.a_id}`}>{c.a_title}</Link> ({c.a_sources.map((s) => s.provider).join(", ")}; {c.a_locations.join(", ")}) vs{" "}
          <Link to={`/jobs/${c.b_id}`}>{c.b_title}</Link> ({c.b_sources.map((s) => s.provider).join(", ")}; {c.b_locations.join(", ")}) — {c.reason}.{" "}
          <button onClick={() => decide(c.id, "merge")}>Same opening: merge</button>{" "}
          <button onClick={() => decide(c.id, "dismiss")}>Different openings</button>
        </li>))}</ul>
    </section>
  );
}

export function JobList_() {
  const [sp, setSp] = useSearchParams();
  const q = sp.get("q") ?? "", skill = sp.get("skill") ?? "", boardId = sp.get("board_id") ?? "";
  const [text, setText] = useState(q);
  const [data, setData] = useState<JobList | null>(null);
  const [err, setErr] = useState<string | null>(null);
  const [loadingMore, setLoadingMore] = useState(false);
  const gen = useRef(0); // ignore responses from superseded filters

  const qs = (cursor?: number) => {
    const p = new URLSearchParams();
    if (q) p.set("q", q); if (skill) p.set("skill", skill); if (boardId) p.set("board_id", boardId);
    if (cursor) p.set("cursor", String(cursor));
    return p.toString();
  };
  useEffect(() => {
    const my = ++gen.current;
    setData(null); setErr(null);
    api<JobList>(`/jobs?${qs()}`).then((d) => { if (my === gen.current) setData(d); })
      .catch((e) => { if (my === gen.current) setErr(e instanceof ApiFailure ? e.message : "Cannot reach the local service."); });
  }, [q, skill, boardId]); // eslint-disable-line react-hooks/exhaustive-deps

  const more = () => {
    if (!data?.next_cursor || loadingMore) return;
    const my = gen.current;
    setLoadingMore(true);
    api<JobList>(`/jobs?${qs(data.next_cursor)}`)
      .then((n) => { if (my === gen.current) setData({ count: n.count, items: [...data.items, ...n.items], next_cursor: n.next_cursor }); })
      .catch((e) => setErr(e instanceof ApiFailure ? e.message : "Cannot reach the local service."))
      .finally(() => setLoadingMore(false));
  };

  const submit = (e: React.FormEvent) => {
    e.preventDefault();
    const n = new URLSearchParams(sp); text ? n.set("q", text) : n.delete("q"); setSp(n);
  };
  return (
    <section aria-labelledby="h-jobs">
      <h1 id="h-jobs">Job explorer</h1>
      <Duplicates onChanged={() => setSp(new URLSearchParams(sp))} />
      <form onSubmit={submit} role="search">
        <label>Search descriptions <input value={text} onChange={(e) => setText(e.target.value)} /></label>{" "}
        <button type="submit">Search</button>{" "}
        {(q || skill || boardId) && <button type="button" onClick={() => { setText(""); setSp({}); }}>Clear filters</button>}
      </form>
      <p>Filters: {q ? `text “${q}” ` : ""}{skill ? `skill ${skill} ` : ""}{boardId ? `board ${boardId} ` : ""}{!q && !skill && !boardId ? "none (all active listings)" : ""}</p>
      {err && <p role="alert">{err}</p>}
      {!data && !err && <p>Loading…</p>}
      {data && (<>
        <p aria-live="polite">{data.count} matching active listing(s).</p>
        {data.count === 0 && <p>No listings match. Refresh a board or paste a listing on <Link to="/">Setup and sources</Link>.</p>}
        <ul>{data.items.map((j) => (<li key={j.id}><Link to={`/jobs/${j.id}`}>{j.title}</Link> — {j.employer}{j.locations.length ? ` · ${j.locations.join("; ")}` : ""}</li>))}</ul>
        {data.next_cursor && <button onClick={more} disabled={loadingMore}>{loadingMore ? "Loading…" : "Load more"}</button>}
      </>)}
    </section>
  );
}

export function JobPage() {
  const { id } = useParams();
  const [job, setJob] = useState<JobDetail | null>(null);
  const [err, setErr] = useState<string | null>(null);
  const [sel, setSel] = useState<number | null>(null);
  const head = useRef<HTMLHeadingElement>(null);
  const [splitMsg, setSplitMsg] = useState<string | null>(null);
  const navigate = useNavigate();
  const split = async (sourceId: number) => {
    try { const r = await api<{ job_id: number }>(`/jobs/${id}/split`, { method: "POST", body: { source_posting_id: sourceId } }); navigate(`/jobs/${r.job_id}`); }
    catch (e) { setSplitMsg(e instanceof ApiFailure ? e.message : "Cannot reach the local service."); }
  };
  useEffect(() => {
    let live = true;
    setJob(null); setErr(null);
    api<JobDetail>(`/jobs/${id}`).then((j) => { if (live) { setJob(j); setTimeout(() => head.current?.focus(), 0); } })
      .catch((e) => { if (live) setErr(e instanceof ApiFailure ? e.message : "Cannot reach the local service."); });
    return () => { live = false; };
  }, [id]);
  if (err) return <p role="alert">{err} <Link to="/jobs">Back to listings</Link></p>;
  if (!job) return <p>Loading…</p>;
  const skills = job.skills.filter((s) => s.level !== "negated");
  const negated = job.skills.filter((s) => s.level === "negated");
  return (
    <article aria-labelledby="h-job">
      <p><Link to="/jobs">← All listings</Link></p>
      <h1 id="h-job" tabIndex={-1} ref={head}>{job.title}</h1>
      <p>{job.employer}{job.locations.length ? ` · ${job.locations.join("; ")}` : ""}{!job.active && " · CLOSED (archived text)"}</p>
      <p>Version {job.version_no} · collected {new Date(job.fetched_at).toLocaleString()}{job.published_at ? ` · published ${new Date(job.published_at).toLocaleDateString()}` : " · publication date unknown"}{job.user_maintained ? " · user-maintained entry" : ""}{job.url && /^https:\/\//i.test(job.url) && <> · <a href={job.url} target="_blank" rel="noreferrer noopener">Employer posting</a></>}</p>
      <h2>Sources ({job.sources.length})</h2>
      <ul>{job.sources.map((s) => (
        <li key={s.id}>{s.user_maintained ? "manual import" : `${s.provider}/${s.site}`} — {s.active ? "active" : "no longer listed"} · first seen {new Date(s.first_seen).toLocaleDateString()}, last seen {new Date(s.last_seen).toLocaleDateString()}{s.requisition_id ? ` · requisition ${s.requisition_id}` : ""}
          {s.url && /^https:\/\//i.test(s.url) && <> · <a href={s.url} target="_blank" rel="noreferrer noopener">link</a></>}
          {job.sources.length > 1 && <> <button onClick={() => split(s.id)}>Not the same opening: split</button></>}</li>))}</ul>
      {splitMsg && <p role="status" aria-live="polite">{splitMsg}</p>}
      <h2>Skills found</h2>
      {skills.length === 0 ? <p>No tracked skills found in this listing.</p> : (
        <ul className="skills">{skills.map((s) => (
          <li key={s.evidence_id}><button aria-pressed={sel === s.evidence_id} onClick={() => setSel(sel === s.evidence_id ? null : s.evidence_id)}>{s.skill} <span className={`lvl lvl-${s.level}`}>{s.level}</span></button>
            <q>{s.quote}</q></li>))}</ul>)}
      {negated.length > 0 && <p>Excluded (stated as not required): {negated.map((n) => n.skill).join(", ")}.</p>}
      <h2>Archived description</h2>
      {job.sections.map((s) => (
        <section key={s.id} aria-label={s.heading}>
          <h3>{s.heading} <small>({s.kind})</small></h3>
          <p className="passage">{s.segments.map((g, i) => g.skill ? (
            <mark key={i} className={g.evidence_id === sel ? "sel" : ""} data-level={g.level}>{g.text}<span className="sr-only"> ({g.skill}, {g.level})</span></mark>
          ) : <span key={i}>{g.text}</span>)}</p>
        </section>))}
    </article>
  );
}
