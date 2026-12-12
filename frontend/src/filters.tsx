import { useEffect, useState } from "react";
import { useSearchParams } from "react-router-dom";
import { api, type Geo } from "./api";

export const KEYS = ["countries", "presets", "roles", "seniority", "arrangement", "remote", "snapshot_id"] as const;
export type FilterState = Record<(typeof KEYS)[number], string>;

/** One filter object, kept in the URL so reload, back/forward and deep links reproduce the same cohort. */
export function useFilters(prefix = ""): [FilterState, (patch: Partial<FilterState>) => void, string] {
  const [sp, setSp] = useSearchParams();
  const f = Object.fromEntries(KEYS.map((k) => [k, sp.get(prefix + k) ?? ""])) as FilterState;
  const set = (patch: Partial<FilterState>) => {
    const n = new URLSearchParams(sp);
    for (const [k, v] of Object.entries(patch)) (v ? n.set(prefix + k, v) : n.delete(prefix + k));
    setSp(n, { replace: false });
  };
  const qs = KEYS.filter((k) => f[k]).map((k) => `${prefix}${k}=${encodeURIComponent(f[k])}`).join("&");
  return [f, set, qs];
}

let geoCache: Promise<Geo> | null = null;
export const useGeo = () => {
  const [g, setG] = useState<Geo | null>(null);
  useEffect(() => { (geoCache ??= api<Geo>("/geo")).then(setG).catch(() => setG(null)); }, []);
  return g;
};

const COUNTRIES = ["AE", "SA", "QA", "KW", "BH", "OM", "US", "CA", "GB", "DE", "FR", "NL", "IE", "IN", "SG", "AU"];

export function FilterBar({ value, onChange, legend = "Market filters" }: { value: FilterState; onChange: (p: Partial<FilterState>) => void; legend?: string }) {
  const geo = useGeo();
  const sel = (k: keyof FilterState, label: string, opts: [string, string][], any = "Any") => (
    <label>{label}
      <select value={value[k]} onChange={(e) => onChange({ [k]: e.target.value })}>
        <option value="">{any}</option>{opts.map(([v, l]) => <option key={v} value={v}>{l}</option>)}
        {value[k] && !opts.some(([v]) => v === value[k]) && <option value={value[k]}>{value[k]}</option>}
      </select>
    </label>);
  return (
    <fieldset className="bar" style={{ margin: ".75rem 0" }}>
      <legend>{legend}</legend>
      {sel("presets", "Region", Object.entries(geo?.presets ?? {}).map(([k, v]) => [k, v.label]))}
      {sel("countries", "Country", COUNTRIES.map((c) => [c, c]))}
      {sel("roles", "Role family", (geo?.role_taxonomy.families ?? []).map((f) => [f, f.replace(/_/g, " ")]))}
      {sel("seniority", "Seniority", (geo?.role_taxonomy.seniority ?? []).map((s) => [s, s.replace(/_/g, " ")]))}
      {sel("remote", "Remote", [["exclude", "On-site only"], ["only", "Remote-eligible only"], ["unknown_eligibility", "Remote, eligibility unknown"]], "Everything")}
      {sel("arrangement", "Arrangement", [["onsite", "On-site"], ["hybrid", "Hybrid"], ["remote", "Remote"]])}
      {value.snapshot_id && <span className="badge">snapshot {value.snapshot_id}</span>}
      <button type="button" onClick={() => onChange(Object.fromEntries(KEYS.map((k) => [k, ""])) as Partial<FilterState>)}>Reset</button>
    </fieldset>);
}
