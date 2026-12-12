import { NavLink, Route, Routes } from "react-router-dom";
import { JobList_, JobPage } from "./Jobs";
import Setup from "./Setup";

const VIEWS = [
  ["/", "Setup and sources"], ["/market", "Market overview"], ["/jobs", "Job explorer"],
  ["/ask", "Ask the analyst"], ["/study", "Study list"], ["/settings", "Settings"],
] as const;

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
          <Route path="/jobs" element={<JobList_ />} />
          <Route path="/jobs/:id" element={<JobPage />} />
          {VIEWS.slice(1).filter(([to]) => to !== "/jobs").map(([to, label]) => <Route key={to} path={to} element={<Soon name={label} />} />)}
        </Routes>
      </main>
    </>
  );
}
