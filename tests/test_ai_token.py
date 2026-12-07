"""An AI service that gives no fixed key but an access token (OAuth2 client credentials): the token is
asked for with a client id and secret, held, and asked for again when it ends or is refused."""

import base64
import json
import threading
import time
from urllib.parse import parse_qs

import httpx
import pytest

from uxcorrelate import ai, status
from uxcorrelate.ai import TOKEN_EARLY_S, AiClient
from uxcorrelate.config import AiService, Settings, load_settings
from uxcorrelate.http import ApiError
from uxcorrelate.verify import render_checks, verify_ai

TOKEN_URL = "https://login.test/gate/api/oauth2/token"
SECRET, CLIENT = "s3cret-value-never-shown", "client-7"
ENV = {"AI_KEY_1": SECRET, "AI_KEY_1_ID": CLIENT}
HELLO = [{"role": "user", "content": "hello"}]


@pytest.fixture(autouse=True)
def no_token_held():
    ai.forget_tokens()
    yield
    ai.forget_tokens()


def cfg(**kw):
    return AiService(**{"name": "one", "base_url": "https://ai.test/v1", "model": "model-a", "key_env": "AI_KEY_1",
                        "token_url": TOKEN_URL, "token_scope": "api:use-models", **kw})


class Gate:
    """A stand-in token address and chat service: every token it gave, and which ones it still takes."""

    def __init__(self, says=3600, refuse=None, token_status=200, token_body=None, takes="bearer", models=404):
        self.says, self.refuse, self.token_status, self.token_body = says, refuse or set(), token_status, token_body
        self.takes, self.models = takes, models
        self.asked: list[dict] = []   # the forms sent to the token address
        self.chats: list[str] = []    # the token each chat call came with
        self.given: list[str] = []
        self.lock = threading.Lock()

    def __call__(self, request: httpx.Request):
        if str(request.url) == TOKEN_URL:
            assert request.method == "POST"
            assert request.headers["content-type"] == "application/x-www-form-urlencoded"
            form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
            with self.lock:
                self.asked.append(form)
                if self.token_status != 200:
                    return httpx.Response(self.token_status, json=self.token_body or {
                        "error": "invalid_client", "error_description": "Client authentication failed"})
                if form.get("client_id") != CLIENT or form.get("client_secret") != SECRET:
                    return httpx.Response(401, json={"error": "invalid_client"})
                token = f"tok-{len(self.given) + 1}"
                self.given.append(token)
            body = {"access_token": token, "token_type": "bearer"} if self.token_body is None else self.token_body
            if self.says is not None and self.token_body is None:
                body["expires_in"] = self.says
            return httpx.Response(200, json=body)
        sent = (request.headers.get("authorization", "").removeprefix("Bearer ") if self.takes == "bearer"
                else request.headers.get("api-key", ""))
        if request.url.path.endswith("/models"):
            if sent not in self.given or sent in self.refuse:
                return httpx.Response(401, json={"error": {"message": "token not valid"}})
            return httpx.Response(self.models) if self.models != 200 else httpx.Response(200, json={"data": [{"id": "model-a"}]})
        with self.lock:
            self.chats.append(sent)
        if sent not in self.given or sent in self.refuse:
            return httpx.Response(401, json={"error": {"message": "token not valid"}})
        return httpx.Response(200, json={"choices": [{"message": {"role": "assistant", "content": "ready"}}]})


def client(gate, **kw):
    return AiClient(cfg(**kw), SECRET, transport=httpx.MockTransport(gate), env=ENV)


def test_the_token_is_asked_for_as_the_service_says_and_sent_where_the_key_went():
    gate = Gate()
    c = client(gate)
    assert c.chat(HELLO)["content"] == "ready"
    assert gate.asked == [{"grant_type": "client_credentials", "scope": "api:use-models", "client_id": CLIENT,
                           "client_secret": SECRET}]
    assert gate.chats == ["tok-1"]


def test_one_token_serves_every_call_and_every_client_of_the_process():
    gate = Gate()
    for _ in range(3):
        client(gate).chat(HELLO)  # a new client at each question, as web.py makes them
    assert len(gate.asked) == 1 and gate.chats == ["tok-1"] * 3


def test_no_scope_is_sent_when_none_is_set_and_the_id_line_can_be_named():
    gate = Gate()
    c = AiClient(cfg(token_scope="", token_id_env="MY_ID"), SECRET, transport=httpx.MockTransport(gate),
                 env={"MY_ID": CLIENT})
    c.chat(HELLO)
    assert "scope" not in gate.asked[0] and gate.asked[0]["client_id"] == CLIENT


def test_a_new_token_is_asked_for_a_minute_before_the_one_held_ends(monkeypatch):
    gate, now = Gate(says=600), [1000.0]
    monkeypatch.setattr(ai.time, "monotonic", lambda: now[0])
    client(gate).chat(HELLO)
    now[0] += 600 - TOKEN_EARLY_S - 1
    client(gate).chat(HELLO)
    assert len(gate.asked) == 1  # still good
    now[0] += 2
    client(gate).chat(HELLO)
    assert len(gate.asked) == 2 and gate.chats == ["tok-1", "tok-1", "tok-2"]


def test_a_token_that_lasts_under_two_minutes_is_renewed_at_half_its_life(monkeypatch):
    gate, now = Gate(says=60), [50.0]
    monkeypatch.setattr(ai.time, "monotonic", lambda: now[0])
    client(gate).chat(HELLO)
    now[0] += 29
    client(gate).chat(HELLO)
    now[0] += 2
    client(gate).chat(HELLO)
    assert gate.chats == ["tok-1", "tok-1", "tok-2"]


def test_with_no_life_said_the_token_is_kept_until_refused_then_a_new_one_and_the_call_once_more():
    gate = Gate(says=None)
    c = client(gate)
    held = c.token()
    assert held["lasts"] is None and held["until"] is None
    c.chat(HELLO)
    gate.refuse.add("tok-1")  # it ended, and nothing had said when
    assert client(gate).chat(HELLO)["content"] == "ready"
    assert gate.chats == ["tok-1", "tok-1", "tok-2"] and len(gate.asked) == 2
    client(gate).chat(HELLO)
    assert len(gate.asked) == 2  # the new one is held


def test_refused_with_a_new_token_too_is_the_refusal_and_not_a_loop():
    gate = Gate()
    gate.refuse.update({"tok-1", "tok-2", "tok-3"})
    with pytest.raises(ApiError) as failed:
        client(gate).chat(HELLO)
    assert failed.value.status == 401
    assert len(gate.asked) == 2 and gate.chats == ["tok-1", "tok-2"]


def test_a_token_written_as_a_jwt_says_its_own_end():
    def part(d):
        return base64.urlsafe_b64encode(json.dumps(d).encode()).decode().rstrip("=")
    jwt = f"{part({'alg': 'none'})}.{part({'exp': time.time() + 900})}.sig"
    gate = Gate(token_body={"access_token": jwt})
    gate.given.append(jwt)
    held = client(gate).token()
    assert held["said"] == "the token itself" and 890 < held["lasts"] <= 900
    assert client(gate).token()["lasts"] == held["lasts"]  # held, not asked again


def test_two_questions_at_once_ask_for_one_token():
    gate = Gate()
    threads = [threading.Thread(target=lambda: client(gate).chat(HELLO)) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(gate.asked) == 1 and len(gate.chats) == 8


def test_a_refusal_at_the_token_address_is_said_in_its_words_without_the_secret_or_the_address():
    gate = Gate(token_status=401)
    with pytest.raises(ApiError) as failed:
        client(gate).chat(HELLO)
    exc = failed.value
    assert exc.status == 401
    assert exc.short() == "no access token: HTTP 401, invalid_client: Client authentication failed"
    assert SECRET not in str(exc) and "login.test" not in str(exc) and exc.__cause__ is None
    assert gate.chats == []  # the chat address was never asked


def test_a_reply_with_no_token_names_what_it_has_and_never_a_value():
    gate = Gate(token_body={"token": "abc-value", "expires": 60})
    with pytest.raises(ApiError) as failed:
        client(gate).chat(HELLO)
    assert failed.value.short() == "no access token: the reply has no access_token; its names: expires, token"
    assert "abc-value" not in str(failed.value)


def test_a_token_address_that_does_not_answer_is_said_so():
    def down(request):
        raise httpx.ConnectError("refused")
    c = AiClient(cfg(), SECRET, transport=httpx.MockTransport(down), env=ENV)
    c.http.retries = 0
    with pytest.raises(ApiError) as failed:
        c.chat(HELLO)
    assert failed.value.status is None and failed.value.short().startswith("no access token: no connection")
    assert "login.test" not in str(failed.value)


def test_a_service_with_a_fixed_key_never_asks_for_a_token():
    seen = []

    def service(request):
        seen.append(request)
        assert request.headers["authorization"] == "Bearer k-1"
        return httpx.Response(200, json={"choices": [{"message": {"role": "assistant", "content": "ready"}}]})
    c = AiClient(AiService(name="one", base_url="https://ai.test/v1", model="m", key_env="AI_KEY_1"), "k-1",
                 transport=httpx.MockTransport(service))
    assert c.chat(HELLO)["content"] == "ready" and len(seen) == 1 and c.headers == {"Authorization": "Bearer k-1"}


# -- the connection light ----------------------------------------------------------------------
def test_the_light_uses_the_token_held_and_is_ok_when_the_service_has_no_model_list():
    gate = Gate()
    for _ in range(3):  # a check every minute
        item = status.check_ai(cfg(), True, ENV, httpx.MockTransport(gate))
    assert item["state"] == status.OK and "no model list" in item["text"]
    assert len(gate.asked) == 1


def test_the_light_says_which_step_refused():
    item = status.check_ai(cfg(), True, ENV, httpx.MockTransport(Gate(token_status=401)))
    assert item["state"] == status.DOWN
    assert item["text"] == ("It answered, but refused the client id and secret (no access token: HTTP 401, "
                               "invalid_client: Client authentication failed).")
    gate = Gate()
    gate.refuse.update({"tok-1", "tok-2"})
    item = status.check_ai(cfg(), True, ENV, httpx.MockTransport(gate))
    assert item["state"] == status.DOWN and item["text"] == "It answered, but refused its own token (token not valid)."
    assert SECRET not in json.dumps(item)


# -- verify --ai -------------------------------------------------------------------------------
def checked(gate, env=ENV, **kw):
    s = Settings()
    s.ai.services.append(cfg(**kw))
    checks = verify_ai(s, httpx.MockTransport(gate), env)
    return {c.item.split(": ", 1)[1]: c for c in checks}, render_checks(checks)


def test_verify_says_a_token_was_given_and_how_long_it_lasts_and_never_shows_it():
    gate = Gate(says=3600)
    checks, text = checked(gate)
    assert checks["key"].message == "AI_KEY_1 (the client secret) and AI_KEY_1_ID (the client id) are set (not shown)."
    assert checks["token"].ok is True
    assert "It lasts about 60 minutes (the reply says so)" in checks["token"].message
    assert checks["reachable"].ok is None and "has no model list" in checks["reachable"].message
    assert checks["plain reply"].ok is True
    assert SECRET not in text and CLIENT not in text and "tok-" not in text and "login.test" not in text


def test_verify_says_when_nothing_tells_how_long_a_token_lasts():
    checks, _ = checked(Gate(says=None))
    assert checks["token"].ok is True and "Nothing says how long it lasts" in checks["token"].message


def test_verify_names_the_env_lines_that_are_missing():
    checks, text = checked(Gate(), env={"AI_KEY_1": SECRET})
    assert checks["key"].ok is False and "AI_KEY_1_ID is not set in .env" in checks["key"].message
    assert "AI_KEY_1_ID=<the client id>" in checks["key"].fix and "token" not in checks
    assert SECRET not in text


def test_verify_says_what_to_check_when_the_token_address_refuses():
    checks, text = checked(Gate(token_status=401))
    assert checks["token"].ok is False
    assert checks["token"].message == "The token address gave none: HTTP 401, invalid_client: Client authentication failed."
    assert "AI_KEY_1 (the client secret)" in checks["token"].fix and "token_scope" in checks["token"].fix
    assert "plain reply" not in checks and SECRET not in text


def test_verify_says_when_the_token_is_given_and_the_service_refuses_it():
    gate = Gate(models=200)
    gate.refuse.update(f"tok-{n}" for n in range(1, 20))
    checks, _ = checked(gate)
    assert checks["token"].ok is True and checks["reachable"].ok is False
    assert "The token was given, and the service refused it" in checks["reachable"].message


def test_verify_finds_a_service_that_takes_its_token_in_an_api_key_header():
    checks, _ = checked(Gate(takes="api-key", models=200))
    assert checks["reachable"].ok and "Login: api-key" in checks["reachable"].message
    assert "login: api-key" in checks["login"].message


# -- config.yaml -------------------------------------------------------------------------------
def test_the_token_settings_are_read_from_config_yaml(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text("ai:\n  services:\n    - name: one\n      base_url: https://ai.test/v1\n      model: m\n"
                    "      key_env: AI_KEY_1\n      token_url: " + TOKEN_URL + "\n      token_scope: api:use-models\n"
                    "    - name: two\n      base_url: https://ai2.test/v1\n      model: n\n")
    one, two = load_settings(path).ai.services
    assert (one.token_url, one.token_scope, ai.token_id_env(one)) == (TOKEN_URL, "api:use-models", "AI_KEY_1_ID")
    assert two.token_url == "" and ai.token_id_env(two) == "AI_API_KEY_ID"
