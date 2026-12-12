import { authHeader } from "./auth";
import type { Session } from "./types";

/**
 * Conversation sync.
 *
 * The browser copy is authoritative for the tab you are typing in; the server
 * copy is what makes a second device show your history. That ordering decides
 * every failure case in this file: a sync error is always swallowed, never
 * surfaced as a chat failure, because the user's conversation is already safe
 * in localStorage and telling them "could not save" about a chat they can see
 * would be a lie.
 *
 * Sync is on only when BOTH are true: the deployment has a table, and the
 * caller is signed in. `/v1/chats` answers both in one call, which is why
 * `pull()` returns the enabled flag rather than making the UI deduce it.
 */

export interface PullResult {
  enabled: boolean;
  chats: Session[];
}

/** Everything the account has, or `enabled: false` if sync does not apply. */
export async function pull(): Promise<PullResult> {
  try {
    const res = await fetch("/v1/chats", { headers: authHeader() });
    if (!res.ok) return { enabled: false, chats: [] };
    const body = (await res.json()) as {
      enabled?: boolean;
      degraded?: boolean;
      chats?: unknown;
    };
    // Degraded means "sync is configured but the store did not answer". The
    // flag has to stay ON -- turning it off would make the client think this
    // is a local-only deployment and stop pushing, so a transient DynamoDB
    // blip would silently end sync for the session.
    if (!body.enabled) return { enabled: false, chats: [] };
    if (body.degraded) return { enabled: true, chats: [] };
    return { enabled: true, chats: sane(body.chats) };
  } catch {
    return { enabled: false, chats: [] };
  }
}

/**
 * The server's chats are input, the same as localStorage is.
 *
 * Validated to exactly the shape loadSessions() enforces, for the same
 * reason: one malformed record must not white-screen the app on boot. The
 * server validates on write too -- this is the second half of that, not a
 * substitute for it.
 */
function sane(raw: unknown): Session[] {
  if (!Array.isArray(raw)) return [];
  return raw.flatMap((item) => {
    if (!item || typeof item !== "object") return [];
    const c = item as Partial<Session>;
    if (typeof c.id !== "string" || !Array.isArray(c.messages)) return [];
    const messages = c.messages.filter(
      (m): m is Session["messages"][number] =>
        !!m && typeof m === "object" && typeof (m as { id?: unknown }).id === "string",
    );
    return [
      {
        id: c.id,
        title: typeof c.title === "string" ? c.title : "New chat",
        createdAt: typeof c.createdAt === "number" ? c.createdAt : Date.now(),
        updatedAt: typeof c.updatedAt === "number" ? c.updatedAt : 0,
        // A chat restored from anywhere is never mid-stream. Same reasoning
        // as loadSessions: the caret would blink forever under a half answer.
        messages: messages.map((m) => (m.streaming ? { ...m, streaming: false } : m)),
      },
    ];
  });
}

/**
 * Last writer wins, per chat.
 *
 * Compared by `updatedAt` and never merged message-by-message. The cost is
 * stated rather than hidden: two tabs in the SAME conversation will lose one
 * side's tail. Merging ranges needs per-message ordering, tombstones for
 * deletes and a compaction story -- a sync engine, not a feature. What this
 * does get right is the case that actually happens: different chats edited on
 * different devices, which merge cleanly because they never collide.
 *
 * A local chat with no server copy is kept. That is the first sign-in on a
 * new account: everything you have carries up rather than being erased by an
 * empty server list.
 *
 * Deleted chats are held back by the tombstone list, and they have to be.
 * Without it a delete that did not reach the server -- offline, or a dropped
 * response -- comes back on the next pull, and the user deletes the same
 * conversation again and again while the app insists on restoring it.
 */
export function reconcile(
  local: Session[],
  remote: Session[],
  deleted: ReadonlySet<string> = new Set(),
): Session[] {
  const byId = new Map<string, Session>();
  for (const s of local) if (!deleted.has(s.id)) byId.set(s.id, s);
  for (const s of remote) {
    if (deleted.has(s.id)) continue;
    const mine = byId.get(s.id);
    if (!mine || (s.updatedAt ?? 0) > (mine.updatedAt ?? 0)) byId.set(s.id, s);
  }
  return [...byId.values()].sort((a, b) => (b.updatedAt ?? 0) - (a.updatedAt ?? 0));
}

/**
 * Deletes that may not have reached the server yet.
 *
 * Kept per identity and bounded in both directions: TOMBSTONE_TTL_MS so the
 * list cannot grow forever, and TOMBSTONE_MAX so a scripted client cannot
 * fill localStorage with them. An entry older than the TTL is dropped on the
 * assumption the delete landed -- if it somehow did not, the chat reappears
 * once, which is a far better failure than a list that grows without end.
 */
const TOMB_KEY = "capstone.deleted.v1";
const TOMBSTONE_TTL_MS = 30 * 24 * 60 * 60 * 1000;
const TOMBSTONE_MAX = 500;

function tombKey(sub: string | null): string {
  return sub ? `${TOMB_KEY}.${sub}` : TOMB_KEY;
}

export function tombstones(sub: string | null): Map<string, number> {
  try {
    const raw = localStorage.getItem(tombKey(sub));
    if (!raw) return new Map();
    const parsed: unknown = JSON.parse(raw);
    if (!parsed || typeof parsed !== "object") return new Map();
    const cutoff = Date.now() - TOMBSTONE_TTL_MS;
    return new Map(
      Object.entries(parsed as Record<string, unknown>).flatMap(([id, at]) =>
        typeof at === "number" && at > cutoff ? [[id, at] as [string, number]] : [],
      ),
    );
  } catch {
    return new Map();
  }
}

function writeTombstones(sub: string | null, tombs: Map<string, number>): void {
  try {
    const trimmed = [...tombs.entries()]
      .sort((a, b) => b[1] - a[1])
      .slice(0, TOMBSTONE_MAX);
    localStorage.setItem(tombKey(sub), JSON.stringify(Object.fromEntries(trimmed)));
  } catch {
    /* quota or private browsing; the delete still happened locally */
  }
}

export function markDeleted(sub: string | null, id: string): void {
  const tombs = tombstones(sub);
  tombs.set(id, Date.now());
  writeTombstones(sub, tombs);
}

/** Drop a tombstone once the server has confirmed the chat is gone. */
export function clearTombstone(sub: string | null, id: string): void {
  const tombs = tombstones(sub);
  if (tombs.delete(id)) writeTombstones(sub, tombs);
}

/** Upsert one conversation. Never throws; a failure is a slower sync. */
export async function push(session: Session): Promise<void> {
  try {
    await fetch(`/v1/chats/${encodeURIComponent(session.id)}`, {
      method: "PUT",
      headers: { "content-type": "application/json", ...authHeader() },
      body: JSON.stringify({
        id: session.id,
        title: session.title,
        createdAt: session.createdAt,
        updatedAt: session.updatedAt,
        // Only the fields the server's model declares. Sending `streaming`
        // would be rejected by nothing and stored forever as a flag that is
        // meaningless outside the tab that set it.
        messages: session.messages.map((m) => ({
          id: m.id,
          role: m.role,
          content: m.content,
          // A question turn carries structure, so it syncs as structure.
          // Without this line a conversation restored on a second device
          // shows the answer and nothing of the question that followed it,
          // and the user cannot tell whether they were asked.
          ...(m.ask ? { ask: m.ask } : {}),
        })),
      }),
    });
  } catch {
    /* the local copy is already saved; the next edit retries this */
  }
}

/**
 * Forget one conversation server-side. Idempotent, like the route.
 *
 * A tombstone goes down FIRST and is only lifted once the server confirms.
 * Written in that order on purpose: a crash between the two leaves a chat
 * hidden locally that still exists on the server, which the next successful
 * retry resolves. The other order would leave it visible locally and deleted
 * on the server, and the next pull would not bring it back -- so the user
 * would be looking at a conversation their other devices no longer have.
 */
export async function remove(sub: string | null, id: string): Promise<void> {
  markDeleted(sub, id);
  try {
    const res = await fetch(`/v1/chats/${encodeURIComponent(id)}`, {
      method: "DELETE",
      headers: authHeader(),
    });
    if (res.ok) clearTombstone(sub, id);
  } catch {
    /* the tombstone keeps it hidden; retryPendingDeletes picks it up */
  }
}

/**
 * Re-send deletes that never landed. Called after a successful pull, when
 * the network is known to be working and the server list is in hand.
 */
export async function retryPendingDeletes(sub: string | null): Promise<void> {
  const pending = [...tombstones(sub).keys()];
  if (!pending.length) return;
  await Promise.all(pending.map((id) => remove(sub, id)));
}
