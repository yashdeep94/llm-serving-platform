/**
 * Client-side session handling.
 *
 * The token lives in localStorage. That is a real trade and worth stating: it
 * survives a reload (which a user expects) but is readable by any script on
 * the origin, so an XSS becomes a token theft. The alternative -- an
 * HttpOnly cookie -- is immune to that but needs CSRF protection and a
 * same-site story, and the SPA is served from the same origin as the API, so
 * cookies would be sent on every request including the streamed ones.
 *
 * For this build localStorage is the right call. The production hardening note
 * is that Cognito's hosted flows with refresh-token rotation replace this
 * wholesale, which is why none of the app reads the token directly -- it all
 * goes through `authHeader()`.
 */

export interface User {
  sub: string;
  email: string;
  source: string;
  /** Optional display name. Never an identity -- billing and the ops
   *  allow-list key off `sub` and the verified email. See auth.Identity. */
  name?: string;
}

export interface AuthState {
  mode: string;
  enabled: boolean;
  authenticated: boolean;
  user: User | null;
}

const TOKEN_KEY = "capstone.token.v1";

export function getToken(): string | null {
  try {
    return localStorage.getItem(TOKEN_KEY);
  } catch {
    return null;
  }
}

export function setToken(token: string | null): void {
  try {
    if (token) localStorage.setItem(TOKEN_KEY, token);
    else localStorage.removeItem(TOKEN_KEY);
  } catch {
    /* private browsing */
  }
}

/** The single place a token becomes a header. */
export function authHeader(): Record<string, string> {
  const token = getToken();
  return token ? { authorization: `Bearer ${token}` } : {};
}

export async function fetchAuthState(): Promise<AuthState> {
  const res = await fetch("/v1/auth/me", { headers: authHeader() });
  if (!res.ok) {
    return { mode: "off", enabled: false, authenticated: false, user: null };
  }
  return res.json();
}

export interface AuthResult {
  ok: boolean;
  error?: string;
  user?: User;
}

async function submit(
  path: string,
  email: string,
  password: string,
  name?: string,
): Promise<AuthResult> {
  let res: Response;
  try {
    res = await fetch(path, {
      method: "POST",
      headers: { "content-type": "application/json" },
      // `name` is omitted rather than sent empty on the login path: the
      // server ignores it there, and a field that only means something on
      // one of two endpoints should not appear on both.
      body: JSON.stringify(name === undefined ? { email, password } : { email, password, name }),
    });
  } catch {
    return { ok: false, error: "Could not reach the server. Check your connection." };
  }
  let body: Record<string, unknown> = {};
  try {
    body = await res.json();
  } catch {
    /* fall through to the generic message below */
  }
  if (!res.ok) {
    return {
      ok: false,
      error: (body.reason as string) || "That didn't work. Try again.",
    };
  }
  setToken(body.token as string);
  return { ok: true, user: body.user as User };
}

export const signUp = (email: string, password: string, name = "") =>
  submit("/v1/auth/signup", email, password, name);

export const signIn = (email: string, password: string) =>
  submit("/v1/auth/login", email, password);

export function signOut(): void {
  setToken(null);
}
