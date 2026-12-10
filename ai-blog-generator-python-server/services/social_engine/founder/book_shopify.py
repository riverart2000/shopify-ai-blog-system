"""Free books on Shopify: upload the PDF and cover, keep the Free guides list, and sign people up.

The site reads a shop metafield (`custom.free_books`, a list of `free_book` metaobjects) in page
order. A metaobject holds only the title, subtitle, blurb and cover; the PDF link stays in the app's
database and is handed out by `signup` (through the app proxy) after a visitor gives their email.
"""
from __future__ import annotations

import asyncio
import json
import mimetypes
import re
from datetime import datetime, timezone
from pathlib import Path

import httpx

from db.social_engine import founder_books as books_db
from shopify_client import graphql_request

from ..context import StoreContext
from ..errors import ExternalServiceError, NotFoundError, ValidationError

EMAIL = re.compile(r"^[^@\s\"'\\]+@[^@\s\"'\\]+\.[^@\s\"'\\]+$")


async def _gql(sctx: StoreContext, query: str, variables: dict) -> dict:
    return await graphql_request(sctx.store_config, query, variables)


async def _post_staged(url: str, parameters: dict, path: Path, mime: str) -> None:
    async with httpx.AsyncClient(timeout=300, follow_redirects=True) as client:
        response = await client.post(url, data=parameters, files={"file": (path.name, path.read_bytes(), mime)})
    if response.status_code not in (200, 201, 204):
        raise ExternalServiceError("shopify", f"File upload returned {response.status_code}: {response.text[:300]}")


def _errors(result: dict | None, what: str) -> None:
    errors = (result or {}).get("userErrors") or []
    if errors:
        raise ExternalServiceError("shopify", f"{what}: " + "; ".join(str(e.get("message") or e) for e in errors),
                                   retryable=False)


# ----------------------------------------------------------------- files

async def upload_file(sctx: StoreContext, path: str | Path, *, mime: str, alt: str) -> tuple[str, str]:
    """Upload a local file to Shopify Files; returns (file gid, public URL) once Shopify has processed it."""
    path = Path(path)
    if not path.is_file():
        raise ValidationError(f"{path.name} is missing; make it again before publishing.")
    image = mime.startswith("image/")
    staged = await _gql(sctx, """
        mutation BookStagedUpload($input: [StagedUploadInput!]!) {
          stagedUploadsCreate(input: $input) { stagedTargets { url resourceUrl parameters { name value } } userErrors { field message } }
        }""", {"input": [{"filename": path.name, "mimeType": mime, "httpMethod": "POST",
                          "resource": "IMAGE" if image else "FILE", "fileSize": str(path.stat().st_size)}]})
    result = staged.get("stagedUploadsCreate")
    _errors(result, "Shopify upload")
    target = (result.get("stagedTargets") or [None])[0]
    if not target:
        raise ExternalServiceError("shopify", "Shopify returned no upload target.")
    await _post_staged(target["url"], {p["name"]: p["value"] for p in target.get("parameters") or []}, path, mime)
    created = await _gql(sctx, """
        mutation BookFileCreate($files: [FileCreateInput!]!) {
          fileCreate(files: $files) { files { id } userErrors { field message } }
        }""", {"files": [{"originalSource": target["resourceUrl"], "contentType": "IMAGE" if image else "FILE", "alt": alt[:500]}]})
    _errors(created.get("fileCreate"), "Shopify file")
    file_id = created["fileCreate"]["files"][0]["id"]
    fb = sctx.settings.founder_books
    for _ in range(fb.file_poll_attempts):
        node = (await _gql(sctx, """
            query BookFileStatus($id: ID!) {
              node(id: $id) { ... on GenericFile { fileStatus url } ... on MediaImage { fileStatus image { url } } }
            }""", {"id": file_id})).get("node") or {}
        status = node.get("fileStatus")
        url = node.get("url") or (node.get("image") or {}).get("url")
        if status == "READY" and url:
            return file_id, url
        if status == "FAILED":
            raise ExternalServiceError("shopify", f"Shopify could not process {path.name}.", retryable=False)
        await asyncio.sleep(fb.file_poll_seconds)
    raise ExternalServiceError("shopify", f"Shopify is still processing {path.name}; publish again in a minute.")


# ----------------------------------------------------------------- definitions and list

async def ensure_definitions(sctx: StoreContext) -> tuple[str, str]:
    """The `free_book` metaobject type and the shop's list metafield, created once. Returns (definition id, shop id)."""
    fb = sctx.settings.founder_books
    found = await _gql(sctx, """
        query BookDefinition($type: String!, $namespace: String!, $key: String!) {
          shop { id }
          metaobjectDefinitionByType(type: $type) { id }
          metafieldDefinitions(first: 1, ownerType: SHOP, namespace: $namespace, key: $key) { nodes { id } }
        }""", {"type": fb.metaobject_type, "namespace": fb.list_namespace, "key": fb.list_key})
    shop_id = found["shop"]["id"]
    definition = (found.get("metaobjectDefinitionByType") or {}).get("id")
    if not definition:
        made = await _gql(sctx, """
            mutation BookDefinitionCreate($definition: MetaobjectDefinitionCreateInput!) {
              metaobjectDefinitionCreate(definition: $definition) { metaobjectDefinition { id } userErrors { field message } }
            }""", {"definition": {
                "type": fb.metaobject_type, "name": "Free book", "displayNameKey": "title",
                "access": {"storefront": "PUBLIC_READ"},
                "fieldDefinitions": [
                    {"key": "title", "name": "Title", "type": "single_line_text_field", "required": True},
                    {"key": "subtitle", "name": "Subtitle", "type": "single_line_text_field"},
                    {"key": "blurb", "name": "Blurb", "type": "multi_line_text_field"},
                    {"key": "cover", "name": "Cover", "type": "file_reference"},
                ]}})
        _errors(made.get("metaobjectDefinitionCreate"), "Free book type")
        definition = made["metaobjectDefinitionCreate"]["metaobjectDefinition"]["id"]
    if not (found.get("metafieldDefinitions") or {}).get("nodes"):
        made = await _gql(sctx, """
            mutation BookListDefinitionCreate($definition: MetafieldDefinitionInput!) {
              metafieldDefinitionCreate(definition: $definition) { createdDefinition { id } userErrors { field message } }
            }""", {"definition": {
                "namespace": fb.list_namespace, "key": fb.list_key, "name": "Free books", "ownerType": "SHOP",
                "type": "list.metaobject_reference", "access": {"storefront": "PUBLIC_READ"},
                "validations": [{"name": "metaobject_definition_id", "value": definition}]}})
        _errors(made.get("metafieldDefinitionCreate"), "Free books list")
    return definition, shop_id


async def sync_list(sctx: StoreContext) -> None:
    """Point the shop's Free books list at the published books, in the app's order."""
    fb = sctx.settings.founder_books
    _, shop_id = await ensure_definitions(sctx)
    ids = [b["metaobject_id"] for b in await books_db.list_books(sctx.store_id) if b["published"] and b["metaobject_id"]]
    if ids:
        result = await _gql(sctx, """
            mutation BookListSet($metafields: [MetafieldsSetInput!]!) {
              metafieldsSet(metafields: $metafields) { metafields { id } userErrors { field message } }
            }""", {"metafields": [{"ownerId": shop_id, "namespace": fb.list_namespace, "key": fb.list_key,
                                    "type": "list.metaobject_reference", "value": json.dumps(ids)}]})
        _errors(result.get("metafieldsSet"), "Free books list")
    else:
        result = await _gql(sctx, """
            mutation BookListDelete($metafields: [MetafieldIdentifierInput!]!) {
              metafieldsDelete(metafields: $metafields) { deletedMetafields { key } userErrors { field message } }
            }""", {"metafields": [{"ownerId": shop_id, "namespace": fb.list_namespace, "key": fb.list_key}]})
        _errors(result.get("metafieldsDelete"), "Free books list")


# ----------------------------------------------------------------- publish

async def _book_or_404(sctx: StoreContext, book_id: str) -> dict:
    book = await books_db.get_book(sctx.store_id, book_id)
    if not book:
        raise NotFoundError(f"Book '{book_id}' does not exist.")
    return book


async def publish_book(sctx: StoreContext, book_id: str) -> dict:
    book = await _book_or_404(sctx, book_id)
    if book["warnings"]:
        raise ValidationError("Fix the flagged wording first: a book with health-claim warnings can't be published.")
    if not book["pdf_path"] or not Path(book["pdf_path"]).is_file():
        raise ValidationError("Make the PDF first.")
    if not book["cover_path"] or not Path(book["cover_path"]).is_file():
        raise ValidationError("The book needs a cover before it can be published.")
    if not book["title"].strip():
        raise ValidationError("The book needs a title.")
    await ensure_definitions(sctx)
    _, pdf_url = await upload_file(sctx, book["pdf_path"], mime="application/pdf", alt=book["title"])
    cover_mime = mimetypes.guess_type(book["cover_path"])[0] or "image/png"
    cover_id, cover_url = await upload_file(sctx, book["cover_path"], mime=cover_mime, alt=f"Cover of {book['title']}")
    fb = sctx.settings.founder_books
    upserted = await _gql(sctx, """
        mutation BookUpsert($handle: MetaobjectHandleInput!, $metaobject: MetaobjectUpsertInput!) {
          metaobjectUpsert(handle: $handle, metaobject: $metaobject) { metaobject { id } userErrors { field message } }
        }""", {"handle": {"type": fb.metaobject_type, "handle": book["handle"]}, "metaobject": {"fields": [
            {"key": "title", "value": book["title"]}, {"key": "subtitle", "value": book["subtitle"]},
            {"key": "blurb", "value": book["blurb"]}, {"key": "cover", "value": cover_id},
        ]}})
    _errors(upserted.get("metaobjectUpsert"), "Free book")
    await books_db.update_book(sctx.store_id, book_id, published=1, pdf_url=pdf_url, cover_url=cover_url,
                               metaobject_id=upserted["metaobjectUpsert"]["metaobject"]["id"], error="")
    await sync_list(sctx)
    return await _book_or_404(sctx, book_id)


async def unpublish_book(sctx: StoreContext, book_id: str) -> dict:
    await _book_or_404(sctx, book_id)
    await books_db.update_book(sctx.store_id, book_id, published=0)
    await sync_list(sctx)
    return await _book_or_404(sctx, book_id)


# ----------------------------------------------------------------- signup

async def signup(sctx: StoreContext, *, email: str, handle: str) -> str:
    """Subscribe the email to marketing, tag it with the book, and return the book's PDF link."""
    email = email.strip().lower()
    if len(email) > 254 or not EMAIL.match(email):
        raise ValidationError("Please enter a valid email address.")
    book = await books_db.get_book_by_handle(sctx.store_id, handle.strip())
    if not book or not book["published"] or not book["pdf_url"]:
        raise NotFoundError("That book isn't available.")
    fb = sctx.settings.founder_books
    tags = [*fb.tags, f"{fb.tag_prefix}{book['handle']}"]
    consent = {"marketingState": "SUBSCRIBED", "marketingOptInLevel": "SINGLE_OPT_IN",
               "consentUpdatedAt": datetime.now(timezone.utc).isoformat()}
    # A direct lookup, not a customers(query:) search: the search index lags new customers by seconds,
    # so a second book right after the first would try to create the customer again and fail.
    found = await _gql(sctx, """
        query BookCustomer($identifier: CustomerIdentifierInput!) {
          customerByIdentifier(identifier: $identifier) { id emailMarketingConsent { marketingState } }
        }""", {"identifier": {"emailAddress": email}})
    customer = found.get("customerByIdentifier")
    if customer:
        result = await _gql(sctx, """
            mutation BookCustomerTags($id: ID!, $tags: [String!]!) { tagsAdd(id: $id, tags: $tags) { userErrors { field message } } }
            """, {"id": customer["id"], "tags": tags})
        _errors(result.get("tagsAdd"), "Signup")
        if (customer.get("emailMarketingConsent") or {}).get("marketingState") != "SUBSCRIBED":
            result = await _gql(sctx, """
                mutation BookCustomerConsent($input: CustomerEmailMarketingConsentUpdateInput!) {
                  customerEmailMarketingConsentUpdate(input: $input) { userErrors { field message } }
                }""", {"input": {"customerId": customer["id"], "emailMarketingConsent": consent}})
            _errors(result.get("customerEmailMarketingConsentUpdate"), "Signup")
    else:
        result = await _gql(sctx, """
            mutation BookCustomerCreate($input: CustomerInput!) {
              customerCreate(input: $input) { customer { id } userErrors { field message } }
            }""", {"input": {"email": email, "tags": tags, "emailMarketingConsent": consent}})
        _errors(result.get("customerCreate"), "Signup")
    return book["pdf_url"]


__all__ = ["ensure_definitions", "publish_book", "signup", "sync_list", "unpublish_book", "upload_file"]
