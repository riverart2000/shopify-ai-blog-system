"""Tests for the server-core audit fixes (scheduler, models, publish, schedule API, reviews)."""
from __future__ import annotations

import os
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import pytest
import pytest_asyncio

sys.path.insert(0, str(Path(__file__).parent))
os.environ.setdefault("SESSION_SECRET", "test-secret-key-for-pytest")

import db
import state
from config import AppConfig, LoggingConfig, ServerConfig

SID = "core-store"
API_KEY = "core-test-key"
HEADERS = {"x-api-key": API_KEY}


@pytest_asyncio.fixture
async def core_db(tmp_path, monkeypatch):
    previous_path, previous_config = db.get_db_path(), state.config
    db.set_db_path(str(tmp_path / "core.db"))
    await db.init_db()
    await db.upsert_store({
        "id": SID, "name": "Core Store", "myshopify_domain": "core-store.myshopify.com",
        "client_id": "cid", "client_secret": "csec", "default_blog_handle": "news",
        "default_author": "Team", "sort_order": 0,
    })
    state.config = AppConfig(
        server=ServerConfig(host="127.0.0.1", port=8000, mode="debug"),
        logging=LoggingConfig(file_path=str(tmp_path / "test.log"), max_bytes=1024, backup_count=1),
    )
    monkeypatch.setenv("AI_BLOG_BACKEND_API_KEY", API_KEY)
    monkeypatch.setenv("AI_BLOG_BACKEND_STORE_ID", SID)
    yield SID
    db.set_db_path(previous_path)
    state.config = previous_config


@pytest_asyncio.fixture
async def client(core_db):
    from main import app

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
        yield c


async def _add_prompt(prompt_id: str = "p1") -> None:
    await db.upsert_prompt({"id": prompt_id, "store_id": SID, "name": "Prompt", "text": "Write a post.", "sort_order": 0})


async def _add_job(**overrides) -> dict:
    job = {
        "id": "job-1", "store_id": SID, "name": "Job", "prompt_id": "p1", "blog_handle": "",
        "author": "", "cron_expr": "0 9 * * *", "timezone": "UTC", "is_active": 1, "next_run_at": 1,
    }
    job.update(overrides)
    await db.upsert_job(dict(job))
    return job


# ── 1. Scheduler ─────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_job_with_deleted_prompt_advances_and_keeps_the_title(core_db):
    import scheduler

    await db.add_titles(SID, [{"title": "A Pooled Title About Tea"}])
    job = await _add_job(prompt_id="deleted-prompt")

    with patch("scheduler.blog_scope.get_blog_options", new_callable=AsyncMock, return_value=[]), \
         patch("scheduler.publish_service.run", new_callable=AsyncMock) as publish_mock:
        await scheduler._process_job(job)

    publish_mock.assert_not_awaited()
    assert await db.get_due_jobs() == []
    assert await db.count_title_pool(SID) == 1


# ── 10. Config ───────────────────────────────────────────────────────────────

def test_load_config_needs_only_server_and_logging(tmp_path, monkeypatch):
    import json

    from config import load_config

    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.delenv("GROK_API_KEY", raising=False)
    path = tmp_path / "config.json"
    path.write_text(json.dumps({
        "server": {"host": "127.0.0.1", "port": 4000, "mode": "production"},
        "logging": {"file_path": "logs/app.log", "max_bytes": 1000, "backup_count": 1},
        # Leftover provider settings in an old file must not stop startup.
        "deepseek": {"api_key_env": "DEEPSEEK_API_KEY"},
    }))

    cfg = load_config(str(path))

    assert (cfg.server.port, cfg.server.is_debug, cfg.logging.backup_count) == (4000, False, 1)


# ── 2 + 5. Models ────────────────────────────────────────────────────────────

def _model(**overrides) -> dict:
    model = {
        "id": "m1", "store_id": SID, "name": "Writer", "provider": "deepseek", "model_type": "text",
        "model_name": "deepseek-chat", "api_key": "sk-stored", "endpoint": "", "extra_json": "{}",
        "priority": 0, "is_active": 1,
    }
    model.update(overrides)
    return model


@pytest.mark.asyncio
async def test_saving_a_model_with_a_blank_key_keeps_the_stored_key(core_db):
    await db.upsert_model(_model())

    await db.upsert_model(_model(api_key="", priority=5))
    assert (await db.get_model("m1"))["api_key"] == "sk-stored"
    assert (await db.get_model("m1"))["priority"] == 5

    await db.upsert_model(_model(api_key="sk-new"))
    assert (await db.get_model("m1"))["api_key"] == "sk-new"


@pytest.mark.asyncio
async def test_model_lists_never_return_the_api_key(client):
    await db.upsert_model(_model())
    await db.upsert_model(_model(id="m2", name="Env Writer", api_key=""))

    models = (await client.get("/api/models", headers=HEADERS)).json()["models"]
    init_models = (await client.get("/api/init", headers=HEADERS)).json()["models"]

    assert {m["id"]: m["api_key_set"] for m in models} == {"m1": True, "m2": False}
    assert {m["id"]: m["api_key_set"] for m in init_models} == {"m1": True, "m2": False}
    assert all("api_key" not in m for m in models + init_models)


# ── 3. Blog handle fallback ──────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_unknown_blog_handle_records_the_blog_that_was_really_used(core_db):
    import shopify_client
    from config import StoreConfig

    store = StoreConfig.from_row(await db.get_store(SID))
    blogs = [shopify_client.ShopifyBlog(id=11, handle="news", title="News")]

    with patch("shopify_client.fetch_blogs", new_callable=AsyncMock, return_value=blogs), \
         patch("shopify_client._get_token", new_callable=AsyncMock, return_value="token"), \
         patch("shopify_client._post", new_callable=AsyncMock,
               return_value={"article": {"id": 987, "handle": "guide-post"}}) as post_mock:
        result = await shopify_client.publish_article(
            store=store, blog_handle="inside-the-products", title="Guide", content_html="<p>Body</p>",
            summary="Summary", keywords=[], hashtags=[], author="Team", image_url_list=[],
        )

    assert "/blogs/11/articles.json" in post_mock.await_args.args[1]
    assert result.blog_handle == "news"
    assert result.article_url.endswith("/blogs/news/guide-post")


# ── 4. Schedule API timezone ─────────────────────────────────────────────────

def _job_payload(**overrides) -> dict:
    payload = {"name": "Daily", "prompt_id": "p1", "cron_expr": "0 9 * * *", "timezone": "Asia/Tokyo"}
    payload.update(overrides)
    return payload


@pytest.mark.asyncio
async def test_schedule_save_and_toggle_use_the_job_timezone(client):
    from services.schedule_time import get_next_run_at

    await _add_prompt()
    saved = await client.post("/api/schedule/save", json=_job_payload(), headers=HEADERS)
    job_id = saved.json()["job_id"]
    expected = get_next_run_at("0 9 * * *", "Asia/Tokyo")
    assert (await db.get_scheduled_jobs(SID))[0]["next_run_at"] == expected

    await db.update_job_run_times(job_id, 0, 1)
    await client.post("/api/schedule/toggle", json={"job_id": job_id, "is_active": True}, headers=HEADERS)
    assert (await db.get_scheduled_jobs(SID))[0]["next_run_at"] == expected


@pytest.mark.asyncio
async def test_schedule_save_rejects_an_unknown_timezone(client):
    await _add_prompt()
    response = await client.post("/api/schedule/save", json=_job_payload(timezone="Not/AZone"), headers=HEADERS)

    assert response.status_code == 400
    assert await db.get_scheduled_jobs(SID) == []


# ── Stores list, and the two session-page helpers under /api/ ────────────────

@pytest.mark.asyncio
async def test_api_stores_leaves_out_brand_rows_without_a_shopify_domain(client):
    await db.upsert_store({
        "id": "brand-only", "name": "A Brand", "myshopify_domain": "", "client_id": "", "client_secret": "",
        "default_blog_handle": "news", "default_author": "", "sort_order": 1,
    })

    stores = (await client.get("/api/stores", headers=HEADERS)).json()["stores"]

    assert [s["id"] for s in stores] == [SID]


@pytest.mark.asyncio
async def test_blog_and_product_lists_need_a_login_for_that_store(client):
    import base64
    import json

    import itsdangerous

    def cookie(store_id: str) -> dict:
        payload = base64.b64encode(json.dumps({"authenticated": True, "store_id": store_id}).encode()).decode()
        signed = itsdangerous.TimestampSigner(os.environ["SESSION_SECRET"]).sign(payload).decode()
        return {"Cookie": f"aiblog_session={signed}"}

    with patch("shopify_client.fetch_blogs", new_callable=AsyncMock, return_value=[]) as blogs_mock, \
         patch("shopify_client.fetch_products", new_callable=AsyncMock, return_value=[]) as products_mock:
        for path in (f"/api/blogs/{SID}", f"/api/products/{SID}"):
            assert (await client.get(path)).status_code == 401
            assert (await client.get(path, headers=cookie("another-store"))).status_code == 401
        blogs_mock.assert_not_awaited()
        products_mock.assert_not_awaited()

        assert (await client.get(f"/api/blogs/{SID}", headers=cookie(SID))).json() == {"blogs": []}
        assert (await client.get(f"/api/products/{SID}", headers=cookie(SID))).json() == {"products": []}


# ── 6. Manual publish ────────────────────────────────────────────────────────

IMAGES = ["https://img.example.com/a.png", "https://img.example.com/b.png", "https://img.example.com/c.png"]
BODY = "Useful content about tea. " * 80


def _publish_mocks(module: str):
    """Patch everything a manual publish route calls outside this process."""
    return (
        patch(f"{module}.review_draft", new_callable=AsyncMock, return_value=SimpleNamespace(publish_blocked=False)),
        patch(f"{module}.internal_links.build_internal_links", new_callable=AsyncMock, return_value=[]),
        patch(f"{module}.logo_service.stamp_photo", new_callable=AsyncMock, return_value="data:image/jpeg;base64,cGhvdG8="),
        patch(f"{module}.logo_service.stamp_infographic", new_callable=AsyncMock, return_value="data:image/jpeg;base64,aW5mbw=="),
        patch(f"{module}.logo_service.stamp_pin", new_callable=AsyncMock, return_value=""),
        patch(f"{module}.shopify_client.publish_article", new_callable=AsyncMock, return_value=SimpleNamespace(
            article_url="https://core-store.com/blogs/news/guide", article_id="987", blog_handle="news",
        )),
    )


def _session_cookie(store_id: str) -> dict:
    import base64
    import json

    import itsdangerous

    payload = base64.b64encode(json.dumps({"authenticated": True, "store_id": store_id}).encode()).decode()
    signed = itsdangerous.TimestampSigner(os.environ["SESSION_SECRET"]).sign(payload).decode()
    return {"Cookie": f"aiblog_session={signed}"}


@pytest.mark.asyncio
async def test_api_publish_logs_the_body_and_stamps_only_the_featured_image(client):
    review, links, stamp_photo, stamp_info, stamp_pin, publish = _publish_mocks("routes.api")
    with review, links, stamp_photo as photo_mock, stamp_info as info_mock, stamp_pin, publish as publish_mock:
        response = await client.post("/api/publish/article", headers=HEADERS, json={
            "title": "Guide Title", "summary": "Guide summary", "content": BODY, "blog_handle": "news",
            "image_urls": IMAGES, "image_types": ["hero_photo", "infographic", "step_card"],
            "selected_image_index": 1,
        })

    assert response.status_code == 200
    assert (await db.get_recent_generations(store_id=SID))[0]["content_text"] == BODY
    assert photo_mock.await_count + info_mock.await_count == 1
    assert info_mock.await_args.args[0] == IMAGES[1]
    kwargs = publish_mock.await_args.kwargs
    assert kwargs["image_url_list"] == [IMAGES[1], IMAGES[0], IMAGES[2]]
    assert kwargs["featured_image_url"] == "data:image/jpeg;base64,aW5mbw=="


@pytest.mark.asyncio
async def test_session_publish_logs_the_body_and_stamps_only_the_featured_image(client):
    import json

    review, links, stamp_photo, stamp_info, stamp_pin, publish = _publish_mocks("routes.generate")
    with review, links, stamp_photo as photo_mock, stamp_info as info_mock, stamp_pin, publish as publish_mock:
        response = await client.post("/publish", headers=_session_cookie(SID), data={
            "prompt_id": "custom", "prompt_text": "Write a post.", "blog_handle": "news", "author": "Team",
            "title": "Guide Title", "summary": "Guide summary", "content": BODY,
            "image_urls_json": json.dumps(IMAGES),
            "image_types_json": json.dumps(["hero_photo", "infographic", "step_card"]),
            "selected_image_index": "0",
        })

    assert response.status_code == 200
    assert (await db.get_recent_generations(store_id=SID))[0]["content_text"] == BODY
    assert photo_mock.await_count + info_mock.await_count == 1
    assert photo_mock.await_args.args[0] == IMAGES[0]
    kwargs = publish_mock.await_args.kwargs
    assert kwargs["image_url_list"] == IMAGES
    assert kwargs["featured_image_url"] == "data:image/jpeg;base64,cGhvdG8="


def test_product_handle_from_url_ignores_query_fragment_and_trailing_slash():
    from shopify_client import product_handle_from_url

    assert product_handle_from_url("https://shop.com/products/red-mug?variant=123&utm_source=x") == "red-mug"
    assert product_handle_from_url("https://shop.com/products/red-mug/#reviews") == "red-mug"
    assert product_handle_from_url(" https://shop.com/products/red-mug ") == "red-mug"
    assert product_handle_from_url("") == ""


# ── 8. Reserved titles ───────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_a_title_can_only_be_reserved_once(core_db):
    await db.add_titles(SID, [{"title": "A Pooled Title About Tea"}])
    title_id = (await db.get_title_pool(SID))[0]["id"]

    assert await db.reserve_title(title_id) is True
    assert await db.reserve_title(title_id) is False


@pytest.mark.asyncio
async def test_a_failed_generation_puts_the_title_back(core_db):
    from providers import AllModelsFailedError
    from services import publish_service

    await db.add_titles(SID, [{"title": "A Pooled Title About Tea"}])

    with patch("services.publish_service.llm_service.generate_text", new_callable=AsyncMock,
               side_effect=AllModelsFailedError([("m", "down")])):
        with pytest.raises(AllModelsFailedError):
            await publish_service.run(SID, "Write a post.", "news", "Team")

    assert await db.count_title_pool(SID) == 1


@pytest.mark.asyncio
async def test_a_draft_blocked_by_quality_does_not_put_the_title_back(core_db):
    from services import publish_service
    from services.quality_service import QualityGateError

    await db.add_titles(SID, [{"title": "A Pooled Title About Tea"}])
    thin = {"title": "Bad", "summary": "Too short.", "content": "Tiny post.", "keywords": [], "hashtags": []}

    with patch("services.publish_service.llm_service.generate_text", new_callable=AsyncMock, return_value=thin), \
         patch("services.publish_service.image_service.generate_images", new_callable=AsyncMock, return_value=[]):
        with pytest.raises(QualityGateError):
            await publish_service.run(SID, "Write a post.", "news", "Team")

    assert await db.count_title_pool(SID) == 0


@pytest.mark.asyncio
async def test_a_published_title_is_never_released(core_db):
    await db.add_titles(SID, [{"title": "A Pooled Title About Tea"}])
    title_id = (await db.get_title_pool(SID))[0]["id"]
    await db.mark_title_published(title_id)

    await db.release_title(title_id)

    assert await db.count_title_pool(SID) == 0


@pytest.mark.asyncio
async def test_a_failed_app_draft_puts_the_title_back(client):
    from providers import AllModelsFailedError

    await db.add_titles(SID, [{"title": "A Pooled Title About Tea"}])

    with patch("routes.api.llm_service.generate_text", new_callable=AsyncMock,
               side_effect=AllModelsFailedError([("m", "down")])):
        response = await client.post(
            "/api/generate/draft", headers=HEADERS, json={"custom_prompt": "Write a post.", "blog_handle": "news"},
        )

    assert response.status_code == 502
    assert await db.count_title_pool(SID) == 1


# ── 9. Quality history ───────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_a_blocked_draft_is_not_a_previous_post(core_db):
    from services.quality_service import review_draft

    draft = {"title": "Green Tea Brewing Guide For Beginners", "summary": "How to brew green tea well.", "content": BODY}
    await db.log_generation(
        SID, "Core Store", "news", "p1", "prompt", draft["title"], draft["summary"],
        content_text=draft["content"], keywords=[], hashtags=[], image_count=0, status="blocked_quality",
    )

    report = await review_draft(store_id=SID, **draft)
    checks = {check.key: check.status for check in report.checks}

    assert checks["title_originality"] == "pass"
    assert checks["internal_duplication"] == "pass"

    await db.log_generation(
        SID, "Core Store", "news", "p1", "prompt", draft["title"], draft["summary"],
        content_text=draft["content"], keywords=[], hashtags=[], image_count=0, status="published",
    )
    report = await review_draft(store_id=SID, **draft)
    assert {check.key: check.status for check in report.checks}["title_originality"] == "fail"
