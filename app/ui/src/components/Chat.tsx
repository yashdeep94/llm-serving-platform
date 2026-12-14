import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { ArrowDown, Check, Menu, PanelLeft, Pencil, RefreshCw, X } from "lucide-react";
import type { Artifact, Ask, Attachment, Failure, Message, Session, Source, TurnStats } from "../lib/types";
import {
  assistantPlaceholder,
  clearStoredSessions,
  emptySession,
  loadActiveId,
  loadSessions,
  saveActiveId,
  saveSessions,
  setStorageOwner,
  storageOwner,
  titleFrom,
  userMessage,
} from "../lib/sessions";
import * as chats from "../lib/chats";
import { sendChat } from "../lib/stream";
import { fetchAuthState, signOut, type User } from "../lib/auth";
import { capabilities, refreshCapabilities, type Capabilities } from "../lib/capabilities";
import { useOverlayKeys } from "../lib/overlay";
import { CopyButton } from "./CopyButton";
import { ArtifactCard } from "./ArtifactCard";
import { ArtifactPanel } from "./ArtifactPanel";
import { Answer } from "./Answer";
import { AskChips } from "./AskChips";
import { AuthDialog } from "./AuthDialog";
import { Composer } from "./Composer";
import { Notice } from "./Notice";
import { Sidebar } from "./Sidebar";
import { Sources } from "./Sources";

const MAX_TOKENS = 512;

/**
 * Starters for the empty screen.
 *
 * These used to be four questions about this system's own internals -- token
 * buckets, queue depth, KV cache. They answered well, because the system
 * prompt knows about all of it, but they framed the product as a demo of
 * itself: the first thing a new reader was offered was a quiz on the
 * infrastructure they are standing on. Nobody opens an assistant wanting to
 * discuss its admission control.
 *
 * General, and phrased as the reader's own errand rather than as a topic --
 * "Draft an email", not "Email drafting". One each from the four things
 * people actually arrive with: write something, understand something, decide
 * something, fix something.
 */
const SUGGESTIONS = [
  "Draft an email I've been putting off",
  "Explain something in plain language",
  "Talk through a decision I'm stuck on",
  "Find what's wrong with this code",
];

/**
 * "Good morning" / "Good afternoon" / "Good evening", from the READER's
 * clock.
 *
 * Deliberately the browser's local time and not the server's. The service
 * runs in one region and the person reading may not be in it; a greeting
 * that insists it is morning at someone's 9pm is worse than no greeting,
 * and this is the first line on the screen. `new Date()` is the reader's
 * own timezone by definition, so there is nothing to configure.
 *
 * Boundaries are the conventional ones: < 12 morning, < 18 afternoon, then
 * evening. No "good night" -- it reads as a farewell on a screen someone has
 * just opened.
 */
function greeting(now: Date = new Date()): string {
  const h = now.getHours();
  if (h < 12) return "Good morning";
  if (h < 18) return "Good afternoon";
  return "Good evening";
}

/**
 * The name to greet, or "" to greet nobody by name.
 *
 * Falls back from the chosen display name to the local part of the email,
 * because an account created before the name field existed still has one and
 * "Good morning, yash" beats "Good morning" for someone who is signed in.
 * Only used for display -- see Identity.name on the server, which is not an
 * identity and is never billed against.
 */
function displayName(user: { name?: string; email?: string } | null): string {
  if (!user) return "";
  const name = (user.name || "").trim();
  if (name) return name.split(/\s+/)[0];
  const local = (user.email || "").split("@")[0];
  // An email local part can be anything; only use it when it reads like a
  // name rather than like an identifier (no dots, digits or underscores).
  return /^[a-z]{2,20}$/i.test(local) ? local : "";
}

/** How often the conversation store may be written during a stream. Low
 *  enough that losing the gap costs a sentence, high enough that the write is
 *  nowhere near the token path. */
const SAVE_INTERVAL_MS = 700;

/** The hover-revealed action row under a turn. Kept in one place because a
 *  copy button that looks unlike the retry button beside it reads as two
 *  different kinds of control. focus-visible, not just hover: these have to
 *  be reachable without a mouse. */
const ACTION =
  "flex items-center gap-1.5 rounded px-1.5 py-1 text-[12px] text-ink-faint " +
  "touch-visible opacity-0 transition hover:text-ink focus-visible:opacity-100 group-hover:opacity-100";

/** The three-dot wait indicator. Pure decoration would be a nice-to-have;
 *  this is the only thing on screen between pressing send and the first
 *  token, so it is the entire answer to "did that work?". */
function Dots() {
  return (
    <span aria-hidden="true" className="inline-flex items-center">
      <i className="thinking-dot" />
      <i className="thinking-dot" />
      <i className="thinking-dot" />
    </span>
  );
}

export function Chat() {
  // Both pieces of state come from ONE read of storage.
  //
  // They used to be initialised independently, each calling loadSessions().
  // On a first visit the second read returned [] -- the session the first
  // initialiser had just created existed only in React state -- so activeId
  // became "". Every patchActive() then matched no session and silently
  // dropped the message: a brand-new visitor could send a prompt, get a real
  // answer from the model, and watch nothing appear. It worked in testing only
  // because localStorage already held a session from an earlier run, which is
  // precisely the state no first-time visitor is in.
  const [boot] = useState(() => {
    const loaded = loadSessions();
    const sessions = loaded.length ? loaded : [emptySession()];
    const stored = loadActiveId();
    const activeId =
      stored && sessions.some((s) => s.id === stored) ? stored : sessions[0].id;
    return { sessions, activeId };
  });
  const [sessions, setSessions] = useState<Session[]>(boot.sessions);
  const [activeId, setActiveId] = useState<string>(boot.activeId);

  const [draft, setDraft] = useState("");
  const [quotaKey, setQuotaKey] = useState(0);
  const [sidebarOpen, setSidebarOpen] = useState(false);
  const [attachments, setAttachments] = useState<Attachment[]>([]);
  const [editing, setEditing] = useState<string | null>(null);
  const [editDraft, setEditDraft] = useState("");

  const [user, setUser] = useState<User | null>(null);
  const [authEnabled, setAuthEnabled] = useState(false);
  /**
   * Whether /v1/auth/me has answered yet.
   *
   * `user === null` cannot carry this: it means both "anonymous" and "we
   * have not asked". The storage namespace depends on the answer, so acting
   * on the wrong one would read an empty account store on every page load
   * and flash an empty sidebar at a signed-in user.
   */
  const [authResolved, setAuthResolved] = useState(false);
  /** True only when the deployment has a table AND the caller is signed in. */
  const [syncOn, setSyncOn] = useState(false);
  const [caps, setCaps] = useState<Capabilities | null>(null);
  const opsLink = !!caps?.ops;
  // Empty string when nobody is signed in, which the greeting renders as a
  // bare "Good morning" rather than a dangling comma.
  const who = displayName(user);
  /** The file open in the side panel. While it is open, what the user types
   *  revises THAT file rather than starting a new one. */
  const [openArtifact, setOpenArtifact] = useState<Artifact | null>(null);

  // Escape and a Tab cycle for the two surfaces that cover the conversation.
  // AuthDialog already had both; these did not, so Tab walked out of them
  // into the composer behind. One shared hook rather than three copies --
  // see lib/overlay.ts.
  const drawerRef = useRef<HTMLDivElement>(null);
  const overlayRef = useRef<HTMLDivElement>(null);
  useOverlayKeys(sidebarOpen, drawerRef, () => setSidebarOpen(false));
  useOverlayKeys(!!openArtifact, overlayRef, () => setOpenArtifact(null));

  // A zip is DERIVED, so it is the one open file that cannot be edited.
  //
  // Its stored "source" is the list of names inside it, and its extension has
  // no builder. Sending it as the edit target told the model to revise a file
  // whose contents are three filenames and to return it as ```file
  // name="files.zip"` -- which nothing can build, so the block stays in the
  // prose and the user gets a code block of filenames pasted into the chat
  // instead of the change they asked for. Ask for a change to what is IN the
  // archive instead; the archive is rebuilt from that.
  const editable = openArtifact && openArtifact.kind !== "bundle"
    ? openArtifact
    : null;
  const [authOpen, setAuthOpen] = useState(false);

  /**
   * One controller PER CONVERSATION, not one for the app.
   *
   * A single ref could only ever point at the newest request, so the moment
   * two runs overlapped -- send-while-streaming, or starting a turn in
   * another chat -- the older one became unreachable and could never be
   * stopped. Keyed by session, a run is always cancellable by the thing that
   * owns it, and a run finishing cannot clear a controller it does not own.
   */
  const abortRefs = useRef<Map<string, AbortController>>(new Map());

  // Leaving the app must not leave the GPU generating for nobody. Without
  // this the fetch, the reader loop and the sequence slot all outlive the
  // component that started them.
  useEffect(() => {
    const controllers = abortRefs.current;
    return () => {
      controllers.forEach((c) => c.abort());
      controllers.clear();
    };
  }, []);
  const scrollRef = useRef<HTMLDivElement>(null);
  const stickRef = useRef(true);
  const [showJump, setShowJump] = useState(false);
  const [scrolled, setScrolled] = useState(false);

  const active = useMemo(
    () => sessions.find((s) => s.id === activeId) ?? sessions[0],
    [sessions, activeId],
  );

  // Derived, not a separate boolean. A single app-wide `streaming` flag
  // belonged to whichever run set it last, so switching conversations
  // mid-answer showed Stop over an empty transcript and refused to let you
  // type -- while pressing it killed an answer in a chat you were no longer
  // looking at. The conversation's own messages already know.
  const streaming = (active?.messages ?? []).some((m) => m.streaming);

  // Belt and braces for the bug above: if the two ever drift again, resync
  // instead of dropping writes on the floor. Silent data loss is the worst
  // possible failure here, so it is worth one effect to make it impossible.
  useEffect(() => {
    if (active && active.id !== activeId) setActiveId(active.id);
  }, [active, activeId]);

  /**
   * Persist on a leading-edge throttle, not a plain debounce.
   *
   * Every token patches the active session, which re-identifies the whole
   * array and fires this effect: a full JSON.stringify of every conversation
   * plus a blocking localStorage write, up to sixty times a second for the
   * length of every answer. So it has to be rate-limited.
   *
   * But a trailing debounce is the wrong tool, and measurably so: because the
   * input never pauses during a stream, the timer resets forever and NOTHING
   * is written for the entire answer. Closing the tab mid-answer then loses
   * the whole turn -- a worse bug than the one being fixed. A floor on the
   * interval instead means writes happen at a bounded cost AND keep happening
   * while tokens arrive.
   */
  const lastSave = useRef(0);
  /** id -> the `updatedAt` last sent to the server, so a push is only ever
   *  made for a conversation that actually changed. */
  const pushed = useRef<Map<string, number>>(new Map());
  /**
   * The identity whose local copy should be wiped once we leave it.
   *
   * Set only while sync is confirmed on, so the purge is conditional on the
   * server actually holding a copy. With sync off, localStorage IS the
   * conversation and clearing it on sign-out would be data loss wearing a
   * privacy costume -- the two cases genuinely differ.
   *
   * Why a ref consumed by the identity effect, rather than a line in the
   * sign-out handler where it obviously belongs: purging there raced the
   * autosave and lost. Sign-out clears the user, but the 700 ms throttled
   * write is still pointed at the old namespace for a few more milliseconds,
   * so it recreated the key the handler had just deleted. Measured, not
   * theorised -- the key was still there afterwards. The purge has to happen
   * AFTER storage has been repointed, and that only happens in one place.
   */
  const purgeOnLeave = useRef<string | null>(null);
  useEffect(() => {
    const since = Date.now() - lastSave.current;
    const write = () => {
      lastSave.current = Date.now();
      saveSessions(sessions);
      if (!syncOn) return;
      for (const s of sessions) {
        // Never mid-answer. At a 700 ms floor a sixty-second answer would
        // be eighty-five PUTs of a conversation that is still growing, for
        // one useful result. The flag clears when the stream ends, which
        // re-runs this effect with the finished turn.
        if (s.messages.some((m) => m.streaming)) continue;
        // An empty conversation is a placeholder, not content. Every boot
        // makes one, so syncing them would put a row in the table per device
        // per visit and litter the sidebar on the others with "New chat".
        if (!s.messages.length) continue;
        if (pushed.current.get(s.id) === s.updatedAt) continue;
        pushed.current.set(s.id, s.updatedAt);
        void chats.push(s);
      }
    };
    if (since >= SAVE_INTERVAL_MS) {
      write();
      return;
    }
    const t = window.setTimeout(write, SAVE_INTERVAL_MS - since);
    return () => window.clearTimeout(t);
  }, [sessions, syncOn]);
  useEffect(() => {
    if (activeId) saveActiveId(activeId);
  }, [activeId]);

  /**
   * Follow the identity: swap the store, then catch up with the server.
   *
   * The two halves are deliberately in one effect and in this order. Storage
   * is namespaced by `sub`, so pointing it at the new identity has to happen
   * BEFORE any further write -- otherwise the next autosave files one
   * account's conversations under another's key, which is the bug this whole
   * change exists to fix.
   *
   * `cancelled` matters more than usual here. Signing in and straight back
   * out, or a slow /v1/chats, would otherwise let a response for the old
   * identity land in state that now belongs to the new one.
   */
  useEffect(() => {
    if (!authResolved) return;
    const sub = user?.sub ?? null;
    let cancelled = false;

    // Everything the OUTGOING identity had, read before the namespace moves.
    const carried = sub && !storageOwner() ? loadSessions() : [];
    if (setStorageOwner(sub)) {
      const leaving = purgeOnLeave.current;
      if (leaving && leaving !== sub) {
        clearStoredSessions(leaving);
        purgeOnLeave.current = null;
      }
      const mine = loadSessions();
      const stored = loadActiveId();
      const list = mine.length ? mine : [emptySession()];
      pushed.current.clear();
      setSessions(list);
      setActiveId(
        stored && list.some((x) => x.id === stored) ? stored : list[0].id,
      );
    }
    if (!sub) {
      setSyncOn(false);
      return;
    }

    void (async () => {
      const { enabled, chats: remote } = await chats.pull();
      if (cancelled) return;
      setSyncOn(enabled);
      if (!enabled) return;
      purgeOnLeave.current = sub;
      void chats.retryPendingDeletes(sub);
      const tombs = new Set(chats.tombstones(sub).keys());
      setSessions((prev) => {
        const merged = chats.reconcile(prev, remote, tombs);
        // Adoption, once, and only into an account that has nothing.
        //
        // Someone chats anonymously, likes it, signs up -- and watching that
        // conversation disappear is a bad first minute. Carrying it over is
        // safe only when there is provably nothing to overwrite: no chats on
        // the server AND none in this account's local store. Any other case
        // risks handing one person's conversations to another, so it does
        // not merge.
        const empty =
          !remote.length && merged.every((x) => x.messages.length === 0);
        const adopted =
          empty && carried.some((x) => x.messages.length > 0) ? carried : [];
        const next = adopted.length ? chats.reconcile(adopted, [], tombs) : merged;
        return next.length ? next : [emptySession()];
      });
    })();

    return () => {
      cancelled = true;
    };
  }, [authResolved, user?.sub]);

  // Re-asked whenever the identity changes, not once per page: whether the
  // operations console is reachable is a fact about the CALLER, so signing in
  // or out can turn the header link on or off.
  useEffect(() => {
    refreshCapabilities();
    capabilities().then(setCaps);
  }, [user?.sub]);

  useEffect(() => {
    fetchAuthState()
      .then((s) => {
        setAuthEnabled(s.enabled);
        setUser(s.user);
      })
      .catch(() => undefined)
      // Resolved either way. A failed /v1/auth/me means anonymous, and
      // leaving this false would freeze storage in "not asked yet" forever,
      // so a network blip at boot would silently stop every write.
      .finally(() => setAuthResolved(true));
  }, []);

  // ---------------------------------------------------------------------
  // Auto-scroll that yields to the reader.
  //
  // Following the stream is right until the moment someone scrolls up to
  // re-read something -- after that, yanking them back to the bottom on every
  // token is the single most irritating thing a chat UI can do. So the view
  // sticks only while the reader is already near the bottom, and a button
  // offers the way back rather than forcing it.
  // ---------------------------------------------------------------------
  const onScroll = useCallback(() => {
    const el = scrollRef.current;
    if (!el) return;
    const distance = el.scrollHeight - el.scrollTop - el.clientHeight;
    stickRef.current = distance < 80;
    setShowJump(!stickRef.current);
    // The header rule exists to stop text sliding out from under the header
    // with nothing between the two. Until something is actually scrolled up
    // there, it divides a surface from itself -- a hard line across the top
    // of an otherwise empty white screen, and the most prominent mark on the
    // first thing anyone sees. So it is drawn only once there is content
    // behind it to separate.
    setScrolled(el.scrollTop > 2);
  }, []);

  const scrollToBottom = useCallback((smooth = false) => {
    const el = scrollRef.current;
    if (!el) return;
    el.scrollTo({ top: el.scrollHeight, behavior: smooth ? "smooth" : "auto" });
    stickRef.current = true;
    setShowJump(false);
  }, []);

  useEffect(() => {
    // Not on an empty conversation. The welcome screen is centred and, on a
    // short viewport, taller than its scrollport -- so sticking to the bottom
    // scrolls the headline out of sight before the user has read a word of
    // it. There is nothing to follow until there is a message to follow.
    if (!active?.messages.length) return;
    if (stickRef.current) scrollToBottom();
  }, [active?.messages, scrollToBottom]);

  // ---------------------------------------------------------------------
  // Mutating the active session
  // ---------------------------------------------------------------------
  // Addressed by session id rather than "whichever is active now": a run
  // started in one conversation must keep writing into that conversation even
  // if the reader switches to another while it streams.
  const patchSession = useCallback(
    (sid: string, fn: (s: Session) => Session) => {
      setSessions((prev) =>
        prev.map((s) => (s.id === sid ? { ...fn(s), updatedAt: Date.now() } : s)),
      );
    },
    [],
  );

  const patchActive = useCallback(
    (fn: (s: Session) => Session) => patchSession(activeId, fn),
    [patchSession, activeId],
  );

  const patchMessage = useCallback(
    (sid: string, id: string, fn: (m: Message) => Message) => {
      patchSession(sid, (s) => ({
        ...s,
        messages: s.messages.map((m) => (m.id === id ? fn(m) : m)),
      }));
    },
    [patchSession],
  );

  // ---------------------------------------------------------------------
  // A turn
  // ---------------------------------------------------------------------
  const run = useCallback(
    async (
      sid: string,
      history: Message[],
      opts: { files: Attachment[]; editArtifactId?: string },
    ) => {
      const placeholder = assistantPlaceholder();
      patchSession(sid, (s) => ({ ...s, messages: [...history, placeholder] }));
      stickRef.current = true;

      // Replace this conversation's controller, aborting whatever it had.
      const controller = new AbortController();
      abortRefs.current.get(sid)?.abort();
      abortRefs.current.set(sid, controller);

      // Tokens arrive far faster than React should re-render. Buffer them and
      // flush on a frame, so a fast stream costs one render per frame instead
      // of one per token.
      let pending = "";
      let frame = 0;
      const flush = () => {
        frame = 0;
        if (!pending) return;
        const chunk = pending;
        pending = "";
        patchMessage(sid, placeholder.id, (m) => ({ ...m, content: m.content + chunk }));
      };

      await sendChat(
        {
          // Only turns that actually happened. A shed or failed placeholder
          // is an empty assistant message, and an aborted one is half a
          // sentence the model never finished -- replaying either as though
          // the assistant had said it degrades every following answer, and
          // the gateway accepts empty content without complaint.
          messages: history
            .filter((m) => m.role === "user" || (m.content && !m.failure))
            .map(({ role, content }) => ({ role, content })),
          maxTokens: MAX_TOKENS,
          signal: controller.signal,
          fileIds: opts.files.map((f) => f.file_id),
          editArtifactId: opts.editArtifactId,
        },
        {
          onStage: (stage) =>
            patchMessage(sid, placeholder.id, (m) => ({ ...m, stage })),
          onSources: (sources: Source[]) =>
            patchMessage(sid, placeholder.id, (m) => ({ ...m, sources })),
          onAsk: (ask: Ask) =>
            patchMessage(sid, placeholder.id, (m) => ({ ...m, ask })),
          onTruncated: (files: string[]) =>
            patchMessage(sid, placeholder.id, (m) => ({ ...m, truncated: files })),
          onArtifactsDegraded: (source: string) => {
            // Cancel the pending flush and drop what it was holding FIRST.
            // `source` is the whole answer, so an in-flight chunk landing
            // after this would append a duplicate tail to it.
            if (frame) cancelAnimationFrame(frame);
            frame = 0;
            pending = "";
            // Replace the visible text with the source. The stripped version
            // reads as "here are your three files" above nothing at all.
            patchMessage(sid, placeholder.id, (m) => ({
              ...m,
              content: source || m.content,
              artifactsDegraded: true,
            }));
          },
          onArtifacts: (artifacts: Artifact[]) => {
            patchMessage(sid, placeholder.id, (m) => ({ ...m, artifacts }));
            // A revision replaces what the panel is showing. Swapping it
            // here means the user watches the file they are editing change,
            // which is the entire point of having it open.
            if (artifacts.length) setOpenArtifact(artifacts[0]);
          },
          onDelta: (text) => {
            pending += text;
            if (!frame) frame = requestAnimationFrame(flush);
          },
          onDone: (stats: TurnStats) => {
            if (frame) cancelAnimationFrame(frame);
            flush();
            patchMessage(sid, placeholder.id, (m) => ({
              ...m,
              stats,
              stage: null,
              streaming: false,
            }));
          },
          onFailure: (failure: Failure) => {
            if (frame) cancelAnimationFrame(frame);
            flush();
            patchMessage(sid, placeholder.id, (m) => ({
              ...m,
              failure,
              stage: null,
              streaming: false,
            }));
          },
        },
      );

      // Only clear the slot if it is still ours. A newer run in this same
      // conversation may have replaced it while this one was unwinding, and
      // clearing that one would leave a live stream nobody can stop.
      if (abortRefs.current.get(sid) === controller) abortRefs.current.delete(sid);
      setQuotaKey((k) => k + 1);
    },
    [patchSession, patchMessage],
  );

  // `override` is for the suggestion chips, which used to call setDraft and
  // nothing else -- they filled an input at the far bottom of the viewport
  // while the chip itself sat centred, so clicking one read as a dead
  // control. They send now, and the text comes from the chip rather than
  // from state that has not been committed yet.
  const send = useCallback((override?: string) => {
    const text = (override ?? draft).trim();
    if ((!text && attachments.length === 0) || !active) return;

    // Sending while a reply is still arriving: stop that one first.
    //
    // The alternative -- queueing behind it -- reads as a frozen input and,
    // worse, holds a sequence slot generating an answer the user has already
    // moved on from. Aborting returns the slot immediately, which is the same
    // reason Stop exists at all.
    if (streaming) abortRefs.current.get(active.id)?.abort();

    setDraft("");
    const files = attachments;
    setAttachments([]);
    // Optimistic echo: the user's message is on screen before the request is
    // even made. It costs nothing and removes all perceived latency from the
    // first paint of a turn.
    const msg = userMessage(text);
    if (files.length) msg.attachments = files;
    const history = [...active.messages, msg];
    if (active.messages.length === 0) {
      patchActive((s) => ({ ...s, title: titleFrom(text || files[0]?.name || "") }));
    }
    void run(active.id, history, {
      files,
      editArtifactId: editable?.artifact_id,
    });
  }, [draft, active, attachments, streaming, editable, patchActive, run]);

  const stop = useCallback(() => {
    if (active) abortRefs.current.get(active.id)?.abort();
  }, [active]);

  /**
   * Answer the model's clarifying question.
   *
   * Deliberately NOT send(choice). send() builds its history from `active`,
   * which has not seen the patch marking the question answered yet, and
   * run() REPLACES the session's messages with the history it is handed --
   * so the lock would be written and then immediately overwritten by a
   * stale copy. The chips would come back live under an answer that had
   * already moved on.
   *
   * Marking and sending are therefore one operation over one array.
   */
  const answerAsk = useCallback(
    (messageId: string, choice: string) => {
      const text = choice.trim();
      if (!active || !text) return;
      if (streaming) abortRefs.current.get(active.id)?.abort();
      const history = active.messages.map((m) =>
        m.id === messageId && m.ask
          ? { ...m, ask: { ...m.ask, answered: text } }
          : m,
      );
      void run(active.id, [...history, userMessage(text)], { files: [] });
    },
    [active, streaming, run],
  );

  /**
   * Ask again for ONE specific answer.
   *
   * It takes the id of the answer being redone, because the button is drawn
   * under every completed answer in the conversation. Without it, "Try again"
   * under the second reply of a long chat silently regenerated the last one
   * instead -- the user asking for a different answer to an old question got
   * a different answer to their most recent one.
   */
  const retry = useCallback(
    (messageId: string) => {
      if (!active) return;
      const index = active.messages.findIndex((m) => m.id === messageId);
      if (index < 0) return;
      const history = active.messages.slice(0, index);
      if (!history.length) return;
      const last = history[history.length - 1];
      void run(active.id, history, { files: last.attachments ?? [] });
    },
    [active, run],
  );

  /**
   * Edit an earlier message and continue from there.
   *
   * Everything after the edited message is discarded, because it was a reply
   * to a question that no longer exists -- keeping it would leave a transcript
   * where the answers do not match the questions. This is the one destructive
   * action in the app, which is why it takes an explicit save rather than
   * happening on blur, and why the panel says so before you commit.
   */
  const saveEdit = useCallback(
    (id: string) => {
      if (!active) return;
      const text = editDraft.trim();
      setEditing(null);
      if (!text) return;
      const index = active.messages.findIndex((m) => m.id === id);
      if (index < 0) return;
      if (streaming) abortRefs.current.get(active.id)?.abort();
      const edited = { ...active.messages[index], content: text };
      const history = [...active.messages.slice(0, index), edited];
      // The title is derived from the opening message, so editing that
      // message has to re-derive it -- otherwise the sidebar and the header
      // go on naming a question the conversation no longer contains.
      if (index === 0) {
        patchActive((sn) => ({ ...sn, title: titleFrom(text) }));
      }
      void run(active.id, history, { files: edited.attachments ?? [] });
    },
    [active, editDraft, streaming, patchActive, run],
  );

  // ---------------------------------------------------------------------
  // Session actions
  // ---------------------------------------------------------------------
  const newChat = useCallback(() => {
    // Already on an empty chat: clear the composer state and stop. Without
    // this, clicking New chat three times -- which is what someone does when
    // handed an app they have not seen before -- leaves three identical
    // "New chat" rows in the sidebar, and saveSessions persists them across
    // a reload. They are excluded from server sync but not from the list.
    if (active && active.messages.length === 0) {
      setSidebarOpen(false);
      setAttachments([]);
      setOpenArtifact(null);
      return;
    }
    const s = emptySession();
    setSessions((prev) => [s, ...prev]);
    setActiveId(s.id);
    setSidebarOpen(false);
    setAttachments([]);
    // The open artifact IS the edit target -- `editable` reads it, and send()
    // puts it on the wire as editArtifactId. Left alone it outlived the
    // conversation that produced it, so the first message of a BRAND NEW chat
    // was sent as a revision of a file the user could no longer see. The
    // model dutifully returned that file instead of an answer, which looks
    // like the model ignoring the question.
    //
    // Same reasoning as the attachments line above, one object later.
    setOpenArtifact(null);
  }, [active]);

  const deleteChat = useCallback(
    (id: string) => {
      // Computed outside the updater. React may invoke an updater twice, and
      // this one both created a session and called setActiveId -- so deleting
      // the last conversation in development produced two different sessions
      // and pointed activeId at the one that was thrown away.
      abortRefs.current.get(id)?.abort();
      abortRefs.current.delete(id);
      const next = sessions.filter((s) => s.id !== id);
      const list = next.length ? next : [emptySession()];
      setSessions(list);
      if (id === activeId) {
        setActiveId(list[0].id);
        // Deleting the active chat lands the user in a different one, which
        // is a chat switch by another name -- so it has to drop the same
        // three pieces of per-conversation state that newChat and onSelect
        // drop. Left alone, "Editing <file>" stayed pinned above the
        // composer and the next message went out as a revision of a file
        // belonging to the conversation just deleted.
        setAttachments([]);
        setOpenArtifact(null);
        setEditing(null);
      }
      // Locally first, server after. A delete must feel instant and must
      // work offline; chats.remove writes a tombstone so a request that
      // never lands cannot resurrect the conversation on the next pull.
      pushed.current.delete(id);
      if (syncOn) void chats.remove(user?.sub ?? null, id);
    },
    [sessions, activeId, syncOn, user?.sub],
  );

  const messages = active?.messages ?? [];
  const isEmpty = messages.length === 0;


  /**
   * What a screen reader is told, and nothing else is.
   *
   * The rendered answer used to carry aria-live itself. react-markdown
   * rebuilds that whole subtree on every frame, so the changed-node set was
   * the entire answer and the reader re-announced the growing text up to
   * sixty times a second -- which makes a long answer genuinely unusable.
   * This region exists from first paint, stays empty during the stream, and
   * speaks once when the turn is over.
   */
  const announcement = useMemo(() => {
    const last = messages[messages.length - 1];
    if (!last || last.role !== "assistant" || last.streaming) return "";
    if (last.failure) return "The request did not complete.";
    return last.content ? `Response complete. ${last.content}` : "";
  }, [messages]);

  const sidebar = (onClose?: () => void) => (
    <Sidebar
      sessions={sessions}
      activeId={activeId}
      quotaKey={quotaKey}
      syncOn={syncOn}
      user={user}
      authEnabled={authEnabled}
      onSignIn={() => {
        setAuthOpen(true);
        onClose?.();
      }}
      onSignOut={() => {
        signOut();
        setUser(null);
        setSyncOn(false);
        setQuotaKey((k) => k + 1);
      }}
      onSelect={(id) => {
        setActiveId(id);
        // Attachments belong to the conversation they were staged in. Left
        // alone, a file picked in one chat rode along with the next message
        // sent in a different one. So does the open artifact, which is the
        // edit target -- see newChat.
        setAttachments([]);
        setOpenArtifact(null);
        setEditing(null);
        onClose?.();
      }}
      onNew={newChat}
      onRename={(id, title) =>
        setSessions((prev) => prev.map((s) => (s.id === id ? { ...s, title } : s)))
      }
      onDelete={deleteChat}
      onOpenArtifact={(a) => {
        setOpenArtifact(a);
        onClose?.();
      }}
      onArtifactDeleted={(id) => {
        // Close the panel if it is showing the file that just went away.
        // Leaving it open would offer Download on something the server has
        // already forgotten, which answers 503 -- a confusing way to find
        // out your own delete worked.
        setOpenArtifact((cur) => (cur?.artifact_id === id ? null : cur));
      }}
      openArtifactId={openArtifact?.artifact_id}
      onClose={onClose}
    />
  );

  return (
    <div className="flex h-full">
      <aside className="hidden w-64 shrink-0 md:block">{sidebar()}</aside>

      {sidebarOpen && (
        <div className="fixed inset-0 z-30 md:hidden">
          <button
            aria-label="Close sidebar"
            className="scrim-in absolute inset-0 bg-scrim/25"
            onClick={() => setSidebarOpen(false)}
          />
          <div
            ref={drawerRef}
            role="dialog"
            aria-modal="true"
            aria-label="Conversations"
            className="panel-in absolute inset-y-0 left-0 w-72 bg-paper shadow-xl"
          >
            {sidebar(() => setSidebarOpen(false))}
          </div>
        </div>
      )}

      <main className="conversation-area flex min-w-0 flex-1 flex-col">
        <div aria-live="polite" aria-atomic="true" className="sr-only">
          {streaming ? "Generating a response." : announcement}
        </div>
        <header
          className={`flex items-center gap-2 border-b px-3 py-2.5 transition-colors
                      duration-200 md:px-5 ${
                        // `&& !isEmpty` is belt and braces. Switching from a
                        // scrolled conversation to a new one shrinks the
                        // content, and clearing `scrolled` then depends on
                        // the browser firing a scroll event as it clamps
                        // scrollTop to 0. Chrome does; relying on it would
                        // leave a stray rule across the top of the welcome
                        // screen if any engine did not. The empty screen has
                        // nothing to scroll, so it can simply never draw it.
                        scrolled && !isEmpty ? "border-rule" : "border-transparent"
                      }`}
        >
          <button
            type="button"
            onClick={() => setSidebarOpen(true)}
            aria-label="Open conversations"
            className="rounded-lg p-1.5 text-ink-soft hover:bg-rule/50 md:hidden"
          >
            <Menu size={17} />
          </button>
          <PanelLeft size={15} className="hidden text-ink-faint md:block" />
          <h1 className="min-w-0 flex-1 truncate text-[13.5px] font-medium text-ink">
            {active?.title ?? "New chat"}
          </h1>
          {opsLink && (
            <a
              href="/ops"
              // A destination, not a caption. As bare faint text at 12px in
              // the corner this was indistinguishable from the metadata
              // elsewhere on the header, and it is the only link in the
              // product surface that leaves it. A hairline and a radius say
              // "this is a control" without raising its volume.
              className="touch-target rounded-lg border border-rule px-2.5 py-1 text-[12px]
                         text-ink-soft transition duration-150 hover:border-ink/30
                         hover:text-ink"
            >
              Operations
            </a>
          )}
        </header>

        <div
          ref={scrollRef}
          onScroll={onScroll}
          className="relative min-h-0 flex-1 overflow-y-auto"
        >
          {isEmpty ? (
            // min-h-full and justify-center belong on the SAME element, and
            // they were split across these two. A percentage min-height
            // resolves against the parent's height, and this inner div's
            // parent is auto-height, so min-h-full resolved to nothing and
            // justify-center had no free space to distribute. Measured at
            // 1920x1080: a 357px hero pinned to the top of a 670px
            // scrollport with ~310px of dead space under it. This is the
            // first frame anyone sees.
            // JUSTIFY-END, NOT CENTER, AND THE REASON IS THE COMPOSER.
            // Centred, this block sat ~340px above an input that is pinned
            // to the bottom of the window, so the first screen was a
            // headline floating alone with the one control you need out of
            // reach beneath it. Gemini and Claude solve that by lifting the
            // composer into the middle of the page -- which then has to
            // teleport to the bottom the moment you send, remounting and
            // taking the keyboard focus with it.
            //
            // Anchoring the hero to the bottom instead gets the same thing
            // their layout is actually buying -- greeting, starters and
            // input as ONE adjacent cluster the eye reads straight down --
            // while the composer never moves at all. The empty space
            // collects above the greeting, which is where a large quiet
            // margin belongs on a page set in a serif anyway.
            <div className="flex min-h-full flex-col justify-end px-4 pb-1 pt-10 md:px-6">
              <div className="mx-auto w-full max-w-[52rem]">
                {/* The one orchestrated entrance in the app. Everything else
                    animates to mark an event; this runs once, on the first
                    screen, and the starters follow the greeting in sequence
                    so the cluster assembles downward towards the composer
                    rather than appearing all at once. */}
                <h2
                  className="hero-in font-serif text-[1.75rem] leading-tight tracking-[-0.01em]
                             text-ink sm:text-[2.125rem]"
                >
                  {greeting()}
                  {who ? `, ${who}` : ""}
                </h2>
                {/* The model name was removed from here once, because a
                    hardcoded "Qwen3-14B" dated the screen the day the model
                    changed and it was the first thing anyone read. Both
                    objections were about the HARDCODING, and /v1/capabilities
                    answers that: this reads MODEL_LABEL from the server, so a
                    model swap moves it. It is back because the first screen
                    otherwise never says what this is -- a visitor sees a
                    greeting and four chips and cannot tell a self-hosted
                    model from a hosted API. Subdued, one line, below the
                    greeting, and absent entirely until the answer arrives
                    rather than flashing a placeholder. */}
                {caps?.model ? (
                  <p className="mt-2 text-[0.8125rem] text-ink-soft">
                    Running {caps.model} on a single GPU.
                  </p>
                ) : null}
                <ul className="mt-5 flex flex-wrap gap-2 sm:mt-6">
                  {SUGGESTIONS.map((s, i) => (
                    <li key={s}>
                      <button
                        type="button"
                        onClick={() => void send(s)}
                        // 70ms apart: close enough to read as one movement,
                        // far enough that the order is legible. The delay is
                        // inline because it is per-item data, not a style --
                        // and prefers-reduced-motion drops the animation
                        // outright, which makes the delay moot rather than
                        // leaving items invisible.
                        style={{ animationDelay: `${90 + i * 70}ms` }}
                        // A FILL, NOT AN OUTLINE. Four outlined chips sat
                        // directly above an outlined composer, so the first
                        // screen was five boxes of the same weight and
                        // nothing on it read as the thing to use. The tint
                        // separates them from white paper without adding a
                        // line, and deepening it on hover is a clearer
                        // affordance than darkening a border was.
                        className="hero-in rounded-xl bg-paper-sunk px-3.5 py-2 text-left
                                   text-[13px] leading-snug text-ink-soft transition
                                   duration-150 hover:-translate-y-px hover:bg-rule/45
                                   hover:text-ink active:translate-y-0 active:scale-[0.98]"
                      >
                        {s}
                      </button>
                    </li>
                  ))}
                </ul>
              </div>
            </div>
          ) : (
            <div className="px-4 py-6 md:px-6">
              <div className="mx-auto w-full max-w-[52rem]">
                {messages.map((m) =>
                  m.role === "user" ? (
                    <div key={m.id} className="turn-in group mb-6 flex justify-end">
                      {editing === m.id ? (
                        <div
                          className="w-full max-w-[85%] rounded-2xl border border-rule
                                     bg-paper-sunk/60 p-2.5 transition
                                     focus-within:border-ink/35"
                        >
                          <textarea
                            autoFocus
                            value={editDraft}
                            onChange={(e) => setEditDraft(e.target.value)}
                            onKeyDown={(e) => {
                              if (e.key === "Enter" && !e.shiftKey) {
                                e.preventDefault();
                                saveEdit(m.id);
                              }
                              if (e.key === "Escape") setEditing(null);
                            }}
                            rows={3}
                            aria-label="Edit message"
                            className="w-full resize-none bg-transparent text-[14.5px]
                                       leading-relaxed text-ink focus:outline-none"
                          />
                          <div className="mt-1.5 flex flex-wrap items-center justify-end gap-2">
                            <span className="mr-auto text-[11.5px] text-ink-faint">
                              Replies after this are replaced.
                            </span>
                            <button
                              type="button"
                              onClick={() => setEditing(null)}
                              className="flex items-center gap-1 rounded border border-rule px-2 py-1 text-[12px] text-ink-soft hover:text-ink"
                            >
                              <X size={11} /> Cancel
                            </button>
                            <button
                              type="button"
                              onClick={() => saveEdit(m.id)}
                              className="flex items-center gap-1 rounded bg-ink px-2.5 py-1 text-[12px] text-paper"
                            >
                              <Check size={11} /> Send
                            </button>
                          </div>
                        </div>
                      ) : (
                        <div className="flex max-w-[85%] items-start gap-1.5">
                          <div className="mt-1.5 flex items-center gap-0.5">
                            <CopyButton
                              text={m.content}
                              label="Copy this message"
                              className="rounded p-1 text-ink-faint touch-visible opacity-0 transition
                                         hover:text-ink focus-visible:opacity-100
                                         group-hover:opacity-100 [&>span]:hidden"
                            />
                            <button
                              type="button"
                              onClick={() => {
                                setEditing(m.id);
                                setEditDraft(m.content);
                              }}
                              aria-label="Edit this message"
                              title="Edit this message"
                              className="rounded p-1 text-ink-faint touch-visible opacity-0 transition
                                         hover:text-ink focus-visible:opacity-100 group-hover:opacity-100"
                            >
                              <Pencil size={12.5} />
                            </button>
                          </div>
                          <div className="min-w-0">
                            <div className="whitespace-pre-wrap break-words rounded-2xl rounded-br-md bg-bubble px-3.5 py-2.5 text-[14.5px] leading-relaxed text-bubble-ink">
                              {m.content}
                            </div>
                            {m.attachments && m.attachments.length > 0 && (
                              <p className="mt-1 text-right text-[11.5px] text-ink-faint">
                                {m.attachments.map((a) => a.name).join(", ")}
                              </p>
                            )}
                          </div>
                        </div>
                      )}
                    </div>
                  ) : (
                    <div key={m.id} className="turn-in group mb-8">
                      <div>
                        {m.content ? (
                          <div className={m.streaming ? "caret" : undefined}>
                            <Answer content={m.content} />
                          </div>
                        ) : m.stage === "writing_file" ? (
                          <p className="flex items-center gap-1.5 text-[14px] text-ink-faint">
                            <Dots /> Writing the file
                          </p>
                        ) : m.stage === "searching" ? (
                          <p className="flex items-center gap-1.5 text-[14px] text-ink-faint">
                            <Dots /> Searching the web
                          </p>
                        ) : m.streaming ? (
                          <p className="flex items-center gap-1.5 text-[14px] text-ink-faint">
                            <Dots /> Thinking
                          </p>
                        ) : null}
                      </div>

                      {m.sources && m.sources.length > 0 && (
                        <Sources sources={m.sources} />
                      )}

                      {/* After the answer, because it is a follow-up to
                          what was said, not a replacement for it. */}
                      {m.ask && !m.streaming && (
                        <AskChips
                          ask={m.ask}
                          onAnswer={(choice) => answerAsk(m.id, choice)}
                        />
                      )}

                      {m.artifacts?.map((a) => (
                        <ArtifactCard
                          key={a.artifact_id}
                          artifact={a}
                          active={openArtifact?.artifact_id === a.artifact_id}
                          onOpen={setOpenArtifact}
                        />
                      ))}

                      {/* A cut answer that looks finished is worse than a
                          short one: the reader takes the last half-sentence
                          for a conclusion. */}
                      {m.stats?.cut_off && !m.streaming && (
                        <p className="reveal-in mt-2 text-[12px] text-signal">
                          This answer reached its length limit and stopped
                          here. Ask for the rest, or for a shorter version.
                        </p>
                      )}

                      {m.artifactsDegraded && (
                        <p className="reveal-in mt-2 text-[12px] text-signal">
                          Files could not be built for this turn. The content
                          is above -- ask again and it will be rebuilt.
                        </p>
                      )}

                      {m.truncated && m.truncated.length > 0 && (
                        <p className="reveal-in mt-2 text-[12px] text-signal">
                          Only part of {m.truncated.join(", ")} fit in this
                          turn's context.
                        </p>
                      )}

                      {m.failure && (
                        <Notice
                          key="notice"
                          failure={m.failure}
                          // No retry on these two. "stopped" was the
                          // user's own doing, and a conversation over the
                          // input budget fails identically every time --
                          // offering a button that cannot work is worse
                          // than offering none.
                          onRetry={
                            m.failure.kind === "stopped" ||
                            m.failure.kind === "context_full"
                              ? undefined
                              : () => retry(m.id)
                          }
                        />
                      )}

                      {!m.streaming && !m.failure && m.content && (
                        <div className="reveal-in mt-2 flex items-center gap-1">
                          <CopyButton
                            text={m.content}
                            label="Copy this answer"
                            className={ACTION}
                          />
                          <button
                            type="button"
                            onClick={() => retry(m.id)}
                            className={ACTION}
                          >
                            <RefreshCw size={12} />
                            Try again
                          </button>
                        </div>
                      )}
                    </div>
                  ),
                )}
              </div>
            </div>
          )}

          {showJump && (
            <button
              type="button"
              onClick={() => scrollToBottom(true)}
              aria-label="Jump to latest"
              className="pop-in sticky bottom-4 left-1/2 flex size-9 -translate-x-1/2 items-center
                         justify-center rounded-full border border-rule bg-paper
                         text-ink shadow-sm transition hover:border-ink/30"
            >
              <ArrowDown size={16} />
            </button>
          )}
        </div>

        <Composer
          editingFile={editable?.name}
          onStopEditingFile={() => setOpenArtifact(null)}
          value={draft}
          onChange={setDraft}
          onSend={send}
          onStop={stop}
          streaming={streaming}
          attachments={attachments}
          onAttach={(a) => setAttachments((prev) => [...prev, a])}
          onRemoveAttachment={(id) =>
            setAttachments((prev) => prev.filter((a) => a.file_id !== id))
          }
        />

        {/* THE COMPOSER NEVER MOVES IN THE DOM. THIS MOVES THE FLOOR.
            On the empty screen the input should sit with the greeting as one
            cluster, the way Gemini's and Claude's do -- but they get there by
            rendering the composer in the middle of the page and relocating it
            to the bottom on the first send, which remounts it and takes the
            keyboard focus out of a box the reader was just typing in.

            A spacer below it does the same job from the other side. Empty, it
            grows and lifts the composer off the bottom edge; on the first
            message it collapses and the composer settles back down. Same
            element throughout: no remount, no lost focus, no reflow of the
            conversation, and because flex-grow is an animatable property the
            whole thing is one 340ms movement rather than a cut.

            GROW 0.6, NOT 1. The hero sits at the BOTTOM of the scroll area
            above, so that half of the split has to carry the greeting and the
            starters as well as its share of the blank paper. An even split
            put ~165px above the greeting against ~315px below the composer --
            still lopsided, just the other way up. 0.6 lands them within about
            20px of each other at the window heights this is read at.

            aria-hidden: it is 300px of nothing, and a screen reader landing
            on an unlabelled region between the composer and the end of the
            document learns only that something is there. */}
        <div
          aria-hidden="true"
          className="shrink-0 transition-[flex-grow] duration-[340ms] ease-[cubic-bezier(0.32,0.72,0,1)]"
          style={{ flexGrow: isEmpty ? 0.6 : 0, flexBasis: 0 }}
        />
      </main>

      {openArtifact && (
        // SIDE-BY-SIDE STARTS AT xl, NOT lg. At lg the arithmetic does not
        // work: a 30rem panel plus the 16rem sidebar left 288px for the
        // conversation itself, so the preview was wider than the thing it
        // belongs to. Measured at 1024: the diagram collapsed to 20%, its
        // zoom control wrapped "20 / %" onto two lines, and the composer's
        // "Editing / Stop editing" row wrapped too. The comment below
        // already said there is no room beside the conversation below the
        // breakpoint -- that was simply true one breakpoint higher as well.
        <div className="hidden w-[28rem] shrink-0 xl:block 2xl:w-[34rem]">
          <ArtifactPanel
            artifact={openArtifact}
            busy={streaming}
            onClose={() => setOpenArtifact(null)}
          />
        </div>
      )}

      {/* Below xl there is no room beside the conversation, so the preview
          takes the screen instead of squeezing it. */}
      {openArtifact && (
        <div
          ref={overlayRef}
          role="dialog"
          aria-modal="true"
          aria-label="File preview"
          className="fixed inset-0 z-40 xl:hidden"
        >
          <ArtifactPanel
            artifact={openArtifact}
            busy={streaming}
            onClose={() => setOpenArtifact(null)}
          />
        </div>
      )}

      <AuthDialog
        open={authOpen}
        onClose={() => setAuthOpen(false)}
        onSignedIn={(u) => {
          setUser(u);
          setQuotaKey((k) => k + 1);
        }}
      />
    </div>
  );
}
