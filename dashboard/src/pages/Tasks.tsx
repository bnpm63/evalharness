import { getJson, type TaskSummary } from "../api";
import { Card, Problem } from "../components";
import { percent } from "../format";
import { href, useFetch } from "../hooks";

export function Tasks() {
  const tasks = useFetch(() => getJson<TaskSummary[]>("tasks"), "tasks");
  if (tasks.error) return <Problem message={tasks.error} />;
  if (!tasks.data) return <p className="muted">Loading…</p>;

  return (
    <>
      {tasks.data.map((t) => (
        <Card key={t.id} title={t.title} subtitle={`${t.id} · ${t.difficulty} · ${t.timeout_seconds}s timeout`}>
          <p className="tags">{t.tags.map((tag) => <span key={tag} className="chip static">{tag}</span>)}</p>
          <p>
            <a href={href("runs", { task_id: t.id })}>{t.runs} run{t.runs === 1 ? "" : "s"}</a>
            <span className="muted"> · all agents, test agents included: {t.passed} of {t.scored} scored passed ({percent(t.scored ? t.passed / t.scored : null)})</span>
          </p>
          <h3>Prompt the agent sees</h3>
          <pre className="log prompt">{t.prompt}</pre>
        </Card>
      ))}
    </>
  );
}
