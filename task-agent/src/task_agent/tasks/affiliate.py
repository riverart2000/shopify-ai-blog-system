"""Promote one of Joe's affiliate links: `promote_link` is one run for a link. It reads the notebook, researches,
and returns a plan; code then checks the plan, sends the posts for Joe's own profiles to the Social Engine, and
queues one `promote_link_post` job for an outside site, which lists the link there in Joe's Chrome.

The model never writes the link or the ad label: code adds both. Every setting is in config/affiliate.json
(task_agent.affiliate), where the notebook lives too. The outside-place job shares the event poster's tools, result
check, start hook and needs-you flow (tasks.promote); its place is a `promotion_targets` row like an event's.
"""

from __future__ import annotations

import json
import re
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any, Literal
from zoneinfo import ZoneInfo

import httpx
from pydantic import BaseModel, Field, field_validator
from pydantic_ai import ModelRetry, RunContext, Tool

from task_agent import affiliate
from task_agent.accounts import AFFILIATE_SCOPE, AccountStore, host_matches
from task_agent.affiliate import COUNTED, AffiliateConfig, AffiliateError, AffiliateMailbox, AffiliateStore
from task_agent.config import Settings
from task_agent.db import JobStore, iso, now
from task_agent.guardrails import wrap_untrusted
from task_agent.promotion import DONE_OK, TERMINAL, PromotionStore, host_of, need_owner
from task_agent.social import SocialClient, SocialError
from task_agent.tasks.base import Finish, JobDeps, TaskSpec
from task_agent.tasks.promote import (
    PlaceResult,
    _configure_post,
    _known,
    _seen,
    fetch_page,
    parse_urls,
    place_finished,
    place_starting,
    web_search,
)
from task_agent.tools import browser as b
from task_agent.tools import web

TEMPLATE_KEY = "promote-affiliate-link"
SCHEDULE = "affiliate-schedule"  # `created_by` of a run the worker's schedule queued (not Joe)
UNREAD = ("[HTTP ", "[Not a text page")  # how web.fetch_text starts a page it couldn't read
OPEN_LISTING = ("scheduled", "needs_you")  # a listing whose place job hasn't finished
NO_ANSWER = "The Social Engine gave no answer, so it isn't known whether this post went out. It counts for its day."
ENGINE_STATUS = {
    "published": "published", "partially_published": "published",
    "failed": "failed", "rejected": "failed", "cancelled": "failed",
}  # fmt: skip


def notebook(store: JobStore, settings: Settings) -> AffiliateStore:
    return AffiliateStore(store, affiliate.load_config(), ZoneInfo(settings.store_timezone))


def run_limits(which: str) -> tuple[int, int]:
    """(most steps, most minutes) for the planner or the poster, read from the settings file when a job runs."""
    limits = getattr(affiliate.load_config(), which)
    return limits.max_steps, limits.max_minutes


# ── shapes ──────────────────────────────────────────────────────────────────


class LinkPayload(BaseModel):
    brief: str = Field(min_length=5, max_length=6_000)  # the filled-in template text
    link: str = Field(max_length=1_000)
    about: str = Field("", max_length=3_000)
    my_experience: str = Field("", max_length=3_000)
    how_often: str = Field("", validate_default=True)  # left empty: the settings file's `default_frequency`
    profiles: list[str] = Field(default_factory=list, max_length=30)
    login_scope: Literal["affiliate"] = AFFILIATE_SCOPE

    @field_validator("link")
    @classmethod
    def _https(cls, value: str) -> str:
        value = value.strip()
        if not value.startswith("https://") or not host_of(value):
            raise ValueError("give the full link, starting with https://")
        return value

    @field_validator("how_often")
    @classmethod
    def _choice(cls, value: str) -> str:
        config = affiliate.load_config()
        value = value.strip() or config.default_frequency
        if value not in config.frequencies:
            raise ValueError(f"choose one of: {', '.join(config.frequencies)}")
        return value

    @field_validator("profiles", mode="before")
    @classmethod
    def _ticks(cls, value: Any) -> list[str]:
        """The New task form sends the ticked profiles in one string, joined with commas."""
        parts = value if isinstance(value, list) else re.split(r"[,\n]", str(value or ""))
        return list(dict.fromkeys(str(p).strip() for p in parts if str(p).strip()))


class Brief(BaseModel):
    programme: str = Field(min_length=2, max_length=120, description="The programme's name")
    offer: str = Field(max_length=600, description="What the offer is, from the offer page")
    who_qualifies: str = Field("", max_length=400)
    new_person_gets: str = Field("", max_length=400, description="What someone who signs up through the link gets")
    joe_gets: str = Field("", max_length=400, description="What Joe gets, and when")
    bans: str = Field("", max_length=600, description="What the programme's referral terms forbid")
    public_sharing_allowed: bool = Field(description="False only if the terms forbid sharing the link in public")
    dashboard_url: str = Field("", max_length=500, description="Where referral counts are shown, if anywhere")
    terms_url: str = Field("", max_length=500, description="The referral terms page you read, if there is one")


class PlannedPost(BaseModel):
    channel_id: str = Field(description="The id of one of the profiles listed as free today")
    angle: str = Field(max_length=200, description="The idea behind the post")
    format: str = Field(max_length=120, description="e.g. short story, question, list, how-to")
    tone: str = Field(max_length=120)
    text: str = Field(min_length=1, max_length=20_000, description="The post, without the link and the ad label")
    link_in: Literal["post", "first_comment"] = "post"
    image_prompt: str = Field("", max_length=1_000, description="A description of the picture, if you want one")


class OutsidePlace(BaseModel):
    name: str = Field(min_length=2, max_length=200)
    url: str = Field(max_length=1_000, description="The exact address of the site (one you saw)")
    rules: str = Field(max_length=600, description="What the site's own rules say about referral links")
    why: str = Field("", max_length=400)


class LinkPlan(BaseModel):
    brief: Brief | None = Field(None, description="Required on the first run; later only if the offer has changed")
    offer_ended: bool = False
    ended_reason: str = Field("", max_length=400)
    referrals: int | None = Field(None, ge=0, description="Sign-ups shown on the dashboard, if you could read it")
    paid_referrals: int | None = Field(None, ge=0)
    posts: list[PlannedPost] = Field(default_factory=list, max_length=10)
    place: OutsidePlace | None = None
    learned: str = Field("", max_length=1_500, description="What this run taught you about promoting this link")
    ideas: str = Field("", max_length=1_500)
    next_steps: str = Field("", max_length=1_000, description="What the next run should try")


class LinkPlacePayload(BaseModel):
    target_id: int
    promotion_id: int
    link_id: int
    action_id: int
    name: str
    url: str
    rules: str = ""
    why: str = ""
    link: str
    programme: str = ""
    offer: str = ""
    about: str = ""
    signup_name: str = ""
    signup_email: str = ""
    listing_url: str = ""  # this link's live listing at the place, if it has one already
    login_scope: Literal["affiliate"] = AFFILIATE_SCOPE
    resumed_after_joe: bool = False


# ── the Social Engine ───────────────────────────────────────────────────────


async def brand_channels(settings: Settings, config: AffiliateConfig) -> list[dict[str, Any]]:
    """The brand's profiles an ad may go to: connected, switched on, and not on a network that is never offered."""
    data = await SocialClient(settings).get("/channels", store_id=config.brand_store_id)
    return [
        c
        for c in data.get("channels") or []
        if c.get("enabled")
        and not c.get("disabled")
        and not c.get("missing_at")
        and c.get("provider") not in config.excluded_providers
    ]


def profile_label(channel: dict[str, Any]) -> str:
    """"Network: name", as the New task form and the notebook show a profile."""
    network = (channel.get("network") or {}).get("label") or str(channel.get("provider") or "").capitalize()
    return f"{network}: {channel.get('name') or channel.get('profile') or channel['channel_id']}"


def ad_label(config: AffiliateConfig, channel: dict[str, Any]) -> str:
    return config.ad_labels.get(str(channel.get("provider") or ""), config.ad_labels["default"])


async def template_choices(settings: Settings) -> dict[str, dict[str, Any]]:
    """What the New task form adds to the template's two list fields: the choices for "how often", and a tick box
    per profile. With the Social Engine down there are no profiles to tick and the task still queues."""
    try:
        config = affiliate.load_config()
    except AffiliateError:
        return {}  # queuing the task says what is wrong with the settings file
    try:
        channels = await brand_channels(settings, config)
    except SocialError:
        channels = []
    ticked = [c["channel_id"] for c in channels if c.get("provider") not in config.unticked_providers]
    return {
        "how_often": {
            "options": [{"value": name, "label": name.capitalize()} for name in config.frequencies],
            "default": config.default_frequency,
        },
        "profiles": {
            "options": [{"value": c["channel_id"], "label": profile_label(c)} for c in channels],
            "multiple": True,
            "default": ",".join(ticked),
        },
    }


async def ask_grok(ctx: RunContext[JobDeps], question: str) -> str:
    """Ask Grok for angles, hooks or sharper copy. It has no live knowledge and can't browse: use web_search for
    anything current, and never take facts about the offer from it."""
    config = affiliate.load_config()
    body = {"store_id": config.brand_store_id, "question": question[:4_000]}
    try:
        data = await SocialClient(ctx.deps.settings).post("/ask", body, http_timeout=config.engine_timeout_seconds)
    except SocialError as exc:
        return f"[Grok isn't available right now ({exc}). Carry on without it.]"
    return str(data.get("answer") or "[Grok gave no answer.]")


async def refresh_numbers(settings: Settings, links: AffiliateStore, link_id: int) -> None:
    """Ask the Social Engine how the latest posts did and keep each one's status and numbers with its action."""
    config, client = links.config, SocialClient(settings)
    rows = [*links.open_post_actions(link_id), *links.actions(link_id, limit=config.recent_actions)]
    for action in {row["id"]: row for row in rows}.values():
        if action["kind"] != "post" or action["status"] == "dropped":
            continue  # a failed post is asked about too: the engine may try it again
        if not action["post_id"]:
            # Recorded, but the engine's answer never came: it may have the post, so the action keeps its day.
            if not action["note"]:
                links.update_action(action["id"], note=NO_ANSWER)
            continue
        try:
            data = await client.get(f"/posts/{action['post_id']}", store_id=config.brand_store_id)
        except SocialError:
            continue  # the numbers it has stay; the next run asks again
        fields: dict[str, Any] = {}
        rows = [
            {name: row[name] for name in config.post_numbers if _is_number(row.get(name))}
            for row in data.get("metrics") or []
            if isinstance(row, dict)
        ]
        if rows := [row for row in rows if row]:
            fields["metrics"] = rows
        post = data.get("post") or {}
        status = ENGINE_STATUS.get(str(post.get("status") or ""))
        if status and status != action["status"]:
            fields["status"] = status
        # The engine can move a post to another day (a retry, an edit): the ceiling counts the day it has now.
        target = next((t for t in post.get("targets") or [] if t.get("channel_id") == action["channel_id"]), {})
        when = target.get("scheduled_at") or post.get("scheduled_at")
        if _is_number(when) and when > 0:
            fields["scheduled_for"] = datetime.fromtimestamp(when, links.tz).date()
        links.update_action(action["id"], **fields)


def _is_number(value: Any) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)


# ── the text that goes out ──────────────────────────────────────────────────

_SIGN = r"(?:[£$€¥₹]|(?<![a-z])(?:gbp|usd|eur|jpy|inr)(?![a-z]))"
_NUM = r"\d+(?:,\d{3})*(?:\.\d+)?"
_SCALE = {"k": 3, "thousand": 3, "grand": 3, "m": 6, "mn": 6, "million": 6, "b": 9, "bn": 9, "billion": 9}
_MONEY_WORD = r"pounds?|quid|gbp|dollars?|bucks?|usd|euros?|eur|yen|jpy|rupees?|inr|pence|p|cents?"
_COUNT_WORD = (
    "one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|thirteen|fourteen|fifteen|sixteen|seventeen"
    "|eighteen|nineteen|twenty|thirty|forty|fifty|sixty|seventy|eighty|ninety|hundreds?|thousands?|millions?"
    "|billions?|half|dozens?|tens|couple|few|several"
)
_FIGURE = re.compile(
    # £50, $5k, £1 million
    rf"(?P<sign>{_SIGN})\s?(?P<a>{_NUM})(?:\s?(?P<a_scale>{'|'.join(_SCALE)})\b)?"
    # 50$, 50 bucks, 20%, 3 million dollars (a sign with a number after it belongs to that number)
    rf"|(?P<b>{_NUM})(?:\s?(?P<b_scale>{'|'.join(_SCALE)})\b)?\s?"
    rf"(?P<unit>{_SIGN}(?!\s?\d)|%|per\s?cent\b|(?:{_MONEY_WORD})\b)"
    # 5k, 5 grand, 2 million: no currency, still an amount
    rf"|(?P<c>{_NUM})\s?(?P<c_scale>k|grand|thousand|million|billion)\b"
    # 2x, 10× (but not a size like 1080 x 1920)
    rf"|(?P<x>{_NUM})\s?[x×](?!\w|\s?\d)"
    # five hundred pounds, fifty per cent, five grand
    rf"|\b(?P<words>(?:(?:{_COUNT_WORD})\b(?:[\s-]+(?:and|of|a)\b)?[\s-]+)+(?:{_MONEY_WORD}|grand|per\s?cent)\b)",
    re.IGNORECASE,
)
# A currency word's first letter → its sign (pounds, quid, gbp, dollars, bucks, usd, euros, yen, jpy, rupees, inr);
# pence and cents are units of their own, so 50p is never taken for £50.
_CURRENCY = {"p": "£", "q": "£", "g": "£", "d": "$", "b": "$", "u": "$", "e": "€", "y": "¥", "j": "¥", "r": "₹",
             "i": "₹", "c": "cents"}  # fmt: skip
# The amount after "received", "got" and the like: a number alone ("I got 3 emails") is no claim about money.
_AMOUNT = rf"(?:\w+\s+){{0,2}}?(?:{_SIGN}|{_NUM}\s?(?:{_SIGN}|k\b|(?:{_MONEY_WORD})\b))"
_PAID = (  # being paid, in the past or as the speaker's own
    r"(?:earned|earnt|(?:got|been|was|were) paid|cashed out|withdrew)\b"
    r"|made\s+(?:[£$€¥₹]|\d|money\b|cash\b)"
    rf"|(?:received|pocketed|banked|got|took home)\s+{_AMOUNT}"
)
_EARNED = re.compile(
    # "I earned…", "we get paid…", "I'm making money…"
    r"\b(?:i|we)\b[^.!?\n]{0,30}?\b(?:earn(?:ing)?\b|(?:get|getting) paid\b"
    rf"|ma(?:ke|king)\s+(?:[£$€¥₹]|\d|money\b|cash\b)|{_PAID})"
    # no subject, at the start of a sentence or after "and": "Made $50…", "Just cashed out…", "…and got paid $50"
    r"|(?:^|[^\w\s'’-]|\b(?:and|then|but)\b)\s*(?:(?:just|finally|already|actually|recently|even|also|so|literally)\s+)*"
    rf"(?:{_PAID})"
    # "paid me", "my first payout", "landed in my account"
    rf"|\b(?:paid|pays|paying) me\b|\b(?:sent|gave|got|owes?) me\s+{_AMOUNT}"
    r"|\bmy\s+(?:\w+\s+)?(?:payouts?|payments?|earnings|pay\s?cheques?|paychecks?|commissions?|income|profits?"
    r"|withdrawals?|cash\s?outs?)\b"
    r"|\b(?:in|into|hit|hits|to) my\s+(?:\w+\s+)?(?:account|bank|paypal|wallet)\b"
    # "Me: $50 richer"
    rf"|\bme\b[^\w.!?\n]{{0,3}}{_SIGN}\s?\d",
    re.IGNORECASE | re.MULTILINE,
)


def _without_label(text: str, label: str) -> str:
    """`text` without the ad label wherever it stands as a word of its own ("#ad-free" and "#advert" stay)."""
    return re.sub(rf"[ \t]*(?<![\w-]){re.escape(label)}(?![\w-])", "", text, flags=re.IGNORECASE).strip()


def final_text(post: PlannedPost, link: str, label: str, position: str) -> tuple[str, str]:
    """(the text to publish, the first comment). Code, not the model, puts the ad label and the link in: the label
    first or last, the link on its own last line or as the first comment. A label the model wrote is never trusted:
    it is taken out and code's own always goes in. The link is not added twice."""
    text = _without_label(post.text, label)
    has_link = link in text
    text = f"{label} {text}".strip() if position == "start" else f"{text} {label}".strip()
    if has_link:
        return text, ""
    if post.link_in == "first_comment":
        return text, link
    return f"{text}\n{link}", ""


def figures(text: str) -> dict[tuple[str, Decimal | str], str]:
    """Every amount in `text` → how it was written. An amount is (currency or %, the number), with "k" or "million"
    worked in, so £1 million is not £1; ("x", 2) for "2x"; ("", 5000) for "5k" with no currency. One written in
    words can't be worked out: it is ("words", the words), which only the same words elsewhere match."""
    found: dict[tuple[str, Decimal | str], str] = {}
    for match in _FIGURE.finditer(text or ""):
        if match["words"]:
            found.setdefault(("words", " ".join(re.split(r"[\s-]+", match["words"].lower()))), match[0].strip())
            continue
        number = match["a"] or match["b"] or match["c"] or match["x"]
        scale = (match["a_scale"] or match["b_scale"] or match["c_scale"] or "").lower()
        word = (match["unit"] or "").lower()
        if match["x"] or match["c"]:
            unit = "x" if match["x"] else ""
        elif word.startswith(("%", "per")):
            unit = "%"
        elif word in ("p", "pence"):
            unit = "pence"
        else:
            unit = (match["sign"] or word).lower()
            unit = unit if len(unit) == 1 else _CURRENCY[unit[0]]
        try:
            value = Decimal(number.replace(",", "")) * 10 ** _SCALE.get(scale, 0)
        except InvalidOperation:
            continue
        found.setdefault((unit, value.normalize()), match[0].strip())
    return found


def _core(text: str, link: str, config: AffiliateConfig) -> str:
    """A post's own words, to spot a reused text: no link, no ad label, one spacing, lower case."""
    text = text.replace(link, " ")
    for label in set(config.ad_labels.values()):
        text = re.sub(rf"(?<!\w){re.escape(label)}(?!\w)", " ", text, flags=re.IGNORECASE)
    return " ".join(text.split()).lower()


def page_text(wrapped: str) -> str:
    """The text inside web.fetch_text's untrusted-data wrapper."""
    return wrapped.split("\n", 1)[-1].rsplit("\n", 1)[0]


async def offer_with_terms(deps: JobDeps, links: AffiliateStore, link: dict[str, Any], brief: dict | None) -> str:
    """The stored offer text. The first time the brief names a terms page, that page is read and kept with it."""
    text = link["offer_text"] or ""
    url = str((brief or {}).get("terms_url") or "").strip()
    marker = f"[Terms page {url}]"
    if not url.startswith("https://") or marker in text:
        return text
    try:
        _, page = await web.fetch_text(url, deps.settings.fetch_max_chars, client=deps.http)
        page = page_text(page)
    except (web.BlockedURL, httpx.HTTPError) as exc:
        page = f"[It couldn't be read: {type(exc).__name__}]"
    text = f"{text}\n\n{marker}\n{page}"
    links.save_offer_text(link["id"], text)
    return text


# ── promote_link: one run ───────────────────────────────────────────────────

PLAN_INSTRUCTIONS = """\
Your job: promote one of Joe's own referral links (he is paid when someone signs up through it), as Joe, on his
personal profiles and on outside sites that welcome referral links. You plan and code does the posting. You are
given this link's notebook from earlier runs: carry on from it, don't start again.

1. First run only (there is no brief yet): read the offer page text you are given and the programme's referral
   terms (find them with web_search and fetch_page), then write the brief: the programme's name, what the offer
   is, who qualifies, what the new person gets, what Joe gets and when, what the terms forbid, where referral
   counts are shown, and the terms page's address. If the terms forbid sharing the link in public, set
   public_sharing_allowed to false and plan nothing.
2. Results: if the brief names a dashboard, open it in the browser and read how many people have signed up
   (referrals) and how many of those have paid out (paid_referrals). If it asks you to log in, leave both empty,
   say so once in `learned`, and carry on.
3. Research with web_search, ask_grok and pages: how other people promote this programme, new angles and formats,
   and outside sites that welcome referral links (referral-code directories first).
4. The plan:
   - posts: only for profiles listed as free today, one each at most, and only the profiles that suit this offer
     (not every profile every time). Each post has an angle, a format, a tone, the text, where the link goes
     (in the post, or in the first comment where the profile allows one) and, if you want a picture or the
     profile needs one, a description of it.
   - Don't write the link, any other web address, or the ad label: code adds the link and the label. Keep the
     text within the room given for that profile.
   - Honesty: first-person claims (using it, earning, being paid) come only from Joe's "My experience". Everything
     else comes from the offer page and the terms. Use a money amount or a percentage only as those pages state
     it. Promise no income.
   - Lean on what the notebook shows worked, always keep one new idea running, and never reuse a text.
   - place: at most one outside site whose own rules allow referral links. Read its rules first and say what
     they say. Give its exact address, one you saw. Never the programme's own site, and never groups,
     subreddits, comment threads or private messages. Another worker lists the link there.
   - learned, ideas, next_steps: your notes for the next run.
5. If the offer has ended, set offer_ended to true, give the reason, and plan nothing.

You only read: never sign up, log in or type into a page, and never open Joe's referral link in the browser.
"""


def render_link_prompt(payload: LinkPayload) -> str:
    experience = payload.my_experience.strip() or "(none given, so make no first-person claims about it)"
    return (
        f"Joe's request:\n{payload.brief}\n\n"
        f"The link (code adds it to every post; never write it and never open it in the browser): {payload.link}\n"
        f"About it, from Joe: {payload.about.strip() or '(nothing)'}\n"
        f'"My experience", in Joe\'s own words: {experience}\n'
    )


def _room(channel: dict[str, Any], label: str, link: str) -> str:
    limit = channel.get("max_length")
    if not limit:
        return "no length limit known"
    comment = int(limit) - len(label) - 1
    return (
        f"your text can be {comment - len(link) - 1} characters with the link in the post"
        + (f", {comment} with the link in the first comment" if channel.get("supports_comments") else "")
    )


def _action_line(action: dict[str, Any], names: dict[str, str]) -> str:
    where = action["place_name"] or names.get(action["channel_id"], action["channel_id"]) or "?"
    numbers = affiliate._numbers(action)
    state = f"{action['status']}; {numbers}" if numbers else action["status"]
    parts = [f"{action['created_at'][:10]} {action['kind']} on {where} [{state}]"]
    parts += [f"{name}: {action[name]}" for name in ("angle", "format", "tone") if action[name]]
    if action["note"]:
        parts.append(f"note: {action['note']}")
    if action["text"]:
        parts.append(f'"{affiliate._short(action["text"])}"')
    return "- " + "; ".join(parts)


async def prepare_link(deps: JobDeps, payload: LinkPayload) -> str:
    """The notebook for the first prompt: the brief, what was learned, how earlier posts did, sign-ups, the
    profiles free today, the places known, and the offer page as it reads now."""
    links = notebook(deps.store, deps.settings)
    config, link = links.config, links.find_link(payload.link)
    if link is None:
        return ""
    await refresh_numbers(deps.settings, links, link["id"])
    sync_listings(links, deps.store, link["id"])
    today = datetime.now(links.tz).date()
    try:
        channels, engine = {c["channel_id"]: c for c in await brand_channels(deps.settings, config)}, ""
    except SocialError as exc:
        channels, engine = {}, str(exc)
    names = {channel_id: profile_label(c) for channel_id, c in channels.items()}

    head = [f"Today is {today:%A %-d %B %Y}."]
    if link["brief"]:
        brief = json.dumps(link["brief"], ensure_ascii=False, indent=1)
        head.append(f"The brief (written on an earlier run):\n{brief}")
    else:
        head.append("There is no brief yet: this is the first run for this link, so write it.")
    if intended := links.notes(link["id"], "next", limit=1):
        head.append(f"What the last run meant to do next:\n{intended[0]['text']}")
    results = [r for r in links.results(link["id"]) if r["referrals"] is not None]
    head.append(
        "Sign-ups over time: "
        + (
            ", ".join(
                f"{r['day']}: {r['referrals']}" + (f" ({r['paid_referrals']} paid)" if r["paid_referrals"] else "")
                for r in results
            )
            if results
            else "not known yet."
        )
    )

    free = [channels[p] for p in links.free_profiles(link, today) if p in channels]
    if free:
        lines = [
            f"- {c['channel_id']} is {names[c['channel_id']]}: {_room(c, ad_label(config, c), link['link'])}; "
            f"first comment {'allowed' if c.get('supports_comments') else 'not possible'}; "
            f"picture {'needed' if c.get('media_required') else 'optional'}; ad label {ad_label(config, c)}"
            for c in free
        ]
        head.append("Profiles free today (posts may go to these and no others):\n" + "\n".join(lines))
    elif engine:
        head.append(f"No profile can take a post this run ({engine}). Plan no posts.")
    else:
        head.append("No profile is free today, so plan no posts. Research and an outside place are still wanted.")

    places = links.places()
    if places:
        lines = [
            f"- {p['name']} {p['url']} ({'we have an account' if p['has_account'] else 'no account yet'})"
            + (f": {p['rules']}" if p["rules"] else "")
            for p in places
        ]
        head.append(
            "Outside places already known (one listing per link per place: it is updated, not repeated):\n"
            + "\n".join(lines)
        )
    signups = config.max_new_signups_per_run > 0
    head.append(
        "A place that needs a new sign-up is allowed this run."
        if signups
        else "No new sign-ups this run: choose a place only if we already have an account there."
    )

    # The notebook itself, cut to the size the settings allow: the oldest lines go first.
    learned = links.notes(link["id"], "learned")
    rows = [(n["created_at"], f"- {n['created_at'][:10]} learned: {n['text']}") for n in learned]
    rows += [(a["created_at"], _action_line(a, names)) for a in links.actions(link["id"], limit=config.recent_actions)]
    lines = [text for _, text in sorted(rows, key=lambda row: row[0])]
    used = sum(len(part) for part in head)
    while lines and used + sum(len(line) + 1 for line in lines) > config.notebook_chars:
        lines.pop(0)
    if lines:
        head.append(
            "The notebook, oldest first (what was learned, and every post and listing with its numbers):\n"
            + "\n".join(lines)
        )
    head.append(f"The offer page, read just now:\n{wrap_untrusted(link['link'], link['offer_text'] or '')}")
    return "\n\n".join(head)


async def check_link_plan(ctx: RunContext[JobDeps], plan: LinkPlan) -> LinkPlan:
    """What code can check before anything goes out. Everything wrong is sent back to the model in one go."""
    deps = ctx.deps
    links = notebook(deps.store, deps.settings)
    config, link = links.config, links.find_link(deps.payload.link)
    if link is None or plan.offer_ended:
        return plan  # nothing is posted
    if link["brief"] is None and plan.brief is None:
        raise ModelRetry("This is the first run for this link, so the plan must include the brief.")
    brief = plan.brief.model_dump() if plan.brief else link["brief"]
    if not brief["public_sharing_allowed"]:
        return plan  # the link is paused and nothing is posted
    problems: list[str] = []

    try:
        channels = {c["channel_id"]: c for c in await brand_channels(deps.settings, config)}
    except SocialError:
        channels = {}
    free = [p for p in links.free_profiles(link, datetime.now(links.tz).date()) if p in channels]
    sources = "\n".join((await offer_with_terms(deps, links, link, brief), link["about"], link["my_experience"]))
    allowed = figures(sources)
    went_out = [a for a in links.actions(link["id"]) if a["kind"] == "post" and a["status"] in COUNTED]
    used = {_core(a["text"], link["link"], config) for a in went_out}
    seen_channels: set[str] = set()
    seen_texts: set[str] = set()
    for post in plan.posts:
        name = post.channel_id
        if name not in free:
            problems.append(
                f"The profile '{name}' isn't free today. "
                + (f"Use only: {', '.join(free)}." if free else "No profile is free, so return no posts.")
            )
            continue
        channel, name = channels[name], profile_label(channels[name])
        if post.channel_id in seen_channels:
            problems.append(f"{name} is used more than once: one post per profile.")
        seen_channels.add(post.channel_id)
        text, comment = final_text(post, link["link"], ad_label(config, channel), config.ad_label_position)
        limit = channel.get("max_length")
        if limit and len(text) > int(limit):
            problems.append(
                f"The post for {name} is too long: {len(text)} characters with the ad label and the link, and the "
                f"limit is {limit}. Cut at least {len(text) - int(limit)} characters."
            )
        if comment and not channel.get("supports_comments"):
            problems.append(f'{name} has no first comment: put the link in the post (link_in "post").')
        if channel.get("media_required") and not post.image_prompt.strip():
            problems.append(f"{name} needs a picture: describe one in image_prompt.")
        if extra := [u for u in parse_urls(post.text) if u != link["link"]]:
            problems.append(
                f"Take the web address out of the post for {name} ({', '.join(extra)}): code adds Joe's link."
            )
        said = f"{post.text}\n{post.image_prompt}"  # the picture's words are part of the ad
        if unknown := [written for key, written in figures(said).items() if key not in allowed]:
            problems.append(
                f"The post for {name} (its text or picture) states {', '.join(unknown)}, which is not on the offer "
                'page, the terms page, in "About it" or in "My experience". Use only figures stated there, written '
                "in digits, or leave them out."
            )
        if not link["my_experience"].strip() and (claim := _EARNED.search(said)):
            problems.append(
                f'The post for {name} (its text or picture) says "{claim[0].strip()}", but "My experience" is '
                "empty: make no claim that Joe earned or was paid anything."
            )
        core = _core(post.text, link["link"], config)
        if core in used:
            problems.append(f"The text for {name} was already used for this link. Write a new one.")
        elif core in seen_texts:
            problems.append(
                f"The post for {name} has the same text as another post in this plan. Write each one fresh."
            )
        seen_texts.add(core)

    if plan.place is not None:
        host, own = host_of(plan.place.url), {host_of(link["link"])}
        known = _seen(deps) | {host_of(p["url"]) for p in links.places()}
        if not plan.place.url.startswith("https://") or not host:
            problems.append("Give the outside place's full address, starting with https://")
        elif _known(host, own):
            problems.append(
                f"{plan.place.url} is the programme's own site, not an outside place. Choose another or none."
            )
        elif not _known(host, known):
            problems.append(
                f"The place {plan.place.url} never came up in your searches or pages. Find it with web_search or "
                "open it, or leave it out. Never guess an address."
            )
    if problems:
        raise ModelRetry("Fix these and return the plan again:\n- " + "\n- ".join(problems))
    return plan


def _configure_link(agent: Any) -> None:
    agent.output_validator(check_link_plan)


async def link_starting(store: JobStore, job: Any, browser: Any, settings: Settings) -> str | None:
    """Save the link (Joe's own request also updates it and makes it active again) and read its page. A returned
    message cancels the run: the settings file is broken, the link is no longer active, or its page didn't load."""
    payload = LinkPayload.model_validate(job.payload)
    try:
        links = notebook(store, settings)
        link = links.upsert_link(
            payload.link, about=payload.about, my_experience=payload.my_experience, how_often=payload.how_often,
            profiles=payload.profiles, update=job.created_by != SCHEDULE and not job.checkpoint,
        )  # fmt: skip
    except AffiliateError as exc:
        return str(exc)
    if link["status"] != "active":
        return f"This link is {link['status']}, so the run was skipped."
    try:
        _, page = await web.fetch_text(payload.link, settings.fetch_max_chars)
        text = page_text(page)
        problem = text if text.startswith(UNREAD) else ""
    except (web.BlockedURL, httpx.HTTPError) as exc:
        problem = str(exc) or type(exc).__name__
    if problem:
        links.finish_run(link["id"], ok=False, today=datetime.now(links.tz).date())
        return f"The link's page didn't load ({problem[:200]}), so nothing was done. It is tried again tomorrow."
    links.save_offer_text(link["id"], text)
    return None


async def link_finished(fin: Finish) -> None:
    """Act on the plan: keep the brief, notes and counts, send the posts to the Social Engine, queue the outside
    place, and set the next run. A run that didn't finish is tried again tomorrow."""
    store, job = fin.store, fin.job
    links = notebook(store, fin.settings)
    payload = LinkPayload.model_validate(job.payload)
    link = links.find_link(payload.link)
    if link is None:
        return
    today = datetime.now(links.tz).date()
    if fin.status != "done" or fin.output is None:
        links.finish_run(link["id"], ok=False, today=today)
        return
    if links.has_actions(job.id) or any(n["job_id"] == job.id for n in links.notes(link["id"])):
        return  # already acted on: nothing is ever posted twice
    plan = LinkPlan.model_validate(fin.output)
    link_id = link["id"]
    if plan.brief is not None:
        links.save_brief(link_id, plan.brief.model_dump(), plan.brief.programme)
    for kind, text in (("learned", plan.learned), ("ideas", plan.ideas), ("next", plan.next_steps)):
        links.add_note(link_id, job.id, kind, text)
    if plan.referrals is not None or plan.paid_referrals is not None:
        links.add_result(link_id, today, plan.referrals, plan.paid_referrals)
    link = links.get_link(link_id)
    brief = link["brief"] or {}

    stop: tuple[str, str, str] | None = None  # (the link's new status, why, what Joe is told)
    if plan.offer_ended:
        reason = plan.ended_reason.strip() or "The offer has ended."
        stop = ("ended", reason, f"This offer has ended, so I've stopped promoting it. {reason}")
    elif brief and not brief.get("public_sharing_allowed", True):
        reason = "The programme's terms don't allow sharing the link in public."
        stop = ("paused", reason, f"{reason} I've paused it and posted nothing. {brief.get('bans') or ''}".strip())
    if stop:
        links.set_status(link_id, stop[0], stop[1])
        links.add_note(link_id, job.id, "notice", stop[2])
        links.finish_run(link_id, ok=True, today=today)
        return

    if link["status"] != "active":  # Joe paused it, or it ended, while the run worked: nothing goes out
        links.finish_run(link_id, ok=False, today=today)
        return

    none_free = bool(link["profiles"]) and not links.free_profiles(link, today)
    engine_ok = await _send_posts(fin.settings, links, link, job.id, plan.posts, today)
    if plan.place is not None:
        _queue_place(fin, links, link, plan.place)
    # A run the Social Engine took nothing from, or that found every profile taken, doesn't count: the link goes
    # again tomorrow instead of waiting out its whole "how often".
    links.finish_run(link_id, ok=engine_ok and not none_free, today=today)


async def _send_posts(
    settings: Settings, links: AffiliateStore, link: dict[str, Any], job_id: int, posts: list[PlannedPost], today: date
) -> int:
    """Hand each post to the Social Engine and record it. Returns False when the engine couldn't be reached (so
    the planner was told no profile was free), or when it took none of the posts."""
    if not posts and not link["profiles"]:
        return True  # a link with no profiles has nothing to ask the engine
    config, client = links.config, SocialClient(settings)
    try:
        channels, down = {c["channel_id"]: c for c in await brand_channels(settings, config)}, ""
    except SocialError as exc:
        channels, down = {}, str(exc)
    failed = 0
    for post in posts:
        details = {"kind": "post", "channel_id": post.channel_id, "angle": post.angle, "format": post.format,
                   "tone": post.tone, "link_in": post.link_in}  # fmt: skip
        channel = channels.get(post.channel_id)
        days = [d for d in (today, today + timedelta(days=1)) if post.channel_id in links.free_profiles(link, d)]
        if channel is None or not days:
            why = down or (
                "That profile isn't connected and switched on in Social Autopilot."
                if channel is None
                else "That profile already has an ad today and tomorrow."
            )
            links.add_action(link["id"], job_id, **details, text=post.text, status="dropped", note=why)
            continue
        text, comment = final_text(post, link["link"], ad_label(config, channel), config.ad_label_position)
        # Recorded before the engine is asked, so a crash in between can never lead to a second ad that day.
        action_id = links.add_action(
            link["id"], job_id, **details, text=text, scheduled_for=days[0], status="scheduled"
        )
        body = {
            "store_id": config.brand_store_id, "channel_id": post.channel_id, "text": text, "first_comment": comment,
            "image_prompt": post.image_prompt.strip(), "dedupe_key": f"affiliate:{job_id}:{post.channel_id}",
        }  # fmt: skip
        sent, why, unknown = None, "", False
        for day in days:
            try:
                answer = await _ready_post(client, {**body, "day": day.isoformat()}, config.engine_timeout_seconds)
            except SocialError as exc:
                why, failed, unknown = str(exc), failed + 1, not exc.refused
                break
            if answer.get("ok"):
                sent = answer
                when = answer.get("scheduled_at")
                on = datetime.fromtimestamp(float(when), links.tz).date() if when else day
                links.update_action(
                    action_id, post_id=str(answer.get("post_id") or ""), scheduled_for=on,
                    note="; ".join(str(w) for w in answer.get("warnings") or []),
                )  # fmt: skip
                break
            why = str(answer.get("message") or "No time left that day.")
        if unknown:  # the engine may still publish it, so the action keeps its day
            links.update_action(action_id, note=f"{NO_ANSWER} ({why})")
        elif sent is None:
            links.update_action(action_id, status="dropped", note=why)
    return not down and not (posts and failed == len(posts))


async def _ready_post(client: SocialClient, body: dict[str, Any], http_timeout: int) -> dict[str, Any]:
    """Hand one post to the engine. With no answer (a timeout, unreachable, a 5xx) ask once more: the same
    `dedupe_key` gives the first post's answer and creates nothing new. Raises the last SocialError."""
    try:
        return await client.post("/ready-posts", body, http_timeout=http_timeout)
    except SocialError as exc:
        if exc.refused:
            raise
    return await client.post("/ready-posts", body, http_timeout=http_timeout)


def _queue_place(fin: Finish, links: AffiliateStore, link: dict[str, Any], found: OutsidePlace) -> None:
    """One `promote_link_post` job for the outside site, with its place row (so the needs-you page, Telegram's
    card and the Done button work as they do for an event) and its listing in the notebook."""
    store, job, config = fin.store, fin.job, links.config
    place = links.upsert_place(found.url, found.name, found.rules)
    details = {"kind": "listing", "place_id": place["id"]}
    if not place["has_account"] and config.max_new_signups_per_run < 1:
        links.add_action(
            link["id"], job.id, **details, status="skipped",
            note="It would need a new sign-up, and new sign-ups are switched off (max_new_signups_per_run).",
        )  # fmt: skip
        return
    live = [
        a["result_url"]
        for a in links.actions(link["id"])
        if a["kind"] == "listing" and a["place_id"] == place["id"] and a["status"] in DONE_OK and a["result_url"]
    ]
    ps = PromotionStore(store)
    target_id = ps.add(job.id, kind="listing", name=found.name, url=found.url, why=found.why)
    action_id = links.add_action(link["id"], job.id, **details, status="scheduled")
    brief = link["brief"] or {}
    child = LinkPlacePayload(
        target_id=target_id, promotion_id=job.id, link_id=link["id"], action_id=action_id, name=found.name,
        url=found.url, rules=found.rules, why=found.why, link=link["link"], programme=link["programme"],
        offer=str(brief.get("offer") or ""), about=link["about"], signup_name=config.signup_name,
        signup_email=AffiliateMailbox(store).get()["address"], listing_url=live[-1] if live else "",
    )  # fmt: skip
    child_id, _ = store.enqueue(
        PROMOTE_LINK_POST.type,
        f"{link['programme'] or host_of(link['link'])} → {found.name}"[:120],
        child.model_dump(mode="json"),
        PROMOTE_LINK_POST.tool_names,
        priority=1,
        created_by="affiliate",
        parent_id=job.id,
        idempotency_key=f"affiliate-place:{job.id}",
    )
    ps.update(target_id, status="queued", job_id=child_id, scheduled_at=iso(now()))


# ── promote_link_post: one outside place ────────────────────────────────────

POST_INSTRUCTIONS = """\
Your job: list one of Joe's referral links on one outside website, by yourself, in Joe's own Chrome. Work
carefully, like a person who wants it done right first time. Only use tabs you opened.

1. Read the site's own rules first (rules, guidelines, FAQ or the submit page). If referral links aren't welcome
   there, finish with status skipped and say what the rules say.
2. One live listing per link per place. If an address of our listing is given, open it and bring it up to date
   instead of adding another; if you find the link already listed, finish with status already_listed and its
   address. Never post it twice.
3. Logins: saved_logins lists the ones for this work and type_saved_login fills a username or password (you never
   see passwords). If there is no account and joining is free, sign up with exactly the name and email given
   below: call save_new_login first, then use type_saved_login for the password box. Use check_inbox for the code
   or link the site emails, and open a link with open_page. Never guess a code.
4. Add the listing with what you were given: the programme's name, what the offer is, and the link exactly as it
   is written (don't shorten or change it). Say plainly that it is a referral link. Don't promise earnings.
5. Press the final Submit / Post / Publish button yourself. Then open the listing to check it's live (or waiting
   for the site's approval) and finish with status posted and its address.

Never open any of Joe's referral links: signing up through one is fraud. Paste the link, don't visit it.
Call ask_joe and say exactly what he must do for a code sent to a phone, a payment, an ID check, or a check you
can't pass. Never pay. Only enter details you were given; never make anything up, and leave optional boxes you
have nothing for empty. Don't message people, change account settings or delete anything. If the site is broken
or refuses, finish with status failed and say why in the note.
"""


def render_place_prompt(p: LinkPlacePayload) -> str:
    lines = [
        f"Place: {p.name} {p.url}",
        f"Why it was chosen: {p.why}" if p.why else "",
        f"What its rules were found to say: {p.rules}" if p.rules else "",
        f"Our listing there already (update this one): {p.listing_url}" if p.listing_url else "",
        f"Name for a new sign-up: {p.signup_name}",
        f"Email for a new sign-up: {p.signup_email or '(the mailbox is not set up: use a saved login, or ask_joe)'}",
        "Joe has just finished what you asked him to do here. Carry on from the start." if p.resumed_after_joe else "",
    ]
    details = {"programme": p.programme, "offer": p.offer, "about": p.about, "link": p.link}
    return (
        "\n".join(line for line in lines if line)
        + "\n\nWhat to list (paste the link exactly; never open it):\n"
        + wrap_untrusted("the affiliate link's details", json.dumps(details, ensure_ascii=False, indent=1))
    )


def _copy_place(links: AffiliateStore, action: dict[str, Any], target: dict[str, Any]) -> str:
    """Bring a listing in the notebook up to date with its place row. Returns the listing's status."""
    status = target["status"] if target["status"] in (*TERMINAL, "needs_you") else "scheduled"
    note = (target["need_reason"] if status == "needs_you" else target["note"]) or ""
    links.update_action(action["id"], status=status, note=note, result_url=target["result_url"] or "")
    return status


def sync_listings(links: AffiliateStore, store: JobStore, link_id: int) -> None:
    """Joe's Done and Skip buttons, and the day's wait running out, change only the place row: copy what happened
    to each listing that is still open. A run has one outside place at most, so the run's place is the listing's."""
    ps = PromotionStore(store)
    for action in links.actions(link_id):
        is_open = action["kind"] == "listing" and action["status"] in OPEN_LISTING and action["job_id"]
        if is_open and (targets := ps.for_promotion(action["job_id"])):
            _copy_place(links, action, targets[0])


async def link_place_starting(store: JobStore, job: Any, browser: Any, settings: Settings) -> str | None:
    """The event poster's start hook, after one check of its own: a link Joe paused, or that ended, since its run
    planned this place is not listed there. A returned message cancels the job."""
    try:
        links = notebook(store, settings)
    except AffiliateError as exc:
        return str(exc)
    link = links.find_link(LinkPlacePayload.model_validate(job.payload).link)
    if link is not None and link["status"] == "active":
        return await place_starting(store, job, browser, settings)
    reason = f"The link is {link['status'] if link else 'gone'}, so it wasn't listed here."
    ps = PromotionStore(store)
    if target := ps.by_job(job.id):
        ps.update(target["id"], status="skipped", note=reason)
        if browser is not None:  # a tab kept open for Joe, if this place was waiting for him
            await browser.release(f"login:{need_owner(target['id'])}")
    if action := links.action_for_child(job.id):
        links.update_action(action["id"], status="skipped", note=reason)
    return reason


async def link_place_finished(fin: Finish) -> None:
    await place_finished(fin)
    links = notebook(fin.store, fin.settings)
    action = links.action_for_child(fin.job.id)
    target = PromotionStore(fin.store).by_job(fin.job.id)
    if action is None or target is None:
        return
    status = _copy_place(links, action, target)
    if action["place_id"]:
        accounts = AccountStore(fin.store, fin.settings.path(fin.settings.profiles_dir))
        host = host_of(target["url"])
        changes: dict[str, Any] = {}
        # A login an affiliate job may use there (its own or a shared one) means a later listing is no new sign-up.
        if status in DONE_OK or any(host_matches(host, a["login_url"]) for a in accounts.list(AFFILIATE_SCOPE)):
            changes["has_account"] = True
        if status in DONE_OK:
            changes["last_used"] = now()
        links.update_place(action["place_id"], **changes)


PROMOTE_LINK = TaskSpec(
    type="promote_link",
    summary="Promote an affiliate link: plan posts for your own profiles and one outside site, on a schedule",
    instructions=PLAN_INSTRUCTIONS,
    payload_model=LinkPayload,
    output_type=LinkPlan,
    tools=(
        Tool(web_search, takes_ctx=True),
        Tool(fetch_page, takes_ctx=True),
        *b.tools(b.READ_TOOLS),
        Tool(ask_grok, takes_ctx=True),
    ),
    render_prompt=render_link_prompt,
    configure=_configure_link,
    prompt_field="brief",
    value_fields=("link", "about", "my_experience", "how_often", "profiles"),
    # "how_often" left empty, as on a form nobody touched: it takes the settings file's `default_frequency`.
    sample_values={"link": "https://example.com/r/abc", "how_often": ""},
    multiline_fields=("about", "my_experience"),
    prepare=prepare_link,
    on_start=link_starting,
    on_finish=link_finished,
    history_processors=(b.keep_recent_pages,),
    limits=lambda: run_limits("planner"),
    uses_browser=True,
)

PROMOTE_LINK_POST = TaskSpec(
    type="promote_link_post",
    summary="List an affiliate link on one outside site (made by an affiliate link's run)",
    instructions=POST_INSTRUCTIONS,
    payload_model=LinkPlacePayload,
    output_type=PlaceResult,
    tools=(
        *b.tools(b.READ_TOOLS, b.ACT_TOOLS, b.LOGIN_TOOLS),
        Tool(web_search, takes_ctx=True),
    ),
    render_prompt=render_place_prompt,
    configure=_configure_post,
    prompt_field="name",
    on_start=link_place_starting,
    on_finish=link_place_finished,
    history_processors=(b.keep_recent_pages,),
    limits=lambda: run_limits("poster"),
    uses_browser=True,
)
