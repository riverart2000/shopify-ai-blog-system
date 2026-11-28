import { backendFetch, readStorefrontJson } from "./backend.server";

/** The fields of a quiz event (QuizEventRequest on the backend); nothing else is passed on. */
const EVENT_FIELDS = ["session_id", "event_type", "goal", "answers", "recommendations", "product_handle", "source_path"];
/** An event is four answers and up to ten product handles. */
const MAX_EVENT_BYTES = 20_000;

/** Pass one storefront quiz event on to the backend, recorded for `shop`. */
export async function forwardQuizEvent(request: Request, shop: string) {
  const event = await readStorefrontJson(request, MAX_EVENT_BYTES, EVENT_FIELDS);
  return backendFetch("/api/wellness-quiz/event", { method: "POST", body: JSON.stringify({ ...event, shop }) });
}
