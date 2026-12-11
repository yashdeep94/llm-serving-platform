import { useEffect, useRef, useState } from "react";
import { X } from "lucide-react";
import { signIn, signUp, type User } from "../lib/auth";

/**
 * Sign in / create account.
 *
 * One dialog with a mode toggle rather than two routes: the fields are
 * identical, and sending someone to a different page to correct "I meant to
 * sign up" is friction for nothing.
 *
 * Nothing here gates the app. Closing it returns you to a working, anonymous
 * assistant -- signing in raises your token budget, it does not unlock the
 * product. The copy says that plainly, because an account prompt that looks
 * mandatory when it is not costs more users than it gains.
 */
export function AuthDialog({
  open,
  onClose,
  onSignedIn,
}: {
  open: boolean;
  onClose: () => void;
  onSignedIn: (user: User) => void;
}) {
  const [mode, setMode] = useState<"in" | "up">("in");
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const firstField = useRef<HTMLInputElement>(null);
  const panel = useRef<HTMLDivElement>(null);
  const returnFocus = useRef<HTMLElement | null>(null);

  useEffect(() => {
    if (open) {
      setError(null);
      // Remember what opened this, so closing puts the reader back where they
      // were instead of dropping them at the top of the document.
      returnFocus.current = document.activeElement as HTMLElement | null;
      setTimeout(() => firstField.current?.focus(), 30);
    } else {
      returnFocus.current?.focus?.();
      returnFocus.current = null;
    }
  }, [open]);

  useEffect(() => {
    if (open) setError(null);
  }, [mode, open]);

  useEffect(() => {
    if (!open) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        onClose();
        return;
      }
      // aria-modal is an assertion, not an implementation. Without this, Tab
      // walked straight out of the dialog and into the composer behind the
      // overlay -- the reader kept typing, and the keystrokes went into the
      // chat draft they could not see.
      if (e.key !== "Tab" || !panel.current) return;
      const focusable = panel.current.querySelectorAll<HTMLElement>(
        'a[href], button:not([disabled]), input:not([disabled]), [tabindex]:not([tabindex="-1"])',
      );
      if (!focusable.length) return;
      const first = focusable[0];
      const last = focusable[focusable.length - 1];
      const activeEl = document.activeElement;
      if (e.shiftKey && (activeEl === first || !panel.current.contains(activeEl))) {
        e.preventDefault();
        last.focus();
      } else if (!e.shiftKey && activeEl === last) {
        e.preventDefault();
        first.focus();
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [open, onClose]);

  if (!open) return null;

  const submit = async (e: React.FormEvent) => {
    e.preventDefault();
    setBusy(true);
    setError(null);
    const fn = mode === "in" ? signIn : signUp;
    const result = await fn(email, password);
    setBusy(false);
    if (!result.ok) {
      setError(result.error ?? "That didn't work.");
      return;
    }
    if (result.user) onSignedIn(result.user);
    setEmail("");
    setPassword("");
    onClose();
  };

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center p-4">
      {/* The scrim is a click target, not a control: it duplicated the real
          Close button in the tab order and in the accessibility tree, so
          keyboard and screen-reader users met two of them. The dialog already
          has a Close button and Escape. */}
      <div
        aria-hidden="true"
        className="scrim-in absolute inset-0 bg-ink/35"
        onClick={onClose}
      />
      <div
        ref={panel}
        role="dialog"
        aria-modal="true"
        aria-labelledby="auth-heading"
        className="dialog-in relative w-full max-w-sm rounded-xl border border-rule bg-paper p-6 shadow-lg"
      >
        <button
          type="button"
          onClick={onClose}
          aria-label="Close"
          className="absolute right-3 top-3 rounded p-1 text-ink-faint hover:text-ink"
        >
          <X size={16} />
        </button>

        <h2 id="auth-heading" className="font-serif text-[1.5rem] leading-tight">
          {mode === "in" ? "Welcome back" : "Create an account"}
        </h2>
        <p className="mt-1.5 text-[13px] leading-relaxed text-ink-soft">
          {mode === "in"
            ? "Sign in for a larger token budget and chats that follow your account."
            : "Accounts get a larger token budget. You can keep using it without one."}
        </p>

        <form onSubmit={submit} className="mt-5 space-y-3">
          <label className="block">
            <span className="text-[12.5px] text-ink-soft">Email</span>
            <input
              ref={firstField}
              type="email"
              required
              autoComplete="email"
              value={email}
              onChange={(e) => setEmail(e.target.value)}
              className="mt-1 w-full rounded-lg border border-rule bg-paper-sunk/50
                         px-3 py-2 text-[14px] text-ink focus:border-ink/35 focus:outline-none"
            />
          </label>
          <label className="block">
            <span className="text-[12.5px] text-ink-soft">Password</span>
            <input
              type="password"
              required
              minLength={8}
              autoComplete={mode === "in" ? "current-password" : "new-password"}
              value={password}
              onChange={(e) => setPassword(e.target.value)}
              className="mt-1 w-full rounded-lg border border-rule bg-paper-sunk/50
                         px-3 py-2 text-[14px] text-ink focus:border-ink/35 focus:outline-none"
            />
            {mode === "up" && (
              <span className="mt-1 block text-[11.5px] text-ink-faint">
                At least 8 characters.
              </span>
            )}
          </label>

          {error && (
            <p
              role="alert"
              className="rounded-md border border-alarm/35 bg-alarm-dim/50 px-3 py-2 text-[13px] text-ink"
            >
              {error}
            </p>
          )}

          <button
            type="submit"
            disabled={busy}
            className="w-full rounded-lg bg-ink py-2.5 text-[14px] font-medium text-paper
                       transition disabled:opacity-50"
          >
            {busy
              ? mode === "in"
                ? "Signing in…"
                : "Creating account…"
              : mode === "in"
                ? "Sign in"
                : "Create account"}
          </button>
        </form>

        <p className="mt-4 text-center text-[13px] text-ink-soft">
          {mode === "in" ? "No account yet?" : "Already have one?"}{" "}
          <button
            type="button"
            onClick={() => setMode(mode === "in" ? "up" : "in")}
            className="font-medium text-ink underline underline-offset-2"
          >
            {mode === "in" ? "Create one" : "Sign in"}
          </button>
        </p>
      </div>
    </div>
  );
}
