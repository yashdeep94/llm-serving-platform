/**
 * May THIS user see the operations console?
 *
 * The panel reports sequence occupancy, queue depth, KV cache pressure and
 * how many requests have been shed. That is operator information: it tells
 * anyone who looks exactly how close the service is to its ceiling and how
 * hard it would be to push it over. It does not belong in the header of a
 * chat app alongside the message box, and it does not belong to whoever
 * happens to open the page.
 *
 * So the question is about the caller, not the build. /v1/capabilities
 * answers it with the same rule the /debug routes enforce, which is why the
 * client asks instead of deciding for itself -- the link and the data behind
 * it can never disagree. Asking there rather than probing /debug also keeps
 * a 404 out of the console on every page load of a deployment that simply
 * has operations switched off.
 *
 * The answer is cached, because it is asked on every render of the header --
 * but it is cached per ANSWER, not for the life of the page: signing in or
 * out changes who is asking, so `refreshOps()` drops it and the next render
 * asks again.
 */
import { authHeader } from "./auth";

let probe: Promise<boolean> | null = null;

export function opsAvailable(): Promise<boolean> {
  if (!probe) {
    probe = fetch("/v1/capabilities", { headers: authHeader() })
      .then((r) => (r.ok ? r.json() : null))
      .then((c) => !!c?.ops)
      .catch(() => false);
  }
  return probe;
}

/** Call after any change of identity. The next ask re-reads the answer. */
export function refreshOps(): void {
  probe = null;
}
