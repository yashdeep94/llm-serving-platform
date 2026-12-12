import { useEffect, useState } from "react";
import { authHeader } from "../lib/auth";

interface Quota {
  enabled: boolean;
  balance?: number;
  capacity?: number;
  refill_per_second?: number;
  authenticated?: boolean;
}

/**
 * The token budget, shown ambiently.
 *
 * This is the one place the product UI admits the system is finite, and it is
 * the whole argument for putting it there: a limit you can see approaching is
 * a feature, while a limit that fires without warning is a punishment. It sits
 * at the foot of the sidebar rather than above the composer so it informs
 * without nagging.
 *
 * It obeys the app's colour rule exactly -- grey while there is budget, amber
 * as it runs down, red when nearly spent. Nothing else on this surface is
 * allowed to use those colours, so when the room sees amber they know what it
 * means without a legend.
 *
 * If limiting is off, this renders NOTHING. A meter showing a budget that is
 * not being enforced is worse than no meter.
 */
export function QuotaMeter({
  refreshKey,
  syncOn,
}: {
  refreshKey: number;
  /** Whether conversations are actually reaching the account. Passed in
   *  rather than inferred here: it depends on BOTH a verified sign-in and a
   *  deployment that has somewhere to put them, and this component can see
   *  neither. Guessing would make the line below a promise we cannot keep. */
  syncOn: boolean;
}) {
  const [quota, setQuota] = useState<Quota | null>(null);

  useEffect(() => {
    let alive = true;
    const load = async () => {
      try {
        // With the bearer token: /v1/quota keys the bucket off the verified
        // identity, so without it a signed-in user is shown the ANONYMOUS
        // budget -- the one piece of UI whose entire job is to justify
        // signing in, reporting that signing in changed nothing.
        const res = await fetch("/v1/quota", { headers: authHeader() });
        if (!res.ok) return;
        const data: Quota = await res.json();
        if (alive) setQuota(data);
      } catch {
        /* the meter is never worth an error state of its own */
      }
    };
    load();
    const t = setInterval(load, 15000);
    return () => {
      alive = false;
      clearInterval(t);
    };
  }, [refreshKey]);

  if (!quota?.enabled || quota.capacity == null || quota.balance == null) {
    return null;
  }

  const frac = Math.max(0, Math.min(1, quota.balance / quota.capacity));
  const tone =
    frac < 0.12 ? "bg-alarm" : frac < 0.35 ? "bg-signal" : "bg-ink/45";
  const label =
    frac < 0.12 ? "text-alarm" : frac < 0.35 ? "text-signal" : "text-ink-faint";

  return (
    <div className="pad-safe-bottom-sm px-3 pt-2">
      {/* Where the honest statement about storage actually lives now. It used
          to sit in Sidebar's `sessions.length === 0` branch, which Chat.tsx
          guarantees is never reached -- so the app claimed cross-device sync
          in the sign-in dialog and never once said the true thing. */}
      <p className="mb-2 text-[11.5px] leading-snug text-ink-faint">
        {syncOn
          ? "Conversations are saved to your account."
          : "Conversations are stored on this device."}
      </p>
      <div className="mb-1.5 flex items-baseline justify-between">
        <span className="text-[11.5px] text-ink-faint">Token budget</span>
        <span className={`tabular text-[11.5px] ${label}`}>
          {quota.balance.toLocaleString()}
        </span>
      </div>
      <div
        className="h-1 w-full overflow-hidden rounded-full bg-rule"
        role="meter"
        aria-valuenow={quota.balance}
        aria-valuemin={0}
        aria-valuemax={quota.capacity}
        aria-label="Remaining token budget"
      >
        <div
          className={`meter-fill h-full rounded-full ${tone}`}
          style={{ width: `${frac * 100}%` }}
        />
      </div>
      {frac < 0.35 && (
        <p className="mt-1.5 text-[11px] leading-snug text-ink-soft">
          Refills at {Math.round(quota.refill_per_second ?? 0)} tokens a second.
        </p>
      )}
    </div>
  );
}
