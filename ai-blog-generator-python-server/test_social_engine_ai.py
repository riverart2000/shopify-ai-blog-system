"""Social Engine AI layer: LLM router, captions, guards, review, decisions, UTM.

Unit tests never touch the real model: every HTTP call goes through a fake
transport in `TRANSPORT_OVERRIDES["llm"]`. Set SOCIAL_ENGINE_LIVE_LLM=1 to run
the live test against the local Gemma server.
"""
from __future__ import annotations

import json
import logging
import os
import re

import httpx
import pytest
import pytest_asyncio
from pydantic import BaseModel

import db
from db.social_engine import observability
from services.social_engine import http as se_http
from services.social_engine.ai import decisions
from services.social_engine.ai.base import (
    CaptionChannel, CaptionRequest, CaptionResult, ChannelCaption, LLMRequest,
)
from services.social_engine.ai.captions import generate_captions, template_captions
from services.social_engine.ai.guard import check_captions
from services.social_engine.ai.llm import OpenAICompatibleProvider, check_llm, get_router
from services.social_engine.ai.review import review_post
from services.social_engine.ai.text import (
    EMOJI_RE, HASHTAG_RE, URL_RE, extract_json, measure_for, normalise_hashtag, strip_reasoning, x_length,
)
from services.social_engine.context import load_store_context
from services.social_engine.errors import ExternalServiceError, ValidationError
from services.social_engine.models import PROVIDER_PROFILES, profile_for
from services.social_engine.settings import AISettings, UtmSettings, save_settings
from services.social_engine.utm import slugify, tracked_url

MAGNESIUM = {
    "product_id": "8001", "handle": "magnesium-glycinate", "title": "Magnesium Glycinate 400mg",
    "description": "<p>400mg of elemental magnesium per serving in the gentle bisglycinate form. Magnesium "
                   "contributes to a reduction of tiredness and fatigue. Vegan capsules, made in the UK.</p>",
    "product_type": "Supplement", "vendor": "BioluxeLab",
    "tags": ["magnesium", "evening ritual", "no-social-ads"],
    "collections": [{"id": "gid://shopify/Collection/11", "title": "Sleep & Recovery"}],
    "price_min": 24.99, "price_max": 24.99, "compare_at_max": None, "on_sale": False, "discount_pct": 0,
    "available": True, "url": "https://bioluxelab.com/products/magnesium-glycinate",
}
PRODUCT_URL = "https://bioluxelab.com/products/magnesium-glycinate?utm_source=social&utm_medium=social"


# ---------------------------------------------------------------------------
# Fake model server
# ---------------------------------------------------------------------------

def chat_response(content: str, *, model: str = "gemma-4-31b-it-8bit", finish: str = "stop") -> httpx.Response:
    return httpx.Response(200, json={
        "model": model,
        "choices": [{"index": 0, "message": {"role": "assistant", "content": content}, "finish_reason": finish}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 20},
    })


class FakeLLM:
    """Replies in order (the last reply repeats); records every request."""

    def __init__(self, *replies) -> None:
        self.replies = list(replies)
        self.requests: list[httpx.Request] = []
        self.bodies: list[dict] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        body = json.loads(request.content or b"{}") if request.method == "POST" else {}
        self.bodies.append(body)
        reply = self.replies[min(len(self.requests) - 1, len(self.replies) - 1)]
        if callable(reply) and not isinstance(reply, httpx.Response):
            reply = reply(request, body)
        if isinstance(reply, Exception):
            raise reply
        if isinstance(reply, httpx.Response):
            return reply
        return chat_response(reply if isinstance(reply, str) else json.dumps(reply))

    def install(self) -> "FakeLLM":
        se_http.TRANSPORT_OVERRIDES["llm"] = httpx.MockTransport(self)
        return self

    def prompt(self, index: int = -1) -> str:
        return self.bodies[index]["messages"][-1]["content"]


@pytest.fixture(autouse=True)
def _fast_retries(monkeypatch):
    monkeypatch.setattr(se_http.ServiceClient, "_sleep_for", lambda self, attempt, response: 0.0)


@pytest_asyncio.fixture
async def sctx(se_db):
    return await load_store_context(se_db, correlation_id="post_test")


def caption_request(providers: list[str], **kwargs) -> CaptionRequest:
    channels = kwargs.pop("channels", None) or [
        CaptionChannel(channel_id=f"ch_{provider}", provider=provider, link_url=PRODUCT_URL) for provider in providers
    ]
    return CaptionRequest(
        store_id="store_1", content_type=kwargs.pop("content_type", "single_product"),
        products=kwargs.pop("products", [MAGNESIUM]), channels=channels, correlation_id="post_test", **kwargs,
    )


def good_caption_payload(**channels) -> dict:
    return {
        "headline": "A calm evening ritual", "subheadline": "Gentle magnesium glycinate", "cta": "Shop the range",
        "hook": "Your evening, simplified", "alt_text": "Magnesium Glycinate 400mg capsules",
        "base_caption": "Magnesium contributes to a reduction of tiredness and fatigue. 🌙",
        "hashtags": ["MagnesiumGlycinate", "EveningRitual"],
        "channels": {key: {"caption": value} for key, value in channels.items()},
    }


# ---------------------------------------------------------------------------
# Provider
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_provider_request_shape_json_mode_and_auth_only_with_key(se_db):
    fake = FakeLLM('{"ok": true}').install()
    provider = OpenAICompatibleProvider("http://gemma.test/v1", "gemma-x", timeout=30)
    response = await provider.complete(
        LLMRequest(system="sys", prompt="hello", temperature=0.2, max_tokens=99),
        se_http.CallContext(store_id=se_db, correlation_id="c-shape"), operation="llm.test",
    )
    request, body = fake.requests[0], fake.bodies[0]
    assert request.url.path == "/v1/chat/completions" and "authorization" not in request.headers
    assert body["model"] == "gemma-x" and body["response_format"] == {"type": "json_object"}
    assert body["messages"] == [{"role": "system", "content": "sys"}, {"role": "user", "content": "hello"}]
    assert body["temperature"] == 0.2 and body["max_tokens"] == 99
    assert response.text == '{"ok": true}' and response.provider == "gemma" and response.usage["completion_tokens"] == 20
    ledger = await observability.list_api_calls(correlation_id="c-shape")
    assert ledger[0]["service"] == "llm" and ledger[0]["operation"] == "llm.test"

    keyed = OpenAICompatibleProvider("http://gemma.test/v1", "gemma-x", api_key="secret-key")
    await keyed.complete(LLMRequest(prompt="hi", json_mode=False), se_http.CallContext())
    assert fake.requests[1].headers["authorization"] == "Bearer secret-key"
    assert "response_format" not in fake.bodies[1]


@pytest.mark.asyncio
async def test_local_gemma_asks_for_json_in_words_so_the_drafter_can_run(se_db):
    """oMLX's JSON grammar switches off Gemma's speed-up drafter, so by default the prompt asks for JSON instead."""
    from services.social_engine.ai.llm import _JSON_ONLY_SUFFIX, primary_provider

    fake = FakeLLM('{"ok": true}').install()
    await primary_provider(AISettings()).complete(LLMRequest(system="sys", prompt="hello"), se_http.CallContext())
    body = fake.bodies[0]
    assert "response_format" not in body and body["messages"][-1]["content"] == "hello" + _JSON_ONLY_SUFFIX
    assert body["chat_template_kwargs"] == {"enable_thinking": False}

    small = primary_provider(AISettings(thinking_tokens=1000)).build_payload(LLMRequest(prompt="hello", max_tokens=32))
    assert small["max_tokens"] == 1032  # the answer's limit plus room to think

    await primary_provider(AISettings(strict_json=True)).complete(LLMRequest(prompt="hello"), se_http.CallContext())
    assert fake.bodies[1]["response_format"] == {"type": "json_object"}
    assert fake.bodies[1]["messages"][-1]["content"] == "hello"


@pytest.mark.asyncio
async def test_provider_sends_vision_images_as_data_uri_parts(se_db, tmp_path):
    from PIL import Image

    image_path = tmp_path / "creative.png"
    Image.new("RGB", (2000, 1200), (40, 87, 70)).save(image_path)
    fake = FakeLLM('{"product_visible": true}').install()
    provider = OpenAICompatibleProvider("http://gemma.test/v1", "vision-model")
    await provider.complete(LLMRequest(prompt="look", images=[str(image_path)]), se_http.CallContext())
    content = fake.bodies[0]["messages"][-1]["content"]
    assert content[0] == {"type": "text", "text": "look"}
    assert content[1]["type"] == "image_url" and content[1]["image_url"]["url"].startswith("data:image/jpeg;base64,")
    ledger = await observability.list_api_calls(service="llm")
    assert "base64," not in ledger[0]["request_excerpt"]   # image data is redacted from the ledger


@pytest.mark.asyncio
async def test_think_tags_and_fences_are_stripped(se_db):
    FakeLLM('<think>Plan: be brief.</think>\n```json\n{"a": 1,}\n```').install()
    provider = OpenAICompatibleProvider("http://gemma.test/v1", "gemma-x")
    response = await provider.complete(LLMRequest(prompt="x"), se_http.CallContext())
    assert "<think>" not in response.text and extract_json(response.text) == {"a": 1}
    assert strip_reasoning("reasoning…</think>{\"b\": 2}") == '{"b": 2}'
    assert extract_json('Sure! Here [is] it: {"x": "a}b", "y": [1, 2]} hope that helps') == {"x": "a}b", "y": [1, 2]}
    with pytest.raises(ValueError):
        extract_json("no json here")
    # Qwen4 quoting a caption without escaping the quotes (a real review reply).
    quoted = '{"score": 9, "issues": ["omits the line ("New here? 10% off") on Threads"], "summary": "Clean."}'
    assert extract_json(quoted) == {"score": 9, "issues": ['omits the line ("New here? 10% off") on Threads'],
                                    "summary": "Clean."}


# ---------------------------------------------------------------------------
# Router
# ---------------------------------------------------------------------------

async def _register_fallback(sctx, monkeypatch, reply):
    """A Models-page fallback whose provider is monkeypatched — no paid call is made."""
    import providers

    await db.upsert_model({
        "id": "m-opus", "store_id": "store_1", "name": "Claude Opus (Replicate)", "provider": "replicate",
        "model_type": "text", "model_name": "anthropic/claude-opus", "api_key": "", "endpoint": "",
        "extra_json": "{}", "priority": 0, "is_active": 1,
    })
    sctx.settings.ai.fallback_model_id = "m-opus"
    calls: list[str] = []

    class _FakeTextProvider:
        def __init__(self, model):
            self.model = model

        async def generate_raw(self, prompt: str, system_prompt: str = "") -> str:
            calls.append(prompt)
            if isinstance(reply, Exception):
                raise reply
            return reply

    monkeypatch.setattr(providers, "get_text_provider", lambda record: _FakeTextProvider(record))
    return calls


@pytest.mark.asyncio
async def test_router_falls_back_to_registry_model_when_gemma_is_unreachable(sctx, monkeypatch):
    fake = FakeLLM(httpx.ConnectError("refused")).install()
    calls = await _register_fallback(sctx, monkeypatch, '{"answer": "from fallback"}')
    router = get_router(sctx)
    response, used_fallback = await router.complete_with_meta(
        "captions", LLMRequest(prompt="hi"), ctx=sctx.call_context("c-fb"),
    )
    assert used_fallback and response.provider == "registry" and response.model == "anthropic/claude-opus"
    assert len(fake.requests) == 2 and len(calls) == 1   # Gemma retried once (local, free); fallback once
    assert "Return only one valid JSON object" in calls[0]
    ledger = await observability.list_api_calls(correlation_id="c-fb")
    assert [(row["url_path"].startswith("registry/"), row["ok"]) for row in ledger] == [(True, 1), (False, 0), (False, 0)]


@pytest.mark.asyncio
async def test_router_error_names_both_failures(sctx, monkeypatch):
    from providers import ProviderError

    FakeLLM(httpx.ConnectError("refused")).install()
    await _register_fallback(sctx, monkeypatch, ProviderError("Replicate API token is not configured", retryable=False))
    with pytest.raises(ExternalServiceError) as info:
        await get_router(sctx).complete("captions", LLMRequest(prompt="hi"), ctx=sctx.call_context())
    message = info.value.message
    assert "gemma (gemma-4-31b-it-8bit)" in message and "ConnectError" in message
    assert "registry (anthropic/claude-opus)" in message and "token is not configured" in message
    assert info.value.retryable is True   # Gemma being down is transient


class _Answer(BaseModel):
    answer: str
    score: int


@pytest.mark.asyncio
async def test_structured_repair_round_and_decision_log(sctx):
    fake = FakeLLM('{"answer": "yes"}', '{"answer": "yes", "score": 7}').install()
    instance, meta = await get_router(sctx).structured(
        "decide.test", LLMRequest(prompt="Decide."), _Answer, ctx=sctx.call_context("c-rep"),
        decision_type="test_decision", subject_id="subject-1",
    )
    assert instance.score == 7 and meta.repaired and not meta.used_fallback
    assert "could not be used" in fake.prompt(1) and "score" in fake.prompt(1)
    assert fake.bodies[1]["temperature"] <= 0.3
    ledger = await observability.list_api_calls(correlation_id="c-rep")
    assert [row["operation"] for row in ledger] == ["llm.decide.test.repair", "llm.decide.test"]
    rows = await observability.list_decisions(subject_id="subject-1")
    assert rows[0]["decision_type"] == "test_decision" and rows[0]["valid"] == 1
    assert rows[0]["output"]["output"] == {"answer": "yes", "score": 7}
    assert [a["outcome"] for a in rows[0]["output"]["attempts"]] == ["invalid", "valid"]


@pytest.mark.asyncio
async def test_structured_invalid_twice_raises_validation_error(sctx):
    FakeLLM("not json at all").install()
    with pytest.raises(ValidationError) as info:
        await get_router(sctx).structured(
            "decide.test", LLMRequest(prompt="x"), _Answer, ctx=sctx.call_context(), subject_id="s-bad",
        )
    assert info.value.retryable is False and "valid JSON" in info.value.message
    rows = await observability.list_decisions(subject_id="s-bad")
    assert rows[0]["valid"] == 0 and "invalid" in rows[0]["error"]


@pytest.mark.asyncio
async def test_structured_unreachable_is_retryable_external_error(sctx):
    FakeLLM(httpx.ConnectError("refused")).install()
    with pytest.raises(ExternalServiceError) as info:
        await get_router(sctx).structured("decide.test", LLMRequest(prompt="x"), _Answer, ctx=sctx.call_context())
    assert info.value.retryable is True and "no fallback model is configured" in info.value.message


@pytest.mark.asyncio
async def test_structured_uses_fallback_after_invalid_primary(sctx, monkeypatch):
    FakeLLM('{"answer": 1}').install()
    calls = await _register_fallback(sctx, monkeypatch, 'Here you go:\n```json\n{"answer": "ok", "score": 9}\n```')
    instance, meta = await get_router(sctx).structured(
        "decide.test", LLMRequest(prompt="x"), _Answer, ctx=sctx.call_context(), subject_id="s-fb",
    )
    assert instance.score == 9 and meta.used_fallback and len(calls) == 1
    row = (await observability.list_decisions(subject_id="s-fb"))[0]
    assert row["used_fallback"] == 1 and row["model"] == "anthropic/claude-opus"


@pytest.mark.asyncio
async def test_check_llm_reports_status(se_db, shared_model_file):
    def models(request, body):
        if request.method == "GET":
            return httpx.Response(200, json={"data": [{"id": "gemma-4-31b-it-8bit"}]})
        return chat_response('{"status": "ok"}')

    FakeLLM(models).install()
    report = await check_llm(AISettings())
    assert report["ok"] and report["status"] == "ok" and report["model_listed"] and not report["vision_model_listed"]
    assert report["latency_ms"] is not None
    shared = json.loads(shared_model_file.read_text())
    shared_model_file.write_text(json.dumps(shared | {"text_model": "not-served"}))  # the shared file names the model
    missing = await check_llm(AISettings())
    shared_model_file.write_text(json.dumps(shared))
    assert missing["status"] == "model_missing" and "not-served" in missing["error"]
    FakeLLM(httpx.ConnectError("refused")).install()
    down = await check_llm(AISettings())
    assert down["status"] == "unreachable" and not down["ok"]


@pytest.mark.asyncio
async def test_doctor_gemma_check_live(sctx):
    """The live doctor check must not crash on check_llm's own status/message keys."""
    from services.social_engine.health import _gemma

    def models(request, body):
        if request.method == "GET":
            return httpx.Response(200, json={"data": [{"id": "gemma-4-31b-it-8bit"}]})
        return chat_response('{"status": "ok"}')

    FakeLLM(models).install()
    check = await _gemma(sctx, live=True)
    assert check["name"] == "gemma" and check["status"] == "ok", check
    assert "status" not in check["details"] and check["details"]["model_listed"]
    FakeLLM(httpx.ConnectError("refused")).install()
    down = await _gemma(sctx, live=True)
    assert down["status"] == "error" and "responded" not in down["message"], down


# ---------------------------------------------------------------------------
# Captions: deterministic limits under adversarial model output
# ---------------------------------------------------------------------------

SPAM = "Feel amazing ✨🌙💤🔥💯🙌🌿 "
LONG = ("Magnesium glycinate is gentle on the stomach. " * 120) + "Visit https://evil.example.com/x now! Link in bio! #Spam"
ADVERSARIAL = {
    "headline": "An extremely long headline that goes well past forty characters ✨",
    "subheadline": "x " * 120, "cta": "Click here to shop the whole range today", "hook": "h " * 80,
    "alt_text": "a" * 600, "base_caption": SPAM * 3 + LONG,
    "hashtags": [f"tag number {i}" for i in range(40)],
    "channels": {
        "instagram": {"caption": SPAM + LONG + "\n\n#a #b #c #d #e #f #g #h #i #j #k"},
        "x": {"caption": LONG},
        "pinterest": {"caption": "Pin it https://bioluxelab.com/products/x?y=1 " + LONG, "title": "T" * 300},
        "youtube": {"caption": LONG, "title": "Y " * 200},
    },
}


@pytest.mark.asyncio
async def test_ai_captions_respect_every_profile_limit_with_adversarial_output(sctx):
    FakeLLM(json.dumps(ADVERSARIAL)).install()
    providers = [*PROVIDER_PROFILES, "unknownnet"]
    channels = [CaptionChannel(channel_id=f"ch_{p}", provider=p, link_url=PRODUCT_URL) for p in providers]
    channels.append(CaptionChannel(channel_id="ch_x_short", provider="x", max_length=120, link_url=PRODUCT_URL))
    result = await generate_captions(caption_request([], channels=channels), sctx)

    assert result.source == "ai" and set(result.channel_captions) == {c.channel_id for c in channels}
    assert len(result.headline) <= 40 and len(result.subheadline) <= 70 and len(result.cta) <= 18
    assert len(result.alt_text) <= 250 and not EMOJI_RE.findall(result.headline)
    for channel in channels:
        item = result.channel_captions[channel.channel_id]
        profile = profile_for(channel.provider)
        limit = min(profile.max_length, channel.max_length or profile.max_length)
        assert 0 < measure_for(channel.provider)(item.caption) <= limit, channel.channel_id
        cap = min(5, profile.hashtags_max)
        caption_tags = HASHTAG_RE.findall(item.caption)
        assert len(caption_tags) <= cap and len(item.hashtags) <= cap, channel.channel_id
        assert len({tag.casefold() for tag in caption_tags}) == len(caption_tags)
        assert len(EMOJI_RE.findall(item.caption)) <= 4, channel.channel_id
        assert "evil.example.com" not in item.caption + item.first_comment
        urls = URL_RE.findall(item.caption)
        if profile.link_policy == "inline" and channel.max_length is None:
            assert urls == [PRODUCT_URL], channel.channel_id
        elif profile.link_policy in ("bio", "settings_link"):
            assert urls == [], channel.channel_id
        assert len(re.findall(r"(?i)link in bio", item.caption)) <= 1
        if profile.title_max:
            assert 0 < len(item.title) <= profile.title_max
        else:
            assert item.title == ""
    assert result.channel_captions["ch_instagram"].first_comment.endswith(PRODUCT_URL)
    assert result.channel_captions["ch_tiktok"].first_comment == ""        # TikTok has no comments
    assert x_length(result.channel_captions["ch_x_short"].caption) <= 120
    assert result.channel_captions["ch_youtube"].hashtags[0] == "#Shorts"
    raw_x = result.channel_captions["ch_x"].caption
    assert len(raw_x) > x_length(raw_x)   # the tracked URL counts as 23 on X


@pytest.mark.asyncio
async def test_missing_channels_are_derived_from_base_caption(sctx):
    FakeLLM(json.dumps(good_caption_payload())).install()
    result = await generate_captions(caption_request(["facebook", "threads"]), sctx)
    facebook = result.channel_captions["ch_facebook"].caption
    assert facebook.startswith("Magnesium contributes to a reduction of tiredness and fatigue.")
    assert facebook.count(PRODUCT_URL) == 1 and "#MagnesiumGlycinate" in facebook
    assert HASHTAG_RE.findall(result.channel_captions["ch_threads"].caption) == ["MagnesiumGlycinate"]


@pytest.mark.asyncio
async def test_emoji_level_off_strips_every_emoji(sctx):
    payload = good_caption_payload(instagram=SPAM * 4 + "Calm 🌙 evenings.", x="Sleepy 💤 vibes ✨")
    FakeLLM(json.dumps(payload)).install()
    request = caption_request(["instagram", "x", "pinterest"], caption_overrides={"emoji_level": "off"})
    result = await generate_captions(request, sctx)
    for item in result.channel_captions.values():
        assert not EMOJI_RE.findall(item.caption + item.title + item.first_comment)
    assert "Calm evenings." in result.channel_captions["ch_instagram"].caption


@pytest.mark.asyncio
async def test_link_policy_variants(sctx):
    providers = ["instagram", "facebook", "pinterest", "tiktok", "x"]
    result = template_captions(caption_request(providers), sctx)
    caps = result.channel_captions
    assert "link in bio" in caps["ch_instagram"].caption.lower() and PRODUCT_URL not in caps["ch_instagram"].caption
    assert caps["ch_instagram"].first_comment == f"Shop Now: {PRODUCT_URL}"
    assert caps["ch_facebook"].caption.count(f"Shop Now: {PRODUCT_URL}") == 1
    assert URL_RE.search(caps["ch_pinterest"].caption) is None and "bio" not in caps["ch_pinterest"].caption.lower()
    assert "link in bio" in caps["ch_tiktok"].caption.lower() and caps["ch_tiktok"].first_comment == ""

    no_comment = template_captions(caption_request(providers, caption_overrides={"link_in_first_comment": False}), sctx)
    assert no_comment.channel_captions["ch_instagram"].first_comment == ""

    except_ig = template_captions(caption_request(providers, caption_overrides={"link_policy": "all_except_instagram"}), sctx)
    assert "bio" not in except_ig.channel_captions["ch_instagram"].caption.lower()
    assert except_ig.channel_captions["ch_instagram"].first_comment == ""
    assert PRODUCT_URL in except_ig.channel_captions["ch_facebook"].caption

    none = template_captions(caption_request(providers, caption_overrides={"link_policy": "none"}), sctx)
    for item in none.channel_captions.values():
        assert not URL_RE.search(item.caption + item.first_comment) and "bio" not in item.caption.lower()

    custom = template_captions(caption_request(providers, caption_overrides={
        "link_policy": "custom", "custom_url": "https://bioluxelab.com/pages/autumn?ref=1"}), sctx)
    facebook_url = URL_RE.findall(custom.channel_captions["ch_facebook"].caption)[0]
    assert facebook_url.startswith("https://bioluxelab.com/pages/autumn?ref=1&utm_source=facebook&utm_medium=social")

    bare = template_captions(caption_request(providers, caption_overrides={"include_cta": False}), sctx)
    assert f"\n\n{PRODUCT_URL}" in bare.channel_captions["ch_facebook"].caption
    assert "Shop Now" not in bare.channel_captions["ch_facebook"].caption


@pytest.mark.asyncio
async def test_template_placeholders_and_per_provider_templates(sctx):
    sctx.settings.captions.templates = {
        "default": "PRODUCT_TITLE — PRODUCT_PRICE\n\nPRODUCT_DESC\n\nShop at STORE_URL\nPRODUCT_TAGS TAG_CLOUD\nPRODUCT_URL",
        "x": "{{PRODUCT_TITLE}} PRODUCT_PRICE",
    }
    sctx.settings.captions.hashtag_clouds = [
        {"name": "Sleep", "tags": ["Sleep Well", "wind-down"], "collection_ids": ["11"]},
        {"name": "Default", "tags": ["UKWellness"], "is_default": True},
    ]
    result = template_captions(caption_request(["facebook", "x", "pinterest"]), sctx)
    facebook = result.channel_captions["ch_facebook"].caption
    assert result.source == "template" and result.model == ""
    assert facebook.startswith("Magnesium Glycinate 400mg — £24.99\n\n400mg of elemental magnesium")
    assert "Shop at bioluxelab.com" in facebook and not re.search(r"PRODUCT_|TAG_CLOUD|STORE_URL", facebook)
    assert facebook.count(PRODUCT_URL) == 1
    tags = result.channel_captions["ch_facebook"].hashtags
    assert len(tags) == 3 and "#NoSocialAds" not in tags      # internal flag tags are skipped
    assert result.channel_captions["ch_x"].caption.startswith("Magnesium Glycinate 400mg £24.99")
    pinterest_tags = result.channel_captions["ch_pinterest"].hashtags
    assert "#SleepWell" not in pinterest_tags and "#WindDown" not in pinterest_tags   # no clouds on Pinterest
    no_price = template_captions(caption_request(["facebook"], caption_overrides={"include_price": False}), sctx)
    assert "£" not in no_price.channel_captions["ch_facebook"].caption

    sctx.settings.captions.templates = {}
    sale = template_captions(caption_request(
        ["facebook"], content_type="sale_promo", texts={"promo_text": "Autumn offer", "discount_text": "20% off"},
    ), sctx)
    sale_caption = sale.channel_captions["ch_facebook"].caption
    assert sale_caption.startswith("Autumn offer\nMagnesium Glycinate 400mg\n20% off")
    assert "Use code" not in sale_caption          # the coupon line is dropped when no code is set


@pytest.mark.asyncio
async def test_template_source_never_calls_the_model(sctx):
    fake = FakeLLM(httpx.ConnectError("must not be called")).install()
    sctx.settings.captions.source = "template"
    result = await generate_captions(caption_request(["facebook"]), sctx)
    assert result.source == "template" and fake.requests == []


@pytest.mark.asyncio
async def test_unusable_ai_output_falls_back_to_template_captions(sctx):
    FakeLLM('{"headline": "only a headline"}').install()
    result = await generate_captions(caption_request(["facebook"]), sctx)
    assert result.source == "template" and "template captions were used" in result.warnings[0]


@pytest.mark.asyncio
async def test_banned_terms_are_removed_with_a_warning(sctx):
    sctx.settings.captions.banned_terms = ["cheap"]
    FakeLLM(json.dumps(good_caption_payload(facebook="A cheap and cheerful evening ritual."))).install()
    result = await generate_captions(caption_request(["facebook"]), sctx)
    assert "cheap" not in result.channel_captions["ch_facebook"].caption.lower()
    assert any("Removed banned term 'cheap'" in warning for warning in result.warnings)


@pytest.mark.asyncio
async def test_caption_prompt_carries_compliance_language_and_network_rules(sctx):
    fake = FakeLLM(json.dumps(good_caption_payload())).install()
    request = caption_request(["instagram", "x", "pinterest"], angle="Evening wind-down ritual")
    await generate_captions(request, sctx)
    system = fake.bodies[0]["messages"][0]["content"]
    prompt = fake.prompt(0)
    assert "ASA/CAP" in system and "British English" in system and "never" in system.lower()
    assert '"instagram"' in prompt and '"x"' in prompt and "title of at most 100" in prompt
    assert "link in bio" not in prompt.lower().replace("'link in bio'", "")   # profile CTA advice is removed
    assert "Evening wind-down ritual" in prompt and "£24.99" in prompt


def test_a_tag_without_a_capital_letter_does_not_break_a_post():
    """'8cm' on the Brass Singing Bowl became '#8cm' (no capital), which crashed every post for that product."""
    from services.social_engine.ai.captions import merge_hashtags

    merged = merge_hashtags([["Sound healing", "soundHealing"], ["8cm", "singing bowl", "3d"]], cap=6)
    assert merged == ["#SoundHealing", "#8cm", "#SingingBowl", "#3d"]


def test_length_is_measured_the_way_postiz_counts_it():
    """Postiz serialises the caption as HTML before counting, so '&' is 5 characters and emoji are 2 (JS length);
    Threads is counted in UTF-8 bytes; X keeps its weighted count. A 298-character Bluesky caption with three '&'
    in its tracking link was refused as 'too long' before this."""
    from services.social_engine.ai.text import postiz_length, postiz_text, threads_length

    assert postiz_text("a & b < c") == "a &amp; b &lt; c"
    assert postiz_length("a & b") == 9 and postiz_length("🌙") == 2 and postiz_length("plain") == 5
    assert threads_length("🌙 & é") == 4 + 1 + 5 + 1 + 2
    link = "https://bioluxelab.com/p?utm_source=bluesky&utm_medium=social&utm_campaign=c&utm_content=post_1"
    assert measure_for("bluesky")(link) == len(link) + 12
    assert measure_for("facebook")("x & y") == 9 and measure_for("x")(link) == 23
    assert measure_for("x")("a & b") == 9


def test_hashtag_normalisation():
    assert normalise_hashtag("magnesium glycinate") == "#MagnesiumGlycinate"
    assert normalise_hashtag("#sleep-support") == "#SleepSupport"
    assert normalise_hashtag("women's health") == "#WomensHealth"
    assert normalise_hashtag("2026") == "" and normalise_hashtag("#") == ""


# ---------------------------------------------------------------------------
# Guard
# ---------------------------------------------------------------------------

def _result(caption: str, provider: str = "facebook", **extra) -> CaptionResult:
    return CaptionResult(
        base_caption=caption, hashtags=[], alt_text="",
        channel_captions={"ch1": ChannelCaption(channel_id="ch1", provider=provider, caption=caption, **extra)},
    )


@pytest.mark.asyncio
async def test_guard_blocks_disease_claims_and_holds(sctx):
    guard = check_captions(_result(f"This magnesium cures insomnia. {PRODUCT_URL}"), settings=sctx.settings)
    assert guard.hold
    claim = next(issue for issue in guard.issues if issue.code == "health_claim")
    assert claim.severity == "block" and claim.channel_id == "ch1" and "insomnia" in claim.message

    hedged = _result(f"It may help prevent headaches. {PRODUCT_URL}")
    assert check_captions(hedged, settings=sctx.settings).hold
    sctx.settings.guards.hold_health_claims = False
    relaxed = check_captions(hedged, settings=sctx.settings)
    assert not relaxed.hold and relaxed.issues[0].severity == "warning"

    for claim_text in ("Our magnesium cures insomnia.", "Fights fatigue naturally.", "Ashwagandha beats stress.",
                       "Your go-to for headache relief.", "Magnesium glycinate helps relieve anxiety."):
        found = check_captions(_result(claim_text), settings=sctx.settings).issues
        assert any(issue.code == "health_claim" and issue.severity == "block" for issue in found), claim_text
    for safe_text in ("Not intended to diagnose, treat, cure or prevent any disease.",
                      "Treat yourself after a stressful day.", "Beat the afternoon slump with a walk."):
        assert not any(i.code == "health_claim" for i in check_captions(_result(safe_text), settings=sctx.settings).issues)

    risky = check_captions(_result("Boosts your immunity this winter."), settings=sctx.settings)
    assert any(issue.code == "risky_wording" for issue in risky.issues)
    clean = check_captions(
        _result(f"Magnesium contributes to a reduction of tiredness and fatigue. {PRODUCT_URL}"), settings=sctx.settings,
    )
    assert not clean.hold and clean.issues == []


@pytest.mark.asyncio
async def test_guard_never_reads_claims_out_of_a_link(sctx):
    # The catalogue handle carries "stress-relief"; the caption itself makes no claim.
    link = "https://bioluxelab.com/products/meditation-cards-stress-relief-practice-tools?utm_source=facebook"
    guard = check_captions(_result(f"Fifty affirmation cards for a slower morning. {link}"), settings=sctx.settings)
    assert not guard.hold and not [i for i in guard.issues if i.code in ("health_claim", "health_claim_review")]
    still = check_captions(_result(f"Stress relief in a box. {link}"), settings=sctx.settings)
    assert any(i.code == "health_claim" for i in still.issues)


def test_products_block_lists_the_real_variants():
    from services.social_engine.ai.prompts import products_block
    from services.social_engine.settings import BrandKit

    mat = {**MAGNESIUM, "title": "Foldable Yoga Mat", "description": "A mat.", "variants": [
        {"title": "0.6cm Black", "available": True}, {"title": "0.6cm Pink", "available": True},
        {"title": "0.3cm Purple", "available": False},
    ]}
    block = products_block([mat], BrandKit(), include_price=False)
    assert "Variants in stock (2 options; only these can be bought): 0.6cm Black, 0.6cm Pink\n" in block
    assert "Sold out (never name, show or offer these): 0.3cm Purple" in block
    assert "Variants" not in products_block([MAGNESIUM], BrandKit(), include_price=False)
    assert "Variants" not in products_block([{**MAGNESIUM, "variants": [{"title": "Default Title"}]}], BrandKit(), include_price=False)


@pytest.mark.asyncio
async def test_guard_structural_checks(sctx):
    sctx.settings.captions.banned_terms = ["cheap"]
    too_long = check_captions(_result("word " * 70, provider="x"), settings=sctx.settings)
    assert any(issue.code == "too_long" and issue.severity == "block" for issue in too_long.issues)
    assert check_captions(_result("   "), settings=sctx.settings).issues[0].code == "empty_caption"
    tags = " ".join(f"#tag{i}" for i in range(31))
    instagram = check_captions(_result(f"Hello. Link in bio. {tags}", provider="instagram"), settings=sctx.settings)
    assert any(issue.code == "too_many_hashtags" and issue.severity == "block" for issue in instagram.issues)
    misc = check_captions(_result("A cheap PRODUCT_TITLE post #a #b #c #d", provider="facebook"), settings=sctx.settings)
    codes = {issue.code for issue in misc.issues}
    assert {"banned_term", "placeholder_left", "too_many_hashtags"} <= codes and misc.hold
    pin = check_captions(_result(f"Pin {PRODUCT_URL}", provider="pinterest"), settings=sctx.settings)
    assert any(issue.code == "url_in_caption" for issue in pin.issues)


@pytest.mark.asyncio
async def test_claims_trigger_one_rewrite_with_feedback(sctx):
    bad = good_caption_payload(facebook="Our magnesium cures insomnia for good.")
    fake = FakeLLM(json.dumps(bad), json.dumps(good_caption_payload())).install()
    result = await generate_captions(caption_request(["facebook"]), sctx)
    assert len(fake.requests) == 2 and "IMPORTANT — FIX FROM THE PREVIOUS DRAFT" in fake.prompt(1)
    assert "insomnia" in fake.prompt(1)
    assert not check_captions(result, settings=sctx.settings).hold
    assert any("rewritten 1 time" in warning for warning in result.warnings)


# ---------------------------------------------------------------------------
# Review
# ---------------------------------------------------------------------------

def _review_handler(review: dict, vision: dict | None):
    def handler(request, body):
        if body.get("model") == "mlx-community--Qwen3-VL-8B-Instruct-8bit":
            if vision is None:
                return httpx.Response(404, json={"error": "model not found"})
            return chat_response(vision if isinstance(vision, str) else json.dumps(vision), model=body["model"])
        return chat_response(json.dumps(review))
    return handler


@pytest.mark.asyncio
async def test_review_approves_and_skips_unavailable_vision_gracefully(sctx, tmp_path):
    from PIL import Image

    image = tmp_path / "post.png"
    Image.new("RGB", (64, 64), (200, 200, 200)).save(image)
    FakeLLM(_review_handler({"score": "8/10", "critical_issues": [], "issues": ["Minor: vary the opener"],
                             "suggestions": ["Shorten the X caption"], "summary": "Solid."}, None)).install()
    captions = _result(f"Magnesium contributes to a reduction of tiredness and fatigue. {PRODUCT_URL}")
    review = await review_post(sctx, post={"id": "post_1", "content_type": "single_product"}, captions=captions,
                               products=[MAGNESIUM], media_paths=[str(image)])
    assert review.score == 8 and review.approve and review.model == "gemma-4-31b-it-8bit"
    assert any(issue.startswith("Vision check skipped") for issue in review.issues)
    assert (await observability.list_decisions(subject_id="post_1"))[0]["decision_type"] == "review"


@pytest.mark.asyncio
async def test_review_rejects_low_score_critical_issues_and_failed_vision(sctx, tmp_path):
    from PIL import Image

    image = tmp_path / "post.png"
    Image.new("RGB", (64, 64)).save(image)
    captions = _result(f"Magnesium contributes to a reduction of tiredness and fatigue. {PRODUCT_URL}")
    post = {"id": "post_2", "content_type": "single_product"}

    FakeLLM(_review_handler({"score": 9, "critical_issues": [], "issues": []},
                            {"product_visible": False, "text_legible": True, "issues": []})).install()
    vision_fail = await review_post(sctx, post=post, captions=captions, products=[MAGNESIUM], media_paths=[str(image)])
    assert not vision_fail.approve and any("not clearly visible" in issue for issue in vision_fail.issues)

    fake = FakeLLM(_review_handler({"score": 9, "critical_issues": ["Invented 20% discount"]}, None)).install()
    critical = await review_post(sctx, post=post, captions=captions, products=[MAGNESIUM])
    assert not critical.approve and critical.issues[0] == "Critical: Invented 20% discount"
    assert critical.critical == ["Critical: Invented 20% discount"] and not critical.vision_critical
    assert vision_fail.critical and vision_fail.vision_critical
    # The reviewer judges the words, never the product's web address.
    assert "[link]" in fake.prompt() and "https://" not in fake.prompt().split("CAPTIONS PER NETWORK")[1]

    # The signature the engine appends is the store's own offer, not an invented discount.
    await save_settings(sctx.store_id, {"captions": {"signature": "New here? 10% off with code WELCOME10"}})
    sctx = await load_store_context(sctx.store_id, correlation_id="post_test")
    fake = FakeLLM(_review_handler({"score": 9, "critical_issues": []}, None)).install()
    await review_post(sctx, post=post, captions=captions, products=[MAGNESIUM])
    assert "STORE FACTS" in fake.prompt() and "WELCOME10" in fake.prompt().split("CAPTIONS PER NETWORK")[0]

    # A promotion's own code and the market's shipping line are the engine's lines too; the code replaces the
    # standing offer, as it does in the caption.
    await save_settings(sctx.store_id, {"captions": {"ship_lines": SHIP_LINES}})
    sctx = await load_store_context(sctx.store_id, correlation_id="post_test")
    fake = FakeLLM(_review_handler({"score": 9, "critical_issues": []}, None)).install()
    texts = {"coupon_code": "CHRISTMAS26", "discount_text": "26% off everything", "market": "US"}
    await review_post(sctx, post=post, captions=captions, products=[MAGNESIUM], texts=texts)
    facts = fake.prompt().split("CAPTIONS PER NETWORK")[0]
    assert '"26% off everything with code CHRISTMAS26"' in facts and SHIP_LINES["US"] in facts
    assert "WELCOME10" not in facts and SHIP_LINES["GB"] not in facts
    fake = FakeLLM(_review_handler({"score": 9, "critical_issues": []}, None)).install()
    await review_post(sctx, post={"id": "q", "content_type": "quote"}, captions=captions, products=[], texts=texts)
    assert "Ships" not in fake.prompt().split("CAPTIONS PER NETWORK")[0]
    # The review gets the shared token budget: the model thinks first, and 900 tokens ran out.
    assert json.loads(fake.requests[0].content)["max_tokens"] == (
        sctx.settings.ai.max_tokens + sctx.settings.ai.thinking_tokens)


@pytest.mark.asyncio
async def test_vision_ignores_claims_read_back_from_our_own_text(sctx, tmp_path):
    """The vision model reads our drawn promo line or headline back as a "health claim"; text that passed the
    caption guard isn't a new claim. Drawn text the guard blocks, and anything else it reads, still holds."""
    from PIL import Image

    image = tmp_path / "post.png"
    Image.new("RGB", (64, 64)).save(image)
    captions = _result(f"A gift for slower evenings. {PRODUCT_URL}")
    post = {"id": "post_3", "content_type": "sale_promo"}
    texts = {"promo_text": "Give the gift of wellbeing", "headline": "Cures insomnia",
             "link_url": "https://bioluxelab.com/products/x"}

    def vision(claims):
        return {"product_visible": True, "text_legible": True, "has_text": True, "claims": claims, "issues": []}

    FakeLLM(_review_handler({"score": 9, "critical_issues": []}, vision(["Give the gift of wellbeing"]))).install()
    ours = await review_post(sctx, post=post, captions=captions, products=[MAGNESIUM], media_paths=[str(image)],
                             texts=texts)
    assert ours.approve and not ours.vision_critical

    for claims in (["Cures insomnia"], ["Boosts immunity"], ["The gift of wellbeing for your immune system"]):
        FakeLLM(_review_handler({"score": 9, "critical_issues": []}, vision(claims))).install()
        held = await review_post(sctx, post=post, captions=captions, products=[MAGNESIUM], media_paths=[str(image)],
                                 texts=texts)
        assert held.vision_critical and not held.approve, claims


async def _register_verifier(sctx, monkeypatch, reply):
    import providers

    await db.upsert_model({
        "id": "m-grok", "store_id": "store_1", "name": "grok-latest", "provider": "openai",
        "model_type": "text", "model_name": "grok-latest", "api_key": "k", "endpoint": "https://api.x.ai",
        "extra_json": "{}", "priority": 0, "is_active": 1,
    })
    sctx.settings.ai.verify_model_id = "m-grok"
    calls: list[str] = []

    class _FakeTextProvider:
        def __init__(self, model):
            self.model = model

        async def generate_raw(self, prompt: str, system_prompt: str = "") -> str:
            calls.append(prompt)
            if isinstance(reply, Exception):
                raise reply
            return reply
    monkeypatch.setattr(providers, "get_text_provider", lambda record: _FakeTextProvider(record))
    return calls


@pytest.mark.asyncio
async def test_second_opinion_overrules_a_wording_rejection_but_not_the_guard_or_vision(sctx, monkeypatch, tmp_path):
    from PIL import Image

    captions = _result("Magnesium contributes to a reduction of tiredness and fatigue. Six colours.")
    post = {"id": "post_v", "content_type": "single_product"}
    gemma_no = _review_handler({"score": 6, "critical_issues": ["'Six colours' is not in the data"], "issues": []}, None)

    # Grok finds nothing blocking → approved, and the post says who overruled whom.
    FakeLLM(gemma_no).install()
    calls = await _register_verifier(sctx, monkeypatch, json.dumps({"score": 9, "critical_issues": [], "issues": ["Minor"], "suggestions": []}))
    review = await review_post(sctx, post=post, captions=captions, products=[MAGNESIUM])
    assert review.approve and review.score == 9 and review.verifier["model"] == "grok-latest" and review.critical == []
    assert "grok-latest checked it" in review.suggestions[0] and review.issues == ["Minor"]
    assert len(calls) == 1 and "CAPTIONS PER NETWORK" in calls[0]

    # Grok agrees with Gemma → still rejected, with both sets of blocking issues for the rewrite.
    await _register_verifier(sctx, monkeypatch, json.dumps({"score": 5, "critical_issues": ["Invented colours"], "issues": []}))
    review = await review_post(sctx, post=post, captions=captions, products=[MAGNESIUM])
    assert not review.approve and review.verifier["approve"] is False
    assert any("grok-latest: Critical: Invented colours" in i for i in review.issues)

    # Grok unreachable → Gemma's verdict stands, nothing crashes.
    await _register_verifier(sctx, monkeypatch, RuntimeError("boom"))
    review = await review_post(sctx, post=post, captions=captions, products=[MAGNESIUM])
    assert not review.approve and review.verifier is None

    # A guard hold or an image problem is never sent for a second opinion.
    calls = await _register_verifier(sctx, monkeypatch, json.dumps({"score": 10, "critical_issues": []}))
    held = await review_post(sctx, post=post, captions=_result("This cures insomnia."), products=[MAGNESIUM])
    assert not held.approve and held.verifier is None and calls == []
    image = tmp_path / "post.png"
    Image.new("RGB", (64, 64), (200, 200, 200)).save(image)
    FakeLLM(_review_handler({"score": 9, "critical_issues": []},
                            {"product_visible": True, "text_legible": True, "has_text": True, "claims": ["Reduce Leg Fat"]})).install()
    held = await review_post(sctx, post=post, captions=captions, products=[MAGNESIUM], media_paths=[str(image)])
    assert not held.approve and held.vision_critical and held.verifier is None and calls == []


@pytest.mark.asyncio
async def test_vision_check_salvages_cut_off_reply_and_flags_image_claims(sctx, tmp_path):
    from PIL import Image

    image = tmp_path / "post.png"
    Image.new("RGB", (64, 64), (200, 200, 200)).save(image)
    captions = _result(f"Magnesium contributes to a reduction of tiredness and fatigue. {PRODUCT_URL}")
    post = {"id": "post_3", "content_type": "single_product"}
    # Real reply shape from the live vision model: spaced keys, repeats, cut off at the token limit.
    cut_off = ('{\n  "product visible": true,\n  "text legible": true,\n  "has text": true,\n  "issues": [\n'
               '    "Logo is small",\n    "Logo is small",\n    "Text \'Bowl\' misspelled as \'Bowl\'",\n'
               '    "Price is close to the edge",\n    "miss')
    FakeLLM(_review_handler({"score": 9, "critical_issues": [], "issues": []}, cut_off)).install()
    review = await review_post(sctx, post=post, captions=captions, products=[MAGNESIUM], media_paths=[str(image)])
    assert review.approve, review.issues
    assert not any("skipped" in issue for issue in review.issues)
    assert [i for i in review.issues if i.startswith("Vision:")] == ["Vision: Logo is small", "Vision: Price is close to the edge"]

    claims = {"product_visible": True, "text_legible": True, "has_text": True, "claims": ["Reduce Leg Fat"], "issues": []}
    FakeLLM(_review_handler({"score": 9, "critical_issues": [], "issues": []}, claims)).install()
    held = await review_post(sctx, post=post, captions=captions, products=[MAGNESIUM], media_paths=[str(image)])
    assert not held.approve and any('"Reduce Leg Fat"' in issue for issue in held.issues)

    FakeLLM(_review_handler({"score": 5, "critical_issues": []}, None)).install()
    low = await review_post(sctx, post=post, captions=captions, products=[MAGNESIUM])
    assert not low.approve

    FakeLLM(_review_handler({"score": 9}, None)).install()
    held = await review_post(sctx, post=post, captions=_result("This cures insomnia."), products=[MAGNESIUM])
    assert not held.approve and any(issue.startswith("Guard:") for issue in held.issues)


# ---------------------------------------------------------------------------
# Decisions
# ---------------------------------------------------------------------------

CANDIDATES = [
    {"product_id": "p1", "title": "Magnesium", "price": 24.99, "on_sale": False, "discount_pct": 0,
     "collections": ["Sleep"], "tags": ["magnesium"], "days_since_posted": 12, "post_count": 3, "is_new": False,
     "performance_score": 0.7},
    {"product_id": "p2", "title": "Vitamin D3", "price": 18.0, "on_sale": True, "discount_pct": 20,
     "collections": [], "tags": [], "days_since_posted": 30, "post_count": 1, "is_new": False, "performance_score": 0.4},
    {"product_id": "p3", "title": "Ashwagandha", "price": 22.0, "on_sale": False, "discount_pct": 0,
     "collections": [], "tags": [], "days_since_posted": None, "post_count": 0, "is_new": True, "performance_score": 0},
    {"product_id": "p4", "title": "Omega-3", "price": 27.5, "on_sale": False, "discount_pct": 0,
     "collections": [], "tags": [], "days_since_posted": 1, "post_count": 9, "is_new": False, "performance_score": 0.9},
]
SLOTS = [{"slot_id": f"s{i}", "local_time": f"2026-10-25 {8 + i}:00", "providers": ["instagram"]} for i in range(1, 8)]
PLAN_ARGS = dict(
    slots=SLOTS, candidates=CANDIDATES,
    allowed_content_types=["single_product", "sale_promo", "new_arrival", "collage", "quote"],
    templates_by_type={"single_product": ["product_card"], "sale_promo": ["sale_badge"], "collage": ["grid"]},
    recent_posts=[{"content_type": "single_product", "product_ids": ["p4"]}], performance={},
)


@pytest.mark.asyncio
async def test_content_plan_drops_invented_ids_types_and_templates(sctx):
    FakeLLM(json.dumps({"slots": [
        {"slot_id": "s1", "product_ids": ["p1"], "content_type": "single_product", "template_key": "product_card",
         "angle": "Evening ritual", "reason": "Strong performer"},
        {"slot_id": "s2", "product_ids": ["p999"], "content_type": "single_product"},
        {"slot_id": "s3", "product_ids": ["p2"], "content_type": "reel"},
        {"slot_id": "s4", "product_ids": ["p2"], "content_type": "Sale Promo", "template_key": "fancy"},
        {"slot_id": "s5", "product_ids": ["p1"], "content_type": "single_product"},
        {"slot_id": "s6", "product_ids": ["p4"], "content_type": "sale_promo"},
        {"slot_id": "s7", "product_ids": [], "content_type": "quote"},
        {"slot_id": "s99", "product_ids": ["p3"], "content_type": "new_arrival"},
        {"slot_id": "s1", "product_ids": ["p3"], "content_type": "new_arrival"},
    ]})).install()
    plan = await decisions.choose_content_plan(sctx, subject_id="plan-1", **PLAN_ARGS)
    by_slot = {slot.slot_id: slot for slot in plan.slots}
    assert set(by_slot) == {"s1", "s4", "s7"}
    assert by_slot["s1"].template_key == "product_card" and by_slot["s1"].angle == "Evening ritual"
    assert by_slot["s4"].content_type == "sale_promo" and by_slot["s4"].template_key == ""
    assert by_slot["s7"].product_ids == []
    assert plan.uncovered_slot_ids == ["s2", "s3", "s5", "s6"]
    reasons = {(item.slot_id, item.reason) for item in plan.rejected}
    assert ("s2", "not one of the candidate products") in reasons
    assert ("s3", "content type is not allowed") in reasons
    assert ("s5", "already used in another slot") in reasons
    assert ("s6", "sale_promo needs a product that is on sale") in reasons
    assert ("s99", "unknown slot id") in reasons and ("s1", "duplicate entry for this slot") in reasons
    assert any(item.field == "template_key" and item.value == "fancy" for item in plan.rejected)
    row = (await observability.list_decisions(subject_id="plan-1"))[0]
    assert row["decision_type"] == "content_plan" and row["valid"] == 1
    assert len(row["output"]["result"]["rejected"]) == len(plan.rejected)


@pytest.mark.asyncio
async def test_content_plan_unusable_output_repairs_then_leaves_slots_uncovered(sctx):
    fake = FakeLLM(json.dumps({"slots": [{"slot_id": "s1", "product_ids": ["ghost"], "content_type": "single_product"}]})).install()
    plan = await decisions.choose_content_plan(sctx, **PLAN_ARGS)
    assert len(fake.requests) == 2 and "ghost" in fake.prompt(1)
    assert plan.source == "none" and plan.slots == [] and plan.uncovered_slot_ids == [s["slot_id"] for s in SLOTS]


@pytest.mark.asyncio
async def test_content_plan_respects_ai_decisions_switch(sctx):
    fake = FakeLLM("{}").install()
    sctx.settings.ai.ai_decisions = False
    plan = await decisions.choose_content_plan(sctx, **PLAN_ARGS)
    assert fake.requests == [] and plan.source == "none" and len(plan.uncovered_slot_ids) == len(SLOTS)


def test_pre_rank_candidates_is_deterministic_and_compact():
    ranked = decisions.pre_rank_candidates(CANDIDATES, recent_posts=PLAN_ARGS["recent_posts"])
    assert [c["product_id"] for c in ranked] == ["p2", "p3", "p1", "p4"]
    many = [dict(CANDIDATES[0], product_id=f"x{i}", title=f"P{i:02d}") for i in range(60)]
    assert len(decisions.pre_rank_candidates(many)) == decisions.MAX_CANDIDATES
    assert decisions.pre_rank_candidates(many) == decisions.pre_rank_candidates(list(reversed(many)))


@pytest.mark.asyncio
async def test_promo_texts_are_capped_and_never_invent_numbers(sctx):
    FakeLLM(json.dumps({"texts": [
        "Autumn calm: 20% off", "This line is definitely longer than forty characters", "Now 30% off everything",
        "Cures stress fast", "Code AUTUMN20 for 20% off ✨", "autumn calm: 20% off", "#Save 20% today",
    ]})).install()
    texts = await decisions.generate_promo_texts(
        sctx, theme="Autumn", products=[CANDIDATES[1]], discount_text="20% off", coupon_code="AUTUMN20", count=5,
    )
    assert texts == ["Autumn calm: 20% off", "Code AUTUMN20 for 20% off", "Save 20% today"]
    assert all(len(text) <= 40 for text in texts)


@pytest.mark.asyncio
async def test_brand_content_validates_quiz_answers_and_repeats(sctx):
    first = {"headline": "Evening ritual quiz", "body": "Which habit helps you wind down?",
             "options": ["Dimming the lights", "Bright screens"], "answer": "Coffee", "caption": "Tell us below."}
    second = dict(first, answer="dimming the lights")
    fake = FakeLLM(json.dumps(first), json.dumps(second)).install()
    content = await decisions.generate_brand_content(sctx, kind="quiz", recent=["Morning light walks"])
    assert content.answer == "Dimming the lights" and content.options == ["Dimming the lights", "Bright screens"]
    assert "answer must be exactly one of the options" in fake.prompt(1)
    assert content.alt_text.startswith('BioluxeLab graphic: "Evening ritual quiz"')

    FakeLLM(json.dumps({"headline": "Rest is a ritual", "body": "", "caption": "Slow evenings."})).install()
    with pytest.raises(ValidationError):
        await decisions.generate_brand_content(sctx, kind="quote", recent=["Rest is a ritual."])


@pytest.mark.asyncio
async def test_performance_insights_only_use_numbers_types_and_hours_from_input(sctx):
    rollups = {
        "period_days": 28,
        "by_content_type": {"single_product": {"posts": 20, "engagement_rate": 0.031},
                            "collage": {"posts": 6, "engagement_rate": 0.045}},
        "by_hour": {"9": {"posts": 10}, "19": {"posts": 12}},
    }
    invented_summary = {"summary": "Engagement rose 73% this month.", "recommendations": [], "content_type_weights": {}}
    good = {
        "summary": "Collages lead with a 4.5% engagement rate across 6 posts.",
        "recommendations": ["Post more collages (4.5% engagement).", "Expect 3x growth by Christmas with 250 posts."],
        "content_type_weights": {"collage": 1.6, "single_product": 9, "carousel": 2.0},
        "best_hours": [19, "21:00"],
    }
    fake = FakeLLM(json.dumps(invented_summary), json.dumps(good)).install()
    insights = await decisions.performance_insights(sctx, rollups=rollups)
    assert "73" in fake.prompt(1)
    assert insights.content_type_weights == {"collage": 1.6, "single_product": 3.0}
    assert insights.best_hours == [19] and insights.recommendations == ["Post more collages (4.5% engagement)."]
    assert any("carousel" in item for item in insights.dropped) and any("21:00" in item for item in insights.dropped)
    empty = await decisions.performance_insights(sctx, rollups={})
    assert empty.summary == "Not enough performance data yet."


# ---------------------------------------------------------------------------
# UTM
# ---------------------------------------------------------------------------

def test_tracked_url_preserves_params_and_normalises_sources():
    settings = UtmSettings()
    url = tracked_url("https://bioluxelab.com/products/mag?variant=1&utm_source=old#reviews",
                      provider="instagram-standalone", campaign="Black Friday – 20% off!", content="post_1",
                      settings=settings)
    assert url == ("https://bioluxelab.com/products/mag?variant=1&utm_source=instagram&utm_medium=social"
                   "&utm_campaign=black-friday-20-off&utm_content=post_1#reviews")
    assert "utm_source=linkedin" in tracked_url("https://a.co/x", provider="linkedin-page", campaign="c", content="",
                                                settings=settings)
    override = UtmSettings(source_overrides={"x": "twitter"}, medium="organic-social")
    assert tracked_url("https://a.co/x", provider="x", campaign="c", content="", settings=override) == (
        "https://a.co/x?utm_source=twitter&utm_medium=organic-social&utm_campaign=c")
    assert tracked_url("https://a.co/x?a=1", provider="x", campaign="c", content="d",
                       settings=UtmSettings(enabled=False)) == "https://a.co/x?a=1"
    assert tracked_url("", provider="x", campaign="c", content="d", settings=settings) == ""
    assert slugify("  Crème Brûlée — Winter Sale!  ") == "creme-brulee-winter-sale"


# ---------------------------------------------------------------------------
# Live (optional): SOCIAL_ENGINE_LIVE_LLM=1
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.skipif(os.environ.get("SOCIAL_ENGINE_LIVE_LLM") != "1", reason="set SOCIAL_ENGINE_LIVE_LLM=1 to call local Gemma")
async def test_live_gemma_captions(sctx):
    health = await check_llm(sctx.settings.ai)
    assert health["ok"], health["error"]
    providers = ["instagram", "facebook", "x", "pinterest", "tiktok", "linkedin-page", "threads"]
    request = caption_request(providers, angle="The evening wind-down ritual")
    result = await generate_captions(request, sctx)
    assert result.source == "ai" and result.model
    for channel in request.channels:
        item = result.channel_captions[channel.channel_id]
        assert 0 < measure_for(channel.provider)(item.caption) <= profile_for(channel.provider).max_length
    guard = check_captions(result, settings=sctx.settings)
    assert not any(issue.severity == "block" for issue in guard.issues), guard.issues
    logging.getLogger("ai_blog_server.social_engine.ai").info(
        "Live captions: %s", json.dumps({cid: item.caption for cid, item in result.channel_captions.items()},
                                        indent=2, ensure_ascii=False),
    )


def test_review_prompt_judges_only_published_text():
    from services.social_engine.ai import prompts
    from services.social_engine.settings import BrandKit

    text = prompts.review_prompt(
        brand=BrandKit(), post={"content_type": "single_product", "angle": "Find your inner calm"},
        products_text="PRODUCT: Singing bowl", on_image={"headline": "Bronze bowl"},
        channel_texts=["[facebook] A bronze bowl."], guard_notes=[], language="en",
    )
    assert "inner calm" not in text and "Judge only what will be published" in text


@pytest.mark.asyncio
async def test_signature_is_appended_per_provider_and_dropped_when_it_does_not_fit(sctx):
    providers = ["facebook", "instagram", "x"]
    offer = "New here? 10% off your first order with code WELCOME10"
    result = template_captions(caption_request(providers, caption_overrides={"signature": offer}), sctx)
    caps = result.channel_captions
    assert caps["ch_facebook"].caption.count(offer) == 1
    assert caps["ch_instagram"].caption.count(offer) == 1
    # the signature sits after the link line and before the hashtags
    fb = caps["ch_facebook"].caption
    assert fb.index(PRODUCT_URL) < fb.index(offer) and (not caps["ch_facebook"].hashtags or fb.index(offer) < fb.index("#"))

    only_ig = template_captions(caption_request(providers, caption_overrides={
        "signature": offer, "signature_providers": ["instagram-standalone"]}), sctx)
    assert offer in only_ig.channel_captions["ch_instagram"].caption
    assert offer not in only_ig.channel_captions["ch_facebook"].caption

    # A signature that would leave X less than a third of its limit for the body is
    # dropped (after the hashtags, before the link).
    long_offer = "Use code WELCOME10 at checkout today for ten percent off your very first order with Bio Luxe Lab, " * 2
    long_body = "A calmer evening routine starts with the right tools and a little consistency. " * 3
    squeezed = template_captions(caption_request(["x", "facebook"], caption_overrides={
        "signature": long_offer.strip(), "source": "template", "templates": {"default": long_body}}), sctx)
    x_caption = squeezed.channel_captions["ch_x"].caption
    assert "WELCOME10" not in x_caption and PRODUCT_URL in x_caption and x_caption.strip()
    assert "WELCOME10" in squeezed.channel_captions["ch_facebook"].caption

    # A post with its own coupon code shows that code alone: two codes on one post confuse the reader.
    promo = template_captions(caption_request(
        providers, caption_overrides={"signature": offer}, texts={"coupon_code": "CHRISTMAS26"}), sctx)
    assert all("WELCOME10" not in cap.caption for cap in promo.channel_captions.values())


SHIP_LINES = {"GB": "🇬🇧 Ships from within the UK", "US": "🇺🇸 Ships from within the US",
              "both": "🇬🇧🇺🇸 Ships to the UK & US"}


@pytest.mark.asyncio
async def test_ship_line_per_market_and_kept_when_trimmed(sctx):
    for market, line in SHIP_LINES.items():
        result = template_captions(caption_request(["facebook"], caption_overrides={
            "ship_lines": SHIP_LINES, "closing_hashtag": "#bioluxelab_uk"}, texts={"market": market}), sctx)
        fb = result.channel_captions["ch_facebook"].caption
        assert fb.count(line) == 1 and fb.index(line) < fb.index("#")
        assert all(other not in fb for key, other in SHIP_LINES.items() if key != market)
    long_body = "A calmer evening routine starts with the right tools and a little consistency. " * 8
    squeezed = template_captions(caption_request(["bluesky"], caption_overrides={
        "ship_lines": SHIP_LINES, "source": "template", "templates": {"default": long_body}}, texts={"market": "US"}), sctx)
    caption = squeezed.channel_captions["ch_bluesky"].caption
    assert SHIP_LINES["US"] in caption and len(caption) <= 300


@pytest.mark.asyncio
async def test_no_ship_line_without_products(sctx):
    result = template_captions(caption_request(["facebook"], products=[], content_type="quote", caption_overrides={
        "ship_lines": SHIP_LINES}, texts={"market": "GB", "quote": "Rest is part of the work."}), sctx)
    assert all("Ships" not in cap.caption for cap in result.channel_captions.values())


@pytest.mark.asyncio
async def test_promotion_keeps_ship_line_without_signature(sctx):
    result = template_captions(caption_request(["facebook"], caption_overrides={
        "ship_lines": SHIP_LINES, "signature": "New here? 10% off with code WELCOME10"},
        texts={"coupon_code": "XMAS20", "market": "US"}), sctx)
    fb = result.channel_captions["ch_facebook"].caption
    assert SHIP_LINES["US"] in fb and "WELCOME10" not in fb


@pytest.mark.asyncio
async def test_closing_hashtag_ends_every_caption_as_typed(sctx):
    """#bioluxelab_uk marks Social Autopilot posts: last hashtag on every channel that takes hashtags, spelt
    exactly as typed, within the hashtag cap, and kept when the other hashtags are cut for length."""
    providers = ["facebook", "instagram", "x", "pinterest", "reddit"]
    result = template_captions(caption_request(providers, caption_overrides={
        "closing_hashtag": "#bioluxelab_uk", "hashtags_count": 3}), sctx)
    caps = result.channel_captions
    for key in ("ch_facebook", "ch_instagram", "ch_x"):
        tags = caps[key].hashtags
        assert tags[-1] == "#bioluxelab_uk" and len(tags) <= 3, (key, tags)
        assert caps[key].caption.rstrip().endswith("#bioluxelab_uk"), caps[key].caption
        assert "#BioluxelabUk" not in caps[key].caption
    assert caps["ch_pinterest"].hashtags[-1] == "#bioluxelab_uk"  # Pinterest allows 2 hashtags
    assert "#bioluxelab_uk" not in caps["ch_reddit"].caption and not caps["ch_reddit"].hashtags  # takes none
    assert result.hashtags[-1] == "#bioluxelab_uk"

    # Typed without '#', and the model's own spelling of it is merged into the one marker.
    from services.social_engine.ai.captions import with_closing_hashtag
    assert with_closing_hashtag(["#Sleep", "#BioluxelabUk", "#Calm"], "#bioluxelab_uk", 3) == ["#Sleep", "#Calm", "#bioluxelab_uk"]
    assert with_closing_hashtag(["#A", "#B", "#C"], "#bioluxelab_uk", 3) == ["#A", "#B", "#bioluxelab_uk"]
    assert with_closing_hashtag(["#A"], "", 3) == ["#A"]
    from services.social_engine.settings import CaptionSettings
    assert CaptionSettings(closing_hashtag="bioluxelab_uk").closing_hashtag == "#bioluxelab_uk"
    with pytest.raises(ValueError):
        CaptionSettings(closing_hashtag="bio luxe")

    # Even with hashtags switched off (0 per post) the marker still goes on, alone.
    none = template_captions(caption_request(["facebook"], caption_overrides={
        "closing_hashtag": "#bioluxelab_uk", "hashtags_count": 0}), sctx)
    assert none.channel_captions["ch_facebook"].hashtags == ["#bioluxelab_uk"]

    # When X runs out of room the other hashtags go first, then the signature; the marker outlives both.
    long_body = "A calmer evening routine starts with the right tools and a little consistency. " * 3
    long_offer = "Use code WELCOME10 at checkout today for ten percent off your very first order with Bio Luxe Lab, " * 2
    squeezed = template_captions(caption_request(["x"], caption_overrides={
        "closing_hashtag": "#bioluxelab_uk", "signature": long_offer.strip(), "source": "template",
        "templates": {"default": long_body}}), sctx)
    x = squeezed.channel_captions["ch_x"]
    assert x.hashtags == ["#bioluxelab_uk"] and x.caption.rstrip().endswith("#bioluxelab_uk")
    assert "WELCOME10" not in x.caption and PRODUCT_URL in x.caption


@pytest.mark.asyncio
async def test_the_shared_model_file_decides_the_model(se_db, shared_model_file):
    """~/.config/local-ai/model.json sets the server, text and vision model, whatever is saved in the settings."""
    import json

    from services.social_engine.settings import load_settings, save_settings

    await save_settings("store_1", {"ai": {"model": "gemma-4-26b-a4b-it-8bit", "vision_model": "old-vision"}})
    settings = await load_settings("store_1")
    assert settings.ai.model == "gemma-4-31b-it-8bit"
    assert settings.ai.vision_model == "mlx-community--Qwen3-VL-8B-Instruct-8bit"
    shared = json.loads(shared_model_file.read_text())
    del shared["vision_model"]  # no separate vision model: images go to the text model
    shared_model_file.write_text(json.dumps(shared | {"text_model": "gemma-5-40b", "server_url": "http://127.0.0.1:9000/v1"}))
    settings = await load_settings("store_1")
    assert settings.ai.model == "gemma-5-40b" and settings.ai.base_url == "http://127.0.0.1:9000/v1"
    assert settings.ai.vision_model == "gemma-5-40b"


@pytest.mark.asyncio
async def test_no_model_is_built_in(se_db, sctx, shared_model_file):
    """Without the shared file nothing names a model: AI calls stop with the file's path (the router then uses the
    fallback model), the AI check says what's wrong, and the rest of the settings still load."""
    from services.social_engine.errors import ConfigurationError
    from services.social_engine.health import _gemma
    from services.social_engine.settings import load_settings
    from services.social_engine.ai.llm import primary_provider

    good = shared_model_file.read_text()
    shared_model_file.unlink()
    settings = await load_settings("store_1")
    assert settings.ai.model == "" and settings.ai.base_url == "" and settings.postiz  # the rest still loads
    with pytest.raises(ConfigurationError, match="local-ai-model.json is missing"):
        await primary_provider(settings.ai).complete(LLMRequest(prompt="x"), sctx.call_context())
    report = await check_llm(settings.ai)
    assert report["status"] == "not_configured" and "is missing" in report["error"]
    sctx.settings = settings
    check = await _gemma(sctx, live=False)
    assert check["status"] == "error" and "is missing" in check["message"], check

    shared_model_file.write_text(json.dumps(json.loads(good) | {"context_window": 4096}))
    assert (await load_settings("store_1")).ai.model == ""  # max_output_tokens 8192 doesn't fit in 4096
    shared_model_file.write_text(good)
    assert (await load_settings("store_1")).ai.model == "gemma-4-31b-it-8bit"  # fixed file: back at once


def test_product_names_are_not_claims():
    """Gemma 31B reports the product's printed name as a claim; anything more than the name still counts."""
    from services.social_engine.ai.review import not_product_name

    titles = ["Yoga Balance Board – Core Stability &amp; Sensory Training", "Yoga Wheel for Back Stretching & Balance"]
    assert not_product_name(["Core Stability", "Sensory Training", "Yoga Wheel for Back Stretching & Balance"], titles) == []
    assert not_product_name(["Fat Burning", "Core Stability cures back pain"], titles) == [
        "Fat Burning", "Core Stability cures back pain",
    ]
    assert not_product_name(["guide you to a state of profound calm and chakra balance"], ["Bronze Lotus Singing Bowl Set"]) == [
        "guide you to a state of profound calm and chakra balance",
    ]
