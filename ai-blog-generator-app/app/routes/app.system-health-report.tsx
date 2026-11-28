import type { ActionFunctionArgs } from "react-router";
import { BACKEND_KEY, backendRequest } from "../lib/backend.server";
import { authenticate } from "../shopify.server";

export const action = async ({ request }: ActionFunctionArgs) => {
  await authenticate.admin(request);
  if (!BACKEND_KEY) return Response.json({ ok: false }, { status: 503 });
  const payload = await request.json().catch(() => ({}));
  try {
    await backendRequest("/api/system-health/report", { method: "POST", body: JSON.stringify(payload) });
    return Response.json({ ok: true });
  } catch {
    return Response.json({ ok: false }, { status: 502 });
  }
};
