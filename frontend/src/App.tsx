import { NavLink, Route, Routes, useLocation } from "react-router-dom";
import { KEYS } from "./filters";
import Ask from "./Ask";
import { JobList_, JobPage } from "./Jobs";
import Market from "./Market";
import Settings from "./Settings";
import Setup from "./Setup";
import Study from "./Study";

const VIEWS = [
  ["/", "Setup and sources"], ["/market", "Market overview"], ["/jobs", "Job explorer"],
  ["/ask", "Ask the analyst"], ["/study", "Study list"], ["/settings", "Settings"],
] as const;

export default function App() {
  const { search } = useLocation();
  const sp = new URLSearchParams(search);
  const keep = new URLSearchParams(KEYS.filter((k) => sp.get(k)).map((k) => [k, sp.get(k)!]));
  const withFilters = (to: string) => (["/market", "/jobs", "/ask"].includes(to) && keep.size ? `${to}?${keep}` : to);
  return (
    <div className="shell">
      <nav className="side" aria-label="Main">
        <div className="brand">Job Market Analyst</div>
        {VIEWS.map(([to, label]) => <NavLink key={to} to={withFilters(to)} end={to === "/"}>{label}</NavLink>)}
      </nav>
      <main>
        <Routes>
          <Route path="/" element={<Setup />} />
          <Route path="/market" element={<Market />} />
          <Route path="/jobs" element={<JobList_ />} />
          <Route path="/jobs/:id" element={<JobPage />} />
          <Route path="/ask" element={<Ask />} />
          <Route path="/ask/:id" element={<Ask />} />
          <Route path="/study" element={<Study />} />
          <Route path="/settings" element={<Settings />} />
          <Route path="*" element={<p>Page not found. Use the menu.</p>} />
        </Routes>
      </main>
    </div>
  );
}
