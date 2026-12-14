import {
  Download,
  FileCode2,
  FileSpreadsheet,
  FileText,
  Image,
  Package,
} from "lucide-react";
import { useState } from "react";
import { downloadArtifact } from "../lib/download";
import type { Artifact } from "../lib/types";

const ICONS = {
  prose: FileText,
  table: FileSpreadsheet,
  code: FileCode2,
  image: Image,
  bundle: Package,
} as const;

export function formatBytes(n: number): string {
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${Math.round(n / 1024)} KB`;
  return `${(n / (1024 * 1024)).toFixed(1)} MB`;
}

/**
 * A file under an answer.
 *
 * The whole card opens the preview; only the download arrow downloads. That
 * split is deliberate -- a file you have not read is one you cannot trust,
 * and the panel costs nothing while a download costs a round trip and a
 * folder full of near-identical drafts.
 */
export function ArtifactCard({
  artifact,
  onOpen,
  active = false,
}: {
  artifact: Artifact;
  onOpen: (a: Artifact) => void;
  active?: boolean;
}) {
  const Icon = ICONS[artifact.kind] ?? FileText;
  const ext = artifact.name.split(".").pop()?.toUpperCase() ?? "FILE";
  const [gone, setGone] = useState(false);

  return (
    <div
      className={`reveal-in mt-3 flex items-center gap-3 rounded-xl border px-3 py-2.5 transition
                  ${active ? "border-ink/35 bg-paper-sunk" : "border-rule bg-paper-sunk/50 hover:border-ink/25"}`}
    >
      <button
        type="button"
        onClick={() => onOpen(artifact)}
        className="flex min-w-0 flex-1 items-center gap-3 text-left"
        aria-label={`Open ${artifact.name}`}
      >
        <span className="flex size-9 shrink-0 items-center justify-center rounded-lg border border-rule bg-paper text-ink-soft">
          <Icon size={16} />
        </span>
        <span className="min-w-0">
          <span className="block truncate text-[13.5px] font-medium text-ink">
            {artifact.name}
          </span>
          <span className="block text-[11.5px] text-ink-faint">
            {gone
              ? "No longer available — files are kept for a day"
              : `${ext} · ${formatBytes(artifact.bytes)}`}
          </span>
        </span>
      </button>
      <button
        type="button"
        // A failed download used to be completely silent here: `void` does
        // not catch, so the arrow did nothing and the console took the
        // rejection. One line of state turns it into something the reader
        // can see and act on.
        onClick={() => {
          void downloadArtifact(artifact.artifact_id, artifact.name).then(
            (ok) => {
              if (!ok) setGone(true);
            },
          );
        }}
        aria-label={`Download ${artifact.name}`}
        title={gone ? "No longer available" : "Download"}
        // Full-size on touch, like every other icon-only control in the app.
        className="flex size-10 shrink-0 items-center justify-center rounded-lg
                   text-ink-faint transition hover:bg-rule/50 hover:text-ink
                   md:size-8"
      >
        <Download size={15} />
      </button>
    </div>
  );
}
