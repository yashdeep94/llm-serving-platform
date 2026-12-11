import { useEffect, useState } from "react";
import { Chat } from "./components/Chat";
import { Ops } from "./components/Ops";

/**
 * Two surfaces, one bundle.
 *
 * Routing is twelve lines rather than a router dependency because there are
 * exactly two routes and no nesting, no params and no data loading. The
 * gateway serves index.html for any unmatched path, so a deep link to /ops
 * lands here with the right pathname already set.
 */
export function App() {
  const [path, setPath] = useState(() => window.location.pathname);

  useEffect(() => {
    const onPop = () => setPath(window.location.pathname);
    window.addEventListener("popstate", onPop);
    return () => window.removeEventListener("popstate", onPop);
  }, []);

  return path.startsWith("/ops") ? <Ops /> : <Chat />;
}
