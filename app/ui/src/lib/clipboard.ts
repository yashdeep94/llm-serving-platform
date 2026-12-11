/**
 * Copy to clipboard, with a fallback that is not optional.
 *
 * navigator.clipboard is undefined outside a secure context, so on plain HTTP
 * -- which is exactly what an ALB serves before a certificate is attached --
 * the modern API simply is not there. Reaching for it unguarded is how a copy
 * button works on localhost and silently does nothing in the demo.
 */
export async function copyText(text: string): Promise<boolean> {
  try {
    if (globalThis.isSecureContext && navigator.clipboard) {
      await navigator.clipboard.writeText(text);
      return true;
    }
  } catch {
    /* fall through */
  }
  try {
    const area = document.createElement("textarea");
    area.value = text;
    area.setAttribute("readonly", "");
    area.style.position = "fixed";
    area.style.opacity = "0";
    document.body.appendChild(area);
    area.select();
    const ok = document.execCommand("copy");
    document.body.removeChild(area);
    return ok;
  } catch {
    return false;
  }
}
