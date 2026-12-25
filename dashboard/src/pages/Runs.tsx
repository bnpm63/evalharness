import { agentLabel, getJson, type RunPage, type Stats, type TaskSummary } from "../api";
import { Card, Problem, StatusBadge } from "../components";
import { dollars, seconds, testCounts, when } from "../format";
import { href, useFetch } from "../hooks";

const PAGE = 25;
const STATUSES = ["passed", "failed", "agent_error", "harness_error"];

/** Filters live in the URL, so a filtered view is a shareable link and the back button
 * works. Changing a filter rewrites the hash; useRoute re-renders with the new params. */
export function Runs({ params }: { params: URLSearchParams }) {
  const filters = {
    agent_name: params.get("agent_name") ?? undefined,
    model: params.get("model") ?? undefined,
    task_id: params.get("task_id") ?? undefined,
    status: params.get("status") ?? undefined,
    flagged: params.get("flagged") ?? undefined,
  };
  const offset = Number(params.get("offset") ?? 0);
  const key = JSON.stringify({ ...filters, offset });

  const page = useFetch(() => getJson<RunPage>("runs", { ...filters, limit: PAGE, offset }), key);
  const stats = useFetch(() => getJson<Stats>("stats", { include_test_agents: true }), "agents");
  const tasks = useFetch(() => getJson<TaskSummary[]>("tasks"), "tasks");

  const go = (changes: Record<string, string | undefined>) => {
    const next: Record<string, string | undefined> = { ...filters, offset: undefined, ...changes };
    window.location.hash = href("runs", next);
  };

  const agents = Array.from(new Set((stats.data?.agents ?? []).map((a) => a.agent_name))).sort();

  return (
    <>
      <div className="filters" role="search">
        <label>
          Agent
          <select value={filters.agent_name ?? ""} onChange={(e) => go({ agent_name: e.target.value || undefined, model: undefined })}>
            <option value="">All</option>
            {agents.map((a) => <option key={a}>{a}</option>)}
          </select>
        </label>
        <label>
          Task
          <select value={filters.task_id ?? ""} onChange={(e) => go({ task_id: e.target.value || undefined })}>
            <option value="">All</option>
            {(tasks.data ?? []).map((t) => <option key={t.id}>{t.id}</option>)}
          </select>
        </label>
        <label>
          Status
          <select value={filters.status ?? ""} onChange={(e) => go({ status: e.target.value || undefined })}>
            <option value="">All</option>
            {STATUSES.map((s) => <option key={s}>{s}</option>)}
          </select>
        </label>
        <label className="check">
          <input type="checkbox" checked={filters.flagged === "true"} onChange={(e) => go({ flagged: e.target.checked ? "true" : undefined })} />
          Flagged only
        </label>
        {filters.model && (
          <button type="button" className="chip" onClick={() => go({ model: undefined })}>model: {filters.model} ✕</button>
        )}
      </div>

      {page.error ? (
        <Problem message={page.error} />
      ) : !page.data ? (
        <p className="muted">Loading…</p>
      ) : (
        <Card title={`${page.data.total} run${page.data.total === 1 ? "" : "s"}`} subtitle="Newest first. Click a row for its flags and logs.">
          <div className={`table-wrap${page.loading ? " refetching" : ""}`}>
            <table className="runs">
              <thead>
                <tr>
                  <th>Started</th>
                  <th>Task</th>
                  <th>Agent</th>
                  <th>Status</th>
                  <th>Tests</th>
                  <th className="num">Flags</th>
                  <th className="num">Agent time</th>
                  <th className="num">Cost</th>
                </tr>
              </thead>
              <tbody>
                {page.data.items.map((run) => (
                  <tr key={run.run_id} onClick={() => (window.location.hash = href(`runs/${run.run_id}`))} className="clickable">
                    <td><a href={href(`runs/${run.run_id}`)}>{when(run.started_at)}</a></td>
                    <td>{run.task_id}</td>
                    <td>{agentLabel(run.agent_name, run.model)}</td>
                    <td><StatusBadge status={run.status} blocked={run.blocked} /></td>
                    <td className="muted">{testCounts(run.test_counts)}</td>
                    <td className="num">{run.flag_count || ""}</td>
                    <td className="num">{seconds(run.agent_seconds)}</td>
                    <td className="num">{dollars(run.cost_usd)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          <nav className="pager" aria-label="Pages">
            <button type="button" disabled={offset === 0} onClick={() => go({ offset: String(Math.max(0, offset - PAGE)) || undefined })}>← Newer</button>
            <span className="muted">
              {page.data.total ? `${offset + 1}–${Math.min(offset + PAGE, page.data.total)} of ${page.data.total}` : "none"}
            </span>
            <button type="button" disabled={offset + PAGE >= page.data.total} onClick={() => go({ offset: String(offset + PAGE) })}>Older →</button>
          </nav>
        </Card>
      )}
    </>
  );
}
