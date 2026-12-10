"""Free books: storage, planning/writing, cover + PDF, Shopify publish, signup, API."""
from __future__ import annotations

import pytest

from db.social_engine import founder_books as books_db
from db.social_engine.connection import connect


@pytest.mark.asyncio
async def test_schema_has_books(se_db):
    async with connect() as conn:
        async with conn.execute("PRAGMA table_info(social_founder_books)") as cur:
            cols = {row[1] for row in await cur.fetchall()}
        async with conn.execute("SELECT value FROM social_engine_meta WHERE key='schema_version'") as cur:
            version = int((await cur.fetchone())[0])
    assert version >= 10
    assert {"handle", "kind", "status", "outline_json", "chapters_json", "note_ids_json", "script_ids_json",
            "cover_art_path", "cover_path", "pdf_path", "published", "sort", "metaobject_id", "pdf_url",
            "warnings_json"} <= cols


@pytest.mark.asyncio
async def test_book_crud_and_unique_handles(se_db):
    first = await books_db.create_book("store_1", {"title": "Morning Mat!", "sort": 1,
                                                   "outline": [{"title": "One", "summary": "s"}]})
    second = await books_db.create_book("store_1", {"title": "Morning mat", "sort": 0})
    a, b = await books_db.get_book("store_1", first), await books_db.get_book("store_1", second)
    assert a["handle"] == "morning-mat" and b["handle"] == "morning-mat-2"
    assert a["outline"] == [{"title": "One", "summary": "s"}] and a["chapters"] == [] and a["status"] == "draft"
    assert (await books_db.get_book_by_handle("store_1", "morning-mat-2"))["id"] == second
    assert [x["id"] for x in await books_db.list_books("store_1")] == [second, first]
    assert await books_db.update_book("store_1", first, chapters=[{"title": "One", "body": "b"}], published=1)
    assert (await books_db.get_book("store_1", first))["chapters"][0]["body"] == "b"
    assert await books_db.delete_book("store_1", first)
    assert await books_db.get_book("store_1", first) is None


# ------------------------------------------------------------------ planning and writing

import json  # noqa: E402

import httpx  # noqa: E402
from pathlib import Path  # noqa: E402

from db import models as models_db  # noqa: E402
from services.social_engine import http as se_http  # noqa: E402
from services.social_engine.errors import ConfigurationError, ValidationError  # noqa: E402

from db.social_engine import founder_scripts as scripts_db  # noqa: E402
from services.social_engine.founder import books  # noqa: E402
from test_social_engine_ai import FakeLLM, _fast_retries  # noqa: E402,F401
from test_social_engine_founder import MAT, founder_store  # noqa: E402,F401
from test_social_engine_founder_scripts import _script, sctx  # noqa: E402,F401

NOTE = "Every evening I lie on the acupressure mat for ten minutes before bed."


def _plan(chapters: int = 2) -> dict:
    return {"title": "The Evening Reset", "subtitle": "Ten minutes a night", "blurb": "A short guide.",
            "outline": [{"title": f"Chapter {i + 1}", "summary": f"About part {i + 1}"} for i in range(chapters)]}


async def _book(sctx, **extra) -> str:
    note = await scripts_db.save_note(sctx.store_id, "", NOTE)
    script_id = await scripts_db.create_script(sctx.store_id, {"title": "Mat mornings", "status": "scripted",
                                                               "product_ids": ["p_mat"], "script": _script()})
    return await books_db.create_book(sctx.store_id, {
        "title": "Evening reset", "direction": "A gentle evening routine", "note_ids": [note["id"]],
        "script_ids": [script_id], "chapters_count": 2, **extra})


@pytest.mark.asyncio
async def test_plan_from_notes_and_scripts(sctx):
    fake = FakeLLM(_plan()).install()
    book = await books.plan_book(sctx, await _book(sctx))
    assert book["status"] == "planned" and book["title"] == "The Evening Reset"
    assert [c["title"] for c in book["outline"]] == ["Chapter 1", "Chapter 2"]
    prompt = fake.prompt()
    assert NOTE in prompt and "Hook 0" in prompt and MAT["title"] in prompt and "£" not in prompt


@pytest.mark.asyncio
async def test_wrong_chapter_count_is_repaired(sctx):
    fake = FakeLLM(_plan(3), _plan(2)).install()
    book = await books.plan_book(sctx, await _book(sctx))
    assert len(book["outline"]) == 2 and len(fake.requests) == 2


@pytest.mark.asyncio
async def test_write_saves_each_chapter_and_resumes(sctx):
    book_id = await _book(sctx, status="planned", outline=_plan()["outline"])
    FakeLLM({"body": "First chapter text."}, httpx.Response(500, text="boom")).install()
    with pytest.raises(Exception):
        await books.write_chapters(sctx, book_id)
    book = await books_db.get_book(sctx.store_id, book_id)
    assert book["status"] == "failed" and book["error"]
    assert [c["body"] for c in book["chapters"]] == ["First chapter text.", ""]
    fake = FakeLLM({"body": "Second chapter text."}).install()
    book = await books.write_chapters(sctx, book_id)
    assert book["status"] == "written" and len(fake.requests) == 1
    assert [c["body"] for c in book["chapters"]] == ["First chapter text.", "Second chapter text."]


@pytest.mark.asyncio
async def test_chapter_claims_warn(sctx):
    book_id = await _book(sctx, status="planned", outline=_plan()["outline"])
    FakeLLM({"body": "This mat cures insomnia."}).install()
    book = await books.write_chapters(sctx, book_id)
    assert book["status"] == "written" and book["warnings"]


@pytest.mark.asyncio
async def test_rewrite_one_chapter_keeps_others(sctx):
    book_id = await _book(sctx, status="written", outline=_plan()["outline"],
                          chapters=[{"title": "Chapter 1", "body": "Old one"}, {"title": "Chapter 2", "body": "Old two"}])
    fake = FakeLLM({"body": "New two"}).install()
    book = await books.rewrite_chapter(sctx, book_id, 1, "mention the cold floor")
    assert [c["body"] for c in book["chapters"]] == ["Old one", "New two"] and book["status"] == "written"
    assert "mention the cold floor" in fake.prompt() and "Old two" in fake.prompt()


# ------------------------------------------------------------------ cover and PDF

from services.social_engine.founder import book_render  # noqa: E402


def _written(**extra) -> dict:
    return {"title": "The Evening Reset", "subtitle": "Ten minutes <a night>", "blurb": "A short guide.",
            "outline": _plan()["outline"],
            "chapters": [{"title": "Chapter 1", "body": "## Start\nFirst para.\n\n- one\n- two"},
                         {"title": "Chapter 2", "body": "Second <b>para</b>."}], "status": "written", **extra}


@pytest.fixture
def fake_chrome(monkeypatch):
    calls = []

    async def _run(sctx, args):
        calls.append(args)
        out = next(a.split("=", 1)[1] for a in args if a.startswith(("--print-to-pdf=", "--screenshot=")))
        Path(out).write_bytes(b"%PDF-1.4 fake" if "--print-to-pdf=" in " ".join(args) else b"\x89PNG fake")

    monkeypatch.setattr(book_render, "_run_chrome", _run)
    return calls


@pytest.mark.asyncio
async def test_book_html_has_everything(sctx):
    book_id = await _book(sctx, **_written())
    book = await books_db.get_book(sctx.store_id, book_id)
    html = await book_render.book_html(sctx, book)
    assert "The Evening Reset" in html and "Chapter 2" in html and "<h3>Start</h3>" in html and "<li>one</li>" in html
    assert "&lt;a night&gt;" in html and "&lt;b&gt;para&lt;/b&gt;" in html          # model text is escaped
    assert MAT["title"] in html and "/products/acupressure-mat" in html and "£" not in html
    assert sctx.settings.brand.colors.primary in html


@pytest.mark.asyncio
async def test_build_pdf_and_cover_paths(sctx, fake_chrome):
    book_id = await _book(sctx, **_written())
    book = await book_render.build_pdf(sctx, book_id)
    assert Path(book["pdf_path"]).read_bytes().startswith(b"%PDF") and Path(book["cover_path"]).is_file()
    assert any("--print-to-pdf=" in " ".join(a) for a in fake_chrome)


@pytest.mark.asyncio
async def test_pdf_needs_every_chapter(sctx, fake_chrome):
    book_id = await _book(sctx, **_written(chapters=[{"title": "Chapter 1", "body": "x"}, {"title": "Chapter 2", "body": ""}]))
    with pytest.raises(ValidationError):
        await book_render.build_pdf(sctx, book_id)


@pytest.mark.asyncio
async def test_cover_art_from_image_model(sctx, monkeypatch):
    model_id = await models_db.upsert_model({"store_id": sctx.store_id, "name": "grok-image", "provider": "grok",
                                             "model_type": "image", "model_name": "grok-image", "api_key": "k",
                                             "endpoint": "", "extra_json": "{}", "priority": 0, "is_active": 1})
    prompts = []

    class _Grok:
        async def generate_images(self, prompt, count=1, **_):
            prompts.append(prompt)
            return ["https://img.test/cover.jpg"]

    monkeypatch.setattr(book_render, "get_image_provider", lambda record: _Grok())
    se_http.TRANSPORT_OVERRIDES["cdn"] = httpx.MockTransport(
        lambda request: httpx.Response(200, content=b"\xff\xd8jpeg", headers={"content-type": "image/jpeg"}))
    book_id = await _book(sctx, **_written())
    book = await book_render.make_cover_art(sctx, book_id, "soft morning light on a linen bed")
    assert Path(book["cover_art_path"]).read_bytes() == b"\xff\xd8jpeg" and book["cover_model_id"] == model_id
    assert "soft morning light" in prompts[0] and "no text" in prompts[0].lower()
    other = await models_db.upsert_model({"store_id": sctx.store_id, "name": "flux", "provider": "replicate",
                                          "model_type": "image", "model_name": "flux", "api_key": "k",
                                          "endpoint": "", "extra_json": "{}", "priority": 5, "is_active": 1})
    assert (await book_render.make_cover_art(sctx, book_id, "again", model_id=other))["cover_model_id"] == other


@pytest.mark.asyncio
async def test_cover_needs_an_image_model(sctx):
    book_id = await _book(sctx, **_written())
    with pytest.raises(ConfigurationError):
        await book_render.make_cover_art(sctx, book_id, "anything")


# ------------------------------------------------------------------ Shopify publish and signup

import re  # noqa: E402

from services.social_engine.errors import NotFoundError  # noqa: E402
from services.social_engine.founder import book_shopify  # noqa: E402


class FakeShopify:
    """Answers the book GraphQL operations by name and records every call."""

    def __init__(self, customers: dict | None = None):
        self.calls: list[tuple[str, dict]] = []
        self.definition = ""
        self.list_definition = False
        self.customers = customers or {}      # email -> marketing state
        self.list_ids: list[str] | None = None
        self.files = 0
        self.kinds: dict[str, str] = {}     # file id -> FILE | IMAGE

    def ops(self, name: str) -> list[dict]:
        return [v for op, v in self.calls if op == name]

    async def __call__(self, sctx, query: str, variables: dict) -> dict:
        op = re.search(r"(?:query|mutation)\s+(\w+)", query).group(1)
        self.calls.append((op, variables))
        if op == "BookDefinition":
            return {"shop": {"id": "gid://shopify/Shop/1"},
                    "metaobjectDefinitionByType": {"id": self.definition} if self.definition else None,
                    "metafieldDefinitions": {"nodes": [{"id": "md"}] if self.list_definition else []}}
        if op == "BookDefinitionCreate":
            self.definition = "gid://shopify/MetaobjectDefinition/1"
            return {"metaobjectDefinitionCreate": {"metaobjectDefinition": {"id": self.definition}, "userErrors": []}}
        if op == "BookListDefinitionCreate":
            self.list_definition = True
            return {"metafieldDefinitionCreate": {"createdDefinition": {"id": "md"}, "userErrors": []}}
        if op == "BookStagedUpload":
            return {"stagedUploadsCreate": {"stagedTargets": [{"url": "https://up.test", "resourceUrl": "https://res.test/f",
                                                               "parameters": []}], "userErrors": []}}
        if op == "BookFileCreate":
            self.files += 1
            file_id = f"gid://shopify/File/{self.files}"
            self.kinds[file_id] = variables["files"][0]["contentType"]
            return {"fileCreate": {"files": [{"id": file_id}], "userErrors": []}}
        if op == "BookFileStatus":
            n = variables["id"].rsplit("/", 1)[1]
            if self.kinds[variables["id"]] == "IMAGE":       # MediaImage: only image { url }
                return {"node": {"fileStatus": "READY", "image": {"url": f"https://cdn.test/{n}.png"}}}
            return {"node": {"fileStatus": "READY", "url": f"https://cdn.test/{n}.pdf"}}
        if op == "BookUpsert":
            return {"metaobjectUpsert": {"metaobject": {"id": f"gid://shopify/Metaobject/{variables['handle']['handle']}"},
                                         "userErrors": []}}
        if op == "BookListSet":
            self.list_ids = json.loads(variables["metafields"][0]["value"])
            return {"metafieldsSet": {"metafields": [{"id": "m"}], "userErrors": []}}
        if op == "BookListDelete":
            self.list_ids = []
            return {"metafieldsDelete": {"deletedMetafields": [], "userErrors": []}}
        if op == "BookCustomer":
            state = self.customers.get(variables["identifier"]["emailAddress"])
            return {"customerByIdentifier": {"id": "gid://shopify/Customer/9", "emailMarketingConsent": {"marketingState": state}}
                    if state else None}
        if op == "BookCustomerCreate":
            email = variables["input"]["email"]
            if email in self.customers:
                return {"customerCreate": {"customer": None, "userErrors": [{"field": ["email"], "message": "Email has already been taken"}]}}
            self.customers[email] = variables["input"]["emailMarketingConsent"]["marketingState"]
            return {"customerCreate": {"customer": {"id": "gid://shopify/Customer/10"}, "userErrors": []}}
        if op in ("BookCustomerTags", "BookCustomerConsent"):
            key = {"BookCustomerTags": "tagsAdd", "BookCustomerConsent": "customerEmailMarketingConsentUpdate"}[op]
            return {key: {"userErrors": []}}
        raise AssertionError(f"unexpected operation {op}")


@pytest.fixture
def shopify(monkeypatch):
    fake = FakeShopify()
    monkeypatch.setattr(book_shopify, "_gql", fake)

    async def _post(url, parameters, path, mime):
        fake.calls.append(("POST", {"url": url, "file": path.name}))

    monkeypatch.setattr(book_shopify, "_post_staged", _post)
    return fake


async def _ready_to_publish(sctx, tmp_path, name="evening", **extra) -> str:
    pdf, cover = tmp_path / f"{name}.pdf", tmp_path / f"{name}.png"
    pdf.write_bytes(b"%PDF-1.4"); cover.write_bytes(b"\x89PNG")
    return await books_db.create_book(sctx.store_id, {**_written(), "title": name.title(), "handle": name,
                                                      "pdf_path": str(pdf), "cover_path": str(cover), **extra})


@pytest.mark.asyncio
async def test_publish_creates_definitions_once_and_upserts(sctx, shopify, tmp_path):
    book_id = await _ready_to_publish(sctx, tmp_path)
    book = await book_shopify.publish_book(sctx, book_id)
    assert book["published"] == 1 and book["pdf_url"].endswith(".pdf") and book["cover_url"].endswith(".png")
    assert book["metaobject_id"] == "gid://shopify/Metaobject/evening" and shopify.list_ids == [book["metaobject_id"]]
    await book_shopify.publish_book(sctx, book_id)
    assert len(shopify.ops("BookDefinitionCreate")) == 1 and len(shopify.ops("BookListDefinitionCreate")) == 1
    assert len(shopify.ops("BookUpsert")) == 2 and shopify.list_ids == [book["metaobject_id"]]


@pytest.mark.asyncio
async def test_republish_updates_same_entry_and_keeps_order(sctx, shopify, tmp_path):
    first = await _ready_to_publish(sctx, tmp_path, "first", sort=1)
    second = await _ready_to_publish(sctx, tmp_path, "second", sort=0)
    await book_shopify.publish_book(sctx, first)
    await book_shopify.publish_book(sctx, second)
    assert shopify.list_ids == ["gid://shopify/Metaobject/second", "gid://shopify/Metaobject/first"]
    await book_shopify.publish_book(sctx, first)
    assert shopify.list_ids == ["gid://shopify/Metaobject/second", "gid://shopify/Metaobject/first"]
    assert {v["handle"]["handle"] for v in shopify.ops("BookUpsert")} == {"first", "second"}
    await book_shopify.unpublish_book(sctx, second)
    assert shopify.list_ids == ["gid://shopify/Metaobject/first"]
    await book_shopify.unpublish_book(sctx, first)
    assert shopify.list_ids == []


@pytest.mark.asyncio
async def test_publish_refused_with_warnings(sctx, shopify, tmp_path):
    book_id = await _ready_to_publish(sctx, tmp_path, warnings=["claim"])
    with pytest.raises(ValidationError):
        await book_shopify.publish_book(sctx, book_id)
    assert shopify.calls == []


@pytest.mark.asyncio
async def test_pdf_link_never_sent_to_shopify(sctx, shopify, tmp_path):
    book_id = await _ready_to_publish(sctx, tmp_path)
    book = await book_shopify.publish_book(sctx, book_id)
    await book_shopify.publish_book(sctx, book_id)
    sent = [json.dumps(v) for op, v in shopify.calls if op not in ("BookFileStatus", "POST")]
    assert not any(book["pdf_url"] in s for s in sent)


@pytest.mark.asyncio
async def test_signup_new_and_existing_customers(sctx, shopify, tmp_path):
    book_id = await _ready_to_publish(sctx, tmp_path)
    book = await book_shopify.publish_book(sctx, book_id)
    shopify.customers = {"sub@test.com": "SUBSCRIBED", "old@test.com": "UNSUBSCRIBED"}
    assert await book_shopify.signup(sctx, email=" New@Test.com ", handle="evening") == book["pdf_url"]
    made = shopify.ops("BookCustomerCreate")[0]["input"]
    assert made["email"] == "new@test.com" and made["tags"] == ["newsletter", "free-book", "book-evening"]
    assert made["emailMarketingConsent"]["marketingState"] == "SUBSCRIBED"
    await book_shopify.signup(sctx, email="sub@test.com", handle="evening")
    assert len(shopify.ops("BookCustomerTags")) == 1 and shopify.ops("BookCustomerConsent") == []
    await book_shopify.signup(sctx, email="old@test.com", handle="evening")
    assert len(shopify.ops("BookCustomerTags")) == 2 and len(shopify.ops("BookCustomerConsent")) == 1


@pytest.mark.asyncio
async def test_signup_refusals(sctx, shopify, tmp_path):
    await _ready_to_publish(sctx, tmp_path)          # not published
    for email in ("nope", 'a"b@test.com', "x" * 250 + "@t.co"):
        with pytest.raises(ValidationError):
            await book_shopify.signup(sctx, email=email, handle="evening")
    with pytest.raises(NotFoundError):
        await book_shopify.signup(sctx, email="a@test.com", handle="evening")
    assert not [op for op, _ in shopify.calls if op.startswith("BookCustomer")]


# ------------------------------------------------------------------ API

import io  # noqa: E402

from fastapi import UploadFile  # noqa: E402

from db.social_engine import jobs as jobs_db  # noqa: E402
from routes.social_engine import founder_books as book_routes  # noqa: E402
from services.social_engine.errors import RateLimited  # noqa: E402
from services.social_engine.jobs.queue import enqueue  # noqa: E402
from services.social_engine.settings import save_settings  # noqa: E402

SHOP = "bioluxe-test.myshopify.com"


def _upload(name: str, data: bytes) -> UploadFile:
    return UploadFile(file=io.BytesIO(data), filename=name, size=len(data))


@pytest.mark.asyncio
async def test_create_plans_and_refuses_twice(sctx):
    note = await scripts_db.save_note(sctx.store_id, "", NOTE)
    out = await book_routes.create_free_book(book_routes.CreateRequest(
        title_idea="Evening reset", direction="gentle evenings", note_ids=[note["id"]], chapters=4))
    book = out["book"]
    assert book["status"] == "planning" and book["chapters_count"] == 4 and book["note_ids"] == [note["id"]]
    jobs = await jobs_db.list_jobs(store_id=sctx.store_id, job_type="founder.book_plan", correlation_id=book["id"])
    assert len(jobs) == 1
    with pytest.raises(ValidationError):
        await book_routes.plan_free_book(book["id"], book_routes.StepRequest())
    with pytest.raises(ValidationError):
        await book_routes.create_free_book(book_routes.CreateRequest(title_idea="x", chapters=99))


@pytest.mark.asyncio
async def test_ready_made_upload_and_size_limit(sctx):
    out = await book_routes.create_ready_book(title="7-Night Wind-Down Plan", subtitle="", blurb="Sleep better.",
                                              pdf=_upload("plan.pdf", b"%PDF-1.4 x"), cover=_upload("c.png", b"\x89PNG x"), store_id="")
    book = out["book"]
    assert book["kind"] == "ready" and book["status"] == "ready" and book["handle"] == "7-night-wind-down-plan"
    assert Path(book["pdf_path"]).read_bytes().startswith(b"%PDF") and Path(book["cover_path"]).is_file()
    with pytest.raises(ValidationError):
        await book_routes.create_ready_book(title="Not a pdf", subtitle="", blurb="b", pdf=_upload("x.pdf", b"hello"), cover=None, store_id="")
    await save_settings(sctx.store_id, {"founder_books": {"upload_max_mb": 1}})
    with pytest.raises(ValidationError):
        await book_routes.create_ready_book(title="Big", subtitle="", blurb="b",
                                            pdf=_upload("big.pdf", b"%PDF" + b"0" * (1024 * 1024 + 1)), cover=None, store_id="")
    assert [b["title"] for b in (await book_routes.list_free_books())["books"]] == ["7-Night Wind-Down Plan"]


@pytest.mark.asyncio
async def test_edit_refused_while_writing(sctx):
    book_id = await _book(sctx, status="writing", outline=_plan()["outline"])
    await enqueue("founder.book_write", {"book_id": book_id}, store_id=sctx.store_id, correlation_id=book_id)
    edit = book_routes.EditRequest(title="T", subtitle="", blurb="b", outline=_plan()["outline"],
                                   chapters=[{"title": "Chapter 1", "body": "x"}, {"title": "Chapter 2", "body": "y"}])
    with pytest.raises(ValidationError):
        await book_routes.edit_free_book(book_id, edit)


@pytest.mark.asyncio
async def test_edit_recomputes_warnings(sctx):
    book_id = await _book(sctx, **_written(warnings=["old"]))
    edit = book_routes.EditRequest(title="T", subtitle="", blurb="b", outline=_plan()["outline"],
                                   chapters=[{"title": "Chapter 1", "body": "This mat cures insomnia."},
                                             {"title": "Chapter 2", "body": "fine"}])
    assert (await book_routes.edit_free_book(book_id, edit))["book"]["warnings"]
    edit.chapters[0].body = "I like lying on it."
    book = (await book_routes.edit_free_book(book_id, edit))["book"]
    assert book["warnings"] == [] and book["status"] == "written"


@pytest.mark.asyncio
async def test_signup_route_honeypot_and_rate_limit(sctx, monkeypatch):
    calls = []

    async def _signup(sctx, *, email, handle):
        calls.append(email)
        return "https://cdn.test/book.pdf"

    monkeypatch.setattr(book_routes.book_shopify, "signup", _signup)
    book_routes._SIGNUPS.clear()
    bot = await book_routes.free_book_signup(book_routes.SignupRequest(shop=SHOP, email="a@b.co", handle="x", website="spam"),
                                             x_client_ip="1.1.1.1")
    assert bot == {"ok": True, "url": ""} and calls == []
    await save_settings(sctx.store_id, {"founder_books": {"signup_per_ip_per_hour": 2}})
    for _ in range(2):
        out = await book_routes.free_book_signup(book_routes.SignupRequest(shop=SHOP, email="a@b.co", handle="x"),
                                                 x_client_ip="1.1.1.1")
        assert out == {"ok": True, "url": "https://cdn.test/book.pdf"}
    with pytest.raises(RateLimited):
        await book_routes.free_book_signup(book_routes.SignupRequest(shop=SHOP, email="c@b.co", handle="x"), x_client_ip="1.1.1.1")
    await book_routes.free_book_signup(book_routes.SignupRequest(shop=SHOP, email="c@b.co", handle="x"), x_client_ip="2.2.2.2")
    with pytest.raises(NotFoundError):
        await book_routes.free_book_signup(book_routes.SignupRequest(shop="other.myshopify.com", email="c@b.co", handle="x"),
                                           x_client_ip="3.3.3.3")
    assert len(calls) == 3


@pytest.mark.asyncio
async def test_stuck_writing_shows_failed(sctx):
    book_id = await _book(sctx, status="writing", outline=_plan()["outline"])
    book = (await book_routes.get_free_book(book_id))["book"]
    assert book["status"] == "failed" and book["error"] == books.STOPPED
    assert (await books_db.get_book(sctx.store_id, book_id))["status"] == "failed"


@pytest.mark.asyncio
async def test_cover_uses_chosen_image_model(sctx, monkeypatch):
    seen = []

    async def _art(sctx, book_id, extra="", model_id=""):
        seen.append(model_id)
        return await books_db.get_book(sctx.store_id, book_id)

    monkeypatch.setattr(book_routes.book_render, "make_cover_art", _art)
    book_id = await _book(sctx, **_written())
    await book_routes.cover_free_book(book_id, book_routes.CoverRequest(prompt="linen", model_id="m1"))
    assert seen == ["m1"]


@pytest.mark.asyncio
async def test_ready_book_cover_from_art(sctx, monkeypatch, fake_chrome):
    await models_db.upsert_model({"store_id": sctx.store_id, "name": "grok-image", "provider": "grok",
                                  "model_type": "image", "model_name": "grok-image", "api_key": "k",
                                  "endpoint": "", "extra_json": "{}", "priority": 0, "is_active": 1})

    class _Grok:
        async def generate_images(self, prompt, count=1, **_):
            return ["https://img.test/cover.jpg"]

    monkeypatch.setattr(book_render, "get_image_provider", lambda record: _Grok())
    se_http.TRANSPORT_OVERRIDES["cdn"] = httpx.MockTransport(
        lambda request: httpx.Response(200, content=b"\xff\xd8jpeg", headers={"content-type": "image/jpeg"}))
    book_id = await books_db.create_book(sctx.store_id, {"kind": "ready", "status": "ready", "title": "Wind-Down"})
    book = await book_render.make_cover_art(sctx, book_id, "")
    assert book["cover_path"].endswith("cover.png") and Path(book["cover_path"]).is_file()
    assert any("--screenshot=" in " ".join(a) for a in fake_chrome)


@pytest.mark.asyncio
async def test_publish_rebuilds_written_pdf_first(sctx, monkeypatch):
    order = []

    async def _pdf(sctx, book_id):
        order.append("pdf")

    async def _publish(sctx, book_id):
        order.append("publish")
        return {"id": book_id}

    monkeypatch.setattr(book_routes.book_render, "build_pdf", _pdf)
    monkeypatch.setattr(book_routes.book_shopify, "publish_book", _publish)
    written = await _book(sctx, **_written())
    ready = await books_db.create_book(sctx.store_id, {"kind": "ready", "status": "ready", "title": "Ready one"})
    await book_routes.publish_free_book(written)
    await book_routes.publish_free_book(ready)
    assert order == ["pdf", "publish", "publish"]


@pytest.mark.asyncio
async def test_second_book_right_after_the_first(sctx, shopify, tmp_path):
    """A new customer is found again at once (Shopify's search index lags; the direct lookup doesn't)."""
    first = await book_shopify.publish_book(sctx, await _ready_to_publish(sctx, tmp_path, "evening"))
    second = await book_shopify.publish_book(sctx, await _ready_to_publish(sctx, tmp_path, "morning"))
    assert await book_shopify.signup(sctx, email="new@test.com", handle="evening") == first["pdf_url"]
    assert await book_shopify.signup(sctx, email="new@test.com", handle="morning") == second["pdf_url"]
    assert len(shopify.ops("BookCustomerCreate")) == 1
    assert shopify.ops("BookCustomerTags")[0]["tags"] == ["newsletter", "free-book", "book-morning"]


@pytest.mark.asyncio
async def test_rewrite_in_unfinished_book_stays_planned(sctx):
    """The API marks the book 'writing' before the job runs; a one-chapter rewrite must not leave it 'failed'."""
    book_id = await _book(sctx, status="writing", outline=_plan()["outline"])
    FakeLLM({"body": "Only the first."}).install()
    book = await books.rewrite_chapter(sctx, book_id, 0, "")
    assert book["status"] == "planned" and [c["body"] for c in book["chapters"]] == ["Only the first.", ""]


@pytest.mark.asyncio
async def test_ready_made_pdf_named_after_the_book(sctx):
    out = await book_routes.create_ready_book(title="The 7-Night Wind-Down Plan", subtitle="", blurb="b",
                                              pdf=_upload("upload.pdf", b"%PDF-1.4 x"), cover=None, store_id="")
    assert Path(out["book"]["pdf_path"]).name == "the-7-night-wind-down-plan.pdf"
