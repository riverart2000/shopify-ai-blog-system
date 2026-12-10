import type { LoaderFunctionArgs } from "react-router";

import { proxyMedia, seg, verifyBookFileSignature } from "../lib/social-engine.server";

/** Signed proxy for a free book's PDF, site cover and cover art (see signedBookFileUrl). */
export const loader = async ({ request, params }: LoaderFunctionArgs) => {
  const bookId = params.bookId || "";
  const kind = params.kind || "";
  if (!verifyBookFileSignature(bookId, kind, new URL(request.url))) {
    return new Response("Forbidden", { status: 403 });
  }
  return proxyMedia(`/free-books/${seg(bookId)}/file/${seg(kind)}`, request);
};
