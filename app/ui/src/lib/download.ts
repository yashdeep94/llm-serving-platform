import { authHeader } from "./auth";

/**
 * Download an artifact through fetch, not through a link.
 *
 * WHY THIS FILE EXISTS. Both download buttons used to be plain
 * `<a href="/v1/artifacts/{id}" download>`. A link navigation carries no
 * Authorization header, so the gateway fell back to identifying the caller by
 * source IP -- while the artifact had been stored under the signed-in user's
 * `sub`. Key miss, 404, deliberately indistinguishable from "not yours".
 *
 * That was invisible only because AUTH_MODE defaults to "off", where everyone
 * is IP-keyed and the link happens to work. Turn auth on -- which the whole
 * sign-in flow implies -- and every download breaks for every signed-in user.
 * Worse, because it was a link rather than a fetch, nothing surfaced an
 * error: the browser navigated to a JSON 404 or did nothing at all.
 *
 * The list and the preview were already sending the header. These two were
 * the only places that weren't.
 */
export async function downloadArtifact(id: string, name: string): Promise<void> {
  const res = await fetch(`/v1/artifacts/${id}`, { headers: authHeader() });
  if (!res.ok) throw new Error(`download failed: ${res.status}`);
  const blob = await res.blob();

  // createObjectURL rather than a data: URL -- a 2 MB document base64-encodes
  // to ~2.7 MB of string, and some browsers cap data: URL length.
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = name;
  document.body.appendChild(a);
  a.click();
  a.remove();
  // Revoking immediately can cancel the download in some browsers; one turn
  // of the event loop is enough for the click to have been consumed.
  setTimeout(() => URL.revokeObjectURL(url), 0);
}
