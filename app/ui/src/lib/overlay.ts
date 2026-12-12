import { useEffect } from "react";
import type { RefObject } from "react";

/** Elements that can take keyboard focus, in DOM order. */
const FOCUSABLE =
  'a[href], button:not([disabled]), input:not([disabled]), ' +
  'select:not([disabled]), textarea:not([disabled]), ' +
  '[tabindex]:not([tabindex="-1"])';

/**
 * Escape-to-close and a Tab cycle, for anything that covers the page.
 *
 * WHY THIS IS SHARED RATHER THAN WRITTEN PER OVERLAY. The app had three
 * surfaces that cover the conversation -- the sign-in dialog, the mobile
 * conversations drawer, and the full-screen artifact preview -- and only
 * the dialog implemented either behaviour. Tab walked straight out of the
 * other two and into the chat behind them, so a keyboard user kept typing
 * into a composer they could not see, and Escape did nothing.
 *
 * `aria-modal` is an assertion, not an implementation: it tells a screen
 * reader the rest of the page is inert without making it so. The Tab cycle
 * below is what actually makes it true.
 *
 * Focus is NOT moved into the overlay on open, deliberately. Two of these
 * three are opened by a pointer, and stealing focus would scroll a phone's
 * on-screen keyboard open for the drawer. The cycle starts from wherever
 * the first Tab lands, which is the first element of the overlay because
 * the activeElement is outside it -- see the `!contains` test.
 */
export function useOverlayKeys(
  open: boolean,
  panel: RefObject<HTMLElement | null>,
  onClose: () => void,
) {
  useEffect(() => {
    if (!open) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        onClose();
        return;
      }
      if (e.key !== "Tab" || !panel.current) return;
      const focusable = panel.current.querySelectorAll<HTMLElement>(FOCUSABLE);
      if (!focusable.length) return;
      const first = focusable[0];
      const last = focusable[focusable.length - 1];
      const activeEl = document.activeElement;
      const outside = !panel.current.contains(activeEl);
      if (e.shiftKey && (activeEl === first || outside)) {
        e.preventDefault();
        last.focus();
      } else if (!e.shiftKey && (activeEl === last || outside)) {
        e.preventDefault();
        first.focus();
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [open, onClose, panel]);
}
