import { useEffect, useState } from "react";
import { RotateCw } from "lucide-react";
import type { Failure } from "../lib/types";

/**
 * Failure states, written as direction rather than apology.
 *
 * The two 429s say genuinely different things and the user can act on the
 * difference, so they are never collapsed into "too many requests":
 *
 *   at_capacity   the system is full. Waiting works. Nothing is wrong with
 *                 what you asked for.
 *   rate_limited  you personally have spent your budget. Waiting works, but
 *                 for a different reason and usually for longer.
 *
 * A 504 is the one failure we treat as ours to explain, because it means the
 * load balancer gave up before we did -- the exact outcome admission control
 * exists to replace.
 */

function useCountdown(seconds: number | undefined): number {
  const [left, setLeft] = useState(seconds ?? 0);
  useEffect(() => {
    setLeft(seconds ?? 0);
    if (!seconds) return;
    const t = setInterval(
      () =>
        setLeft((v) => {
          // Stop the clock at zero instead of ticking once a second for as
          // long as the notice is on screen.
          if (v <= 1) clearInterval(t);
          return v > 0 ? v - 1 : 0;
        }),
      1000,
    );
    return () => clearInterval(t);
  }, [seconds]);
  return left;
}

interface Copy {
  heading: string;
  body: string;
  tone: "signal" | "alarm" | "quiet";
}

function copyFor(f: Failure, left: number): Copy {
  switch (f.kind) {
    case "at_capacity":
      return {
        tone: "signal",
        heading: "The model is busy",
        body:
          (f.inflight ? `${f.inflight} requests are ahead of you. ` : "") +
          (left > 0
            ? `Try again in ${left}s.`
            : "Try again — this usually clears in a few seconds."),
      };
    case "rate_limited":
      return {
        tone: "signal",
        heading: "You've used your token budget",
        body:
          left > 0
            ? `It refills continuously. You'll have more in about ${left}s.`
            : "It refills continuously — you should have more now.",
      };
    case "max_tokens_too_large":
      return {
        tone: "quiet",
        heading: "That response length is too long",
        body: `The limit is ${f.detail ?? "a few thousand"} tokens per message.`,
      };
    case "context_full":
      return {
        tone: "quiet",
        heading: "This conversation is too long",
        body:
          "The model can only hold so much at once. Start a new chat to keep " +
          "going, or shorten your message.",
      };
    case "blocked":
      return {
        tone: "quiet",
        heading: "I can't answer that one",
        body: "The request was stopped by the safety filter.",
      };
    case "upstream":
      return {
        tone: "alarm",
        heading:
          f.detail === "timeout" ? "That took too long" : "The model didn't respond",
        body:
          f.detail === "timeout"
            ? "The request was dropped before it finished. Try a shorter message."
            : "Something went wrong between here and the model. Try again.",
      };
    case "network":
      return {
        tone: "alarm",
        heading: "Lost connection",
        body: "Check your network and try again.",
      };
    case "stopped":
      return { tone: "quiet", heading: "Stopped", body: "" };
  }
}

export function Notice({
  failure,
  onRetry,
}: {
  failure: Failure;
  onRetry?: () => void;
}) {
  const left = useCountdown(failure.retryAfterS);
  const { heading, body, tone } = copyFor(failure, left);

  if (failure.kind === "stopped") {
    // "The model released its slot" was operator vocabulary on a reader's
    // screen -- a sequence slot is a vLLM concept, and the person who just
    // pressed Stop already knows it stopped. The throughput point it was
    // making is a good one; it belongs in the operations console, not here.
    return <p className="mt-1 text-[13px] text-ink-faint">Stopped.</p>;
  }

  const border =
    tone === "alarm"
      ? "border-alarm/35 bg-alarm-dim/50"
      : tone === "signal"
        ? "border-signal/35 bg-signal-dim/50"
        : "border-rule bg-paper-sunk";

  return (
    <div
      // max-w, because a notice is an object rather than a band. At the
      // 52rem column width these three short lines were an 832px tinted
      // rectangle with content in the left 190px, which reads as a layout
      // accident rather than a deliberate message.
      className={`mt-2 max-w-[34rem] rounded-xl border px-3.5 py-3 text-[13.5px] ${border}`}
    >
      <p className="font-medium text-ink">{heading}</p>
      {body && <p className="mt-0.5 text-ink-soft">{body}</p>}
      {onRetry && (
        <button
          type="button"
          onClick={onRetry}
          disabled={left > 0}
          className="mt-2.5 inline-flex items-center gap-1.5 rounded border border-ink/20
                     px-2.5 py-1 text-[12.5px] font-medium text-ink transition
                     hover:bg-ink hover:text-paper disabled:cursor-not-allowed
                     disabled:opacity-40 disabled:hover:bg-transparent
                     disabled:hover:text-ink"
        >
          <RotateCw size={12} />
          {left > 0 ? `Retry in ${left}s` : "Try again"}
        </button>
      )}
    </div>
  );
}
