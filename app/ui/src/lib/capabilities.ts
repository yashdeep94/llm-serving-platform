/**
 * What this deployment offers, asked once and shared.
 *
 * This started as `ops.ts`, answering a single question: may THIS user see
 * the operations console? The panel reports sequence occupancy, queue depth,
 * KV cache pressure and shed counts. That is operator information -- it says
 * exactly how close the service is to its ceiling -- so it does not belong
 * to whoever happens to open the page.
 *
 * The question is about the CALLER, not the build, which is why the client
 * asks rather than deciding for itself: /v1/capabilities answers with the
 * same rule the /debug routes enforce, so the link and the data behind it
 * can never disagree. Asking there instead of probing /debug also keeps a
 * 404 off every page load of a deployment that simply has operations off.
 *
 * It now carries two more things the UI was otherwise guessing at:
 *
 *   model   The name to show a person. The welcome screen hardcoded
 *           "Qwen3-14B", so swapping the model left the interface
 *           confidently naming the old one.
 *   limits  The published token budgets for both tiers, so the sign-up
 *           dialog can state what an account is worth in numbers rather
 *           than adjectives.
 *
 * Cached per ANSWER, not for the life of the page: signing in or out changes
 * who is asking, so refreshCapabilities() drops it and the next ask re-reads.
 */
import { authHeader } from "./auth";

export interface Limits {
  anon_burst_tokens: number;
  anon_refill_tps: number;
  user_burst_tokens: number;
  user_refill_tps: number;
  enabled: boolean;
}

export interface Capabilities {
  ops: boolean;
  auth: boolean;
  web_search: boolean;
  chat_sync: boolean;
  model: string;
  limits: Limits | null;
}

/** What to assume when the server cannot be reached: the cautious answer to
 *  every question. No console, no promises about sync, and no model name --
 *  the UI shows nothing rather than a guess. */
const UNKNOWN: Capabilities = {
  ops: false,
  auth: false,
  web_search: false,
  chat_sync: false,
  model: "",
  limits: null,
};

let probe: Promise<Capabilities> | null = null;

export function capabilities(): Promise<Capabilities> {
  if (!probe) {
    probe = fetch("/v1/capabilities", { headers: authHeader() })
      .then((r) => (r.ok ? r.json() : null))
      .then((c): Capabilities => (c ? { ...UNKNOWN, ...c } : UNKNOWN))
      .catch(() => UNKNOWN);
  }
  return probe;
}

/** Kept as its own call because the header asks on every render. */
export function opsAvailable(): Promise<boolean> {
  return capabilities().then((c) => c.ops);
}

/** Call after any change of identity. The next ask re-reads the answer. */
export function refreshCapabilities(): void {
  probe = null;
}
