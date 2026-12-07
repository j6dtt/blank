"""A made-up token gate for the dev app: an AI service that gives no fixed key but an access token.

Dev only, never bundled, and nothing in src/ knows about it. It stands in front of the AI service dev
already has (the one in config.yaml named by GATE_SERVICE) and behaves as GPT-5.4 does on the live
host since Dec 2026, by that service's own example:

  POST /oauth2/token   a form: grant_type=client_credentials, scope, client_id, client_secret
                       -> {"access_token": ..., "token_type": "bearer", "expires_in": N}
  ANY  /v1/...         needs "Authorization: Bearer <a token it gave that has not ended>", else 401;
                       passed on to the real service with that service's own key

Tokens last GATE_LIFE_S seconds (120: short, so a chat on dev runs into an ended token within minutes).
GATE_SAYS=no leaves "expires_in" out of the reply, as a service that does not say how long.
The client id and secret are the app's own .env lines (GATE_KEY_ENV and that name + "_ID").
The log says each thing in plain words and never a token, the secret or the real key.
"""

from __future__ import annotations

import logging
import os
import secrets
import threading
import time
from urllib.parse import parse_qs

import httpx
import yaml
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response

LIFE_S = int(os.environ.get("GATE_LIFE_S", "120"))
SAYS = os.environ.get("GATE_SAYS", "yes").lower() != "no"
SCOPE = os.environ.get("GATE_SCOPE", "sample.models.use")
KEY_ENV = os.environ.get("GATE_KEY_ENV", "AI_KEY_GATE")
SERVICE = os.environ.get("GATE_SERVICE", "Nemotron")
CONFIG = os.environ.get("GATE_CONFIG", "/repo/config.yaml")

log = logging.getLogger("sample-token")
api = FastAPI()
given: dict[str, tuple[int, float]] = {}  # token -> (its number, when it ends)
lock = threading.Lock()


def upstream() -> tuple[str, str]:
    """The real service's address and key: read at each call, so a change to config.yaml needs no restart."""
    with open(CONFIG, encoding="utf-8") as f:
        services = ((yaml.safe_load(f) or {}).get("ai") or {}).get("services") or []
    real = next((s for s in services if str(s.get("name")) == SERVICE), None)
    if not real:
        raise RuntimeError(f"config.yaml has no AI service named {SERVICE}")
    return str(real["base_url"]).rstrip("/"), os.environ.get(str(real.get("key_env") or ""), "")


def refuse(why: str, status: int = 401, error: str = "invalid_token"):
    return JSONResponse({"error": error, "error_description": why}, status_code=status)


@api.get("/health")
def health():
    return {"ok": True}


@api.post("/oauth2/token")
async def token(request: Request):
    form = ({k: v[0] for k, v in parse_qs((await request.body()).decode("utf-8", "replace")).items()}
            if "x-www-form-urlencoded" in request.headers.get("content-type", "") else {})
    if form.get("grant_type") != "client_credentials":
        log.info("Refused a token: no form with grant_type=client_credentials")
        return refuse("grant_type must be client_credentials, sent as a form", 400, "unsupported_grant_type")
    if form.get("scope") != SCOPE:
        log.info("Refused a token: the scope is not the one this gate gives")
        return refuse("the scope is not the one this service gives", 400, "invalid_scope")
    want_id, want_secret = os.environ.get(f"{KEY_ENV}_ID", ""), os.environ.get(KEY_ENV, "")
    if not want_id or not want_secret or form.get("client_id") != want_id or form.get("client_secret") != want_secret:
        log.info("Refused a token: wrong client id or secret")
        return refuse("Client authentication failed", 401, "invalid_client")
    value = secrets.token_urlsafe(48)
    with lock:
        now = time.time()
        for old in [t for t, (_, ends) in given.items() if ends < now - 3600]:
            del given[old]
        number = max([n for n, _ in given.values()], default=0) + 1
        given[value] = (number, now + LIFE_S)
    log.info("Gave token #%d (it lasts %d s%s)", number, LIFE_S, "" if SAYS else "; the reply does not say so")
    return {"access_token": value, "token_type": "bearer", **({"expires_in": LIFE_S} if SAYS else {})}


@api.api_route("/v1/{path:path}", methods=["GET", "POST"])
async def passed_on(path: str, request: Request):
    sent = request.headers.get("authorization", "").removeprefix("Bearer ").strip()
    with lock:
        number, ends = given.get(sent, (0, 0.0))
    if not number:
        log.info("Refused /v1/%s: no token of this gate with it", path)
        return refuse("no valid token")
    if time.time() >= ends:
        log.info("Refused /v1/%s: token #%d ended %d s ago", path, number, time.time() - ends)
        return refuse("the token has expired")
    base, key = upstream()
    async with httpx.AsyncClient(timeout=120) as client:
        reply = await client.request(request.method, f"{base}/{path}", params=dict(request.query_params),
                                     content=await request.body(),
                                     headers={"Authorization": f"Bearer {key}", "Accept": "application/json",
                                              "Content-Type": request.headers.get("content-type", "application/json")})
    log.info("Passed /v1/%s on with token #%d: the real service answered %d", path, number, reply.status_code)
    return Response(reply.content, status_code=reply.status_code,
                    media_type=reply.headers.get("content-type", "application/json"))


if __name__ == "__main__":
    import uvicorn

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", datefmt="%H:%M:%S")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # its own line per call names the real address
    log.info("Token gate in front of the AI service named %s: tokens last %d s", SERVICE, LIFE_S)
    uvicorn.run(api, host="0.0.0.0", port=8001, log_level="warning")
