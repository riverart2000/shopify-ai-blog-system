import type { ActionFunctionArgs, LoaderFunctionArgs } from "react-router";
import { authenticate } from "../shopify.server";
import { BACKEND_KEY, backendFetch, readStorefrontJson } from "../lib/backend.server";

/**
 * Storefront signup for a free book (bioluxelab.com/apps/wellness-quiz/free-book, through Shopify's app proxy).
 * The backend tags the customer with the book they chose and returns the PDF link.
 */
const FIELDS = ["email", "handle", "website"];
const MAX_BYTES = 4_000;

function jsonResponse(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "content-type": "application/json; charset=utf-8", "cache-control": "no-store" },
  });
}

export const loader = async ({ request }: LoaderFunctionArgs) => {
  await authenticate.public.appProxy(request);
  return jsonResponse({ ok: false, error: "Use POST." }, 405);
};

export const action = async ({ request }: ActionFunctionArgs) => {
  await authenticate.public.appProxy(request);
  if (!BACKEND_KEY) return jsonResponse({ ok: false, error: "Free books are not set up yet." }, 503);
  const shop = new URL(request.url).searchParams.get("shop") || "";
  // Shopify's proxy passes the shopper's address first in X-Forwarded-For; used only for the signup rate limit.
  const clientIp = (request.headers.get("x-forwarded-for") || "").split(",")[0].trim().slice(0, 100);
  try {
    const body = await readStorefrontJson(request, MAX_BYTES, FIELDS);
    if (typeof body.website === "string" && body.website) {
      // Honeypot filled (a bot, or a deliberate check): log the address chain the proxy delivered.
      console.info("free-book honeypot", { forwardedFor: request.headers.get("x-forwarded-for") || "", cfConnectingIp: request.headers.get("cf-connecting-ip") || "" });
    }
    const result = await backendFetch("/api/social-engine/free-books/signup", {
      method: "POST",
      headers: clientIp ? { "x-client-ip": clientIp } : {},
      body: JSON.stringify({ ...body, shop }),
    });
    return jsonResponse(result);
  } catch (error) {
    const message = error instanceof Error ? error.message : "Signup failed.";
    return jsonResponse({ ok: false, error: message }, 400);
  }
};
