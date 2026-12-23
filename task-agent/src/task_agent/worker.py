"""The worker: takes one job at a time from the queue and runs it to a finished state."""

from __future__ import annotations

import asyncio
import contextlib
import fcntl
import logging
import re
import signal
from datetime import datetime, timedelta
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import httpx
import structlog
import uvicorn
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from pydantic import ValidationError
from pydantic_ai import (
    ModelConnectionError,
    ModelMessage,
    ModelMessagesTypeAdapter,
    ModelRateLimitError,
    ModelRequestNode,
    ModelRequestTimeout,
    ModelServerError,
    ModelUnavailableError,
    RunTimedOut,
    ToolCallPart,
    ToolReturnPart,
    UsageLimitExceeded,
    UsageLimits,
)
from pydantic_ai.models import Model

from task_agent import affiliate, event_feeds, inbox, mentions, runtime
from task_agent.accounts import AccountStore, host_matches, prefill
from task_agent.affiliate import AffiliateError
from task_agent.audit import AuditLog, StepRecorder
from task_agent.browser import BrowserHub
from task_agent.chrome import joes_chrome, make_browser
from task_agent.config import Settings
from task_agent.db import Job, JobStore, now
from task_agent.llm import build_model, model_settings
from task_agent.mentions import MentionsError
from task_agent.promotion import WAIT_FOR_JOE
from task_agent.tasks import TASKS, Finish, JobDeps
from task_agent.tasks.affiliate import PROMOTE_LINK, SCHEDULE, TEMPLATE_KEY, notebook
from task_agent.tasks.mentions import FIND_MENTIONS
from task_agent.tasks.replies import queue_answers
from task_agent.tasks.research import normalize_url
from task_agent.templates import TemplateError, TemplateStore
from task_agent.tools.browser import NeedsJoe
from task_agent.tools.browser import _allowed as login_allowed
from task_agent.tools.web import USER_AGENT

log = structlog.get_logger()

# Worth retrying later: the model server was down, busy, or a network hiccup.
TRANSIENT_ERRORS = (
    ModelConnectionError,
    ModelServerError,
    ModelUnavailableError,
    ModelRateLimitError,
    ModelRequestTimeout,
    httpx.TransportError,
)
_SOURCE_ATTR = re.compile(r'<untrusted_data source="([^"]+)"')


class JobCancelled(Exception):
    """Joe cancelled the job from the Task Agent page while it was running."""


def backoff(attempt: int) -> timedelta:
    return timedelta(minutes=min(2**attempt, 60))


def opened_urls_from(history: list[ModelMessage] | None) -> set[str]:
    """Rebuild which pages a resumed job already opened, so its source check still passes."""
    urls: set[str] = set()
    for message in history or []:
        for part in message.parts:
            if isinstance(part, ToolCallPart) and part.tool_name == "fetch_page":
                url = part.args_as_dict().get("url")
                if url:
                    urls.add(normalize_url(str(url)))
            elif isinstance(part, ToolReturnPart) and part.tool_name == "fetch_page" and isinstance(part.content, str):
                urls.update(normalize_url(u) for u in _SOURCE_ATTR.findall(part.content))
    return urls


async def run_job(
    job: Job,
    store: JobStore,
    settings: Settings,
    model: Model | None = None,
    *,
    browser: BrowserHub | None = None,
    accounts: AccountStore | None = None,
) -> str:
    """Run one claimed job. Returns its new status."""
    spec = TASKS.get(job.type)
    owner = f"job:{job.id}"
    if spec is not None and spec.joes_chrome and browser is not None:
        browser = joes_chrome(settings, browser)
    finish = Finish(store, settings, job, "failed", browser=browser)
    try:
        status = await _run_job(job, store, settings, model, browser, accounts, finish)
    finally:
        if browser is not None:
            await browser.release(owner)
    finish.status = status
    if spec is not None and spec.on_finish is not None and status != "skipped_at_start":
        try:
            await spec.on_finish(finish)
        except Exception:
            log.exception("job.on_finish_failed", job_id=job.id, type=job.type)
    return "cancelled" if status == "skipped_at_start" else status


async def _run_job(
    job: Job,
    store: JobStore,
    settings: Settings,
    model: Model | None,
    browser: BrowserHub | None,
    accounts: AccountStore | None,
    finish: Finish,
) -> str:
    jlog = log.bind(job_id=job.id, type=job.type, attempt=job.attempts)
    spec = TASKS.get(job.type)
    if spec is None:
        store.fail(job.id, f"Unknown task type '{job.type}'.")
        return "failed"
    try:
        payload = spec.payload_model.model_validate(job.payload)
    except ValidationError as exc:
        store.fail(job.id, f"Bad payload: {exc}")
        return "failed"
    if job.attempts > settings.max_attempts + 2:
        store.fail(job.id, "Interrupted too many times (worker crashed or restarted during this job).")
        return "failed"

    audit = AuditLog(settings.path(settings.log_dir) / str(job.id))
    if job.cancel_requested:
        audit.write("cancelled")
        store.mark_cancelled(job.id)
        return "cancelled"
    if spec.on_start is not None:
        reason = await spec.on_start(store, job, browser, settings)
        if reason:
            audit.write("cancelled", reason=reason)
            store.mark_cancelled(job.id, reason)
            return "skipped_at_start"
    max_steps = spec.max_steps or settings.max_steps
    max_minutes = spec.max_minutes or settings.max_minutes
    if spec.limits is not None:
        try:
            max_steps, max_minutes = spec.limits()
        except ValueError as exc:  # its settings file is missing or wrong
            audit.write("failed", error=str(exc))
            store.fail(job.id, str(exc))
            finish.error = str(exc)
            return "failed"
    history = ModelMessagesTypeAdapter.validate_json(job.checkpoint) if job.checkpoint else None
    audit.write("resume" if history else "start", attempt=job.attempts, model=settings.llm_model)
    jlog.info("job.start", resumed=bool(history))

    async with httpx.AsyncClient(timeout=30, headers={"User-Agent": USER_AGENT}) as http:
        deps = JobDeps(
            job.id,
            settings,
            http,
            opened_urls=opened_urls_from(history),
            store=store,
            browser=browser if spec.uses_browser else None,
            accounts=accounts,
            payload=payload,
            max_steps=max_steps,
        )
        prompt = None
        if not history:
            prompt = spec.render_prompt(payload)
            if spec.prepare is not None:
                try:
                    extra = await spec.prepare(deps, payload)
                except Exception as exc:  # reading the pages first is a help, not a must
                    jlog.warning("job.prepare_failed", error=f"{type(exc).__name__}: {exc}")
                    if spec.prepare_required:
                        finish.error = f"Couldn't get ready: {exc or type(exc).__name__}"
                        audit.write("failed", error=finish.error)
                        store.fail(job.id, finish.error)
                        return "failed"
                    extra = ""
                if extra:
                    prompt = f"{prompt}\n\n{extra}"
        agent = spec.build_agent(model or build_model(settings), settings)
        recorder = StepRecorder(store, audit, job.id)
        try:
            async with agent.iter(
                prompt,
                message_history=history,
                deps=deps,
                model_settings=model_settings(settings),
                usage_limits=UsageLimits(request_limit=max_steps),
                timeout=max_minutes * 60,
            ) as run:
                async for node in run:
                    recorder.observe(node)
                    if store.cancel_requested(job.id):
                        raise JobCancelled
                    if isinstance(node, ModelRequestNode):
                        # Checkpoint includes the latest tool results, so a resume never redoes them.
                        messages = run.all_messages()
                        if node.request.parts and not any(m is node.request for m in messages):
                            messages = [*messages, node.request]
                        store.save_checkpoint(job.id, ModelMessagesTypeAdapter.dump_json(messages))
            output = run.result.output.model_dump(mode="json")
        except JobCancelled:
            audit.write("cancelled")
            store.mark_cancelled(job.id)
            jlog.info("job.cancelled")
            return "cancelled"
        except NeedsJoe as need:
            finish.need = need
            if not spec.waits_for_joe and need.site != "Chrome":  # Chrome being closed isn't the place's fault
                audit.write("moved_on", site=need.site, url=need.url, reason=need.reason)
                store.mark_cancelled(job.id, f"Moved on: {need.reason}"[:500])
                jlog.info("job.moved_on", site=need.site)
                return "cancelled"
            # Park the job; the page goes to Joe on the Mac (on_finish) and it starts over when he's done.
            audit.write("needs_joe", site=need.site, url=need.url, reason=need.reason)
            store.wait_for_joe(job.id, now() + WAIT_FOR_JOE, need.reason)
            if browser is not None:
                await hand_to_joe(browser, deps, job, store, need)
            jlog.info("job.needs_joe", site=need.site)
            return "needs_you"
        except (UsageLimitExceeded, RunTimedOut) as exc:
            msg = f"Hit the job budget ({max_steps} steps / {max_minutes} min): {exc}"
            audit.write("failed", error=msg)
            store.fail(job.id, msg)
            finish.error = msg
            jlog.warning("job.budget_exceeded", error=str(exc))
            return "failed"
        except TRANSIENT_ERRORS as exc:
            msg = f"{type(exc).__name__}: {exc}"
            finish.error = msg
            if job.attempts < settings.max_attempts:
                delay = backoff(job.attempts)
                audit.write("retry_later", error=msg, delay_minutes=delay.total_seconds() / 60)
                store.retry_later(job.id, msg, delay)
                jlog.warning("job.retry_later", error=msg, delay=str(delay))
                return "queued"
            audit.write("failed", error=msg)
            store.fail(job.id, f"Gave up after {job.attempts} attempts. Last error: {msg}")
            return "failed"
        except Exception as exc:  # anything else is a real failure: record it, don't retry blindly
            msg = f"{type(exc).__name__}: {exc}"
            finish.error = msg
            audit.write("failed", error=msg)
            store.fail(job.id, msg)
            jlog.exception("job.failed")
            return "failed"

    recorder.record_final(output)
    audit.save_result(output)
    audit.write("done")
    store.finish(job.id, output)
    finish.output = output
    jlog.info("job.done", steps=recorder.n - 1)
    return "done"


async def hand_to_joe(browser: BrowserHub, deps: JobDeps, job: Job, store: JobStore, need: NeedsJoe) -> None:
    """Show the page on the Mac. If it had to be opened again, fill in the saved login for that site, if the job
    may use one (the agent's own rule: an affiliate job never gets an event type's login, nor the reverse)."""
    try:
        page, kept = await browser.hand_over(f"job:{job.id}", f"login:{need_owner_for(job, store)}", need.url)
        if not kept and (accounts := deps.accounts) is not None:
            host = urlsplit(need.url).hostname or ""
            account = next(
                (a for a in accounts.list() if login_allowed(deps, a) and host_matches(host, a["login_url"])), None
            )
            if account:
                await prefill(page, account["username"], accounts.password(account["site"]))
    except Exception as exc:  # the job is parked either way; Joe can open the page from the Logins page
        log.warning("job.hand_over_failed", job_id=job.id, error=f"{type(exc).__name__}: {exc}")


def need_owner_for(job: Job, store: JobStore) -> str:
    """The login tab's name for a job that needs Joe: per place for promotions, else per job."""
    from task_agent.promotion import PromotionStore, need_owner

    target = PromotionStore(store).by_job(job.id)
    return need_owner(target["id"]) if target else f"job-{job.id}"


class Worker:
    """Runs jobs strictly one at a time (APScheduler never starts a second drain while one is running).

    Settings saved on the admin page apply from the next job. The same process serves the admin API.
    """

    def __init__(
        self, store: JobStore, settings: Settings, model: Model | None = None, browser: BrowserHub | None = None
    ) -> None:
        self.store = store
        self.settings = settings  # .env values; the page's saved settings are layered on per job
        self.model = model
        self.current: Job | None = None
        self._lock = None  # the open lock file, once this worker is the one for its database
        self._mentions_skip: tuple[str, str] | None = None  # the last reason the mentions run was skipped
        self._feeds_checked = ""  # the day the event pages were last checked
        self.accounts = AccountStore(store, settings.path(settings.profiles_dir))
        # One shared browser for every agent, the login tabs and Telegram's "Done" buttons.
        self.browser = browser or make_browser(settings, self.accounts.shared_profile)

    def be_the_only_worker(self) -> None:
        """One worker per database. A second one would put the first one's running job back in the queue and run
        it again (the same post twice), so it stops here instead. The lock goes when this process ends."""
        if self._lock is not None:
            return
        lock = self.store.path.with_name("worker.lock").open("w")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            lock.close()
            raise SystemExit(
                f"A Task Agent worker is already running on {self.store.path} (the background service?). "
                "Stop it first; two workers would run the same job twice."
            ) from None
        self._lock = lock

    async def drain(self) -> int:
        """Run ready jobs until none are left (or the worker is paused). Returns how many ran."""
        self.be_the_only_worker()
        count = 0
        while True:
            settings, paused = runtime.effective(self.settings, self.store)
            if paused:
                break
            job = self.store.claim_next()
            if job is None:
                break
            self.current = job
            self.heartbeat()
            try:
                await run_job(job, self.store, settings, self.model, browser=self.browser, accounts=self.accounts)
            finally:
                self.current = None
                self.heartbeat()
            count += 1
        return count

    def queue_due_links(self) -> list[int]:
        """Queue a run for every affiliate link whose time has come, the longest-waiting first. Returns the new
        jobs. One run per link and day (the job's key), so a restart never queues it twice. A link whose ticked
        profiles all have an ad today moves to tomorrow; one with a run still waiting gets no second one."""
        try:
            links = notebook(self.store, runtime.effective(self.settings, self.store)[0])
            due = links.due_links(now())
        except AffiliateError as exc:
            log.warning("affiliate.schedule_skipped", error=str(exc))
            return []
        today = datetime.now(links.tz).date()
        templates = TemplateStore(self.store)
        queued: list[int] = []
        for link in due:
            if link["profiles"] and not links.free_profiles(link, today):
                links.finish_run(link["id"], ok=False, today=today)
                continue
            key = f"affiliate:{link['id']}:"
            with self.store._connect() as db:
                waiting = db.execute(
                    """SELECT 1 FROM agent_jobs WHERE status IN ('queued', 'running')
                          AND substr(idempotency_key, 1, ?) = ?""",
                    (len(key), key),
                ).fetchone()
            if waiting:
                continue
            values = {name: link[name] for name in ("link", "about", "my_experience", "how_often")}
            values["profiles"] = ",".join(link["profiles"])
            try:
                template = templates.get(TEMPLATE_KEY)
                named = f"{template.name}: {link['programme']}" if link["programme"] else ""
                title, payload = templates.build_job(template, values, named)
            except TemplateError as exc:
                log.warning("affiliate.run_not_queued", link_id=link["id"], error=str(exc))
                continue
            job_id, created = self.store.enqueue(
                PROMOTE_LINK.type,
                title,
                payload,
                PROMOTE_LINK.tool_names,
                created_by=SCHEDULE,
                template_key=TEMPLATE_KEY,
                template_values=values,
                idempotency_key=key + today.isoformat(),
            )
            if created:
                queued.append(job_id)
        return queued

    def queue_due_mentions(self, at: datetime | None = None) -> int | None:
        """Queue today's mentions run once it's past run_hour (one per day: the job's key), but only when the
        info@ mailbox password is saved. Returns the new job, or None."""
        try:
            config = mentions.load_config()
        except MentionsError as exc:
            self._mentions_skipped("settings", str(exc))
            return None
        local = (at or now()).astimezone(ZoneInfo(config.timezone))
        if local.hour < config.run_hour:
            return None
        day = local.date().isoformat()
        key = f"mentions:{day}"
        with self.store._connect() as db:
            if db.execute("SELECT 1 FROM agent_jobs WHERE idempotency_key = ?", (key,)).fetchone():
                return None
        if not mentions.Mailbox(config).has_password():
            self._mentions_skipped(day, "the info@ mailbox password isn't saved (task-agent mentions-mailbox)")
            return None
        job_id, created = self.store.enqueue(
            FIND_MENTIONS.type,
            f"Find mentions {day}",
            {"day": day},
            FIND_MENTIONS.tool_names,
            created_by="mentions-schedule",
            idempotency_key=key,
        )
        return job_id if created else None

    async def check_daily_tasks(self, at: datetime | None = None) -> None:
        """Start today's copy of each daily task once its time has come (also late, if the Mac was off)."""
        local = (at or now()).astimezone(ZoneInfo(self.settings.store_timezone))
        day = f"{local:%Y-%m-%d}"
        templates = TemplateStore(self.store)
        for job in self.store.daily_due(day, f"{local:%H:%M}"):
            key = f"daily:{job.id}:{day}"
            try:
                templates.run_again(job, created_by="daily", idempotency_key=key)
            except TemplateError as exc:  # shown as a failed task, so Joe is told in Telegram
                job_id, _ = self.store.enqueue(
                    job.type, job.title, job.payload, job.tools_allowed, idempotency_key=key, created_by="daily",
                    template_key=job.template_key, template_values=job.template_values,
                )  # fmt: skip
                self.store.fail(job_id, f"The daily run couldn't start: {exc}")
            self.store.set_daily(job.id, job.daily_at, day)

    async def check_event_feeds(self, at: datetime | None = None) -> list[int]:
        """Once a day after check_hour: queue a promotion for each new upcoming show on Joe's event pages."""
        try:
            config = event_feeds.load_config()
        except event_feeds.EventFeedsError as exc:
            log.warning("event_feeds.skipped", error=str(exc))
            return []
        local = (at or now()).astimezone(ZoneInfo(config.timezone))
        day = local.date().isoformat()
        if local.hour < config.check_hour or self._feeds_checked == day:
            return []
        async with httpx.AsyncClient(timeout=30, headers={"User-Agent": USER_AGENT}, follow_redirects=True) as http:
            queued = await event_feeds.queue_new_shows(self.store, http, at, config)
        self._feeds_checked = day
        return queued

    async def check_inbox(self) -> None:
        """Read Joe's mailboxes: junk to Junk, simple answers sent, the rest to Telegram (unless paused)."""
        settings, paused = runtime.effective(self.settings, self.store)
        if not paused:
            await inbox.run_check(self.store, settings)

    async def check_replies(self) -> list[int]:
        """Queue an answer for each site that wrote back to a promotion's email."""
        queued = await queue_answers(self.store)
        if queued:
            log.info("replies.queued", job_ids=queued)
        return queued

    def _mentions_skipped(self, when: str, reason: str) -> None:
        """Log why the run wasn't queued once per day and reason, not on every check."""
        if self._mentions_skip != (when, reason):
            self._mentions_skip = (when, reason)
            log.warning("mentions.skipped", reason=reason)

    def heartbeat(self) -> None:
        job = self.current
        self.store.heartbeat(job.id if job else None, job.title if job else None)

    async def run_forever(self, serve_api: bool = True) -> None:
        # The "skipped: maximum number of running instances" notice is the one-at-a-time rule working.
        logging.getLogger("apscheduler").setLevel(logging.ERROR)
        self.be_the_only_worker()
        requeued = self.store.requeue_interrupted()
        if requeued:
            log.info("worker.requeued_interrupted", job_ids=requeued)
        scheduler = AsyncIOScheduler()
        scheduler.add_job(
            self.drain,
            "interval",
            seconds=self.settings.poll_seconds,
            max_instances=1,
            coalesce=True,
            next_run_time=datetime.now(),
        )
        scheduler.add_job(self.heartbeat, "interval", seconds=10, next_run_time=datetime.now())
        try:
            mention_seconds = mentions.load_config().check_seconds
        except MentionsError as exc:
            log.error("mentions.schedule_off", error=str(exc), hint="fix config/mentions.json, then restart")
        else:
            scheduler.add_job(
                self.queue_due_mentions,
                "interval",
                seconds=mention_seconds,
                max_instances=1,
                coalesce=True,
                next_run_time=datetime.now(),
            )
        scheduler.add_job(
            self.check_daily_tasks,
            "interval",
            seconds=60,
            max_instances=1,
            coalesce=True,
            next_run_time=datetime.now(),
        )
        scheduler.add_job(
            self.check_replies,
            "interval",
            minutes=self.settings.reply_check_minutes,
            max_instances=1,
            coalesce=True,
            next_run_time=datetime.now(),
        )
        try:
            inbox_minutes = inbox.load_config().check_minutes
        except inbox.InboxError as exc:
            log.error("inbox.schedule_off", error=str(exc), hint="fix config/inbox.json, then restart")
        else:
            inbox.InboxStore(self.store).recover_interrupted()
            scheduler.add_job(
                self.check_inbox,
                "interval",
                minutes=inbox_minutes,
                max_instances=1,
                coalesce=True,
                next_run_time=datetime.now(),
            )
        try:
            feed_seconds = event_feeds.load_config().check_seconds
        except event_feeds.EventFeedsError as exc:
            log.error("event_feeds.schedule_off", error=str(exc), hint="fix config/event-feeds.json, then restart")
        else:
            scheduler.add_job(
                self.check_event_feeds,
                "interval",
                seconds=feed_seconds,
                max_instances=1,
                coalesce=True,
                next_run_time=datetime.now(),
            )
        try:
            check_seconds = affiliate.load_config().check_seconds
        except AffiliateError as exc:
            log.error("affiliate.schedule_off", error=str(exc), hint="fix the file, then restart the worker")
        else:
            scheduler.add_job(
                self.queue_due_links,
                "interval",
                seconds=check_seconds,
                max_instances=1,
                coalesce=True,
                next_run_time=datetime.now(),
            )
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, stop.set)

        from task_agent.telegram.bot import TelegramBot

        bot_task = asyncio.gather(  # the shop bot, and the task bot (idle until it has a token)
            TelegramBot(self.store, self.settings, browser=self.browser).run(stop),
            TelegramBot(self.store, self.settings, browser=self.browser, bot="task").run(stop),
        )
        server, server_task, ctx = None, None, None
        if serve_api:
            from task_agent.api import AppContext, create_app

            ctx = AppContext.build(self.store, self.settings, self.browser)
            server = _ApiServer(
                uvicorn.Config(
                    create_app(ctx),
                    host=self.settings.api_host,
                    port=self.settings.api_port,
                    log_level="warning",
                    access_log=False,
                )
            )
            server_task = asyncio.create_task(server.serve(), name="api")
            if not self.settings.task_agent_api_key.get_secret_value():
                log.warning("api.no_key", hint="set TASK_AGENT_API_KEY in task-agent/.env; the API refuses requests")

        scheduler.start()
        log.info(
            "worker.started",
            model=runtime.current(self.settings, self.store).llm_model,
            poll_seconds=self.settings.poll_seconds,
            api=f"http://{self.settings.api_host}:{self.settings.api_port}" if serve_api else None,
        )
        await stop.wait()
        # A job cut off here stays 'running'; the next start puts it back in the queue and it resumes.
        scheduler.shutdown(wait=False)
        if server and server_task:
            server.should_exit = True
            with contextlib.suppress(Exception):
                await asyncio.wait_for(server_task, timeout=5)
        bot_task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await bot_task
        if ctx:
            await ctx.windows.close_all()
        await self.browser.close()
        log.info("worker.stopped")


class _ApiServer(uvicorn.Server):
    """uvicorn without its own signal handling: the worker owns SIGINT/SIGTERM and stops the server."""

    @contextlib.contextmanager
    def capture_signals(self):  # type: ignore[override]
        yield
