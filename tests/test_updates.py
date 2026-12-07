"""The UPDATES tab (updates.py): the software changes Aternity logged on the PCs someone names,
since a day, newest first; its job, its call for scripts and its CSV; `verify --updates`. The
user's "build it", Dec 2 2026."""
import re
import threading
import time
import types
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

from uxcorrelate import updates, web
from uxcorrelate.aternity import odata_time
from uxcorrelate.config import Settings
from uxcorrelate.verify import parse_odata_metadata, verify_updates

META = (Path(__file__).parent / "fixtures" / "aternity_metadata_v2.xml").read_text()
SCHEMA = parse_odata_metadata(META)
ZONE = ZoneInfo("America/New_York")
NOW = datetime(2026, 12, 3, 19, 2, tzinfo=timezone.utc)  # Dec 3, 14:02 in New York
SINCE = date(2026, 11, 24)
CFG = Settings().aternity


def row(pc, when, name, change, version=None, before=None, kind="Application"):
    return {"INSTALLED_SW_CHANGE_TIMESTAMP": when if isinstance(when, str) else when.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "DEVICE_NAME": pc, "INSTALLED_SW_NAME": name, "INSTALLED_SW_CHANGE_TYPE": change,
            "INSTALLED_SW_VERSION": version, "INSTALLED_SW_VERSION_BEFORE_CHANGE": before, "INSTALLED_SW_TYPE": kind}


class Log:
    """A made-up Aternity with a change log. What it was asked is kept; a PC's name is matched as
    written (a wrong capital finds nothing, as a filter on a live Aternity may)."""

    def __init__(self, rows=(), refuse_many=False, fail=(), cut=(), hold=None):
        self.rows, self.asked, self.warnings = list(rows), [], []
        self.refuse_many, self.fail, self.cut, self.hold = refuse_many, set(fail), set(cut), hold
        self.http = self

    def request(self, method, path, headers=None):
        return types.SimpleNamespace(text=META)

    def query(self, entity, filter=None, select=None, top=None, **kw):
        pcs = re.findall(r"DEVICE_NAME eq '([^']*)'", filter or "")
        self.asked.append({"pcs": pcs, "select": select, "filter": filter})
        if self.hold:
            self.hold.wait(5)
        if self.refuse_many and len(pcs) > 1:
            raise RuntimeError("Returned data too long")
        if self.fail & set(pcs):
            raise RuntimeError("timed out")
        if self.cut & set(pcs):
            self.warnings.append(f"Aternity {entity}: stopped after 5 pages")
        only = re.search(r"INSTALLED_SW_TYPE eq '([^']*)'", filter or "")
        span = [re.search(rf"INSTALLED_SW_CHANGE_TIMESTAMP {op} (\S+)", filter or "") for op in ("ge", "le")]
        lo, hi = (m.group(1) if m else None for m in span)  # times as text: all written the same way
        return [dict(r) for r in self.rows if (not pcs or r["DEVICE_NAME"] in pcs)
                and (not only or r["INSTALLED_SW_TYPE"] == only.group(1))
                and (lo is None or r["INSTALLED_SW_CHANGE_TIMESTAMP"] >= lo)
                and (hi is None or r["INSTALLED_SW_CHANGE_TIMESTAMP"] <= hi)]


def listed(*pcs):
    """Aternity's device list as the Inventory tab holds it: name -> last heard, virtual or not."""
    known = {name.lower(): {"name": name, "heard": heard, "virtual": virtual} for name, heard, virtual in pcs}
    return lambda name: known.get(name.lower())


def read(log, names, pc_of=None, schema=SCHEMA, since=SINCE, **kw):
    return updates.read(log, CFG, names, since, ZONE, NOW, pc_of=pc_of, listed=pc_of is not None, schema=schema, **kw)


HEARD = datetime(2026, 12, 3, 18, 0, tzinfo=timezone.utc)
DEVICES = listed(("PC-2101", HEARD, False), ("PC-2102", HEARD, False), ("PC-2105", HEARD, False),
                 ("PC-2107", datetime(2026, 11, 19, 15, 0, tzinfo=timezone.utc), False), ("VD-301", HEARD, True))
ROWS = [
    row("PC-2105", "2026-12-02T14:40:00Z", "Sample Meetings", "Installed", "6.6.11"),
    row("PC-2102", "2026-12-01T19:05:00Z", "Sample Zip", "Uninstalled", "24.08"),
    row("PC-2101", "2026-11-27T15:05:00Z", "Sample Chat", "Updated", "25306.804", "25290.205"),
    row("PC-2101", "2026-11-27T07:40:00Z", "KB5550001", "Installed", None, kind="OS Update"),
    row("PC-2101", "2026-11-26T13:29:00Z", "Sample Browser", "Uninstalled", "156.0.1"),  # 2 minutes apart: one update
    row("PC-2101", "2026-11-26T13:31:00Z", "Sample Browser", "Installed", "157.0.2"),
    row("PC-2101", "2026-11-25T18:47:00Z", "Sample Reader", "Uninstalled", "26.1"),  # the same second: one update
    row("PC-2101", "2026-11-25T18:47:00Z", "Sample Reader", "Installed", "26.2"),
    row("VD-301", "2026-12-02T03:30:00Z", "Sample Chat", "Updated", "25306.804", "25290.205"),  # Dec 1, 22:30 local
]


def test_the_names_of_a_pasted_text_each_once():
    assert updates.names_of("PC-1, pc-2\nPC-3;PC-4  'PC-5' \"PC-6\"\tpc-1,,") == ["PC-1", "pc-2", "PC-3", "PC-4", "PC-5",
                                                                                 "PC-6"]
    assert updates.names_of(["PC-1", " PC-2 ", "pc-1", "", None]) == ["PC-1", "PC-2"]
    assert updates.names_of("") == [] and updates.names_of(None) == []


def test_the_day_asked_for_and_what_is_wrong_with_it_in_words():
    assert updates.since_of("2026-11-24", None, ZONE, NOW) == SINCE
    assert updates.since_of("", 7, ZONE, NOW) == date(2026, 11, 26)  # today is Dec 3 in New York
    assert updates.since_of(None, "0", ZONE, NOW) == date(2026, 12, 3)
    # 01:00 UTC on Dec 4 is still Dec 3 in New York: "today" is the page's day
    assert updates.since_of("", 0, ZONE, datetime(2026, 12, 4, 1, 0, tzinfo=timezone.utc)) == date(2026, 12, 3)
    for since, days, said in (("", None, "Give the day to start from"), ("tomorrow", None, "YYYY-MM-DD"),
                              ("2026-12-04", None, "after today"), ("2026-08-01", None, "at most 90 days back"),
                              ("", "many", "number of days"), ("", -1, "0 or more"), ("", 400, "at most 90 days back")):
        with pytest.raises(ValueError, match=said):
            updates.since_of(since, days, ZONE, NOW)


def test_a_time_line_newest_first_with_what_a_time_line_cannot_show():
    log = Log(ROWS)
    got = read(log, updates.names_of("pc-2101, PC-2102, PC-2105, PC-2107, VD-301, PC-2190, PC-2101"), DEVICES)
    assert [(r["day"], r["time_local"], r["pc"], r["software"], r["change"], r["version_before"], r["version"], r["group"])
            for r in got["changes"]] == [
        ("2026-12-02", "09:40", "PC-2105", "Sample Meetings", "installed", None, "6.6.11", "install"),
        ("2026-12-01", "22:30", "VD-301", "Sample Chat", "updated", "25290.205", "25306.804", "update"),
        ("2026-12-01", "14:05", "PC-2102", "Sample Zip", "removed", None, "24.08", "removal"),
        ("2026-11-27", "10:05", "PC-2101", "Sample Chat", "updated", "25290.205", "25306.804", "update"),
        ("2026-11-27", "02:40", "PC-2101", "KB5550001", "installed", None, None, "windows"),
        ("2026-11-26", "08:31", "PC-2101", "Sample Browser", "updated", "156.0.1", "157.0.2", "update"),
        ("2026-11-25", "13:47", "PC-2101", "Sample Reader", "updated", "26.1", "26.2", "update")]
    assert got["changes"][0]["time"] == "2026-12-02T14:40:00Z" and got["changes"][0]["kind"] == "physical"
    assert got["changes"][1]["kind"] == "virtual" and got["changes"][4]["windows_update"] is True
    assert got["counts"] == {"changes": 7, "update": 4, "windows": 1, "install": 1, "removal": 1, "other": 0,
                             "left_out": 0, "pcs": 4, "days": 5, "latest_local": "Dec 02, 09:40"}
    # a name given twice is one PC; the device list's spelling is what Aternity is asked for
    assert got["pcs_given"] == 6 and got["pcs_found"] == 5 and got["not_found"] == ["PC-2190"] and got["unknown"] == []
    assert log.asked[0]["pcs"] == ["PC-2101", "PC-2102", "PC-2105", "PC-2107", "VD-301", "PC-2190"] and got["reads"] == 1
    # no change: a PC Aternity knows; when it last heard from it before the day, that is said
    assert got["no_change"] == [{"pc": "PC-2107", "kind": "physical", "last_heard": "2026-11-19T15:00:00Z",
                                 "last_heard_local": "Nov 19", "silent": True, "left_out": 0}]
    assert got["since"] == "2026-11-24" and got["until"] == "2026-12-03" and got["as_of_local"] == "Dec 03, 14:02"
    assert got["partial"] is False and got["unread"] == [] and got["ready"] is True
    # the page counts by these: found = with a change + with none; given = found + not found + unread
    assert got["pcs_found"] == got["counts"]["pcs"] + len(got["no_change"])
    assert got["pcs_given"] == got["pcs_found"] + len(got["not_found"]) + len(got["unknown"]) + len(got["unread"])


def test_rows_are_read_from_before_the_day_only_to_pair_them():
    start = datetime(2026, 11, 24, 5, 0, tzinfo=timezone.utc)  # local midnight of Nov 24
    log = Log([row("PC-2101", "2026-11-24T04:58:00Z", "Sample Browser", "Uninstalled", "156.0.1"),  # the day before
               row("PC-2101", "2026-11-24T05:01:00Z", "Sample Browser", "Installed", "157.0.2"),
               row("PC-2101", "2026-11-20T12:00:00Z", "Sample Chat", "Updated", "2", "1")])  # before the day: not given
    got = read(log, ["PC-2101"], DEVICES)
    assert [(r["software"], r["change"], r["version_before"], r["version"]) for r in got["changes"]] == [
        ("Sample Browser", "updated", "156.0.1", "157.0.2")]  # not "installed": its removal was read too
    asked = log.asked[0]["filter"]
    assert f"ge {odata_time(start - timedelta(days=updates.BEFORE_DAYS))}" in asked and f"le {odata_time(NOW)}" in asked
    assert asked.endswith("and (DEVICE_NAME eq 'PC-2101')")


def test_windows_updates_only_when_the_change_log_says_the_kind_of_software():
    rows = [row("PC-2101", "2026-11-27T07:40:00Z", "KB5550001", "Installed", None, kind="OS Update")]
    typed = Log(rows)
    got = read(typed, ["PC-2101"], DEVICES)
    assert "INSTALLED_SW_TYPE" in typed.asked[0]["select"] and got["typed"] is True
    assert got["counts"]["windows"] == 1 and got["changes"][0]["type"] == "OS Update"
    # a host whose change log has no such column: not asked for (a column it lacks is refused whole), and said
    without = {**SCHEMA, CFG.entities["software_changes"]: SCHEMA[CFG.entities["software_changes"]] - {"INSTALLED_SW_TYPE"}}
    plain = Log(rows)
    got = read(plain, ["PC-2101"], DEVICES, schema=without)
    assert "INSTALLED_SW_TYPE" not in plain.asked[0]["select"] and got["typed"] is False
    assert got["counts"]["windows"] == 0 and got["counts"]["install"] == 1 and got["changes"][0]["windows_update"] is False
    assert any("does not say the kind of software" in n and "not told apart" in n for n in got["notes"])
    # Aternity's list of columns could not be read: the same, said so
    blind = Log(rows)
    got = read(blind, ["PC-2101"], DEVICES, schema=None)
    assert "INSTALLED_SW_TYPE" not in blind.asked[0]["select"]
    assert any("list of columns could not be read" in n for n in got["notes"])
    with pytest.raises(ValueError, match="does not publish its change log"):
        read(Log(rows), ["PC-2101"], DEVICES, schema={"OTHER": set()})


def test_what_an_investigation_never_gives_as_a_change_is_left_out_of_the_counts():
    gone = [row("PC-2102", f"2026-11-28T20:12:{4 * k:02d}Z", f"Old Program {k}", "Uninstalled", "1.0") for k in range(6)]
    back = [row("PC-2105", "2026-11-25T15:00:00Z", "Sample Browser", "Uninstalled", "131.0"),  # put back 2 days later
            row("PC-2105", "2026-11-27T15:00:00Z", "Sample Browser", "Installed", "131.0")]
    got = read(Log(gone + back + ROWS[:1]), ["PC-2102", "PC-2105"], DEVICES)
    assert [(r["pc"], r["software"], r["change"]) for r in got["changes"]] == [("PC-2105", "Sample Meetings", "installed")]
    assert got["counts"]["changes"] == 1 and got["counts"]["left_out"] == 2 and got["counts"]["removal"] == 0
    batch, put_back = got["left_out"]  # newest first
    assert batch["software"] == "6 programs: Old Program 0, Old Program 1, Old Program 2, Old Program 3 and 2 more"
    assert batch["change"] == "removed" and "not removals to look at one by one" in batch["note"]
    assert put_back["software"] == "Sample Browser" and put_back["change"] == "removed, then put back"
    assert put_back["note"] == "until Nov 27, 10:00: no change in the end" and put_back["day"] == "2026-11-25"
    # a PC with nothing but left-out rows has no change, and its tile says how many rows were left out
    assert got["no_change"] == [{"pc": "PC-2102", "kind": "physical", "last_heard": "2026-12-03T18:00:00Z",
                                 "last_heard_local": "Dec 03", "silent": False, "left_out": 1}]
    assert any(n.startswith("2 rows left out of the counts") for n in got["notes"])


def test_25_pcs_a_read_and_each_alone_when_aternity_refuses_several():
    names = [f"PC-{n:02d}" for n in range(60)]
    log = Log()
    got = read(log, names, lambda n: {"name": n, "heard": HEARD, "virtual": None})
    assert [len(a["pcs"]) for a in log.asked] == [25, 25, 10] and got["reads"] == 3
    assert len(got["no_change"]) == 60 and got["no_change"][0]["kind"] is None  # Aternity gives no kind of device
    # refused for several PCs: each alone; refused a second time: one PC a read from there on
    log = Log(refuse_many=True)
    got = read(log, names, lambda n: {"name": n, "heard": HEARD, "virtual": None})
    assert [len(a["pcs"]) for a in log.asked] == [25] + [1] * 25 + [25] + [1] * 25 + [1] * 10
    assert got["unread"] == [] and len(got["no_change"]) == 60 and got["partial"] is False


def test_a_change_log_that_could_not_be_read_is_never_no_change():
    names = [f"PC-{n:02d}" for n in range(30)]
    known = lambda n: {"name": n, "heard": HEARD, "virtual": False}  # noqa: E731
    got = read(Log(fail={"PC-07"}), names, known)
    assert got["unread"] == ["PC-07"] and got["partial"] is True and got["pcs_found"] == 29
    assert "PC-07" not in [x["pc"] for x in got["no_change"]] and got["not_found"] == []
    assert got["notes"][0].startswith("The change log of 1 PC could not be read (timed out)")
    # a reply cut short is the same: what is past the cut is not known
    got = read(Log(cut={"PC-03"}), names, known)
    assert got["unread"] == ["PC-03"] and "cut short" in got["notes"][0]
    # Aternity does not answer at all: three PCs in a row end the read, the rest is unread too
    log = Log(fail=set(names))
    got = read(log, names, known)
    assert len(got["unread"]) == 30 and got["no_change"] == [] and got["counts"]["changes"] == 0
    assert len(log.asked) == 1 + updates.FAILS_STOP


def test_while_the_device_list_is_not_read_a_name_with_no_change_is_not_called_unknown_to_aternity():
    got = read(Log(ROWS), ["PC-2105", "PC-2190"])  # no device list yet
    assert got["listed"] is False and got["pcs_found"] == 1 and got["changes"][0]["kind"] is None
    assert got["not_found"] == [] and got["unknown"] == ["PC-2190"] and got["no_change"] == []
    assert any("device list is not read yet" in n for n in got["notes"])


def test_nothing_set_to_read_is_said():
    bare = Settings().aternity
    bare.entities = {k: v for k, v in bare.entities.items() if k != "software_changes"}
    with pytest.raises(ValueError, match="no change log is set"):
        updates.read(Log(), bare, ["PC-1"], SINCE, ZONE, NOW)


def test_the_csv_has_the_columns_named_and_no_cell_a_spreadsheet_would_run():
    got = read(Log(ROWS + [row("PC-2105", "2026-12-02T15:00:00Z", '=Risky, "Tool"', "Installed", "+1")]), ["PC-2105"], DEVICES)
    lines = updates.csv_text(got["changes"]).split("\r\n")
    assert lines[0] == "day,time_local,time,pc,kind,software,change,version_before,version,type,note"
    assert lines[1] == '2026-12-02,10:00,2026-12-02T15:00:00Z,PC-2105,physical,"\'=Risky, ""Tool""",installed,,\'+1,Application,'
    assert lines[2] == "2026-12-02,09:40,2026-12-02T14:40:00Z,PC-2105,physical,Sample Meetings,installed,,6.6.11,Application,"
    assert lines[3] == "" and len(lines) == 4
    assert got["csv"] == list(updates.CSV_COLUMNS) and set(updates.CSV_COLUMNS) <= set(got["changes"][0])


# -- the web app: the page's job, the call for scripts, the CSV, the counts ---------------------------
def ago(**kw) -> str:
    return (datetime.now(timezone.utc) - timedelta(**kw)).strftime("%Y-%m-%dT%H:%M:%SZ")


def app_with(log, monkeypatch, devices=True):
    def settings(path=None):
        s = Settings()
        s.aternity.base_url = "https://aternity.test/aternity.odata/v2.0"
        return s

    monkeypatch.setattr(web, "load_settings", settings)
    monkeypatch.setattr("uxcorrelate.aternity.AternityClient", lambda cfg: log)
    app = web.create_app()
    if devices:  # the Inventory tab's read of the device list
        inv = app.state.inventory
        inv.pcs = {"pc-a": {"name": "PC-A", "heard": datetime.now(timezone.utc), "row": {"DEVICE_TYPE": "Laptop"}},
                   "vd-b": {"name": "VD-B", "heard": None, "row": {"DEVICE_TYPE": "Virtual Desktop"}}}
        inv.have, inv.as_of = {"DEVICE_TYPE"}, datetime.now(timezone.utc)
    return app, TestClient(app)


def recent():
    return [row("PC-A", ago(hours=3), "Sample Chat", "Updated", "2.0", "1.0"),
            row("PC-A", ago(days=2), "KB5550001", "Installed", None, kind="OS Update"),
            row("VD-B", ago(days=1, hours=2), "Sample Browser", "Installed", "131.0")]


def test_the_call_for_scripts_json_csv_and_a_long_list_in_the_body(monkeypatch):
    app, api = app_with(Log(recent()), monkeypatch)
    assert api.get("/api/updates").json() == {"pcs": updates.MAX_PCS, "days": updates.MAX_DAYS}
    got = api.get("/api/MSS/updates", params={"pcs": "pc-a, VD-B,NOPE", "days": 7}).json()
    assert [(r["pc"], r["kind"], r["software"], r["change"]) for r in got["changes"]] == [
        ("PC-A", "physical", "Sample Chat", "updated"), ("VD-B", "virtual", "Sample Browser", "installed"),
        ("PC-A", "physical", "KB5550001", "installed")]
    assert got["counts"]["changes"] == 3 and got["counts"]["windows"] == 1 and got["not_found"] == ["NOPE"]
    assert got["pcs_given"] == 3 and got["pcs_found"] == 2 and got["listed"] is True and got["limits"] == {"pcs": 500, "days": 90}
    # the same as a CSV file
    r = api.get("/api/MSS/updates", params={"pcs": "PC-A", "days": 7, "format": "csv"})
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/csv")
    assert r.headers["content-disposition"] == f'attachment; filename="updates-since-{got["since"]}.csv"'
    lines = r.text.split("\r\n")
    assert lines[0] == ",".join(updates.CSV_COLUMNS) and len(lines) == 4 and ",PC-A,physical,Sample Chat,updated,1.0,2.0," in lines[1]
    # a long list in the body, the names as a list or as one text
    for pcs in (["PC-A", "VD-B"], "PC-A\nVD-B"):
        assert api.post("/api/MSS/updates", json={"pcs": pcs, "days": 7}).json()["counts"]["changes"] == 3
    assert api.post("/api/MSS/updates", json={"pcs": ["PC-A"], "days": 7, "format": "csv"}).text.startswith("day,time_local,")
    # counted for the admin page: the calls that read Aternity, with what they asked about and gave
    seen = app.state.usage.view(datetime.now(timezone.utc))["updates"]
    assert seen["call"]["n"] == 5 and seen["call"]["failed"] == 0 and seen["call"]["pcs"] == 3 + 1 + 2 + 2 + 1
    assert seen["call"]["changes"] == 3 + 2 + 3 + 3 + 2 and seen["page"]["n"] == 0


def test_what_is_wrong_with_a_search_is_said_in_words(monkeypatch):
    log = Log(recent())
    app, api = app_with(log, monkeypatch)
    for params, said in (({"days": 7}, "Give at least one PC name"), ({"pcs": "PC-A"}, "Give the day to start from"),
                         ({"pcs": "PC-A", "since": "tomorrow"}, "YYYY-MM-DD"), ({"pcs": "PC-A", "days": "many"}, "number of days"),
                         ({"pcs": ",".join(f"PC-{n}" for n in range(501)), "days": 7}, "At most 500 PCs a read: 501 names"),
                         ({"pcs": "PC-A", "since": "2020-01-01"}, "at most 90 days back")):
        r = api.get("/api/MSS/updates", params=params)
        assert r.status_code == 400 and said in r.json()["detail"], (params, r.json())
    assert log.asked == []  # nothing was asked of Aternity for any of them
    assert api.get("/api/MSS/updates", params={"pcs": "PC-A", "days": 7, "format": "xml"}).status_code == 400


def test_aternity_not_set_is_said_not_given_as_no_change():
    r = TestClient(web.create_app()).get("/api/MSS/updates", params={"pcs": "PC-A", "days": 7})
    assert r.status_code == 503 and "Aternity is not set" in r.json()["detail"]


def test_the_page_runs_its_search_as_a_job_with_its_progress(monkeypatch):
    app, api = app_with(Log(recent()), monkeypatch)
    job_id = api.post("/api/updates", json={"pcs": "PC-A, VD-B", "since": (datetime.now(timezone.utc)
                                                                             - timedelta(days=7)).strftime("%Y-%m-%d")}).json()["id"]
    for _ in range(200):
        job = api.get(f"/api/jobs/{job_id}").json()
        if job["done"]:
            break
        time.sleep(0.02)
    assert job["error"] is None and job["result"]["counts"]["changes"] == 3
    # the line the page shows while it reads: the name it cuts off is web.UPDATES_NAME, after the 9 characters of the time
    assert any(line[9:].startswith(web.UPDATES_NAME + ": reading Aternity's change log for 2 PCs since") for line in job["lines"])
    assert app.state.usage.view(datetime.now(timezone.utc))["updates"]["page"]["n"] == 1
    # a search with nothing to search for ends the job with the reason
    bad = api.post("/api/updates", json={"pcs": "", "since": "2026-01-01"}).json()["id"]
    for _ in range(200):
        job = api.get(f"/api/jobs/{bad}").json()
        if job["done"]:
            break
        time.sleep(0.02)
    assert "Give at least one PC name" in job["error"]


def test_one_read_at_a_time_and_the_next_is_told_to_try_again(monkeypatch):
    hold = threading.Event()
    app, api = app_with(Log(recent(), hold=hold), monkeypatch)
    monkeypatch.setattr(updates, "BUSY_WAIT_S", 0.05)
    first = {}
    t = threading.Thread(target=lambda: first.update(r=api.get("/api/MSS/updates", params={"pcs": "PC-A", "days": 7})))
    t.start()
    time.sleep(0.2)  # the first call is inside its read
    busy = api.get("/api/MSS/updates", params={"pcs": "PC-A", "days": 7})
    assert busy.status_code == 429 and "try again" in busy.json()["detail"] and busy.headers["retry-after"] == "10"
    hold.set()
    t.join(5)
    assert first["r"].status_code == 200 and first["r"].json()["counts"]["changes"] == 2


def test_updates_tracker_is_a_page_of_its_own_with_one_csv_rule_and_the_main_page_has_no_tab_and_no_link():
    """Experimental, held on the live host (the user, Dec 7 2026: "Let's move Updates tab to its own HTML
    page", "still under experimental ... Once completed, it's moved to main", then "No link on main to
    Updates" and "Change Updates to Updates Tracker")."""
    static = Path(__file__).parents[1] / "src" / "uxcorrelate" / "static"
    page = (static / "updates.html").read_text()
    assert '<div id="upBox">' in page and "<title>Updates Tracker</title>" in page and "<!--title-->" in page
    assert web.UPDATES_NAME == "Updates Tracker" and '<span class="tag">Updates Tracker</span>' in page
    # the page cuts the name off a log line it shows while reading: the two must be the same words
    assert f'.replace(/^{web.UPDATES_NAME}: /, "")' in page
    assert 'class="tag exp"' in page and "still being developed" in page and "moves into the main page as a tab" in page
    assert '<a class="back" href="./">' in page  # the way back, relative: it works behind any address
    assert "UP.j.csv" in page and "upCell" in page  # the CSV by the server's columns, with the same guard
    assert "/^[=+\\-@]/" in page and updates.CSV_RISKY == ("=", "+", "-", "@")
    assert "api/MSS/updates" in page and 'fetch("api/updates"' in page and 'fetch("api/seen"' in page
    assert not re.search(r"\b(confirm|alert|prompt)\(", page)  # every notice is an in-page dialog
    assert "this tab" not in page
    main = (static / "index.html").read_text()
    assert not re.search(r"\b(tabUp|upBox|openUp|UP\.j|upRow)\b", main) and 'up: "updates"' not in main  # (rollupBox is not it)
    # no link on the main page, and nothing in it that knows of the page (its own "updates" are the Software tab's)
    assert not re.search(r"<!--updates-->|upLink|navOut|toUpdates|Updates Tracker|href=\"/?updates\"|#updates", main)
    assert "<a " not in main[main.index("<nav>"):main.index("</nav>")]


def without(tmp_path, monkeypatch, *files):
    """The app's pages copied to a folder of their own, with only these of Updates' two files."""
    real = Path(web.__file__).parent
    (tmp_path / "static").mkdir()
    for name in ("index.html", "admin.html"):
        (tmp_path / "static" / name).write_text((real / "static" / name).read_text())
    for name in files:
        (tmp_path / name).write_text((real / name).read_text())
    monkeypatch.setattr(web, "STATIC", tmp_path / "static")


def test_updates_is_on_a_host_only_when_its_two_files_are(monkeypatch, tmp_path):
    def titled(path=None):
        s = Settings()
        s.title = "Sample <Site>"
        return s

    monkeypatch.setattr(web, "load_settings", titled)
    api = TestClient(web.create_app())
    r = api.get("/updates")
    assert r.status_code == 200 and r.headers["cache-control"] == "no-cache"
    assert "<title>Updates Tracker | Sample &lt;Site&gt;</title>" in r.text and "<i></i><h1>Sample &lt;Site&gt;</h1>" in r.text
    main = api.get("/").text
    assert not re.search(r"upLink|navOut|Updates Tracker|href=\"/?updates\"", main)  # installed: still no link on the main page
    assert api.get("/api/updates").json() == {"pcs": updates.MAX_PCS, "days": updates.MAX_DAYS}
    # a host that has neither file (the live host while Updates is held there), then each one alone
    for files in ((), ("updates.py",), ("static/updates.html",)):
        folder = tmp_path / ("with-" + "-".join(f.split("/")[-1] for f in files) if files else "with-none")
        folder.mkdir()
        without(folder, monkeypatch, *files)
        api = TestClient(web.create_app())
        main = api.get("/")
        assert main.status_code == 200 and "Updates Tracker" not in main.text, files
        for call in (api.get("/updates"), api.get("/api/updates"), api.get("/api/MSS/updates", params={"pcs": "PC-A", "days": 7}),
                     api.post("/api/updates", json={"pcs": "PC-A", "days": 7}), api.post("/api/MSS/updates", json={"pcs": ["PC-A"], "days": 7})):
            assert call.status_code == 404 and call.json() == {"detail": "Not Found"}, files
    # both copied in: there at once, with no other file changed
    folder = tmp_path / "with-both"
    folder.mkdir()
    without(folder, monkeypatch, "updates.py", "static/updates.html")
    api = TestClient(web.create_app())
    assert api.get("/updates").status_code == 200 and "Updates Tracker" not in api.get("/").text
    assert api.get("/api/updates").status_code == 200


def test_the_whole_app_loads_and_starts_on_a_host_without_the_two_files(tmp_path):
    """The live host while Updates is held there: every other file as it is, updates.py and its page not
    copied. A file that loaded updates.py at its start would stop the app there (explain.py did; stage's
    ImportError of Dec 4 2026 was the same kind of gap), so this starts the real code in a folder without them."""
    import shutil
    import subprocess
    import sys

    real = Path(web.__file__).parent
    shutil.copytree(real, tmp_path / "uxcorrelate", ignore=shutil.ignore_patterns("updates.py", "updates.html", "__pycache__"))
    assert not (tmp_path / "uxcorrelate" / "updates.py").exists() and not (tmp_path / "uxcorrelate" / "static" / "updates.html").exists()
    code = """
import importlib, pkgutil, uxcorrelate
names = sorted(m.name for m in pkgutil.iter_modules(uxcorrelate.__path__))
assert "updates" not in names and "web" in names and "explain" in names, names
for name in names:
    importlib.import_module("uxcorrelate." + name)
from fastapi.testclient import TestClient
from uxcorrelate import cli, explain, verify, web
assert "updates" not in explain.TABS and "updates" not in explain.GLOSSARY and set(explain.GLOSSARY) == set(explain.TABS)
assert all(len([s for s in explain.SAMPLES if s[0] == tab]) == 2 for tab in explain.TABS) and len(explain.SAMPLES) == 2 * len(explain.TABS)
api = TestClient(web.create_app())
main = api.get("/")
assert main.status_code == 200 and "Updates Tracker" not in main.text
assert [api.get(u).status_code for u in ("/updates", "/api/updates", "/api/MSS/updates?pcs=A&days=7")] == [404, 404, 404]
assert api.get("/api/health").status_code == 200
print("started without Updates:", len(names), "files loaded")
"""
    env = {k: v for k, v in __import__("os").environ.items() if k not in ("UXCORRELATE_DATA", "UXCORRELATE_CONFIG")}
    env["PYTHONPATH"] = str(tmp_path) + ":" + ":".join(p for p in sys.path if p and "uxcorrelate" not in p and not p.endswith("/src"))
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, cwd=tmp_path, env=env, timeout=120)
    assert done.returncode == 0 and "started without Updates:" in done.stdout, done.stderr[-1500:]


def test_the_admin_page_is_told_whether_updates_is_on_the_host(monkeypatch, tmp_path):
    monkeypatch.setenv(web.ADMIN_ENV, "s3cret-test")
    monkeypatch.delenv("UXCORRELATE_DATA", raising=False)
    api = TestClient(web.create_app(), base_url="https://testserver")
    assert api.post("/admin/api/login", json={"password": "s3cret-test"}).status_code == 200
    assert api.get("/admin/api/usage").json()["updates_in"] is True
    without(tmp_path, monkeypatch)
    api = TestClient(web.create_app(), base_url="https://testserver")
    assert api.post("/admin/api/login", json={"password": "s3cret-test"}).status_code == 200
    v = api.get("/admin/api/usage").json()
    assert v["updates_in"] is False and v["updates"]["page"]["n"] == 0  # the counts stay in the reply, the page leaves them out
    admin = (Path(web.__file__).parent / "static" / "admin.html").read_text()
    assert "j.updates_in !== false" in admin and admin.count("upIn ?") == 1 and "if (upIn) s +=" in admin


def test_verify_updates_says_when_the_page_is_not_on_the_host(tmp_path):
    class Never:
        def __getattr__(self, name):
            raise AssertionError("Aternity must not be asked when Updates is not on the host")

    checks = verify_updates(Settings(), Never(), here=tmp_path)
    assert len(checks) == 1 and checks[0].ok is None and "not on this host" in checks[0].message
    assert "updates.py" in checks[0].message and "static/updates.html" in checks[0].message and "are not here" in checks[0].message
    (tmp_path / "updates.py").write_text("")
    one = verify_updates(Settings(), Never(), here=tmp_path)[0]
    assert "static/updates.html is not here" in one.message and "updates.py and" not in one.message


def test_verify_updates_asks_aternity_then_the_running_app_and_prints_no_pc_name(monkeypatch):
    now = datetime.now(timezone.utc)
    rows = recent() + [row(f"PC-{n}", ago(hours=n + 1), "Sample Chat", "Updated", "2.0", "1.0") for n in range(4)]
    log = Log(rows)
    app, api = app_with(log, monkeypatch)
    for n in range(4):
        app.state.inventory.pcs[f"pc-{n}"] = {"name": f"PC-{n}", "heard": now, "row": {"DEVICE_TYPE": "Laptop"}}
    settings = Settings()
    get = lambda url: api.get(url.replace("http://127.0.0.1:8080", ""))  # noqa: E731
    checks = {c.item: c for c in verify_updates(settings, log, get=get, now=now)}
    one, two, three, four, five, six = (checks[i] for i in __import__("uxcorrelate.verify", fromlist=["x"]).UPD_ITEMS)
    assert one.ok is True and "the kind of software" in one.message
    assert two.ok is None and "5 rows on 5 PCs in the last 24 hours" in two.message
    assert any("'Updated' 5" in r for r in two.rows) and any("'Application' 5" in r for r in two.rows)
    assert three.ok is True and three.message.startswith("Yes: 1 row of kind 'OS Update' in the last 30 days, on 1 PCs")
    assert four.ok is True and "5 of 5 PCs found, the made-up name said not found" in four.message
    assert "6 changes" in four.message and "1 Windows updates" in four.message
    assert five.ok is True and "Its heading line is right; 6 lines for the 6 changes" in five.message
    assert six.ok is True
    text = " ".join(f"{c.message} {' '.join(c.rows)}" for c in checks.values())
    assert not re.search(r"PC-[A0-9]|VD-B", text)  # counts only
    # a change log with no Windows update: said as the answer to the open question, not as a fault
    plain = Log([r for r in rows if r["INSTALLED_SW_TYPE"] != "OS Update"])
    app, api = app_with(plain, monkeypatch)
    got = {c.item: c for c in verify_updates(settings, plain, get=lambda url: api.get(url.replace("http://127.0.0.1:8080", "")),
                                             now=now)}
    assert got[three.item].ok is None and got[three.item].message.startswith("No: no row of kind 'OS Update'")
    # the app without this change (or not running): said with what to do
    def gone(url):
        raise RuntimeError("connection refused")
    got = {c.item: c for c in verify_updates(settings, log, get=gone, now=now)}
    assert got[four.item].ok is False and "did not answer on port 8080" in got[four.item].message
