import { useCallback, useEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { Maximize2, Minus, Plus, X } from "lucide-react";

/**
 * Mermaid diagrams, rendered from fenced ```mermaid blocks.
 *
 * WHY THIS IS LAZY
 * ----------------
 * Mermaid is larger than the rest of this application put together. Importing
 * it at the top of the module would put that weight in the entry chunk of a
 * chat app where most conversations never contain a diagram at all, so it is
 * pulled in by dynamic import the first time a diagram actually appears and
 * cached on the module scope afterwards.
 *
 * WHY IT IS DEBOUNCED
 * -------------------
 * The source arrives a token at a time, which means the overwhelming majority
 * of the strings this component sees are half-written diagrams that cannot
 * parse. Rendering on every frame would burn a full mermaid parse per token
 * and flash a parade of syntax errors on the way to a valid diagram. So the
 * source is allowed to settle first, and until something has rendered the
 * block stays readable as code -- which is also the permanent answer when the
 * model emits a diagram that never becomes valid.
 *
 * WHY IT PANS AND ZOOMS
 * ---------------------
 * A diagram is not a picture, it is a drawing with text in it, and text has a
 * size below which it stops being text. Scaling a wide graph down to fit a
 * chat column takes it past that size. So the frame fits the diagram to the
 * width it has and then lets the reader push in and move around -- the two
 * controls every diagram tool offers, for this exact reason.
 */

type MermaidApi = typeof import("mermaid").default;
let mermaidPromise: Promise<MermaidApi> | null = null;

/** Read a design token off the document so diagrams match the app, and keep
 *  matching it in dark mode, instead of arriving in stock mermaid purple. */
function token(name: string, fallback: string): string {
  if (typeof window === "undefined") return fallback;
  const v = getComputedStyle(document.documentElement).getPropertyValue(name);
  return v.trim() || fallback;
}

async function getMermaid(): Promise<MermaidApi> {
  if (!mermaidPromise) {
    mermaidPromise = import("mermaid").then((m) => m.default);
  }
  return mermaidPromise;
}

/** Re-themed on every render pass rather than once at import: the palette
 *  changes with the colour scheme, and mermaid bakes colours into the SVG at
 *  render time, so a diagram drawn before a scheme flip would keep the old
 *  one.
 *
 *  Re-theming is only half of it, though, and for a while it was the only
 *  half present: this runs on a RENDER, and the render used to depend on the
 *  diagram source alone. Flipping the system to dark therefore re-themed
 *  nothing, because nothing re-rendered -- the diagram kept its light fills
 *  and became a white slab in a dark conversation, which is the single
 *  brightest thing the app can put on a screen. `useColorScheme` below is
 *  the missing half: it makes the scheme an input to the render. */
async function configure(api: MermaidApi) {
  // The fallbacks are the LIGHT values, so any path where getComputedStyle
  // comes back empty draws a light diagram into a possibly-dark app -- the
  // exact white-slab failure the comment above describes, reached by a
  // different route. They are kept rather than removed because a diagram
  // with no theme at all is worse than one with the wrong theme, and in
  // practice the tokens are always resolvable by the time this runs: the
  // stylesheet is a static import, and mermaid is loaded lazily on first
  // render, long after. Treat an actually-empty token as a bug, not as a
  // case to design around.
  const ink = token("--color-ink", "#1a2238");
  const paper = token("--color-paper", "#fbfaf7");
  const sunk = token("--color-paper-sunk", "#f2f1ec");
  const rule = token("--color-rule", "#bfbdb5");
  const soft = token("--color-ink-soft", "#5b6478");
  api.initialize({
    startOnLoad: false,
    securityLevel: "strict",
    fontFamily: '"IBM Plex Sans", ui-sans-serif, system-ui, sans-serif',
    // Mermaid defaults to 16px, which is larger than this app's body text and
    // makes a six-node graph taller than the viewport. 13.5 keeps a diagram
    // readable while letting it sit inside a conversation rather than
    // interrupting one.
    fontSize: 13.5,
    flowchart: { useMaxWidth: true, htmlLabels: true, padding: 10 },
    sequence: { useMaxWidth: true },
    theme: "base",
    themeVariables: {
      background: paper,
      primaryColor: sunk,
      primaryBorderColor: rule,
      primaryTextColor: ink,
      secondaryColor: paper,
      secondaryBorderColor: rule,
      secondaryTextColor: ink,
      tertiaryColor: paper,
      tertiaryBorderColor: rule,
      tertiaryTextColor: ink,
      lineColor: soft,
      textColor: ink,
      mainBkg: sunk,
      nodeBorder: rule,
      clusterBkg: paper,
      clusterBorder: rule,
      titleColor: ink,
      edgeLabelBackground: paper,
      actorBkg: sunk,
      actorBorder: rule,
      actorTextColor: ink,
      signalColor: soft,
      signalTextColor: ink,
      labelBoxBkgColor: sunk,
      labelBoxBorderColor: rule,
      labelTextColor: ink,
      noteBkgColor: sunk,
      noteBorderColor: rule,
      noteTextColor: ink,
    },
  });
}

let seq = 0;

/** The current colour scheme, as a value that changes when the system does.
 *
 *  The app has no theme switch of its own -- the palette is defined under
 *  `@media (prefers-color-scheme: dark)` -- so this is the whole story. */
function useColorScheme(): "dark" | "light" {
  const [scheme, setScheme] = useState<"dark" | "light">(() =>
    typeof window !== "undefined" &&
    window.matchMedia?.("(prefers-color-scheme: dark)").matches
      ? "dark"
      : "light",
  );
  useEffect(() => {
    const mq = window.matchMedia?.("(prefers-color-scheme: dark)");
    if (!mq) return;
    const onChange = (e: MediaQueryListEvent) =>
      setScheme(e.matches ? "dark" : "light");
    mq.addEventListener("change", onChange);
    return () => mq.removeEventListener("change", onChange);
  }, []);
  return scheme;
}

const MIN_ZOOM = 0.2;
const MAX_ZOOM = 4;

/** The drawing's own size, in px, read off the viewBox mermaid wrote. */
function naturalSize(svg: string): { w: number; h: number } | null {
  const m = svg.match(/viewBox="([-\d.]+) ([-\d.]+) ([-\d.]+) ([-\d.]+)"/);
  if (!m) return null;
  const w = Number(m[3]);
  const h = Number(m[4]);
  return w > 0 && h > 0 ? { w, h } : null;
}

const clamp = (v: number, lo: number, hi: number) =>
  Math.min(hi, Math.max(lo, v));

interface ViewProps {
  svg: string;
  size: { w: number; h: number } | null;
  /** A taller frame when the diagram has the whole screen to itself. */
  full?: boolean;
}

/**
 * The frame a diagram lives in: fit on arrival, then pan and zoom.
 *
 * The transform goes on a wrapper rather than on the SVG's viewBox because
 * the SVG mermaid returns is a finished document -- rewriting its viewBox on
 * every pointer move would re-lay-out the drawing sixty times a second. A CSS
 * transform is composited instead.
 */
function View({ svg, size, full = false }: ViewProps) {
  const frame = useRef<HTMLDivElement>(null);
  const [zoom, setZoom] = useState(1);
  const [fit, setFit] = useState(1);
  const [frameH, setFrameH] = useState<number | null>(null);
  const [pan, setPan] = useState({ x: 0, y: 0 });
  const drag = useRef<{ x: number; y: number; px: number; py: number } | null>(
    null,
  );
  const [dragging, setDragging] = useState(false);

  // Fit to the frame, but never magnify: a three-node diagram stretched to
  // fill the column looks like a mistake, and it is the large ones that need
  // the help.
  //
  // THE FRAME IS SIZED TO THE DRAWING, not the other way round. It used to be
  // a flat 22rem, and that quietly ruined the common case: a flowchart 750 px
  // wide and 592 px tall fits the chat column at FULL SIZE by width, but a
  // 352 px window forced it to 55% and the node labels dropped to about 7 px.
  // The frame was then mostly empty while the drawing inside it was too small
  // to read, and the control bar said "zoom in to read it" -- the app asking
  // the reader to undo a decision the app had just made for no reason.
  //
  // So the height asked for is whatever the diagram needs once it has been
  // fitted to the width available, and the cap -- which is what the fixed
  // height was really for, keeping a tall diagram from swallowing the answer
  // around it -- stays as a cap rather than standing in as the height.
  const measure = useCallback(() => {
    const el = frame.current;
    if (!el || !size) return;
    const pad = 24;
    let h = el.clientHeight;
    if (!full) {
      const byWidth = Math.min(1, (el.clientWidth - pad) / size.w);
      h = clamp(
        size.h * byWidth + pad,
        176,
        Math.min(window.innerHeight * 0.72, 640),
      );
      setFrameH(h);
    }
    const z = clamp(
      Math.min((el.clientWidth - pad) / size.w, (h - pad) / size.h),
      MIN_ZOOM,
      1,
    );
    setFit(z);
    setZoom(z);
    setPan({ x: 0, y: 0 });
  }, [size, full]);

  useEffect(measure, [measure, svg, full]);

  useEffect(() => {
    const el = frame.current;
    if (!el || typeof ResizeObserver === "undefined") return;
    const ro = new ResizeObserver(() => measure());
    ro.observe(el);
    return () => ro.disconnect();
  }, [measure]);

  // Zoom about a point, so whatever is under the cursor stays under it.
  //
  // Takes a FACTOR, not a target. Taking a target meant reading `zoom` out of
  // the render that drew the button, so five quick clicks all computed from
  // the same starting scale and the diagram advanced one step instead of
  // five. The factor is applied inside the updater, where the current value
  // is the real one.
  const zoomBy = useCallback((factor: number, cx?: number, cy?: number) => {
    setZoom((z) => {
      const nz = clamp(z * factor, MIN_ZOOM, MAX_ZOOM);
      const el = frame.current;
      if (el && cx !== undefined && cy !== undefined) {
        const r = el.getBoundingClientRect();
        const ox = cx - r.left - r.width / 2;
        const oy = cy - r.top - r.height / 2;
        setPan((p) => ({
          x: ox - ((ox - p.x) * nz) / z,
          y: oy - ((oy - p.y) * nz) / z,
        }));
      }
      return nz;
    });
  }, []);

  // ctrl/⌘ + wheel only. Claiming the plain wheel would trap the page scroll
  // the moment the pointer crossed a diagram, which is the behaviour everyone
  // resents in an embedded map.
  useEffect(() => {
    const el = frame.current;
    if (!el) return;
    const onWheel = (e: WheelEvent) => {
      if (!e.ctrlKey && !e.metaKey) return;
      e.preventDefault();
      zoomBy(e.deltaY < 0 ? 1.12 : 1 / 1.12, e.clientX, e.clientY);
    };
    el.addEventListener("wheel", onWheel, { passive: false });
    return () => el.removeEventListener("wheel", onWheel);
  }, [zoomBy]);

  const onPointerDown = (e: React.PointerEvent) => {
    if (e.button !== 0) return;
    drag.current = { x: e.clientX, y: e.clientY, px: pan.x, py: pan.y };
    setDragging(true);
    (e.currentTarget as HTMLElement).setPointerCapture(e.pointerId);
  };
  const onPointerMove = (e: React.PointerEvent) => {
    const d = drag.current;
    if (!d) return;
    setPan({ x: d.px + (e.clientX - d.x), y: d.py + (e.clientY - d.y) });
  };
  const endDrag = () => {
    drag.current = null;
    setDragging(false);
  };

  // Keyboard reaches everything the pointer does: this frame is focusable, so
  // it has to be operable without a mouse.
  const onKeyDown = (e: React.KeyboardEvent) => {
    const step = 40;
    const moves: Record<string, [number, number]> = {
      ArrowLeft: [step, 0],
      ArrowRight: [-step, 0],
      ArrowUp: [0, step],
      ArrowDown: [0, -step],
    };
    if (moves[e.key]) {
      e.preventDefault();
      const [dx, dy] = moves[e.key];
      setPan((p) => ({ x: p.x + dx, y: p.y + dy }));
    } else if (e.key === "+" || e.key === "=") {
      e.preventDefault();
      zoomBy(1.2);
    } else if (e.key === "-") {
      e.preventDefault();
      zoomBy(1 / 1.2);
    } else if (e.key === "0") {
      e.preventDefault();
      measure();
    }
  };

  return (
    <>
      <div
        ref={frame}
        tabIndex={0}
        role="img"
        aria-label="Diagram. Drag to move it, plus and minus to zoom."
        onPointerDown={onPointerDown}
        onPointerMove={onPointerMove}
        onPointerUp={endDrag}
        onPointerCancel={endDrag}
        onKeyDown={onKeyDown}
        className={`diagram-frame${full ? " diagram-frame-full" : ""}`}
        style={{
          cursor: dragging ? "grabbing" : "grab",
          ...(full || frameH === null ? null : { height: `${Math.round(frameH)}px` }),
        }}
      >
        <div
          className="diagram-stage"
          style={{
            transform: `translate(${pan.x}px, ${pan.y}px) scale(${zoom})`,
          }}
          // mermaid is configured with securityLevel "strict", which strips
          // scripts and event handlers from the SVG it returns.
          dangerouslySetInnerHTML={{ __html: svg }}
        />
      </div>
      <div className="diagram-bar">
        <button
          type="button"
          onClick={() => zoomBy(1 / 1.2)}
          aria-label="Zoom out"
        >
          <Minus size={14} />
        </button>
        <button
          type="button"
          onClick={measure}
          title="Reset to fit"
          className="diagram-zoom"
        >
          {Math.round(zoom * 100)}%
        </button>
        <button
          type="button"
          onClick={() => zoomBy(1.2)}
          aria-label="Zoom in"
        >
          <Plus size={14} />
        </button>
        <span className="diagram-hint">
          {fit < 0.95 && zoom <= fit
            ? "Zoom in to read it · drag to move"
            : "Drag to move · ⌘-scroll to zoom"}
        </span>
      </div>
    </>
  );
}

export function Diagram({ code }: { code: string }) {
  const [svg, setSvg] = useState<string>("");
  const [failed, setFailed] = useState(false);
  const [expanded, setExpanded] = useState(false);
  const scheme = useColorScheme();

  useEffect(() => {
    let cancelled = false;
    // Let the source settle before parsing. Mid-stream the code is almost
    // always an incomplete diagram, and each attempt costs a full parse.
    const timer = window.setTimeout(async () => {
      try {
        const api = await getMermaid();
        if (cancelled) return;
        await configure(api);
        // parse() first: it validates without mutating the document, so an
        // unfinished diagram costs nothing and leaves the last good render
        // on screen instead of replacing it with an error card.
        await api.parse(code);
        if (cancelled) return;
        const id = `d${(seq += 1)}`;
        const { svg: out } = await api.render(id, code);
        if (cancelled) return;
        // Drop the fit-to-container sizing mermaid writes in and pin the SVG
        // to its own size instead. This frame does its own fitting, and a
        // `width: 100%` SVG inside a transformed stage sizes itself against
        // the stage -- which makes the scale the buttons report a lie.
        const cleaned = out
          .replace(/style="max-width:[^"]*"/, "")
          .replace(/\swidth="100%"/, "");
        const nat = naturalSize(cleaned);
        setSvg(
          nat
            ? cleaned.replace(
                "<svg ",
                `<svg width="${nat.w}" height="${nat.h}" `,
              )
            : cleaned,
        );
        setFailed(false);
      } catch {
        if (!cancelled) setFailed(true);
      }
    }, 280);

    return () => {
      cancelled = true;
      window.clearTimeout(timer);
    };
    // `scheme` is a real dependency, not a lint appeasement: the colours are
    // baked into the SVG, so a new scheme needs a new SVG.
  }, [code, scheme]);

  useEffect(() => {
    if (!expanded) return;
    const onKey = (e: KeyboardEvent) => e.key === "Escape" && setExpanded(false);
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [expanded]);

  const size = svg ? naturalSize(svg) : null;

  // Nothing has rendered yet -- either still streaming, or the diagram never
  // became valid. Either way the source itself is the honest thing to show.
  if (!svg) {
    return (
      <figure className="diagram diagram-pending">
        <pre>
          <code>{code}</code>
        </pre>
        <figcaption>
          {failed ? "This diagram could not be drawn." : "Drawing diagram…"}
        </figcaption>
      </figure>
    );
  }

  return (
    <>
      <figure className="diagram">
        <button
          type="button"
          className="diagram-expand"
          onClick={() => setExpanded(true)}
          aria-label="Open diagram full screen"
          title="Open full screen"
        >
          <Maximize2 size={14} />
        </button>
        <View svg={svg} size={size} />
        {failed && (
          <figcaption>Showing the last version that could be drawn.</figcaption>
        )}
      </figure>

      {/* Portalled to the body on purpose. The answer turn animates in with
          `animation: settle ... both`, which leaves a transform applied for
          good -- and a transformed ancestor becomes the containing block for
          position: fixed, so an overlay rendered in place was pinned to the
          width of the chat column instead of the window. */}
      {expanded && createPortal(
        <div
          className="diagram-overlay scrim-in"
          role="dialog"
          aria-modal="true"
          aria-label="Diagram"
        >
          <div className="diagram-overlay-panel dialog-in">
            <button
              type="button"
              className="diagram-close"
              onClick={() => setExpanded(false)}
              aria-label="Close diagram"
            >
              <X size={16} />
            </button>
            <View svg={svg} size={size} full />
          </div>
        </div>,
        document.body,
      )}
    </>
  );
}
