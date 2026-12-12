import { useEffect, useRef, useState } from "react";
import { Link } from "react-router-dom";
import { api, errMsg, type CohortJob, type Compare, type Coverage, type Skills, type Snapshot } from "./api";
import { FilterBar, useFilters } from "./filters";

const day = (s: string | null | undefined) => (s ? new Date(s).toLocaleDateString() : "unknown");
const range = (r: (string | null)[]) => (r[0] ? (r[0] === r[1] ? day(r[0]) : `${day(r[0])} to ${day(r[1])}`) : "unknown");

function Load<T>({ url, children }: { url: string; children: (d: T) => React.ReactNode }) {
  const [d, setD] = useState<T | null>(null);
  const [err, setErr] = useState<string | null>(null);
  useEffect(() => {
    let live = true; setD(null); setErr(null);
    api<T>(url).then((x) => live && setD(x)).catch((e) => live && setErr(errMsg(e)));
    return () => { live = false; };
  }, [url]);
  if (err) return <p role="alert" className="notice bad">{err}</p>;
  if (!d) return <p className="muted">Loading…</p>;
  return <>{children(d)}</>;
}

export function CoverageBlock({ c }: { c: Coverage }) {
  const empty = c.in_scope_jobs === 0;
  return (
    <section aria-labelledby="h-cov">
      <h2 id="h-cov">Coverage <small>read this first</small></h2>
      {empty && <p className="notice">No tracked postings match these filters. Nothing is hidden: widen the region or add employer boards on <Link to="/">Setup</Link>.</p>}
      <div className="grid">
        <div className="stat"><b>{c.in_scope_jobs}</b><span>postings in this market</span></div>
        <div className="stat"><b>{c.analyzable_jobs}</b><span>with a usable description (the denominator)</span></div>
        <div className="stat"><b>{c.employers_analyzable}</b><span>employers behind it</span></div>
        {c.remote_eligible_only_jobs !== undefined && <div className="stat"><b>{c.remote_eligible_only_jobs}</b><span>only qualify through remote eligibility</span></div>}
      </div>
      <p>Dates: published {range(c.published_range)} · collected {range(c.version_fetched_range)} · last refreshed {range(c.refreshed_range)} · data as of {new Date(c.as_of).toLocaleString()}.</p>
      {c.excluded_missing_description > 0 && <p className="muted">{c.excluded_missing_description} posting(s) lack a usable description and are excluded from every skill count.</p>}
      {(c.unlocated_jobs ?? 0) > 0 && <p className="muted">{c.unlocated_jobs} posting(s) have no resolvable country and are not counted in any country.</p>}
      {c.sparse && <p role="status" className="notice">Sparse market: fewer than {c.sparse_thresholds.min_jobs} analysable postings or {c.sparse_thresholds.min_employers} employers. Treat rankings as anecdotes; recommendations are withheld.</p>}
      {c.stale_boards.length > 0 && <p className="notice">Stale or failed boards: {c.stale_boards.map((b) => b.employer).join(", ")}. Last good data is still shown.</p>}
      <p className="muted">Geography {c.geo_version} · roles {c.taxonomy_version}{c.snapshot_id ? ` · snapshot ${c.snapshot_id}` : " · live data"}</p>
    </section>
  );
}

function Drill({ skill, level, qs, count, onClose }: { skill: string; level: string; qs: string; count: number; onClose: () => void }) {
  return (
    <section className="card" aria-label={`Postings behind ${skill}`} role="region">
      <div className="row"><h3 style={{ margin: 0 }}>{skill} · {level === "any" ? "any mention" : level} · the exact postings counted</h3>
        <button onClick={onClose} autoFocus>Close</button></div>
      <Load<{ items: CohortJob[] }> url={`/skills/jobs?skill=${encodeURIComponent(skill)}&level=${level}&limit=100${qs ? `&${qs}` : ""}`}>
        {(d) => d.items.length === 0 ? <p>No postings at this level.</p> : (<>
          {count > d.items.length && <p className="notice">Showing the first {d.items.length} of {count} postings.</p>}
          <ul className="plain">{d.items.map((j) => <li key={j.job_id}><Link to={`/jobs/${j.job_id}`}>{j.title}</Link> <span className="muted">· {j.employer}</span></li>)}</ul></>)}
      </Load>
    </section>
  );
}

function Skills({ qs }: { qs: string }) {
  const [drill, setDrill] = useState<{ skill: string; level: string; count: number } | null>(null);
  const opener = useRef<HTMLElement | null>(null);
  const closeDrill = () => { setDrill(null); setTimeout(() => opener.current?.focus(), 0); };
  const [why, setWhy] = useState(false);
  useEffect(() => setDrill(null), [qs]);
  return (
    <Load<Skills> url={`/skills?limit=30${qs ? `&${qs}` : ""}`}>
      {(d) => (<>
        <CoverageBlock c={d.coverage} />
        <h2>Skills <small>share of {d.denominator} analysable postings</small></h2>
        <p>Counts are postings, not mentions. Click a count to open exactly those postings; click the denominator to see what was excluded.{" "}
          <button className="link" onClick={() => setWhy(!why)} aria-expanded={why}>{why ? "Hide exclusions" : `Why ${d.denominator}?`}</button></p>
        {why && <p className="notice">{d.coverage.in_scope_jobs} postings match the filters; {d.coverage.excluded_missing_description} have no usable description, leaving {d.denominator}. Postings with an unknown seniority or country appear only where the filter allows them.</p>}
        {d.skills.length === 0 ? <p>No tracked skills in this market yet.</p> : (
          <table>
            <caption className="sr-only">Skills by requirement level</caption>
            <thead><tr><th>Skill</th><th className="num">Required</th><th className="num">Preferred</th><th className="num">Any mention</th><th>Share</th><th className="num">Employers</th></tr></thead>
            <tbody>{d.skills.map((s) => (
              <tr key={s.skill}>
                <td>{s.skill}</td>
                {(["required", "preferred", "any"] as const).map((lv) => (
                  <td className="num" key={lv}>{s[lv] > 0 ? <button className="link" onClick={(e) => { opener.current = e.currentTarget; setDrill({ skill: s.skill, level: lv, count: s[lv] }); }} aria-label={`${s[lv]} postings, ${s.skill}, ${lv}`}>{s[lv]}</button> : 0}</td>))}
                <td><span className="meter" aria-hidden="true"><i style={{ width: `${Math.min(100, s.share_any * 100)}%` }} /></span> <span>{Math.round(s.share_any * 100)}%</span><span className="sr-only"> of postings mention it</span></td>
                <td className="num">{s.employers_any}{s.employers_any === 1 && <span className="badge warn" title="one employer">1 employer</span>}</td>
              </tr>))}</tbody>
          </table>)}
        {drill && <Drill {...drill} qs={qs} onClose={closeDrill} />}
      </>)}
    </Load>
  );
}

function CompareBlock({ qsA, snap }: { qsA: string; snap: string }) {
  const [b, setB, qsB] = useFilters("b_");
  const open = Object.values(b).some(Boolean);
  const [show, setShow] = useState(open);
  const a = qsA.split("&").filter(Boolean).map((p) => `a_${p}`).join("&");
  return (
    <section aria-labelledby="h-cmp">
      <h2 id="h-cmp">Compare with another market</h2>
      {!show ? <button onClick={() => setShow(true)}>Compare markets</button> : (<>
        <FilterBar value={b} onChange={setB} legend="Second market (market B)" />
        {!open ? <p className="muted">Pick at least one filter for market B. Market A is the filters above; both use the same snapshot.</p> : (
          <Load<Compare> url={`/compare?${[a, qsB, snap ? `b_snapshot_id=${encodeURIComponent(snap)}` : ""].filter(Boolean).join("&")}`}>
            {(c) => (<>
              <p>A: {c.a.analyzable_jobs} analysable postings, {c.a.employers_analyzable} employers · B: {c.b.analyzable_jobs} postings, {c.b.employers_analyzable} employers · {c.overlap_jobs} postings in both. Each side uses its own denominator.</p>
              {c.notes.map((n) => <p key={n} className="notice">{n}</p>)}
              <table><thead><tr><th>Skill</th><th className="num">A</th><th className="num">B</th></tr></thead>
                <tbody>{c.skills.map((r) => <tr key={r.skill}><td>{r.skill}</td>
                  <td className="num">{r.a.any} of {c.a.analyzable_jobs} ({r.a.employers_any} emp.)</td>
                  <td className="num">{r.b.any} of {c.b.analyzable_jobs} ({r.b.employers_any} emp.)</td></tr>)}</tbody></table>
            </>)}
          </Load>)}
      </>)}
    </section>
  );
}

function Trends({ qs }: { qs: string }) {
  const [snaps, setSnaps] = useState<Snapshot[] | null>(null);
  const [pair, setPair] = useState<[number, number] | null>(null);
  const [msg, setMsg] = useState<string | null>(null);
  const loadSnaps = () => api<{ items: Snapshot[] }>("/snapshots").then((r) => setSnaps(r.items)).catch((e) => setMsg(errMsg(e)));
  useEffect(() => { loadSnaps(); }, []);
  const take = () => api("/snapshots", { method: "POST", body: {} }).then(() => { setMsg("Snapshot taken."); return loadSnaps(); }).catch((e) => setMsg(errMsg(e)));
  const cur: [number, number] | null = pair ?? (snaps && snaps.length >= 2 ? [snaps[1].id, snaps[0].id] : null);
  const noSnap = qs.split("&").filter((p) => p && !p.startsWith("snapshot_id=")).join("&"); // a trend compares two snapshots itself
  const opt = (s: Snapshot) => <option key={s.id} value={s.id}>#{s.id} · {new Date(s.created_at).toLocaleDateString()}</option>;
  return (
    <section aria-labelledby="h-trend">
      <h2 id="h-trend">Change over time</h2>
      <p className="muted">Compares two saved snapshots using only boards read completely in both. Snapshots are taken after every refresh.</p>
      <div role="status" aria-live="polite">{msg}</div>
      {!snaps ? <p>Loading…</p> : !cur ? <p>Only {snaps.length} snapshot(s) so far. Refresh again later to see a trend. <button onClick={take}>Take a snapshot now</button></p> : (<>
        <div className="row">
          <label>Earlier <select value={cur[0]} onChange={(e) => setPair([+e.target.value, cur[1]])}>{snaps.map(opt)}</select></label>
          <label>Later <select value={cur[1]} onChange={(e) => setPair([cur[0], +e.target.value])}>{snaps.map(opt)}</select></label>
          <button onClick={take}>Take a snapshot now</button>
        </div>
        <Load<{ available: boolean; reason?: string; message?: string; common_boards: number[]; denominators?: { a: number; b: number }; excluded_boards: { employer: string; reason: string }[]; skills?: { skill: string; a_any: number; b_any: number; share_a: number; share_b: number; diff_pp: number }[] }> url={`/trends?a=${cur[0]}&b=${cur[1]}${noSnap ? `&${noSnap}` : ""}`}>
          {(t) => !t.available ? <p className="notice">No trend: {t.message ?? t.reason}</p> : (<>
            <p>{t.common_boards.length} boards were read completely in both snapshots; {t.denominators?.a} and {t.denominators?.b} analysable postings.{t.excluded_boards.length > 0 && ` Left out: ${t.excluded_boards.map((x) => `${x.employer} (${x.reason})`).join(", ")}.`}</p>
            <table><thead><tr><th>Skill</th><th className="num">Earlier</th><th className="num">Later</th><th className="num">Change</th></tr></thead>
              <tbody>{(t.skills ?? []).map((s) => <tr key={s.skill}><td>{s.skill}</td><td className="num">{s.a_any} ({Math.round(s.share_a * 100)}%)</td><td className="num">{s.b_any} ({Math.round(s.share_b * 100)}%)</td><td className="num">{s.diff_pp > 0 ? "+" : ""}{s.diff_pp} pp</td></tr>)}</tbody></table>
          </>)}
        </Load>
      </>)}
    </section>
  );
}

export default function Market() {
  const [f, set, qs] = useFilters();
  return (
    <>
      <h1>Market overview</h1>
      <p className="muted">Every number here comes from SQL over the archived postings. No AI is used.</p>
      <FilterBar value={f} onChange={set} />
      <Skills qs={qs} />
      <CompareBlock qsA={qs} snap={f.snapshot_id} />
      <Trends qs={qs} />
    </>
  );
}
