import { useEffect, useState } from "react";
import { NavLink, Route, Routes } from "react-router-dom";
import { getReady, type Ready } from "./api";

const VIEWS = [
  ["/", "Setup and sources"], ["/market", "Market overview"], ["/jobs", "Job explorer"],
  ["/ask", "Ask the analyst"], ["/study", "Study list"], ["/settings", "Settings"],
] as const;

function Setup() {
  const [ready, setReady] = useState<Ready | null>(null);
  const [offline, setOffline] = useState(false);
  useEffect(() => { getReady().then(setReady).catch(() => setOffline(true)); }, []);
  if (offline) return <p role="alert">Cannot reach the local service. Restart with <code>jma start</code>.</p>;
  if (!ready) return <p>Loading…</p>;
  const ai = ready.capabilities.openrouter.status;
  return (
    <section aria-labelledby="h-setup">
      <h1 id="h-setup">Setup and sources</h1>
      <p>Service {ready.ready ? "ready" : "not ready"} · schema v{ready.schema_version} · app v{ready.app_version}</p>
      <ul>
        {Object.entries(ready.checks).map(([k, v]) => <li key={k}>{k}: {v ? "ok" : "FAILED"}</li>)}
      </ul>
      <p>AI: {ai === "ok" ? "OpenRouter key found." : "No OpenRouter key set. Collecting, searching and counting work without one."}</p>
      <p>Next: choose a market, add a board or paste a listing, then refresh (coming in the next slice).</p>
    </section>
  );
}

const Soon = ({ name }: { name: string }) => <section><h1>{name}</h1><p>Not built yet.</p></section>;

export default function App() {
  return (
    <>
      <nav aria-label="Main">
        {VIEWS.map(([to, label]) => <NavLink key={to} to={to} end>{label}</NavLink>)}
      </nav>
      <main>
        <Routes>
          <Route path="/" element={<Setup />} />
          {VIEWS.slice(1).map(([to, label]) => <Route key={to} path={to} element={<Soon name={label} />} />)}
        </Routes>
      </main>
    </>
  );
}
