import type { Message, Session } from "./types";

/**
 * Conversation storage.
 *
 * The API is stateless by design -- the client sends the whole conversation on
 * every request, the way the real Claude Messages API works. That single fact
 * means multiple chats cost us NOTHING on the backend: N conversations is N
 * arrays in localStorage. No table, no identity, works offline, survives a
 * reload.
 *
 * STORAGE IS NAMESPACED BY IDENTITY, and that is a bug fix rather than a
 * nicety. There used to be exactly one key for everyone. On a shared machine
 * -- a lab, a family laptop -- signing out as A and in as B opened the app on
 * A's conversations, and the first autosave wrote B's edits over them. The
 * client never asked whose chats it was holding.
 *
 * Anonymous and signed-in are separate stores, and no merge happens between
 * them. Merging is exactly where a cross-account leak would come from, and
 * "the chats I started before signing in are still there when I sign out" is
 * a defensible behaviour; "my colleague's chats appeared in my account" is
 * not.
 *
 * Server sync is the other half and lives in lib/chats.ts: when the account
 * is real AND the deployment has a table, conversations follow the account to
 * another device. Local storage stays the authoritative copy for the tab you
 * are typing in, so a sync outage is slow, not lossy.
 */

const BASE = "capstone.sessions.v1";
const ACTIVE_BASE = "capstone.active.v1";

/** The signed-in `sub`, or null for anonymous. Set before any load or save. */
let owner: string | null = null;

/**
 * Point storage at an identity.
 *
 * Returns true if the namespace actually changed, so the caller knows it has
 * to re-read rather than keep the state it is holding -- which belongs to
 * somebody else now.
 */
export function setStorageOwner(sub: string | null): boolean {
  const next = sub ?? null;
  if (next === owner) return false;
  owner = next;
  return true;
}

export function storageOwner(): string | null {
  return owner;
}

/**
 * Keys carry the identity, and the anonymous key keeps its old name.
 *
 * That is deliberate: an existing visitor's conversations are still at
 * `capstone.sessions.v1` after this change ships, so nobody loses their
 * history to a rename. A suffixed key is a signed-in account, and it cannot
 * collide with the anonymous one because a `sub` is never empty.
 */
function key(base: string): string {
  return owner ? `${base}.${owner}` : base;
}

export function newId(): string {
  return (
    globalThis.crypto?.randomUUID?.() ??
    `${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 10)}`
  );
}

export function loadSessions(): Session[] {
  try {
    const raw = localStorage.getItem(key(BASE));
    if (!raw) return [];
    const parsed: unknown = JSON.parse(raw);
    if (!Array.isArray(parsed)) return [];

    // Array.isArray was the whole check, and `as Session[]` did the rest --
    // which is to say nothing. One null entry, one value written by an older
    // version of this key, or one half-finished write, and the boot
    // initialiser in Chat.tsx throws while computing initial state: a white
    // screen on every load, with no way out but devtools. Storage is input.
    return parsed.flatMap((item) => {
      if (!item || typeof item !== "object") return [];
      const s = item as Partial<Session>;
      if (typeof s.id !== "string" || !Array.isArray(s.messages)) return [];
      const messages = s.messages.filter(
        (m): m is Session["messages"][number] =>
          !!m && typeof m === "object" && typeof (m as { id?: unknown }).id === "string",
      );
      return [
        {
          ...(s as Session),
          messages: messages.map((m) =>
            // A message can only be mid-stream in a live tab. Restored from
            // storage it is a leftover from a tab that closed mid-answer, and
            // leaving the flag set blinks a caret forever under a half
            // answer, with the retry button suppressed because it is "still
            // streaming".
            m.streaming ? { ...m, streaming: false } : m,
          ),
          title: typeof s.title === "string" ? s.title : "New chat",
          updatedAt: typeof s.updatedAt === "number" ? s.updatedAt : Date.now(),
        },
      ];
    });
  } catch {
    // A corrupt or quota-exceeded store must not take the app down with it.
    return [];
  }
}

export function saveSessions(sessions: Session[]): void {
  try {
    localStorage.setItem(key(BASE), JSON.stringify(sessions));
  } catch {
    /* private browsing, or the quota is full; the conversation still works */
  }
}

export function loadActiveId(): string | null {
  try {
    return localStorage.getItem(key(ACTIVE_BASE));
  } catch {
    return null;
  }
}

export function saveActiveId(id: string): void {
  try {
    localStorage.setItem(key(ACTIVE_BASE), id);
  } catch {
    /* ignore */
  }
}

/**
 * Forget one identity's conversations on THIS browser.
 *
 * Called on sign-out, and only when the server had them -- see Chat.tsx. The
 * condition is the whole point: purging a browser that is the only copy is
 * data loss dressed up as privacy, while leaving an account's history on a
 * shared machine after sign-out is the leak this namespacing was meant to
 * close. Which one applies depends on whether sync was on, so the decision
 * cannot live down here.
 */
export function clearStoredSessions(sub: string): void {
  try {
    localStorage.removeItem(`${BASE}.${sub}`);
    localStorage.removeItem(`${ACTIVE_BASE}.${sub}`);
  } catch {
    /* nothing to do, and nothing worth telling the user */
  }
}

export function emptySession(): Session {
  const now = Date.now();
  return {
    id: newId(),
    title: "New chat",
    createdAt: now,
    updatedAt: now,
    messages: [],
  };
}

/**
 * Title a conversation from its first prompt.
 *
 * Asking the model for a title costs a sequence slot. On a single GPU that is
 * capacity spent on decoration while someone else waits -- so we take the
 * first few words instead. The difference is invisible to the user and worth
 * roughly one concurrent request at peak.
 */
export function titleFrom(text: string): string {
  const clean = text.replace(/\s+/g, " ").trim();
  if (!clean) return "New chat";
  if (clean.length <= 42) return clean;
  const cut = clean.slice(0, 42);
  const lastSpace = cut.lastIndexOf(" ");
  return `${(lastSpace > 20 ? cut.slice(0, lastSpace) : cut).trimEnd()}…`;
}

export function userMessage(content: string): Message {
  return { id: newId(), role: "user", content };
}

export function assistantPlaceholder(): Message {
  return { id: newId(), role: "assistant", content: "", streaming: true };
}
