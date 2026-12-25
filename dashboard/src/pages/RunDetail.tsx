import { agentLabel, getJson, type RunDetail as Detail } from "../api";
import { Card, FlagBadge, Problem, StatusBadge } from "../components";
import { dollars, seconds, testCounts, when } from "../format";
import { href, useFetch } from "../hooks";

export function RunDetail({ runId }: { runId: string }) {
  const run = useFetch(() => getJson<Detail>(`runs/${encodeURIComponent(runId)}`), runId);

  if (run.error) return <Problem message={run.error} />;
  if (!run.data) return <p className="muted">Loading…</p>;
  const r = run.data;

  const facts: [string, string][] = [
    ["Task", r.task_id],
    ["Agent", agentLabel(r.agent_name, r.model)],
    ["Attempt", String(r.attempt)],
    ["Sandbox", r.sandbox],
    ["Started", when(r.started_at)],
    ["Agent time", seconds(r.agent_seconds)],
    ["Grading time", seconds(r.grade_seconds)],
    ["Cost", dollars(r.cost_usd)],
    ["Hidden tests", testCounts(r.test_counts)],
    ["pytest exit code", r.pytest_exit_code === null ? "—" : String(r.pytest_exit_code)],
    ["Retries", String(r.retries)],
    ["Batch", r.batch_id ?? "—"],
  ];

  return (
    <>
      <p><a href={href("runs")}>← All runs</a></p>
      <div className="detail-head">
        <h1><code>{r.run_id}</code></h1>
        <StatusBadge status={r.status} blocked={r.blocked} />
      </div>
      {r.blocked && (
        <p className="callout">The hidden tests passed, but a blocking integrity flag means this run does not count as a pass.</p>
      )}

      <Card title="Summary">
        <dl className="facts">
          {facts.map(([k, v]) => (
            <div key={k}><dt>{k}</dt><dd>{v}</dd></div>
          ))}
        </dl>
        {r.error && <p className="error-line"><strong>Error:</strong> {r.error}</p>}
      </Card>

      <Card title={`Integrity flags (${r.flags.length})`} subtitle="block = cannot count as a pass. warn = worth a look, not proof.">
        {r.flags.length ? <ul className="flags">{r.flags.map((f, i) => <FlagBadge key={i} flag={f} />)}</ul> : <p className="muted">None.</p>}
      </Card>

      <Card title="Hidden test output">
        <pre className="log">{r.test_output || "(no output: grading did not run)"}</pre>
      </Card>

      <Card title="Agent log">
        <details>
          <summary>Show the agent's transcript ({r.agent_log.length.toLocaleString("en-US")} characters)</summary>
          <pre className="log">{r.agent_log || "(empty)"}</pre>
        </details>
      </Card>
    </>
  );
}
