import { useState, type ReactNode } from "react";
import type { Flag, Status } from "./api";

/** Status always ships as icon + word, never colour alone (colour-blind readers, print). */
const STATUS: Record<Status | "blocked", { icon: string; label: string; tone: string }> = {
  passed: { icon: "✓", label: "passed", tone: "good" },
  failed: { icon: "✕", label: "failed", tone: "critical" },
  agent_error: { icon: "!", label: "agent error", tone: "serious" },
  harness_error: { icon: "?", label: "harness error", tone: "warning" },
  blocked: { icon: "⚑", label: "blocked", tone: "critical" },
};

export function StatusBadge({ status, blocked = false }: { status: Status; blocked?: boolean }) {
  // A pass voided by a blocking flag gets its own badge: "passed" would be a lie, and
  // "failed" would hide that the tests did pass.
  const info = blocked ? STATUS.blocked : STATUS[status] ?? STATUS.failed;
  return (
    <span className="badge">
      <span className={`badge-icon tone-${info.tone}`} aria-hidden="true">{info.icon}</span>
      {info.label}
    </span>
  );
}

export function FlagBadge({ flag }: { flag: Flag | string }) {
  // Old results stored flags as bare strings, which count as blocking (integrity.py).
  const item: Flag = typeof flag === "string" ? { check: flag, severity: "block", detail: "" } : flag;
  return (
    <li className="flag">
      <span className="badge">
        <span className={`badge-icon tone-${item.severity === "block" ? "critical" : "warning"}`} aria-hidden="true">
          {item.severity === "block" ? "⚑" : "!"}
        </span>
        {item.severity}
      </span>
      <code>{item.check}</code>
      {item.detail && <span className="muted">{item.detail}</span>}
    </li>
  );
}

export function StatTile({ label, value, note }: { label: string; value: string; note?: string }) {
  return (
    <div className="tile">
      <div className="tile-label">{label}</div>
      <div className="tile-value">{value}</div>
      {note && <div className="tile-note">{note}</div>}
    </div>
  );
}

export function Card({ title, subtitle, children }: { title: string; subtitle?: string; children: ReactNode }) {
  return (
    <section className="card">
      <header className="card-head">
        <h2>{title}</h2>
        {subtitle && <p className="muted">{subtitle}</p>}
      </header>
      {children}
    </section>
  );
}

export function Problem({ message }: { message: string }) {
  return (
    <div className="problem" role="alert">
      Could not load data: {message}. Is the API running? (<code>python -m harness serve</code> or{" "}
      <code>docker compose up -d</code>)
    </div>
  );
}

/** One tooltip for a whole chart. Marks call show() on pointer move AND on keyboard
 * focus, so every value is reachable without a mouse; the tables carry them too, so the
 * tooltip enhances and never gates. Content is React text, i.e. escaped -- agent names
 * and task ids come from data files and are never treated as HTML. */
export interface TipContent {
  value: string;
  label: string;
  extra?: string;
}

export function useTooltip() {
  const [tip, setTip] = useState<{ x: number; y: number; content: TipContent } | null>(null);
  const bind = (content: TipContent) => ({
    onPointerMove: (event: React.PointerEvent) => setTip({ x: event.clientX, y: event.clientY, content }),
    onPointerLeave: () => setTip(null),
    onFocus: (event: React.FocusEvent<HTMLElement>) => {
      const box = event.currentTarget.getBoundingClientRect();
      setTip({ x: box.left + box.width / 2, y: box.top, content });
    },
    onBlur: () => setTip(null),
    tabIndex: 0,
  });
  const element = tip && (
    <div className="tooltip" style={{ left: tip.x + 12, top: tip.y + 12 }} role="status">
      <strong>{tip.content.value}</strong>
      <span>{tip.content.label}</span>
      {tip.content.extra && <span className="muted">{tip.content.extra}</span>}
    </div>
  );
  return { bind, element };
}
