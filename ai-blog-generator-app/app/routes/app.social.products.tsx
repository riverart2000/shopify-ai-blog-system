import type { ActionFunctionArgs, LoaderFunctionArgs } from "react-router";
import { Form, Link, useActionData, useLoaderData, useSearchParams } from "react-router";

import { useSocial } from "../components/social/context";
import { ActionBanner, Badge, EmptyState, Hidden, Kpi, LoadError, TimeText, useBusy, usePolling } from "../components/social/ui";
import { formatMoney, formatNumber, type Tone } from "../components/social/vocab";
import {
  errorMessage, formBool, formString, runIntent, safeId, seFetch,
  type Collection, type Product, type ProductCounts, type ProductsResponse, type SupplierFix, type SupplierSummary, type SupplierView,
} from "../lib/social-engine.server";
import { authenticate } from "../shopify.server";

export const handle = { title: "Products" };

const ORDERS: Array<[string, string]> = [
  ["title", "Name (A–Z)"], ["newest", "Newest first"], ["least_posted", "Least posted first"],
  ["recently_posted", "Recently posted"], ["discount", "Biggest discount"], ["updated", "Recently updated"],
];

const SUPPLIER_STATES: Record<SupplierView["state"], [string, Tone]> = {
  selling_unavailable: ["Selling something you can't get", "critical"],
  unavailable: ["Supplier has none", "warning"],
  could_sell: ["Could be selling", "attention"],
  shop_too_high: ["Shop shows too many", "info"],
  ok: ["OK", "success"],
};
const OPTIONS_SHOWN = 4;

export const loader = async ({ request }: LoaderFunctionArgs) => {
  await authenticate.admin(request);
  const url = new URL(request.url);
  const query = {
    search: url.searchParams.get("search") || "",
    collection_id: url.searchParams.get("collection_id") || "",
    order: url.searchParams.get("order") || "title",
    available_only: url.searchParams.get("available_only") === "1",
    on_sale_only: url.searchParams.get("on_sale_only") === "1",
    supplier_problems: url.searchParams.get("supplier_problems") === "1",
    page: Math.max(1, Number(url.searchParams.get("page") || 1) || 1),
    page_size: Math.min(100, Math.max(1, Number(url.searchParams.get("page_size") || 50) || 50)),
  };
  try {
    const data = await seFetch<ProductsResponse>("/products", { query });
    return { ...data, query, error: "" };
  } catch (error) {
    return {
      products: [] as Product[], page: query.page, page_size: query.page_size, counts: {} as ProductCounts,
      collections: [] as Collection[], suppliers: { connected: true, problems: 0, checked_at: 0 } as SupplierSummary, query, error: errorMessage(error),
    };
  }
};

export const action = async ({ request }: ActionFunctionArgs) => {
  await authenticate.admin(request);
  const form = await request.formData();
  const intent = String(form.get("intent") || "");
  return runIntent(intent, async () => {
    if (intent === "exclude") {
      const excluded = formBool(form, "excluded");
      await seFetch("/products/exclude", { body: { product_id: safeId(formString(form, "product_id")), excluded } });
      return { message: excluded ? "Excluded from automation. Campaigns will skip this product." : "Included in automation again." };
    }
    if (intent === "supplier_match" || intent === "supplier_zero") {
      const result = await seFetch<{ total: number }>("/products/supplier-stock", {
        body: { product_id: safeId(formString(form, "product_id")), action: intent === "supplier_match" ? "match" : "zero" },
        timeoutMs: 120_000,
      });
      return { message: `Shop stock set to ${result.total}. It can take a minute to show here.` };
    }
    if (intent === "supplier_check") {
      await seFetch("/products/supplier-check", { body: { product_id: safeId(formString(form, "product_id")) } });
      return { message: "Checking this product in DSers. It usually takes under a minute." };
    }
    if (intent === "supplier_links") {
      const links = Object.fromEntries([...form.entries()]
        .filter(([key, value]) => key.startsWith("link:") && typeof value === "string" && value)
        .map(([key, value]) => [key.slice(5), String(value)]));
      if (!Object.keys(links).length) throw new Error("Choose the supplier's option for at least one of yours.");
      const result = await seFetch<{ linked: number }>("/products/supplier-links", {
        body: { product_id: safeId(formString(form, "product_id")), supplier_product_id: safeId(formString(form, "supplier_product_id")), links },
        timeoutMs: 120_000,
      });
      return { message: `Supplier link saved for ${result.linked} ${result.linked === 1 ? "option" : "options"}. DSers will order from it from now on.` };
    }
    if (intent === "supplier_choice") {
      await seFetch("/products/supplier-choice", {
        body: { product_id: safeId(formString(form, "product_id")), supplier_product_id: safeId(formString(form, "supplier_product_id")) },
      });
      return { message: "Matching that supplier's options with yours. The same item at a similar price is linked straight away; otherwise the options appear under the product for you to approve, usually within a minute." };
    }
    if (intent === "sync" || intent === "sync_full") {
      const result = await seFetch<{ already_queued: boolean }>("/products/sync", { body: { full: intent === "sync_full" } });
      return {
        message: result.already_queued
          ? "A sync is already queued — it will run shortly."
          : intent === "sync_full" ? "Full catalogue sync started (re-reads every product)." : "Catalogue sync started (changes since the last sync).",
      };
    }
    throw new Error(`Unknown action "${intent}".`);
  });
};

const isMatching = (job: SupplierView["choice"] | SupplierView["check"]) => job?.status === "queued" || job?.status === "running";

function SupplierFixForm({ productId, fix, choice, busy }: { productId: string; fix: SupplierFix; choice: SupplierView["choice"]; busy: boolean }) {
  const matching = isMatching(choice);
  return (
    <details>
      <summary className="sa-small">Fix supplier link</summary>
      <div className="sa-stack-sm">
        {fix.kind === "options" && fix.supplier ? (
          <Form method="post" preventScrollReset className="sa-stack-sm">
            <Hidden values={{ intent: "supplier_links", product_id: productId, supplier_product_id: fix.supplier.product_id }} />
            <div className="sa-small">
              {fix.replace ? "New supplier: " : "Supplier: "}
              {fix.supplier.url ? <a href={fix.supplier.url} target="_blank" rel="noreferrer">{fix.supplier.title}</a> : fix.supplier.title}
            </div>
            {fix.options?.map((option) => (
              <label key={`${fix.supplier?.product_id}:${option.id}:${option.suggested}`} className="sa-stack-sm sa-small">
                <span>{option.title === "Default Title" ? "This product" : option.title} is ordered as</span>
                <select name={`link:${option.id}`} defaultValue={option.suggested}>
                  <option value="">Not linked</option>
                  {fix.choices?.map((choice) => (
                    <option key={choice.id} value={choice.id}>{choice.title} ({choice.price} {choice.currency}, {choice.stock ?? 0} in stock)</option>
                  ))}
                </select>
                {option.reason ? <span className="sa-muted">Suggested by the local model: {option.reason}</span> : <span className="sa-muted">No suggestion. Please choose.</span>}
              </label>
            ))}
            {fix.replace ? <div className="sa-small sa-muted">This moves the whole product to the new supplier. Options left as &quot;Not linked&quot; can&apos;t be ordered.</div> : null}
            <div><button type="submit" className="sa-btn sa-btn-sm" disabled={busy}>Approve links</button></div>
          </Form>
        ) : null}
        {fix.suppliers ? (
          <div className="sa-small">{fix.suppliers.length ? (fix.replace ? "Or choose another supplier:" : fix.sold_out ? "The supplier has sold out. Others who sell this:" : "The supplier stopped selling this. Others who do:") : "The supplier stopped selling this, and DSers found no one else who delivers it."}</div>
        ) : null}
        {fix.suppliers?.map((supplier) => (
          <Form key={supplier.product_id} method="post" preventScrollReset className="sa-row">
            <Hidden values={{ intent: "supplier_choice", product_id: productId, supplier_product_id: supplier.product_id }} />
            {supplier.image ? <img src={supplier.image} alt="" width={48} height={48} loading="lazy" /> : null}
            <div className="sa-small">
              <div>{supplier.url ? <a href={supplier.url} target="_blank" rel="noreferrer">{supplier.title}</a> : supplier.title}</div>
              <div className="sa-muted">{supplier.price}{supplier.price_max !== supplier.price ? `–${supplier.price_max}` : ""} {supplier.currency}, {formatNumber(supplier.stock)} in stock. Delivery {supplier.delivery}.</div>
              {supplier.difference ? <div className="sa-small sa-muted">Looks different: {supplier.difference}</div> : null}
              <div role="status">
                {choice?.supplier_product_id === supplier.product_id && matching ? (choice.error ? `Waiting to try again: ${choice.error}` : "Matching its options with yours…")
                  : choice?.supplier_product_id === supplier.product_id && choice.status === "failed" ? `That didn't work: ${choice.error}`
                  : fix.supplier?.product_id === supplier.product_id ? "Options matched. Check them above and press Approve links." : null}
              </div>
            </div>
            <button type="submit" className="sa-btn sa-btn-sm" disabled={busy || matching}>{fix.supplier?.product_id === supplier.product_id ? "Match again" : "Use this supplier"}</button>
          </Form>
        ))}
      </div>
    </details>
  );
}

function SupplierCell({ product, busy }: { product: Product; busy: boolean }) {
  const supplier = product.supplier;
  if (!supplier) return <span className="sa-small sa-muted">Not checked</span>;
  const [label, tone] = SUPPLIER_STATES[supplier.state];
  const hidden = supplier.options.length - OPTIONS_SHOWN;
  const inStock = supplier.options.filter((option) => option.supplier).length;
  return (
    <div className="sa-stack-sm">
      <div><Badge tone={tone}>{supplier.state === "unavailable" && inStock ? "Some options sold out" : label}</Badge></div>
      {inStock && inStock < supplier.options.length ? <div className="sa-small sa-muted">Supplier has {inStock} of {supplier.options.length} options</div> : null}
      {supplier.options.slice(0, OPTIONS_SHOWN).map((option) => (
        <div key={option.title} className="sa-small sa-nowrap">
          {option.title === "Default Title" ? "" : `${option.title}: `}{option.shop ?? "—"} / {option.supplier ?? "no supplier"}
        </div>
      ))}
      {hidden > 0 ? <div className="sa-small sa-muted">+{hidden} more</div> : null}
      {supplier.fix ? <SupplierFixForm productId={product.product_id} fix={supplier.fix} choice={supplier.choice} busy={busy} /> : null}
      {supplier.listing === "gone" && !supplier.fix ? <div className="sa-small sa-muted">The supplier&apos;s listing is gone. Choose another in DSers.</div> : null}
      {supplier.listing === "relink" && !supplier.fix ? <div className="sa-small sa-muted">The supplier still sells this, but DSers has lost the link. Relink it in DSers.</div> : null}
      {supplier.check?.error && supplier.check.status !== "succeeded" ? <div className="sa-small sa-muted">Last check: {supplier.check.error}</div> : null}
      <Form method="post" preventScrollReset className="sa-row">
        <input type="hidden" name="product_id" value={product.product_id} />
        <button type="submit" name="intent" value="supplier_check" className="sa-btn sa-btn-sm" disabled={busy || isMatching(supplier.check)} title="Read this product from DSers again, for example after changing its supplier there. Uses about 10 of DSers' daily requests.">{isMatching(supplier.check) ? "Checking…" : "Check now"}</button>
        {supplier.can_match ? <button type="submit" name="intent" value="supplier_match" className="sa-btn sa-btn-sm" disabled={busy} title="Give every option the stock its supplier has now. Options with no supplier go to 0.">Match supplier</button> : null}
        {supplier.can_zero ? <button type="submit" name="intent" value="supplier_zero" className="sa-btn sa-btn-sm" disabled={busy} title="Take every option of this product off sale.">Set to 0</button> : null}
      </Form>
    </div>
  );
}

export default function ProductsPage() {
  const data = useLoaderData<typeof loader>();
  const result = useActionData<typeof action>();
  const { tz } = useSocial();
  const { busy, isSubmitting } = useBusy();
  usePolling(data.products.some((product) => isMatching(product.supplier?.check) || (product.supplier?.fix && isMatching(product.supplier.choice))), 5_000);
  const [params] = useSearchParams();
  const pageLink = (page: number) => {
    const next = new URLSearchParams(params);
    next.set("page", String(page));
    return `?${next.toString()}`;
  };

  return (
    <>
      <ActionBanner result={result} />
      <LoadError error={data.error} />
      <s-section>
        <div className="sa-stack">
          <div className="sa-grid-sm">
            <Kpi label="Products" value={formatNumber(data.counts.total)} />
            <Kpi label="In stock" value={formatNumber(data.counts.available)} />
            <Kpi label="On sale" value={formatNumber(data.counts.on_sale)} />
            <Kpi label="Never posted" value={formatNumber(data.counts.never_posted)} />
            <Kpi label="Supplier problems" value={data.suppliers.checked_at ? formatNumber(data.suppliers.problems) : "—"} />
            <Kpi label="Photos need changing" value={formatNumber(data.counts.photos_blocked ?? 0)} />
          </div>
          <div className="sa-spread">
            <span className="sa-small sa-muted">
              Last synced {data.counts.last_synced_at ? <TimeText epoch={data.counts.last_synced_at} tz={tz} relative /> : "never"}. Product changes arrive instantly through Shopify webhooks; a sync runs every 15 minutes as a safety net.{" "}
              {!data.suppliers.connected ? "DSers isn't connected, so supplier stock isn't checked." : <>Supplier stock last checked in DSers {data.suppliers.checked_at ? <TimeText epoch={data.suppliers.checked_at} tz={tz} relative /> : "never"}; it is checked daily. Both sync buttons check it again if that was over 12 hours ago, because DSers limits requests per day.</>}
            </span>
            <div className="sa-row">
              <Form method="post"><Hidden values={{ intent: "sync" }} /><button type="submit" className="sa-btn" disabled={busy}>{isSubmitting("sync") ? "Starting…" : "Sync now"}</button></Form>
              <Form method="post"><Hidden values={{ intent: "sync_full" }} /><button type="submit" className="sa-btn" disabled={busy}>{isSubmitting("sync_full") ? "Starting…" : "Full sync"}</button></Form>
            </div>
          </div>
          <Form method="get" className="sa-row" preventScrollReset>
            <input type="search" name="search" defaultValue={data.query.search} placeholder="Search name, handle or tag" aria-label="Search products" style={{ width: 220 }} />
            <select name="collection_id" defaultValue={data.query.collection_id} aria-label="Collection" style={{ width: "auto", maxWidth: 220 }}>
              <option value="">All collections</option>
              {data.collections.map((collection) => <option key={collection.id} value={collection.id}>{collection.title} ({collection.products_count})</option>)}
            </select>
            <select name="order" defaultValue={data.query.order} aria-label="Sort by" style={{ width: "auto" }}>
              {ORDERS.map(([value, label]) => <option key={value} value={value}>{label}</option>)}
            </select>
            <label className="sa-check"><input type="checkbox" name="available_only" value="1" defaultChecked={data.query.available_only} /><span>In stock</span></label>
            <label className="sa-check"><input type="checkbox" name="on_sale_only" value="1" defaultChecked={data.query.on_sale_only} /><span>On sale</span></label>
            <label className="sa-check"><input type="checkbox" name="supplier_problems" value="1" defaultChecked={data.query.supplier_problems} /><span>Supplier problems</span></label>
            <button type="submit" className="sa-btn">Apply</button>
          </Form>
        </div>
      </s-section>

      <s-section>
        {data.products.length ? (
          <div className="sa-stack">
            <div className="sa-table-wrap">
              <table className="sa-table">
                <thead>
                  <tr>
                    <th>Product</th><th className="num">Price</th><th>Stock</th><th>Shop / supplier</th><th>Collections</th><th>Last posted</th>
                    <th className="num">Posts</th><th>Automation</th><th />
                  </tr>
                </thead>
                <tbody>
                  {data.products.map((product) => (
                    <tr key={product.product_id}>
                      <td>
                        <div className="sa-row" style={{ flexWrap: "nowrap" }}>
                          {product.featured_image_url ? <img className="sa-thumb" src={product.featured_image_url} alt="" loading="lazy" /> : <span className="sa-thumb sa-placeholder">—</span>}
                          <div className="sa-stack-sm" style={{ minWidth: 0 }}>
                            {product.url ? <a href={product.url} target="_blank" rel="noreferrer" className="sa-strong">{product.title}</a> : <span className="sa-strong">{product.title}</span>}
                            <span className="sa-small sa-muted">{product.handle}{product.tags.length ? ` · ${product.tags.slice(0, 4).join(", ")}` : ""}</span>
                          </div>
                        </div>
                      </td>
                      <td className="num sa-nowrap">
                        {formatMoney(product.price_min, product.currency)}
                        {product.on_sale && product.compare_at_max ? (
                          <div className="sa-small">
                            <s className="sa-muted">{formatMoney(product.compare_at_max, product.currency)}</s>{" "}
                            <Badge tone="success">−{Math.round(product.discount_pct)}%</Badge>
                          </div>
                        ) : null}
                      </td>
                      <td className="sa-nowrap">
                        {product.available ? <Badge tone="success">In stock</Badge> : <Badge tone="neutral">Unavailable</Badge>}
                        {product.photos?.blocked ? (
                          <div className="sa-small"><Badge tone="critical">Photos blocked</Badge> <span className="sa-muted">every photo has a claim printed on it</span></div>
                        ) : product.photos?.claims ? (
                          <div className="sa-small sa-muted">{product.photos.claims} of {product.photos.audited} photos skipped (printed claims)</div>
                        ) : null}
                        {product.total_inventory !== null && product.total_inventory !== undefined ? <div className="sa-small sa-muted">{formatNumber(product.total_inventory)} units</div> : null}
                      </td>
                      <td><SupplierCell product={product} busy={busy} /></td>
                      <td className="sa-small">{product.collections.map((collection) => collection.title).join(", ") || "—"}</td>
                      <td className="sa-nowrap sa-small"><TimeText epoch={product.last_posted_at} tz={tz} relative /></td>
                      <td className="num">{formatNumber(product.post_count)}</td>
                      <td>
                        <Form method="post" preventScrollReset>
                          <Hidden values={{ intent: "exclude", product_id: product.product_id, excluded: product.excluded ? "0" : "1" }} />
                          <button type="submit" className={`sa-btn sa-btn-sm ${product.excluded ? "sa-btn-critical" : ""}`} disabled={busy} title={product.excluded ? "Campaigns skip this product. Click to include it again." : "Click to stop campaigns from posting this product."}>
                            {product.excluded ? "Excluded" : "Included"}
                          </button>
                        </Form>
                      </td>
                      <td><Link to={`/app/social/studio?product_id=${encodeURIComponent(product.product_id)}`} className="sa-btn sa-btn-sm">Create post</Link></td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
            <div className="sa-spread">
              {data.page > 1 ? <Link to={pageLink(data.page - 1)} className="sa-btn">← Previous</Link> : <span />}
              <span className="sa-small sa-muted">Page {data.page}</span>
              {data.products.length >= data.page_size ? <Link to={pageLink(data.page + 1)} className="sa-btn">Next →</Link> : <span />}
            </div>
          </div>
        ) : !data.error ? (
          <EmptyState
            title={data.counts.total ? "No products match these filters" : "No products synced yet"}
            action={!data.counts.total ? <Form method="post"><Hidden values={{ intent: "sync_full" }} /><button type="submit" className="sa-btn sa-btn-primary" disabled={busy}>Sync my catalogue</button></Form> : undefined}
          >
            {data.counts.total ? "Clear the search or filters to see everything." : "Social Autopilot posts from a synced copy of your Shopify catalogue. Run the first sync to get started."}
          </EmptyState>
        ) : null}
      </s-section>
    </>
  );
}
