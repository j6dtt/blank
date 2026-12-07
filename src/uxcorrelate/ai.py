"""The self-hosted AI service the chat will use (OpenAI-style chat API).

The AI never reads Aternity and never counts: it picks one of our reviewed
building blocks (`chat.TOOLS`), our code counts, and the AI words the answer.

Assumed, until `uxcorrelate verify --ai` has run against the live services:
the service speaks the OpenAI chat API (POST <base_url>/chat/completions,
GET <base_url>/models, tool calls in `choices[0].message.tool_calls`). Paths,
extra query values and the login header are settings (`AiService`), so a
service that differs needs config, not code. No token limit or temperature
is sent: some models refuse them.

A service with `token_url` set gives no fixed key but an access token (OAuth2
client credentials, as the service's own example of Dec 2026 does it: a form
POST of grant_type, scope, client_id and client_secret, the reply's
`access_token`). The token is asked for here, held in memory for the whole
process and sent where the key went. How long one lasts was not known when
this was written, so two rules together: a new one `TOKEN_EARLY_S` before
the reply says it ends, and whatever it says a call refused with 401 or 403
gets a new token and one more try. The token and the secret are never
logged, printed or put in an error.
"""

from __future__ import annotations

import base64
import json
import os
import threading
import time

import httpx

from .config import AiService
from .http import ApiError, RestClient

NO_LIST = (404, 405)  # a service that answers but has no model list (GPT-5.4 on prod: 404): an answer
LOGINS = ("bearer", "api-key")  # "Authorization: Bearer <key>" or an "api-key: <key>" header
TOKEN_FIELD = "access_token"  # the token's name in the token address's reply
TOKEN_REFUSED = (401, 403)  # the service no longer takes the token held: a new one, and the call once more
TOKEN_EARLY_S = 60  # seconds before a token ends that a new one is asked for (half its life when it is shorter)
TOKEN_TIMEOUT_S = 30  # seconds the token address gets to answer

_tokens: dict[tuple, dict] = {}  # the token held for each service: every chat, Explain and the light share it
_tokens_lock = threading.Lock()  # one request for a token at a time


def token_url(cfg) -> str:
    """The address a service's token is asked for at; empty: it takes a fixed key (also for settings
    of before this, which have no such field: a host with this file and an older config.py still runs)."""
    return str(getattr(cfg, "token_url", "") or "")


def token_id_env(cfg: AiService) -> str:
    """The .env line that holds a token service's client id."""
    return str(getattr(cfg, "token_id_env", "") or "") or (f"{cfg.key_env}_ID" if cfg.key_env else "")


def _lifetime(data: dict, token: str) -> tuple[float | None, str]:
    """How many seconds a token lasts and who says so: the reply's expires_in, else the end written in
    the token itself when it is a JWT, else not known (None)."""
    said = data.get("expires_in")
    try:
        if not isinstance(said, bool) and said is not None and float(said) > 0:
            return float(said), "expires_in"
    except (TypeError, ValueError):
        pass
    parts = token.split(".")
    if len(parts) == 3:
        try:
            claims = json.loads(base64.urlsafe_b64decode(parts[1] + "=" * (-len(parts[1]) % 4)))
            lasts = float(claims["exp"]) - time.time()
            if lasts > 0:
                return lasts, "the token itself"
        except Exception:  # not a JWT, or one without an end: not known
            pass
    return None, ""


def forget_tokens() -> None:
    """Drop every token held (the tests start clean with it)."""
    with _tokens_lock:
        _tokens.clear()


class AiClient:
    def __init__(self, cfg: AiService, key: str = "", login: str = "",
                 transport: httpx.BaseTransport | None = None, env=None):
        self.cfg = cfg
        self.transport = transport
        self.http = RestClient(f"AI service {cfg.name}", cfg.base_url, timeout=cfg.timeout, retries=1,
                               transport=transport)
        self.login = login or cfg.login or LOGINS[0]
        self.key = key  # the fixed key, or a token service's client secret
        id_env = token_id_env(cfg) if token_url(cfg) else ""
        self.client_id = str((os.environ if env is None else env).get(id_env, "")) if id_env else ""
        self.headers = {} if token_url(cfg) else self._auth(key)

    def _auth(self, key: str) -> dict:
        """The login header for a key or a token."""
        return {} if not key else ({"api-key": key} if self.login == "api-key" else {"Authorization": f"Bearer {key}"})

    # -- a service that gives a token ----------------------------------------------------------
    def _scope(self) -> str:
        return str(getattr(self.cfg, "token_scope", "") or "")

    def _token_key(self) -> tuple:
        return (token_url(self.cfg), self.client_id, self._scope())

    def _ask_token(self) -> dict:
        """A new token from the token address: {"token", "until", "lasts", "said", "keys", "took"}.
        An ApiError here never holds the reply, the address or the secret."""
        name = f"AI service {self.cfg.name}"
        form = {"grant_type": "client_credentials", "client_id": self.client_id, "client_secret": self.key}
        if self._scope():
            form["scope"] = self._scope()
        http = RestClient(name, token_url(self.cfg), timeout=min(self.cfg.timeout, TOKEN_TIMEOUT_S),
                          retries=self.http.retries, transport=self.transport)
        started = time.monotonic()
        try:
            data = http.post_json(token_url(self.cfg), None, data=form)  # no JSON body: httpx sends the form
        except ApiError as exc:
            why = exc.short() if exc.status is None or exc.reason == "the reply was not JSON" else _token_error(exc)
            raise ApiError(f"{name}: no access token ({why})", exc.status, f"no access token: {why}") from None
        finally:
            http.close()
        token = data.get(TOKEN_FIELD) if isinstance(data, dict) else None
        keys = sorted(str(k) for k in data)[:12] if isinstance(data, dict) else []
        if not isinstance(token, str) or not token:
            why = f"the reply has no {TOKEN_FIELD}; its names: {', '.join(keys) or 'none'}"
            raise ApiError(f"{name}: no access token ({why})", None, f"no access token: {why}")
        lasts, said = _lifetime(data, token)
        early = min(TOKEN_EARLY_S, lasts / 2) if lasts else 0
        return {"token": token, "until": time.monotonic() + lasts - early if lasts else None, "lasts": lasts,
                "said": said, "keys": keys, "took": time.monotonic() - started}

    def token(self, refused: str = "", fresh: bool = False) -> dict:
        """The token held, or a new one when none is held, the one held is about to end, it is the one
        the service just refused, or `fresh` (verify asks so)."""
        with _tokens_lock:
            held = _tokens.get(self._token_key())
            if held and not fresh and held["token"] != refused and (
                    held["until"] is None or time.monotonic() < held["until"]):
                return held
            _tokens.pop(self._token_key(), None)
            held = _tokens[self._token_key()] = self._ask_token()
            return held

    def _send(self, call):
        """A call with the service's login. With a token: a refusal gets a new token and one more try."""
        if not token_url(self.cfg):
            return call(self.headers)
        token = self.token()["token"]
        try:
            return call(self._auth(token))
        except ApiError as exc:
            if exc.status not in TOKEN_REFUSED:
                raise
        return call(self._auth(self.token(refused=token)["token"]))

    def models(self) -> list[str]:
        """The model names the service lists."""
        data = self._send(lambda headers: self.http.get_json(
            self.cfg.models_path, answered=NO_LIST, params=self.cfg.query, headers=headers))
        items = data if isinstance(data, list) else next(  # any other reply: no list (it raised)
            (data[k] for k in ("data", "models") if isinstance(data.get(k), list)), []) if isinstance(data, dict) else []
        names = [i if isinstance(i, str) else (i.get("id") or i.get("name")) for i in items
                 if isinstance(i, (str, dict))]
        return sorted(str(n) for n in names if n)

    def chat_raw(self, messages: list[dict], tools: list[dict] | None = None):
        """The service's whole reply, as sent."""
        body: dict = {"model": self.cfg.model, "messages": messages}
        if tools:
            body["tools"] = tools
        return self._send(lambda headers: self.http.post_json(
            self.cfg.chat_path, body, params=self.cfg.query, headers=headers))

    def chat(self, messages: list[dict], tools: list[dict] | None = None) -> dict:
        """The AI's reply message ({"content": ..., "tool_calls": [...]})."""
        return reply_message(self.chat_raw(messages, tools)) or {}


def _token_error(exc: ApiError) -> str:
    """Why the token address refused, in its own words: OAuth's `error` and `error_description` when
    the reply has them (they name the fault, never the secret), else the HTTP status."""
    text = str(exc)
    body = text[text.find("{"):] if "{" in text else ""
    found = []
    for name in ("error", "error_description"):
        at = body.find(f'"{name}"')
        if at >= 0:
            rest = body[at + len(name) + 2:].lstrip(" :")
            if rest.startswith('"'):
                found.append(rest[1:].split('"', 1)[0].strip()[:120])
    said = ": ".join(f for f in found if f)
    return f"HTTP {exc.status}" + (f", {said}" if said else "")


def reply_message(data) -> dict | None:
    """The reply message in a chat answer (None when the layout is not the OpenAI one)."""
    try:
        message = data["choices"][0]["message"]
    except (KeyError, IndexError, TypeError):
        return None
    return message if isinstance(message, dict) else None


def tool_call(message: dict) -> tuple[str, dict, str] | None:
    """The first tool the AI asked for: its name, its settings and the call's id."""
    calls = message.get("tool_calls") or []
    if not calls or not isinstance(calls[0], dict):
        return None
    fn = calls[0].get("function") or {}
    args = fn.get("arguments")
    if isinstance(args, str):
        try:
            args = json.loads(args or "{}")
        except ValueError:
            args = {"(not JSON)": args[:80]}
    return str(fn.get("name") or ""), args if isinstance(args, dict) else {}, str(calls[0].get("id") or "")
