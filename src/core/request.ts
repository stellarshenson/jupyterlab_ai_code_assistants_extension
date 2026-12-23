import { URLExt } from '@jupyterlab/coreutils';

import { ServerConnection } from '@jupyterlab/services';

import { UUID } from '@lumino/coreutils';

import { LOG_PREFIX } from './registry';

/** The server extension's API namespace. Every route lives under it. */
export const API_NAMESPACE = 'jupyterlab-ai-code-assistants-extension';

/** This window's name, sent with every request in {@link WINDOW_HEADER}. The
 * server names it in the push a change causes, and this window skips that
 * push: its panel re-reads after every write it makes (DEF-PANE-370-OWN-PUSH). */
export const WINDOW_ID = UUID.uuid4();
export const WINDOW_HEADER = 'X-AI-Assistants-Window';

/**
 * DEF-72: how long a single server call may run before the client gives up.
 *
 * The number is not free to pick. The provider module that defines
 * `_CLI_TIMEOUT_S = 30` caps ONE archive or delete CLI invocation at it, so a
 * disposal or fork of that provider can legitimately hold the server for
 * thirty seconds. A client ceiling at or below that would cut that provider
 * silently on exactly the slow path the server number was tuned for, so this
 * sits a full CLI timeout above it. Do not tune it down to the fast path.
 *
 * It bounds SINGLE-shot routes. Two server paths scale with N and can exceed
 * it honestly: a project DELETE runs one CLI invocation per conversation
 * (that provider's `_dispose`, ~0.7s each measured, 30s each worst case), and
 * a sessions listing runs one `git` per project root capped at
 * `GIT_BRANCH_TIMEOUT_S = 2`. The `signal` hatch waives the ceiling for such a
 * caller, but no caller in `src/` passes one today - only `request.spec.ts`
 * exercises it. Measured, a project DELETE has to hold 86 conversations in one
 * project to breach at ~0.7s per CLI invocation, or 858 at ~70ms, and a
 * breach costs a spurious toast rather than data: the server thread runs to
 * completion and the retry is idempotent.
 */
export const REQUEST_TIMEOUT_MS = 60_000;

/**
 * DEF-72: the client gave up on a request before the server answered.
 *
 * A distinct type on purpose. `ServerConnection.NetworkError` means no answer
 * from this extension's server arrived; this means it is reachable and slow,
 * and a caller that cannot tell the two apart cannot report either honestly -
 * `isResponseStatus` below exists for the same reason. An abort raised by a
 * CALLER's own signal is deliberately not this: it is a `NetworkError`, and
 * the caller reads its own `signal.aborted`, since only the caller knows what
 * its cancellation meant.
 */
export class RequestTimeoutError extends Error {
  constructor(
    readonly endPoint: string,
    readonly timeoutMs: number
  ) {
    super(
      `Request to ${endPoint} timed out after ${timeoutMs / 60_000} ${
        timeoutMs === 60_000 ? 'minute' : 'minutes'
      }`
    );
    this.name = 'RequestTimeoutError';
  }
}

/** True when the error is this client's own timeout rather than a dead server
 * or a refused response. Mirrors `isResponseStatus` so a caller branches on a
 * predicate rather than on an imported class. */
export function isRequestTimeout(err: unknown): boolean {
  return err instanceof RequestTimeoutError;
}

/** True when no answer from this extension's server arrived - the request
 * failed, or a proxy or sign-in page answered in its place. */
export function isNetworkError(err: unknown): boolean {
  return err instanceof ServerConnection.NetworkError;
}

export const NO_CONNECTION = 'No connection to the server';

/** The one error for "no answer from this extension's server". The panels
 * print its message, so the cause - a response or a failure - goes to the
 * console only. */
function noConnection(cause: unknown): Error {
  console.debug(`${LOG_PREFIX} No connection to the server.`, cause);
  return new ServerConnection.NetworkError(new TypeError(NO_CONNECTION));
}

/** A proxy's or a hub's status. JupyterHub answers 424 for a stopped lab
 * server; this server never sends 424. */
function isGatewayStatus(status: number): boolean {
  return status >= 502 || status === 424;
}

/** The text a panel prints for a failed request (ACC-PANE-276-LAB-CONN). No
 * answer, the hub's 424, a gateway status whose body named no reason -
 * JupyterLab's default `Invalid response` message - and a page in place of an
 * answer are no connection. A page is a JSON parse error, which JupyterLab's
 * services raise for a 200 answer that is not JSON and which keeps no
 * response, or a message holding a page's `<!doctype` or `<html` tag, as a
 * sibling extension builds from a body that is not JSON. A refusal below 502 carrying
 * its own message or code keeps it, from any server extension; `requestAPI`
 * never throws that default message, a parse error or such a tag. The
 * basic-terminal sibling names an `undefined` terminal when a 200 page
 * answered its launch request and its listing answered (DEF-PANE-420-POST-PAGE).
 * A gateway status keeps only an error code or a JSON answer's reason: the
 * sibling puts a body that is not JSON, such as Cloudflare's plain
 * `error code: 1033`, into its message (DEF-PANE-421-PLAIN-TEXT). */
export function errorMessage(err: unknown): string {
  if (
    isNetworkError(err) ||
    err instanceof SyntaxError ||
    (err instanceof Error &&
      /<(!doctype|html)\b|terminal "undefined" exited/i.test(err.message)) ||
    (err instanceof ServerConnection.ResponseError &&
      isGatewayStatus(err.response.status) &&
      (err.response.status === 424 ||
        err.message ===
          `Invalid response: ${err.response.status} ${err.response.statusText}` ||
        !(
          /^[a-z][a-z0-9_]*$/.test(err.message) ||
          /json/i.test(err.response.headers.get('content-type') ?? '')
        )))
  ) {
    return NO_CONNECTION;
  }
  return err instanceof Error ? err.message : String(err);
}

/**
 * Call the server extension.
 *
 * Bounded by {@link REQUEST_TIMEOUT_MS} unless `init.signal` is set, in which
 * case the caller owns cancellation entirely.
 *
 * @param endPoint API REST end point for the extension, relative to the
 *   extension namespace
 * @param serverSettings The server settings to use for the request
 * @param init Initial values for the request
 * @returns The response body interpreted as JSON
 * @throws RequestTimeoutError when the deadline passes before the server
 *   answers
 * @throws ServerConnection.NetworkError when no answer from this extension's
 *   server arrives
 * @throws ServerConnection.ResponseError when the server refuses
 */
export async function requestAPI<T>(
  endPoint: string,
  serverSettings: ServerConnection.ISettings,
  init: RequestInit = {}
): Promise<T> {
  const requestUrl = URLExt.join(
    serverSettings.baseUrl,
    API_NAMESPACE,
    endPoint
  );
  // shortcut: a `Headers` instance in `init.headers` would be dropped here; no
  // caller passes one.
  init = {
    ...init,
    headers: {
      ...(init.headers as Record<string, string>),
      [WINDOW_HEADER]: WINDOW_ID
    }
  };

  // DEF-72: `ServerConnection.makeRequest` sets no deadline of its own, so
  // without this a wedged server holds the call for as long as the browser
  // will hold the socket. Hand-rolled rather than `AbortSignal.timeout`, which
  // the jsdom the Jest tier runs on does not define (measured: undefined,
  // while `AbortController` is present).
  const controller = init.signal ? undefined : new AbortController();
  let timer: ReturnType<typeof setTimeout> | undefined;
  let timedOut = false;
  if (controller) {
    init = { ...init, signal: controller.signal };
    timer = setTimeout(() => {
      timedOut = true;
      controller.abort();
    }, REQUEST_TIMEOUT_MS);
  }

  let response: Response;
  let data: any;
  try {
    response = await ServerConnection.makeRequest(
      requestUrl,
      init,
      serverSettings
    );
    data = await response.text();
  } catch (error) {
    // An abort or a lost connection surfaces from whichever await was still
    // pending - the fetch, or the body read once the headers had already
    // arrived. Both are the same event to the caller, so both answer with the
    // same error.
    if (timedOut) {
      throw new RequestTimeoutError(endPoint, REQUEST_TIMEOUT_MS);
    }
    throw noConnection(error);
  } finally {
    // Both paths, so a fast response leaves no timer pending.
    clearTimeout(timer);
  }

  if (data.length > 0) {
    try {
      data = JSON.parse(data);
    } catch {
      if (response.ok) {
        // DEF-118: every handler in `core/routes.py` finishes `json.dumps`, so
        // a 200 this helper cannot parse did not come from this server - it is
        // an SSO or proxy interstitial served in its place. Returning the raw
        // string let every caller read `undefined` off it: `probeStatus` wrote
        // a roster with no `providers` and `reconcile` undocked all four
        // panels, `_fetch` rendered an empty session list, and
        // `ColourStore.load` replaced the cache with an empty map. Refusing it
        // makes the probe FAIL, and a failed probe writes nothing (DEF-132),
        // so the last known roster stands.
        throw noConnection(response);
      }
      // Not ok: one of the errors below reports it, so a proxy's error page
      // here is noise (DEF-116).
      console.debug(`${LOG_PREFIX} Not a JSON response body.`, response);
    }
  }

  if (!response.ok) {
    // A gateway status is a proxy's or a hub's answer, unless it carries the
    // `error` code of this extension's own 502 and 503 refusals.
    if (isGatewayStatus(response.status) && !data?.error) {
      throw noConnection(response);
    }
    // `message`, then `error`, then the status. The server authors two
    // refusal shapes. Every refusal in `core/routes.py` but two is
    // `{"error": "<code>"}` - the `bad_request` helper plus its inline writes
    // - and a code is a handle, not copy: the panel holds the words for the
    // codes it knows (`cli_not_found`, `rename_failed`) and its own copy
    // around the rest. The two holdouts carry words: the move's 409
    // (`MoveRefused`) and the launch preflight's 409 (`LaunchRefused`, the
    // DeepSeek harness with no `tui` profile) answer
    // `{"message": <the refusal in words for the user>}` with no code, and the
    // panel prints the launch refusal verbatim because it is already the
    // sentence. Hence `message` outranks `error`; jupyter_server's own
    // error bodies carry `message` too and need the same read.
    // Never the body itself: a proxy's error page filled the panel
    // (DEF-PANE-406-ERROR-PAGE).
    throw new ServerConnection.ResponseError(
      response,
      data?.message ?? data?.error ?? `HTTP ${response.status}`
    );
  }

  return data;
}

/** Build a provider-scoped path: `providers/<id>/<path>`. The id is encoded so
 * a malformed registration can never escape the namespace. */
export function providerPath(providerId: string, path: string): string {
  return `providers/${encodeURIComponent(providerId)}/${path}`;
}

/** Call a provider-scoped route. Every session, launch, colour and disposal
 * call goes through here, which is what keeps one provider's traffic out of
 * another's namespace. */
export async function requestProvider<T>(
  providerId: string,
  path: string,
  serverSettings: ServerConnection.ISettings,
  init: RequestInit = {}
): Promise<T> {
  return requestAPI<T>(providerPath(providerId, path), serverSettings, init);
}

/** Append a query string to a route path, skipping empty values. */
export function withQuery(
  path: string,
  params: Record<string, string | undefined>
): string {
  const parts: string[] = [];
  for (const [key, value] of Object.entries(params)) {
    if (value === undefined || value === '') {
      continue;
    }
    parts.push(`${encodeURIComponent(key)}=${encodeURIComponent(value)}`);
  }
  return parts.length ? `${path}?${parts.join('&')}` : path;
}

/** True when the error is a server response carrying this status code - used
 * to tell "the conversation is gone" apart from "the server is unreachable". */
export function isResponseStatus(err: unknown, status: number): boolean {
  return (
    err instanceof ServerConnection.ResponseError &&
    err.response.status === status
  );
}
