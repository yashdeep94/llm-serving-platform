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
 * DynamoDB sync is the production follow-on, and it needs `user_id` to mean
 * something. Today it is unauthenticated free text that any caller can set to
 * any value, so syncing on it would be storing one user's conversations under
 * another user's name. Spoofable identity is worth discussing; it is not worth
 * depending on.
 */

const KEY = "capstone.sessions.v1";
const ACTIVE_KEY = "capstone.active.v1";

export function newId(): string {
  return (
    globalThis.crypto?.randomUUID?.() ??
    `${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 10)}`
  );
}

export function loadSessions(): Session[] {
  try {
    const raw = localStorage.getItem(KEY);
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
    localStorage.setItem(KEY, JSON.stringify(sessions));
  } catch {
    /* private browsing, or the quota is full; the conversation still works */
  }
}

export function loadActiveId(): string | null {
  try {
    return localStorage.getItem(ACTIVE_KEY);
  } catch {
    return null;
  }
}

export function saveActiveId(id: string): void {
  try {
    localStorage.setItem(ACTIVE_KEY, id);
  } catch {
    /* ignore */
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
