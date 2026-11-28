type ShopifySessionInfo = {
  shop: string;
  accessToken: string;
};

type ShopifyShop = {
  name?: string;
  domain?: string;
  myshopify_domain?: string;
};

type ShopifyBlog = {
  id: number;
  handle: string;
  title?: string;
};

type ShopifyProduct = {
  id: string;
  handle: string;
  title?: string;
  status?: string;
  featuredImage?: {
    url?: string;
  } | null;
  guideTitle?: { value: string } | null;
  guideUrl?: { value: string } | null;
};

type ShopifyScope = {
  handle: string;
};

export type ShopifyBlogSummary = {
  id: number;
  handle: string;
  title: string;
};

export type ShopifyProductSummary = {
  id: string;
  handle: string;
  title: string;
  status: string;
  imageUrl: string | null;
  guideTitle?: string | null;
  guideUrl?: string | null;
};

export type ShopifyStudioContext = {
  shopName: string;
  myshopifyDomain: string;
  storefrontDomain: string;
  blogs: ShopifyBlogSummary[];
  products: ShopifyProductSummary[];
  scopes: string[];
  missingScopes: string[];
};

const SHOPIFY_API_VERSION = "2025-10";
const REQUIRED_SHOPIFY_SCOPES = [
  "read_content",
  "write_content",
  "read_files",
  "write_files",
  "read_products",
  "write_products",
];

function asTrimmedString(value: unknown) {
  return typeof value === "string" ? value.trim() : "";
}

function normalizeShopDomain(value: string) {
  return value
    .trim()
    .replace(/^https?:\/\//i, "")
    .replace(/\/.*$/, "")
    .replace(/^www\./i, "")
    .toLowerCase();
}

export function requireShopifySession(session: unknown): ShopifySessionInfo {
  const candidate = session as { shop?: unknown; accessToken?: unknown } | null;
  const shop = normalizeShopDomain(asTrimmedString(candidate?.shop));
  const accessToken = asTrimmedString(candidate?.accessToken);

  if (!shop || !accessToken) {
    throw new Error("Shopify admin session is missing the store domain or access token.");
  }

  return { shop, accessToken };
}

async function shopifyRequest<T>(
  session: ShopifySessionInfo,
  pathname: string,
  init?: RequestInit,
) {
  const response = await fetch(`https://${session.shop}/admin/api/${SHOPIFY_API_VERSION}${pathname}`, {
    ...init,
    headers: {
      "Content-Type": "application/json",
      "X-Shopify-Access-Token": session.accessToken,
      ...(init?.headers || {}),
    },
    cache: "no-store",
  });

  if (!response.ok) {
    const message = await response.text();
    throw new Error(`Shopify API ${response.status}: ${message || response.statusText}`);
  }

  return response.json() as Promise<T>;
}

async function shopifyGraphqlRequest<T>(
  session: ShopifySessionInfo,
  query: string,
  variables?: Record<string, unknown>,
) {
  const response = await fetch(`https://${session.shop}/admin/api/${SHOPIFY_API_VERSION}/graphql.json`, {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      "X-Shopify-Access-Token": session.accessToken,
    },
    body: JSON.stringify({ query, variables }),
    cache: "no-store",
  });

  const bodyText = await response.text();
  let payload: { data?: T; errors?: Array<{ message?: string }> };

  try {
    payload = JSON.parse(bodyText) as { data?: T; errors?: Array<{ message?: string }> };
  } catch {
    throw new Error(`Shopify GraphQL ${response.status}: ${bodyText || response.statusText}`);
  }

  if (!response.ok) {
    const message = payload.errors?.map((entry) => entry.message).filter(Boolean).join("; ");
    throw new Error(`Shopify GraphQL ${response.status}: ${message || bodyText || response.statusText}`);
  }

  if (payload.errors?.length) {
    throw new Error(payload.errors.map((entry) => entry.message).filter(Boolean).join("; ") || "Shopify GraphQL request failed.");
  }

  if (!payload.data) {
    throw new Error("Shopify GraphQL response did not include data.");
  }

  return payload.data;
}

async function loadShopDetails(session: ShopifySessionInfo) {
  const response = await shopifyRequest<{ shop: ShopifyShop }>(
    session,
    "/shop.json?fields=name,domain,myshopify_domain",
  );

  return response.shop;
}

async function loadBlogs(session: ShopifySessionInfo) {
  const response = await shopifyRequest<{ blogs?: ShopifyBlog[] }>(
    session,
    "/blogs.json?fields=id,handle,title&limit=250",
  );

  return (response.blogs || []).map((blog) => ({
    id: blog.id,
    handle: blog.handle,
    title: blog.title || blog.handle,
  }));
}

async function loadProducts(session: ShopifySessionInfo) {
  try {
    const response = await shopifyGraphqlRequest<{
      products: {
        nodes: ShopifyProduct[];
      };
    }>(
      session,
      `
        query LoadStudioProducts($first: Int!) {
          products(first: $first, sortKey: TITLE) {
            nodes {
              id
              handle
              title
              status
              featuredImage {
                url
              }
              guideTitle: metafield(namespace: "custom", key: "ai_blog_related_guide_title") {
                value
              }
              guideUrl: metafield(namespace: "custom", key: "ai_blog_related_guide_url") {
                value
              }
            }
          }
        }
      `,
      { first: 250 },
    );

    return response.products.nodes.map((product) => ({
      id: product.id,
      handle: product.handle,
      title: product.title || product.handle,
      status: product.status || "ACTIVE",
      imageUrl: product.featuredImage?.url || null,
      guideTitle: product.guideTitle?.value || null,
      guideUrl: product.guideUrl?.value || null,
    })) satisfies ShopifyProductSummary[];
  } catch (error) {
    const message = error instanceof Error ? error.message : "";
    if (/access denied|read_products|write_products/i.test(message)) {
      return [] as ShopifyProductSummary[];
    }
    throw error;
  }
}

async function loadScopes(session: ShopifySessionInfo) {
  try {
    const response = await shopifyRequest<{ access_scopes?: ShopifyScope[] }>(
      session,
      "/access_scopes.json",
    );

    return (response.access_scopes || []).map((scope) => scope.handle);
  } catch (error) {
    const message = error instanceof Error ? error.message : "";
    if (message.includes("Shopify API 404")) {
      return [] as string[];
    }
    throw error;
  }
}

export async function loadShopifyStudioContext(session: ShopifySessionInfo) {
  const [shop, blogs, products, scopes] = await Promise.all([
    loadShopDetails(session),
    loadBlogs(session),
    loadProducts(session),
    loadScopes(session),
  ]);

  return {
    shopName: shop.name || session.shop,
    myshopifyDomain: shop.myshopify_domain || session.shop,
    storefrontDomain: shop.domain || shop.myshopify_domain || session.shop,
    blogs,
    products,
    scopes,
    missingScopes: REQUIRED_SHOPIFY_SCOPES.filter((scope) => !scopes.includes(scope)),
  } satisfies ShopifyStudioContext;
}
