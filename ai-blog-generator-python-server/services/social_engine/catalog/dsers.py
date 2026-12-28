"""DSers' MCP server: the login this server uses, and calls to DSers' tools.

The login is separate from anyone's Claude login. `cli dsers-login` opens DSers in the browser once; after that
the tokens renew themselves. They live beside the database (never in git, never overwritten by a deploy).
"""
from __future__ import annotations

import asyncio
import base64
import fcntl
import hashlib
import json
import os
import secrets
import time
import webbrowser
from contextlib import contextmanager
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx

from db.base import get_db_path

from ..errors import ConfigurationError, ExternalServiceError, RateLimited
from ..http import TRANSPORT_OVERRIDES, CallContext, ServiceClient

SERVICE = "dsers"
# What DSers' tools/list declares for the tools we call. No orders or billing; only products can be changed.
SCOPES = "user:read store:read supplier:read settings:read plan:read product:read product:write"
PROTOCOL_VERSION = "2025-06-18"
_RENEW_BEFORE_SECONDS = 120
_LOGIN_AGAIN = "DSers needs you to log in again (cli dsers-login)."


def auth_path() -> Path:
    return Path(get_db_path()).resolve().parent / "dsers-auth.json"


def is_connected() -> bool:
    return auth_path().exists()


def _read_auth() -> dict:
    try:
        return json.loads(auth_path().read_text())
    except FileNotFoundError:
        raise ConfigurationError("DSers isn't connected yet (cli dsers-login).") from None


def _write_auth(auth: dict) -> None:
    temporary = auth_path().with_suffix(".tmp")
    with os.fdopen(os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as handle:
        json.dump(auth, handle)
    os.replace(temporary, auth_path())


@contextmanager
def _auth_lock():
    """The web server and the scheduler share one login; renewing it twice at once would break it."""
    with open(auth_path().with_suffix(".lock"), "w") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


def _token_request(base_url: str, form: dict) -> dict:
    """Plain httpx on purpose: ServiceClient logs response bodies, and this one is all secrets."""
    try:
        with httpx.Client(base_url=base_url, timeout=30, transport=TRANSPORT_OVERRIDES.get(SERVICE)) as client:
            response = client.post("/oauth/token", data=form)
    except httpx.HTTPError as exc:
        raise ExternalServiceError(SERVICE, f"login could not reach DSers: {type(exc).__name__}", status_code=None) from exc
    if response.status_code in (400, 401):
        raise ConfigurationError(_LOGIN_AGAIN)
    if not response.is_success:
        raise ExternalServiceError(SERVICE, f"login failed with HTTP {response.status_code}",
                                   status_code=response.status_code)
    return response.json()


def _with_tokens(auth: dict, tokens: dict) -> dict:
    return {**auth, "access_token": tokens["access_token"],
            "refresh_token": tokens.get("refresh_token") or auth.get("refresh_token", ""),
            "expires_at": int(time.time()) + int(tokens.get("expires_in") or 3600)}


def _access_token(rejected: str = "") -> str:
    """A token that works now. `rejected` is one DSers just refused, so it is renewed whatever its expiry says."""
    def usable(auth: dict) -> bool:
        return auth["access_token"] != rejected and auth["expires_at"] - _RENEW_BEFORE_SECONDS > time.time()

    auth = _read_auth()
    if usable(auth):
        return auth["access_token"]
    with _auth_lock():
        auth = _read_auth()   # another process may have renewed it while we waited
        if not usable(auth):
            auth = _with_tokens(auth, _token_request(auth["base_url"], {
                "grant_type": "refresh_token", "refresh_token": auth["refresh_token"], "client_id": auth["client_id"],
            }))
            _write_auth(auth)
    return auth["access_token"]


def login(base_url: str, *, wait_seconds: int = 600) -> None:
    """Register this server with DSers, let the owner approve it in the browser, and keep the tokens."""
    answer: dict[str, str] = {}

    class Callback(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802 (http.server's name)
            query = {key: values[0] for key, values in parse_qs(urlsplit(self.path).query).items()}
            if query.get("state") == state:
                answer.update(query)
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            self.wfile.write(b"Done. You can close this tab.")

        def log_message(self, *args: Any) -> None:   # the default log line would print the login code
            pass

    state, verifier = secrets.token_urlsafe(24), secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    with HTTPServer(("127.0.0.1", 0), Callback) as server:
        redirect_uri = f"http://127.0.0.1:{server.server_port}/callback"
        registered = httpx.post(f"{base_url}/oauth/register", timeout=30, json={
            "client_name": "Shop stock checker", "redirect_uris": [redirect_uri],
            "grant_types": ["authorization_code", "refresh_token"], "response_types": ["code"],
            "token_endpoint_auth_method": "none", "scope": SCOPES,
        })
        registered.raise_for_status()
        client_id = registered.json()["client_id"]
        url = f"{base_url}/oauth/authorize?" + urlencode({
            "response_type": "code", "client_id": client_id, "redirect_uri": redirect_uri, "scope": SCOPES,
            "state": state, "code_challenge": challenge, "code_challenge_method": "S256", "resource": f"{base_url}/mcp",
        })
        print("Approve the DSers login in your browser.", flush=True)
        webbrowser.open(url)
        server.timeout = 5
        deadline = time.time() + wait_seconds
        while not answer and time.time() < deadline:
            server.handle_request()
    if "code" not in answer:
        raise ConfigurationError(f"DSers login wasn't approved ({answer.get('error', 'timed out')}).")
    tokens = _token_request(base_url, {
        "grant_type": "authorization_code", "code": answer["code"], "redirect_uri": redirect_uri,
        "client_id": client_id, "code_verifier": verifier,
    })
    with _auth_lock():
        _write_auth(_with_tokens({"base_url": base_url, "client_id": client_id}, tokens))


def _rpc_message(response: httpx.Response) -> dict:
    """The JSON-RPC answer, which the server may send as plain JSON or as an event stream."""
    if "event-stream" not in response.headers.get("content-type", ""):
        return response.json()
    for line in response.text.splitlines():
        if line.startswith("data:"):
            message = json.loads(line[5:])
            if "result" in message or "error" in message:
                return message
    raise ExternalServiceError(SERVICE, "DSers sent an empty answer")


def _rate_limited(text: str) -> RateLimited:
    """DSers allows a number of requests a day per account, shared with every other DSers assistant."""
    try:
        limit = json.loads(text)["rate_limit"]
        retry_at = int(datetime.fromisoformat(limit["reset_at"].replace("Z", "+00:00")).timestamp()) + 60
        allowed = f" ({limit['limit']} requests)"
    except (ValueError, KeyError, TypeError, AttributeError):
        retry_at, allowed = int(time.time()) + 3600, ""
    when = datetime.fromtimestamp(retry_at, timezone.utc).strftime("%d %b %H:%M UTC")
    return RateLimited(f"DSers' request limit{allowed} is used up. It works again from {when}.",
                       retry_at=max(retry_at, int(time.time()) + 60))


class DsersClient:
    def __init__(self, call_context: CallContext | None = None) -> None:
        self._ctx = call_context
        self._session: dict[str, str] = {}
        self._http = ServiceClient(SERVICE, _read_auth()["base_url"], timeout=60.0)

    async def __aenter__(self) -> "DsersClient":
        response = await self._post("initialize", {
            "protocolVersion": PROTOCOL_VERSION, "capabilities": {},
            "clientInfo": {"name": "shop-stock-checker", "version": "1"},
        }, operation="initialize")
        version = (_rpc_message(response).get("result") or {}).get("protocolVersion") or PROTOCOL_VERSION
        self._session = {"MCP-Protocol-Version": version}
        if response.headers.get("mcp-session-id"):
            self._session["Mcp-Session-Id"] = response.headers["mcp-session-id"]
        await self._post("notifications/initialized", None, operation="initialized")
        return self

    async def __aexit__(self, *exc: Any) -> None:
        await self._http.aclose()

    async def _post(self, method: str, params: dict | None, *, operation: str, idempotent: bool = True) -> httpx.Response:
        body: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            body.update(id=secrets.token_hex(8), params=params)
        rejected = ""
        for _ in range(2):
            token = await asyncio.to_thread(_access_token, rejected)
            response = await self._http.request(
                "POST", "/mcp", operation=operation, ctx=self._ctx, json=body, idempotent=idempotent, ok_statuses=(401,),
                headers={"Authorization": f"Bearer {token}", "Accept": "application/json, text/event-stream",
                         **self._session},
            )
            if response.status_code != 401:
                return response
            rejected = token
        raise ConfigurationError(_LOGIN_AGAIN)

    async def call(self, tool: str, arguments: dict, *, writes: bool = False) -> dict:
        """Run one DSers tool. `writes=True` is never repeated if its outcome is unclear."""
        message = _rpc_message(await self._post("tools/call", {"name": tool, "arguments": arguments},
                                                operation=tool, idempotent=not writes))
        if message.get("error"):
            raise ExternalServiceError(SERVICE, f"{tool}: {message['error'].get('message')}", status_code=None)
        result = message.get("result") or {}
        text = "".join(part.get("text", "") for part in result.get("content") or [] if part.get("type") == "text")
        if result.get("isError"):
            if '"RATE_LIMITED"' in text:
                raise _rate_limited(text)
            raise ExternalServiceError(SERVICE, f"{tool}: {text[:500]}", status_code=None)
        if isinstance(result.get("structuredContent"), dict):
            return result["structuredContent"]
        try:
            return json.loads(text)
        except ValueError as exc:
            raise ExternalServiceError(SERVICE, f"{tool} gave an unreadable answer: {text[:200]}") from exc
