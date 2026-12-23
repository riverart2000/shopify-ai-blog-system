"""An email card's trip through the real bot: sent once, edited by reply, then Send."""

from __future__ import annotations

import pytest
import respx
from test_inbox import FakeBrain, FakeMailbox, run
from test_inbox import config as config
from test_inbox import mailbox as mailbox
from test_mentions_telegram import TG, button, link, reply_to
from test_mentions_telegram import bot as bot

from task_agent import inbox
from task_agent.inbox import InboxStore


@pytest.fixture
def telegram():
    with respx.mock(assert_all_called=False) as mock:
        mock.post(url__startswith=TG).respond(json={"ok": True, "result": {"message_id": 101}})
        yield mock


async def test_card_edit_and_send(bot, store, config, telegram, monkeypatch):
    monkeypatch.setattr(inbox, "load_config", lambda: config)
    await link(bot)
    row = await run(store, config, FakeBrain("ask_joe"))
    api = bot.api()
    await bot.notifier.inbox_cards(api, 4242)
    before = len(telegram.calls)
    await bot.notifier.inbox_cards(api, 4242)
    assert len(telegram.calls) == before  # sent once
    await bot.handle_update(api, reply_to(101, "Yes please, ring me."))
    await bot.handle_update(api, button(f"inbox:{row['id']}:send"))
    assert FakeMailbox.sent == [("sam@example.com", "Yes please, ring me.\n\nJoe Bains\n")]
    assert InboxStore(store).get(row["id"])["status"] == "sent_by_joe"
    assert bot.tg.open_cards("inbox") == []
