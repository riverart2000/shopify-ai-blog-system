// Run with `npm test` (plain Node: its test runner reads the app's TypeScript directly, no extra packages).
import assert from "node:assert/strict";
import { createHmac } from "node:crypto";
import { registerHooks } from "node:module";
import test from "node:test";

// The app's files import each other without ".ts" (Vite resolves that); Node needs telling.
registerHooks({
  resolve(specifier, context, nextResolve) {
    try {
      return nextResolve(specifier, context);
    } catch (error) {
      if (!specifier.startsWith(".")) throw error;
      return nextResolve(`${specifier}.ts`, context);
    }
  },
});

const SECRET = "test-signing-secret";
process.env.SOCIAL_MEDIA_SIGNING_SECRET = SECRET;
process.env.LANDING_PAGE_IMAGE_SIGNING_SECRET = SECRET;

const { signedMediaUrl, verifyMediaSignature } = await import("../app/lib/social-engine.server.ts");
const { addLandingPageAssetPreviewUrls, verifyLandingPageImageSignature } = await import("../app/lib/landing-page-images.server.ts");
const { epochToZonedInput, zonedLocalToEpoch } = await import("../app/lib/social-time.ts");
const { readStorefrontJson } = await import("../app/lib/backend.server.ts");
const { formFieldValues } = await import("../app/lib/task-agent.server.ts");
const { metricNumbers, tickedValues } = await import("../app/lib/task-agent.shared.ts");

const sign = (payload) => createHmac("sha256", SECRET).update(payload).digest("hex");
const asUrl = (path) => new URL(path, "https://app.example");

test("a signed media link opens its own asset and nothing else", () => {
  const url = asUrl(signedMediaUrl("asset_1"));
  assert.equal(verifyMediaSignature("asset_1", url), true);
  assert.equal(verifyMediaSignature("asset_2", url), false, "another asset");

  const tampered = new URL(url);
  const signature = tampered.searchParams.get("signature");
  tampered.searchParams.set("signature", (signature[0] === "0" ? "1" : "0") + signature.slice(1));
  assert.equal(verifyMediaSignature("asset_1", tampered), false, "changed signature");

  const later = new URL(url);
  later.searchParams.set("exp", String(Number(url.searchParams.get("exp")) + 86_400));
  assert.equal(verifyMediaSignature("asset_1", later), false, "expiry pushed back");
});

test("a correctly signed media link stops working once it has expired", () => {
  const expired = Math.floor(Date.now() / 1000) - 60;
  const url = asUrl(`/app/social/media/asset_1?exp=${expired}&signature=${sign(`media:asset_1:${expired}`)}`);
  assert.equal(verifyMediaSignature("asset_1", url), false);
});

test("a landing-page link opens one file of one kind, and never a path", () => {
  const data = addLandingPageAssetPreviewUrls({ assets: [{ local_path: "/srv/output/photo.jpg" }] });
  const url = asUrl(data.assets[0].preview_url);
  assert.equal(url.pathname, "/app/landing-pages/images/photo.jpg");
  const signature = url.searchParams.get("signature");
  assert.equal(verifyLandingPageImageSignature("product", "photo.jpg", signature), true);
  assert.equal(verifyLandingPageImageSignature("social", "photo.jpg", signature), false, "another kind");
  assert.equal(verifyLandingPageImageSignature("product", "other.jpg", signature), false, "another file");
  for (const path of ["../secret.jpg", "dir/photo.jpg", "dir\\photo.jpg"]) {
    assert.equal(verifyLandingPageImageSignature("product", path, sign(`product:${path}`)), false, path);
  }
});

test("a UK time is read correctly on both sides of the clock change", () => {
  // The clocks went forward on 29 March 2026: noon is 12:00 UTC the day before and 11:00 UTC on the day.
  const before = zonedLocalToEpoch("2026-03-28T12:00", "Europe/London");
  const after = zonedLocalToEpoch("2026-03-29T12:00", "Europe/London");
  assert.equal(before, Date.UTC(2026, 2, 28, 12, 0) / 1000);
  assert.equal(after, Date.UTC(2026, 2, 29, 11, 0) / 1000);
  assert.equal(epochToZonedInput(after, "Europe/London"), "2026-03-29T12:00");
  assert.equal(zonedLocalToEpoch("not a date", "Europe/London"), null);
});

test("a storefront body keeps only the named fields and has a size limit", async () => {
  const post = (body) => new Request("https://app.example/reviews-public", { method: "POST", body });
  const kept = await readStorefrontJson(post(JSON.stringify({ rating: 5, store_id: "another-store" })), 1000, ["rating", "review_title"]);
  assert.deepEqual(kept, { rating: 5 });
  await assert.rejects(readStorefrontJson(post(JSON.stringify({ rating: "5".repeat(2000) })), 1000, ["rating"]), /too large/);
});

test("ticked boxes reach the Task Agent as one comma-joined value, and come back as the same boxes", () => {
  const form = new FormData();
  form.append("field:link", " https://example.com/r/abc ");
  for (const value of ["", "local:one", "local:two"]) form.append("field:profiles", value);
  form.append("field:none_ticked", "");
  form.append("title", "not a blank");
  const values = formFieldValues(form);
  assert.deepEqual(values, { link: "https://example.com/r/abc", profiles: "local:one,local:two", none_ticked: "" });
  assert.deepEqual(tickedValues(values.profiles), ["local:one", "local:two"]);
  assert.deepEqual(tickedValues("local:one\nlocal:two"), ["local:one", "local:two"], "a copied task's list");
  assert.deepEqual(tickedValues(""), []);
});

test("a post's numbers are added up across the places it went to", () => {
  assert.equal(metricNumbers([{ likes: 2, comments: 0 }, { likes: 3, link_clicks: 1, label: "x" }]), "5 likes, 1 link clicks");
  assert.equal(metricNumbers({ likes: 4 }), "4 likes");
  assert.equal(metricNumbers(null), "");
});
