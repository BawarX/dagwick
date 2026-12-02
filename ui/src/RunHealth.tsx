import { fetchHealth, useLoad } from "./api";
import { AirflowLink, runPath } from "./components";
import { FreshnessLine } from "./Freshness";
import type { RunHealth as Health, StripRun, Verdict, VerdictKind } from "./types";

export function duration(seconds: number): string {
  if (seconds < 60) return `${Math.round(seconds)} s`;
  if (seconds < 3600) return `${Math.round(seconds / 60)} min`;
  const h = Math.floor(seconds / 3600);
  const m = Math.round((seconds % 3600) / 60);
  return m ? `${h} h ${m} min` : `${h} h`;
}

export function ago(iso: string, now = Date.now()): string {
  const minutes = Math.max(0, Math.round((now - Date.parse(iso)) / 60000));
  if (minutes < 60) return `${minutes} min ago`;
  const hours = Math.round(minutes / 60);
  if (hours < 48) return `${hours} h ago`;
  return `${Math.round(hours / 24)} days ago`;
}

export function trendText(pct: number | null): string | undefined {
  if (pct === null || Math.abs(pct) < 10) return pct === null ? undefined : "steady";
  return pct > 0 ? `${pct}% slower than before` : `${-pct}% faster than before`;
}

export function RunHealth({ dagId }: { dagId: string }) {
  const { data, error } = useLoad((s) => fetchHealth(dagId, s), [dagId]);
  if (error) return null;
  if (!data) return null;
  return <HealthPanel health={data} dagId={dagId} />;
}

const TONE: Record<VerdictKind, "pass" | "warn" | "fail" | "muted"> = {
  healthy: "pass",
  flaky: "warn",
  slower: "warn",
  stale: "warn",
  failed: "fail",
  broken: "fail",
  not_enough: "muted",
};

/** Text with `task names` in backticks, shown as code. */
export function withCode(text: string) {
  return text.split("`").map((part, i) => (i % 2 ? <code key={i}>{part}</code> : part));
}

export function VerdictLine({ verdict }: { verdict: Verdict }) {
  return (
    <p className={`dagwick-verdict dagwick-verdict--${TONE[verdict.kind] ?? "muted"}`}>
      <strong>{verdict.label}:</strong> {withCode(verdict.text)}
    </p>
  );
}

/** What a square says to screen readers and on hover: the state is never colour alone. */
export function runLabel(run: StripRun, now?: number): string {
  const state = run.state === "failed" && run.failed_task ? `failed in ${run.failed_task}` : run.state;
  return `${run.run_id}: ${state}${run.end ? `, ${ago(run.end, now)}` : ""}`;
}

export function RunStrip({ runs, total, dagId, now }: { runs: StripRun[]; total: number; dagId: string; now?: number }) {
  if (!runs.length) return null;
  const caption = runs.length < total ? `Last ${runs.length} of ${total} runs` : `${runs.length} runs`;
  return (
    <div className="dagwick-strip-wrap">
      <ol className="dagwick-strip" aria-label={`${caption}, oldest to newest`}>
        {runs.map((r) => {
          const label = runLabel(r, now);
          return (
            <li key={r.run_id}>
              <AirflowLink
                to={runPath(dagId, r.run_id)}
                className={`dagwick-run dagwick-run--${r.state === "failed" ? "failed" : r.state === "success" ? "success" : "other"}`}
                title={label}
                aria-label={label}
              >
                {null}
              </AirflowLink>
            </li>
          );
        })}
      </ol>
      <div className="dagwick-strip-ends dagwick-muted" aria-hidden="true">
        <span>oldest</span>
        <span>{caption}</span>
        <span>newest</span>
      </div>
    </div>
  );
}

export function HealthPanel({ health, dagId, now }: { health: Health; dagId: string; now?: number }) {
  const h = health;
  return (
    <section className="dagwick-health" aria-label="Run health">
      <div className="dagwick-health-head">
        <span className="dagwick-side-title">Run health</span>
        <span className="dagwick-muted">last {h.window_days} days · not part of the score</span>
      </div>
      {h.runs === 0 ? (
        <>
          {h.freshness && <FreshnessLine freshness={h.freshness} />}
          <p className="dagwick-muted dagwick-health-empty">No finished runs in the last {h.window_days} days.</p>
        </>
      ) : (
        <>
          {h.verdict && <VerdictLine verdict={h.verdict} />}
          {h.strip && <RunStrip runs={h.strip} total={h.runs} dagId={dagId} now={now} />}
          {h.freshness && <FreshnessLine freshness={h.freshness} />}
          <div className="dagwick-cats">
          <Tile
            label="Runs succeeded"
            value={`${h.success_rate}%`}
            sub={`${h.succeeded} of ${h.runs}${h.truncated ? "+" : ""} runs`}
            tone={h.success_rate !== null && h.success_rate < 90 ? "fail" : "pass"}
          />
          <Tile
            label="Tasks retried"
            value={h.retry_rate === null ? "–" : `${h.retry_rate}%`}
            sub={`${h.tasks_retried} of ${h.tasks_finished} tasks`}
            tone={h.retry_rate !== null && h.retry_rate >= 10 ? "warn" : undefined}
          />
          <Tile
            label="Typical run"
            value={h.median_seconds === null ? "–" : duration(h.median_seconds)}
            sub={trendText(h.duration_trend_pct) ?? "not enough runs for a trend"}
            tone={h.duration_trend_pct !== null && h.duration_trend_pct >= 25 ? "warn" : undefined}
          />
          <Tile
            label="Last run"
            value={h.last_state ? h.last_state[0].toUpperCase() + h.last_state.slice(1) : "–"}
            sub={h.last_end ? ago(h.last_end, now) : ""}
            tone={h.last_state === "failed" ? "fail" : h.last_state === "success" ? "pass" : undefined}
          />
          </div>
        </>
      )}
    </section>
  );
}

function Tile({ label, value, sub, tone }: { label: string; value: string; sub: string; tone?: "pass" | "warn" | "fail" }) {
  return (
    <div className={`dagwick-cat dagwick-htile${tone ? ` dagwick-htile--${tone}` : ""}`}>
      <div className="dagwick-cat-head">
        <span>{label}</span>
      </div>
      <div className="dagwick-htile-value">{value}</div>
      <div className="dagwick-muted dagwick-htile-sub">{sub}</div>
    </div>
  );
}
