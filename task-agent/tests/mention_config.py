"""A full mentions settings dict for tests (config/mentions.json's shape, test values)."""

from __future__ import annotations

import copy
import json
from pathlib import Path

CONFIG = {
    "store_id": "store_1",
    "shop_url": "https://bioluxelab.com",
    "run_hour": 8,
    "check_seconds": 300,
    "timezone": "Europe/London",
    "pitches_per_day": 3,
    "card_days": 3,
    "follow_up_days": 7,
    "place_gap_days": 90,
    "max_words": 180,
    "max_request_chars": 1500,
    "inbox_days": 3,
    "utm_medium": "pitch",
    "deal_medium": "deal",
    "sender": {
        "name": "Joe Bains",
        "title": "Founder, Bio Luxe Lab",
        "site": "bioluxelab.com",
        "address": "info@bioluxelab.com",
        "imap_host": "mail.test",
        "imap_port": 993,
        "smtp_host": "mail.test",
        "smtp_port": 465,
        "sent_folder": "Sent",
    },
    "opt_out_line": "If you'd rather not hear from me again, just say so and I won't write again.",
    "follow_up_text": "Just checking this reached you. No worries if it isn't a fit.",
    "opt_out_words": ["unsubscribe", "remove me", "not interested"],
    "digest_senders": ["helpareporter.com", "sourcebottle.com"],
    "bluesky": {"search_url": "https://api.bsky.test/search", "queries": ["#journorequest"], "days": 3, "limit": 50},
    "limits": {"max_steps": 60, "max_minutes": 45},
}


def config_dict(**changes) -> dict:
    data = copy.deepcopy(CONFIG)
    data.update(changes)
    return data


def write_config(tmp_path: Path, **changes) -> Path:
    path = tmp_path / "mentions.json"
    path.write_text(json.dumps(config_dict(**changes)))
    return path
