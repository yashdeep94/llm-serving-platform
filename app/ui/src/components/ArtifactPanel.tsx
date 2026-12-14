import { useEffect, useState } from "react";
import { Download, PanelRightClose, Clock } from "lucide-react";
import { Answer } from "./Answer";
import { CopyButton } from "./CopyButton";
import { formatBytes } from "./ArtifactCard";
import { authHeader } from "../lib/auth";
import { downloadArtifact } from "../lib/download";
import type { Artifact, ArtifactPreview } from "../lib/types";

/**
 * The file, open beside the conversation.
 *
 * WHY A PREVIEW AND NOT THE FILE ITSELF
 * -------------------------------------
 * Showing a .docx in a browser means shipping a renderer for it. What is
 * shown instead is the SOURCE the file was assembled from -- the markdown,
 * the CSV rows -- which is faithful to the content, costs nothing, and is
 * exactly what a follow-up edit will act on. The user is reading the thing
 * their next instruction will change, not a separate rendering of it that
 * might disagree.
 *
 * The download button is always there for the real file.
 */
function Table({ source }: { source: string }) {
  const rows = source
    .trim()
    .split("\n")
    .map((line) => line.split(","))
    .filter((r) => r.length > 0 && r.some((c) => c.trim() !== ""));
  if (!rows.length) return null;
  const [head, ...body] = rows;
  return (
    <div className="overflow-x-auto">
      <table className="w-full border-collapse text-[13px]">
        <thead>
          <tr>
            {head.map((c, i) => (
              <th
                key={i}
                className="border border-rule bg-paper-sunk px-2.5 py-1.5 text-left font-medium text-ink"
              >
                {c.replace(/^'/, "")}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {body.map((r, i) => (
            <tr key={i}>
              {head.map((_, j) => (
                <td key={j} className="border border-rule px-2.5 py-1.5 text-ink-soft">
                  {(r[j] ?? "").replace(/^'/, "")}
                </td>
              ))}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

export function ArtifactPanel({
  artifact,
  onClose,
  busy = false,
}: {
  artifact: Artifact;
  onClose: () => void;
  busy?: boolean;
}) {
  const [preview, setPreview] = useState<ArtifactPreview | null>(null);
  const [failed, setFailed] = useState(false);

  useEffect(() => {
    let alive = true;
    setPreview(null);
    setFailed(false);
    fetch(`/v1/artifacts/${artifact.artifact_id}/preview`, {
      headers: authHeader(),
    })
      .then((r) => (r.ok ? r.json() : Promise.reject(r.status)))
      .then((p: ArtifactPreview) => alive && setPreview(p))
      .catch(() => alive && setFailed(true));
    return () => {
      alive = false;
    };
  }, [artifact.artifact_id]);

  // Escape closes, like every other dismissible surface in the app.
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") onClose();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [onClose]);

  return (
    <aside
      aria-label={`Preview of ${artifact.name}`}
      className="panel-in-right flex h-full w-full flex-col border-l border-rule bg-paper"
    >
      <header className="flex items-center gap-2 border-b border-rule px-3 py-2.5">
        <button
          type="button"
          onClick={onClose}
          aria-label="Close preview"
          title="Close preview"
          // Below `lg` this panel is the whole screen and there is no Escape
          // key to reach, so this button is the ONLY way out of it. A 28px
          // target is not enough for the one control a user cannot do
          // without. The breakpoint is `lg` and not `md` on purpose: it is
          // the same one that decides whether the panel is a column or the
          // entire screen, and an iPad at 768 is on the full-screen side of
          // it with a finger, not a mouse.
          className="flex size-10 shrink-0 items-center justify-center rounded-lg
                     text-ink-soft transition hover:bg-rule/50 hover:text-ink
                     lg:size-8"
        >
          <PanelRightClose size={16} />
        </button>
        <div className="min-w-0 flex-1">
          <p className="truncate text-[13px] font-medium text-ink">{artifact.name}</p>
          <p className="text-[11px] text-ink-faint">
            {formatBytes(artifact.bytes)}
            {busy && " · updating"}
          </p>
        </div>
        {preview?.source && preview.kind !== "bundle" && (
          <CopyButton
            text={preview.source}
            label="Copy the file's contents"
            className="flex items-center gap-1.5 rounded px-1.5 py-1 text-[12px]
                       text-ink-faint transition hover:text-ink"
          />
        )}
        {/* Hidden when the preview failed. The file is gone; a solid-ink
            primary button that 404s is the loudest thing on screen telling
            the user something that is not true. */}
        {!failed && (
          <button
            type="button"
            // A download that 404s now says so, by falling into exactly the
            // state a failed PREVIEW already produces: the button hides and
            // the body explains. Previously this was `void`-ed, so a failure
            // was silent on screen and an uncaught rejection in the console.
            onClick={() => {
              void downloadArtifact(artifact.artifact_id, artifact.name).then(
                (ok) => {
                  if (!ok) setFailed(true);
                },
              );
            }}
            className="flex shrink-0 items-center gap-1.5 rounded-lg bg-ink px-3 py-2.5
                       text-[12px] text-paper transition hover:opacity-90
                       lg:px-2.5 lg:py-1.5"
          >
            <Download size={13} />
            Download
          </button>
        )}
      </header>

      <div className="min-h-0 flex-1 overflow-y-auto px-5 py-5">
        {failed ? (
          <p className="text-[13px] text-ink-soft">
            This file is no longer available. Generated files are kept for a
            day.
          </p>
        ) : !preview ? (
          <p className="text-[13px] text-ink-faint">Loading…</p>
        ) : preview.kind === "prose" ? (
          <div className="prose-answer">
            <Answer content={preview.source} />
          </div>
        ) : preview.kind === "table" ? (
          <Table source={preview.source} />
        ) : preview.kind === "image" ? (
          // The source is SVG the model wrote. It is NOT injected into the
          // page -- an <img> with a data URL cannot script the document, and
          // this origin also serves the app and holds the session.
          <img
            alt={artifact.name}
            className="mx-auto max-w-full"
            src={`data:image/svg+xml;base64,${btoa(unescape(encodeURIComponent(preview.source)))}`}
          />
        ) : preview.kind === "bundle" ? (
          <>
            <p className="mb-2 text-[13px] text-ink-soft">This archive contains:</p>
            <ul className="space-y-1">
              {preview.source.split("\n").filter(Boolean).map((n) => (
                <li key={n} className="text-[13px] text-ink">
                  {n}
                </li>
              ))}
            </ul>
          </>
        ) : (
          <pre className="overflow-x-auto rounded-lg bg-paper-sunk p-3 text-[12.5px] leading-relaxed">
            <code>{preview.source}</code>
          </pre>
        )}
      </div>

      {/* The archive gets a different line, because the offer in the other
          one is not true of it: a zip is assembled from the files beside it
          and there is nothing in it to revise. Promising an edit that cannot
          happen is worse than promising nothing. */}
      <footer className="pad-safe-bottom-sm flex items-center gap-1.5 border-t border-rule px-4 pt-2.5 text-[11.5px] text-ink-faint">
        <Clock size={12} />
        {artifact.kind === "bundle"
          ? "Rebuilt whenever a file in it changes. Kept for 24 hours."
          : "Ask for a change and this file updates. Kept for 24 hours."}
      </footer>
    </aside>
  );
}
