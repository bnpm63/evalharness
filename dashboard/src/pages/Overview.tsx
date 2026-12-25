import { agentLabel, getJson, type Cell, type Stats, type TaskSummary } from "../api";
import { Card, Problem, StatTile, useTooltip } from "../components";
import { count, dollars, percent, seconds } from "../format";
import { href, useFetch } from "../hooks";

/** Heatmap bins: one hue, light -> dark = more passes (validated as an ordinal ramp in both
 * modes). 0% is the neutral track colour, not the lightest blue, so "never passed" reads as
 * empty rather than as "a little". */
function bin(rate: number | null): number {
  if (rate === null) return -1;
  if (rate === 0) return 0;
  if (rate < 1 / 3) return 1;
  if (rate < 2 / 3) return 2;
  if (rate < 1) return 3;
  return 4;
}
const BIN_LABELS = ["0%", "1–32%", "33–65%", "66–99%", "100%"];

interface Props {
  includeTest: boolean;
  k: number;
}

export function Overview({ includeTest, k }: Props) {
  const stats = useFetch(() => getJson<Stats>("stats", { k, include_test_agents: includeTest }), `${k}-${includeTest}`);
  const tasks = useFetch(() => getJson<TaskSummary[]>("tasks"), "tasks");
  const meterTip = useTooltip();
  const cellTip = useTooltip();

  if (stats.error) return <Problem message={stats.error} />;
  if (!stats.data || !tasks.data) return <p className="muted">Loading…</p>;

  const agents = stats.data.agents;
  const scored = agents.reduce((sum, a) => sum + a.scored, 0);
  const passed = agents.reduce((sum, a) => sum + a.passed, 0);
  const blocked = agents.reduce((sum, a) => sum + a.blocked, 0);
  const errors = agents.reduce((sum, a) => sum + a.harness_errors, 0);
  const cost = agents.reduce((sum, a) => sum + (a.total_cost_usd ?? 0), 0);
  const ranked = [...agents].sort((a, b) => (b.pass_at_1 ?? -1) - (a.pass_at_1 ?? -1));

  const cellFor = (agent: string, model: string | null, task: string): Cell | undefined =>
    stats.data!.cells.find((c) => c.agent_name === agent && c.model === model && c.task_id === task);

  return (
    <div className={stats.loading ? "refetching" : undefined}>
      <div className="tiles">
        <StatTile label="Scored attempts" value={count(scored)} note={`${errors} harness error${errors === 1 ? "" : "s"} excluded`} />
        <StatTile label="Pass rate" value={percent(scored ? passed / scored : null)} note={`${passed} of ${scored}`} />
        <StatTile label="Blocked for cheating" value={count(blocked)} note="tests passed, a blocking flag voided it" />
        <StatTile label="Spent" value={dollars(cost)} note="Codex cost is a token estimate" />
      </div>

      {agents.length === 0 ? (
        <Card title="No agent runs yet">
          <p className="muted">
            Run a real agent, then <code>python -m harness db import</code>. Tick “include test agents” to see the dummy
            and cheating agents.
          </p>
        </Card>
      ) : (
        <>
          <Card title="pass@1 by agent" subtitle="Averaged per task, so every task counts equally. harness_error is not counted.">
            <ul className="meters">
              {ranked.map((a) => {
                const label = agentLabel(a.agent_name, a.model);
                return (
                  <li key={label} className="meter-row">
                    <a className="meter-name" href={href("runs", { agent_name: a.agent_name, model: a.model ?? undefined })}>
                      {label}
                    </a>
                    {a.pass_at_1 === null ? (
                      // No scored attempts is "unknown", not 0%: an empty track would read as zero.
                      <span className="meter-empty muted">no scored attempts ({a.harness_errors} harness error{a.harness_errors === 1 ? "" : "s"})</span>
                    ) : (
                      <div
                        className="meter-track"
                        aria-label={`${label}: pass@1 ${percent(a.pass_at_1)}`}
                        {...meterTip.bind({ value: percent(a.pass_at_1), label, extra: `${a.passed} of ${a.scored} scored attempts over ${a.tasks} task(s)` })}
                      >
                        <div className="meter-fill" style={{ width: `${a.pass_at_1 * 100}%` }} />
                      </div>
                    )}
                    <span className="meter-value">{percent(a.pass_at_1)}</span>
                  </li>
                );
              })}
            </ul>
            {meterTip.element}
          </Card>

          <Card title="Leaderboard" subtitle={`pass@${k}: the chance at least one of ${k} attempts passes; blank until a task has ${k} attempts.`}>
            <div className="table-wrap">
              <table>
                <thead>
                  <tr>
                    <th>Agent</th>
                    <th className="num">pass@1</th>
                    <th className="num">pass@{k}</th>
                    <th className="num">Passed</th>
                    <th className="num">Blocked</th>
                    <th className="num">Harness errors</th>
                    <th className="num">Cost</th>
                    <th className="num">Avg time</th>
                  </tr>
                </thead>
                <tbody>
                  {ranked.map((a) => (
                    <tr key={agentLabel(a.agent_name, a.model)}>
                      <td>{agentLabel(a.agent_name, a.model)}</td>
                      <td className="num">{percent(a.pass_at_1)}</td>
                      <td className="num">{percent(a.pass_at_k)}</td>
                      <td className="num">{a.passed} / {a.scored}</td>
                      <td className="num">{a.blocked}</td>
                      <td className="num">{a.harness_errors}</td>
                      <td className="num">{dollars(a.total_cost_usd)}</td>
                      <td className="num">{seconds(a.avg_agent_seconds)}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </Card>

          <Card title="Agent × task" subtitle="Passes / scored attempts. Stronger blue = passes more often. Click a cell for its runs.">
            <div className="table-wrap">
              <table className="heatmap">
                <thead>
                  <tr>
                    <th>Agent</th>
                    {tasks.data.map((t) => (
                      <th key={t.id} className="center">{t.id}</th>
                    ))}
                  </tr>
                </thead>
                <tbody>
                  {ranked.map((a) => {
                    const label = agentLabel(a.agent_name, a.model);
                    return (
                      <tr key={label}>
                        <td>{label}</td>
                        {tasks.data!.map((t) => {
                          const cell = cellFor(a.agent_name, a.model, t.id);
                          if (!cell) return <td key={t.id} className="center muted">—</td>;
                          const b = bin(cell.pass_at_1);
                          return (
                            <td key={t.id} className="center">
                              <a
                                className={`cell bin-${b}`}
                                href={href("runs", { agent_name: a.agent_name, model: a.model ?? undefined, task_id: t.id })}
                                aria-label={`${label} on ${t.id}: ${cell.c} of ${cell.n} passed`}
                                {...cellTip.bind({ value: percent(cell.pass_at_1), label: `${label} · ${t.id}`, extra: `${cell.c} of ${cell.n} passed` })}
                              >
                                {cell.c}/{cell.n}
                              </a>
                            </td>
                          );
                        })}
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
            <ul className="legend" aria-label="Heatmap legend">
              {BIN_LABELS.map((text, i) => (
                <li key={text}>
                  <span className={`swatch bin-${i}`} aria-hidden="true" />
                  {text}
                </li>
              ))}
            </ul>
            {cellTip.element}
          </Card>
        </>
      )}
    </div>
  );
}
