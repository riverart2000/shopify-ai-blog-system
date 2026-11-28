import { createHmac, timingSafeEqual } from "node:crypto";

import { BACKEND_KEY, backendRequest } from "./backend.server";
import { MEDIA_TIMEOUT_MS, SocialEngineError } from "./social-engine.server";

type PreviewKind = "product" | "social" | "video";
type JsonRecord = Record<string, unknown>;

/** Where the backend serves each kind, and the route that proxies it. */
const MEDIA: Record<PreviewKind, { backend: string; route: string; type: string }> = {
  product: { backend: "images", route: "images", type: "image/jpeg" },
  social: { backend: "social/images", route: "social-images", type: "image/jpeg" },
  video: { backend: "social/videos", route: "social-videos", type: "video/mp4" },
};

function signingSecret(): string {
  return (
    process.env.LANDING_PAGE_IMAGE_SIGNING_SECRET ||
    BACKEND_KEY ||
    process.env.SHOPIFY_API_SECRET ||
    ""
  );
}

function signatureFor(kind: PreviewKind, filename: string): string {
  const secret = signingSecret();
  if (!secret) return "";

  return createHmac("sha256", secret)
    .update(`${kind}:${filename}`)
    .digest("hex");
}

function safeFilename(value: string): boolean {
  return (
    Boolean(value) &&
    value === value.split(/[\\/]/).pop() &&
    !value.includes("..")
  );
}

export function verifyLandingPageImageSignature(
  kind: PreviewKind,
  filename: string,
  suppliedSignature: string,
): boolean {
  if (!safeFilename(filename) || !/^[a-f0-9]{64}$/i.test(suppliedSignature)) {
    return false;
  }

  const expectedSignature = signatureFor(kind, filename);
  if (!expectedSignature) return false;

  return timingSafeEqual(
    Buffer.from(suppliedSignature, "hex"),
    Buffer.from(expectedSignature, "hex"),
  );
}

function previewUrl(kind: PreviewKind, filename: string): string {
  if (!safeFilename(filename)) return "";

  const signature = signatureFor(kind, filename);
  if (!signature) return "";

  return `/app/landing-pages/${MEDIA[kind].route}/${encodeURIComponent(filename)}?signature=${signature}`;
}

/**
 * Signed proxy for one generated image or video (Range is passed on, so a video can seek).
 * <img>/<video> requests from the admin iframe carry no session token; the signature grants access.
 */
export async function proxyLandingPageMedia(kind: PreviewKind, request: Request, filename = ""): Promise<Response> {
  const signature = new URL(request.url).searchParams.get("signature") || "";
  if (!verifyLandingPageImageSignature(kind, filename, signature)) {
    return new Response("Forbidden", { status: 403 });
  }
  const range = request.headers.get("range");
  let upstream: Response;
  try {
    upstream = await backendRequest(`/api/landing-pages/${MEDIA[kind].backend}/${encodeURIComponent(filename)}`, {
      headers: range ? { range } : {},
      timeoutMs: MEDIA_TIMEOUT_MS,
    });
  } catch (error) {
    const status = error instanceof SocialEngineError && error.status ? error.status : 502;
    return new Response(error instanceof Error ? error.message : "Media unavailable.", { status });
  }
  const headers = new Headers({
    "Content-Type": upstream.headers.get("Content-Type") || MEDIA[kind].type,
    "Cache-Control": "private, no-store",
  });
  for (const name of ["Accept-Ranges", "Content-Length", "Content-Range", "Content-Disposition"]) {
    const value = upstream.headers.get(name);
    if (value) headers.set(name, value);
  }
  return new Response(upstream.body, { status: upstream.status, headers });
}

function filenameFromPath(value: unknown): string {
  if (typeof value !== "string") return "";
  return value.split(/[\\/]/).pop() || "";
}

function isRecord(value: unknown): value is JsonRecord {
  return Boolean(value) && typeof value === "object" && !Array.isArray(value);
}

export function addLandingPageAssetPreviewUrls<T>(data: T): T {
  if (!isRecord(data) || !Array.isArray(data.assets)) {
    return data;
  }

  return {
    ...data,
    assets: data.assets.map((asset) => {
      if (!isRecord(asset)) return asset;
      const filename = filenameFromPath(asset?.local_path);
      return {
        ...asset,
        preview_url: previewUrl("product", filename),
      };
    }),
  } as T;
}

export function removeLandingPageAssetPreviewUrls<T>(data: T): T {
  if (!isRecord(data) || !Array.isArray(data.assets)) {
    return data;
  }

  return {
    ...data,
    assets: data.assets.map((asset) => {
      if (!isRecord(asset)) return asset;
      const persistedAsset = { ...asset };
      delete persistedAsset.preview_url;
      return persistedAsset;
    }),
  } as T;
}

export function addSocialImagePreviewUrls<T>(items: T): T {
  if (!Array.isArray(items)) return items;

  return items.map((item) => {
    if (!isRecord(item)) return item;
    const filename = filenameFromPath(item?.image_file);
    const baseUrl = previewUrl("social", filename);
    const version = item?.image_version;
    const versionedUrl =
      baseUrl && (typeof version === "string" || typeof version === "number")
        ? `${baseUrl}&version=${encodeURIComponent(String(version))}`
        : baseUrl;
    const video = isRecord(item?.video) ? item.video : null;
    const videoFilename = filenameFromPath(video?.video_file);
    const videoBaseUrl = previewUrl("video", videoFilename);
    const videoVersion = video?.video_version;
    const videoPreviewUrl =
      videoBaseUrl && (typeof videoVersion === "string" || typeof videoVersion === "number")
        ? `${videoBaseUrl}&version=${encodeURIComponent(String(videoVersion))}`
        : videoBaseUrl;
    return {
      ...item,
      preview_url: versionedUrl,
      video: video ? { ...video, preview_url: videoPreviewUrl } : video,
    };
  }) as T;
}
