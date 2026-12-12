import { useEffect, useRef, useState } from "react";
import { ArrowUp, FileText, Loader2, Paperclip, Square, X } from "lucide-react";
import { authHeader } from "../lib/auth";
import type { Attachment } from "../lib/types";

/**
 * The composer.
 *
 * Stop is given equal visual weight to Send, which is unusual and deliberate:
 * on a single-GPU system, stopping a run you no longer want is the most
 * useful thing a considerate user can do, and the abort frees a sequence slot
 * for whoever is next. Burying it would be a UX choice with a throughput cost.
 *
 * Web search is an explicit toggle rather than something the model decides.
 * Letting it choose costs an extra round trip before the first token and makes
 * latency unpredictable; a toggle makes the cost the user's choice and visible
 * before they pay it. It is also honest about what the system does.
 */
export function Composer({
  value,
  onChange,
  onSend,
  onStop,
  streaming,
  disabled,
  attachments,
  onAttach,
  onRemoveAttachment,
  editingFile,
  onStopEditingFile,
}: {
  value: string;
  onChange: (v: string) => void;
  onSend: () => void;
  onStop: () => void;
  streaming: boolean;
  disabled?: boolean;
  attachments: Attachment[];
  onAttach: (a: Attachment) => void;
  onRemoveAttachment: (id: string) => void;
  /** Name of the file open in the preview panel, which this turn revises. */
  editingFile?: string;
  onStopEditingFile?: () => void;
}) {
  const ref = useRef<HTMLTextAreaElement>(null);
  const fileInput = useRef<HTMLInputElement>(null);
  const [uploading, setUploading] = useState(false);
  const [uploadError, setUploadError] = useState<string | null>(null);

  // Grow with the content, up to a ceiling. Measured against scrollHeight
  // after a reset, because a textarea will not shrink on its own.
  useEffect(() => {
    const el = ref.current;
    if (!el) return;
    el.style.height = "0px";
    el.style.height = `${Math.min(el.scrollHeight, 208)}px`;
  }, [value]);

  // Esc stops generation from anywhere, not only when the textarea has focus.
  // Someone watching an answer run away is not usually in the input.
  useEffect(() => {
    if (!streaming) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        e.preventDefault();
        onStop();
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [streaming, onStop]);

  const upload = async (file: File) => {
    setUploading(true);
    setUploadError(null);
    try {
      const body = new FormData();
      body.append("file", file);
      const res = await fetch("/v1/files", {
        method: "POST",
        headers: authHeader(),
        body,
      });
      // Status first, body second. Parsing before checking meant a non-JSON
      // error page -- which is what a load balancer returns for an oversized
      // body, not the gateway's own JSON -- threw into the catch below, and
      // the reader was told to check their connection about a file that was
      // simply too big.
      if (!res.ok) {
        let reason = "";
        try {
          reason = (await res.json())?.reason ?? "";
        } catch {
          /* not JSON: fall back to the status */
        }
        setUploadError(
          reason ||
            (res.status === 413
              ? "That file is too large."
              : `That file could not be read (${res.status}).`),
        );
        return;
      }
      onAttach((await res.json()) as Attachment);
    } catch {
      setUploadError("Upload failed. Check your connection.");
    } finally {
      setUploading(false);
      if (fileInput.current) fileInput.current.value = "";
    }
  };

  // Send is allowed with no text if a file is attached: "summarise this" is a
  // reasonable thing to express by attaching a document and pressing enter.
  const canSend =
    (value.trim().length > 0 || attachments.length > 0) && !streaming && !disabled;

  return (
    // NO TOP RULE. There was a full-width `border-t border-rule` here, and it
    // never divided anything: the conversation lives in a separate scrolling
    // element that ENDS where this begins, so content is already clipped at
    // that boundary and has never passed under it. The line only marked an
    // edge the layout enforces anyway.
    //
    // On cream paper it was easy to miss. On white, with the header rule now
    // drawn only when something is scrolled up against it, it was the last
    // hard edge-to-edge line on the screen and the heaviest mark in the
    // product surface. The composer's own well -- tinted, rounded, bordered --
    // already reads as a distinct object sitting on the page, which is the
    // job the rule was supposed to be doing.
    <div className="pad-safe-bottom bg-paper px-4 pt-3.5">
      <div className="mx-auto w-full max-w-[52rem]">
        {editingFile && (
          // Without this the composer looks identical whether the next
          // message writes a new file or rewrites an open one -- and those
          // are very different outcomes to discover after the fact.
          <div className="reveal-in mb-2 flex items-center gap-1.5 text-[12px] text-ink-soft">
            <FileText size={12} />
            <span className="max-w-[22rem] truncate">
              Editing <span className="font-medium text-ink">{editingFile}</span>
            </span>
            <button
              type="button"
              onClick={onStopEditingFile}
              className="rounded px-1 text-ink-faint transition hover:text-ink"
            >
              Stop editing
            </button>
          </div>
        )}

        {(attachments.length > 0 || uploadError) && (
          <div className="mb-2 flex flex-wrap items-center gap-1.5">
            {attachments.map((a) => (
              <span
                key={a.file_id}
                className="flex items-center gap-1.5 rounded-md border border-rule
                           bg-paper-sunk px-2 py-1 text-[12px] text-ink-soft"
              >
                <Paperclip size={11} />
                <span className="max-w-[16rem] truncate">{a.name}</span>
                {a.truncated && (
                  // Say it here, before the question is asked about page 200.
                  <span className="text-signal">trimmed to fit</span>
                )}
                <button
                  type="button"
                  onClick={() => onRemoveAttachment(a.file_id)}
                  aria-label={`Remove ${a.name}`}
                  className="text-ink-faint hover:text-ink"
                >
                  <X size={11} />
                </button>
              </span>
            ))}
            {uploadError && (
              // role="alert" because the file input is hidden behind a
              // button, so focus never moves to the error and a screen reader
              // would otherwise say nothing at all about a rejected upload.
              <span role="alert" className="reveal-in text-[12px] text-alarm">
                {uploadError}
              </span>
            )}
          </div>
        )}

        <div
          // Keeps its border: this one is a text field, and an input needs a
          // declared edge in a way a suggestion chip does not. Rounded a step
          // further and sat on the full tint rather than 60% of it, so that
          // on white paper it reads as the deepest, most deliberate object on
          // the screen -- which is what it is.
          className="flex items-end gap-2 rounded-2xl border border-rule bg-paper-sunk
                     px-3.5 py-3 transition focus-within:border-ink/35"
        >
          <textarea
            ref={ref}
            rows={1}
            value={value}
            disabled={disabled}
            onChange={(e) => onChange(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing) {
                e.preventDefault();
                if (canSend) onSend();
              }
            }}
            placeholder="Ask anything"
            aria-label="Message"
            className="min-h-6 flex-1 resize-none bg-transparent py-1 text-base md:text-[15px]
                       leading-6 text-ink placeholder:text-ink-faint
                       focus:outline-none"
          />

          <input
            ref={fileInput}
            type="file"
            className="hidden"
            // Must stay in step with tools.extract_text on the gateway: an
            // extension missing here is greyed out in the picker, which reads
            // as the attach button being broken rather than as a limit.
            accept=".txt,.md,.markdown,.csv,.tsv,.json,.yaml,.yml,.py,.js,.ts,.tsx,.jsx,.java,.go,.rs,.rb,.sh,.sql,.html,.css,.toml,.ini,.cfg,.log,.xml,.pdf,.docx,.xlsx,.pptx"
            onChange={(e) => {
              const f = e.target.files?.[0];
              if (f) void upload(f);
            }}
          />
          <button
            type="button"
            onClick={() => fileInput.current?.click()}
            disabled={uploading || disabled}
            aria-label="Attach a file"
            title="Attach a file"
            className="mb-0.5 flex size-10 shrink-0 items-center justify-center md:size-8 rounded-lg
                       text-ink-soft transition hover:bg-rule/60 hover:text-ink
                       disabled:opacity-40"
          >
            {uploading ? (
              <Loader2 size={15} className="animate-spin" />
            ) : (
              <Paperclip size={15} />
            )}
          </button>

          {streaming ? (
            <button
              type="button"
              onClick={onStop}
              aria-label="Stop generating"
              className="mb-0.5 flex size-10 shrink-0 items-center justify-center md:size-8
                         rounded-lg border border-ink/25 text-ink transition
                         hover:bg-ink hover:text-paper"
            >
              <Square size={13} fill="currentColor" />
            </button>
          ) : (
            <button
              type="button"
              // () => onSend(), NOT onSend: React passes the MouseEvent as
              // the first argument, and Chat's send() now takes an optional
              // text override there. Handing it an event would crash.
              onClick={() => onSend()}
              disabled={!canSend}
              aria-label="Send message"
              className="mb-0.5 flex size-10 shrink-0 items-center justify-center md:size-8
                         rounded-lg bg-ink text-paper transition
                         disabled:cursor-not-allowed disabled:bg-ink/15
                         disabled:text-ink-faint"
            >
              <ArrowUp size={16} />
            </button>
          )}
        </div>
        <p className="mt-2 text-center text-[11.5px] text-ink-faint">
          {streaming
            ? "Press Esc to stop"
            : "Enter sends, Shift+Enter adds a line"}
        </p>
      </div>
    </div>
  );
}
