import { authHeader } from "./auth";
import type { Artifact, Ask, Failure, Message, Source, TurnStats } from "./types";

/**
 * The streaming client, hand-rolled on fetch + ReadableStream.
 *
 * WHY NOT EventSource
 * -------------------
 * EventSource is GET-only and cannot set request headers. A chat turn is a
 * POST carrying the whole conversation, and will later carry an Authorization
 * header, so EventSource is disqualified on both counts. This is not a
 * preference -- the browser API simply cannot express the request.
 *
 * WHY NOT the Vercel AI SDK / assistant-ui / CopilotKit
 * -----------------------------------------------------
 * Each expects its own stream protocol. Ours is fixed by the graded contract
 * ({"type":"delta"} / {"type":"done"}), so adopting one would mean either
 * changing the endpoint the TAs test -- no -- or writing a transport adapter,
 * which is the hard part we would have written anyway, plus a dependency that
 * can break four days before the presentation.
 *
 * WHY THE ABORT PATH MATTERS MORE THAN IT LOOKS
 * ---------------------------------------------
 * Stop is not a UI affordance that hides text. The AbortController closes the
 * HTTP connection, the gateway's streaming generator unwinds through its
 * `finally`, the admission lease is released and the engine cancels the
 * sequence. A Stop that merely hid the output would leave the GPU generating
 * into a void and hold capacity that nobody is waiting for.
 */

export interface StreamHandlers {
  onDelta: (text: string) => void;
  onDone: (stats: TurnStats) => void;
  onFailure: (failure: Failure) => void;
  /** Agent only: what it is doing before tokens start. */
  onStage?: (stage: "searching" | "reading" | "writing_file" | null) => void;
  /** Agent only: the web results it retrieved. */
  onSources?: (sources: Source[]) => void;
  /** Agent only: attachments the gateway had to cut to fit the context. */
  onTruncated?: (files: string[]) => void;
  /** Files the turn produced, sent just before `done`. */
  onArtifacts?: (artifacts: Artifact[]) => void;
  /** The build service was down. `source` is the answer with its file
   *  fences still in it, because the visible text has had them stripped
   *  and the user would otherwise be left with a promise and nothing else. */
  onArtifactsDegraded?: (source: string) => void;
  /** Agent only: a clarifying question, sent after the artifacts and before
   *  `done`. The turn is OVER when this arrives -- the gateway has released
   *  its slot and is waiting on a human, not on itself. */
  onAsk?: (ask: Ask) => void;
}

export interface SendOptions {
  messages: Pick<Message, "role" | "content">[];
  maxTokens: number;
  signal: AbortSignal;
  /** Pins web search on or off. Left undefined, the gateway decides. */
  webSearch?: boolean;
  fileIds?: string[];
  /** The artifact open in the side panel: this turn revises it. */
  editArtifactId?: string;
}

/** Map a non-200 response body onto the failure the UI can explain. */
async function failureFromResponse(res: Response): Promise<Failure> {
  let body: Record<string, unknown> = {};
  try {
    body = await res.json();
  } catch {
    /* a proxy or load balancer error page, not our JSON */
  }
  const error = typeof body.error === "string" ? body.error : undefined;
  const retryHeader = res.headers.get("retry-after");
  const retryAfterS =
    typeof body.retry_after_s === "number"
      ? body.retry_after_s
      : retryHeader
        ? Number(retryHeader)
        : undefined;

  if (res.status === 429) {
    return {
      kind: error === "rate_limited" ? "rate_limited" : "at_capacity",
      retryAfterS,
      inflight: typeof body.inflight === "number" ? body.inflight : undefined,
    };
  }
  if (res.status === 400 && error === "max_tokens_too_large") {
    return {
      kind: "max_tokens_too_large",
      detail: typeof body.limit === "number" ? String(body.limit) : undefined,
    };
  }
  // 413 means "too big", and the gateway says so twice for two different
  // reasons: InputBudget rejects a conversation past MAX_INPUT_TOKENS, and
  // the bucket rejects a charge larger than the burst can ever hold. Both
  // used to fall through to `upstream` -- "The model didn't respond", with a
  // Retry button that reproduced the identical failure forever. The same
  // mistake this file argues against for the two 429s.
  if (res.status === 413) {
    return {
      kind: "context_full",
      detail: typeof body.limit === "number" ? String(body.limit) : undefined,
    };
  }
  if (res.status === 400 && error === "blocked") {
    return { kind: "blocked", detail: body.reason as string | undefined };
  }
  // 504 here means the load balancer gave up before we did -- the exact
  // outcome admission control exists to replace with a 429.
  return {
    kind: "upstream",
    detail: res.status === 504 ? "timeout" : `HTTP ${res.status}`,
  };
}

export async function sendChat(
  { messages, maxTokens, signal, webSearch, fileIds, editArtifactId }: SendOptions,
  handlers: StreamHandlers,
): Promise<void> {
  // ROUTING RULE. Every product turn goes to /v1/agent, because deciding
  // whether a question needs the web is now part of answering it and that
  // decision lives there. /v1/chat stays exactly as it was -- the frozen
  // contract the graded load test drives -- and /v1/agent is a strict
  // superset of it: same admission control, same bucket, same generate(),
  // plus `status` and `sources` events before the first token.
  //
  // CHANGED from the earlier rule, which sent plain turns to /v1/chat so the
  // measured path was the one users hit. That is the cost, and it is stated
  // rather than hidden: the two paths now differ by a router call on turns
  // the local filter does not drop, so the graded numbers are a floor on
  // what a product turn costs, not a sample of one.
  const endpoint = "/v1/agent";

  let res: Response;
  try {
    res = await fetch(endpoint, {
      method: "POST",
      headers: { "content-type": "application/json", ...authHeader() },
      body: JSON.stringify({
        messages,
        max_tokens: maxTokens,
        stream: true,
        // Omitted, not false: the gateway reads undefined as "you decide".
        ...(webSearch === undefined ? {} : { web_search: webSearch }),
        file_ids: fileIds ?? [],
        edit_artifact_id: editArtifactId ?? "",
      }),
      signal,
    });
  } catch (err) {
    if (signal.aborted) return handlers.onFailure({ kind: "stopped" });
    return handlers.onFailure({ kind: "network", detail: String(err) });
  }

  if (!res.ok || !res.body) {
    return handlers.onFailure(await failureFromResponse(res));
  }

  const reader = res.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  // Every exit from this function must land on exactly one terminal handler.
  // A stream that simply stopped -- an idle timeout at the load balancer, the
  // gateway restarting, an exception inside its generator that emitted no
  // error frame -- used to return normally with neither onDone nor onFailure
  // called, which left the message marked streaming forever: a caret blinking
  // under half an answer, no notice, and no retry button, because the retry
  // affordance is hidden while a message is streaming. That state was then
  // written to storage, so it survived a reload.
  let finished = false;
  const finish = (fn: () => void) => {
    if (finished) return;
    finished = true;
    fn();
  };

  try {
    for (;;) {
      const { done, value } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });

      // SSE frames are separated by a blank line. Anything after the last
      // separator is a partial frame and must stay in the buffer -- a chunk
      // boundary can fall anywhere, including mid-JSON.
      const frames = buffer.split("\n\n");
      buffer = frames.pop() ?? "";

      for (const frame of frames) {
        for (const line of frame.split("\n")) {
          if (!line.startsWith("data: ")) continue;
          const raw = line.slice(6);
          if (raw === "[DONE]") continue;
          let event: Record<string, unknown>;
          try {
            event = JSON.parse(raw);
          } catch {
            continue;
          }
          if (event.type === "delta") {
            handlers.onStage?.(null);
            handlers.onDelta(String(event.text ?? ""));
          } else if (event.type === "status") {
            if (event.stage === "writing_file") {
              handlers.onStage?.("writing_file");
            } else if (event.stage === "truncated") {
              // The gateway cut an attachment to fit alongside the search
              // results. Silently dropping this is how someone asks about
              // page 30 of a document the model never saw.
              handlers.onTruncated?.((event.files ?? []) as string[]);
            } else {
              const stage = event.stage === "searching" ? "searching" : null;
              handlers.onStage?.(stage);
            }
          } else if (event.type === "artifacts") {
            handlers.onArtifacts?.((event.artifacts ?? []) as Artifact[]);
          } else if (event.type === "artifacts_degraded") {
            handlers.onArtifactsDegraded?.(String(event.source ?? ""));
          } else if (event.type === "sources") {
            handlers.onSources?.((event.sources ?? []) as Source[]);
          } else if (event.type === "ask") {
            // Bounded again on arrival. The gateway validates this, but the
            // gateway is not the only thing that can reach this parser, and
            // the content originates with a model repeating text from a web
            // page or an uploaded file.
            const options = Array.isArray(event.options)
              ? (event.options as unknown[]).filter((o) => typeof o === "string").slice(0, 5)
              : [];
            const question = String(event.question ?? "");
            if (question && options.length >= 2) {
              handlers.onAsk?.({
                question,
                options: options as string[],
                allow_text: event.allow_text !== false,
              });
            }
          } else if (event.type === "done") {
            finish(() => handlers.onDone(event as unknown as TurnStats));
          } else if (event.type === "error") {
            // /v1/agent has already returned 200 by the time it decides to
            // shed, because the stream opened before admission was sought.
            // So capacity failures arrive as events here, not status codes,
            // and must map to the same Failure the UI already knows.
            const kind =
              event.error === "blocked"
                ? "blocked"
                : event.error === "at_capacity"
                  ? "at_capacity"
                  : "upstream";
            finish(() =>
              handlers.onFailure({
                kind,
                retryAfterS: event.retry_after_s as number | undefined,
                inflight: event.inflight as number | undefined,
                detail: (event.reason ?? event.detail) as string | undefined,
              }),
            );
          }
        }
      }
    }
  } catch (err) {
    if (signal.aborted) return finish(() => handlers.onFailure({ kind: "stopped" }));
    return finish(() => handlers.onFailure({ kind: "network", detail: String(err) }));
  }

  // Fell out of the loop with the body closed and no terminal frame.
  finish(() =>
    handlers.onFailure({
      kind: "network",
      detail: "The connection closed before the answer finished.",
    }),
  );
}
