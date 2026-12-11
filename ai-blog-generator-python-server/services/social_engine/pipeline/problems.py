"""Respond to refused posts, and move posts that are about to be refused.

`handle_failed_target` decides what happens to one failed channel version:

1. a rule in rules/platform_problems.json that matches the error message
   answers at once (e.g. YouTube's shared daily allowance ran out → learn from
   it and send the post again after the reset);
2. a message no rule knows is read by the AI model (`ai/diagnose.py`), which
   picks from the same responses; its answer is remembered for that message;
3. a post whose own text was refused ("fix_post") is changed before it goes
   again: shortened without the model for a known "too long", otherwise
   rewritten by the model and checked (`ai/repair.py`);
4. anything else is left failed with a plain explanation of what the owner
   should do.

Before any of that, a channel whose last `pause_channel_after_failures` posts
all failed is switched off and its waiting posts withdrawn (`_pause_if_failing`).

Postiz refuses a whole request when one channel version in it is wrong. The
error names that network; the other versions are sent again as they were.

`protect_scheduled` is the look-ahead: posts already waiting in Postiz at a
time their network is now known to refuse are moved before they fail.

Automatic retries and fixes are capped (`max_auto_retries`, a rule's own
`max_retries`, `fix.max_auto_fixes`), never made for a post that may already
be live (`never_retry`), and never for a post older than `retry_max_age_days`.
"""
from __future__ import annotations

import hashlib
import logging
import re
import time
from datetime import date, datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from db.social_engine import config_store, observability
from db.social_engine import posts as post_store

from ..activity import record
from ..context import load_store_context
from ..errors import SocialEngineError, ValidationError, describe
from ..jobs.queue import enqueue
from ..models import READY_TEXT, caption_limit, profile_for, ready_day
from ..scheduling.allowance import (
    AllowanceWindow, ProblemRule, ProblemRules, load_rules, note_used_up, relax_windows, window_for, windows_for,
)
from ..scheduling.fill import channel_cap
from ..scheduling.slots import SlotPlanner
from .ready_post import time_on_day

logger = logging.getLogger("ai_blog_server.social_engine.pipeline")

RETRIES_KEY = "problem_retries"   # post options: target id → automatic retries already made
FIXES_KEY = "problem_fixes"       # post options: target id → automatic changes already made to its text
NOTED_KEY = "problem_noted"       # post options: problems already explained to the owner (said once)
_DIAGNOSIS_PREFIX = "problem:diagnosis:"
_EXTRAS_PREFIX = "problem:extras:"   # engine state: times of the posts added to a channel's days by a retry
_PAUSED_PREFIX = "problem:paused:"   # engine state: when a channel was last switched off for failing in a row
_STEP_SECONDS = 300
_SEARCH_DAYS = 14
_RETRY_RESPONSES = ("wait_for_reset", "retry_later", "retry_next_day")
_BLAMED = re.compile(r'"provider"\s*:\s*"([^"]+)"')   # Postiz names the network whose version it refused


def _utc(ts: int) -> datetime:
    return datetime.fromtimestamp(int(ts), tz=timezone.utc)


def _local(ts: int, zone: ZoneInfo) -> str:
    return _utc(ts).astimezone(zone).strftime("%a %d %b %H:%M")


def _hhmm(value: str) -> tuple[int, int]:
    hours, minutes = value.split(":", 1)
    return int(hours), int(minutes)


def _blamed_provider(message: str) -> str:
    found = _BLAMED.search(message or "")
    return found.group(1).strip().lower() if found else ""


def _message_key(provider: str, message: str) -> str:
    """The same problem with different ids or numbers in it is still the same problem."""
    text = re.sub(r"\d+", "#", " ".join((message or "").casefold().split()))
    return hashlib.sha1(f"{provider}|{text}".encode("utf-8")).hexdigest()[:20]


# ---------------------------------------------------------------------------
# Choosing the new time
# ---------------------------------------------------------------------------

def _into_posting_hours(moment: datetime, schedule) -> datetime:
    """Without an allowance window, a retry still goes out inside the store's posting hours."""
    zone = ZoneInfo(schedule.timezone)
    local = moment.astimezone(zone)
    start = local.replace(hour=_hhmm(schedule.window_start)[0], minute=_hhmm(schedule.window_start)[1],
                          second=0, microsecond=0)
    end = local.replace(hour=_hhmm(schedule.window_end)[0], minute=_hhmm(schedule.window_end)[1],
                        second=0, microsecond=0)
    if end <= start:      # posting hours cross midnight: any time is as good as another
        return moment
    if local < start:
        return start.astimezone(timezone.utc)
    if local > end:
        return (start + timedelta(days=1)).astimezone(timezone.utc)
    return moment


async def free_moment(
    store_id: str, channel: dict, start: datetime, *, window: AllowanceWindow | None, rules: ProblemRules,
    settings, skip_target_ids: tuple[str, ...] = (),
) -> int:
    """First time at or after `start` that the channel can take one more post, on top of its normal ones.

    A day takes at most `extra_posts_per_day` of these (and never more than its normal number plus that), and
    the post keeps `retry_spacing_minutes` away from the channel's other posts. With an allowance window, a
    "day" is the allowance's own day (reset to reset) and the time stays inside the window. The chosen time is
    remembered as one of that day's extras.
    """
    schedule = settings.schedule
    zone = ZoneInfo(schedule.timezone)
    start = start.astimezone(timezone.utc)
    moment = window.next_open(start) if window else _into_posting_hours(start, schedule)
    rows = await post_store.capacity_targets(
        store_id, int(moment.timestamp()) - 2 * 86400, int(moment.timestamp()) + (_SEARCH_DAYS + 2) * 86400,
    )
    taken = sorted(int(r["scheduled_at"]) for r in rows if r["channel_id"] == str(channel["channel_id"])
                   and r.get("scheduled_at") and r.get("id") not in skip_target_ids)
    cap = channel_cap(settings, channel) + rules.extra_posts_per_day
    spacing = rules.retry_spacing_minutes * 60
    first = int(moment.timestamp())
    extras_key = f"{_EXTRAS_PREFIX}{store_id}:{channel['channel_id']}"
    extras = [int(ts) for ts in await observability.get_state(extras_key, []) or [] if int(ts) > first - 2 * 86400]

    async def chosen(ts: int) -> int:
        await observability.set_state(extras_key, sorted(extras + [ts]))
        return ts

    for _ in range(_SEARCH_DAYS):
        if window:
            day_start, day_end = window.last_reset(moment), window.next_reset(moment)
            close = window.closes(moment)
        else:
            local = moment.astimezone(zone)
            day_start = local.replace(hour=0, minute=0, second=0, microsecond=0)
            day_end = day_start + timedelta(days=1)
            close = local.replace(hour=_hhmm(schedule.window_end)[0], minute=_hhmm(schedule.window_end)[1],
                                  second=0, microsecond=0)
            if close <= local:
                close = day_end
        used = sum(1 for ts in taken if day_start.timestamp() <= ts < day_end.timestamp())
        added = sum(1 for ts in extras if day_start.timestamp() <= ts < day_end.timestamp())
        if used < cap and added < rules.extra_posts_per_day:
            ts = int(moment.timestamp())
            while ts <= close.timestamp():
                if all(abs(ts - other) >= spacing for other in taken):
                    return await chosen(ts)
                ts += _STEP_SECONDS
        moment = window.next_open(day_end) if window else _into_posting_hours(day_end, schedule)
    return await chosen(first)


async def _retry_start(
    response: str, *, now: int, wait_minutes: int, window: AllowanceWindow | None, schedule,
) -> datetime:
    if response == "retry_later":
        return _utc(now + max(1, wait_minutes) * 60)
    if response == "retry_next_day":
        zone = ZoneInfo(schedule.timezone)
        tomorrow = _utc(now).astimezone(zone) + timedelta(days=1)
        hours, minutes = _hhmm(schedule.window_start)
        return tomorrow.replace(hour=hours, minute=minutes, second=0, microsecond=0).astimezone(timezone.utc)
    return window.next_open(_utc(now)) if window else _utc(now)   # wait_for_reset


# ---------------------------------------------------------------------------
# The AI's answer for a problem no rule knows
# ---------------------------------------------------------------------------

async def _diagnose(sctx, rules: ProblemRules, target: dict, made: int, *, allow_ai: bool) -> dict | None:
    """{"response", "wait_minutes", "cause", "advice", "fix"} from memory or the model; None = not decided yet."""
    key = _DIAGNOSIS_PREFIX + _message_key(target["provider"], target.get("error_message") or "")
    remembered, saved_at = await observability.get_state_with_time(key)
    if isinstance(remembered, dict) and saved_at and time.time() - saved_at < rules.ai.remember_days * 86400:
        return remembered
    if not allow_ai:
        return None
    from ..ai.diagnose import diagnose_failure

    zone = ZoneInfo(sctx.settings.schedule.timezone)
    now = int(time.time())
    recent = await post_store.list_targets(
        sctx.store_id, channel_id=target["channel_id"], scheduled_from=now - 7 * 86400, scheduled_to=now, limit=200,
    )
    history = [
        {"due": _local(int(r["scheduled_at"]), zone), "result": r["status"],
         **({"error": (r.get("error_message") or "")[:160]} if r["status"] == "failed" else {})}
        for r in recent[-8:] if r.get("scheduled_at") and r["id"] != target["id"]
    ]
    limit, measure = _text_limit(target, await config_store.get_channel(sctx.store_id, target["channel_id"]))
    profile = profile_for(target["provider"])
    kinds = sorted({a["kind"] for a in await post_store.get_assets(target.get("media_ids") or [])})
    content = {
        "caption": target.get("caption") or "", "caption_length": measure((target.get("caption") or "").strip()),
        "caption_limit": limit, "title": target.get("title") or "", "title_limit": profile.title_max,
        "first_comment": (target.get("first_comment") or "")[:300], "media": kinds, "format": target.get("format") or "",
    }
    diagnosis = await diagnose_failure(
        sctx, provider=target["provider"], message=target.get("error_message") or "",
        error_type=target.get("error_type") or "",
        stage="the network refused it when it was due" if target.get("error_type") == "PlatformRejected"
        else "Postiz refused it when it was sent for scheduling",
        attempts=made, scheduled_local=_local(int(target.get("scheduled_at") or now), zone),
        recent_same_network=history, min_minutes=rules.ai.min_retry_minutes, max_minutes=rules.ai.max_retry_minutes,
        content=content, can_fix=rules.fix.ai_rewrite, subject_id=target["id"],
    )
    answer = diagnosis.model_dump()
    await observability.set_state(key, answer)
    return answer


# ---------------------------------------------------------------------------
# One failed channel version
# ---------------------------------------------------------------------------

async def _note_once(store_id: str, post: dict, note_key: str, message: str, *, level: str) -> None:
    options = dict((await post_store.get_post(store_id, post["id"], with_children=False) or post).get("options") or {})
    noted = list(options.get(NOTED_KEY) or [])
    if note_key in noted:
        return
    options[NOTED_KEY] = (noted + [note_key])[-20:]
    await post_store.update_post(store_id, post["id"], options=options)
    await record(store_id, "post", post["id"], message, level=level, stage="problem")


async def _requeue(store_id: str, post: dict, target: dict, when: int, *, from_status: str,
                   count: tuple[str, int] | None) -> bool:
    """Queue the channel version again for `when`. `count` = (options key, new number) for a retry or a fix
    after a failure; None for a protective move, which is neither."""
    moved = await post_store.transition_target(
        target["id"], from_statuses=(from_status,), to_status="pending", scheduled_at=int(when),
        error_type="", error_message="", external_id="", external_group="", release_url="",
    )
    if not moved:
        return False
    fresh = await post_store.get_post(store_id, post["id"], with_children=False) or post
    options = dict(fresh.get("options") or {})
    options["channel_times"] = {**(options.get("channel_times") or {}), target["channel_id"]: int(when)}
    fields: dict[str, Any] = {"options": options, "publish_mode": "schedule"}
    if count is not None:
        options[count[0]] = {**(options.get(count[0]) or {}), target["id"]: count[1]}
        fields.update(status="approved", error_type="", error_message="")
    await post_store.update_post(store_id, post["id"], **fields)
    await enqueue("post.publish", {"post_id": post["id"]}, store_id=store_id, run_in=30,
                  dedupe_key=f"publish-problem:{target['id']}:{int(when)}", correlation_id=post["id"])
    return True


def _has_markup(target: dict) -> bool:
    from ..ai.text import has_markup

    return any(has_markup(str(target.get(name) or "")) for name in ("caption", "title", "first_comment"))


def _text_limit(target: dict, channel: dict | None):
    """(caption limit, how Postiz counts it) for this channel version."""
    from ..ai.text import measure_for

    return caption_limit(target["provider"], (channel or {}).get("max_length")), measure_for(target["provider"])


async def _fix_text(sctx, rules: ProblemRules, target: dict, channel: dict, *, kind: str, instruction: str,
                    ) -> tuple[dict[str, str], str] | str:
    """The changed fields and a few words on what was done, or the reason nothing could be changed."""
    from ..ai import repair

    limit, measure = _text_limit(target, channel)
    caption = str(target.get("caption") or "")
    before = measure(caption.strip())
    if kind == "markup":
        cleaned = repair.without_markup(target)
        return (cleaned, "Took the HTML tags out of its text") if cleaned else "its text has no HTML tags to remove"
    if kind == "shorten":
        goal = repair.shorter_goal(caption, limit, measure, rules.fix.shorten_step_percent)
        shorter = repair.shorten_caption(caption, goal, measure)
        if not shorter or shorter == caption.strip():
            return "its text could not be made any shorter"
        return {"caption": shorter}, f"Shortened its text from {before} to {measure(shorter)} characters"
    if not rules.fix.ai_rewrite:
        return "rewriting text automatically is switched off"
    try:
        draft = await repair.rewrite_refused(
            sctx, target=target, limit=limit, profile=profile_for(target["provider"]), measure=measure,
            error=str(target.get("error_message") or ""), instruction=instruction,
        )
    except ValidationError as exc:     # the model had no version that may go out
        return f"no corrected version passed the checks ({exc.message[:200]})"
    changed = {"caption": draft.caption}
    done = f"Rewrote its text ({before} → {measure(draft.caption)} characters)"
    if draft.title != (target.get("title") or ""):
        changed["title"] = draft.title
        done += " and title"
    return changed, done


def _not_its_fault(rules: ProblemRules, target: dict) -> bool:
    """A failure that says nothing about the channel itself: Postiz refused the request over another network's
    version, a used-up daily allowance (sent again after the reset), or an error type the rules ignore."""
    provider = str(target.get("provider") or "")
    message = str(target.get("error_message") or "")
    blamed = _blamed_provider(message)
    rule = rules.match(provider, message)
    return ((bool(blamed) and blamed != provider.strip().lower())
            or (rule is not None and rule.response == "wait_for_reset")
            or (target.get("error_type") or "") in rules.ignore_error_types)


async def _failures_in_a_row(store_id: str, channel_id: str, rules: ProblemRules) -> int:
    """The channel's own failed posts since its last published one (and since it was last switched off).
    A post waiting for its automatic retry counts once that retry has failed too."""
    since = int(await observability.get_state(_PAUSED_PREFIX + channel_id, 0) or 0)
    done = await post_store.list_targets(store_id, statuses=("published", "failed"), channel_id=channel_id,
                                         scheduled_from=since + 1, limit=5000)
    failures = 0
    for target in sorted(done, key=lambda t: int(t.get("scheduled_at") or 0), reverse=True):
        if target["status"] == "published":
            break
        failures += not _not_its_fault(rules, target)
    return failures


async def _withdraw_waiting(sctx, channel_id: str, reason: str) -> tuple[int, int]:
    """Cancel the channel's posts that have not gone out yet, taking them back out of Postiz.
    Returns (withdrawn, left in Postiz because deleting failed)."""
    from ..publishers import get_publisher
    from .publish import refresh_post_status

    waiting = await post_store.list_targets(sctx.store_id, statuses=("pending", "scheduled"), channel_id=channel_id,
                                            limit=5000)
    publisher = None
    withdrawn = kept = 0
    try:
        for target in waiting:
            if target.get("external_id"):
                publisher = publisher or get_publisher(sctx, correlation_id=f"pause:{channel_id}")
                try:
                    await publisher.delete_post(target["external_id"])
                except SocialEngineError as exc:
                    logger.warning("Could not take %s out of Postiz: %s", target["id"], exc.message,
                                   extra={"store_id": sctx.store_id, "correlation_id": target["post_id"]})
                    kept += 1
                    continue
            if await post_store.transition_target(target["id"], from_statuses=(target["status"],), to_status="cancelled",
                                                  external_id="", error_type="ChannelPaused", error_message=reason):
                withdrawn += 1
                await refresh_post_status(sctx.store_id, target["post_id"])
    finally:
        if publisher is not None:
            await publisher.aclose()
    return withdrawn, kept


async def _pause_if_failing(sctx, rules: ProblemRules, target: dict) -> dict[str, Any] | None:
    """Switch the channel off when its last `pause_channel_after_failures` posts all failed, so the autopilot
    stops posting to a network that keeps refusing; its waiting posts come back out of Postiz. The owner
    switches it on again on the Channels page once the account is fixed."""
    limit = rules.pause_channel_after_failures
    if not limit or _not_its_fault(rules, target):
        return None
    store_id, channel_id = sctx.store_id, str(target["channel_id"])
    channel = await config_store.get_channel(store_id, channel_id)
    if not channel or not channel.get("enabled"):
        return None
    failures = await _failures_in_a_row(store_id, channel_id, rules)
    if failures < limit:
        return None
    await config_store.update_channel_preferences(store_id, channel_id, enabled=False)
    await observability.set_state(_PAUSED_PREFIX + channel_id, int(time.time()))
    provider = str(target.get("provider") or channel.get("provider") or "")
    name = f"{provider} ({channel.get('name')})" if channel.get("name") else provider
    latest = " ".join(str(target.get("error_message") or "no reason given").split())[:200]
    withdrawn, kept = await _withdraw_waiting(sctx, channel_id, f"{name} was switched off after {failures} failed posts in a row.")
    left = f" {kept} could not be taken out of Postiz and may still fail there." if kept else ""
    await record(
        store_id, "channel", channel_id,
        f"{name} switched off: its last {failures} posts all failed (latest: {latest}). "
        f"{withdrawn} waiting post(s) cancelled.{left} Fix the account, then switch it back on in Channels.",
        level="error", stage="problem", data={"failures": failures, "withdrawn": withdrawn, "kept": kept},
    )
    return {"response": "channel_paused", "failures": failures, "withdrawn": withdrawn}


async def handle_failed_target(store_id: str, target_id: str, *, allow_ai: bool = True) -> dict[str, Any]:
    """Decide and carry out the response to one failed channel version. Safe to call again."""
    rules = load_rules()
    target = await post_store.get_target(target_id)
    if not target or target["store_id"] != store_id or target["status"] != "failed":
        return {"response": "skipped", "reason": "not a failed channel version"}
    if (target.get("error_type") or "") in rules.ignore_error_types:
        return {"response": "skipped", "reason": target.get("error_type")}
    post = await post_store.get_post(store_id, target["post_id"])
    if not post or post["status"] in ("cancelled", "rejected"):
        return {"response": "skipped", "reason": "post cancelled"}
    provider = str(target.get("provider") or "")
    message = str(target.get("error_message") or "")
    now = int(time.time())
    made = int(((post.get("options") or {}).get(RETRIES_KEY) or {}).get(target_id) or 0)
    sctx = await load_store_context(store_id, correlation_id=post["id"])
    zone = ZoneInfo(sctx.settings.schedule.timezone)
    note_key = f"{provider}:{_message_key(provider, message)}"

    paused = await _pause_if_failing(sctx, rules, target)
    if paused is not None:
        return paused

    if rules.blocks_retry(message):
        await _note_once(
            store_id, post, note_key,
            f"{provider} post needs you: the network says it may already be live, so it was not sent again. "
            "Check the account before posting it again.", level="error")
        return {"response": "needs_person", "reason": "may already be live"}

    blamed = _blamed_provider(message)
    innocent = bool(blamed) and blamed != provider.strip().lower()
    rule: ProblemRule | None = None if innocent else rules.match(provider, message)
    window: AllowanceWindow | None = await window_for(provider, target["channel_id"])
    learned = fix_kind = instruction = ""
    if innocent:    # the request was refused because of another network's version
        response, wait_minutes, advice = "retry_later", rules.fix.resend_after_minutes, ""
        cause = f"Postiz refused the whole request because of the {blamed} version; this one was fine"
    elif rules.fix.strip_markup and _has_markup(target) and not (rule and rule.response == "wait_for_reset"):
        # A defect in the text we can see ourselves beats whatever the error message says (X gives no reason).
        response, wait_minutes, advice, fix_kind, rule = "fix_post", 0, "", "markup", None
        cause = "Its text contained HTML tags, which the network does not accept"
    elif rule is not None:
        fix_kind = rule.fix or ""
        response, wait_minutes, cause, advice = rule.response, int(rule.retry_after_minutes or 0), rule.label, ""
        if rule.response == "wait_for_reset":
            failed_at = int(target.get("last_synced_at") or target.get("scheduled_at") or now)
            before, window = await note_used_up(rule, target["channel_id"], failed_at)
            if window.latest != before.latest:
                learned = (f" {provider} posts now go out {window.describe(zone, _utc(now))} "
                           f"(was until {before.closes(_utc(now)).astimezone(zone):%H:%M}).")
    else:
        if not rules.ai.enabled or not sctx.settings.ai.ai_decisions:
            return {"response": "unhandled", "reason": "no rule matches and AI diagnosis is off"}
        answer = await _diagnose(sctx, rules, target, made, allow_ai=allow_ai)
        if answer is None:
            return {"response": "undecided"}
        response = str(answer.get("response") or "needs_person")
        wait_minutes = int(answer.get("wait_minutes") or 0)
        cause, advice = str(answer.get("cause") or ""), str(answer.get("advice") or "")
        instruction = str(answer.get("fix") or "")
        if response == "fix_post" and not allow_ai:
            return {"response": "undecided"}      # the rewrite needs the model: the post.problems job does it

    key = rule.key if rule else ("innocent" if innocent else "markup" if fix_kind == "markup" else "ai")
    if response not in (*_RETRY_RESPONSES, "fix_post"):
        await _note_once(store_id, post, note_key,
                         f"{provider} post needs you: {cause}{(' ' + advice) if advice else ''}", level="error")
        return {"response": "needs_person", "cause": cause, "advice": advice}

    if now - int(target.get("scheduled_at") or now) > rules.retry_max_age_days * 86400:
        await _note_once(store_id, post, note_key + ":old",
                         f"{provider}: {cause}. The post is more than {rules.retry_max_age_days} days old, "
                         f"so it was not sent again.{learned}", level="warning")
        return {"response": "too_old", "cause": cause}
    channel = await config_store.get_channel(store_id, target["channel_id"])
    if not channel or not channel.get("enabled") or channel.get("disabled") or channel.get("missing_at"):
        return {"response": "skipped", "reason": "channel is not connected or switched off"}

    if response == "fix_post":
        fixes = int(((post.get("options") or {}).get(FIXES_KEY) or {}).get(target_id) or 0)
        if fixes >= rules.fix.max_auto_fixes:
            await _note_once(store_id, post, note_key + ":gave_up",
                             f"{provider} post needs you: {cause}, and it was refused again after {fixes} automatic "
                             f"fix{'' if fixes == 1 else 'es'}.", level="error")
            return {"response": "needs_person", "cause": cause, "reason": "fixes used up"}
        # A ready-made post goes out as it was written (its link included) or not at all.
        fixed = ("its text was written outside the engine" if post["content_type"] == READY_TEXT
                 else await _fix_text(sctx, rules, target, channel, kind=fix_kind, instruction=instruction))
        if isinstance(fixed, str):
            await _note_once(store_id, post, note_key + ":unfixable",
                             f"{provider} post needs you: {cause}. It was not fixed automatically: {fixed}."
                             f"{(' ' + instruction) if instruction else ''}", level="error")
            return {"response": "needs_person", "cause": cause, "reason": fixed}
        changed, done = fixed
        was = {name: target.get(name) or "" for name in changed}
        await post_store.update_target(target_id, **changed)
        when = await free_moment(store_id, channel, _utc(now + rules.fix.resend_after_minutes * 60), window=window,
                                 rules=rules, settings=sctx.settings)
        if not await _requeue(store_id, post, target, when, from_status="failed", count=(FIXES_KEY, fixes + 1)):
            await post_store.update_target(target_id, **was)
            return {"response": "skipped", "reason": "changed meanwhile"}
        await record(
            store_id, "post", post["id"],
            f"{provider}: {cause}. {done}; sending it again {_local(when, zone)} (automatic fix {fixes + 1} of "
            f"{rules.fix.max_auto_fixes}).",
            level="warning", stage="problem",
            data={"rule": key, "response": response, "retry_at": when, "before": was, "after": changed},
        )
        return {"response": response, "retry_at": when, "rule": key, "cause": cause, "changed": sorted(changed)}

    cap = rule.max_retries if rule is not None and rule.max_retries is not None else rules.max_auto_retries
    if made >= cap:
        await _note_once(store_id, post, note_key + ":gave_up",
                         f"{provider} post needs you: {cause}, and it failed again after {made} automatic "
                         f"retr{'y' if made == 1 else 'ies'}.{learned}", level="error")
        return {"response": "needs_person", "cause": cause, "reason": "retries used up"}

    start = await _retry_start(response, now=now, wait_minutes=wait_minutes, window=window,
                               schedule=sctx.settings.schedule)
    its_day = ready_day(post)
    if its_day:   # a ready-made post goes again on the day it was made for, or stays failed
        when = await time_on_day(sctx, channel, date.fromisoformat(its_day), earliest=start)
        if when is None:
            await _note_once(store_id, post, note_key + ":day_over",
                             f"{provider}: {cause}. It was not sent again: a ready-made post only goes out on the "
                             f"day it was made for ({its_day}), and that day has no time left.{learned}",
                             level="error")
            return {"response": "needs_person", "cause": cause, "reason": "no time left on its day"}
    else:
        when = await free_moment(store_id, channel, start, window=window, rules=rules, settings=sctx.settings)
    if not await _requeue(store_id, post, target, when, from_status="failed", count=(RETRIES_KEY, made + 1)):
        return {"response": "skipped", "reason": "changed meanwhile"}
    await record(
        store_id, "post", post["id"],
        f"{provider}: {cause}. Sending it again {_local(when, zone)} (automatic retry {made + 1} of {cap}).{learned}",
        level="warning", stage="problem", data={"rule": key, "response": response, "retry_at": when},
    )
    return {"response": response, "retry_at": when, "rule": key, "cause": cause}


async def handle_failures(store_id: str, target_ids: list[str], *, allow_ai: bool = True) -> dict[str, Any]:
    """Handle several failed channel versions; one that can't be handled never stops the rest."""
    counts: dict[str, int] = {}
    undecided: list[str] = []
    failure: BaseException | None = None
    for target_id in target_ids:
        try:
            outcome = await handle_failed_target(store_id, target_id, allow_ai=allow_ai)
        except Exception as exc:   # a refused post is already recorded as failed: never make things worse
            logger.warning("Could not handle failed target %s: %s: %s", target_id, *describe(exc),
                           extra={"store_id": store_id, "correlation_id": target_id})
            outcome = {"response": "error"}
            failure = failure or exc
        response = str(outcome.get("response"))
        counts[response] = counts.get(response, 0) + 1
        if response == "undecided":
            undecided.append(target_id)
    if undecided and not allow_ai:
        await enqueue("post.problems", {"target_ids": undecided}, store_id=store_id,
                      dedupe_key=f"problems:{store_id}:{','.join(sorted(undecided))[:150]}")
    if failure is not None and allow_ai and isinstance(failure, SocialEngineError):
        raise failure   # e.g. the model could not be reached: the job tries again later
    return counts


async def handle_backlog(store_id: str, *, days: int, provider: str = "") -> dict[str, Any]:
    """Run the handler over channel versions that failed in the last `days` days (oldest first)."""
    now = int(time.time())
    failed = await post_store.list_targets(store_id, statuses=("failed",), scheduled_from=now - days * 86400,
                                           scheduled_to=now + 86400, limit=500)
    ids = [t["id"] for t in failed if not provider or t.get("provider") == provider]
    return {"found": len(ids), **await handle_failures(store_id, ids, allow_ai=True)}


# ---------------------------------------------------------------------------
# Look ahead: move what is about to be refused
# ---------------------------------------------------------------------------

async def _clean_scheduled_markup(store_id: str, targets: list[dict]) -> int:
    """Posts waiting in Postiz whose text carries HTML tags, on networks known to refuse that: the text is
    cleaned and the post sent again for the same time, before it fails."""
    if not targets:
        return 0
    from ..ai import repair
    from ..publishers import get_publisher

    sctx = await load_store_context(store_id)
    publisher = get_publisher(sctx, correlation_id=f"markup:{store_id}")
    cleaned = 0
    try:
        for target in targets:
            post = await post_store.get_post(store_id, target["post_id"], with_children=False)
            changed = repair.without_markup(target)
            if not post or not changed or post["content_type"] == READY_TEXT:   # a ready-made post is never rewritten
                continue
            try:
                await publisher.delete_post(target["external_id"])
            except SocialEngineError as exc:
                await record(store_id, "post", target["post_id"],
                             f"Could not clean the {target['provider']} post's text before it goes out: {exc.message}",
                             level="warning", stage="problem")
                continue
            await post_store.update_target(target["id"], **changed)
            if not await _requeue(store_id, post, target, int(target["scheduled_at"]), from_status="scheduled", count=None):
                continue
            cleaned += 1
            await record(store_id, "post", target["post_id"],
                         f"{target['provider']}: took HTML tags out of its text before it goes out "
                         f"({_local(int(target['scheduled_at']), ZoneInfo(sctx.settings.schedule.timezone))}); "
                         "the network refuses posts that carry them.",
                         level="info", stage="problem", data={"rule": "markup", "before": {k: target.get(k) for k in changed}})
    finally:
        await publisher.aclose()
    return cleaned


async def protect_scheduled(store_id: str) -> dict[str, Any]:
    """Move posts waiting in Postiz at a time their network's allowance is known not to cover."""
    rules = load_rules()
    now = int(time.time())
    lead = rules.leave_alone_minutes_before_posting * 60
    scheduled = await post_store.list_targets(store_id, statuses=("scheduled",), scheduled_from=now + lead,
                                              limit=2000)
    windows = await windows_for(scheduled)
    at_risk = [t for t in scheduled if t.get("external_id") and t["channel_id"] in windows
               and not windows[t["channel_id"]].allows(_utc(t["scheduled_at"]))]
    relaxed = await relax_windows(now)
    cleaned = await _clean_scheduled_markup(store_id, [
        t for t in scheduled if t.get("external_id") and t["provider"] in rules.fix.clean_scheduled_markup_for
        and t not in at_risk and _has_markup(t)
    ])
    if not at_risk:
        return {"moved": 0, "relaxed": relaxed, "cleaned": cleaned}

    from ..publishers import get_publisher

    sctx = await load_store_context(store_id)
    zone = ZoneInfo(sctx.settings.schedule.timezone)
    channels = await config_store.list_channels(store_id, usable_only=True)
    by_id = {str(c["channel_id"]): c for c in channels}
    risk_ids = tuple(t["id"] for t in at_risk)
    existing = [t for t in await post_store.capacity_targets(store_id, now - 2 * 86400, now + 23 * 86400)
                if t.get("id") not in risk_ids]
    planner = SlotPlanner(sctx.settings.schedule, channels, existing, windows=await windows_for(channels))
    publisher = get_publisher(sctx, correlation_id=f"protect:{store_id}")
    moved = 0
    try:
        for target in at_risk:
            channel_id = str(target["channel_id"])
            channel = by_id.get(channel_id)
            if channel is None:
                continue
            window = windows[channel_id]
            due = _utc(target["scheduled_at"])
            post = await post_store.get_post(store_id, target["post_id"], with_children=False)
            if not post:
                continue
            its_day = ready_day(post)
            slot = None
            if its_day:   # a ready-made post moves within the day it was made for, or stays where it is
                when = await time_on_day(sctx, channel, date.fromisoformat(its_day), earliest=_utc(now + lead),
                                         skip_target_id=target["id"])
                if when is None:
                    await _note_once(
                        store_id, post, f"protect:{target['id']}",
                        f"{target['provider']}: its daily allowance may run out before {_local(int(due.timestamp()), zone)}, "
                        f"but a ready-made post only goes out on the day it was made for ({its_day}) and that day "
                        "has no safer time, so it stays where it is.", level="warning")
                    continue
            elif not window.used_up_at(due):   # same day, earlier, inside the allowance and the channel's own rules
                slot = planner.next_slot([channel_id], day=due.astimezone(planner.tz).date())
            if slot is not None:
                when = int(slot.timestamp())
            elif not its_day:
                when = await free_moment(store_id, channel, _utc(max(int(target["scheduled_at"]), now + lead)),
                                         window=window, rules=rules, settings=sctx.settings,
                                         skip_target_ids=risk_ids)
            try:
                await publisher.delete_post(target["external_id"])
            except SocialEngineError as exc:
                await record(store_id, "post", target["post_id"],
                             f"Could not move the {target['provider']} post out of a risky time: {exc.message}",
                             level="warning", stage="problem")
                continue
            planner.reserve([channel_id], _utc(when))
            if not await _requeue(store_id, post, target, when, from_status="scheduled", count=None):
                continue
            moved += 1
            await record(
                store_id, "post", target["post_id"],
                f"{target['provider']}: moved from {_local(int(target['scheduled_at']), zone)} to "
                f"{_local(when, zone)}. Its daily allowance has been running out before the original time "
                f"(safe hours now {window.describe(zone, _utc(when))}).",
                level="info", stage="problem", data={"rule": window.rule_key, "from": target["scheduled_at"], "to": when},
            )
    finally:
        await publisher.aclose()
    return {"moved": moved, "at_risk": len(at_risk), "relaxed": relaxed, "cleaned": cleaned}
