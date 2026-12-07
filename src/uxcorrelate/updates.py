"""Updates Tracker is the list of software changes Aternity logged on the PCs someone names since
a day they pick, newest first (`/updates`, `/api/updates`; the user, Dec 2 2026: "How do we find
new updates applied to a specific targetted PCs?", "This will be all software updates not just
Windows updates", "Need proposals of software/updates/patches changes since [date] for a list of
specific desktop", then the pick of a time line day by day with the names pasted each time, "add
export to csv and rest API to extract data", "build it").

Experimental, and a page of its own (`static/updates.html`): it was the main page's seventh tab
from Dec 2 to Dec 7 2026, when the user held it back from the live host ("Let's move Updates tab
to its own HTML page", "Updates is still under experimental and continue development. Once
completed, it's moved to main", then "No link on main to Updates" and "Change Updates to Updates
Tracker"). It is on a host only when this file and that page are both there (`web.py`,
`updates_in`); without them its addresses answer 404. The main page has no link to it on any host.

One reader, `read`, answers the page (a job), its CSV and the call for scripts
(`GET` / `POST /api/MSS/updates`, no key: it gives what the page gives, and the page has no
login), so the three cannot differ. Nothing is kept: no list of PCs, no result.

How it reads: the names are looked up in the device list the Inventory tab holds (Aternity's own
spelling, when it last heard from the PC, virtual desktop or not), then Aternity's change log
(`software_changes` in config.yaml) is read for them, `BATCH` PCs a read with their names joined
by "or", from `BEFORE_DAYS` before the day only to pair rows. The rows become changes by the rules
an investigation's "What changed" uses (`cause._updates`): a removal and an install of one
program within `SOFTWARE_UPDATE_GAP_MIN` minutes are one update. What an investigation never
gives as a change to check is left out of the counts and listed apart (`left_out`): a program
removed and put back at the same version, one that comes and goes in Aternity's log, and
`REMOVED_TOGETHER` or more removals in one minute with no install (one row for the batch).

A Windows update is a row whose kind of software, as Aternity sends it, is `SOFTWARE_OS_UPDATE`;
the change log's column for it (`SOFTWARE_CHANGE_TYPE`) is asked for only when Aternity's own
list of columns has it. Whether the live change log carries Windows updates at all is not known
(`verify --updates` says).

A change log that could not be read is never "no change": those PCs are `unread`. A name that
is neither in the device list nor in the change log is `not_found`; while the device list is not
read yet, such a name is `unknown` (no change, or no such PC: it cannot be told)."""

from __future__ import annotations

import csv
import io
import logging
import re
import time
from collections import Counter
from datetime import date, datetime, timedelta, timezone

from .aternity import odata_quote, odata_time
from .cause import REMOVED_TOGETHER, _updates, batch_removals
from .config import SOFTWARE_CHANGE_TYPE, SOFTWARE_OS_UPDATE, SOFTWARE_REMOVED, SOFTWARE_UPDATE_GAP_MIN
from .http import short_error
from .inventory import local_midnight
from .models import SoftwareChange, parse_time
from .software import _partial

log = logging.getLogger("uxcorrelate")

MAX_PCS = 500  # PC names a read takes at most
MAX_DAYS = 90  # how far back the day may be (the live change log goes back 90 days or more)
BATCH = 25  # PCs asked for in one read of the change log (their names joined by "or")
ROWS = 20_000  # rows of one read asked for at most; a reply that reaches it was cut short
BEFORE_DAYS = 14  # read this long before the day, only to find a row's other half (as an investigation)
FAILS_STOP = 3  # this many PCs in a row that cannot be read end the read: the rest is unread too
BUSY_WAIT_S = 20  # a call waits this long for the read before it, then is told to try again
NAME_MAX = 64  # characters of a PC name kept
BATCH_NAMES = 4  # programs named in the one row of a batch of removals
# the chips of the time line: a change is counted under one of them
GROUPS = {"update": "Updates", "windows": "Windows updates", "install": "Installs", "removal": "Removals",
          "other": "Other"}
# the CSV's columns, in order: the keys of one change (the page's Export CSV writes by this list too)
CSV_COLUMNS = ("day", "time_local", "time", "pc", "kind", "software", "change", "version_before", "version", "type",
               "note")
CSV_RISKY = ("=", "+", "-", "@")  # a cell that starts so is read as a formula by a spreadsheet: a ' is put before it
NO_NAME = "(no name from Aternity)"
BATCH_NOTE = "logged in the same minute with no install logged: not removals to look at one by one"
_SPLIT = re.compile(r"[\s,;]+")


def names_of(given) -> list[str]:
    """The PC names of a pasted text, or of a list: split at commas, semicolons and white space
    (a Windows PC's name has none), each once whatever its capitals, quotes around a name dropped."""
    parts = given if isinstance(given, (list, tuple)) else [given]
    out, seen = [], set()
    for part in parts:
        for name in _SPLIT.split(str(part or "")):
            name = name.strip("\"'")[:NAME_MAX]
            if name and name.lower() not in seen:
                seen.add(name.lower())
                out.append(name)
    return out


def since_of(since, days, zone, now: datetime) -> date:
    """The day asked for, in the page's time zone: `since` as YYYY-MM-DD, else `days` before
    today. A ValueError says what is wrong in words for the caller."""
    today = now.astimezone(zone).date()
    if since not in (None, ""):
        try:
            day = date.fromisoformat(str(since).strip()[:10])
        except ValueError:
            raise ValueError(f"since must be a day written YYYY-MM-DD (for example {today - timedelta(days=7)}); "
                             f"\"{str(since)[:40]}\" is not one.") from None
    elif days not in (None, ""):
        try:
            n = int(days)
        except (TypeError, ValueError):
            raise ValueError(f"days must be a number of days (for example 7); \"{str(days)[:40]}\" is not one.") from None
        if n < 0:
            raise ValueError("days must be 0 or more.")
        day = today - timedelta(days=min(n, MAX_DAYS + 1))
    else:
        raise ValueError(f"Give the day to start from: since=YYYY-MM-DD (for example {today - timedelta(days=7)}), "
                         "or days=7.")
    if day > today:
        raise ValueError(f"{day} is after today ({today}).")
    if (today - day).days > MAX_DAYS:
        raise ValueError(f"The day can be at most {MAX_DAYS} days back: {today - timedelta(days=MAX_DAYS)} at the "
                         "earliest.")
    return day


def _iso(t: datetime) -> str:
    return t.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _word(change) -> str:
    """Aternity's word for a change (or cause._updates' for a pair) as ours, in small letters."""
    c = str(change or "").strip()
    if c in SOFTWARE_REMOVED:
        return "removed"
    return c.lower() or "changed"


def _group(word: str, windows: bool) -> str:
    if windows:
        return "windows"
    return {"updated": "update", "installed": "install", "removed": "removal"}.get(word, "other")


def read(client, cfg, names: list[str], since: date, zone, now: datetime, pc_of=None, listed: bool = False,
         schema: dict | None = None, say=lambda text: None) -> dict:
    """The changes on these PCs from local midnight of `since` to now, newest first, and what
    could not be said of a name. `pc_of`: a name -> the PC in Aternity's device list ({"name",
    "heard", "virtual"}) or None; `listed`: that list is read whole (else a name with no change
    cannot be told from a name Aternity does not know). `schema`: Aternity's own list of columns
    (None: not known). `say`: the progress, for the page. A ValueError: nothing can be read here."""
    began = time.monotonic()
    entity, f = cfg.entities.get("software_changes"), cfg.fields.get("software_changes", {})
    if not entity or not f.get("timestamp") or not f.get("device"):
        raise ValueError("no change log is set (aternity.entities.software_changes in config.yaml)")
    if schema is not None and entity not in schema:
        raise ValueError(f"this Aternity does not publish its change log ({entity})")
    typed = schema is not None and SOFTWARE_CHANGE_TYPE in schema.get(entity, ())
    ts, dev = f["timestamp"], f["device"]
    select = [c for c in (ts, dev, f.get("name"), f.get("change"), f.get("version"), f.get("version_before")) if c]
    if typed:
        select.append(SOFTWARE_CHANGE_TYPE)
    start = local_midnight(since, zone)
    span = f"{ts} ge {odata_time(start - timedelta(days=BEFORE_DAYS))} and {ts} le {odata_time(now)}"

    pcs: dict[str, dict] = {}  # the name asked for, in small letters -> the PC
    for given in names:
        known = pc_of(given) if pc_of else None
        name = known["name"] if known else given
        pcs.setdefault(name.lower(), {"name": name, "listed": bool(known), "heard": known["heard"] if known else None,
                                      "virtual": known["virtual"] if known else None})
    order = list(pcs)
    errors: list[str] = []

    def ask(keys: list[str]) -> list[dict] | None:
        """One read for these PCs. None: Aternity did not answer, or its reply was cut short."""
        mark = len(client.warnings)
        who = " or ".join(f"{dev} eq {odata_quote(pcs[k]['name'])}" for k in keys)
        try:
            got = client.query(entity, filter=f"{span} and ({who})", select=select, top=ROWS)
        except Exception as exc:
            errors.append(short_error(exc))
            return None
        if _partial(client, mark, got, ROWS):
            errors.append("Aternity's reply was cut short")
            return None
        return got

    rows_of: dict[str, list[dict]] = {}
    unread: set[str] = set()
    i = reads = fails = together_refused = 0

    def take(got: list[dict]) -> None:
        for r in got:
            rows_of.setdefault(str(r.get(dev) or "").strip().lower(), []).append(r)

    say(f"reading Aternity's change log for {len(order):,} PC{'' if len(order) == 1 else 's'} since {since:%b %d}")
    while i < len(order) and fails < FAILS_STOP:
        chunk = order[i:i + (1 if together_refused >= 2 else BATCH)]
        got = ask(chunk)
        reads += 1
        if got is not None:
            fails = 0
            take(got)
        elif len(chunk) == 1:
            unread.add(chunk[0])
            fails += 1
        else:  # several PCs in one read did not work: each alone, and from the second time on always so
            alone = 0
            for n, k in enumerate(chunk):
                one = ask([k])
                reads += 1
                if one is None:
                    unread.add(k)
                    fails += 1
                    if fails >= FAILS_STOP:
                        unread.update(chunk[n + 1:])
                        break
                else:
                    fails, alone = 0, alone + 1
                    take(one)
            together_refused += 1 if alone else 0
        i += len(chunk)
        if i < len(order) and fails < FAILS_STOP:
            say(f"{i:,} of {len(order):,} PCs read")
    unread.update(order[i:])  # Aternity stopped answering: what was not asked is not known either

    def record(pc: dict, t: datetime, software, change: str, version, before, kind, note=None) -> dict:
        local = t.astimezone(zone)
        windows = kind == SOFTWARE_OS_UPDATE
        return {"day": local.date().isoformat(), "time_local": f"{local:%H:%M}", "time": _iso(t), "pc": pc["name"],
                "kind": None if pc["virtual"] is None else "virtual" if pc["virtual"] else "physical",
                "software": software or NO_NAME, "change": change, "version": version, "version_before": before,
                "type": kind, "windows_update": windows, "group": _group(change, windows), "note": note}

    def clock(t: datetime) -> str:
        return f"{t.astimezone(zone):%b %d, %H:%M}"

    changes, left, found = [], [], []
    for k in order:
        pc = pcs[k]
        if k in unread:
            continue
        raw = rows_of.get(k, [])
        if pc["listed"] or raw:
            found.append(k)
        items, kinds = [], {}
        for r in raw:
            t = parse_time(r.get(ts))
            if t is None:
                continue
            get = lambda key: (r.get(f[key]) or None) if f.get(key) else None  # noqa: E731
            items.append(SoftwareChange(timestamp=t, device=pc["name"], name=get("name"), change=get("change"),
                                        version=get("version"), version_before=get("version_before")))
            if typed and r.get(SOFTWARE_CHANGE_TYPE):
                kinds.setdefault(get("name"), r.get(SOFTWARE_CHANGE_TYPE))
        made = _updates(items, start, now)
        batch = batch_removals(made)
        minute = lambda c: c["time"].replace(second=0, microsecond=0)  # noqa: E731
        told = set()
        for c in made:
            kind = kinds.get(c["name"])
            if id(c) in batch:  # one row for the minute, as an investigation's "What changed"
                if minute(c) not in told:
                    told.add(minute(c))
                    gone = sorted((x["name"] or NO_NAME for x in made if id(x) in batch and minute(x) == minute(c)),
                                  key=str.lower)
                    said = f"{len(gone)} programs: {', '.join(gone[:BATCH_NAMES])}" \
                        + (f" and {len(gone) - BATCH_NAMES} more" if len(gone) > BATCH_NAMES else "")
                    left.append(record(pc, c["time"], said, "removed", None, None, None, BATCH_NOTE))
            elif c.get("back"):
                at = c["time"] if c["time"] >= start else c.get("until") or c["time"]
                if c.get("flaps"):
                    word, note = _word(c["change"]), "comes and goes in Aternity's log at this version"
                else:
                    word = str(c["change"]).removesuffix(" at")
                    note = (f"until {clock(c['until'])}: " if c.get("until") else "") + "no change in the end"
                left.append(record(pc, at, c["name"], word, c["version"], None, kind, note))
            else:
                changes.append(record(pc, c["time"], c["name"], _word(c["change"]), c["version"], c["version_before"],
                                      kind))
    newest = lambda r: (r["time"], r["pc"].lower(), r["software"].lower())  # noqa: E731
    for rows in (changes, left):
        rows.sort(key=lambda r: (r["pc"].lower(), r["software"].lower()))
        rows.sort(key=lambda r: r["time"], reverse=True)

    changed = {r["pc"].lower() for r in changes}
    lefts = Counter(r["pc"].lower() for r in left)
    quiet = [{"pc": pcs[k]["name"], "kind": None if pcs[k]["virtual"] is None else
              "virtual" if pcs[k]["virtual"] else "physical",
              "last_heard": _iso(pcs[k]["heard"]) if pcs[k]["heard"] else None,
              "last_heard_local": f"{pcs[k]['heard'].astimezone(zone):%b %d}" if pcs[k]["heard"] else None,
              "silent": bool(pcs[k]["heard"] and pcs[k]["heard"] < start), "left_out": lefts.get(k, 0)}
             for k in found if k not in changed]
    rest = [pcs[k]["name"] for k in order if k not in unread and k not in found]
    by = Counter(r["group"] for r in changes)
    latest = max(changes, key=newest) if changes else None

    notes = []
    if unread:
        notes.append(f"The change log of {len(unread):,} PC{'' if len(unread) == 1 else 's'} could not be read "
                     f"({errors[-1] if errors else 'no answer from Aternity'}): they are listed apart, not as PCs "
                     "with no change.")
    if not listed:
        notes.append("Aternity's device list is not read yet (it is read at start and then every hour), so a name "
                     "with no change cannot be told from a name Aternity does not know.")
    if not typed:
        notes.append("Aternity's change log does not say the kind of software here" if schema is not None else
                     "Aternity's own list of columns could not be read, so the kind of software was not asked for")
        notes[-1] += ": a Windows update is not told apart from a program."
    if left:
        notes.append(f"{len(left):,} row{'' if len(left) == 1 else 's'} left out of the counts, under \"Left out\": "
                     "programs removed and put back at the same version, programs that come and go in Aternity's "
                     f"log, and {REMOVED_TOGETHER} or more removals in one minute with no install (one row).")
    if any(pcs[k]["virtual"] for k in found):
        notes.append("A virtual desktop gets its updates with its image, and Aternity's log time runs late there, "
                     "usually by under a day.")
    notes.append(f"A removal and an install of one program within {SOFTWARE_UPDATE_GAP_MIN} minutes are one "
                 "update.")
    local_now = now.astimezone(zone)
    return {
        "ready": True, "since": since.isoformat(), "since_local": f"{since:%b %d}",
        "until": local_now.date().isoformat(), "as_of": _iso(now), "as_of_local": f"{local_now:%b %d, %H:%M}",
        "pcs_given": len(order), "pcs_found": len(found), "listed": bool(listed), "typed": typed,
        "not_found": rest if listed else [], "unknown": [] if listed else rest, "no_change": quiet,
        "unread": [pcs[k]["name"] for k in order if k in unread],
        "counts": {"changes": len(changes), **{g: by.get(g, 0) for g in GROUPS}, "left_out": len(left),
                   "pcs": len(changed), "days": len({r["day"] for r in changes}),
                   "latest_local": clock(parse_time(latest["time"])) if latest else None},
        "changes": changes, "left_out": left, "partial": bool(unread), "notes": notes, "note": " ".join(notes),
        "groups": GROUPS, "csv": list(CSV_COLUMNS), "limits": {"pcs": MAX_PCS, "days": MAX_DAYS},
        "reads": reads, "took": round(time.monotonic() - began, 1),
    }


def csv_cell(value) -> str:
    """One cell as text. A value a spreadsheet would run as a formula gets a ' before it."""
    text = "" if value is None else str(value)
    return "'" + text if text.startswith(CSV_RISKY) else text


def csv_text(rows: list[dict]) -> str:
    """These changes as a CSV file, a heading line first (`CSV_COLUMNS`)."""
    out = io.StringIO()
    w = csv.writer(out, lineterminator="\r\n")
    w.writerow(CSV_COLUMNS)
    for r in rows:
        w.writerow([csv_cell(r.get(c)) for c in CSV_COLUMNS])
    return out.getvalue()
