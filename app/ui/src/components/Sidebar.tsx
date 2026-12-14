import { useState } from "react";
import { Check, LogIn, LogOut, PenLine, Plus, Trash2, User as UserIcon, X } from "lucide-react";
import type { Session } from "../lib/types";
import type { User } from "../lib/auth";
import { QuotaMeter } from "./QuotaMeter";
import { ArtifactList } from "./ArtifactList";
import type { Artifact } from "../lib/types";

export function Sidebar({
  sessions,
  activeId,
  quotaKey,
  syncOn,
  user,
  authEnabled,
  onSignIn,
  onSignOut,
  onSelect,
  onNew,
  onRename,
  onDelete,
  onClose,
  onOpenArtifact,
  onArtifactDeleted,
  openArtifactId,
}: {
  sessions: Session[];
  activeId: string | null;
  quotaKey: number;
  syncOn: boolean;
  user: User | null;
  authEnabled: boolean;
  onSignIn: () => void;
  onSignOut: () => void;
  onSelect: (id: string) => void;
  onNew: () => void;
  onRename: (id: string, title: string) => void;
  onDelete: (id: string) => void;
  onOpenArtifact: (a: Artifact) => void;
  onArtifactDeleted: (id: string) => void;
  openArtifactId?: string;
  onClose?: () => void;
}) {
  const [editing, setEditing] = useState<string | null>(null);
  const [draft, setDraft] = useState("");

  const commit = () => {
    if (editing && draft.trim()) onRename(editing, draft.trim());
    setEditing(null);
  };

  return (
    <div
      // NO border-r. With paper at pure white and this panel carrying the
      // tint, the fill already draws the edge -- the border was a third line
      // in the same 40px of screen as the header rule and the New chat
      // button, and it is the first thing that made the app look like a form
      // rather than a surface.
      className="flex h-full flex-col bg-paper-sunk"
    >
      <div className="flex items-center gap-2 px-3 pb-2 pt-3.5">
        <button
          type="button"
          onClick={onNew}
          // THE ONE FILLED CONTROL IN THE SIDEBAR. It used to be an
          // outlined box on paper -- the same border, radius, type size and
          // weight as the conversation row directly beneath it, so the
          // action and the list of past chats were visually the same kind
          // of thing and nothing on the panel read as primary. Filling it
          // in ink settles that in one step, and costs no colour: the rule
          // this app follows is that HUE is reserved for scarcity, not that
          // contrast is.
          className="flex flex-1 items-center gap-2 rounded-xl bg-ink px-3 py-2.5
                     text-[13px] font-medium text-paper transition duration-150
                     hover:bg-ink/90 active:scale-[0.99]"
        >
          <Plus size={14} />
          New chat
        </button>
        {onClose && (
          <button
            type="button"
            onClick={onClose}
            aria-label="Close sidebar"
            className="rounded-lg p-2 text-ink-soft hover:bg-rule/50 md:hidden"
          >
            <X size={16} />
          </button>
        )}
      </div>

      <nav className="min-h-0 flex-1 overflow-y-auto px-2 py-1" aria-label="Conversations">
        <ul>
          {/* Most recently touched first. `updatedAt` was maintained
              faithfully on every turn and never read, so the list stayed in
              creation order -- reply in last week's thread and it stays
              buried at the bottom. Sorting a copy, because props are not
              ours to mutate. */}
          {[...sessions]
            .sort((a, b) => (b.updatedAt ?? 0) - (a.updatedAt ?? 0))
            .map((s) => {
            const active = s.id === activeId;
            return (
              <li key={s.id}>
                {editing === s.id ? (
                  <div className="flex items-center gap-1 px-1.5 py-1">
                    <input
                      autoFocus
                      value={draft}
                      onChange={(e) => setDraft(e.target.value)}
                      onKeyDown={(e) => {
                        if (e.key === "Enter") commit();
                        if (e.key === "Escape") setEditing(null);
                      }}
                      className="min-w-0 flex-1 rounded border border-ink/30 bg-paper
                                 px-1.5 py-1 text-[13px] text-ink transition
                                 focus:border-ink focus:outline-none"
                      aria-label="Conversation name"
                    />
                    <button
                      type="button"
                      onClick={commit}
                      aria-label="Save name"
                      className="rounded p-1 text-ink-soft hover:text-ink"
                    >
                      <Check size={13} />
                    </button>
                  </div>
                ) : (
                  <div
                    // The active row is a filled surface, not a ringed one.
                    // The 1px ring made it a second outlined box competing
                    // with New chat above; now that New chat is solid ink,
                    // the list can be quiet -- paper for the row you are in,
                    // nothing at all for the rest.
                    className={`group flex items-center gap-1 rounded-lg px-1 transition duration-150 ${
                      active ? "bg-paper" : "hover:bg-paper/70"
                    }`}
                  >
                    <button
                      type="button"
                      onClick={() => onSelect(s.id)}
                      aria-current={active ? "page" : undefined}
                      className="min-w-0 flex-1 truncate px-1.5 py-2 text-left text-[13px] text-ink"
                    >
                      {s.title}
                    </button>
                    <button
                      type="button"
                      onClick={() => {
                        setEditing(s.id);
                        setDraft(s.title);
                      }}
                      aria-label={`Rename ${s.title}`}
                      className="touch-target rounded p-1 text-ink-faint touch-visible opacity-0 transition
                                 hover:text-ink focus-visible:opacity-100
                                 group-hover:opacity-100"
                    >
                      <PenLine size={12.5} />
                    </button>
                    <button
                      type="button"
                      onClick={() => onDelete(s.id)}
                      aria-label={`Delete ${s.title}`}
                      className="touch-target mr-0.5 rounded p-1 text-ink-faint touch-visible opacity-0 transition
                                 hover:text-alarm focus-visible:opacity-100
                                 group-hover:opacity-100"
                    >
                      <Trash2 size={12.5} />
                    </button>
                  </div>
                )}
              </li>
            );
          })}
        </ul>
      </nav>

      <div className="border-t border-rule">
        <ArtifactList
          refreshKey={quotaKey}
          activeId={openArtifactId}
          onOpen={onOpenArtifact}
          onDeleted={onArtifactDeleted}
        />
        {/* The honest statement about storage. It lived inside QuotaMeter
            for a while, which put it below that component's early return --
            so whenever rate limiting was off, or /v1/quota was slow or
            failed, the app silently stopped saying where conversations are
            kept. It is unconditional here. (Before that it sat in this
            file's `sessions.length === 0` branch, which Chat.tsx guarantees
            is never reached, so it had never once been shown.) */}
        <p className="mb-2 px-3 text-[11.5px] leading-snug text-ink-faint">
          {syncOn
            ? "Conversations are saved to your account."
            : "Conversations are stored on this device."}
        </p>
        <QuotaMeter refreshKey={quotaKey} />
        {/* The account row sits BELOW the budget meter on purpose: the meter is
            the thing that makes signing in worth doing, so it should be read
            first. An account prompt with no stated benefit is just friction. */}
        {authEnabled && (
          <div className="border-t border-rule px-3 py-2.5">
            {user ? (
              <div className="flex items-center gap-2">
                <span
                  aria-hidden
                  className="flex size-6 shrink-0 items-center justify-center rounded-full bg-ink text-[10px] font-medium text-paper"
                >
                  {(user.name || user.email).slice(0, 1).toUpperCase()}
                </span>
                {/* Name over email when there is one, with the email kept as
                    the tooltip. The name is what the greeting uses, so the
                    two surfaces agree about who you are; the email is still
                    the thing that identifies the account, which is why it
                    stays reachable rather than being replaced outright. */}
                <span
                  className="min-w-0 flex-1 truncate text-[12.5px] text-ink-soft"
                  title={user.email}
                >
                  {user.name || user.email}
                </span>
                <button
                  type="button"
                  onClick={onSignOut}
                  aria-label="Sign out"
                  title="Sign out"
                  className="rounded p-1 text-ink-faint transition hover:text-ink"
                >
                  <LogOut size={13} />
                </button>
              </div>
            ) : (
              <button
                type="button"
                onClick={onSignIn}
                className="flex w-full items-center gap-2 rounded-lg px-1 py-1 text-left
                           text-[12.5px] text-ink-soft transition hover:text-ink"
              >
                <UserIcon size={13} />
                <span className="flex-1">Sign in for a larger budget</span>
                <LogIn size={13} className="text-ink-faint" />
              </button>
            )}
          </div>
        )}
      </div>
    </div>
  );
}
