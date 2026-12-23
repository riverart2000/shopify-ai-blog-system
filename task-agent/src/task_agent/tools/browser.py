"""Browser tools for agents, on the one shared browser (see task_agent.browser).

The model sees each page as a compact list of its links, buttons and fields, each with a ref like `e12`, and acts
by ref. Code keeps a few hard lines the model can't cross:
- passwords are only ever typed by code from the Keychain (`type_saved_login`), never seen or invented by the model;
- payment card fields are refused, and so is any button that buys something or starts a paid plan or free trial;
- addresses on this Mac or the local network, and the sites in `browser_blocked_hosts` (task_agent.config), are
  refused: a page there is never shown to the model or acted on, however the browser got to it;
- an affiliate job never opens one of Joe's own referral links, and fills in nothing on such a link's site.
"""

from __future__ import annotations

import asyncio
import re
import secrets
import string
from typing import Any, Literal
from urllib.parse import urlsplit

from pydantic_ai import RunContext, Tool
from pydantic_ai.messages import ModelMessage, ModelRequest, ToolReturnPart

from task_agent import affiliate as affiliate_settings
from task_agent.accounts import AFFILIATE_SCOPE, host_matches
from task_agent.affiliate import AffiliateError, AffiliateMailbox, link_target, link_urls
from task_agent.guardrails import wrap_untrusted
from task_agent.tasks.base import JobDeps
from task_agent.tools.web import BlockedURL, check_public_url

SNAPSHOT_MAX_CHARS = 12_000
INTERACTIVE = {
    "link", "button", "textbox", "searchbox", "combobox", "checkbox", "radio", "switch", "option", "menuitem",
    "menuitemcheckbox", "menuitemradio", "tab", "slider", "spinbutton", "listbox", "treeitem",
}  # fmt: skip
WRAPPERS = {"generic", "group", "none", "presentation", "list", "listitem", "region", "section", "article"}
_ICONS = re.compile("[-\U000f0000-\U000fffff]")
_REF = re.compile(r"\s*\[ref=[a-z0-9]+\]")
_LINE = re.compile(r"^(\s*)- (.*)$")
_ROLE = re.compile(r"^([a-z]+)\b(.*)$")
_REF_ARG = re.compile(r"(f\d+e\d+|e\d+)")
_POINTER = " [cursor=pointer]"  # Playwright's mark for something that reacts to a click, whatever its role
_NOISE = {"InlineTextBox", "LineBreak"}  # layout detail in a snapshot of one part of a page
OWN_LINK = "That is one of Joe's own referral links. Never open it; signing up through it is fraud."
_STATIC = re.compile(r'^StaticText "(.*)"$')
_DIALOG = re.compile(r"^- (dialog|alertdialog)\b")
_COVERED = re.compile(r"covered|intercepts pointer events|not interactable", re.I)
_PAYMENT = re.compile(r"card.?number|cc-|cvc|cvv|security.?code|expir|iban|sort.?code|account.?number", re.I)

# A button that costs money, by its own words…
_BUYS = re.compile(
    r"\bfree trial\b|\btry\b.{0,30}\bfree\b|\bupgrade\b|\bbuy now\b|\bpay now\b|\bplace (your |my )?order\b"
    r"|\b(start|confirm|complete)\b.{0,20}\b(trial|subscription|purchase|payment)\b|\band save \d+ ?%",
    re.I,
)
# …or because the page is the last step of a sale, where any button but these may be the one ("Continue").
_SALE = re.compile(
    r"auto-?renew|trial will begin|you agree to (upgrade|subscribe|pay)|charged until|subscription recap"
    r"|billed (every|monthly|annually|yearly)",
    re.I,
)
_LEAVES = re.compile(
    r"^\W*(close|cancel|not now|no,? thanks|no thank you|maybe later|skip|back|go back|dismiss)\W*$", re.I
)
CLICK_TEXT = """el => {
  const b = el.closest('button, a, [role=button]') || el;
  return {button: (b.innerText || b.value || b.getAttribute('aria-label') || '').slice(0, 300),
          page: document.body.innerText};
}"""
COSTS_MONEY = (
    "this would buy something or start a paid plan or trial, and only Joe may do that. Close it and leave this site; "
    "say in your result that the site wants a paid plan, and what its limit is"
)


def costs_money(button: str, page_text: str) -> bool:
    return bool(_BUYS.search(button) or (_SALE.search(page_text) and not _LEAVES.match(button)))


class NeedsJoe(Exception):  # noqa: N818 (it's a hand-over, not an error)
    """The agent can't go on without Joe (a captcha, a code, a verification email, a payment)."""

    def __init__(self, site: str, url: str, reason: str) -> None:
        super().__init__(reason)
        self.site, self.url, self.reason = site, url, reason


# ── page view ───────────────────────────────────────────────────────────────


def compact_snapshot(raw: str) -> str:
    """Shrink Playwright's AI snapshot: keep refs only on things you can use, drop empty wrappers, re-indent."""
    out: list[str] = []
    stack: list[int] = []  # original indents of the kept ancestors
    skip_below: int | None = None  # indent of a dropped line whose children go too
    for line in raw.splitlines():
        clickable = _POINTER in line  # a menu row or a calendar day is often a plain element with a click handler
        line = _ICONS.sub("", line).replace(_POINTER, "").rstrip().removesuffix(" [new]")  # OpenClaw's "changed" mark
        match = _LINE.match(line)
        if not match:
            continue
        indent, body = len(match.group(1)), match.group(2).strip()
        if skip_below is not None:
            if indent > skip_below:
                continue
            skip_below = None
        while stack and stack[-1] >= indent:
            stack.pop()
        static = _STATIC.match(body)
        if body.split(" ", 1)[0] in _NOISE or (static and out and static.group(1) in out[-1]):
            skip_below = indent  # layout detail, or text its parent already shows
            continue
        if static:
            body = "text: " + static.group(1)
        if body.startswith("/url:"):
            url = body[5:].strip()
            out.append(" " * len(stack) + "- url: " + (url[:140] + "…" if len(url) > 140 else url))
            continue
        role_match = _ROLE.match(body)
        if role_match:
            role, rest = role_match.groups()
            if role not in INTERACTIVE and not clickable:
                rest = _REF.sub("", rest)
            label = rest.strip().rstrip(":").strip()
            if (role in WRAPPERS and not label) or (role == "img" and not label):
                continue  # an empty wrapper: its children move up a level
            body = f"{role}{rest}"
        if body.strip(" :-") == "":
            continue
        out.append(" " * len(stack) + "- " + body)
        stack.append(indent)
    return "\n".join(out)


async def snapshot(deps: JobDeps, *, note: str = "", max_chars: int = SNAPSHOT_MAX_CHARS) -> str:
    """The page as the agent sees it, wrapped as untrusted data."""
    page = await _page(deps)
    with _suppress():
        await page.wait_for_load_state("domcontentloaded", timeout=10_000)
    try:
        raw = await page.aria_snapshot(mode="ai", timeout=15_000)
    except Exception as exc:
        raw = f"- text: [This page couldn't be read ({type(exc).__name__}). Try wait_for_page or open it again.]"
    if blocked := await _off_limits(deps, page.url):
        with _suppress():
            await page.go_back(wait_until="domcontentloaded", timeout=20_000)
            await page.evaluate("() => location.href")  # Joe's Chrome only tells its address in an answer
        return f"[Blocked: {blocked} The browser went back: carry on from the page before, or use open_page.]"
    view = compact_snapshot(raw)
    deps.seen_domains.update(_domains(view))
    title = ""
    with _suppress():
        title = await page.title()
    lines, has_dialog = dialogs_first(view.splitlines())
    if getattr(page, "dialog_only", False):
        note = _join(
            note,
            "(A dialog is open on top of the page, so only the dialog is shown. Use it, or close it "
            "to get back to the page.)",
        )
    elif has_dialog:
        note = _join(note, "(A dialog is open: it's shown first, and it may be covering the rest of the page.)")
    shown, size = [], 0
    for line in lines:
        if size + len(line) > max_chars:
            break
        shown.append(line)
        size += len(line) + 1
    body = "\n".join(shown)
    if len(shown) < len(lines):
        body += (
            f"\n[... {len(lines) - len(shown)} more lines below. Use find_on_page('some words') to jump to "
            "something further down, or scroll.]"
        )
    head = (f"Page: {title}\n" if title else "") + f"Address: {page.url}\n"
    if deps.browser and deps.browser.take_reopened(deps.owner):
        note = _join(note, "(The browser restarted and this page was reloaded: check what you typed.)")
    return (note + "\n" if note else "") + wrap_untrusted(page.url, head + body)


def _own_links(deps: JobDeps) -> list[str]:
    """Joe's referral links, for an affiliate job (no other job has any): every one in the notebook as it is now,
    whatever its status, and the job's own (a first run reads pages before anything else needs the link saved)."""
    if _scope(deps) != AFFILIATE_SCOPE:
        return []
    saved = link_urls(deps.store) if deps.store else []
    return [link for link in (*saved, getattr(deps.payload, "link", "")) if link]


def _own_link(deps: JobDeps, url: str) -> str:
    """Why this job may not open `url` ('' = it may): it is one of Joe's referral links, in any spelling."""
    return OWN_LINK if link_target(url) in {link_target(link) for link in _own_links(deps)} else ""


async def _own_site(deps: JobDeps) -> str:
    """Why this job may not fill in or send anything on the page it is on ('' = it may): the page is on the site
    of one of Joe's referral links, where a click can land through a redirect and a sign-up would go through his
    own link. The site the job was sent to list on is the exception. Reading and clicking stay allowed.

    shortcut: a referral link that redirects to a site with another name isn't caught; upgrade (follow each link's
    redirects once and keep the hosts) if a programme signs people up on a different domain."""
    own = _own_links(deps)
    if not own or deps.browser is None:
        return ""
    host = link_target((await _page(deps)).url)[0]
    if host == link_target(getattr(deps.payload, "url", "") or "")[0]:
        return ""
    return OWN_LINK if any(host_matches(host, link) for link in own) else ""


async def _off_limits(deps: JobDeps, url: str) -> str:
    """Why agents may not use the page at `url` ('' = they may): one of Joe's own referral links, a site on the
    `browser_blocked_hosts` list, or an address on this Mac or the local network. open_page checks the address it
    is given; this is checked on every page that is shown or used, so it also covers where a click or a new tab led.
    A referral link reached through another address's redirect is caught where it lands by `_own_site`."""
    if not url.startswith(("http://", "https://")):
        return ""
    if own := _own_link(deps, url):
        return own
    host = (urlsplit(url).hostname or "").lower()
    if any(host == blocked or host.endswith("." + blocked) for blocked in deps.settings.browser_blocked_hosts):
        return f"{host} is one of the sites agents never use."
    try:
        await check_public_url(url)
    except BlockedURL as exc:
        return str(exc)
    return ""


def _join(note: str, more: str) -> str:
    return f"{note} {more}" if note else more


def dialogs_first(lines: list[str]) -> tuple[list[str], bool]:
    """Move open dialogs to the top of the page view. Sites draw them last, which on a long page is past the part
    the agent is shown: it then keeps clicking things the dialog covers."""
    dialogs: list[str] = []
    rest: list[str] = []
    inside: int | None = None  # indent of the dialog being copied
    for line in lines:
        indent = len(line) - len(line.lstrip())
        if inside is not None and indent > inside:
            dialogs.append(line[inside:])
            continue
        inside = None
        if _DIALOG.match(line.lstrip()):
            inside = indent
            dialogs.append(line[inside:])
        else:
            rest.append(line)
    return dialogs + rest, bool(dialogs)


def _domains(text: str) -> set[str]:
    found = set()
    for url in re.findall(r"https?://[^\s\"'<>)\]]+", text):
        host = (urlsplit(url).hostname or "").lower().removeprefix("www.")
        if host:
            found.add(host)
    return found


class _suppress:
    def __enter__(self) -> None:
        return None

    def __exit__(self, *exc: object) -> bool:
        return True


async def _page(deps: JobDeps) -> Any:
    if deps.browser is None:
        raise RuntimeError("This task has no browser.")
    check = getattr(deps.browser, "ensure_connected", None)  # Joe's Chrome (task_agent.chrome)
    if check is not None:
        reason = await check()
        if reason:
            raise NeedsJoe(
                "Chrome",
                "",
                f"{reason}. Open Chrome on the Mac and check the OpenClaw extension is on, then press Done.",
            )
    return await deps.browser.page(deps.owner)


async def _locate(deps: JobDeps, ref: str) -> Any:
    match = _REF_ARG.search(ref or "")
    if not match:
        raise _ToolProblem(f"'{ref}' isn't a ref. Use the [ref=…] value from the page, e.g. e12.")
    page = await _page(deps)
    if getattr(page, "is_relay", False):
        if not page.opened:
            raise _ToolProblem(
                "No page is open in this run (the job started again, so its tab was closed). Use open_page with "
                "the page's address first"
            )
        if page.refs is None:  # no look at this page yet (e.g. after a restart): read it so old refs are caught
            with _suppress():
                await page.aria_snapshot(mode="ai", timeout=15_000)
    if blocked := await _off_limits(deps, page.url):
        raise _ToolProblem(f"Blocked: {blocked}")
    locator = page.locator(f"aria-ref={match.group(1)}")
    try:
        if await locator.count() == 0:
            raise _ToolProblem(f"Nothing on the page has ref {match.group(1)} any more. Look at the page again.")
    except _ToolProblem:
        raise
    except Exception as exc:
        raise _ToolProblem(f"Ref {match.group(1)} didn't work ({_why(exc)}). Look at the page again.") from exc
    return locator


class _ToolProblem(Exception):
    """A tool couldn't do what was asked; the message goes back to the model."""


class Stuck(Exception):
    """The agent kept failing at the page; the job stops instead of using up its whole budget."""


SETTLE_SECONDS = 1.2  # wait after an action before reading the page again
SAME_FAILURE_WARNING = 3  # the same action failing this often: the model is told to change approach
FAILURES_TO_STOP = 8  # this many page actions in a row failing: the job stops


def _why(exc: Exception) -> str:
    """What went wrong, in the tool's own words (OpenClaw's message, not just the error's class)."""
    text = " ".join(str(exc).split())
    return f"{type(exc).__name__}: {text[:200]}" if text else type(exc).__name__


async def _failed(deps: JobDeps, action: str, problem: str) -> str:
    """Tell the model what went wrong, with the page as it is now (fresh refs). Stops a job that's stuck."""
    deps.failed_actions.append(action)
    run = deps.failed_actions
    if len(run) >= FAILURES_TO_STOP:
        raise Stuck(f"the last {len(run)} page actions all failed, so the job stopped. Last one: {problem}")
    note = f"[{problem}]"
    if run.count(action) >= SAME_FAILURE_WARNING:
        note += (
            f" [That's {run.count(action)} times the same thing failed. Don't repeat it: use a ref from the page "
            "below, open the page again, or finish and say what's in the way.]"
        )
    return await _show(deps, note + " The page now:")


async def _after_action(deps: JobDeps, note: str) -> str:
    deps.failed_actions.clear()
    return await _show(deps, note)


async def _show(deps: JobDeps, note: str) -> str:
    page = await _page(deps)
    with _suppress():
        await page.wait_for_load_state("domcontentloaded", timeout=8_000)
    await asyncio.sleep(SETTLE_SECONDS)  # let scripts update the page (menus, validation messages)
    return await snapshot(deps, note=note)


async def _attributes(locator: Any) -> dict[str, str]:
    try:
        return await locator.evaluate(
            """e => ({tag: e.tagName.toLowerCase(), type: (e.getAttribute('type') || '').toLowerCase(),
                     auto: e.getAttribute('autocomplete') || '', name: e.getAttribute('name') || '',
                     id: e.id || '', placeholder: e.getAttribute('placeholder') || '',
                     label: e.getAttribute('aria-label') || ''})"""
        )
    except Exception:
        return {}


def _is_payment(attrs: dict[str, str]) -> bool:
    text = " ".join(attrs.get(k, "") for k in ("auto", "name", "id", "placeholder", "label"))
    return bool(_PAYMENT.search(text))


# ── tools ───────────────────────────────────────────────────────────────────


async def open_page(ctx: RunContext[JobDeps], url: str) -> str:
    """Go to a web address in the browser and show the page (its text, links, buttons and fields with refs)."""
    if own := _own_link(ctx.deps, url):
        return f"[Refused: {own}]"
    try:
        await check_public_url(url)
    except BlockedURL as exc:
        return f"[Blocked: {exc}]"
    page = await _page(ctx.deps)
    try:
        await page.goto(url, wait_until="domcontentloaded", timeout=45_000)
    except Exception as exc:
        return f"[Couldn't open {url}: {_why(exc)}. Check the address or try again.]"
    await asyncio.sleep(1.5)
    return await snapshot(ctx.deps)


async def look(ctx: RunContext[JobDeps]) -> str:
    """Show the current page again (after it changed by itself, or to check the result of what you did)."""
    return await snapshot(ctx.deps)


async def find_on_page(ctx: RunContext[JobDeps], text: str) -> str:
    """Search the whole current page (including the part not shown) for some words. Returns matching lines with refs."""
    page = await _page(ctx.deps)
    try:
        view = compact_snapshot(await page.aria_snapshot(mode="ai", timeout=15_000))
    except Exception as exc:
        return f"[Couldn't read the page: {type(exc).__name__}]"
    if blocked := await _off_limits(ctx.deps, page.url):
        return f"[Blocked: {blocked}]"
    lines = view.splitlines()
    words = text.lower().split()
    hits = [i for i, line in enumerate(lines) if all(w in line.lower() for w in words)]
    only_dialog = getattr(page, "dialog_only", False)
    if not hits:
        where = "in the dialog that's open on top of the page (close it to search the page)" if only_dialog else ""
        return f"[No line {where or 'on this page'} contains: {text}]"
    chunks, last = [], -1
    for i in hits[:15]:
        start, end = max(i - 2, last + 1), min(i + 3, len(lines))
        if start < end:
            chunks.append("\n".join(lines[start:end]))
            last = end - 1
    found = wrap_untrusted(page.url, f"Matches for '{text}' ({len(hits)} lines):\n" + "\n…\n".join(chunks))
    return ("(Only the dialog that's open on top of the page was searched.)\n" if only_dialog else "") + found


async def click(ctx: RunContext[JobDeps], ref: str) -> str:
    """Click a link, button, tab, menu item or option by its ref. Returns the page afterwards."""
    locator = None
    try:
        locator = await _locate(ctx.deps, ref)
        text = await locator.evaluate(CLICK_TEXT) or {}
        if costs_money(str(text.get("button") or ""), str(text.get("page") or "")):
            raise _ToolProblem(f"Refused: {COSTS_MONEY}.")
        await locator.click(timeout=10_000)
    except _ToolProblem as exc:
        return await _failed(ctx.deps, f"click {ref}", str(exc))
    except Exception as exc:
        return await _failed(ctx.deps, f"click {ref}", await _click_problem(locator, ref, exc))
    return await _after_action(ctx.deps, f"Clicked {ref}.")


# What is drawn on top of an element: "dialog", "layer" (a full-page layer, as behind an open menu), "other" or "".
# Only the kind comes back, never the page's own words: this goes to the model outside the untrusted-data wrapper.
ON_TOP = """(el) => {
  const r = el.getBoundingClientRect();
  if (!r.width || !r.height) return '';
  const inside = (v, max) => Math.min(Math.max(v, 0), max - 1);
  const x = inside(r.left + r.width / 2, innerWidth), y = inside(r.top + r.height / 2, innerHeight);
  const top = document.elementFromPoint(x, y);
  if (!top || top === el || el.contains(top) || top.contains(el)) return '';
  for (let n = top; n && n !== document.body; n = n.parentElement) {
    const role = n.getAttribute('role');
    const dialog = role === 'dialog' || role === 'alertdialog' || n.tagName === 'DIALOG';
    if (dialog || n.getAttribute('aria-modal') === 'true') return 'dialog';
  }
  return top.offsetWidth >= innerWidth * 0.9 && top.offsetHeight >= innerHeight * 0.9 ? 'layer' : 'other';
}"""
COVERED_BY = {
    "dialog": "a dialog is open on top of it. Use the dialog, or close it first.",
    "layer": (
        "a full-page layer is on top of it, which means a menu or pop-up is open. Use what's open, or close it "
        "(its close button, or press_key Escape)."
    ),
    "other": (
        "something else on the page is on top of it (a sticky bar, a banner or a pop-up). Close that, or scroll "
        "so the thing you want is clear of it."
    ),
    "": "something is on top of it. Close any open menu, dialog or banner first (press_key Escape often works).",
}


async def _click_problem(locator: Any, ref: str, exc: Exception) -> str:
    """Why a click failed. When the element is covered, say by what, so the agent deals with that instead of
    clicking again."""
    why = _why(exc)
    if not _COVERED.search(why):
        return f"Click on {ref} didn't work ({why})"
    kind = ""
    if locator is not None:
        with _suppress():
            kind = str(await locator.evaluate(ON_TOP) or "")
    return f"Click on {ref} didn't work: {COVERED_BY.get(kind, COVERED_BY[''])}"


async def type_text(
    ctx: RunContext[JobDeps], ref: str, text: str, press_enter: bool = False, key_by_key: bool = False
) -> str:
    """Type into a text box (replacing what's there). key_by_key=True types one key at a time, for date pickers and
    search boxes that only react to real typing. Never use this for passwords: use type_saved_login."""
    if why := await _own_site(ctx.deps):
        return f"[Refused: {why}]"
    if len(text) > 6_000:
        return "[That's too long for one box (6,000 characters at most).]"
    try:
        locator = await _locate(ctx.deps, ref)
    except _ToolProblem as exc:
        return await _failed(ctx.deps, f"type {ref}", str(exc))
    attrs = await _attributes(locator)
    if attrs.get("type") == "password":
        return "[Refused: this is a password box. Use type_saved_login (or save_new_login first for a new account).]"
    if _is_payment(attrs):
        raise NeedsJoe("payment", (await _page(ctx.deps)).url, "This step asks for payment details. Joe pays himself.")
    try:
        if key_by_key:
            await locator.click(timeout=10_000)
            await locator.press("ControlOrMeta+a")
            await locator.press("Backspace")
            await locator.press_sequentially(text, delay=40, timeout=60_000)
        else:
            try:
                await locator.fill(text, timeout=10_000)
            except Exception:
                if getattr(locator, "page", None) is not None and getattr(locator.page, "is_relay", False):
                    raise  # Chrome already typed the way a person does: its error is the one to report
                await locator.click(timeout=10_000)
                await locator.press("ControlOrMeta+a")
                await (await _page(ctx.deps)).keyboard.type(text, delay=10)
        if press_enter:
            await locator.press("Enter")
    except Exception as exc:
        return await _failed(ctx.deps, f"type {ref}", f"Typing into {ref} didn't work ({_why(exc)})")
    return await _after_action(ctx.deps, f"Typed into {ref}.")


async def choose_option(ctx: RunContext[JobDeps], ref: str, option: str) -> str:
    """Pick an option in a drop-down list (a <select>) by its visible text. For custom drop-downs, click them open
    and click the option instead."""
    if why := await _own_site(ctx.deps):
        return f"[Refused: {why}]"
    try:
        locator = await _locate(ctx.deps, ref)
        try:
            await locator.select_option(label=option, timeout=5_000)
        except Exception:
            await locator.select_option(option, timeout=5_000)
    except _ToolProblem as exc:
        return await _failed(ctx.deps, f"choose {ref}", str(exc))
    except Exception as exc:
        return await _failed(
            ctx.deps,
            f"choose {ref}",
            f"Choosing '{option}' in {ref} didn't work ({_why(exc)}). If it isn't a plain "
            "list, click it open and click the option",
        )
    return await _after_action(ctx.deps, f"Chose '{option}' in {ref}.")


async def set_checkbox(ctx: RunContext[JobDeps], ref: str, checked: bool = True) -> str:
    """Tick (checked=True) or untick a checkbox, radio button or switch."""
    if why := await _own_site(ctx.deps):
        return f"[Refused: {why}]"
    try:
        locator = await _locate(ctx.deps, ref)
        await locator.set_checked(checked, timeout=10_000)
    except _ToolProblem as exc:
        return await _failed(ctx.deps, f"tick {ref}", str(exc))
    except Exception as exc:
        return await _failed(ctx.deps, f"tick {ref}", f"Ticking {ref} didn't work ({_why(exc)}). Try clicking it")
    return await _after_action(ctx.deps, f"{'Ticked' if checked else 'Unticked'} {ref}.")


async def press_key(ctx: RunContext[JobDeps], key: str) -> str:
    """Press a key on the page, e.g. Enter, Tab, Escape, ArrowDown."""
    if why := await _own_site(ctx.deps):
        return f"[Refused: {why}]"
    if not re.fullmatch(r"[A-Za-z0-9+]{1,30}", key):
        return "[Use a key name like Enter, Tab, Escape or ArrowDown.]"
    page = await _page(ctx.deps)
    try:
        if re.search(r"enter|space", key, re.I):  # they press whatever button has the focus
            text = await page.evaluate(f"() => ({CLICK_TEXT})(document.activeElement || document.body)") or {}
            if costs_money(str(text.get("button") or ""), str(text.get("page") or "")):
                return await _failed(ctx.deps, f"press {key}", f"Refused: {COSTS_MONEY}.")
        await page.keyboard.press(key)
    except Exception as exc:
        return await _failed(ctx.deps, f"press {key}", f"Pressing {key} didn't work ({_why(exc)})")
    return await _after_action(ctx.deps, f"Pressed {key}.")


async def scroll(ctx: RunContext[JobDeps], direction: Literal["down", "up"] = "down") -> str:
    """Scroll the page a screen down or up (pages that load more as you scroll)."""
    page = await _page(ctx.deps)
    with _suppress():
        await page.mouse.wheel(0, 800 if direction == "down" else -800)
    return await _after_action(ctx.deps, f"Scrolled {direction}.")


async def go_back(ctx: RunContext[JobDeps]) -> str:
    """Go back to the previous page."""
    page = await _page(ctx.deps)
    with _suppress():
        await page.go_back(wait_until="domcontentloaded", timeout=20_000)
    return await _after_action(ctx.deps, "Went back.")


async def wait_for_page(ctx: RunContext[JobDeps], seconds: int = 3) -> str:
    """Wait a few seconds (1–20) for a slow page, then show it."""
    await asyncio.sleep(max(1, min(int(seconds), 20)))
    return await snapshot(ctx.deps)


async def upload_event_image(ctx: RunContext[JobDeps], ref: str) -> str:
    """Upload the event's picture: give the ref of the file box or the 'upload image' button."""
    if why := await _own_site(ctx.deps):
        return f"[Refused: {why}]"
    path = getattr(ctx.deps.payload, "image_path", "") or ""
    if not path:
        return "[There's no event picture for this event. Skip the image if the site allows it.]"
    try:
        locator = await _locate(ctx.deps, ref)
    except _ToolProblem as exc:
        return await _failed(ctx.deps, f"upload {ref}", str(exc))
    page = await _page(ctx.deps)
    try:
        attrs = await _attributes(locator)
        file_box = attrs.get("tag") == "input" and attrs.get("type") == "file"
        if hasattr(locator, "upload_file"):  # Joe's Chrome: OpenClaw sets the file box or clicks and picks
            await locator.upload_file(path, file_input=file_box)
        elif file_box:
            await locator.set_input_files(path, timeout=10_000)
        else:
            async with page.expect_file_chooser(timeout=10_000) as chooser:
                await locator.click(timeout=10_000)
            await (await chooser.value).set_files(path)
    except Exception as exc:
        return await _failed(
            ctx.deps,
            f"upload {ref}",
            f"Upload didn't work ({_why(exc)}). Give the ref of the file box or the button that opens the file picker",
        )
    return await _after_action(ctx.deps, "Uploaded the event picture.")


# ── logins ──────────────────────────────────────────────────────────────────


def _event_type(deps: JobDeps) -> str | None:
    """The task's event type key, or None for a task without one (then every login is available)."""
    return getattr(deps.payload, "event_type", "") or None


def _scope(deps: JobDeps) -> str | None:
    """Whose logins the task uses: AFFILIATE_SCOPE for an affiliate job, else its event type's key, else None."""
    if getattr(deps.payload, "login_scope", "") == AFFILIATE_SCOPE:
        return AFFILIATE_SCOPE
    return _event_type(deps)


def _allowed(deps: JobDeps, account: dict[str, Any]) -> bool:
    """A task uses the shared logins and its own scope's. One with no scope uses every event type's too, but never
    the affiliate ones."""
    scope, owner = _scope(deps), account.get("event_type", "")
    return owner != AFFILIATE_SCOPE if scope is None else owner in ("", scope)


async def saved_logins(ctx: RunContext[JobDeps]) -> str:
    """List the site logins saved for Joe (site key, login page, username). Passwords are never shown."""
    if ctx.deps.accounts is None:
        return "[No saved logins are available to this task.]"
    rows = [a for a in ctx.deps.accounts.list() if _allowed(ctx.deps, a)]
    if not rows:
        return "No saved logins yet. The shared browser may still be logged in to some sites: open them and look."
    lines = [
        f"- {a['site']}: {a['label']}, login page {a['login_url']}, username {a['username'] or '(none)'}, "
        f"{'password saved' if a['has_password'] else 'no password saved'}"
        + (", " + _whose(a))
        + (f", last worked {a['last_login_ok_at'][:10]}" if a.get("last_login_ok_at") else "")
        for a in rows
    ]
    return "Saved logins (the browser is often already logged in, so check the page first):\n" + "\n".join(lines)


def _whose(account: dict[str, Any]) -> str:
    owner = account.get("event_type")
    if owner == AFFILIATE_SCOPE:
        return "for affiliate links"
    return f"for {account['event_type_name'] or owner} events" if owner else "shared"


async def type_saved_login(ctx: RunContext[JobDeps], ref: str, site: str, part: Literal["username", "password"]) -> str:
    """Fill the username or password box from a saved login (see saved_logins). You never see the password."""
    if why := await _own_site(ctx.deps):
        return f"[Refused: {why}]"
    if ctx.deps.accounts is None:
        return "[No saved logins are available to this task.]"
    try:
        account = ctx.deps.accounts.get(site)
    except LookupError:
        return f"[No saved login '{site}'. Check saved_logins, or save_new_login when signing up.]"
    if not _allowed(ctx.deps, account):
        return f"[{account['label']} belongs to another event type. Use this task's logins (saved_logins).]"
    value = account["username"] if part == "username" else ctx.deps.accounts.password(site)
    if not value:
        return f"[The saved login for {account['label']} has no {part}.]"
    # A login is only ever typed on its own site: a page can't talk the agent into typing it somewhere else.
    login_url = account.get("login_url") or ""
    if not host_matches(urlsplit((await _page(ctx.deps)).url).hostname or "", login_url):
        return (
            f"[Refused: the saved login for {account['label']} is only typed on its own site "
            f"({urlsplit(login_url).hostname or 'no login page saved'}), and this page is another site. "
            f"Open {login_url or 'its login page'} to log in there.]"
        )
    try:
        locator = await _locate(ctx.deps, ref)
        if part == "password" and (await _attributes(locator)).get("type") != "password":
            # In any other box the password would show on the page, and so to the model and in the logs.
            return "[Refused: that isn't a password box. Give the ref of the password box.]"
        await locator.fill(value, timeout=10_000)
    except _ToolProblem as exc:
        return await _failed(ctx.deps, f"login {ref}", str(exc))
    except Exception as exc:  # the error's class only: its text could echo what was typed
        return await _failed(ctx.deps, f"login {ref}", f"Filling {ref} didn't work ({type(exc).__name__})")
    return await _after_action(ctx.deps, f"Filled the {part} for {account['label']}.")


def new_password() -> str:
    """Strong and accepted by fussy sign-up forms: letters, digits and a symbol."""
    alphabet = string.ascii_letters + string.digits
    core = "".join(secrets.choice(alphabet) for _ in range(16))
    return f"{core[:8]}-{core[8:]}{secrets.choice('23456789')}!"


async def save_new_login(ctx: RunContext[JobDeps], site_name: str, login_url: str, username: str) -> str:
    """Before signing up on a new site: saves the login (with a new strong password in the Keychain) and returns its
    site key. Then fill the sign-up form's password box with type_saved_login(ref, site, 'password')."""
    if why := await _own_site(ctx.deps):
        return f"[Refused: {why}]"
    if ctx.deps.accounts is None:
        return "[Saving logins isn't available to this task.]"
    for account in ctx.deps.accounts.list():
        if _allowed(ctx.deps, account) and account["label"].lower() == site_name.strip().lower():
            if not account["has_password"]:
                ctx.deps.accounts.save(
                    site=account["site"],
                    label=account["label"],
                    login_url=account["login_url"],
                    username=username or account["username"],
                    password=new_password(),
                    notes=account.get("notes") or "",
                )
            return f"There's already a saved login for {account['label']}: site key '{account['site']}'."
    try:
        account = ctx.deps.accounts.save(
            label=site_name,
            login_url=login_url,
            username=username,
            password=new_password(),
            notes="Made by an agent",
            event_type=_scope(ctx.deps) or "",
        )
    except ValueError as exc:
        return f"[{exc}]"
    return f"Saved. Site key '{account['site']}'. Use type_saved_login(ref, '{account['site']}', 'password')."


async def check_inbox(ctx: RunContext[JobDeps], site_name: str) -> str:
    """Look in this task's inbox for a code or link the site just sent (recent emails only). Returns only codes
    and the site's verify/login links, never whole emails. If nothing yet, wait 20 seconds and check
    again, up to 6 times."""
    from task_agent.event_types import EventTypeError, EventTypeStore, codes_and_links, matches_site, site_words

    kind = _event_type(ctx.deps)
    affiliate = _scope(ctx.deps) == AFFILIATE_SCOPE  # an affiliate job reads the agent's own mailbox
    if not (kind or affiliate) or ctx.deps.store is None:
        return "[This task has no event type inbox. Use ask_joe for the code.]"
    page_url = ""
    if ctx.deps.browser is not None and ctx.deps.browser.has_tab(ctx.deps.owner):
        page_url = (await _page(ctx.deps)).url
    words = site_words(site_name, page_url)
    minutes = 30  # an event type's inbox (EventTypeStore.recent_messages)
    try:
        if affiliate:
            config = affiliate_settings.load_config()
            minutes = config.inbox_minutes
            messages = await AffiliateMailbox(ctx.deps.store).recent(minutes, config.inbox_messages)
        else:
            messages = await EventTypeStore(ctx.deps.store).recent_messages(kind)
    except (EventTypeError, AffiliateError, LookupError) as exc:
        return f"[{exc} Use ask_joe for the code.]"
    except Exception as exc:  # the mail server is down or refused: Joe can still read it himself
        return f"[Couldn't read the inbox ({type(exc).__name__}). Use ask_joe for the code.]"
    lines = []
    for message in messages:
        if not matches_site(message, words):
            continue
        codes, links = codes_and_links(message, words)
        when = message["received"].strftime("%H:%M UTC")
        lines.append(
            f'- {when} from {message["from"]}: "{message["subject"]}"\n'
            f"  codes: {', '.join(codes) or '(none found)'}\n"
            f"  links: {' '.join(links) or '(none)'}"
        )
    if not lines:
        return (
            f"[No email from {site_name} in the last {minutes} minutes. Wait 20 seconds (wait_for_page 20) and check "
            "again, up to 6 times; ask the site to send it again after the third. Still nothing: use ask_joe.]"
        )
    return wrap_untrusted("inbox", "Newest first:\n" + "\n".join(lines[:5]))


async def ask_joe(ctx: RunContext[JobDeps], site_name: str, what_joe_must_do: str) -> str:
    """Hand the current page to Joe when only a person can do the next step: a captcha, a code sent by text or
    email, a verification email to click, a 2-step login, or a payment. The task pauses and starts again after he's
    done it. Say exactly what he needs to do, e.g. "Enter the 6-digit code Meetup emailed to events@…"."""
    page = await _page(ctx.deps)
    raise NeedsJoe(site_name.strip()[:60] or "site", page.url, what_joe_must_do.strip()[:300])


# ── tool sets and history trimming ───────────────────────────────────────────

READ_TOOLS = (open_page, look, find_on_page, click, scroll, go_back, wait_for_page)
ACT_TOOLS = (type_text, choose_option, set_checkbox, press_key, upload_event_image)
LOGIN_TOOLS = (saved_logins, type_saved_login, save_new_login, check_inbox, ask_joe)
BROWSER_TOOL_NAMES = {f.__name__ for f in (*READ_TOOLS, *ACT_TOOLS, *LOGIN_TOOLS)}
VIEW_TOOLS = {f.__name__ for f in (*READ_TOOLS, *ACT_TOOLS, type_saved_login)} - {"find_on_page"}


def tools(*groups: tuple[Any, ...]) -> tuple[Tool[JobDeps], ...]:
    return tuple(Tool(fn, takes_ctx=True) for group in groups for fn in group)


def keep_recent_pages(messages: list[ModelMessage], keep: int = 1, batch: int = 2) -> list[ModelMessage]:
    """Older page views are replaced by a one-line note so long browser tasks fit the model's memory.

    Done in batches: once more than `batch` full page views pile up, all but the newest `keep` are shortened at once.
    In between, the conversation only grows at the end, so oMLX reuses its cached prompt and reads just the new page.
    (Shortening one view every step changed the prompt two pages back, so every step re-read the last two pages.)"""
    views = [
        part
        for message in messages
        if isinstance(message, ModelRequest)
        for part in message.parts
        if isinstance(part, ToolReturnPart)
        and part.tool_name in VIEW_TOOLS
        and isinstance(part.content, str)
        and "<untrusted_data" in part.content
    ]
    if len(views) <= batch:
        return messages
    for part in views[: len(views) - keep]:
        first = part.content.split("\n", 1)[0] if not part.content.startswith("<") else ""
        address = re.search(r"Address: (\S+)", part.content)
        part.content = (
            f"{first} [Old page view removed to save space"
            + (f"; it was {address.group(1)}" if address else "")
            + ". Use look to see the page now.]"
        ).strip()
    return messages
