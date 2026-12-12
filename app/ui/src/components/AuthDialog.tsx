import { useEffect, useRef, useState } from "react";
import { X } from "lucide-react";
import { signIn, signUp, type User } from "../lib/auth";
import { useOverlayKeys } from "../lib/overlay";
import { capabilities, type Limits } from "../lib/capabilities";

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
  const [name, setName] = useState("");
  const [limits, setLimits] = useState<Limits | null>(null);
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

  // Escape plus the Tab cycle. This logic used to live here and only here,
  // which is why the conversations drawer and the artifact overlay went
  // without it; it now lives in lib/overlay.ts and all three share it.
  // aria-modal is an assertion, not an implementation -- the cycle is what
  // makes it true.
  useOverlayKeys(open, panel, onClose);

  // Asked when the dialog opens rather than on mount: this is the only place
  // the numbers are shown, and a closed dialog should not be making requests.
  useEffect(() => {
    if (!open) return;
    let cancelled = false;
    capabilities().then((c) => {
      if (cancelled) return;
      setLimits(c.limits);
    });
    return () => {
      cancelled = true;
    };
  }, [open]);

  if (!open) return null;

  const submit = async (e: React.FormEvent) => {
    e.preventDefault();
    setBusy(true);
    setError(null);
    const result =
      mode === "in"
        ? await signIn(email, password)
        : await signUp(email, password, name);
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
        className="scrim-in absolute inset-0 bg-scrim/35"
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
            ? "Sign in for a larger token budget."
            : "Accounts get a larger token budget. You can keep using it without one."}
        </p>

        <form onSubmit={submit} className="mt-5 space-y-3">
          {/* Optional, and said so on the label rather than discovered by
              submitting. It is only a display name -- the greeting and the
              sidebar -- so refusing an account over it would be absurd. */}
          {mode === "up" && (
            <label className="block">
              <span className="text-[12.5px] text-ink-soft">
                Name <span className="text-ink-faint">(optional)</span>
              </span>
              <input
                type="text"
                autoComplete="given-name"
                maxLength={64}
                value={name}
                onChange={(e) => setName(e.target.value)}
                placeholder="What should we call you?"
                className="mt-1 w-full rounded-lg border border-rule bg-paper-sunk/50
                           px-3 py-2 text-[14px] text-ink placeholder:text-ink-faint
                           focus:border-ink/35 focus:outline-none"
              />
            </label>
          )}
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

        {/* WHAT AN ACCOUNT IS WORTH, IN NUMBERS. "A larger token budget" is a
            sales line; a reader cannot check it and cannot tell whether it
            means twice or a tenth more. These are the published limits of
            both tiers, so the difference is visible and verifiable against
            the meter in the sidebar afterwards. Rendered only when the server
            reports them -- a deployment with rate limiting off has no honest
            version of this panel, and inventing one would be worse than
            leaving it out. */}
        {limits?.enabled && (
          <dl className="mt-4 rounded-lg border border-rule bg-paper-sunk/40 px-3.5 py-3">
            <div className="flex items-baseline justify-between gap-3">
              <dt className="text-[12.5px] text-ink-soft">Without an account</dt>
              <dd className="tabular text-[12.5px] text-ink-soft">
                {limits.anon_burst_tokens.toLocaleString()} tokens
              </dd>
            </div>
            <div className="mt-1.5 flex items-baseline justify-between gap-3">
              <dt className="text-[12.5px] font-medium text-ink">With one</dt>
              <dd className="tabular text-[12.5px] font-medium text-ink">
                {limits.user_burst_tokens.toLocaleString()} tokens
              </dd>
            </div>
            <p className="mt-2 text-[11.5px] leading-relaxed text-ink-faint">
              The budget refills continuously, at{" "}
              {limits.user_refill_tps.toLocaleString()} tokens a second once
              signed in against {limits.anon_refill_tps.toLocaleString()}{" "}
              without. Signing in also keeps your chats on the account instead
              of only on this device.
            </p>
          </dl>
        )}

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
