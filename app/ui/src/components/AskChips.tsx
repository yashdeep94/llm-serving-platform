import { useId, useState } from "react";
import type { Ask } from "../lib/types";

/**
 * A clarifying question the model asked, as chips plus an optional
 * "something else" field.
 *
 * THE TURN IS ALREADY OVER when this renders. Unlike search or file
 * building, the gateway does not execute this tool -- it ends its reply,
 * releases its slot, and waits. So this component is not a progress
 * indicator; it is the only thing that can start the next turn.
 *
 * ANSWERED QUESTIONS LOCK. Once a choice is made the chips are gone and what
 * is left is a sentence saying what was picked. Buttons that stay live in
 * scrollback invite a second click that cannot do anything -- the
 * conversation has moved on, and re-answering would mean rewriting history
 * someone has already read.
 *
 * Accessibility is load-bearing here rather than a polish item, because this
 * is a form that appears mid-conversation without being asked for:
 *   - a real <fieldset> and <legend>, so a screen reader announces the
 *     question before the options rather than reading five loose buttons
 *   - real <button>s, so Tab reaches them and Enter and Space both work
 *   - the free-text input is labelled and submits on Enter
 *   - aria-live on the answered state, so the choice is announced
 */
export function AskChips({
  ask,
  onAnswer,
}: {
  ask: Ask;
  onAnswer: (choice: string) => void;
}) {
  const [other, setOther] = useState("");
  const legendId = useId();
  const inputId = useId();

  if (ask.answered) {
    return (
      <p
        className="reveal-in mt-3 text-[13px] text-ink-soft"
        aria-live="polite"
      >
        <span className="text-ink-faint">{ask.question}</span>{" "}
        <span className="text-ink">{ask.answered}</span>
      </p>
    );
  }

  const submitOther = () => {
    const text = other.trim();
    if (!text) return;
    setOther("");
    onAnswer(text);
  };

  return (
    <fieldset className="reveal-in mt-4 border-0 p-0">
      <legend id={legendId} className="mb-2 text-[13.5px] text-ink">
        {ask.question}
      </legend>

      <div className="flex flex-wrap gap-2" role="group" aria-labelledby={legendId}>
        {ask.options.map((option) => (
          <button
            key={option}
            type="button"
            onClick={() => onAnswer(option)}
            // min-h-11 on touch, md:min-h-0 back to compact on a mouse.
            // These chips measured 34px, under the 44px touch target, and
            // on a phone they are not a convenience -- they are the only
            // control that can continue the turn.
            className="min-h-11 rounded-full border border-rule px-4 py-1.5 text-[13px] text-ink-soft transition hover:border-ink-faint hover:text-ink md:min-h-0 md:px-3"
          >
            {option}
          </button>
        ))}
      </div>

      {/* max-w-md, not full-bleed. At the container width this input ran the
          whole column while the chips beside it stayed compact, which read as
          the primary control -- the opposite of the intent. The options are
          the answer; this is the escape hatch. */}
      {/* FOCUS IS A BORDER CHANGE, NOT AN OUTLINE, and that is not a style
          preference. index.css sets `outline: none` on every text field at
          :focus-visible on purpose -- :focus-visible always matches a text
          field however focus arrived, so an outline there fires on plain
          mouse clicks too. That rule is an element selector and beats a
          Tailwind utility class, so `focus-visible:outline-2` here silently
          rendered NO focus indicator at all. Measured: outlineStyle "none"
          while :focus-visible matched, border unchanged, no box-shadow.
          `focus:border-ink/35` is what the composer, the rename box and the
          sign-in fields all use. Match them rather than fight the rule. */}
      {ask.allow_text && (
        <div className="mt-2 flex max-w-md items-center gap-2">
          <label htmlFor={inputId} className="sr-only">
            Or type your own answer to: {ask.question}
          </label>
          <input
            id={inputId}
            value={other}
            onChange={(e) => setOther(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === "Enter") {
                e.preventDefault();
                submitOther();
              }
            }}
            placeholder="Or type your own"
            className="min-h-11 min-w-0 flex-1 rounded-md border border-rule bg-transparent px-2.5 py-1.5 text-[13px] text-ink placeholder:text-ink-faint transition focus:border-ink/35 focus:outline-none md:min-h-0"
          />
          <button
            type="button"
            onClick={submitOther}
            disabled={!other.trim()}
            className="min-h-11 shrink-0 rounded-md px-3 py-1.5 text-[13px] text-ink-soft transition hover:text-ink disabled:opacity-40 md:min-h-0 md:px-2.5"
          >
            Send
          </button>
        </div>
      )}
    </fieldset>
  );
}
