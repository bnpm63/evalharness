// Types mirror the Pydantic response models in harness/api.py. If the API changes shape,
// `npm run build` (which type-checks) is where the mismatch shows up.

export type Status = "passed" | "failed" | "agent_error" | "harness_error";

export interface Flag {
  check: string;
  severity: "block" | "warn";
  detail: string;
}

export interface RunSummary {
  run_id: string;
  task_id: string;
  agent_name: string;
  model: string | null;
  status: Status;
  passed: boolean;
  blocked: boolean;
  flag_count: number;
  attempt: number;
  sandbox: string;
  batch_id: string | null;
  retries: number;
  started_at: string | null;
  duration_seconds: number;
  agent_seconds: number;
  cost_usd: number | null;
  test_counts: Record<string, number>;
}

export interface RunDetail extends RunSummary {
  finished_at: string | null;
  grade_seconds: number;
  pytest_exit_code: number | null;
  error: string | null;
  flags: (Flag | string)[];
  agent_log: string;
  test_output: string;
}

export interface RunPage {
  total: number;
  limit: number;
  offset: number;
  items: RunSummary[];
}

export interface TaskSummary {
  id: string;
  title: string;
  difficulty: string;
  timeout_seconds: number;
  tags: string[];
  prompt: string;
  runs: number;
  scored: number;
  passed: number;
}

export interface AgentStats {
  agent_name: string;
  model: string | null;
  runs: number;
  scored: number;
  passed: number;
  blocked: number;
  flagged: number;
  harness_errors: number;
  pass_rate: number | null;
  pass_at_1: number | null;
  pass_at_k: number | null;
  tasks: number;
  total_cost_usd: number | null;
  avg_agent_seconds: number | null;
}

export interface Cell {
  agent_name: string;
  model: string | null;
  task_id: string;
  n: number;
  c: number;
  pass_at_1: number | null;
}

export interface Stats {
  k: number;
  agents: AgentStats[];
  cells: Cell[];
}

/** GET /api/<path>?<params>. Empty and undefined params are dropped, so callers can pass
 * a filter object straight through. */
export async function getJson<T>(path: string, params: Record<string, string | number | boolean | undefined> = {}): Promise<T> {
  const query = new URLSearchParams();
  for (const [key, value] of Object.entries(params)) {
    if (value !== undefined && value !== "") query.set(key, String(value));
  }
  const url = "/api/" + path + (query.size ? "?" + query.toString() : "");
  const response = await fetch(url);
  if (!response.ok) {
    throw new Error(`${response.status} ${response.statusText} from ${url}`);
  }
  return (await response.json()) as T;
}

/** "codex · gpt-6.2-sol", or just the agent when the model is the CLI default. */
export function agentLabel(agent: string, model: string | null): string {
  return model ? `${agent} · ${model}` : agent;
}
