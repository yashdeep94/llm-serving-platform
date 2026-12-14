// The wire contract. `/v1/chat` is the endpoint the TAs load-test, so its
// shape is frozen -- these types mirror the gateway exactly and must not be
// "improved" without changing the gateway first.

export type Role = "user" | "assistant";

export interface Source {
  title: string;
  url: string;
  snippet: string;
}

export interface Attachment {
  file_id: string;
  name: string;
  chars: number;
  context_chars: number;
  truncated: boolean;
}

/** A file the model produced. `kind` says how the panel should draw its
 *  source; the bytes are fetched separately from /v1/artifacts/{id}. */
export interface Artifact {
  artifact_id: string;
  name: string;
  mime: string;
  bytes: number;
  kind: "prose" | "table" | "code" | "image" | "bundle";
}

export interface ArtifactPreview extends Artifact {
  source: string;
}

/** A clarifying question the model asked, rendered as chips plus an
 *  optional free-text field.
 *
 *  An EXPLICIT field on Message rather than structure encoded in `content`.
 *  The gateway bounds every one of these; see AskPayload in main.py. */
export interface Ask {
  question: string;
  options: string[];
  allow_text: boolean;
  /** What the user picked. Set means the chips are spent: they render as a
   *  statement of what was chosen, not as buttons. A clickable chip in
   *  scrollback invites a second click that cannot do anything. */
  answered?: string;
}

export interface Message {
  id: string;
  role: Role;
  content: string;
  /** Web results used for this turn, shown under the answer. */
  sources?: Source[];
  /** What the agent is doing before the first token arrives. */
  stage?: "searching" | "reading" | "writing_file" | null;
  /** Files the user attached to THIS turn, kept so an edit can resend them. */
  attachments?: Attachment[];
  /** Present once the turn finishes. Shown in /ops, not in the product UI. */
  stats?: TurnStats;
  /** Set when a turn ended badly, so the UI can explain rather than vanish. */
  failure?: Failure;
  /** True while tokens are still arriving. */
  streaming?: boolean;
  /** Attachments the gateway trimmed to fit this turn's context window. */
  truncated?: string[];
  /** Files this turn produced. */
  artifacts?: Artifact[];
  /** The build service was unreachable, so the promised files do not exist. */
  artifactsDegraded?: boolean;
  /** A clarifying question this turn ended with, if any. */
  ask?: Ask;
}

export interface TurnStats {
  output_tokens: number;
  thinking_tokens: number;
  ttft_ms: number | null;
  total_ms: number | null;
  tokens_per_second: number | null;
  /** The engine stopped because it ran out of length, not because it was
   *  done. Only /v1/agent reports it; /v1/chat is the frozen contract. */
  cut_off?: boolean;
}

/**
 * Two different 429s, and the difference is the whole project.
 *
 *   at_capacity   the system is full -- admission control shed this request
 *                 rather than queue it behind a timeout. Retrying works.
 *   rate_limited  this client specifically has spent its token budget.
 *
 * Collapsing them into one "too many requests" message would throw away the
 * only distinction the user can act on.
 */
export type FailureKind =
  | "at_capacity"
  | "rate_limited"
  | "max_tokens_too_large"
  | "context_full"
  | "blocked"
  | "upstream"
  | "network"
  | "stopped";

export interface Failure {
  kind: FailureKind;
  retryAfterS?: number;
  inflight?: number;
  detail?: string;
}

export interface Session {
  id: string;
  title: string;
  createdAt: number;
  updatedAt: number;
  messages: Message[];
}

/** Shape of GET /debug/slots, which /ops polls. */
export interface SlotsSnapshot {
  engine: string;
  capacity: number;
  running: number;
  waiting: number;
  idle: number;
  kv_cache_usage: number | null;
  preemptions_total: number | null;
}

/** Shape of GET /debug/config. */
export interface GatewayConfig {
  engine?: string;
  served_model_name?: string;
  max_output_tokens?: number;
  max_inflight?: number;
  queue_depth_max?: number;
  max_num_seqs?: number;
  anon_refill_tps?: number;
  anon_burst_tokens?: number;
  user_refill_tps?: number;
  user_burst_tokens?: number;
  rate_limit_enabled?: boolean;
  admission_enabled?: boolean;
  redis_backed?: boolean;
  redis_degraded?: boolean;
  safety_mode?: string;
  enable_thinking?: boolean;
  inference_read_timeout_s?: number;
}
