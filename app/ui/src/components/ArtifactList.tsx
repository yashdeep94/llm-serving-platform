import { useCallback, useEffect, useState } from "react";
import { ChevronDown, ChevronRight, Files } from "lucide-react";
import { authHeader } from "../lib/auth";
import { formatBytes } from "./ArtifactCard";
import type { Artifact } from "../lib/types";

/**
 * Every file this user has generated, not just the ones in this conversation.
 *
 * Files outlive the chat they came from -- a spreadsheet made on Tuesday is
 * still the spreadsheet on Wednesday, and hunting back through conversations
 * to find it is the kind of thing that makes people regenerate it instead.
 *
 * Collapsed by default, and absent entirely when there is nothing in it: an
 * empty section is a permanent reminder of a feature you are not using.
 */
export function ArtifactList({
  refreshKey,
  activeId,
  onOpen,
}: {
  refreshKey: number;
  activeId?: string;
  onOpen: (a: Artifact) => void;
}) {
  const [items, setItems] = useState<Artifact[]>([]);
  const [open, setOpen] = useState(false);

  const load = useCallback(async () => {
    try {
      const res = await fetch("/v1/artifacts", { headers: authHeader() });
      if (!res.ok) return;
      const data = await res.json();
      setItems(data.artifacts ?? []);
    } catch {
      /* the list is a convenience; failing to load it breaks nothing */
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load, refreshKey]);

  if (!items.length) return null;

  return (
    <div className="border-t border-rule">
      <button
        type="button"
        onClick={() => setOpen((v) => !v)}
        aria-expanded={open}
        className="flex w-full items-center gap-2 px-3 py-2.5 text-[12.5px]
                   text-ink-soft transition hover:text-ink"
      >
        {open ? <ChevronDown size={13} /> : <ChevronRight size={13} />}
        <Files size={13} />
        <span className="flex-1 text-left">Files</span>
        <span className="text-[11.5px] text-ink-faint">{items.length}</span>
      </button>

      {open && (
        <ul className="max-h-56 overflow-y-auto px-2 pb-2">
          {items.map((a) => (
            <li key={a.artifact_id}>
              <button
                type="button"
                onClick={() => onOpen(a)}
                className={`w-full rounded-md px-2 py-1.5 text-left transition
                            ${
                              activeId === a.artifact_id
                                ? "bg-paper-sunk text-ink"
                                : "text-ink-soft hover:bg-paper-sunk/60 hover:text-ink"
                            }`}
              >
                <span className="block truncate text-[12.5px]">{a.name}</span>
                <span className="block text-[11px] text-ink-faint">
                  {formatBytes(a.bytes)}
                </span>
              </button>
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}
