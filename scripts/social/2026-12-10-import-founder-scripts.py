"""Import founder video scripts written outside the studio (e.g. the 10 December stopgap batch) into
Social Autopilot, so videos recorded from them can be linked. Runs the released backend code against the
production database.

Dry run (default) prints the titles it would import; --apply writes them as ready scripts.

    .runtime/m5/venv/bin/python scripts/social/2026-12-10-import-founder-scripts.py <scripts.json> [--apply]

The JSON is a list of {title, angle, format, product_ids, style, script: {intro, segments, outro,
youtube_title, youtube_description}}.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path

from dotenv import load_dotenv

REPO = Path(__file__).resolve().parents[2]
RUNTIME = REPO / ".runtime/m5"
BACKEND = RUNTIME / "release/ai-blog-generator-python-server"


def _production_env() -> None:
    for env in (RUNTIME / "release/.env", BACKEND / ".env"):
        load_dotenv(env, override=True)
    os.environ["DB_PATH"] = str(BACKEND / "data/ai_blog_server.db")
    os.environ["APP_CONFIG_PATH"] = str(RUNTIME / "config-backend.json")
    os.chdir(BACKEND)
    sys.path.insert(0, str(BACKEND))


async def main(path: Path, apply: bool) -> None:
    from db.social_engine import founder_scripts as scripts_db
    from routes.social_engine.common import resolve_store_id
    from services.social_engine.context import load_store_context
    from services.social_engine.founder.scripts import ScriptOut, import_scripts

    items = json.loads(path.read_text())
    for item in items:
        ScriptOut.model_validate(item["script"])   # refuse a malformed file before writing anything
    store_id = await resolve_store_id("")
    existing = {row["title"] for row in await scripts_db.list_scripts(store_id, limit=1000)}
    new = [item for item in items if item["title"] not in existing]
    for item in items:
        print(("skip (already there) " if item["title"] in existing else "import ") + item["title"])
    if not apply:
        print(f"Dry run: {len(new)} to import. Add --apply to write.")
        return
    ids = await import_scripts(await load_store_context(store_id), new)
    print(f"Imported {len(ids)} scripts.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("json_path", type=Path)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    json_path = args.json_path.expanduser().resolve()
    _production_env()
    asyncio.run(main(json_path, args.apply))
