import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import { href, useRoute } from "./hooks";
import { Overview } from "./pages/Overview";
import { RunDetail } from "./pages/RunDetail";
import { Runs } from "./pages/Runs";
import { Tasks } from "./pages/Tasks";
import "./styles.css";

function App() {
  const route = useRoute();
  const [section, id] = route.path;
  // Overview options live in the URL too, like the Runs filters: every view is a link.
  const includeTest = route.params.get("test") === "1";
  const k = Number(route.params.get("k") ?? 3) || 3;
  const setOverview = (changes: { test?: boolean; k?: number }) => {
    const test = changes.test ?? includeTest;
    const nextK = changes.k ?? k;
    window.location.hash = href("", { test: test ? "1" : undefined, k: nextK === 3 ? undefined : String(nextK) });
  };

  let page;
  if (section === "runs" && id) page = <RunDetail runId={id} />;
  else if (section === "runs") page = <Runs params={route.params} />;
  else if (section === "tasks") page = <Tasks />;
  else
    page = (
      <>
        <div className="filters">
          <label className="check">
            <input type="checkbox" checked={includeTest} onChange={(e) => setOverview({ test: e.target.checked })} />
            Include test agents (dummy, cheat)
          </label>
          <label>
            k for pass@k
            <select value={k} onChange={(e) => setOverview({ k: Number(e.target.value) })}>
              {[1, 3, 5, 10].map((n) => <option key={n} value={n}>{n}</option>)}
            </select>
          </label>
        </div>
        <Overview includeTest={includeTest} k={k} />
      </>
    );

  const tab = (name: string, label: string) => (
    <a href={href(name)} aria-current={(section ?? "") === name ? "page" : undefined}>{label}</a>
  );

  return (
    <div className="app">
      <header className="top">
        <span className="brand">Agent Eval Harness</span>
        <nav>
          {tab("", "Overview")}
          {tab("runs", "Runs")}
          {tab("tasks", "Tasks")}
          <a href="/docs" target="_blank" rel="noreferrer">API docs ↗</a>
        </nav>
      </header>
      <main>{page}</main>
    </div>
  );
}

createRoot(document.getElementById("root")!).render(
  <StrictMode>
    <App />
  </StrictMode>,
);
