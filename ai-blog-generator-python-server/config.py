"""
config.py — loads config.json (server + logging). Stores, models and prompts live in the DB.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path


# ---------------------------------------------------------------------------
# Data classes
# ---------------------------------------------------------------------------

@dataclass
class ServerConfig:
    host: str
    port: int
    mode: str  # "debug" | "production"

    @property
    def is_debug(self) -> bool:
        return self.mode == "debug"


@dataclass
class LoggingConfig:
    file_path: str
    max_bytes: int
    backup_count: int


@dataclass
class StoreConfig:
    id: str
    name: str
    myshopify_domain: str
    client_id: str
    client_secret: str
    default_blog_handle: str
    default_author: str
    custom_domain: str = ""

    @classmethod
    def from_row(cls, row: dict) -> "StoreConfig":
        return cls(
            id=row["id"],
            name=row["name"],
            myshopify_domain=row["myshopify_domain"],
            custom_domain=row.get("custom_domain", ""),
            client_id=row.get("client_id", ""),
            client_secret=row.get("client_secret", ""),
            default_blog_handle=row.get("default_blog_handle", "news"),
            default_author=row.get("default_author", "Store Team"),
        )


@dataclass
class AppConfig:
    server: ServerConfig
    logging: LoggingConfig


# ---------------------------------------------------------------------------
# Loader
# ---------------------------------------------------------------------------

def load_config(path: str = "config.json") -> AppConfig:
    config_path = Path(path)
    if not config_path.exists():
        raise FileNotFoundError(f"Config file not found: {config_path.resolve()}")

    with config_path.open("r", encoding="utf-8") as f:
        raw = json.load(f)

    server_raw = raw["server"]
    server = ServerConfig(
        host=server_raw["host"],
        port=int(server_raw["port"]),
        mode=server_raw.get("mode", "production"),
    )

    log_raw = raw["logging"]
    logging_cfg = LoggingConfig(
        file_path=log_raw["file_path"],
        max_bytes=int(log_raw["max_bytes"]),
        backup_count=int(log_raw["backup_count"]),
    )

    return AppConfig(server=server, logging=logging_cfg)
