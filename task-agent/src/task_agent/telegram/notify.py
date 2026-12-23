"""What the bot sends without being asked: cards that need a decision, failures, finished tasks
(queued from Telegram), and the morning summary. Each item is sent once (tracked in telegram_sent)."""

from __future__ import annotations

import contextlib
import logging
import time
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from task_agent.affiliate import AffiliateError
from task_agent.db import iso, now
from task_agent.inbox import InboxStore
from task_agent.mentions import MentionsError
from task_agent.promotion import KIND_LABELS, PromotionStore
from task_agent.social import SocialError
from task_agent.tasks import affiliate as affiliate_tasks
from task_agent.telegram import inbox as inbox_tg
from task_agent.telegram import mentions as mentions_tg
from task_agent.telegram.client import TelegramAPI, TelegramError

if TYPE_CHECKING:
    from task_agent.telegram.bot import TelegramBot

log = logging.getLogger("task_agent.telegram")

APPROVE_REJECT = "post"
NEED = "need"
REVIEW_RETRY_SECONDS = 3600  # the weekly review asks Shopify again at most this often after a failure


def confirm_buttons(action_id: int) -> list[list[dict[str, str]]]:
    """Confirm / Cancel for a proposed action (handled by the bot's `act:` buttons)."""
    return [
        [
            {"text": "✅ Confirm", "callback_data": f"act:{action_id}:y"},
            {"text": "✖ Cancel", "callback_data": f"act:{action_id}:n"},
        ]
    ]


def post_buttons(post_id: str) -> list[list[dict[str, str]]]:
    return [
        [
            {"text": "✅ Approve", "callback_data": f"post:{post_id}:a"},
            {"text": "✖ Reject", "callback_data": f"post:{post_id}:r"},
        ]
    ]


def why_held(post: dict[str, Any]) -> str:
    review = post.get("review") or {}
    guard = review.get("guard") or {}
    if guard.get("hold"):
        issues = [i.get("message", "") for i in guard.get("issues") or [] if isinstance(i, dict)]
        return "Held by the content guard" + (f": {issues[0]}" if issues else "")
    ai = review.get("ai_review") or {}
    if ai.get("error"):
        return "The AI review didn't run, so it needs a person"
    if ai.get("score") is not None:
        issues = ai.get("issues") or []
        return f"Review score {ai['score']}/10" + (f": {issues[0]}" if issues else "")
    return "This campaign asks you to approve every post"


def sync_problems(result: dict[str, Any]) -> str:
    """The pages an event sync couldn't finish, one per paragraph. Empty when all went well."""
    lines = []
    for site in result.get("sites") or []:
        if site["status"] == "needs_login":
            lines.append(f"🔐 {site['site']}: log in to it in your Chrome, then press Try again.\n{site['note']}")
        elif site["status"] == "failed":
            lines.append(f"❌ {site['site']}: {site['note'] or 'failed'}")
    return "\n\n".join(line.strip() for line in lines)


class Notifier:
    def __init__(self, bot: TelegramBot) -> None:
        self.bot = bot
        self.tg = bot.tg
        self.ctx = bot.ctx

    async def tick(self, api: TelegramAPI) -> None:
        task_steps = (self.need_cards, self.task_updates, self.promotion_updates)
        if self.tg.bot == "task":
            if not self.tg.task_bot():
                return
            chat, steps = int(self.tg.get("task_chat_id")), task_steps
        else:
            _, chat = self.tg.owner()
            if chat is None:
                return
            steps = (
                self.post_cards,
                *(() if self.tg.task_bot() else task_steps),  # with a task bot, its cards go there
                self.affiliate_notices,
                self.mention_cards,
                self.mention_replies,
                self.inbox_cards,
                self.social_errors,
                self.morning,
                self.weekly_review,
                self.ad_shortlist,
            )
        for step in steps:
            try:
                await step(api, chat)
            except (SocialError, TelegramError) as exc:
                log.warning("telegram notify %s: %s", step.__name__, exc)
            except Exception:
                log.exception("telegram notify %s failed", step.__name__)

    # ── posts waiting for approval ──────────────────────────────────────────

    def post_card_text(self, post: dict[str, Any]) -> str:
        channels = ", ".join(sorted({t.get("provider", "") for t in post.get("targets") or []})) or "no channels"
        caption = " ".join(str(post.get("base_caption") or "").split())
        return (
            f"📝 Needs your approval\n{post.get('title') or 'Post'}\n"
            f"{self.ctx.when(post.get('scheduled_at'))} · {channels}\n{why_held(post)}\n\n{caption[:600]}"
        )

    async def send_post_card(self, api: TelegramAPI, chat: int, post: dict[str, Any]) -> None:
        text = self.post_card_text(post)
        image = post.get("preview_asset_id") or next(
            (m.get("id") for m in post.get("media") or [] if m.get("kind") == "image"), None
        )
        message, is_photo = None, False
        if image:
            try:
                message = await api.send_photo(chat, await self.ctx.social.media(image), text, post_buttons(post["id"]))
                is_photo = True
            except (SocialError, TelegramError) as exc:
                log.info("post card without image (%s)", exc)
        if message is None:
            message = await api.send_message(chat, text, post_buttons(post["id"]))
        self.tg.mark_sent(APPROVE_REJECT, post["id"], chat, message["message_id"], is_photo=is_photo)

    async def post_cards(self, api: TelegramAPI, chat: int, *, resend: bool = False) -> int:
        data = await self.ctx.social.get("/posts", status="pending_approval", page_size=50, order="scheduled")
        pending = {p["id"]: p for p in data.get("posts") or []}
        sent = 0
        for post_id, post in pending.items():
            if self.tg.sent(APPROVE_REJECT, post_id) and not resend:
                continue
            await self.send_post_card(api, chat, post)
            sent += 1
        for card in self.tg.open_cards(APPROVE_REJECT):  # decided elsewhere (admin page or auto review)
            if card["ref"] in pending:
                continue
            status = "handled elsewhere"
            with contextlib.suppress(SocialError):
                status = (await self.ctx.social.get(f"/posts/{card['ref']}")).get("post", {}).get("status", status)
            with contextlib.suppress(TelegramError):
                await api.finish_card(
                    card["chat_id"],
                    card["message_id"],
                    f"📝 {status.replace('_', ' ').capitalize()} (no longer waiting for you)",
                    is_photo=bool(card["is_photo"]),
                )
            self.tg.close_card(APPROVE_REJECT, card["ref"])
        return sent

    # ── Task Agent: failures, and results for tasks queued from Telegram ────

    async def task_updates(self, api: TelegramAPI, chat: int) -> None:
        since = self.tg.get("since_task_finished")
        if since is None:  # first run: start from now, don't replay history
            self.tg.set("since_task_finished", iso(now()))
            return
        jobs, _ = self.ctx.store.search(["failed", "done"], limit=50)
        for job in sorted(jobs, key=lambda j: j.finished_at or ""):
            if not job.finished_at or job.finished_at < since or self.tg.sent("task", f"{job.id}:{job.finished_at}"):
                continue
            if job.parent_id is not None or (job.type == "promote_event" and job.status == "done"):
                continue  # a promotion reports its places itself (promotion_updates)
            if job.status == "failed":
                message = await api.send_message(
                    chat,
                    f"❌ Task {job.id} failed: {job.title}\n{job.error or ''}"[:1500],
                    [[{"text": "🔁 Try again", "callback_data": f"task:{job.id}:retry"}]],
                )
            elif job.type == "sync_events" and (problems := sync_problems(job.result or {})):
                message = await api.send_message(
                    chat,
                    f"⚠️ {job.title} (task {job.id}): some pages need you\n\n{problems}"[:3500],
                    [[{"text": "🔁 Try again", "callback_data": f"task:{job.id}:retry"}]],
                )
            elif job.created_by == "telegram" or job.type == "answer_email":
                answer = str((job.result or {}).get("answer") or "")
                message = await api.send_message(chat, f"✅ Task {job.id} done: {job.title}\n\n{answer[:3000]}")
            else:
                continue
            self.tg.mark_sent("task", f"{job.id}:{job.finished_at}", chat, message["message_id"])

    # ── event promotions ────────────────────────────────────────────────────

    async def need_cards(self, api: TelegramAPI, chat: int) -> None:
        """A place that needs Joe (captcha, code, verification): one card with Done / Skip."""
        ps = PromotionStore(self.ctx.store)
        waiting = {t["id"]: t for t in ps.needing_joe()}
        for target_id, target in waiting.items():
            ref = f"{target_id}:{target['asks']}"
            if self.tg.sent(NEED, ref):
                continue
            promotion = self.ctx.store.get(int(target["promotion_id"]))
            text = (
                f"🔐 {target['name']} needs you\n{target.get('need_reason') or ''}\n\n"
                "It's open in the browser on the Mac. Do that there, then press Done and it carries on. "
                "It waits a day, then skips this place." + (f"\n\n📣 {promotion.title}" if promotion else "")
            )
            buttons = [
                [
                    {"text": "✅ Done", "callback_data": f"need:{target_id}:d"},
                    {"text": "⏭ Skip this place", "callback_data": f"need:{target_id}:s"},
                ]
            ]
            message = await api.send_message(chat, text, buttons)
            self.tg.mark_sent(NEED, ref, chat, message["message_id"])
        for card in self.tg.open_cards(NEED):
            target_id = int(card["ref"].split(":")[0])
            if target_id in waiting and card["ref"] == f"{target_id}:{waiting[target_id]['asks']}":
                continue
            with contextlib.suppress(Exception):
                target = ps.get(target_id)
                await api.finish_card(
                    card["chat_id"], card["message_id"],
                    f"🔐 {target['name']}: {target['status'].replace('_', ' ')} (no longer waiting for you)",
                )  # fmt: skip
            self.tg.close_card(NEED, card["ref"])

    async def promotion_updates(self, api: TelegramAPI, chat: int) -> None:
        """The plan once it's made, and one report when every place has finished."""
        since = self.tg.get("since_task_finished")
        if since is None:
            return
        ps = PromotionStore(self.ctx.store)
        jobs, _ = self.ctx.store.search(["done"], limit=30, include_children=False)
        for job in jobs:
            if job.type != "promote_event" or not job.finished_at or job.finished_at < since:
                continue
            targets = ps.for_promotion(job.id)
            if not self.tg.sent("promo-plan", str(job.id)):
                message = await api.send_message(chat, self.plan_text(job, targets))
                self.tg.mark_sent("promo-plan", str(job.id), chat, message["message_id"])
            if targets and ps.is_finished(job.id) and not self.tg.sent("promo-done", str(job.id)):
                message = await api.send_message(chat, self.report_text(job, targets))
                self.tg.mark_sent("promo-done", str(job.id), chat, message["message_id"])

    def plan_text(self, job: Any, targets: list[dict[str, Any]]) -> str:
        notes = str((job.result or {}).get("notes") or "")
        if not targets:
            return f"📣 {job.title}: I didn't find anywhere suitable to post it.\n{notes}"[:1500]
        queued = [t for t in targets if t["status"] in ("queued", "working")]
        listings = sum(1 for t in queued if t["kind"] == "listing")
        paced = sorted(t["scheduled_at"] for t in queued if t["kind"] in ("group", "forum") and t["scheduled_at"])
        lines = [f"📣 {job.title}: {len(targets)} place(s) planned"]
        if listings:
            lines.append(f"• {listings} listing site(s), starting now")
        if outreach := sum(1 for t in queued if t["kind"] == "outreach"):
            lines.append(f"• {outreach} organisation(s) to email personally")
        if paced:
            first = datetime.fromisoformat(paced[0]).timestamp()
            last = datetime.fromisoformat(paced[-1]).timestamp()
            lines.append(f"• {len(paced)} group/forum post(s), {self.ctx.when(first)} to {self.ctx.when(last)}")
        pages = [t for t in queued if t["kind"] == "page"]
        if pages:
            lines.append("• Your Pages: " + ", ".join(t["name"] for t in pages))
        skipped = [t for t in targets if t["status"] == "skipped"]
        if skipped:
            lines.append(f"• {len(skipped)} skipped: " + "; ".join(f"{t['name']} ({t['note']})" for t in skipped[:3]))
        if notes:
            lines.append(f"\n{notes}")
        lines.append("\nI'll tell you when someone writes back, and when it's all done.")
        return "\n".join(lines)[:3500]

    def report_text(self, job: Any, targets: list[dict[str, Any]]) -> str:
        ok = [t for t in targets if t["status"] in ("posted", "already_listed")]
        emailed = [t for t in ok if t["kind"] == "outreach"]
        places = [t for t in targets if t["kind"] != "outreach"]
        lines = [f"✅ {job.title}: finished. Live in {len(ok) - len(emailed)} of {len(places)} place(s)."]
        if emailed:
            lines[0] += f" Emailed {len(emailed)} organisation(s)."

        for t in targets:
            mark = {"posted": "✅", "already_listed": "✅", "skipped": "⏭", "failed": "❌"}.get(t["status"], "•")
            detail = t.get("result_url") or t.get("note") or ""
            lines.append(f"{mark} {KIND_LABELS.get(t['kind'], t['kind'])}: {t['name']} {detail}"[:300])
        return "\n".join(lines)[:4000]

    # ── affiliate links ─────────────────────────────────────────────────────

    async def affiliate_notices(self, api: TelegramAPI, chat: int) -> None:
        """Something Joe should know about a link (the offer ended, or it was paused): told once."""
        try:
            links = affiliate_tasks.notebook(self.ctx.store, self.ctx.settings)
        except AffiliateError:
            return  # the settings file is broken; the worker's log says how
        for notice in links.unsent_notices():
            await api.send_message(chat, f"🔗 {notice['programme'] or notice['link']}\n{notice['text']}"[:1500])
            links.mark_notice_sent(notice["id"])

    def affiliate_week(self) -> str:
        """The affiliate part of the weekly review ("" when there are no links)."""
        try:
            links = affiliate_tasks.notebook(self.ctx.store, self.ctx.settings)
        except AffiliateError:
            return ""
        for link in links.list_links():
            affiliate_tasks.sync_listings(links, self.ctx.store, link["id"])
        return links.weekly_summary(now() - timedelta(days=7))

    # ── Social Autopilot errors ─────────────────────────────────────────────

    async def social_errors(self, api: TelegramAPI, chat: int) -> None:
        data = await self.ctx.social.get("/activity", level="error", limit=20)
        items = sorted(data.get("items") or [], key=lambda a: a.get("id", 0))
        last = self.tg.get("since_activity_id")
        if last is None:
            self.tg.set("since_activity_id", max([a.get("id", 0) for a in items] or [0]))
            return
        fresh = [a for a in items if a.get("id", 0) > last]
        for item in fresh[:5]:
            await api.send_message(chat, f"⚠️ Social Autopilot: {item.get('message', '')}"[:1500])
        if len(fresh) > 5:
            await api.send_message(chat, f"…and {len(fresh) - 5} more errors. Ask me “what went wrong today?”.")
        if fresh:
            self.tg.set("since_activity_id", max(a.get("id", 0) for a in fresh))

    # ── morning summary ─────────────────────────────────────────────────────

    async def morning(self, api: TelegramAPI, chat: int, *, force: bool = False) -> bool:
        local = datetime.now(self.ctx.tz)
        today = local.date().isoformat()
        if not force and (local.hour < self.ctx.settings.telegram_summary_hour or self.tg.get("summary_date") == today):
            return False
        await api.send_message(chat, "\n".join([await self.summary(), *inbox_tg.summary_lines(self.ctx.store)]))
        if not force:
            self.tg.set("summary_date", today)
        return True

    # ── inbox assistant (task_agent.inbox) ─────────────────────────────────

    async def inbox_cards(self, api: TelegramAPI, chat: int) -> None:
        """One card per email that needs Joe (sent once)."""
        for row in InboxStore(self.ctx.store).waiting():
            ref = str(row["id"])
            if self.tg.sent(inbox_tg.CARD, ref):
                continue
            message = await api.send_message(chat, inbox_tg.card_text(row)[:4000], inbox_tg.card_buttons(row))
            self.tg.mark_sent(inbox_tg.CARD, ref, chat, message["message_id"])
        for card in self.tg.open_cards(inbox_tg.CARD):
            row = InboxStore(self.ctx.store).get(int(card["ref"]))
            if row["status"] in ("waiting", "sending"):
                continue
            with contextlib.suppress(TelegramError):
                outcome = inbox_tg.OUTCOMES.get(row["status"], row["status"])
                await api.finish_card(card["chat_id"], card["message_id"], f"{outcome}: {row['subject']}")
            self.tg.close_card(inbox_tg.CARD, card["ref"])

    # ── mentions engine (task_agent.mentions) ───────────────────────────────

    async def mention_cards(self, api: TelegramAPI, chat: int) -> None:
        """One card per waiting pitch (sent once); cards whose pitch was decided elsewhere or expired are closed."""
        try:
            book = mentions_tg.notebook(self.ctx.store)
        except MentionsError:
            return  # the mentions settings file is missing or wrong: nothing to show
        for pitch in book.waiting():
            ref = str(pitch["id"])
            if self.tg.sent(mentions_tg.CARD, ref):
                continue
            message = await api.send_message(
                chat, mentions_tg.card_text(pitch, book.config)[:4000], mentions_tg.card_buttons(pitch)
            )
            self.tg.mark_sent(mentions_tg.CARD, ref, chat, message["message_id"])
        for card in self.tg.open_cards(mentions_tg.CARD):
            try:
                pitch = book.get(int(card["ref"]))
            except (MentionsError, ValueError):
                self.tg.close_card(mentions_tg.CARD, card["ref"])
                continue
            if pitch["status"] in ("waiting", "sending"):
                continue
            with contextlib.suppress(TelegramError):
                outcome = mentions_tg.OUTCOMES.get(pitch["status"], pitch["status"])
                await api.finish_card(card["chat_id"], card["message_id"], f"{outcome} — {pitch['place_name']}")
            self.tg.close_card(mentions_tg.CARD, card["ref"])

    async def mention_replies(self, api: TelegramAPI, chat: int) -> None:
        """One note per reply a pitch got (summary, suggested answer); Joe answers from the info@ mailbox."""
        try:
            book = mentions_tg.notebook(self.ctx.store)
        except MentionsError:
            return
        for pitch in book.replied():
            ref = f"{pitch['id']}:{pitch['replied_at']}"
            if self.tg.sent(mentions_tg.REPLY, ref):
                continue
            message = await api.send_message(chat, mentions_tg.reply_note(pitch)[:4000])
            self.tg.mark_sent(mentions_tg.REPLY, ref, chat, message["message_id"])

    async def mentions_week(self) -> str:
        """The weekly review's mentions line; visits are left out when Shopify can't be read."""
        try:
            book = mentions_tg.notebook(self.ctx.store)
        except MentionsError:
            return ""
        counts = book.week(now())
        try:
            data = await self.ctx.social.get(
                "/mentions/visits",
                store_id=book.config.store_id,
                days=7,
                mediums=f"{book.config.utm_medium},{book.config.deal_medium}",
            )
            visits = list((data or {}).get("rows") or [])
        except SocialError:
            visits = None
        return mentions_tg.week_line(counts, visits)

    # ── weekly review ───────────────────────────────────────────────────────

    async def weekly_review(self, api: TelegramAPI, chat: int, *, force: bool = False) -> bool:
        """Once a week, before the ad shortlist: last week against the week before, read from Shopify, with up
        to three actions. The ones the autopilot can carry out come with Confirm; nothing changes without it."""
        local = datetime.now(self.ctx.tz)
        week = f"{local:%G-W%V}"
        settings = self.ctx.settings
        due = local.weekday() == settings.telegram_ads_weekday and local.hour >= settings.telegram_summary_hour
        if not force:
            if not due or self.tg.get("review_week") == week:
                return False
            if time.time() - float(self.tg.get("review_tried") or 0) < REVIEW_RETRY_SECONDS:
                return False  # Shopify could not be read a moment ago: don't ask again every tick
            self.tg.set("review_tried", time.time())
        data = await self.ctx.social.get("/analytics/weekly-review")
        if not force:
            self.tg.set("review_week", week)
        await api.send_message(chat, data["text"])
        for action in data.get("actions") or []:
            if not action.get("executable"):
                continue
            action_id = self.tg.propose(chat, "apply_review_action", {"action_id": action["id"]}, action["text"])
            await api.send_message(chat, f"Confirm? {action['text']}", confirm_buttons(action_id))
        if affiliate_week := self.affiliate_week():
            await api.send_message(chat, affiliate_week)
        if mentions_week := await self.mentions_week():
            await api.send_message(chat, mentions_week)
        return True

    # ── weekly ad shortlist ─────────────────────────────────────────────────

    async def ad_shortlist(self, api: TelegramAPI, chat: int, *, force: bool = False) -> bool:
        """Once a week: the most-watched videos Joe hasn't been sent yet, each ready to run as a paid ad."""
        local = datetime.now(self.ctx.tz)
        week = f"{local:%G-W%V}"
        settings = self.ctx.settings
        due = local.weekday() == settings.telegram_ads_weekday and local.hour >= settings.telegram_summary_hour
        if not force and (not due or self.tg.get("ads_week") == week):
            return False
        data = await self.ctx.social.get("/analytics/ad-candidates")
        picks = [c for c in data.get("candidates") or [] if not self.tg.sent("ad", c["post_id"])][: data.get("size")]
        if not force:
            self.tg.set("ads_week", week)
        if not picks:
            await api.send_message(chat, "🎯 No new videos with views to shortlist for ads this week.")
            return True
        await api.send_message(
            chat,
            f"🎯 This week's {len(picks)} most-watched video(s), ready to run as ads in Meta Ads Manager.\n"
            "For each: new ad → upload the video (or choose the existing post) → paste the text and the link.",
        )
        for number, pick in enumerate(picks, 1):
            text = (
                f"🎯 Ad {number} of {len(picks)}: {pick['title']}\n{pick['watched']} views"
                + (f" · Sold in: {pick['sold_in']}" if pick.get("sold_in") else "")
                + (f" · {pick['post_url']}" if pick.get("post_url") else "")
                + f"\n\nAd link:\n{pick['link']}\n\nAd text:\n{pick['text']}"  # the link first: a long text is cut
            )
            try:
                message = await api.send_video(chat, await self.ctx.social.media(pick["video_asset_id"]), text)
            except (SocialError, TelegramError) as exc:
                log.info("ad pick without video (%s)", exc)
                message = await api.send_message(chat, text)
            self.tg.mark_sent("ad", pick["post_id"], chat, message["message_id"])
        return True

    async def summary(self) -> str:
        tz = self.ctx.tz
        start = datetime.now(tz).replace(hour=0, minute=0, second=0, microsecond=0)
        lines = [f"☀️ Good morning — {start:%A %-d %B}"]
        social = self.ctx.social
        try:
            cal = await social.get(
                "/calendar",
                start=int((start - timedelta(days=1)).timestamp()),
                end=int((start + timedelta(days=1)).timestamp()),
            )
            items = cal.get("items") or []
            today_items = [i for i in items if (i.get("scheduled_at") or 0) >= start.timestamp()]
            yesterday = [i for i in items if (i.get("scheduled_at") or 0) < start.timestamp()]
            by_post: dict[str, dict[str, Any]] = {}
            for item in sorted(today_items, key=lambda i: i.get("scheduled_at") or 0):
                entry = by_post.setdefault(str(item.get("post_id")), {"item": item, "channels": set()})
                entry["channels"].add(item.get("provider"))
            lines.append(f"\nToday: {len(by_post)} post(s) going out")
            for entry in list(by_post.values())[:8]:
                item, count = entry["item"], len(entry["channels"])
                lines.append(
                    f"• {self.ctx.when(item.get('scheduled_at'))[-5:]} {item.get('title') or 'Post'}"[:80]
                    + f" ({count} channel{'s' if count != 1 else ''})"
                )
            published = len({i.get("post_id") for i in yesterday if i.get("status") == "published"})
            failed = sum(1 for i in yesterday if i.get("status") == "failed")
            lines.append(
                f"Yesterday: {published} post(s) published" + (f", {failed} channel post(s) failed" if failed else "")
            )

            pending = (await social.get("/posts", status="pending_approval", page_size=1)).get("counts", {})
            waiting_posts = int(pending.get("pending_approval", 0))
            promos = await social.get("/promotions")
            running = [p for p in promos.get("promotions") or [] if p.get("status") == "running"]
            if running:
                lines.append("\nPromotions running:")
                lines += [
                    f"• {p['name']}"
                    + (f", code {p['coupon_code']}" if p.get("coupon_code") else "")
                    + f" (until {p.get('end_date')})"
                    for p in running
                ]
            nxt = next(
                (u for u in (promos.get("auto") or {}).get("upcoming") or [] if u.get("status") == "planned"), None
            )
            if nxt:
                lines.append(f"Next automatic promotion: {nxt['label']} from {nxt['start']} ({nxt['code']})")
            errors = (await social.get("/activity", level="error", limit=50)).get("items") or []
            recent_errors = sum(1 for e in errors if (e.get("created_at") or 0) >= time.time() - 86400)
        except SocialError as exc:
            lines.append(f"\n(Social Autopilot didn't answer: {exc})")
            waiting_posts, recent_errors = 0, 0
        counts = self.ctx.store.counts()
        lines.append(f"\nWaiting for you: {waiting_posts} post(s)")
        lines.append(
            f"Task Agent: {counts['queued'] + counts['running']} in progress, {counts['failed']} failed overall"
        )
        if recent_errors:
            lines.append(f"Errors in the last 24 h: {recent_errors}. Ask me “what went wrong?”.")
        return "\n".join(lines)
