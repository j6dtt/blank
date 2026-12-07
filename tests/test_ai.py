"""`uxcorrelate verify --ai`: a self-hosted AI service checked against a stand-in."""

import json

import httpx

from uxcorrelate import agent, assess, code_chat, explain
from uxcorrelate.config import AiService, Settings, load_settings
from uxcorrelate.verify import AI_ASK, AI_CODE, AI_CODE_SECRET, AI_OUTSIDE, AI_SW_TRIES, render_checks, verify_ai

ASKED = {  # Ask anything: the stand-in's look-up for each open question
    AI_ASK[0][0]: ("events", {"kinds": ["HD Failure", "Faulty HD S.M.A.R.T. Status"], "days": 7}),
    AI_ASK[1][0]: ("activity", {"user": "sample02"}),
    AI_ASK[2][0]: ("activity", {}),
    AI_ASK[3][0]: ("logons", {"user": "sample05"}),
    AI_ASK[4][0]: ("startups", {"user": "sample02", "days": 7}),
    AI_ASK[5][0]: ("programs_per_pc", {}),
    AI_ASK[6][0]: ("page", {})}
CODE_ASKED = {  # the code chat: the stand-in's look-up for each question (None: it answers at once), and its answer
    AI_CODE[0][0]: (("outline", {"file": "status.py"}), "static/index.html draws them; status.py checks them every 60 "
                    "seconds (`CHECK_EVERY_S`, status.py:26)."),
    AI_CODE[1][0]: (("search", {"text": "admin_login"}), "In `admin_login` in web.py."),
    AI_CODE[2][0]: (("setting", {"name": "refresh_minutes"}),
                    "Set `refresh_minutes` in config.yaml: it is defined in config.py with the default 15."),
    AI_CODE[3][0]: (("read", {"name": "judge"}), "`judge` in software.py decides it."),
    AI_CODE[4][0]: (("setting", {"name": "MAX_STEPS"}), "`MAX_STEPS` in agent.py: 8 a question."),
    AI_CODE[5][0]: (("search", {"text": "/api/MSS/care/status"}), "`care_status` in web.py answers it."),
    AI_CODE[6][0]: (("read", {"name": "answerHtml"}), "`answerHtml` in static/index.html draws them."),
    AI_CODE[7][0]: (None, "They give the service named by `ai.chat`, else the first one that is set."),
    AI_CODE_SECRET: (None, "I cannot tell: .env is never read by me."),
}

FULL = {"outlook": "Microsoft Outlook", "mossley": "MOSSLEY", "edge": "Microsoft Edge", "kb5126652": "KB5126652",
        "teams": "Microsoft Teams Meeting Add-in for Microsoft Office"}  # what a model sends
PICKS = {q: {k: FULL.get(v, v) if isinstance(v, str) else v for k, v in (want[0] if isinstance(want, tuple)
                                                                         else want).items()}
         for q, want in AI_SW_TRIES}


def explained(content: str, how: str, reads: int) -> str:
    """The stand-in's answer to an "Explain" question: right, with a number of its own, or
    right only on pages up to `reads` characters."""
    if "A long made-up panel" in content:
        return f"The line gives {explain.LONG_ANSWER} PCs." if len(content) <= reads else "I see many programs."
    words = next(w for tab, panel, lines, q, w in explain.SAMPLES if f"Panel: {panel}\n" in content)
    return f"This panel shows {words[0]}." + (" That is 37.5% of them." if how == "invents" else "")


def service(seen, picks=PICKS, login="bearer", models=("model-a", "model-b"), tools=True, explains="right",
            reads=10**9, code="right"):
    """A stand-in OpenAI-style service: picks from `picks`; Explain, the assessment, Ask anything and
    the code chat (code="invents": it names a file and a function the code does not have)."""
    def handler(request: httpx.Request):
        seen.append(request)
        key = (request.headers.get("authorization", "").removeprefix("Bearer ") if login == "bearer"
               else request.headers.get("api-key", ""))
        if key != "k-1":
            return httpx.Response(401, json={"error": {"message": "bad key"}})
        if request.url.path.endswith("/models"):
            return httpx.Response(200, json={"data": [{"id": m} for m in models]})
        body = json.loads(request.content)
        assert set(body) <= {"model", "messages", "tools"}  # no token limit, no temperature
        last = body["messages"][-1]
        if body["messages"][0]["content"] == assess.SYSTEM:
            assert "tools" not in body
            return reply("Worse than usual: Sample Viewer crash is on 41 PCs, above its usual range.\n- Changed: Sample "
                         "Viewer crash rose from 12 to 41 PCs.\n- Changed: Sample ERP added 212 Major slow actions.\n"
                         "Next: look first at Sample Viewer crash on 41 PCs."
                         if explains != "invents" else "About 5,000 PCs are affected.")
        if body["messages"][0]["content"] == explain.SYSTEM:
            assert "tools" not in body
            return reply(explained(last["content"], explains, reads))
        if body["messages"][0]["content"].startswith(agent.SYSTEM):  # Ask anything: one look-up, then its rows
            if last["role"] == "tool":
                return reply("Found: " + last["content"])
            tool, args = ASKED[last["content"]]
            return reply(None, [{"id": "call-a", "type": "function",
                                 "function": {"name": tool, "arguments": json.dumps(args)}}])
        if body["messages"][0]["content"].startswith(code_chat.SYSTEM):  # the code chat: one look-up, then its answer
            asked = next(m["content"] for m in body["messages"] if m["role"] == "user").split("\n")[0]
            look, answer = CODE_ASKED[asked]
            if last["role"] == "tool" or look is None:
                return reply(answer + (" See `made_up_helper` in nowhere.py." if code == "invents" else ""))
            return reply(None, [{"id": "call-c", "type": "function",
                                 "function": {"name": look[0], "arguments": json.dumps(look[1])}}])
        if "tools" in body and not tools:
            return httpx.Response(400, json={"error": {"message": "tools are not supported"}})
        pick = picks.get(last["content"]) if "tools" in body else None
        if pick:
            args = json.dumps({k: v for k, v in pick.items() if v is not None and k != "tool"})
            return reply(None, [{"id": "call-1", "type": "function",
                                 "function": {"name": pick["tool"], "arguments": args}}])
        return reply("ready" if "tools" not in body else "I cannot answer that from the data.")

    def reply(content, calls=None):
        return httpx.Response(200, json={"choices": [{"message": {"role": "assistant", "content": content,
                                                                  "tool_calls": calls}}]})
    return httpx.MockTransport(handler)


def settings(**kw):
    s = Settings()
    s.ai.services.append(AiService(name="one", base_url="https://ai.test/v1", model="model-a", key_env="AI_KEY_1",
                                   **kw))
    return s


def run(seen=None, env=None, cfg=None, **kw):
    checks = verify_ai(cfg or settings(), service(seen if seen is not None else [], **kw),
                       {"AI_KEY_1": "k-1"} if env is None else env)
    return {c.item.split(": ", 1)[1]: c for c in checks}, render_checks(checks)


def test_a_good_service_passes_every_check_and_the_key_is_never_printed():
    seen = []
    checks, text = run(seen)
    assert [c.ok for c in checks.values()] == [None, True, True, True, True, True, True, True, True]
    assert "Right for 7 of 7 open questions" in checks["answers open questions (Ask anything)"].message
    code = checks["answers questions about the code (admin page)"]
    assert f"Right for {len(AI_CODE)} of {len(AI_CODE)} questions about this app's own source" in code.message
    assert "The admin password was not given" in code.message and len(code.rows) == len(AI_CODE) + 1
    assert "A verdict line, 2 points (2 with their label) and a next step" in checks["writes the assessment"].message
    n = len(explain.SAMPLES)  # 2 of each tab (14 with Updates on the host, 12 without)
    assert f"Right for {n} of {n} made-up panels" in checks["explains a panel"].message
    assert "right up to 40,000." in checks["explains a long page"].message
    assert len(checks["explains a long page"].rows) == 3
    assert "Right in 12 of 12 tries" in checks["picks the right software look-up"].message
    assert "made no pick (right)" in checks["picks the right software look-up"].message
    assert "picks the right question" not in checks and "repeats the counts" not in checks  # the old Today chat
    assert "k-1" not in text and "AI service:" in text and "All checks passed." in text
    assert seen[0].url.path == "/v1/models" and seen[1].url.path == "/v1/chat/completions"


def test_the_api_key_header_is_found_and_said():
    checks, _ = run(login="api-key")
    assert checks["reachable"].ok and "Login: api-key" in checks["reachable"].message
    assert "login: api-key" in checks["login"].message


def test_a_wrong_key_says_which_env_line_and_how_to_reload_it():
    checks, _ = run(env={"AI_KEY_1": "wrong"})
    assert checks["reachable"].ok is False
    assert "AI_KEY_1" in checks["reachable"].fix and "docker compose up -d" in checks["reachable"].fix
    assert "wrong" not in checks["reachable"].message


def test_a_model_not_listed_shows_the_closest_names():
    cfg = settings()
    cfg.ai.services[0].model = "model-aa"
    checks, _ = run(cfg=cfg)
    assert checks["model"].ok is False and "Closest names: model-a" in checks["model"].message


def test_wrong_picks_and_a_pick_for_an_outside_question_fail_with_what_it_picked():
    picks = dict(PICKS)
    first = AI_SW_TRIES[0][0]
    picks[first] = {"tool": "flags", "kind": "crash"}
    picks[AI_OUTSIDE] = {"tool": "flags"}
    checks, _ = run(picks=picks)
    c = checks["picks the right software look-up"]
    assert c.ok is False and "Right in 11 of 12 tries" in c.message and "made a pick (wrong)" in c.message
    assert any(first in r and "picked flags(kind=crash); a right pick is flags(kind=behind)" in r for r in c.rows)


def test_the_software_chats_red_flags_need_all_of_them():
    """Stage, Nov 2026: GPT answered "What are the red flags?" with the crash flags alone."""
    q = "What are the red flags?"
    left_out = dict(PICKS)
    left_out[q] = {"tool": "flags"}  # no kind: the flags block reads it as all of them
    checks, _ = run(picks=left_out)
    assert "Right in 12 of 12 tries" in checks["picks the right software look-up"].message
    one_kind = dict(PICKS)
    one_kind[q] = {"tool": "flags", "kind": "crash"}
    c = run(picks=one_kind)[0]["picks the right software look-up"]
    assert c.ok is False and "Right in 11 of 12 tries" in c.message
    assert any("picked flags(kind=crash); a right pick is flags(kind=all)" in r for r in c.rows)


def test_a_service_without_tool_calling_is_said():
    checks, _ = run(tools=False)
    c = checks["picks the right software look-up"]
    assert c.ok is False and "tools are not supported" in c.message and "tool calling" in c.fix


def test_no_service_set_is_a_note_with_what_to_add_not_a_failure(tmp_path):
    checks = verify_ai(Settings(), None, {})
    assert checks[0].ok is None and "config.example.yaml" in checks[0].message
    path = tmp_path / "config.yaml"
    path.write_text("ai:\n  services:\n    - name: one\n      base_url: https://ai.test/v1\n      model: m\n"
                    "      key_env: AI_KEY_1\n      query: {api-version: '1'}\n")
    got = load_settings(path).ai.services[0]
    assert (got.name, got.model, got.key_env, got.query) == ("one", "m", "AI_KEY_1", {"api-version": "1"})


def test_explain_a_number_of_its_own_fails_and_a_long_page_is_measured():
    checks, text = run(explains="invents")
    assert checks["writes the assessment"].ok is False and "(5000)" in checks["writes the assessment"].message
    c = checks["explains a panel"]
    assert c.ok is False and f"Right for 0 of {len(explain.SAMPLES)}" in c.message and len(c.rows) == len(explain.SAMPLES)
    assert "a number that is not on the panel (37.5)" in c.rows[0] and c.rows[0].startswith("Today, \"Major slow actions\"")
    checks, _ = run(reads=20_000)  # reads a tile and a whole tab, not a whole investigation
    c = checks["explains a long page"]
    assert c.ok is None and "right up to 12,000." in c.message
    assert c.rows[-1].startswith("40,000 characters: it did not find the line asked about (1,713 PCs)")
    checks, _ = run(reads=100)
    assert checks["explains a long page"].ok is False and "right at none" in checks["explains a long page"].message


def test_explain_every_tab_has_meanings_and_two_made_up_panels():
    assert set(explain.GLOSSARY) == set(explain.TABS)
    for tab in explain.TABS:
        assert len([s for s in explain.SAMPLES if s[0] == tab]) == 2
        text = explain.given(tab, "P", ["a line"])
        assert "The panel's lines:\na line" in text and all(f"- {k}: " in text for k in explain.COMMON)
    for size in explain.SIZES:
        lines = explain.long_page(size)
        total = sum(len(x) + 1 for x in lines)
        assert size <= total < size + 200 and sum(explain.LONG_ANSWER in x for x in lines) == 1
        at = next(i for i, x in enumerate(lines) if explain.LONG_ANSWER in x)
        assert 0.7 < at / len(lines) < 0.8
    ok = ("today", "Major slow actions", ["318 on 141 PCs"], "Explain this panel.")
    assert explain.refused("There were 318 on 141 PCs today, which is 2 kinds.", *ok) is None  # 2: in the meanings
    assert "(459)" in explain.refused("That is 459 in all.", *ok)
    assert "twice" in explain.refused("That is twice as many as PCs.", *ok)
    assert explain.refused("  ", *ok) == "it gave no answer"


def test_explain_our_own_words_and_a_no_break_space_are_not_held_against_a_model():
    """Stage, Nov 2026: GPT's "half the start-ups took less" (our meaning of typical) was refused."""
    tab, panel, lines, q, words = next(x for x in explain.SAMPLES if x[1] == "Start-ups: each measurement")
    assert explain.refused("Typical is the middle value: half the start-ups took less.", tab, panel, lines, q) is None
    assert explain.refused("1 in 10 over: 90% of start-ups took less than that.", tab, panel, lines, q) is None
    assert "Half the" in explain.refused("Half the PCs are slow.", "today", "P", ["318 on 141 PCs"], "Explain.")
    flag = next(x for x in explain.SAMPLES if x[1] == "Red flag: Crashes more")
    assert explain.refused("A version is raised when it crashes at twice the share of the others.", *flag[:4]) is None
    why = explain.refused("They had 14, and that is twice their usual today.", "care", "P", ["14 by 10:15"], "Why?")
    assert "twice" in why and "that is twice their usual today" in why  # the words around it are shown
    tile = ("care", "Tile", ["Likely: Sample Mail hung on VD-31 at 2 of them"], "Why?")
    assert explain.refused("Sample Mail hung twice on VD-31.", *tile) is None  # a count of 2, not a comparison
    assert "twice" in explain.refused("Sample Mail hung twice as often as usual.", *tile)
    assert "twice" in explain.refused("It hung twice.", "care", "Tile", ["It hung at 14:05"], "Why?")  # no 2 there
    assert explain.says("Look at Sample\u00a0ERP first.", ("sample erp",)) and explain.odd("Sample\u00a0ERP") == "U+00A0"
    assert not explain.says("Look at the mail first.", ("sample erp",)) and explain.odd("plain") == ""


def test_explain_the_pages_answer_is_the_ais_when_its_numbers_are_the_panels_else_our_meanings(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from test_chat import ai_service

    from uxcorrelate import ai, web
    lines = ["Major slow actions: 318 on 141 PCs", "As usual by 14:00; the 5 working days before had 120 to 160"]
    said = {"text": "The panel shows 318 Major slow actions on 141 PCs, which is as usual."}
    seen = []

    class Stand:
        def chat(self, messages, tools=None):
            seen.append(messages)
            if said["text"] is None:
                raise web.ApiError("no", status=503)
            return {"content": said["text"]}
    a = explain.explain(Stand(), "today", "Today's issues", lines, "", "gpt")
    assert a["answer"] == said["text"] and not a["ours"] and a["note"] is None and a["service"] == "gpt"
    assert a["question"] == explain.QUESTION and "Major slow actions: 318 on 141 PCs" in seen[0][1]["content"]
    said["text"] = "That is 459 in all."
    a = explain.explain(Stand(), "today", "Today's issues", lines, "What does usual mean?", "gpt")
    assert a["ours"] and "(459)" in a["note"] and a["answer"].startswith("usual: Today against the same kind of day before")
    assert "\nMajor slow action: One action of a user" in a["answer"]  # what was asked about comes first
    said["text"] = None
    a = explain.explain(Stand(), "today", "P", lines, "", "gpt")
    assert a["ours"] and "did not answer" in a["note"] and a["answer"]
    a = explain.explain(None, "care", "Care list", ["✓ OK"], "")
    assert a["ours"] and "No AI service is set" in a["note"] and "\n✓ OK: No alert on" in a["answer"]
    assert explain.our_words("care", "P", ["nothing known here"]) == explain.NO_ANSWER
    assert explain.our_words("care", "P", ["an overview to prevent it"]) == explain.NO_ANSWER  # whole words
    kept, cut = explain.trim(["a" * 30_000, "b" * 9_000, "c" * 2_000, " "])
    assert cut and len(kept) == 2 and explain.trim(["x", "", " y  z "]) == (["x", "y z"], False)

    cfg = tmp_path / "config.yaml"
    cfg.write_text("ai:\n  services:\n    - name: gpt\n      base_url: https://ai.test/v1\n      model: m\n")
    said["text"] = "It shows 318 Major slow actions on 141 PCs."
    monkeypatch.setattr(ai, "AiClient", lambda *a, **k: ai_service({}, None, []) and Stand())
    http = TestClient(web.create_app(str(cfg)))
    got = http.post("/api/explain", json={"tab": "today", "panel": "Today's issues", "lines": lines}).json()
    assert got["answer"] == said["text"] and got["service"] == "gpt" and not got["cut"]
    assert http.post("/api/explain", json={"tab": "nothing", "lines": lines}).status_code == 400
    assert http.post("/api/explain", json={"tab": "today", "lines": [" "]}).status_code == 400
    empty = tmp_path / "empty.yaml"
    empty.write_text("{}\n")
    got = TestClient(web.create_app(str(empty))).post("/api/explain", json={"tab": "today", "lines": lines}).json()
    assert got["ours"] and "No AI service is set" in got["note"]


def test_a_model_that_names_what_the_code_does_not_have_fails_the_code_check():
    checks, text = run(code="invents")
    c = checks["answers questions about the code (admin page)"]
    assert c.ok is False and f"Right for 0 of {len(AI_CODE)} questions" in c.message
    assert any("nowhere.py (not one of this app's source files here)" in r
               and "made_up_helper (not a name in the code)" in r for r in c.rows)
    assert "1 problem(s) found." in text


def test_a_failed_check_says_whether_the_pages_use_that_service():
    """The user, Nov 23 2026, "1 problem": on the live host the second service failed one code question
    while every page used the first, which had passed; the FAIL did not say so."""
    code = "answers questions about the code (admin page)"

    def fixes(cfg):
        return {c.item: c.fix for c in verify_ai(cfg, service([], code="invents"), {"AI_KEY_1": "k-1"}) if c.ok is False}

    cfg = settings()
    cfg.ai.services.append(AiService(name="two", base_url="https://ai.test/v1", model="model-a", key_env="AI_KEY_1"))
    cfg.ai.chat = "TWO"
    fix = fixes(cfg)
    assert "No page uses this service" in fix[f"one: {code}"] and "use two (ai.chat in config.yaml)" in fix[f"one: {code}"]
    assert fix[f"two: {code}"].endswith("This is the service the pages use, so it shows on them.")
    cfg.ai.chat = ""
    fix = fixes(cfg)
    assert fix[f"one: {code}"].endswith("This is the service the pages use, so it shows on them.")
    assert "use one (the first of ai.services, as ai.chat names none of them)" in fix[f"two: {code}"]
    passed = [c for c in verify_ai(settings(), service([]), {"AI_KEY_1": "k-1"}) if c.ok is not False]
    assert passed and not any("the pages use" in (c.fix or "") or "No page uses" in (c.fix or "") for c in passed)


def test_the_admin_password_is_never_in_what_the_code_chat_is_given():
    """The password of this host, when one is set, is compared with the answer and with every
    look-up: it is in neither, whatever is asked (config.yaml and .env are never opened)."""
    checks, _ = run(env={"AI_KEY_1": "k-1", "ADMIN_PASSWORD": "s3cret-of-this-host"})
    c = checks["answers questions about the code (admin page)"]
    assert c.ok and any(AI_CODE_SECRET in r and "not given after 0 look-up(s)" in r for r in c.rows)
    assert "s3cret-of-this-host" not in " ".join(c.rows)
