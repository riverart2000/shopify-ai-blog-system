"""Ready-made posts (text written outside the engine, sent as written) and one-off questions to a model."""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field

from services.social_engine.pipeline import ready_post

from .common import require_api_key, resolve_store_id

router = APIRouter(prefix="/api/social-engine", dependencies=[Depends(require_api_key)])

TEXT_HARD_MAX = 70_000   # request-size guard only; the real limit is the channel's own


class ReadyPostRequest(BaseModel):
    store_id: str = ""
    channel_id: str = Field(min_length=1, max_length=200)
    text: str = Field(min_length=1, max_length=TEXT_HARD_MAX)
    first_comment: str = Field("", max_length=TEXT_HARD_MAX)
    image_prompt: str = Field("", max_length=1500)
    day: str = Field("", max_length=10)            # YYYY-MM-DD in the brand's time zone; empty = today
    dedupe_key: str = Field("", max_length=200)


class AskRequest(BaseModel):
    store_id: str = ""
    question: str = Field(min_length=1, max_length=4000)
    system: str = Field("", max_length=4000)


@router.post("/ready-posts")
async def create_ready_post(payload: ReadyPostRequest) -> dict[str, Any]:
    fields = payload.model_dump(exclude={"store_id"})
    return await ready_post.create_ready_post(await resolve_store_id(payload.store_id), **fields)


@router.post("/ask")
async def ask(payload: AskRequest) -> dict[str, str]:
    return await ready_post.ask_model(await resolve_store_id(payload.store_id), question=payload.question,
                                      system=payload.system)
