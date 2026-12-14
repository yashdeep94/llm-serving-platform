import { useEffect, useRef, useState } from "react";
import type { GatewayConfig } from "../lib/types";
import { authHeader } from "../lib/auth";

/**
 * The operator surface.
 *
 * This is the product UI's negative: same system, inverted audience. It is
 * built to be projected while a load test runs, so everything here is sized
 * to be read from the back of a room and nothing is sized to be pretty up
 * close.
 *
 * The one thing it must show is the ceiling. A queue that grows until a load
 * balancer kills it looks, on a chart, almost exactly like a queue that grows
 * until admission control stops it -- unless the bound is drawn. So the
 * ceiling is a hard line across the history, and the queue bar hits a literal
 * wall. That image is the argument the whole project makes.
 */

interface Snapshot {
  capacity: number;
  /** null when the engine publishes no Prometheus endpoint, or is restarting. */
  running: number | null;
  waiting: number | null;
  engine_metrics: boolean;
  kv_cache_usage: number | null;
  generation_tokens_total: number | null;
  inflight: number;
  max_inflight: number;
  queue_depth_max: number;
  admission_enabled: boolean;
  counters: Record<string, number>;
}

const POLL_MS = 1000;
const HISTORY = 90;

function Stat({
  label,
  value,
  unit,
  tone = "normal",
}: {
  label: string;
  value: string;
  unit?: string;
  tone?: "normal" | "signal" | "alarm" | "muted";
}) {
  const color =
    tone === "alarm"
      ? "text-alarm"
      : tone === "signal"
        ? "text-signal"
        : tone === "muted"
          ? "text-slate-soft"
          : "text-slate-ink";
  return (
    <div className="px-5 py-4">
      <p className="text-[12px] text-slate-soft">{label}</p>
      <p className={`tabular mt-1 font-mono text-[26px] leading-none ${color}`}>
        {value}
        {unit && <span className="ml-1 text-[13px] text-slate-soft">{unit}</span>}
      </p>
    </div>
  );
}

/** Discrete cells, because sequences are discrete. A bar would imply the
 *  engine can be 60% through a slot, which is not a thing. */
function SlotCells({
  running,
  capacity,
}: {
  running: number | null;
  capacity: number;
}) {
  const cells = Math.min(capacity, 64);
  const scale = capacity / cells;
  // null means unknown, which is NOT the same as zero. Unknown cells are
  // hollow; a genuinely idle engine shows filled-but-unlit ones.
  const lit = running == null ? -1 : Math.round(running / scale);
  return (
    <div className="flex flex-wrap gap-[3px]">
      {Array.from({ length: cells }, (_, i) => (
        <span
          key={i}
          className={`h-5 flex-1 min-w-[6px] rounded-[2px] transition-colors duration-300 ${
            running == null
              ? "border border-slate-rule bg-transparent"
              : i < lit
                ? "bg-live"
                : "bg-slate-rule"
          }`}
        />
      ))}
    </div>
  );
}

function QueueBar({ waiting, ceiling }: { waiting: number | null; ceiling: number }) {
  const frac = waiting == null ? 0 : Math.max(0, Math.min(1, waiting / ceiling));
  const tone = frac >= 1 ? "bg-alarm" : frac > 0.6 ? "bg-signal" : "bg-slate-soft";
  return (
    <div className="relative h-5 w-full overflow-hidden rounded-[3px] bg-slate-rule">
      <div
        className={`h-full transition-[width] duration-300 ${tone}`}
        style={{ width: `${frac * 100}%` }}
      />
      {/* The wall. Requests do not queue past this point; they are shed. It
          has to stay visible when the bar reaches it, which is exactly when
          it matters, so it sits above the fill with its own contrast. */}
      <div className="absolute inset-y-0 right-0 w-[3px] bg-slate-ink" />
      <div className="absolute inset-y-0 right-[3px] w-px bg-slate" />
    </div>
  );
}

function History({ data, ceiling }: { data: number[]; ceiling: number }) {
  const w = 1000;
  const h = 150;
  const max = Math.max(ceiling * 1.25, ...data, 1);
  const step = w / (HISTORY - 1);
  const y = (v: number) => h - (v / max) * h;

  // History enters from the right and scrolls left, so a partly-filled chart
  // is anchored to the right edge rather than stretched to fit. The area must
  // close at the LAST POINT's x, not at the viewBox edge -- closing at `w`
  // paints a filled block across time that has not happened yet.
  const first = (HISTORY - data.length) * step;
  const last = (HISTORY - 1) * step;
  const pts = data.map((v, i) => `${(i + HISTORY - data.length) * step},${y(v)}`);
  const line = pts.length > 1 ? `M${pts.join(" L")}` : "";
  const area =
    pts.length > 1 ? `M${first},${h} L${pts.join(" L")} L${last},${h} Z` : "";

  return (
    <svg
      viewBox={`0 0 ${w} ${h}`}
      preserveAspectRatio="none"
      className="h-[150px] w-full"
      role="img"
      aria-label={`Queue depth over the last ${HISTORY} seconds, against an admission ceiling of ${ceiling}`}
    >
      <path d={area} fill="var(--color-signal)" opacity="0.14" />
      <path d={line} fill="none" stroke="var(--color-signal)" strokeWidth="2" />
      <line
        x1="0"
        x2={w}
        y1={y(ceiling)}
        y2={y(ceiling)}
        stroke="var(--color-alarm)"
        strokeWidth="1.5"
        strokeDasharray="7 5"
      />
    </svg>
  );
}

export function Ops() {
  const [snap, setSnap] = useState<Snapshot | null>(null);
  const [config, setConfig] = useState<GatewayConfig | null>(null);
  const [tps, setTps] = useState<number | null>(null);
  const [history, setHistory] = useState<number[]>([]);
  const [error, setError] = useState(false);
  const prev = useRef<{ tokens: number; at: number } | null>(null);

  // null = still asking, false = this deployment does not expose operations.
  const [available, setAvailable] = useState<boolean | null>(null);

  useEffect(() => {
    // WITH the Authorization header, for the same reason download.ts spells
    // out at length. ops_allowed() resolves the caller's identity from the
    // token and checks it against OPS_ADMINS; a bare fetch sends no token, so
    // the identity is empty, the membership check fails, and require_ops
    // answers 404 -- which this page reports as "this deployment does not
    // publish its capacity metrics".
    //
    // That message was a guess, and it was wrong. The console WAS enabled.
    // It is also why this went unnoticed: a Protection Proxy returns 404
    // rather than 403 precisely so a caller cannot tell "forbidden" from
    // "does not exist", and here the page believed the cover story.
    fetch("/debug/config", { headers: authHeader() })
      .then(async (r) => {
        setAvailable(r.ok);
        return r.ok ? r.json() : null;
      })
      .then(setConfig)
      .catch(() => setAvailable(false));
  }, []);

  useEffect(() => {
    // Don't poll a route this deployment does not serve. Otherwise the page
    // hits /debug/slots once a second forever and logs a 404 each time.
    if (available === false) return;
    let alive = true;
    const tick = async () => {
      try {
        const res = await fetch("/debug/slots", { headers: authHeader() });
        if (!res.ok) throw new Error(String(res.status));
        const data: Snapshot = await res.json();
        if (!alive) return;
        setSnap(data);
        setError(false);
        if (data.waiting != null) {
          setHistory((h) => [...h, data.waiting as number].slice(-HISTORY));
        }

        // tok/s from the counter's slope. A counter plus a clock is a rate;
        // asking the engine for a rate it does not publish is not an option.
        const now = performance.now();
        const total = data.generation_tokens_total;
        if (total != null) {
          if (prev.current) {
            const dt = (now - prev.current.at) / 1000;
            const dv = total - prev.current.tokens;
            if (dt > 0 && dv >= 0) setTps(dv / dt);
          }
          prev.current = { tokens: total, at: now };
        }
      } catch {
        if (alive) setError(true);
      }
    };
    tick();
    const t = setInterval(tick, POLL_MS);
    return () => {
      alive = false;
      clearInterval(t);
    };
  }, [available]);

  const ceiling = snap?.queue_depth_max ?? 30;
  const shed = snap?.counters?.shed ?? 0;
  const limited = snap?.counters?.rate_limited ?? 0;
  const admitted = snap?.counters?.admitted ?? 0;
  const kv = snap?.kv_cache_usage;
  const queueFrac = snap?.waiting != null ? snap.waiting / ceiling : 0;
  const noEngineMetrics = snap != null && !snap.engine_metrics;

  // Still asking. Without this the layout below renders for one round trip
  // with em-dashes everywhere and a GREEN "live" pill -- a dashboard of
  // fabricated health -- before flipping to the refusal. Say nothing until
  // there is something to say.
  if (available === null) {
    return (
      <div className="ops flex min-h-full items-center justify-center bg-slate px-6 text-slate-ink">
        <p className="text-[13px] text-slate-soft">Checking access…</p>
      </div>
    );
  }

  // Reached by typing the URL, or by arriving without a valid operator
  // token. Say that plainly rather than render a dashboard of dashes.
  if (available === false) {
    return (
      <div className="ops flex min-h-full items-center justify-center bg-slate px-6 text-slate-ink">
        <div className="max-w-sm text-center">
          <h1 className="text-[15px] font-medium">Operations is not available</h1>
          {/* This used to name EXPOSE_DEBUG, which is hardcoded on in the
              deployed stack -- so it was never the real reason and it spelled
              an internal env var out to a stranger. On this deployment the
              answer is always one of the two below. */}
          <p className="mt-2 text-[13px] leading-relaxed text-slate-soft">
            The operations console is limited to operators. Sign in on the
            chat page with an operator account, or check that your session
            has not expired.
          </p>
          <a
            href="/"
            className="mt-5 inline-block rounded border border-slate-rule px-3 py-1.5
                       text-[12.5px] text-slate-soft transition hover:text-slate-ink"
          >
            Back to the chat
          </a>
        </div>
      </div>
    );
  }

  return (
    <div className="ops min-h-full bg-slate text-slate-ink">
      <header className="flex flex-wrap items-center gap-x-5 gap-y-2 border-b border-slate-rule px-6 py-4">
        <h1 className="text-[15px] font-medium">Operations</h1>
        <p className="font-mono text-[12.5px] text-slate-soft">
          {config?.served_model_name ?? "—"} on {config?.engine ?? "—"}
        </p>
        <span className="flex items-center gap-1.5 text-[12.5px] text-slate-soft">
          <span
            className={`size-1.5 rounded-full ${error ? "bg-alarm" : "bg-live"}`}
            aria-hidden
          />
          {error ? "no data" : "live"}
        </span>
        {noEngineMetrics && (
          <span className="rounded border border-slate-rule px-2 py-0.5 text-[12px] text-slate-soft">
            engine publishes no metrics
          </span>
        )}
        {snap && !snap.admission_enabled && (
          <span className="rounded border border-signal/40 px-2 py-0.5 text-[12px] text-signal">
            admission control off
          </span>
        )}
        <a
          href="/"
          className="ml-auto text-[12.5px] text-slate-soft transition hover:text-slate-ink"
        >
          Back to chat
        </a>
      </header>

      <div className="px-6 py-7">
        <section className="grid gap-7 lg:grid-cols-2">
          <div>
            <div className="mb-2 flex items-baseline justify-between">
              <h2 className="text-[13px] text-slate-soft">Sequences running</h2>
              <p className="tabular font-mono text-[15px]">
                {snap?.running ?? "—"}
                <span className="text-slate-soft"> / {snap?.capacity ?? 0}</span>
              </p>
            </div>
            <SlotCells running={snap?.running ?? null} capacity={snap?.capacity ?? 32} />
            <p className="mt-2 text-[12px] leading-relaxed text-slate-soft">
              {noEngineMetrics
                ? "This engine exposes no Prometheus endpoint, so its batch is not visible from here. The admission figures below are the gateway's own and are unaffected."
                : "The engine's batch. Capacity is max-num-seqs; the real ceiling is the KV cache pool below it."}
            </p>
          </div>

          <div>
            <div className="mb-2 flex items-baseline justify-between">
              <h2 className="text-[13px] text-slate-soft">Queued, against the ceiling</h2>
              <p
                className={`tabular font-mono text-[15px] ${
                  queueFrac >= 1 ? "text-alarm" : queueFrac > 0.6 ? "text-signal" : ""
                }`}
              >
                {snap?.waiting ?? "—"}
                <span className="text-slate-soft"> / {ceiling}</span>
              </p>
            </div>
            <QueueBar waiting={snap?.waiting ?? null} ceiling={ceiling} />
            <p className="mt-2 text-[12px] leading-relaxed text-slate-soft">
              Past this bound requests are shed with a 429 rather than queued
              behind a timeout they could not meet.
            </p>
          </div>
        </section>

        <section className="mt-8 grid grid-cols-2 divide-slate-rule rounded-lg border border-slate-rule md:grid-cols-3 lg:grid-cols-6 lg:divide-x">
          <Stat
            label="Generation"
            value={tps == null ? "—" : tps.toFixed(1)}
            unit="tok/s"
          />
          <Stat
            label="Gateway in flight"
            value={`${snap?.inflight ?? 0}`}
            unit={`/ ${snap?.max_inflight ?? 0}`}
          />
          <Stat
            label="KV cache"
            value={kv == null ? "—" : `${Math.round(kv * 100)}`}
            unit="%"
            tone={kv != null && kv > 0.9 ? "signal" : "normal"}
          />
          <Stat label="Admitted" value={admitted.toLocaleString()} tone="muted" />
          <Stat
            label="Shed at capacity"
            value={shed.toLocaleString()}
            tone={shed > 0 ? "alarm" : "muted"}
          />
          <Stat
            label="Rate limited"
            value={limited.toLocaleString()}
            tone={limited > 0 ? "signal" : "muted"}
          />
        </section>

        <section className="mt-8">
          <div className="mb-1 flex items-baseline justify-between">
            <h2 className="text-[13px] text-slate-soft">
              Queue depth, last {HISTORY} seconds
            </h2>
            <p className="text-[12px] text-slate-soft">
              <span className="mr-1.5 inline-block h-px w-5 align-middle bg-alarm" />
              admission ceiling, {ceiling}
            </p>
          </div>
          <div className="rounded-lg border border-slate-rule bg-slate-raised px-3 py-3">
            <History data={history} ceiling={ceiling} />
          </div>
        </section>

        {config && (
          <section className="mt-8 border-t border-slate-rule pt-5">
            <dl className="grid grid-cols-2 gap-x-8 gap-y-2 font-mono text-[12.5px] sm:grid-cols-3 lg:grid-cols-4">
              {[
                ["max_num_seqs", config.max_num_seqs],
                ["max_output_tokens", config.max_output_tokens],
                ["queue_depth_max", config.queue_depth_max],
                ["max_inflight", config.max_inflight],
                ["anon_refill_tps", config.anon_refill_tps],
                ["anon_burst_tokens", config.anon_burst_tokens],
                ["user_refill_tps", config.user_refill_tps],
                ["user_burst_tokens", config.user_burst_tokens],
                ["inference_read_timeout_s", config.inference_read_timeout_s],
                ["safety_mode", config.safety_mode],
              ].map(([k, v]) => (
                <div key={String(k)} className="flex justify-between gap-3">
                  <dt className="truncate text-slate-soft">{k}</dt>
                  <dd className="tabular">{v ?? "—"}</dd>
                </div>
              ))}
            </dl>
            {config.redis_backed === false && (
              <p className="mt-4 text-[12.5px] text-signal">
                Redis is not connected, so the limiter and admission control are
                both inactive. Figures above are the engine's only.
              </p>
            )}
          </section>
        )}
      </div>
    </div>
  );
}
