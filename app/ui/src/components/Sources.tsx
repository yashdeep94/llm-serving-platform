import { useState } from "react";
import { ChevronDown, ExternalLink } from "lucide-react";
import type { Source } from "../lib/types";

function hostOf(url: string): string {
  try {
    return new URL(url).hostname.replace(/^www\./, "");
  } catch {
    return url.slice(0, 30);
  }
}

/**
 * The sources behind a searched answer.
 *
 * Collapsed by default, because the answer is what was asked for and five link
 * cards above it would bury the thing the user came for. Expanded it shows the
 * numbering the model cites -- [1], [2] -- so a claim can be traced to the
 * page it came from. Without that mapping the citations are decoration.
 */
export function Sources({ sources }: { sources: Source[] }) {
  const [open, setOpen] = useState(false);
  if (!sources.length) return null;

  return (
    <div className="mt-3">
      <button
        type="button"
        onClick={() => setOpen(!open)}
        aria-expanded={open}
        className="touch-target flex items-center gap-1.5 text-[12.5px] text-ink-soft transition hover:text-ink"
      >
        <ChevronDown
          size={13}
          className={`transition-transform ${open ? "" : "-rotate-90"}`}
        />
        <span className="shrink-0">
          {sources.length} source{sources.length === 1 ? "" : "s"}
        </span>
        {!open && (
          <span className="ml-1 min-w-0 truncate text-ink-faint">
            {sources.slice(0, 3).map(s => hostOf(s.url)).join(", ")}
          </span>
        )}
      </button>

      {open && (
        <ol className="mt-2 space-y-1.5">
          {sources.map((s, i) => (
            <li key={s.url + i}>
              <a
                href={s.url}
                target="_blank"
                rel="noopener noreferrer"
                className="group flex gap-2.5 rounded-lg border border-rule bg-paper-sunk/40
                           px-3 py-2.5 transition hover:border-ink/25"
              >
                <span className="tabular mt-px shrink-0 text-[12px] text-ink-faint">
                  [{i + 1}]
                </span>
                <span className="min-w-0 flex-1">
                  <span className="flex items-center gap-1.5 text-[13px] font-medium text-ink">
                    <span className="truncate">{s.title || hostOf(s.url)}</span>
                    <ExternalLink
                      size={11}
                      className="shrink-0 text-ink-faint touch-visible opacity-0 transition group-hover:opacity-100"
                    />
                  </span>
                  <span className="mt-0.5 block truncate text-[11.5px] text-ink-faint">
                    {hostOf(s.url)}
                  </span>
                  {s.snippet && (
                    <span className="mt-1 block line-clamp-2 text-[12.5px] leading-snug text-ink-soft">
                      {s.snippet}
                    </span>
                  )}
                </span>
              </a>
            </li>
          ))}
        </ol>
      )}
    </div>
  );
}
