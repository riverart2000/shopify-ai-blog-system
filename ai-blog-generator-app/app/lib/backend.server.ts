/**
 * Server-side client for the Python backend's own API (/api/*, everything except Social Autopilot).
 * Built on the Social Engine client: same base URL, API key, timeout and error text.
 */
import { BACKEND_KEY, errorFromResponse, seRequest } from "./social-engine.server";

export { BACKEND_KEY };

/** An action can run a whole generation in one request; this is the limit Node's fetch gave it before. */
const ACTION_TIMEOUT_MS = 300_000;

type BackendInit = RequestInit & { timeoutMs?: number };

/** The raw response (media, CSV). Throws the backend's own error text when it is not OK. */
export async function backendRequest(path: string, init: BackendInit = {}): Promise<Response> {
  const isRead = !init.method || init.method.toUpperCase() === "GET";
  const response = await seRequest(path, {
    ...init,
    headers: { ...(init.body ? { "content-type": "application/json" } : {}), ...(init.headers as Record<string, string> | undefined) },
    timeoutMs: init.timeoutMs ?? (isRead ? undefined : ACTION_TIMEOUT_MS),
  }).catch((error: unknown) => {
    if (error instanceof Error && error.name === "TimeoutError") {
      throw new Error(`The backend took too long to answer (${path.split("?")[0]}).`);
    }
    throw error;
  });
  if (!response.ok) throw await errorFromResponse(response);
  return response;
}

/** The JSON body, as the backend sent it. */
export async function backendFetch(path: string, init: BackendInit = {}) {
  return (await backendRequest(path, init)).json();
}

/** Read a request body of at most `limit` bytes; null when it is larger. */
export async function readLimited(request: Request, limit: number): Promise<Uint8Array<ArrayBuffer> | null> {
  if (!request.body) return new Uint8Array(new ArrayBuffer(0));
  const reader = request.body.getReader();
  const chunks: Uint8Array[] = [];
  let size = 0;
  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    size += value.byteLength;
    if (size > limit) {
      await reader.cancel().catch(() => undefined);
      return null;
    }
    chunks.push(value);
  }
  const body = new Uint8Array(new ArrayBuffer(size));
  let offset = 0;
  for (const chunk of chunks) {
    body.set(chunk, offset);
    offset += chunk.byteLength;
  }
  return body;
}

/**
 * A JSON body from the storefront: size-capped, and only the named fields, so a caller cannot
 * set anything else the backend reads (`store_id` would pick another store).
 */
export async function readStorefrontJson(request: Request, limit: number, fields: readonly string[]): Promise<Record<string, unknown>> {
  const body = await readLimited(request, limit);
  if (!body) throw new Error("The request is too large.");
  const payload = JSON.parse(new TextDecoder().decode(body)) as Record<string, unknown>;
  return Object.fromEntries(fields.filter((field) => field in payload).map((field) => [field, payload[field]]));
}
