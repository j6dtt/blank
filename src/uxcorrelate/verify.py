"""Check a live configuration against what Aternity and NetIM actually report.

Runs on the live host and needs nothing back from it: every result is on
screen, and every FAIL says what to change there.

- Aternity: every configured data source and column is looked up in the
  tenant's own OData `$metadata`; topology names are looked up in recent data;
  numeric columns are sampled so units can be compared with the thresholds.
- NetIM: devices, interfaces, every configured metric class and metric, and
  one real metric fetch each. When a response cannot be read, its key names
  (never values) are printed so the parser in src/ can be fixed on the spot.
"""

from __future__ import annotations

import difflib
import re
from bisect import bisect_right
import textwrap
import time
import xml.etree.ElementTree as ET
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from statistics import median, median_high
from typing import Any

from .aternity import AternityClient, is_virtual, odata_quote, odata_time
from .config import (ACTION_COLUMNS, DISK_CATEGORIES, DISK_FREE_COLUMNS, DISK_PARTS, INVENTORY_COLUMNS, INVENTORY_FILLED,
                     INVENTORY_ROLES,
                     OS_COLUMNS, OVERVIEW_SOURCES, PROCESS_COLUMN, SOFTWARE_COLUMNS,
                     SOFTWARE_OS_UPDATE,
                     SOFTWARE_REMOVED, SOFTWARE_SOURCE, SOFTWARE_USER_SCOPE, SOFTWARE_UPDATE_GAP_MIN, TIME_COLUMNS,
                     CLIENT_COLUMNS, NO_VALUE, TOP_STATUS, VDI_COLUMNS, VERSION_OPTIONAL, VERSION_SOURCES, Settings)
from .after_start import AFTER_START_MIN  # "right after a start-up", as investigations
from .correlate import slow_rule
from .http import ApiError, short_error
from .inventory import daily_day, daily_span, local_midnight
from .models import clock, day, failing_disk, local, local_date, parse_time, part_label, to_float
from .netim import NetimClient, _items

CODE_FIX = "edit {file} in ./src/uxcorrelate, then: docker compose restart"


@dataclass
class Check:
    system: str
    item: str
    ok: bool | None  # None = information only
    message: str
    fix: str = ""
    paste: str = ""  # YAML to put in config.yaml
    rows: list[str] = field(default_factory=list)  # sample rows, one per line


def _closest(name: str, choices) -> list[str]:
    return difflib.get_close_matches(name, list(choices), n=3, cutoff=0.5)


def _very_close(name: str, hit: str) -> bool:
    """Close enough to paste as the fix (not just to show as a hint)."""
    return difflib.SequenceMatcher(None, name, hit).ratio() >= 0.8


def _closest_text(hits: list[str]) -> str:
    return f" Closest names: {', '.join(hits)}." if hits else ""


def _yaml(path: list[str], value: str) -> str:
    """Nested YAML for one setting, e.g. aternity > fields > activities > cpu."""
    return "\n".join(f"{'  ' * i}{k}:" for i, k in enumerate(path[:-1])) + \
        f"\n{'  ' * (len(path) - 1)}{path[-1]}: {value}"


def _keys(data: Any) -> str:
    if isinstance(data, list):
        data = data[0] if data else {}
    return ", ".join(sorted(data)) if isinstance(data, dict) else type(data).__name__


def part(item: str, run, *args, client=None, system: str = "Aternity") -> list[Check]:
    """One part of verify. An error stops that part only, said under its name: every result is
    printed at the end, so one error had printed nothing at all. With `client`, a read Aternity
    cut short (max_pages) or could not make, that the part did not say itself, is added to it:
    such a part had shown its counts, or 0, as if read whole."""
    said = getattr(client, "warnings", None)
    said = said if isinstance(said, list) else None
    mark = len(said) if said is not None else 0
    try:
        checks = list(run(*args))
    except ApiError as exc:
        return [Check(system, item, None, f"Not checked: {system} gave an error ({exc.short()}). "
                      "The other checks ran.")]
    except Exception as exc:  # a fault of ours: the other parts still run and are printed
        return [Check(system, item, False, f"This check stopped on an error ({type(exc).__name__}: "
                      f"{short_error(exc)}). The other checks ran.", "Tell Claude this line.")]
    if said is not None:
        shown = {r for c in checks for r in c.rows}
        left = [w for w in _cut_short(client, mark) if w not in shown]
        if left:
            checks.append(Check(system, f"{item}: not read in full", None,
                                "Some reads above were cut short or failed: their counts are partial.", rows=left))
    return checks


def _first(rows, top: int) -> str:
    """Said when a read stopped at the check's own row limit: its counts are not the whole span."""
    return f" (the first {len(rows):,}: the check's limit)" if rows is not None and len(rows) >= top else ""


def _reply_keys(read) -> str:
    """The key names of a reply read again to show them; a failed read is said (it raised, and
    stopped the whole verify)."""
    try:
        return _keys(read())
    except ApiError as exc:
        return f"not read again ({exc.short()})"


def _days_note(settings: Settings) -> str:
    return f"Days are in config.yaml's timezone ({settings.timezone or 'UTC'})."


# ---------------------------------------------------------------- Aternity
def parse_odata_metadata(xml_text: str) -> dict[str, set[str]]:
    """Return {entity set name: {property names}} from an OData $metadata document."""
    root = ET.fromstring(xml_text)
    types: dict[str, set[str]] = {}
    for el in root.iter():
        if el.tag.endswith("}EntityType") or el.tag == "EntityType":
            props = {p.get("Name") for p in el if p.tag.endswith("Property") and p.get("Name")}
            types[el.get("Name")] = props
    sets: dict[str, set[str]] = {}
    for el in root.iter():
        if el.tag.endswith("}EntitySet") or el.tag == "EntitySet":
            type_name = (el.get("EntityType") or "").rsplit(".", 1)[-1]
            sets[el.get("Name")] = types.get(type_name, set())
    return sets


# data sources the investigation can do without: what is skipped when one is missing
OPTIONAL = {
    "health_events": "crash/hang details (where an app failed, who else has the same failure)",
    "app_usage": "app crashes, hang time and UXI",
    "boots": "the Start-ups tab",
    "boot_components": "what took the time in a start-up, and its main causes",
    "software_changes": "what changed on the PC before a problem",
    "top_processes": "the busiest processes behind CPU, memory or disk problems",
    "disk_space": "nearly full disks",
    "remote_display": "the delay a virtual desktop user feels (remote display latency)",
}


def check_schema(settings: Settings, schema: dict[str, set[str]]) -> list[Check]:
    """Every configured Aternity data source and column against a $metadata schema."""
    cfg = settings.aternity
    checks = []
    for key, entity in cfg.entities.items():
        if entity not in schema:
            hits = _closest(entity, schema)
            known = _closest_text(hits) or (f" Published: {', '.join(sorted(schema))}." if len(schema) <= 20 else "")
            paste = _yaml(["aternity", "entities", key], hits[0]) if hits and _very_close(entity, hits[0]) else ""
            if key in OPTIONAL and not paste:
                known += f" Not published here, so this is skipped: {OPTIONAL[key]}."
            checks.append(Check("Aternity", f"entities.{key}", False if paste or key not in OPTIONAL else None,
                                f"Data source '{entity}' does not exist.{known}", paste=paste))
            if key == "disk_space":
                checks += _disk_elsewhere(settings, schema)
            continue
        checks.append(Check("Aternity", f"entities.{key}", True, f"Data source '{entity}' exists."))
        columns = schema[entity]
        missing = False
        for logical, column in cfg.fields.get(key, {}).items():
            if not column:
                continue
            if column in columns:
                checks.append(Check("Aternity", f"fields.{key}.{logical}", True,
                                    f"Column '{column}' exists in {entity}."))
                continue
            missing = True
            hits = _closest(column, columns)
            paste = _yaml(["aternity", "fields", key, logical], hits[0]) if hits and _very_close(column, hits[0]) else ""
            checks.append(Check("Aternity", f"fields.{key}.{logical}", False,
                                f"Column '{column}' is not in {entity}.{_closest_text(hits)}"
                                + ("" if paste else " None of them is the same thing: don't use them."),
                                paste=paste))
        if missing and key == "disk_space":
            checks += _disk_elsewhere(settings, schema)
    return checks


def _disk_elsewhere(settings: Settings, schema: dict[str, set[str]]) -> list[Check]:
    """Another published data source with free disk space, as paste-ready YAML."""
    cfg = settings.aternity
    inv = cfg.entities.get("inventory")
    total = cfg.fields.get("inventory", {}).get("total_disk")
    has_total = inv in schema and total in schema[inv]
    for key in ("app_usage", "activities", "boots", "health_events", "boot_components", *cfg.entities):
        entity, f = cfg.entities.get(key), cfg.fields.get(key, {})
        if key == "disk_space" or entity not in schema or not f.get("timestamp") or not f.get("device"):
            continue
        cols = schema[entity]
        if f["timestamp"] not in cols or f["device"] not in cols:
            continue
        for logical, column in DISK_FREE_COLUMNS.items():
            if column in cols and (logical == "free_percent" or has_total):
                other = "free_space" if logical == "free_percent" else "free_percent"
                paste = (f"aternity:\n  entities:\n    disk_space: {entity}\n  fields:\n    disk_space:\n"
                         f"      timestamp: {f['timestamp']}\n      device: {f['device']}\n"
                         f"      {logical}: {column}\n      {other}: \"\"")
                return [Check("Aternity", "free disk space", False,
                              f"Free disk space is published in {entity} ({column}). Read it from there:",
                              paste=paste)]
    cols = set(DISK_FREE_COLUMNS.values())
    others = sorted(e for e, c in schema.items() if c & cols)
    if not others:
        return [Check("Aternity", "free disk space", None,
                      "No published data source has free disk space (" + ", ".join(sorted(cols))
                      + "), so nearly full disks are not checked.")]
    return [Check("Aternity", "free disk space", None,
                  "None of the data sources this tool reads has free disk space, so nearly full disks are "
                  "not checked. Published elsewhere (" + ", ".join(sorted(cols)) + "): " + ", ".join(others[:15])
                  + (f" (+{len(others) - 15} more)" if len(others) > 15 else "")
                  + ". To use one, its time and device columns are needed in src/uxcorrelate/config.py "
                  "(disk_space).")]


def _value_ranges(settings: Settings, client: AternityClient, schema: dict[str, set[str]]) -> list[Check]:
    """Min / median / max of numeric columns over the last day, next to their thresholds."""
    th = settings.thresholds
    limits = {
        ("activities", "response_time"): f"response_time_s {th.response_time_s}",
        ("activities", "cpu"): f"device_cpu {th.device_cpu}",
        ("activities", "memory"): f"device_memory {th.device_memory}",
        ("activities", "disk_queue"): f"disk_queue {th.disk_queue}",
        ("activities", "network_latency"): f"client_network_latency_ms {th.client_network_latency_ms}",
        ("disk_space", "free_percent"): f"free_disk_percent {th.free_disk_percent}",
        ("disk_space", "free_space"): f"free_disk_percent {th.free_disk_percent} of inventory.total_disk",
        ("app_usage", "uxi"): "none (UXI is shown as Aternity reports it)",
        ("boots", "duration"): "none (compared with medians; this shows the units)",
        ("top_processes", "cpu"): "none (shown as a percent, like the PC's CPU)",
        ("top_processes", "memory_bytes"): "none (shown in MB: bytes / 1048576)",
    }
    cfg = settings.aternity
    end = datetime.now(timezone.utc)
    checks = []
    for key in ("activities", "app_usage", "boots", "disk_space", "top_processes"):
        entity, fields = cfg.entities.get(key), cfg.fields.get(key, {})
        if entity not in schema or fields.get("timestamp") not in schema[entity]:
            continue
        flt = f"{fields['timestamp']} ge {odata_time(end - timedelta(days=1))}"
        try:
            rows = client.query(entity, flt, top=200)
        except ApiError as exc:
            checks.append(Check("Aternity", f"values in {entity}", False, f"Could not read rows: {exc}"))
            continue
        if not rows:
            checks.append(Check("Aternity", f"values in {entity}", None, "No rows in the last day."))
            continue
        kinds = Counter(str(r.get(fields.get("type", ""))) for r in rows if r.get(fields.get("type", "")))
        status = fields.get("status")
        if key == "activities" and status in schema[entity]:
            seen = Counter(str(r[status]) for r in rows if r.get(status))
            now = ", ".join(th.slow_status) or "not set (slow = over response_time_s)"
            checks.append(Check("Aternity", f"values {status}", None,
                                ("Activity status values seen: " + ", ".join(f"{k} ({n})" for k, n in seen.most_common())
                                 if seen else "No activity status values in the last day.")
                                + f". thresholds.slow_status: {now}."
                                + ("" if th.slow_status else " List the values that mean slow there.")))
        if key == "boots" and kinds:
            checks.append(Check("Aternity", f"values {fields['type']}", None,
                                "Measurement types seen: " + ", ".join(f"{k} ({n})" for k, n in kinds.most_common())
                                + ". Logon reports group by these names."))
        for (k, logical), limit in limits.items():
            column = fields.get(logical)
            if k != key or column not in schema[entity]:
                continue
            values = [v for v in (to_float(r.get(column)) for r in rows) if v is not None]
            if not values:
                checks.append(Check("Aternity", f"values {column}", None,
                                    f"No values in {len(rows)} rows of the last day: nothing is checked against "
                                    f"{limit}."))
            if values:
                checks.append(Check("Aternity", f"values {column}", None,
                                    f"min {min(values):g}, median {median(values):g}, max {max(values):g} "
                                    f"over {len(values)} rows; threshold {limit}. Check the units match."))
    return checks


def verify_aternity(settings: Settings, client: AternityClient) -> list[Check]:
    cfg = settings.aternity
    try:
        schema = parse_odata_metadata(client.http.request("GET", "/$metadata", headers={"Accept": "application/xml"}).text)
    except (ApiError, ET.ParseError) as exc:
        return [Check("Aternity", "connection", False, f"Could not read $metadata: {exc}",
                      "Check aternity.base_url, aternity.username and ATERNITY_PASSWORD "
                      "(the REST API access token).")]
    checks = [Check("Aternity", "connection", True,
                    f"Connected; the tenant publishes {len(schema)} data sources.")]
    checks += check_schema(settings, schema)

    # topology names must match Aternity spellings exactly
    act, f = cfg.entities.get("activities"), cfg.fields.get("activities", {})
    since = odata_time(datetime.now(timezone.utc) - timedelta(days=7))
    for kind, logical, names in (("Application", "application", settings.topology.applications),
                                 ("Location", "location", settings.topology.sites)):
        column = f.get(logical)
        if act not in schema or column not in schema[act]:
            continue
        for name in names:
            flt = f"{column} eq {odata_quote(name)} and {f['timestamp']} ge {since}"
            try:
                found = client.query(act, flt, top=1)
            except ApiError as exc:
                checks.append(Check("Aternity", f"topology: {name}", False, f"Lookup failed: {exc}"))
                continue
            checks.append(Check("Aternity", f"topology: {name}", bool(found),
                                f"{kind} '{name}' {'found' if found else 'not found'} in Aternity "
                                "activity of the last 7 days.",
                                "" if found else f"Spell it exactly as Aternity shows it ({column})."))
    for item, run in (("values", _value_ranges), ("health events", _health_events),
                      ("application crashes, hang time, UXI", _app_usage), ("start-up parts", _start_up_parts),
                      ("software change log", _change_log), ("VDI", _vdi),
                      ("remote display latency", _remote_display),
                      ("process data", lambda s, c, sc: _process_sources(c, sc)), ("fleet", _fleet),
                      ("overview", _overview)):
        checks += part(item, run, settings, client, schema, client=client)
    return checks


def _raw(row: dict, fields: dict, keys) -> str:
    """One row as 'key=value' for the configured columns, values exactly as Aternity sent them."""
    return ", ".join(f"{k}={row.get(fields[k])!r}" for k in keys if fields.get(k))


def _filled(rows: list[dict], fields: dict, keys) -> str:
    """How many rows have a value (not empty, not N/A) in each configured column."""
    return ", ".join(f"{k} {sum(1 for r in rows if r.get(fields[k]) not in (None, '', 'N/A'))}"
                     for k in keys if fields.get(k))


def _cut(value, n: int = 150):
    return value[:n] if isinstance(value, str) else value


def _health_events(settings: Settings, client: AternityClient, schema: dict[str, set[str]]) -> list[Check]:
    """How Aternity fills its health events: which kinds exist (crash, hang, ...),
    and for each, which of the columns behind "where it failed" have values."""
    cfg = settings.aternity
    entity, f = cfg.entities.get("health_events"), cfg.fields.get("health_events", {})
    if entity not in schema or not f.get("timestamp"):
        return []
    since = datetime.now(timezone.utc) - timedelta(days=7)
    try:
        rows = client.query(entity, f"{f['timestamp']} ge {odata_time(since)}", top=1000, raw=True)
    except ApiError as exc:
        return [Check("Aternity", "health events", None, f"Could not read them: {exc.reason or exc}")]
    kind = lambda r: f"{r.get(f.get('category', ''))} / {r.get(f.get('name', ''))}"  # noqa: E731
    kinds: dict[str, list] = {}
    for r in rows:
        kinds.setdefault(kind(r), []).append(r)
    where = ("application", "component", "component_version", "sub_component", "sub_component_version",
             "exception", "error", "details", "username")
    checks = [Check("Aternity", "health events", None,
                    f"{entity}, last 7 days: {len(rows)} row(s){' (first 1000)' if len(rows) == 1000 else ''}, "
                    f"{len(kinds)} kind(s) (category / name). Per kind: rows, then how many have each column filled:",
                    rows=[f"{k}: {len(rs)} row(s); {_filled(rs, f, where)}"
                          for k, rs in sorted(kinds.items(), key=lambda kv: -len(kv[1]))[:25]])]
    keys = ("timestamp", "application", "category", "name", "component", "component_version", "sub_component",
            "sub_component_version", "exception", "error")
    checks.append(Check("Aternity", "health events: one row per kind", None,
                        "Values exactly as Aternity sent them (details cut to 150 characters):",
                        rows=[_raw(rs[0], f, keys) + (f", details={_cut(rs[0].get(f['details']))!r}"
                                                       if f.get("details") else "")
                              for _, rs in sorted(kinds.items(), key=lambda kv: -len(kv[1]))[:12]]))
    return checks


def _app_usage(settings: Settings, client: AternityClient, schema: dict[str, set[str]]) -> list[Check]:
    """What the per-application crash count, hang time and UXI hold."""
    cfg = settings.aternity
    entity, f = cfg.entities.get("app_usage"), cfg.fields.get("app_usage", {})
    if entity not in schema or not f.get("timestamp"):
        return []
    since = datetime.now(timezone.utc) - timedelta(days=1)
    try:
        rows = client.query(entity, f"{f['timestamp']} ge {odata_time(since)}", top=1000, raw=True)
    except ApiError as exc:
        return [Check("Aternity", "application crashes, hang time, UXI", None, f"Could not read them: {exc.reason or exc}")]
    lines = []
    for k in ("crashes", "hang_time", "uxi"):
        if not f.get(k):
            continue
        vals = [v for v in (to_float(r.get(f[k])) for r in rows) if v is not None]
        nz = [v for v in vals if v]
        lines.append(f"{k} ({f[k]}): {len(vals)} row(s) with a value, {len(nz)} not zero"
                     + (f"; not zero: min {min(nz):g}, median {median(nz):g}, max {max(nz):g}" if nz else ""))
    hit = next((r for r in rows if any(to_float(r.get(f.get(k, ""))) for k in ("crashes", "hang_time"))), None)
    if hit:
        lines.append("A row with a crash or hang: " + _raw(hit, f, ("timestamp", "application", "crashes",
                                                                    "hang_time", "uxi")))
    return [Check("Aternity", "application crashes, hang time, UXI", None,
                  f"{entity}, last day: {len(rows)} row(s){' (first 1000)' if len(rows) == 1000 else ''}:",
                  rows=lines)]


def _start_up_parts(settings: Settings, client: AternityClient, schema: dict[str, set[str]]) -> list[Check]:
    """How Aternity fills the start-up parts: are there parts for the slowest
    start-up of the last day, and under which type names?"""
    cfg = settings.aternity
    be, ce = cfg.entities.get("boots"), cfg.entities.get("boot_components")
    bf, cf = cfg.fields.get("boots", {}), cfg.fields.get("boot_components", {})
    if be not in schema or ce not in schema or not bf.get("duration") or not cf.get("device"):
        return []
    end = datetime.now(timezone.utc)
    since = end - timedelta(days=1)
    try:
        boots = client.query(be, f"{bf['timestamp']} ge {odata_time(since)}", top=500, raw=True)
        parts = client.query(ce, f"{cf['timestamp']} ge {odata_time(since)}", top=500, raw=True)
    except ApiError as exc:
        return [Check("Aternity", "start-up parts", None, f"Could not read start-up rows: {exc.reason or exc}")]
    types = Counter(str(r.get(cf.get("type", ""))) for r in parts)
    slow = sum(1 for r in parts if (to_float(r.get(cf.get("degradation", ""))) or 0) > 0)
    checks = [Check("Aternity", "start-up parts", None,
                    f"{ce}, last day: {len(parts)} row(s){' (first 500)' if len(parts) == 500 else ''} on "
                    f"{len({r.get(cf['device']) for r in parts})} PC(s), {slow} longer than normal. Types: "
                    + (", ".join(f"{k} ({n})" for k, n in types.most_common()) or "none")
                    + ". Start-up types in " + be + ": "
                    + (", ".join(f"{k} ({n})" for k, n in Counter(str(r.get(bf.get("type", ""))) for r in boots)
                                 .most_common()) or "none") + ".")]
    timed = [r for r in boots if to_float(r.get(bf["duration"])) is not None]
    if not timed:
        return checks
    top = max(timed, key=lambda r: to_float(r.get(bf["duration"])))
    dev = str(top.get(bf["device"]))
    since = since - timedelta(hours=2)
    mark = len(client.warnings)  # cut short (max_pages), "All N rows" is not all of them
    try:  # every row of that PC in the window, put in time order here
        mine_b = client.query(be, f"{bf['timestamp']} ge {odata_time(since)} and {bf['device']} eq {odata_quote(dev)}",
                              select=[bf[k] for k in ("timestamp", "started", "type", "duration") if bf.get(k)], raw=True)
        mine_c = client.query(ce, f"{cf['timestamp']} ge {odata_time(since)} and {cf['device']} eq {odata_quote(dev)}",
                              select=[cf[k] for k in ("timestamp", "type", "degradation") if cf.get(k)], raw=True)
    except ApiError as exc:
        checks.append(Check("Aternity", "slowest start-up and its parts", None,
                            f"Could not read that PC's rows: {exc.reason or exc}"))
        return checks
    order = lambda r, f: str(r.get(f["timestamp"]))  # noqa: E731
    every = "All" if len(client.warnings) == mark else "Not read in full: the first"
    checks.append(Check("Aternity", "slowest start-up's PC: its start-ups", None,
                        f"Slowest start-up read: {_raw(top, bf, ('timestamp', 'started', 'device', 'type', 'duration'))}. "
                        f"{every} {len(mine_b)} start-up row(s) of that PC since {odata_time(since)}, in time order:",
                        rows=[_raw(r, bf, ("timestamp", "started", "type", "duration"))
                              for r in sorted(mine_b, key=lambda r: order(r, bf))[:20]]))
    groups: dict[str, list] = {}
    for r in sorted(mine_c, key=lambda r: order(r, cf)):
        groups.setdefault(order(r, cf), []).append(r)
    checks.append(Check("Aternity", "slowest start-up's PC: its parts", None,
                        f"{every} {len(mine_c)} parts row(s) of that PC since {odata_time(since)}, grouped by "
                        f"{cf['timestamp']} ({len(groups)} different value(s)), in time order:",
                        rows=[f"{t}: {len(rs)} row(s), {sum(1 for r in rs if (to_float(r.get(cf.get('degradation', ''))) or 0) > 0)}"
                              " longer than normal; types: " + ", ".join(
                                  f"{k} ({n})" for k, n in Counter(str(r.get(cf.get("type", ""))) for r in rs).most_common())
                              for t, rs in list(groups.items())[:20]]))
    return checks


def _change_log(settings: Settings, client: AternityClient, schema: dict[str, set[str]]) -> list[Check]:
    """How Aternity fills the software change log: change types, and what the
    version columns hold for each."""
    cfg = settings.aternity
    entity, f = cfg.entities.get("software_changes"), cfg.fields.get("software_changes", {})
    if entity not in schema or not f.get("timestamp"):
        return []
    since = datetime.now(timezone.utc) - timedelta(days=14)
    try:
        rows = client.query(entity, f"{f['timestamp']} ge {odata_time(since)}", top=300, raw=True)
    except ApiError as exc:
        return [Check("Aternity", "software change log", None, f"Could not read it: {exc.reason or exc}")]
    kinds = Counter(str(r.get(f.get("change", ""))) for r in rows)
    sample = {}
    for r in rows:
        sample.setdefault(str(r.get(f.get("change", ""))), r)
    others = sorted(c for c in schema[entity] if any(w in c for w in ("VERSION", "CHANGE", "TYPE", "ACTION")))
    # does one change show up as two rows (e.g. a removal and an install) of the same
    # software on the same PC, and at the same second?
    key = lambda r: (r.get(f.get("device", "")), r.get(f.get("name", "")))  # noqa: E731
    by_sw: dict[tuple, list] = {}
    for r in rows:
        by_sw.setdefault(key(r), []).append(r)
    same, hour, alone = Counter(), Counter(), Counter()
    for r in rows:
        t, kind = parse_time(r.get(f["timestamp"])), str(r.get(f.get("change", "")))
        other = [o for o in by_sw[key(r)] if str(o.get(f.get("change", ""))) != kind]
        gaps = [abs((parse_time(o.get(f["timestamp"])) - t).total_seconds()) for o in other
                if t and parse_time(o.get(f["timestamp"]))]
        (same if gaps and min(gaps) == 0 else hour if gaps and min(gaps) <= 3600 else alone)[kind] += 1
    pairs = ("Rows with a row of another change type for the same software on the same PC: at the same second: "
             + (", ".join(f"{k} {n}" for k, n in same.most_common()) or "none")
             + "; within an hour: " + (", ".join(f"{k} {n}" for k, n in hour.most_common()) or "none")
             + "; none: " + (", ".join(f"{k} {n}" for k, n in alone.most_common()) or "none") + ".")
    out = [Check("Aternity", "software change log", None,
                 f"{entity}, last 14 days: {len(rows)} row(s){' (first 300)' if len(rows) == 300 else ''}. "
                 "Change types: " + (", ".join(f"{k} ({n})" for k, n in kinds.most_common()) or "none")
                 + ". Its version/change/type columns: " + ", ".join(others) + ". " + pairs + " One row per change type:",
                 rows=[_raw(r, f, ("timestamp", "name", "change", "version", "version_before")) for r in sample.values()])]
    # Is a row with no other half at the same second a real removal (or install), or
    # is its other half at another time? The first rows mix every PC in a short span,
    # so look at whole PCs: each PC's full 14 days.
    devices = list(dict.fromkeys(r.get(f["device"]) for r, _ in _unpaired(rows, f) if r.get(f.get("device", ""))))
    for dev in devices[:3]:
        try:
            mine = client.query(entity, f"{f['timestamp']} ge {odata_time(since)} and "
                                f"{f['device']} eq {odata_quote(str(dev))}", top=1000, raw=True)
        except ApiError as exc:
            out.append(Check("Aternity", f"software change log of {dev}", None, f"Could not read it: {exc.reason or exc}"))
            continue
        lone = _unpaired(mine, f)
        gaps = Counter("none in 14 days" if near is None else "within 10 min" if near[0] <= 600
                       else "within a day" if near[0] <= 86400 else "more than a day apart" for _, near in lone)
        out.append(Check(
            "Aternity", f"software change log of {dev}", None,
            f"All its rows of the last 14 days: {len(mine)}{' (first 1000)' if len(mine) == 1000 else ''}; "
            f"{len(lone)} without a row of another change type for the same software at the same second. "
            "Their nearest other change of that software: " + (", ".join(f"{k} {n}" for k, n in gaps.most_common())
                                                               or "-") + ". The first 6:",
            rows=[_raw(r, f, ("timestamp", "name", "change", "version"))
                  + ("  ->  none in 14 days" if near is None else
                     f"  ->  {near[0] / 60:.0f} min apart: " + _raw(near[1], f, ("timestamp", "change", "version")))
                  for r, near in lone[:6]]))
        out += _put_backs(settings, client, schema, str(dev), lone)
    return out


def _put_backs(settings: Settings, client: AternityClient, schema: dict[str, set[str]], dev: str,
               lone: list[tuple]) -> list[Check]:
    """A software removed and put back at the same version, further apart than an
    update: did the PC start up then, with which image build, and did other PCs
    have change-log rows in the same minute (an image refresh or a pushed change)?"""
    cfg = settings.aternity
    f, bf = cfg.fields.get("software_changes", {}), cfg.fields.get("boots", {})
    gap = SOFTWARE_UPDATE_GAP_MIN * 60
    pairs = [(r, near[1]) for r, near in lone if near and near[0] > gap
             and r.get(f.get("version", "")) == near[1].get(f.get("version", ""))
             and str(r.get(f["timestamp"])) < str(near[1].get(f["timestamp"]))]
    if not pairs:
        return []
    be, since = cfg.entities.get("boots"), datetime.now(timezone.utc) - timedelta(days=15)
    image = VDI_COLUMNS["boots"]["image_build"]
    boots, lines = [], []
    if be in schema and bf.get("device") and bf.get("timestamp"):
        cols = [bf[k] for k in ("timestamp", "started", "type") if bf.get(k)] + ([image] if image in schema[be] else [])
        try:
            boots = client.query(be, f"{bf['timestamp']} ge {odata_time(since)} and {bf['device']} eq {odata_quote(dev)}",
                                 select=cols, top=1000, raw=True)
        except ApiError as exc:
            lines.append(f"Its start-ups could not be read: {exc.reason or exc}")
    starts = [(parse_time(r.get(bf.get("started", ""))) or parse_time(r.get(bf["timestamp"])), r) for r in boots]
    starts = [(t, r) for t, r in starts if t]

    def nearest(t):
        if not t or not starts:
            return "no start-up in 15 days"
        d, r = min((((t - b).total_seconds(), r) for b, r in starts), key=lambda x: abs(x[0]))
        return f"nearest start-up {abs(d) / 60:.0f} min {'before' if d >= 0 else 'after'} ({r.get(bf.get('type', ''))!r})"

    for r, back in pairs[:4]:
        t1, t2 = parse_time(r.get(f["timestamp"])), parse_time(back.get(f["timestamp"]))
        lines.append(f"{r.get(f.get('name', ''))!r} {r.get(f.get('version', ''))!r}: "
                     f"{r.get(f.get('change', ''))} {r.get(f['timestamp'])}, {nearest(t1)}; "
                     f"{back.get(f.get('change', ''))} {back.get(f['timestamp'])}, {nearest(t2)}")
    if image in (schema.get(be) or set()):
        seen: dict[str, list] = {}
        for t, b in sorted(starts, key=lambda x: x[0]):
            seen.setdefault(str(b.get(image)), []).append(t)
        lines.append(f"Image builds ({image}) in its {len(starts)} start-ups: " + "; ".join(
            f"{k!r} {len(ts)}x, {ts[0]:%b %d %H:%M} to {ts[-1]:%b %d %H:%M}" for k, ts in seen.items()))
    # the same minute on other PCs
    t = parse_time(pairs[0][0].get(f["timestamp"]))
    if t:
        entity = cfg.entities["software_changes"]
        try:
            near = client.query(entity, f"{f['timestamp']} ge {odata_time(t - timedelta(minutes=1))} and "
                                f"{f['timestamp']} le {odata_time(t + timedelta(minutes=1))}",
                                select=[f["timestamp"], f["device"], f["name"]], top=5000, raw=True)
            pcs = {str(x.get(f["device"])) for x in near} - {dev}
            same = {str(x.get(f["device"])) for x in near if x.get(f["name"]) == pairs[0][0].get(f["name"])} - {dev}
            lines.append(f"Within 1 min of {pairs[0][0].get(f['timestamp'])}: {len(pcs)} other PC(s) have change-log "
                         f"rows, {len(same)} of them for {pairs[0][0].get(f['name'])!r}"
                         + (" (first 5000 rows)" if len(near) == 5000 else "") + ".")
        except ApiError as exc:
            lines.append(f"Other PCs at that minute could not be read: {exc.reason or exc}")
    return [Check("Aternity", f"put-backs on {dev}", None,
                  f"{len(pairs)} software removed and put back at the same version more than "
                  f"{SOFTWARE_UPDATE_GAP_MIN} min later. The first {min(4, len(pairs))}, each time with "
                  "the PC's nearest start-up:", rows=lines)]


def _values(rows: list[dict], column: str, n: int = 8) -> str:
    """The values of one column as sent, most common first."""
    c = Counter(repr(r.get(column)) for r in rows)
    return ", ".join(f"{k} {v}" for k, v in c.most_common(n)) + (f" (+{len(c) - n} more)" if len(c) > n else "")


def _spread(rows: list[dict], column: str) -> str:
    vals = [v for v in (to_float(r.get(column)) for r in rows) if v is not None]
    return (f"{len(vals)} with a value; min {min(vals):g}, median {median(vals):g}, max {max(vals):g}"
            if vals else "no values")


def _vdi(settings: Settings, client: AternityClient, schema: dict[str, set[str]]) -> list[Check]:
    """Virtual desktops: which VDI and desktop-management columns are published and
    how they are filled, and whether a user keeps one desktop (persistent) or gets
    another each time (pooled)."""
    cfg = settings.aternity
    out, have = [], {}
    for key, cols in VDI_COLUMNS.items():
        entity = cfg.entities.get(key)
        if entity not in schema:
            continue
        have[key] = {k: c for k, c in cols.items() if c in schema[entity]}
        gone = [c for c in cols.values() if c not in schema[entity]]
        out.append(Check("Aternity", f"VDI columns in {entity}", None,
                         "Published: " + (", ".join(have[key].values()) or "none")
                         + (". Not published: " + ", ".join(gone) if gone else "") + "."))
    end = datetime.now(timezone.utc)
    act, f = cfg.entities.get("activities"), cfg.fields.get("activities", {})
    vdi = have.get("activities", {})
    if vdi and f.get("timestamp"):
        try:
            rows = client.query(act, f"{f['timestamp']} ge {odata_time(end - timedelta(days=1))}", top=1000,
                                select=[f[k] for k in ("timestamp", "username", "device")] + list(vdi.values()), raw=True)
        except ApiError as exc:
            return out + [Check("Aternity", "VDI values", None, f"Could not read them: {exc.reason or exc}")]
        lines = [f"{k} ({c}): " + (_spread(rows, c) if k == "display_latency" else _values(rows, c))
                 for k, c in vdi.items()]
        out.append(Check("Aternity", f"VDI values in {act}", None,
                         f"Last day: {len(rows)} row(s){' (first 1000)' if len(rows) == 1000 else ''} on "
                         f"{len({r.get(f['device']) for r in rows})} PC(s). Values as sent, most common first:",
                         rows=lines))
        # one user per kind of desktop (each VIRTUALIZATION value): their PCs over 14 days,
        # and the users of that PC
        kind = vdi.get("virtualization")
        picks: dict[str, dict] = {}
        for r in rows:
            if r.get(f["username"]) and r.get(f["device"]):
                picks.setdefault(repr(r.get(kind)) if kind else "", r)
        since = odata_time(end - timedelta(days=14))
        lines = []
        for k, r in list(picks.items())[:3]:
            user, dev = str(r[f["username"]]), str(r[f["device"]])
            try:
                pcs = client.query(act, f"{f['timestamp']} ge {since} and {f['username']} eq {odata_quote(user)}",
                                   select=[f["device"]], top=5000, raw=True)
                users = client.query(act, f"{f['timestamp']} ge {since} and {f['device']} eq {odata_quote(dev)}",
                                     select=[f["username"]], top=5000, raw=True)
            except ApiError as exc:
                lines.append(f"{user}: could not read: {exc.reason or exc}")
                continue
            cut = lambda x: " (first 5000 rows)" if len(x) == 5000 else ""  # noqa: E731
            lines.append(f"{kind} {k}: user {user} worked on {len({x.get(f['device']) for x in pcs})} PC(s) in "
                         f"14 days ({_values(pcs, f['device'], 4)}){cut(pcs)}; PC {dev} was used by "
                         f"{len({x.get(f['username']) for x in users})} user(s){cut(users)}.")
        if lines:
            out.append(Check("Aternity", "one desktop per user, or pooled?", None,
                             "One user per kind of desktop seen above, their last 14 days:", rows=lines))
    inv, fi = cfg.entities.get("inventory"), cfg.fields.get("inventory", {})
    mgmt = have.get("inventory", {})
    if mgmt and fi.get("device"):
        try:
            rows = client.query(inv, None, top=1000, select=[fi["device"]] + list(mgmt.values()), raw=True)
        except ApiError as exc:
            return out + [Check("Aternity", f"management values in {inv}", None, f"Could not read them: {exc.reason or exc}")]
        out.append(Check("Aternity", f"management values in {inv}", None,
                         f"{len(rows)} device(s){' (first 1000)' if len(rows) == 1000 else ''}. Values as sent:",
                         rows=[f"{k} ({c}): {_values(rows, c)}" for k, c in mgmt.items()]))
    return out


def _remote_display(settings: Settings, client: AternityClient, schema: dict[str, set[str]]) -> list[Check]:
    """How the remote display latency source is filled (the leg from the user's
    own device to the virtual desktop)."""
    cfg = settings.aternity
    entity, f = cfg.entities.get("remote_display"), cfg.fields.get("remote_display", {})
    if entity not in schema or f.get("timestamp") not in schema[entity]:
        return []
    cols = {k: c for k, c in f.items() if c in schema[entity]}
    try:
        rows = client.query(entity, f"{f['timestamp']} ge {odata_time(datetime.now(timezone.utc) - timedelta(days=1))}",
                            top=1000, select=list(cols.values()), raw=True)
    except ApiError as exc:
        return [Check("Aternity", "remote display latency", None, f"Could not read it: {exc.reason or exc}")]
    lines = [f"{k} ({c}): " + (_spread(rows, c) if k == "latency" else
                               f"{len({r.get(c) for r in rows} - {None, '', 'N/A'})} different" if k in ("device", "username", "client_device")
                               else _values(rows, c, 10))
             for k, c in cols.items() if k != "timestamp"]
    if rows:
        lines.append("One row: " + _raw(rows[0], f, list(cols)))
    return [Check("Aternity", "remote display latency", None,
                  f"{entity}, last day: {len(rows)} row(s){' (first 1000)' if len(rows) == 1000 else ''}. "
                  "Values as sent, most common first:", rows=lines)]


def _process_sources(client: AternityClient, schema: dict[str, set[str]]) -> list[Check]:
    """Every published data source with a process column: which could tell the
    busiest processes on a PC, and does it have rows?"""
    found = sorted(e for e, cols in schema.items() if PROCESS_COLUMN in cols)
    lines = []
    for e in found[:10]:
        t = next((c for c in TIME_COLUMNS if c in schema[e]), None)
        has = "DEVICE_NAME" in schema[e]
        n = "-"
        if t:
            try:
                n = "yes" if client.query(e, f"{t} ge {odata_time(datetime.now(timezone.utc) - timedelta(days=1))}",
                                          top=1, select=[t], raw=True) else "none"
            except ApiError as exc:
                n = f"could not read ({exc.reason or exc})"
        cpu = sorted(c for c in schema[e] if c.startswith("PRC_") and any(w in c for w in ("CPU", "MEMORY", "IO_")))
        lines.append(f"{e}: time column {t or 'none'}, device column {'yes' if has else 'no'}, rows in the last "
                     f"day: {n}; CPU/memory/IO columns: {', '.join(cpu) or 'none'}")
    return [Check("Aternity", "process data", None,
                  f"Published data sources with {PROCESS_COLUMN}: {len(found)}" + (":" if found else
                  ". No source can tell which process used the CPU, memory or disk."), rows=lines)]


FLEET_DAYS = 21  # failures per day, and hangs against updates
LOG_DAYS = 28  # change log rows read: a PC's earliest row of a version is when it arrived
ROWS_PER_READ = 50000
FLEET_DAY_ROWS = 20000  # the last day's activity read for PCs and users


def _fleet(settings: Settings, client: AternityClient, schema: dict[str, set[str]]) -> list[Check]:
    """The whole fleet, to read an issue's "who else" and "what changed": how many PCs
    and users there are, how far back the data goes, when the widest failures began,
    how software reaches the PCs, whether the log's time is when it happened, and
    whether hangs changed on the PCs an update reached."""
    now = datetime.now(timezone.utc)
    log = _software_log(settings, client, schema, now)
    virtual = _virtual_pcs(settings, client, schema, now)
    out: list[Check] = []
    for item, run, more in (("fleet: how many PCs, how far back", _fleet_size, ()),
                            ("fleet: widest failures", _widest_failures, ()),
                            ("fleet: failures per day", _failures_per_day, ()),
                            ("fleet: how software arrives", _rollouts, (log, virtual)),
                            ("fleet: hangs against updates", _hangs_and_updates, (log,)),
                            ("fleet: actions right after a start-up", _after_start_up, ()),
                            ("fleet: where users sit", _where_users_sit, ())):
        out += part(item, run, settings, client, schema, now, *more, client=client)
    return out


def _pieces(now: datetime, days: int) -> list[tuple[datetime, datetime]]:
    """A week at a time, oldest first: one read of all PCs would stop at max_pages."""
    out = []
    for back in range(days, 0, -7):
        out.append((now - timedelta(days=back), now - timedelta(days=max(back - 7, 0))))
    return out


def _between(column: str, start: datetime, end: datetime) -> str:
    return f"{column} ge {odata_time(start)} and {column} lt {odata_time(end)}"


def _per_day(items) -> str:
    """(time, device) pairs as PCs per day, days in config.yaml's timezone (as the page's: a UTC
    day put a New York evening on the next day)."""
    days: dict = {}
    for t, dev in items:
        days.setdefault(local_date(t), set()).add(dev)
    return ", ".join(f"{d.strftime('%b %d')} {len(p)}" for d, p in sorted(days.items()))


def _cut_short(client, mark: int) -> list[str]:
    return [f"PARTIAL: {w}" for w in dict.fromkeys(client.warnings[mark:])]


def _limit(rows, top: int | None) -> list[str]:
    """A read that stopped at the check's own row limit: Aternity says nothing then, and the
    counts read as the whole list (verify --software's programs and installs)."""
    return [f"PARTIAL: stopped at the check's limit of {top:,} rows: the counts are at least these"] \
        if top and rows is not None and len(rows) >= top else []


def _virtual_pcs(settings, client, schema, now) -> dict:
    """PC -> virtual or not, from the last 2 days' activity."""
    act, a = settings.aternity.entities.get("activities"), settings.aternity.fields.get("activities", {})
    column = VDI_COLUMNS["activities"]["virtualization"]
    if act not in schema or column not in schema[act] or not a.get("device"):
        return {}
    try:
        rows = client.query(act, f"{a['timestamp']} ge {odata_time(now - timedelta(days=2))}",
                            select=[a["device"], column], top=ROWS_PER_READ)
    except ApiError:
        return {}
    return {r.get(a["device"]): is_virtual(r.get(column)) for r in rows}


def _software_log(settings, client, schema, now) -> dict:
    """All PCs' change log of LOG_DAYS. "arrived": (name, version) -> PC -> its earliest
    row; "seen": (PC, version) -> the times of those rows; "minutes": PC -> minutes."""
    cfg = settings.aternity
    ent, f = cfg.entities.get("software_changes"), cfg.fields.get("software_changes", {})
    out = {"arrived": {}, "seen": {}, "minutes": {}, "rows": 0, "full": 0, "error": None}
    if ent not in schema or not f.get("device"):
        return out
    for start, end in _pieces(now, LOG_DAYS):
        try:
            rows = client.query(ent, _between(f["timestamp"], start, end),
                                select=[c for c in f.values() if c], top=ROWS_PER_READ)
        except ApiError as exc:
            out["error"] = exc.short()
            continue
        out["rows"] += len(rows)
        out["full"] += len(rows) >= ROWS_PER_READ
        for r in rows:
            t = parse_time(r.get(f["timestamp"]))
            if t is None:
                continue
            dev, version = r.get(f["device"]), r.get(f["version"])
            out["minutes"].setdefault(dev, []).append(t.replace(second=0, microsecond=0))
            if r.get(f.get("change", "")) not in SOFTWARE_REMOVED and version:
                pcs = out["arrived"].setdefault((r.get(f["name"]), version), {})
                pcs[dev] = min(t, pcs.get(dev, t))
                out["seen"].setdefault((dev, version), []).append(t)
    return out


def _fleet_size(settings, client, schema, now) -> list[Check]:
    cfg, rows = settings.aternity, []
    inv, f = cfg.entities.get("inventory"), cfg.fields.get("inventory", {})
    if inv in schema and f.get("device"):
        try:
            pcs = client.query(inv, select=[f["device"]])
            rows.append(f"PCs in the inventory: {len({r.get(f['device']) for r in pcs})}")
        except ApiError as exc:
            rows.append(f"inventory: {exc.short()}")
    act, a = cfg.entities.get("activities"), cfg.fields.get("activities", {})
    if act in schema and a.get("device") and a.get("username"):
        try:
            day = client.query(act, f"{a['timestamp']} ge {odata_time(now - timedelta(days=1))}",
                               select=[a["device"], a["username"]], top=FLEET_DAY_ROWS)
            # stopped at its own limit (a live day is ~250,000 rows), the PCs and users are of those rows only
            rows.append(f"last day's activity ({len(day):,} rows read{_first(day, FLEET_DAY_ROWS)}): "
                        f"{len({r.get(a['device']) for r in day})} PCs, {len({r.get(a['username']) for r in day})} users"
                        + (" in those rows, not the whole day" if len(day) >= FLEET_DAY_ROWS else ""))
        except ApiError as exc:
            rows.append(f"activities: {exc.short()}")
    # how far back: one row in a day of that many days ago ("error": the read failed)
    for key in ("health_events", "activities", "software_changes", "app_usage"):
        ent, ts = cfg.entities.get(key), cfg.fields.get(key, {}).get("timestamp")
        if ent not in schema or not ts:
            continue
        back = []
        for days in (3, 7, 10, 13, 14, 30, 60, 90):
            start = now - timedelta(days=days)
            try:
                hit = client.query(ent, _between(ts, start, start + timedelta(days=1)), select=[ts], top=1)
                back.append(f"{days}d {'yes' if hit else 'no'}")
            except ApiError:
                back.append(f"{days}d error")
        rows.append(f"{ent} has rows: {', '.join(back)}")
    return [Check("Aternity", "fleet: how many PCs, how far back", None, "What \"N other PCs of M\" and "
                  f"\"since when\" rest on. {_days_note(settings)}", rows=rows)]


def _widest_failures(settings, client, schema, now) -> list[Check]:
    """The failures on the most PCs in the last 2 days: PCs and users per day over 14 days."""
    ent = settings.aternity.entities.get("health_events")
    f = settings.aternity.fields.get("health_events", {})
    if ent not in schema or not f.get("device"):
        return []
    def events(read):
        """Its events, and whether the read was whole: a failed read is no events (_optional),
        and "0 PCs" on a day that could not be read had read as "not yet then"."""
        mark = len(client.warnings)
        got = read()
        return got, len(client.warnings) == mark

    recent, whole = events(lambda: client._events(f"{f['timestamp']} ge {odata_time(now - timedelta(days=2))}",
                                                  "health events of all PCs", client.EVERYWHERE))
    by: dict[tuple, set] = {}
    for e in recent:
        by.setdefault((e.name or e.category, e.component, e.sub_component), set()).add(e.device)
    rows = [f"last 2 days: {len(recent)} events on {len({e.device for e in recent})} PCs"
            + ("" if whole else " (not read in full: at least these)")]
    for (name, comp, sub), pcs in sorted(by.items(), key=lambda kv: -len(kv[1]))[:5]:
        rows.append(f"{name}: {comp}{f' / {sub}' if sub else ''}: {len(pcs)} PCs")
        if not comp:
            continue
        old, whole = events(lambda: client.component_health_events(comp, now - timedelta(days=14), now))
        old = [e for e in old if (e.name or e.category) == name and e.sub_component == sub]
        rows.append(f"  {len({e.device for e in old})} PCs, {len({e.username for e in old if e.username})} users in 14 days"
                    + ("" if whole else " (not read in full: at least these)")
                    + f"; versions {dict(Counter(e.component_version for e in old).most_common(3))}")
        rows.append("  PCs per day: " + _per_day((e.timestamp, e.device) for e in old))
        back = []  # when it began: one day each, the same weekday, so the numbers compare
        for weeks in (4, 8, 12, 16, 26):
            start = now - timedelta(days=1, weeks=weeks)
            got, whole = events(lambda: client.component_health_events(comp, start, start + timedelta(days=1)))
            same = {e.device for e in got if (e.name or e.category) == name and e.sub_component == sub}
            back.append(f"{day(start)} {len(same) if whole else 'not read'}")
        rows.append("  further back, same weekday: " + ", ".join(back))
    return [Check("Aternity", "fleet: widest failures", None, "When each began, and PCs against users.", rows=rows)]


def _failures_per_day(settings, client, schema, now) -> list[Check]:
    """Every kind of health event, and the hangs by program, per day: did anything step up?"""
    ent = settings.aternity.entities.get("health_events")
    f = settings.aternity.fields.get("health_events", {})
    if ent not in schema or not f.get("device"):
        return []
    mark, events = len(client.warnings), []
    for start, end in _pieces(now, FLEET_DAYS):
        events += client._events(_between(f["timestamp"], start, end), "health events of all PCs", client.EVERYWHERE)
    kinds: dict = {}
    hangs: dict = {}
    for e in events:
        kinds.setdefault(e.name or e.category, []).append(e)
        if "hang" in f"{e.category} {e.name}".lower():
            hangs.setdefault(e.application or _label_off(e.component), []).append(e)
    rows = [f"{FLEET_DAYS} days: {len(events)} events on {len({e.device for e in events})} PCs"]
    wide = lambda group: -len({e.device for e in group[1]})  # noqa: E731
    for kind, group in sorted(kinds.items(), key=wide)[:8]:
        rows.append(f"{kind}: {len(group)} events, {len({e.device for e in group})} PCs")
        rows.append("  PCs per day: " + _per_day((e.timestamp, e.device) for e in group))
    for program, group in sorted(hangs.items(), key=wide)[:5]:
        rows.append(f"hang, {program}: {len(group)} events, {len({e.device for e in group})} PCs")
        rows.append("  PCs per day: " + _per_day((e.timestamp, e.device) for e in group))
    if not hangs:
        rows.append("no event of these days is a hang")
    return [Check("Aternity", "fleet: failures per day", None, "Did anything step up, and when?",
                  rows=rows + _cut_short(client, mark))]


def _rollouts(settings, client, schema, now, log, virtual) -> list[Check]:
    """How software reaches the PCs: per PC, in how many separate minutes; per update, on how
    many PCs (virtual desktops and physical PCs) and over how long. And is the log's time
    real? Failures already running a version before the PC's earliest row of it."""
    cfg = settings.aternity
    if cfg.entities.get("software_changes") not in schema or not cfg.fields.get("software_changes", {}).get("device"):
        return []
    if log["error"] and not log["rows"]:
        return [Check("Aternity", "fleet: how software arrives", None, f"Could not read it: {log['error']}")]
    rows = [f"{log['rows']} rows read over {LOG_DAYS} days"]
    if log["full"] or log["error"]:
        rows.append(f"PARTIAL: {log['full']} of the reads hit {ROWS_PER_READ} rows"
                    + (f"; {log['error']}" if log["error"] else ""))
    if log["minutes"]:
        minutes = [len(set(v)) for v in log["minutes"].values()]
        busiest = [Counter(v).most_common(1)[0][1] for v in log["minutes"].values()]
        rows.append(f"{len(minutes)} PCs with changes; separate minutes per PC: median {median(minutes):g}, "
                    f"max {max(minutes)}; most rows in one minute: median {median(busiest):g}, max {max(busiest)}")
    kind = lambda dev: {True: "virtual", False: "physical"}.get(virtual.get(dev), "not known")  # noqa: E731
    for (name, version), pcs in sorted(log["arrived"].items(), key=lambda kv: -len(kv[1]))[:8]:
        t = sorted(pcs.values())
        rows.append(f"{name} {version}: {len(pcs)} PCs, {clock(t[0])} to {clock(t[-1])}"
                    f", busiest day {Counter(day(x) for x in t).most_common(1)[0]}, "
                    f"{dict(Counter(kind(d) for d in pcs))}")
    # a failing process at a version the log shows arriving on that PC: before or after?
    h = cfg.fields.get("health_events", {})
    if h.get("device"):
        events = client._events(f"{h['timestamp']} ge {odata_time(now - timedelta(days=7))}", "health events of all PCs",
                                client.EVERYWHERE)
        seen: dict = {}
        for e in events:
            for v in (e.component_version, e.sub_component_version):
                times = log["seen"].get((e.device, _label_off(v)))
                if times:
                    early = e.timestamp < min(times)
                    gap = "" if not early else "under a day" if min(times) - e.timestamp < timedelta(days=1) else "longer"
                    seen.setdefault(kind(e.device), Counter())["before: " + gap if early else "after it"] += 1
        rows.append(f"failures at a version, against the PC's earliest row of it in {LOG_DAYS} days:")
        rows += [f"  {k}: {dict(c)}" for k, c in sorted(seen.items())] or ["  none"]
        twice = sum(len(t) > 1 for t in log["seen"].values())
        rows.append(f"PC and version pairs logged more than once: {twice} of {len(log['seen'])}")
    return [Check("Aternity", "fleet: how software arrives", None, "One image update, or one by one? "
                  "Is the log's time when it happened?", rows=rows)]


def _rate(hangs: dict, pcs, split, start, end) -> tuple[float, float] | None:
    """Rows per 100 PC-days before and after each PC's own time."""
    rows, days = [0, 0], [0.0, 0.0]
    for dev in pcs:
        t = split(dev)
        if not start < t < end:
            continue
        days[0] += (t - start).total_seconds() / 86400
        days[1] += (end - t).total_seconds() / 86400
        for when in hangs.get(dev, ()):
            rows[when >= t] += 1
    return None if not all(days) else (round(rows[0] * 100 / days[0], 1), round(rows[1] * 100 / days[1], 1))


def _hangs_and_updates(settings, client, schema, now, log) -> list[Check]:
    """App usage hangs and crashes per day, and whether hangs changed on the PCs an update
    reached, next to the PCs it did not reach (split at the update's middle day)."""
    ent, f = settings.aternity.entities.get("app_usage"), settings.aternity.fields.get("app_usage", {})
    if ent not in schema or not f.get("hang_time") or not f.get("device"):
        return []
    select, usage, rows = [f[k] for k in ("timestamp", "device", "application", "crashes", "hang_time") if f.get(k)], [], []
    mark = len(client.warnings)
    for start, end in _pieces(now, 14):
        when = _between(f["timestamp"], start, end)
        try:
            read = client.query(ent, f"{when} and ({f['hang_time']} gt 0 or {f['crashes']} gt 0)", select=select,
                                top=ROWS_PER_READ)
        except ApiError as exc:
            rows.append(f"read of hangs only refused ({exc.short()}): reading all rows")
            try:
                read = client.query(ent, when, select=select, top=ROWS_PER_READ)
            except ApiError as again:
                rows.append(f"could not read it: {again.short()}")
                continue
        rows.append(f"{day(start)} to {day(end)}: {len(read)} rows{_first(read, ROWS_PER_READ)}")
        usage += read
    by: dict = {"hang": {}, "crash": {}}
    for r in usage:
        t = parse_time(r.get(f["timestamp"]))
        if t is None:
            continue
        for kind, col in (("hang", "hang_time"), ("crash", "crashes")):
            if (to_float(r.get(f[col])) or 0) > 0:
                by[kind].setdefault(r.get(f["application"]), []).append((t, r.get(f["device"])))
    for kind, apps in by.items():
        for app, items in sorted(apps.items(), key=lambda kv: -len({d for _, d in kv[1]}))[:6]:
            rows.append(f"{kind}, {app}: {len(items)} rows, {len({d for _, d in items})} PCs")
            rows.append("  PCs per day: " + _per_day(items))
    everything = [t for items in by["hang"].values() for t, _ in items]
    if everything:
        start, tops = min(everything), sorted(by["hang"].items(), key=lambda kv: -len(kv[1]))[:3]
        rows.append(f"hang rows per 100 PC-days from {day(start)}, before and after the update:")
        for (name, version), pcs in sorted(log["arrived"].items(), key=lambda kv: -len(kv[1]))[:4]:
            times = sorted(pcs.values())
            middle = times[len(times) // 2]
            others = set(log["minutes"]) - set(pcs)
            for app, items in tops:
                hangs: dict = {}
                for t, dev in items:
                    hangs.setdefault(dev, []).append(t)
                got = _rate(hangs, pcs, pcs.get, start, now)
                rest = _rate(hangs, others, lambda _: middle, start, now)
                rows.append(f"{name} {version}, {app}: reached {got or 'n/a'}, not reached {rest or 'n/a'}")
    return [Check("Aternity", "fleet: hangs against updates", None, "Did hangs change on the PCs an update reached?",
                  rows=rows + _cut_short(client, mark))]


AFTER_START_DAYS = 4  # actions and start-ups read, half a day at a time


def _after_start_up(settings, client, schema, now) -> list[Check]:
    """Are actions slow because they come right after the PC started up (a launch
    just after logon on a fresh pooled desktop)? Of all slow actions, how many came
    up to AFTER_START_MIN after a start-up of the same PC, virtual and physical; then,
    for the activities most often slow there, all their runs right after a start-up
    against later ones: runs, median time, share slow."""
    cfg, th = settings.aternity, settings.thresholds
    act, a = cfg.entities.get("activities"), cfg.fields.get("activities", {})
    boot, b = cfg.entities.get("boots"), cfg.fields.get("boots", {})
    if act not in schema or boot not in schema or not a.get("device") or not b.get("device"):
        return []
    rows, mark = [], len(client.warnings)
    pieces = [(now - timedelta(hours=12 * (i + 1)), now - timedelta(hours=12 * i))
              for i in reversed(range(AFTER_START_DAYS * 2))]
    rows.append(f"Read: {pieces[0][0].strftime('%b %d %H:%M')} to {now.strftime('%b %d %H:%M')} UTC; "
                f"\"right after\" = 0 to {AFTER_START_MIN} min after a start-up row of the same PC")

    ent_key = {act: "activities", boot: "boots"}

    def read(ent, flt, select, what, keep=None):
        """Every piece; a filter Aternity refuses is said once, then every piece is
        read unfiltered and `keep` picks the rows."""
        out = []
        for start, end in pieces:
            when = _between(cfg.fields[ent_key[ent]]["timestamp"], start, end)
            try:
                got = client.query(ent, f"{when} and ({flt})" if flt else when, select=select, top=ROWS_PER_READ)
            except ApiError as exc:
                if not (flt and keep):
                    rows.append(f"{what}, {start.strftime('%b %d %H:%M')}: error {exc.short()}")
                    continue
                rows.append(f"{what}: filter refused ({exc.short()}), reading all rows")
                flt = ""
                try:
                    got = client.query(ent, when, select=select, top=ROWS_PER_READ)
                except ApiError as again:
                    rows.append(f"{what}, {start.strftime('%b %d %H:%M')}: error {again.short()}")
                    continue
            if len(got) >= ROWS_PER_READ:
                rows.append(f"PARTIAL: {what}, {start.strftime('%b %d %H:%M')}: stopped at {ROWS_PER_READ} rows")
            out += [r for r in got if keep(r)] if keep and not flt else got
        return out

    starts: dict = {}
    for r in read(boot, "", [b["timestamp"], b["device"]], "start-ups"):
        t = parse_time(r.get(b["timestamp"]))
        if t is not None:
            starts.setdefault(r.get(b["device"]), []).append(t)
    for times in starts.values():
        times.sort()
    rows.append(f"start-up rows: {sum(map(len, starts.values())):,} on {len(starts):,} PCs")

    def right_after(dev, t) -> bool:
        times = starts.get(dev, ())
        i = bisect_right(times, t)
        return i > 0 and t - times[i - 1] <= timedelta(minutes=AFTER_START_MIN)

    vcol = VDI_COLUMNS["activities"]["virtualization"]
    vcol = vcol if vcol in schema[act] else None
    select = [c for c in (a.get("timestamp"), a.get("device"), a.get("application"), a.get("activity"),
                          a.get("response_time"), a.get("status"), vcol) if c]
    if th.slow_status and a.get("status"):
        slow_filter = " or ".join(f"{a['status']} eq {odata_quote(s)}" for s in th.slow_status)
        slow = lambda r: r.get(a["status"]) in th.slow_status  # noqa: E731
    else:
        slow_filter = f"{a['response_time']} gt {th.response_time_s:g}"
        slow = lambda r: (to_float(r.get(a["response_time"])) or 0) > th.response_time_s  # noqa: E731
    kind = lambda r: ("virtual" if is_virtual(r.get(vcol)) else "physical") if vcol else "all"  # noqa: E731

    def runs(items):
        """(time, row) -> per kind: [right after, later] of (runs, slow, times)."""
        out: dict = {}
        for t, r in items:
            side = out.setdefault(kind(r), [[0, 0, []], [0, 0, []]])[0 if right_after(r.get(a["device"]), t) else 1]
            side[0] += 1
            side[1] += slow(r)
            rt = to_float(r.get(a["response_time"]))
            if rt is not None:
                side[2].append(rt)
        return out

    timed = lambda got: [(t, r) for r in got if (t := parse_time(r.get(a["timestamp"]))) is not None]  # noqa: E731
    slow_rows = timed(read(act, slow_filter, select, "slow actions", slow))
    pct = lambda k, n: f"{k:,} of {n:,} ({k * 100 // n}%)" if n else "0 of 0"  # noqa: E731
    rows.append(f"slow actions ({slow_rule(settings)}): {len(slow_rows):,} on "
                f"{len({r.get(a['device']) for _, r in slow_rows}):,} PCs; right after a start-up:")
    for k, (after, later) in sorted(runs(slow_rows).items()):
        rows.append(f"  {k}: {pct(after[0], after[0] + later[0])}")
    name = lambda r: (r.get(a["application"]), r.get(a.get("activity", "")))  # noqa: E731
    top = Counter(name(r) for t, r in slow_rows if right_after(r.get(a["device"]), t)).most_common(3)
    if top:
        rows.append("most often slow right after a start-up: "
                    + ", ".join(f"{app} {what or ''} {n:,}".replace("  ", " ") for (app, what), n in top))
    # each of those activities, every run (slow or not): right after a start-up against later
    for (app, what), _ in top:
        flt = f"{a['application']} eq {odata_quote(app)}" + (
            f" and {a['activity']} eq {odata_quote(what)}" if what and a.get("activity") else "")
        label = f"{app} {what or ''}".strip()
        same = lambda r, app=app, what=what: name(r) == (app, what)  # noqa: E731
        for k, (after, later) in sorted(runs(timed(read(act, flt, select, label, same))).items()):
            for side, (n, s, times) in (("right after", after), ("later", later)):
                rows.append(f"{label}, {k}, {side}: {n:,} runs, median "
                            + (f"{median(times):.1f} s" if times else "n/a") + f", {pct(s, n)} slow")
    return [Check("Aternity", "fleet: actions right after a start-up", None,
                  "Are actions slow because the PC has just started up (e.g. a launch right after logon)?",
                  rows=rows + _cut_short(client, mark))]


def _label_off(value) -> str | None:
    return (value or "").rsplit(" (", 1)[0] or None


def _where_users_sit(settings, client, schema, now) -> list[Check]:
    """Does Aternity hold any address for the device a virtual desktop user sits at?"""
    cfg = settings.aternity
    act, f = cfg.entities.get("activities"), cfg.fields.get("activities", {})
    virt = f.get("virtualization")
    if act not in schema or virt not in schema[act] or not f.get("timestamp"):
        return []
    cols = sorted(c for c in schema[act] if any(k in c for k in ("CLIENT", "SUBNET", "ADDRESS", "_IP", "GATEWAY", "SITE")))
    try:
        sample = client.query(act, f"{f['timestamp']} ge {odata_time(now - timedelta(days=1))}",
                              select=[virt] + cols, top=1000, raw=True)
    except ApiError as exc:
        return [Check("Aternity", "fleet: where users sit", None, f"Could not read it: {exc.short()}")]
    virtual = [r for r in sample if is_virtual(r.get(virt))]
    rows = [f"{len(virtual)} virtual desktop rows of {len(sample)} read"]
    for c in cols:
        vals = [r.get(c) for r in virtual if r.get(c) not in (None, "", "N/A")]
        rows.append(f"{c}: {len(vals)} filled, {len(set(vals))} different")
    return [Check("Aternity", "fleet: where users sit", None, "A column filled here could place the user's "
                  "own network.", rows=rows)]


def verify_vdi_network(settings: Settings, aternity: AternityClient, netim: NetimClient) -> list[Check]:
    """Which addresses NetIM can place: the virtual desktops' own (their path to the
    servers), the devices users sit at (CLIENT_DEVICE_NAME, looked up in the
    inventory) and physical PCs. Reads every NetIM device's interfaces."""
    from .correlate import _subnet_contains
    cfg = settings.aternity
    act, f = cfg.entities.get("activities"), cfg.fields.get("activities", {})
    inv, fi = cfg.entities.get("inventory"), cfg.fields.get("inventory", {})
    if not f.get("virtualization") or not f.get("ip_address"):
        return []
    since = odata_time(datetime.now(timezone.utc) - timedelta(days=1))
    try:
        rows = aternity.query(act, f"{f['timestamp']} ge {since}", top=1000,
                              select=[f[k] for k in ("device", "ip_address", "virtualization", "client_device") if f.get(k)])
        devices = netim.devices()
        netim.read_interfaces(devices)
    except ApiError as exc:
        return [Check("NetIM", "which addresses NetIM can place", None, f"Not checked: {exc.reason or exc}")]
    itfs = []
    for d in devices:
        try:
            itfs += [(d, i) for i in netim.interfaces(d.id) if i.ip_addresses]
        except ApiError:
            continue  # read_interfaces already skipped it

    def place(ip: str) -> str:
        hit = next(((d, i) for d, i in itfs if _subnet_contains(i.ip_addresses, ip)), None)
        return f"inside {hit[0].name} {hit[1].name}" if hit else "no NetIM subnet"

    def groups(pcs: dict[str, str], what: str) -> Check:
        """One line per /24 (most PCs first): one address of it placed in NetIM."""
        by: dict[str, list] = {}
        for pc, ip in pcs.items():
            by.setdefault(".".join(str(ip).split(".")[:3]) + ".x", []).append((pc, ip))
        lines, inside = [], 0
        for net, members in sorted(by.items(), key=lambda kv: -len(kv[1]))[:10]:
            where = place(members[0][1])
            inside += where != "no NetIM subnet"
            lines.append(f"{net}: {len(members)} PC(s), e.g. {members[0][0]} {members[0][1]}: {where}")
        return Check("NetIM", what, None, f"{len(pcs)} PC(s) in {len(by)} /24 group(s); of the "
                     f"{min(10, len(by))} biggest, {inside} inside a NetIM interface's subnet:", rows=lines)

    virt = {str(r.get(f["device"])): str(r.get(f["ip_address"])) for r in rows
            if is_virtual(r.get(f["virtualization"])) and r.get(f["ip_address"])}
    phys = {str(r.get(f["device"])): str(r.get(f["ip_address"])) for r in rows
            if is_virtual(r.get(f["virtualization"])) is False and r.get(f["ip_address"])}
    out = [groups(virt, "virtual desktops' own addresses"), groups(phys, "physical PCs' addresses")]
    # the devices users sit at: are they Aternity devices with an address?
    clients = Counter(str(r.get(f["client_device"])) for r in rows
                      if f.get("client_device") and is_virtual(r.get(f["virtualization"])) and r.get(f["client_device"]))
    names = [c for c, _ in clients.most_common(20)]
    if names and inv and fi.get("device") and fi.get("ip_address"):
        flt = " or ".join(f"{fi['device']} eq {odata_quote(n)}" for n in names)
        try:
            found = {str(r.get(fi["device"])): r.get(fi["ip_address"])
                     for r in aternity.query(inv, flt, select=[fi["device"], fi["ip_address"]])}
        except ApiError as exc:
            found, names = {}, []
            out.append(Check("NetIM", "devices users sit at", None, f"Inventory not read: {exc.reason or exc}"))
        if names:
            with_ip = {n: str(ip) for n, ip in found.items() if ip}
            out.append(Check(
                "NetIM", "devices users sit at", None,
                f"{len(clients)} different {f['client_device']} on virtual desktops; of the {len(names)} most used, "
                f"{len(found)} are in {inv}, {len(with_ip)} with an address:",
                rows=[f"{n}: " + (f"{with_ip[n]}, {place(with_ip[n])}" if n in with_ip
                                  else "in the inventory, no address" if n in found else "not an Aternity device")
                      for n in names[:10]]))
    return out

def _unpaired(rows: list[dict], f: dict) -> list[tuple]:
    """Rows with no row of another change type for the same software on the same PC at
    the same second, each with its nearest such row: (row, (seconds, row) or None)."""
    by_sw: dict[tuple, list] = {}
    for r in rows:
        by_sw.setdefault((r.get(f.get("device", "")), r.get(f.get("name", ""))), []).append(r)
    out = []
    for r in sorted(rows, key=lambda r: str(r.get(f["timestamp"]))):
        t, kind = parse_time(r.get(f["timestamp"])), str(r.get(f.get("change", "")))
        other = [(abs((parse_time(o.get(f["timestamp"])) - t).total_seconds()), o)
                 for o in by_sw[(r.get(f.get("device", "")), r.get(f.get("name", "")))]
                 if str(o.get(f.get("change", ""))) != kind and t and parse_time(o.get(f["timestamp"]))]
        near = min(other, key=lambda x: x[0]) if other else None
        if near is None or near[0] > 0:
            out.append((r, near))
    return out


# ---------------------------------------------------------------- NetIM
def parse_metric_classes(data: Any) -> dict[str, set[str]]:
    """Return {metric class id/name: {metric names}} from NetIM's metric-class list."""
    classes: dict[str, set[str]] = {}
    for item in _items(data):
        if not isinstance(item, dict):
            continue
        metrics = metric_names(item)
        for k in ("id", "name"):
            if item.get(k):
                classes[str(item[k])] = metrics
    return classes


def metric_names(metric_class: Any) -> set[str]:
    """Metric ids and names of one metric class (its `metrics` list)."""
    names: set[str] = set()
    if not isinstance(metric_class, dict):
        return names
    # a plain list, or NetIM's paged {"items": [...], "meta": {...}}
    for m in _items(metric_class.get("metrics")):
        for name in ([m.get("id"), m.get("name")] if isinstance(m, dict) else [m]):
            if name:
                names.add(str(name))
    return names


def verify_netim(settings: Settings, client: NetimClient) -> list[Check]:
    cfg = settings.netim
    try:
        devices = client.devices()
    except ApiError as exc:
        return [Check("NetIM", "connection", False, f"Could not list devices: {exc}",
                      "Check netim.base_url, netim.username, NETIM_PASSWORD and netim.api_prefix. "
                      "The account must be a local NetIM user, not SAML or TACACS.")]
    checks = [Check("NetIM", "connection", True, f"Connected; NetIM has {len(devices)} devices.")]
    if devices and not any(d.ip_address for d in devices):
        checks.append(Check("NetIM", "device addresses", False,
                            f"No device address could be read. Keys in a device: "
                            f"{_reply_keys(lambda: _items(client.http.get_json(f'{cfg.api_prefix}/devices', params={'limit': 1})))}.",
                            CODE_FIX.format(file="netim.py (devices)")))

    by_name = {d.name.lower(): d for d in devices}
    by_ip = {d.ip_address for d in devices if d.ip_address}
    topo = settings.topology
    wanted = [(n, f"site '{site}'") for site, ns in topo.sites.items() for n in ns]
    wanted += [(n, "always_include") for n in topo.always_include]
    for name, where in wanted:
        ok = name.lower() in by_name
        checks.append(Check("NetIM", f"topology: {name}", ok,
                            f"Device '{name}' ({where}) {'found' if ok else 'is not in NetIM'}."
                            f"{'' if ok else _closest_text(_closest(name, [d.name for d in devices]))}",
                            "" if ok else "Use the device name exactly as NetIM shows it."))
    for app, servers in topo.applications.items():
        for server in servers:
            ok = server in by_ip or server.lower() in by_name
            checks.append(Check("NetIM", f"topology: {server}", True if ok else None,
                                f"Server '{server}' for '{app}' is a NetIM device." if ok else
                                f"Server '{server}' for '{app}' is not a NetIM device; "
                                "only the network in front of it will be checked."))

    # interfaces with IP addresses are how users and servers are placed on the network
    sample_itf = None
    for d in devices[:20]:
        try:
            itfs = client.interfaces(d.id)
        except ApiError as exc:
            checks.append(Check("NetIM", "interfaces", False, f"Could not list interfaces: {exc}",
                                "Check netim.api_prefix."))
            break
        with_ip = [i for i in itfs if i.ip_addresses]
        if with_ip:
            sample_itf = with_ip[0]
            checks.append(Check("NetIM", "interfaces", True,
                                f"Interface addresses read, e.g. {d.name}:{sample_itf.name}."))
            break
    else:
        if devices:
            keys = _reply_keys(lambda: _items(client.http.get_json(f"{cfg.api_prefix}/devices/{devices[0].id}/interfaces",
                                                                   params={"limit": 1})))
            checks.append(Check("NetIM", "interfaces", False,
                                "No interface IP address could be read on the first 20 devices, so "
                                f"users cannot be placed on the network. Keys in an interface: {keys}.",
                                CODE_FIX.format(file="netim.py (_parse_ip_entries / interfaces)")))

    try:
        classes = parse_metric_classes(client.metric_classes())
    except ApiError as exc:
        classes = {}
        checks.append(Check("NetIM", "metric classes", False, f"Could not list metric classes: {exc}"))
    if classes:
        ids = sorted({c for c in classes if c.isupper() or "_" in c})
        checks.append(Check("NetIM", "metric classes", None,
                            f"{len(ids)} classes: {', '.join(ids)}."))

    end = datetime.now(timezone.utc)
    start = end - timedelta(hours=1)
    sample_device = devices[0] if devices else None
    corrected = {m.key: {"metric_class": m.metric_class, "metric": m.metric} for m in cfg.metrics}
    for metric in cfg.metrics:
        item = f"metrics.{metric.key}"
        try:
            names = metric_names(client.metric_class(metric.metric_class))
        except ApiError:
            hits = _closest(metric.metric_class, classes)
            checks.append(Check("NetIM", item, False,
                                f"Metric class '{metric.metric_class}' does not exist.{_closest_text(hits)}"))
            if hits:
                corrected[metric.key]["metric_class"] = hits[0]
            continue
        if names and metric.metric not in names:
            hits = _closest(metric.metric, names)
            checks.append(Check("NetIM", item, False,
                                f"Metric '{metric.metric}' is not in {metric.metric_class}. "
                                f"It has: {', '.join(sorted(names))}."))
            if hits:
                corrected[metric.key]["metric"] = hits[0]
            continue
        target = sample_itf if metric.object_type == "INTERFACE" else sample_device
        if target is None:
            checks.append(Check("NetIM", item, None, f"No {metric.object_type.lower()} to test with."))
            continue
        client.warnings.clear()
        samples = client.metrics(metric, [target.id], start, end)
        if client.warnings:
            checks.append(Check("NetIM", item, False, client.warnings[0],
                                "Check netim.metric_data_path."))
        elif samples:
            checks.append(Check("NetIM", item, True,
                                f"{metric.metric_class}/{metric.metric}: {len(samples)} samples in the "
                                f"last hour from {target.name}."))
        else:
            from .netim import metric_request_body
            try:
                raw = client.http.post_json(cfg.metric_data_path,
                                            metric_request_body(metric, [target.id], start, end))
                inner = raw.get("metricData") if isinstance(raw, dict) else None
                keys = _keys(raw) + (f"; metricData keys: {_keys(inner)}" if isinstance(inner, dict) else "")
            except ApiError as exc:  # it had stopped the whole verify
                keys = f"not read again ({exc.short()})"
            checks.append(Check("NetIM", item, None,
                                f"{metric.metric_class}/{metric.metric}: no samples read from {target.name} "
                                f"in the last hour. Reply keys: {keys}. "
                                "If the device is polled, the reply layout differs: "
                                + CODE_FIX.format(file="netim.py (parse_metric_response)")))
    client.warnings.clear()
    if any(corrected[m.key] != {"metric_class": m.metric_class, "metric": m.metric} for m in cfg.metrics):
        lines = ["netim:", "  metrics:"]
        for m in cfg.metrics:
            lines += [f"    - key: {m.key}", f'      label: "{m.label}"',
                      f"      object_type: {m.object_type}",
                      f"      metric_class: {corrected[m.key]['metric_class']}",
                      f"      metric: {corrected[m.key]['metric']}",
                      f"      threshold: {m.threshold:g}"]
        checks.append(Check("NetIM", "corrected metrics", None,
                            "Closest real names for the metrics above (netim.metrics replaces the "
                            "whole default list, so all of them are listed).", paste="\n".join(lines)))

    if cfg.alerts_path:
        client.alerts(start, end)
        ok = not client.warnings
        checks.append(Check("NetIM", "alerts", ok,
                            "Active alerts can be read." if ok else client.warnings[0],
                            "" if ok else 'Fix netim.alerts_path, or set it to "" to skip alerts.'))
        client.warnings.clear()
    else:
        checks.append(Check("NetIM", "alerts", None,
                            "Off (netim.alerts_path is empty). NetIM's HELP > API Documentation "
                            "shows the active-alerts path if you want them."))
    return checks


def verify_overview(settings: Settings, client: AternityClient) -> list[Check]:
    """Only the "overview: …" checks (minutes less than the whole verify)."""
    try:
        schema = parse_odata_metadata(client.http.request("GET", "/$metadata", headers={"Accept": "application/xml"}).text)
    except (ApiError, ET.ParseError) as exc:
        return [Check("Aternity", "connection", False, f"Could not read $metadata: {exc.short() if isinstance(exc, ApiError) else exc}",
                      "Check aternity.base_url, aternity.username and ATERNITY_PASSWORD.")]
    return _overview(settings, client, schema)


CLIENT_ROWS = 50_000  # activity rows read by verify --clients (the check's limit; about 10,550 an hour on live)
CLIENT_NAMES = 25  # device names listed, to check them
CLIENT_BEGINS = 15  # how the device names begin, most actions first
CLIENT_HOURS = (1, 24)  # --hours: the fewest and the most


def _begins(name: str) -> str:
    """How a device name begins: its first letters ("WT-1234" -> "WT"), else its first 2 characters."""
    m = re.match(r"[A-Za-z]+", name)
    return (m.group(0) if m else name[:2]).upper()


def verify_clients(settings: Settings, client: AternityClient, except_: list[str] = (), hours: int = 1) -> list[Check]:
    """Virtual desktops by the device people sat at (CLIENT_DEVICE_NAME, Riverbed: "the hostname of
    a device which is connecting to a VDI or virtual application server"): how the names begin, the
    devices whose names do not start with `except_` by name (to check them), and each LOCATION_ON_VPN
    value against them (the user's request, Nov 16 2026: are the devices not starting with WT the
    ones on VPN?). Names of devices and desktops are shown; users are counted only."""
    try:
        schema = parse_odata_metadata(client.http.request("GET", "/$metadata", headers={"Accept": "application/xml"}).text)
    except (ApiError, ET.ParseError) as exc:
        return [Check("Aternity", "connection", False, f"Could not read $metadata: {exc.short() if isinstance(exc, ApiError) else exc}",
                      "Check aternity.base_url, aternity.username and ATERNITY_PASSWORD.")]
    ent, f = settings.aternity.entities.get("activities"), settings.aternity.fields.get("activities", {})
    cols = schema.get(ent, set())
    keys = ("timestamp", "device", "username", "virtualization", "client_device")
    gone = [f"{k} ({f.get(k) or 'not set'})" for k in keys if f.get(k) not in cols]
    if gone:
        return [Check("Aternity", "clients", False, f"{ent} has no {', '.join(gone)}: nothing to show.",
                      f"Check aternity.fields.activities in config.yaml against {ent} in verify's column list.")]
    ctype, vpn = VDI_COLUMNS["activities"].get("client_type"), CLIENT_COLUMNS["on_vpn"]
    ctype, vpn = (ctype if ctype in cols else None), (vpn if vpn in cols else None)
    hours = min(max(int(hours), CLIENT_HOURS[0]), CLIENT_HOURS[1])
    mark = len(client.warnings)
    try:
        rows = client.query(ent, f"{f['timestamp']} ge {odata_time(datetime.now(timezone.utc) - timedelta(hours=hours))}",
                            select=[f[k] for k in keys] + [c for c in (ctype, vpn) if c], top=CLIENT_ROWS)
    except ApiError as exc:
        return [Check("Aternity", "clients", None, f"Aternity's activity could not be read ({exc.short()}).")]
    cut = _cut_short(client, mark) + _limit(rows, CLIENT_ROWS)
    marks = [p.strip().upper() for p in except_ if p.strip()]
    called = " or ".join(marks)
    apart = lambda name: any(str(name).upper().startswith(p) for p in marks)  # noqa: E731
    kind = lambda r: is_virtual(r.get(f["virtualization"]))  # noqa: E731
    virt = [r for r in rows if kind(r)]
    phys = [r for r in rows if kind(r) is False]
    devs: dict[str, list[dict]] = {}
    for r in virt:
        if r.get(f["client_device"]):
            devs.setdefault(str(r[f["client_device"]]), []).append(r)
    others = [d for d in devs if not apart(d)]
    split = lambda names: (f" ({sum(1 for n in names if apart(n)):,} starting with {called}, "  # noqa: E731
                           f"{sum(1 for n in names if not apart(n)):,} not)") if marks else ""
    count = lambda rs, k: len({r.get(f[k]) for r in rs} - {None, ""})  # noqa: E731
    said = lambda v: "no value" if v in (None, "") else f"'{v}'"  # noqa: E731
    vals = lambda rs, c: ", ".join(f"{said(v)} {n:,}" for v, n in Counter(r.get(c) for r in rs).most_common(3))  # noqa: E731
    out = []
    # 1. the devices people sat at: how many, how their names begin
    begins: dict[str, list[str]] = {}
    for d in devs:
        begins.setdefault(_begins(d), []).append(d)
    lines = [f"{b}…: {len(ds):,} devices, {sum(len(devs[d]) for d in ds):,} actions"
             for b, ds in sorted(begins.items(), key=lambda kv: -sum(len(devs[d]) for d in kv[1]))[:CLIENT_BEGINS]]
    if len(begins) > CLIENT_BEGINS:
        lines.append(f"+{len(begins) - CLIENT_BEGINS} more beginnings")
    if ctype:
        on = lambda rs: vals(rs, ctype) or "none"  # noqa: E731
        lines.append(f"{ctype}: " + (f"starting with {called}: {on([r for d in devs if apart(d) for r in devs[d]])}; "
                                     f"not: {on([r for d in others for r in devs[d]])}" if marks
                                     else on([r for rs in devs.values() for r in rs])))
    unmarked = len(rows) - len(virt) - len(phys)
    out.append(Check("Aternity", "clients: the devices people sat at", None,
                     f"Last {hours} h: {len(rows):,} actions{_first(rows, CLIENT_ROWS)}. Virtual desktops: "
                     f"{len(virt):,} actions on {count(virt, 'device'):,} desktops by {count(virt, 'username'):,} users; "
                     f"{f['client_device']} filled on {sum(len(rs) for rs in devs.values()):,} of them, "
                     f"{len(devs):,} devices{split(devs)}. Physical PCs: {len(phys):,} actions on "
                     f"{count(phys, 'device'):,} PCs" + (f"; not marked virtual or physical: {unmarked:,} actions"
                                                        if unmarked else "") + ". How the device names begin:",
                     rows=lines + cut))
    # 2. the devices not starting with `except_`, by name, to check them
    item = f"clients: not starting with {called}" if marks else "clients: the devices, by name"
    if not others:
        out.append(Check("Aternity", item, None, f"None: every device people sat at starts with {called}."
                         if marks and devs else "None in this span."))
    else:
        mine = [r for d in others for r in devs[d]]
        names = []
        for d in sorted(others, key=lambda d: -len(devs[d]))[:CLIENT_NAMES]:
            desks = Counter(str(r.get(f["device"])) for r in devs[d]).most_common()
            on = ", ".join(n for n, _ in desks[:2]) + (f" (+{len(desks) - 2})" if len(desks) > 2 else "")
            names.append(f"{d}: {len(devs[d]):,} actions · on {on} · {count(devs[d], 'username')} user(s)"
                         + (f" · {vpn}: {vals(devs[d], vpn)}" if vpn else ""))
        if len(others) > CLIENT_NAMES:
            names.append(f"+{len(others) - CLIENT_NAMES:,} more not listed")
        out.append(Check("Aternity", item, None,
                         f"{len(others):,} devices, {len(mine):,} actions on {count(mine, 'device'):,} virtual desktops "
                         f"by {count(mine, 'username'):,} users. The {min(len(others), CLIENT_NAMES)} with the most "
                         "actions, to check (device: actions · the desktops it was on · users"
                         + (f" · {vpn} as sent" if vpn else "") + "):", rows=names))
    # 3. each LOCATION_ON_VPN value against the devices people sat at (and physical PCs)
    col = CLIENT_COLUMNS["on_vpn"]
    if not vpn:
        out.append(Check("Aternity", f"clients: {col}", None, f"Not published in {ent} by this Aternity."))
        return out
    by: dict = {}
    for r in rows:
        by.setdefault(r.get(vpn), []).append(r)
    both = sum(1 for rs in devs.values() if len({r.get(vpn) for r in rs}) > 1)
    lines = []
    for v, rs in sorted(by.items(), key=lambda kv: -len(kv[1])):
        vd = [r for r in rs if kind(r)]
        pc = [r for r in rs if kind(r) is False]
        ds = {str(r[f["client_device"]]) for r in vd if r.get(f["client_device"])}
        pcs = {str(r[f["device"]]) for r in pc if r.get(f["device"])}
        lines.append(f"{said(v)}: virtual desktops {len(vd):,} actions from {len(ds):,} devices{split(ds)} · "
                     f"physical PCs {len(pc):,} actions on {len(pcs):,} PCs{split(pcs)}")
    out.append(Check("Aternity", f"clients: {col}", None,
                     f"Each value as sent (no value: empty or N/A): virtual desktop actions by the device people sat "
                     f"at, and physical PCs. A device with actions under two values is under both ({both:,} such):",
                     rows=lines))
    return out


INV_ROWS = 50_000  # inventory rows read by verify --inventory (the check's limit; 5,211 PCs on live)
INV_SILENT = 8  # "silent": not heard from for this many days (Aternity's own "Disconnected" ends at 7)
INV_OLD = 31  # the last age group: this many days or more
INV_USE_DAYS = 8  # "in use": app usage in these days (Aternity keeps activity about 8 days)


def verify_inventory(settings: Settings, client: AternityClient, columns_only: bool = False) -> list[Check]:
    """`verify --inventory`: answers 1-4 about PCs that are gone (`_inventory_gone`), then 5. what
    the device list holds about each PC (`_inventory_filled`); `--columns`: only 5 (answer 4 reads
    the software of every PC that is gone, about 100 s on stage)."""
    try:
        schema = parse_odata_metadata(client.http.request("GET", "/$metadata", headers={"Accept": "application/xml"}).text)
    except (ApiError, ET.ParseError) as exc:
        return [Check("Aternity", "connection", False, f"Could not read $metadata: {exc.short() if isinstance(exc, ApiError) else exc}",
                      "Check aternity.base_url, aternity.username and ATERNITY_PASSWORD.")]
    out = [] if columns_only else _inventory_gone(settings, client, schema)
    return out + part(FILLED_ITEM, _inventory_filled, settings, client, schema, client=client)


FILLED_ITEM = "5. What the device list holds about each PC"
FILLED_TOP = 4  # the most common values said of a column


def _column_said(label: str, how: str, values: list, total: int) -> str:
    """One column of the device list in a sentence: on how many PCs it is filled, and what its
    values look like (`how`, see INVENTORY_FILLED). Values as Aternity sends them."""
    got = [v for v in values if v not in (None, "", *NO_VALUE)]
    if not got:
        return f"{label}: empty on every PC."
    head = f"{label}: filled on {len(got):,} of {total:,} PCs"
    kinds = Counter(str(v) for v in got)
    num = lambda x: f"{x:,.0f}" if x == int(x) else f"{x:,.1f}"  # noqa: E731
    if how == "many":
        return f"{head}; {len(kinds):,} different (not listed here)."
    if how == "date":
        ts = [t for t in (parse_time(v) for v in got) if t]
        if ts:
            return (f"{head}; from {day(min(ts))} to {day(max(ts))}"
                    + (f"; {len(got) - len(ts):,} are no date" if len(ts) < len(got) else "") + ".")
    if how == "range":
        nums = [x for x in (to_float(v) for v in got) if x is not None]
        if len(nums) * 10 >= len(got) * 9:  # numbers, as good as all of them
            return (f"{head}; numbers from {num(min(nums))} to {num(max(nums))}, the middle one {num(median(nums))} "
                    f"(as sent, for example '{kinds.most_common(1)[0][0]}').")
    top = kinds.most_common(FILLED_TOP)
    more = len(kinds) - len(top)
    if len(kinds) == 1:
        return f"{head}; always '{top[0][0]}'."
    return (f"{head}; {len(kinds):,} different; most common: " + ", ".join(f"'{v}' on {n:,}" for v, n in top)
            + (f"; and {more:,} more" if more else "") + ".")


def _inventory_filled(settings: Settings, client: AternityClient, schema: dict[str, set[str]]) -> list[Check]:
    """5. Before an Inventory tab (the user, Nov 21 2026: "For Inventory, first step is verify?"):
    Riverbed lists 97 columns for a PC, the live Aternity may fill fewer. For each column a tab
    could show (INVENTORY_FILLED), on how many PCs it is filled and what its values look like,
    from one read of the device list (one row per PC: its latest). Sentences; no PC, user or
    site names (those columns only say how many different values they hold)."""
    inv, dev = settings.aternity.entities.get("inventory"), settings.aternity.fields.get("inventory", {}).get("device")
    if inv not in schema or dev not in schema[inv]:
        return [Check("Aternity", FILLED_ITEM, None, f"This Aternity does not publish its device list ({inv or 'no source set'} "
                      f"with {dev or 'a device column'}): nothing to show.")]
    last = INVENTORY_COLUMNS["last"] if INVENTORY_COLUMNS["last"] in schema[inv] else None
    have = [c for _, items in INVENTORY_FILLED for _, c, _ in items if c in schema[inv]]
    mark, t0 = len(client.warnings), time.monotonic()
    rows = client.query(inv, select=list(dict.fromkeys([dev] + ([last] if last else []) + have)), top=INV_ROWS, raw=True)
    secs = time.monotonic() - t0
    cut = _cut_short(client, mark) + _limit(rows, INV_ROWS)
    latest: dict = {}  # PC -> (when last heard, its row): a PC listed twice is said once
    for r in rows:
        name, t = r.get(dev), parse_time(r.get(last)) if last else None
        if name in (None, "", *NO_VALUE):
            continue
        seen = latest.get(name)
        if seen is None or (t and (seen[0] is None or t > seen[0])):
            latest[name] = (t, r)
    lines, unpublished = [], []
    for group, items in INVENTORY_FILLED:
        lines.append(f"{group}:")
        empty, absent = [], []  # said together, a line each: most of the list can be empty
        for label, c, how in items:
            if c not in schema[inv]:
                absent.append(label)
                continue
            said = _column_said(label, how, [r.get(c) for _, r in latest.values()], len(latest))
            if said.endswith(": empty on every PC."):
                empty.append(label)
            else:
                lines.append("  " + said)
        if empty:
            lines.append("  Empty on every PC: " + ", ".join(empty) + ".")
        if absent:
            lines.append("  Not published by this Aternity: " + ", ".join(absent) + ".")
        unpublished += absent
    return [Check("Aternity", FILLED_ITEM, None,
                  f"Aternity's device list: {len(latest):,} PCs ({len(rows):,} rows in {secs:.1f} s). Of what an "
                  f"Inventory tab could show, {len(have):,} columns were asked for"
                  + (f" ({len(unpublished)} more are not published)" if unpublished else "")
                  + ". No PC, user or site name is printed.", rows=lines + cut)]


def _inventory_gone(settings: Settings, client: AternityClient, schema: dict[str, set[str]]) -> list[Check]:
    """Which PCs are gone, in plain sentences (the user, Nov 20 2026: how does Aternity handle PCs
    that no longer exist; the first version's output "makes no sense": said again in plain
    English). Three answers, no PC names: 1. Aternity's device list by when each PC was last
    heard (`INVENTORY_COLUMNS`; stage: no PC older than 25 days, the date blank on 664 of 5,211,
    most of them sending data); 2. its own status of each PC, as sent; 3. the PCs in the installed
    software list that are not in the device list (stage: 1,266 of 6,464) and how many of those
    were in use in the last `INV_USE_DAYS` days (daily app usage): in use = a name the two lists
    write differently, not in use = most likely retired and counted by the Software tab."""
    inv, dev = settings.aternity.entities.get("inventory"), settings.aternity.fields.get("inventory", {}).get("device")
    item = "1. Aternity's device list"
    if inv not in schema or dev not in schema[inv]:
        return [Check("Aternity", item, None, f"This Aternity does not publish its device list ({inv or 'no source set'} "
                      f"with {dev or 'a device column'}): nothing to show.")]
    last, status = (c if c in schema[inv] else None for c in (INVENTORY_COLUMNS["last"], INVENTORY_COLUMNS["status"]))
    mark = len(client.warnings)
    try:
        rows = client.query(inv, select=[dev] + [c for c in (last, status) if c], top=INV_ROWS, raw=True)
    except ApiError as exc:
        return [Check("Aternity", item, None, f"Aternity's device list could not be read ({exc.short()}).")]
    cut = _cut_short(client, mark) + _limit(rows, INV_ROWS)
    now = datetime.now(timezone.utc)
    empty = lambda v: v in (None, "", "N/A")  # noqa: E731
    heard: dict[str, datetime | None] = {}  # PC -> its latest report, None: Aternity gives no date
    state: dict[str, str] = {}
    for r in rows:
        name, t = r.get(dev), parse_time(r.get(last)) if last else None
        if empty(name):
            continue
        if name not in heard or (t and (heard[name] is None or t > heard[name])):
            heard[name] = t
            state[name] = "no status" if not status or empty(r.get(status)) else f"'{r.get(status)}'"
    age = {pc: max((local_date(now) - local_date(t)).days, 0) for pc, t in heard.items() if t}
    blank = [pc for pc, t in heard.items() if t is None]
    n = lambda lo, hi=None: sum(1 for d in age.values() if d >= lo and (hi is None or d <= hi))  # noqa: E731
    out = []
    # 1. the device list, by when each PC was last heard
    if not last:
        lines = [f"Aternity does not say when it last heard from a PC ({INVENTORY_COLUMNS['last']} is not published)."]
    else:
        lines = [f"Heard from today: {n(0, 0):,} PCs.",
                 f"Last heard 1 to 7 days ago: {n(1, 7):,} PCs.",
                 f"Last heard {INV_SILENT} to {INV_OLD - 1} days ago: {n(INV_SILENT, INV_OLD - 1):,} PCs.",
                 f"Last heard {INV_OLD} days ago or more: {n(INV_OLD):,} PCs."]
        if blank:
            lines.append(f"No date from Aternity: {len(blank):,} PCs (the date is empty, so it cannot say they are gone).")
        if age:
            oldest = min(t for t in heard.values() if t)
            lines.append("Every PC with a date was heard from today." if not max(age.values()) else
                         f"The PC silent the longest was last heard {max(age.values()):,} days ago ({day(oldest)}). "
                         + ("Aternity keeps PCs it no longer hears from." if n(INV_OLD) else
                            "Nothing in the list is older: Aternity seems to take a PC off this list after about "
                            "that long." if n(INV_SILENT) else "No PC in the list has been silent for over a week."))
    out.append(Check("Aternity", item, None, f"Aternity's device list has {len(heard):,} PCs.", rows=lines + cut))
    # 2. Aternity's own status of each PC, as sent
    if status:
        said = []
        for v, k in Counter(state.values()).most_common():
            ts = [heard[pc] for pc in heard if state[pc] == v and heard[pc]]
            nod = k - len(ts)
            when = ("no date on any of them" if not ts else
                    "all with a date were heard today" if local_date(min(ts)) == local_date(now) else
                    f"last heard between {day(min(ts))} and {'today' if local_date(max(ts)) == local_date(now) else day(max(ts))}")
            said.append(f"{v}: {k:,} PCs; {when}" + (f" ({nod:,} have no date)." if ts and nod else "."))
        out.append(Check("Aternity", "2. Aternity's status of each PC", None,
                         "The status word Aternity gives each PC in its device list, as it sends it:", rows=said))
    # 3. PCs with installed software that are not in the device list: retired, or another name?
    item = "3. PCs with software, not in the device list"
    D = SOFTWARE_COLUMNS["device"]
    if SOFTWARE_SOURCE not in schema or D not in schema[SOFTWARE_SOURCE]:
        out.append(Check("Aternity", item, None, "This Aternity does not publish its installed software list: not checked."))
        return out
    mark = len(client.warnings)
    try:
        listed = client.query(SOFTWARE_SOURCE, select=[D], top=SW_ONE_NAME, raw=True)
    except ApiError as exc:
        out.append(Check("Aternity", item, None, f"The installed software list could not be read ({exc.short()})."))
        return out
    cut = _cut_short(client, mark) + _limit(listed, SW_ONE_NAME)
    have = {r.get(D) for r in listed if not empty(r.get(D))}
    extra = have - set(heard)
    silent = [pc for pc, d in age.items() if d >= INV_SILENT]
    lines = [f"In the device list too: {len(have & set(heard)):,} PCs.",
             f"Not in the device list: {len(extra):,} PCs. The Software tab leaves them out of its counts "
             "(see 4)." if extra else
             "Not in the device list: none. Every PC with software is in the device list."]
    if silent:
        lines.append(f"Of the {len(silent):,} PCs in the device list silent {INV_SILENT} days or more, "
                     f"{sum(1 for pc in silent if pc in have):,} still have their software listed.")
    use = VERSION_SOURCES["usage"]
    used, why = None, ""
    if use["entity"] in schema and {use["device"], use["time"]} <= schema[use["entity"]]:
        mark = len(client.warnings)
        try:
            got = client.query(use["entity"], f"{use['time']} ge {odata_time(now - timedelta(days=INV_USE_DAYS))}",
                               select=[use["device"]], top=SW_ONE_NAME, raw=True)
            more = _cut_short(client, mark) + _limit(got, SW_ONE_NAME)
            if more:
                why, cut = "the read of app usage was cut short", cut + more
            else:
                used = {r.get(use["device"]) for r in got if not empty(r.get(use["device"]))}
        except ApiError as exc:
            why = f"app usage could not be read ({exc.short()})"
    else:
        why = "this Aternity does not publish daily app usage"
    if used is None:
        lines.append(f"Whether those {len(extra):,} PCs are still in use is not known: {why}.")
    elif extra:
        live = len(extra & used)
        lines.append(f"Of those {len(extra):,} PCs, {live:,} ran an application in the last {INV_USE_DAYS} days and "
                     f"{len(extra) - live:,} did not.")
        lines.append("So: " + (
            f"the {len(extra) - live:,} with no use are most likely retired PCs whose software Aternity still keeps."
            if live * 10 <= len(extra) else
            "many of them are in use: they are live PCs the device list does not have (or has under another name), "
            "not retired ones."))
        lines.append(f"For comparison, of the {len(heard):,} PCs in the device list, {len(set(heard) & used):,} ran an "
                     f"application in the last {INV_USE_DAYS} days.")
    out.append(Check("Aternity", item, None, f"Aternity's installed software list has {len(have):,} PCs.", rows=lines + cut))
    # 4. what leaving them out costs the Software tab's daily read: their software, read now
    item = "4. Reading the software of those PCs"
    if not extra or cut:
        return out
    from .software import GONE_BATCH, GONE_MOST, rows_of_pcs
    if len(extra) > GONE_MOST * len(have):
        out.append(Check("Aternity", item, None, "More than half of the PCs with software are not in the device list: "
                         "the Software tab does not take them as PCs that are gone, and leaves none out."))
        return out
    t0 = time.monotonic()
    got, info = rows_of_pcs(client, extra, [D, SOFTWARE_COLUMNS["name"], SOFTWARE_COLUMNS["version"]])
    secs = time.monotonic() - t0
    how = ("one PC a read (Aternity refused several PCs in one read, or cut the reply short)" if info["one_by_one"]
           else f"{GONE_BATCH} PCs a read")
    if got is None:
        out.append(Check("Aternity", item, None, f"The software of those {len(extra):,} PCs could not be read whole "
                         f"({info['error']}; {info['reads']:,} reads in {secs:.0f} s, {how}). The Software tab "
                         "then leaves none out and says so."))
    else:
        out.append(Check("Aternity", item, None,
                         f"Read whole: {len(got):,} rows in {secs:.0f} s, {info['reads']:,} reads, {how}. This is what "
                         f"the Software tab's read once a day does to leave those {len(extra):,} PCs out of its counts."))
    return out


SW_SAMPLE = 1000  # health events read by verify --versions
SW_PER_VERSION = 5000  # software: rows of name + version (or name) only, added up by Aternity
SW_ONE_NAME = 20000  # software: rows of one program on every PC, or of the PC list


def verify_software(settings: Settings, client: AternityClient, pc: str | None = None) -> list[Check]:
    """Only the "software: …" checks: what INSTALLED_SOFTWARE holds on this tenant
    (with `pc`: only that PC's list, to compare with its Settings > Apps)."""
    try:
        schema = parse_odata_metadata(client.http.request("GET", "/$metadata", headers={"Accept": "application/xml"}).text)
    except (ApiError, ET.ParseError) as exc:
        return [Check("Aternity", "connection", False, f"Could not read $metadata: {exc.short() if isinstance(exc, ApiError) else exc}",
                      "Check aternity.base_url, aternity.username and ATERNITY_PASSWORD.")]
    inv = settings.aternity.entities.get("inventory"), settings.aternity.fields.get("inventory", {}).get("device")
    return _software(client, schema, pc, inv)


def _software(client: AternityClient, schema: dict[str, set[str]], pc: str | None = None,
              inventory: tuple = (None, None)) -> list[Check]:
    """What the installed software list gives the Software tab, in short: its size (PCs,
    programs, installs, installs for one user only), 2+ versions of a program on one PC
    (installs above PCs when asked per name only, checked on the program with the most
    versions), Windows on each PC, and each Windows update on its own Windows version's
    PCs. With `pc`: only that PC's list. No PC or user names (unless typed). Seen on the
    live tenant: `SOFTWARE_USER_SCOPE` in config.py."""
    S = SOFTWARE_SOURCE
    item = "software: installed list"
    if S not in schema:
        return [Check("Aternity", item, None, f"{S} is not published by this Aternity: nothing on installed "
                      "software can be read.")]
    c = {k: v for k, v in SOFTWARE_COLUMNS.items() if v in schema[S]}
    missing = [v for v in SOFTWARE_COLUMNS.values() if v not in schema[S]]
    if not {"device", "name", "version", "pcs"} <= set(c):
        return [Check("Aternity", item, None, f"{S} is published without {', '.join(missing)}: the Software tab "
                      "cannot use it.")]
    D, N, V, P = c["device"], c["name"], c["version"], c["pcs"]
    number = lambda v: int(v) if str(v).isdigit() else 0  # noqa: E731
    checks: list[Check] = []

    def read(what: str, **kw):
        mark, t0 = len(client.warnings), time.monotonic()
        try:
            rows = client.query(S, raw=True, **kw)
        except ApiError as exc:
            checks.append(Check("Aternity", what, None, f"error: {exc.short()}"))
            return None, 0.0, []
        return rows, time.monotonic() - t0, _cut_short(client, mark) + _limit(rows, kw.get("top"))

    if pc:  # one PC's whole list, named by the person who typed it
        mine, secs, cut = read("software: one PC", filter=f"{D} eq {odata_quote(pc)}", select=list(c.values()))
        if mine is not None:
            kind = lambda r: ", ".join(str(r.get(c[k])) for k in ("type", "scope") if k in c)  # noqa: E731
            checks.append(Check("Aternity", "software: one PC", None,
                                f"{pc}: {len(mine)} rows ({secs:.1f} s). On that PC, compare with Settings > Apps "
                                "> Installed apps: is each app there also here?",
                                rows=[f"{r.get(N)} {r.get(V)} ({kind(r)})" for r in
                                      sorted(mine, key=lambda r: str(r.get(N)).lower())] + cut))
        return checks

    # its size, added up per name and version by Aternity
    agg, secs, cut = read(item, select=[N, V, P], top=SW_PER_VERSION)
    if not agg:
        if agg is not None:
            checks.append(Check("Aternity", item, None, f"{S} has no rows."))
        return checks
    names: dict = {}
    for r in agg:
        per = names.setdefault(r.get(N), {})
        per[r.get(V)] = per.get(r.get(V), 0) + number(r.get(P))
    installs = sum(sum(per.values()) for per in names.values())
    listed, _, cut2 = read(item, select=[D], top=SW_ONE_NAME)
    total = len({r.get(D) for r in listed}) if listed else 0
    alone = ""
    if "scope" in c:
        got, _, cut3 = read(item, filter=f"{c['scope']} eq {odata_quote(SOFTWARE_USER_SCOPE)}", select=[N, P],
                            top=SW_PER_VERSION)
        cut2 += cut3
        if got is not None:
            alone = (f"; {len({r.get(N) for r in got}):,} programs installed for one user only, "
                     f"{sum(number(r.get(P)) for r in got):,} installs")
    checks.append(Check("Aternity", item, None,
                        f"{total:,} PCs, {len(names):,} programs, {installs:,} installs ({secs:.1f} s){alone}."
                        + (f" Not published: {', '.join(missing)}." if missing else ""), rows=cut + cut2))

    # 2+ versions of a program on one PC: asked per name only, does Aternity count each PC once?
    # Then installs above PCs are PCs with 2+ versions. Checked on the program with the most versions.
    item = "software: 2+ versions on one PC"
    byname, secs, cut = read(item, select=[N, P], top=SW_PER_VERSION)
    if byname:
        pcs_of = {r.get(N): number(r.get(P)) for r in byname}
        over = sorted(((sum(names[n].values()) - k, n, k) for n, k in pcs_of.items()
                       if n in names and sum(names[n].values()) > k), key=lambda x: (-x[0], str(x[1])))
        most = max(names, key=lambda n: (len(names[n]), sum(names[n].values())))
        one, _, cut2 = read(item, filter=f"{N} eq {odata_quote(most)}", select=[D, V], top=SW_ONE_NAME)
        text = (f"{len(over):,} programs have more installs than PCs, {sum(x[0] for x in over):,} more in all "
                f"({secs:.1f} s): a PC with 2 versions counts twice in installs, once in PCs.")
        if one and most in pcs_of:
            per_pc: dict = {}
            for r in one:
                per_pc.setdefault(r.get(D), set()).add(r.get(V))
            two = sum(1 for v in per_pc.values() if len(v) > 1)
            extra = sum(names[most].values()) - pcs_of[most]
            text += (f" Check on {most}: {extra:,} more installs than PCs; read PC by PC, {two:,} PCs have 2+ "
                     "versions" + (" (the same)." if extra == two else " (NOT the same: do not use this count)."))
        checks.append(Check("Aternity", item, None, text + (" Most:" if over else ""),
                            rows=[f"{n}: {x:,} more installs than its {k:,} PCs" for x, n, k in over[:5]] + cut + cut2))

    _windows(client, schema, inventory, read, c, checks)
    return checks


def _windows(client, schema, inventory, read, c, checks) -> None:
    """Windows on each PC (name, version, last updated) and each Windows update on the PCs
    of each Windows version: an update is for one Windows version, so "not on N PCs" counts
    only that version's PCs."""
    inv, dev = inventory
    o = {k: v for k, v in OS_COLUMNS.items() if inv in schema and v in schema[inv]}
    if not inv or not dev or not {"name", "version"} <= set(o):
        checks.append(Check("Aternity", "software: Windows on the PCs", None,
                            f"{inv or 'The inventory'} gives no {OS_COLUMNS['name']} and {OS_COLUMNS['version']}: "
                            "Windows updates cannot be counted per Windows version."))
        return
    mark, t0 = len(client.warnings), time.monotonic()
    try:
        rows = client.query(inv, select=[dev] + list(o.values()), top=SW_ONE_NAME, raw=True)
    except ApiError as exc:
        checks.append(Check("Aternity", "software: Windows on the PCs", None, f"error: {exc.short()}"))
        return
    secs, cut = time.monotonic() - t0, _cut_short(client, mark) + _limit(rows, SW_ONE_NAME)
    win = {r.get(dev): f"{r.get(o['name'])} {r.get(o['version'])}" for r in rows}
    per = Counter(win.values())
    weeks: Counter = Counter()  # Monday of the week Windows was last updated; None: 8+ weeks ago
    if "updated" in o:
        now = datetime.now(timezone.utc)
        for r in rows:
            t = parse_time(r.get(o["updated"]))
            if t:  # the Monday of its week in config.yaml's timezone
                weeks[None if (now - t).days > 8 * 7 else local_date(t) - timedelta(days=local(t).weekday())] += 1
    dated = sum(weeks.values())
    week_line = ", ".join([f"older {weeks[None]:,}"] * (None in weeks)
                          + [f"{d:%b %d} {n:,}" for d, n in sorted((d, n) for d, n in weeks.items() if d)])
    checks.append(Check("Aternity", "software: Windows on the PCs", None,
                        f"{len(win):,} PCs in {inv} ({secs:.1f} s), {len(per)} Windows versions; last updated "
                        f"known on {dated:,}. PCs per Windows version, then per week Windows was last updated:",
                        rows=[f"{w}: {n:,} PCs" for w, n in per.most_common(4)]
                        + ([f"weeks (Monday): {week_line}"] if weeks else []) + cut))
    if "type" not in c:
        return
    # The Software tab's read of every Windows update was refused on stage (Nov 20 2026: "Returned
    # data too long. Use $fetch_all_rows=yes to retrieve all rows."), so its Windows flag was gone.
    # Each way of asking is tried and said in a sentence; the first that answers is used below.
    from .software import LIST_ROWS
    ask = dict(filter=f"{c['type']} eq {odata_quote(SOFTWARE_OS_UPDATE)}", select=[c["device"], c["name"]])
    ways = (("As the Software tab asked (at most {n:,} rows)", dict(top=LIST_ROWS * 4, all_rows=False)),
            ("With a smaller limit (at most {n:,} rows)", dict(top=SW_ONE_NAME * 2, all_rows=False)),
            ("With no limit", dict(all_rows=False)),
            ("With no limit and Aternity's own suggestion, $fetch_all_rows=yes", dict(all_rows=True)))
    got, secs, cut, tried = None, 0.0, [], []
    for label, kw in ways:
        label = label.format(n=kw.get("top") or 0)
        mark, t0 = len(client.warnings), time.monotonic()
        try:
            rows = client.query(SOFTWARE_SOURCE, raw=True, **ask, **kw)
        except ApiError as exc:
            tried.append(f"{label}: Aternity refused ({exc.short()}), after {time.monotonic() - t0:.0f} s.")
            continue
        took, short = time.monotonic() - t0, _cut_short(client, mark) + _limit(rows, kw.get("top"))
        tried.append(f"{label}: {len(rows):,} rows in {took:.0f} s"
                     + (", but the reply was cut short, so not every update is in it." if short else ", the whole reply."))
        if got is None and rows and not short:
            got, secs, cut = rows, took, []
    works = [t for t in tried if t.endswith("the whole reply.")]
    checks.append(Check("Aternity", "software: reading every Windows update", None,
                        ("At least one way of asking gives every Windows update of every PC; each way tried:" if works
                         else "No way of asking gave every Windows update of every PC in one read: the Software tab "
                              "has to read them in pieces. Each way tried:"), rows=tried))
    if not got:
        if got is not None:
            checks.append(Check("Aternity", "software: Windows updates per Windows version", None,
                                f"No {SOFTWARE_OS_UPDATE} rows in {SOFTWARE_SOURCE}."))
        return
    has: dict = {}
    for r in got:
        has.setdefault(win.get(r.get(c["device"]), "not in the inventory"), Counter())[r.get(c["name"])] += 1
    lines = []
    for w, n in per.most_common(3):
        top = has.get(w, Counter()).most_common(3)
        lines += [f"{w} ({n:,} PCs): " + ("; ".join(f"{u} on {k:,}, not on {n - k:,}" for u, k in top) or "none")]
    checks.append(Check("Aternity", "software: Windows updates per Windows version", None,
                        f"{len(got):,} update rows on {len({r.get(c['device']) for r in got}):,} PCs ({secs:.1f} s). "
                        "For the 3 Windows versions on the most PCs, their 3 most common updates:",
                        rows=lines + cut))


VER_DAYS = 7  # versions: the days compared, as the Software tab will
VER_BACK = 400  # versions: how far back to look for the oldest day kept
LOG_BACK = 14  # versions: days of the change log read for updates


def verify_versions(settings: Settings, client: AternityClient) -> list[Check]:
    """Only the "versions: …" checks: each application's version on what users feel."""
    try:
        schema = parse_odata_metadata(client.http.request("GET", "/$metadata", headers={"Accept": "application/xml"}).text)
    except (ApiError, ET.ParseError) as exc:
        return [Check("Aternity", "connection", False, f"Could not read $metadata: {exc.short() if isinstance(exc, ApiError) else exc}",
                      "Check aternity.base_url, aternity.username and ATERNITY_PASSWORD.")]
    return _versions(settings, client, schema)


def _versions(settings: Settings, client: AternityClient, schema: dict[str, set[str]]) -> list[Check]:
    """Is Aternity's application version filled on app usage (crashes, hang time), on
    actions (Major) and on health events? How far back does each go, and does it come
    added up per version when the PC is not asked for? For the application with the most
    crashes: its versions, PCs, PCs with a crash and with hang time over VER_DAYS, as the
    Software tab will count them. Then the updates in the change log (before and after
    on the same PCs). No PC or user names."""
    checks: list[Check] = []
    now = datetime.now(timezone.utc)
    span = lambda col: _between(col, now - timedelta(days=VER_DAYS), now)  # noqa: E731
    filled = lambda v: v not in (None, "", *NO_VALUE)  # noqa: E731
    amount = lambda v: to_float(v) or 0  # noqa: E731

    def read(entity: str, item: str, **kw):
        mark, t0 = len(client.warnings), time.monotonic()
        try:
            rows = client.query(entity, raw=True, **kw)
        except ApiError as exc:
            checks.append(Check("Aternity", item, None, f"error: {exc.short()}"))
            return None, 0.0, []
        return rows, time.monotonic() - t0, _cut_short(client, mark)

    def oldest(entity: str, col: str) -> str:
        try:
            rows = client.query(entity, filter=f"{col} ge {odata_time(now - timedelta(days=VER_BACK))}", select=[col],
                                orderby=f"{col} asc", top=1, raw=True)
        except ApiError as exc:
            return f"the oldest day kept could not be read ({exc.short()})"
        t = parse_time(rows[0].get(col)) if rows else None
        return f"the oldest day kept is {t:%b %d, %Y}" if t else "no oldest day found"

    def usable(key: str, item: str) -> dict | None:
        spec = VERSION_SOURCES[key]
        entity = spec["entity"]
        missing = [v for k, v in spec.items() if k != "entity" and k not in VERSION_OPTIONAL
                   and v not in schema.get(entity, ())]
        if entity not in schema or missing:
            checks.append(Check("Aternity", item, None, f"{entity} is not published" if entity not in schema else
                                f"{entity} is published without {', '.join(missing)}"))
            return None
        return spec

    def first(rows, top) -> str:
        return f" (the first {len(rows):,})" if len(rows) >= top else ""

    # app usage: crashes and hang time per application version
    u = usable("usage", "versions: app usage")
    if u:
        E, A, V, D = u["entity"], u["application"], u["version"], u["device"]
        rows, secs, cut = read(E, "versions: app usage", filter=span(u["time"]),
                               select=[A, V, u["crashes"], u["hang_time"]], top=SW_PER_VERSION)
        if rows:
            apps: dict = {}
            for r in rows:
                x = apps.setdefault(r.get(A), [set(), 0.0])
                x[0].add(r.get(V))
                x[1] += amount(r.get(u["crashes"]))
            top = sorted(apps.items(), key=lambda kv: -kv[1][1])[:3]
            checks.append(Check("Aternity", "versions: app usage", None,
                                f"{E}, last {VER_DAYS} days, without PCs: {len(rows):,} rows"
                                f"{first(rows, SW_PER_VERSION)} ({secs:.1f} s); the version is filled on "
                                f"{sum(1 for r in rows if filled(r.get(V))):,}; {oldest(E, u['time'])}. "
                                "Applications with the most crashes:",
                                rows=[f"{a}: {len(x[0])} versions, {x[1]:,.0f} crashes" for a, x in top] + cut))
            if top and top[0][1][1] > 0:
                name = top[0][0]
                per, secs, cut = read(E, "versions: crashes by version",
                                      filter=f"{span(u['time'])} and {A} eq {odata_quote(name)}",
                                      select=[D, V, u["crashes"], u["hang_time"]], top=SW_ONE_NAME)
                if per:
                    pairs = {(r.get(D), r.get(V)) for r in per}
                    byv: dict = {}
                    for r in per:
                        x = byv.setdefault(r.get(V), [set(), set(), set()])
                        x[0].add(r.get(D))
                        if amount(r.get(u["crashes"])) > 0:
                            x[1].add(r.get(D))
                        if amount(r.get(u["hang_time"])) > 0:
                            x[2].add(r.get(D))
                    checks.append(Check(
                        "Aternity", "versions: crashes by version", None,
                        f"{name}, last {VER_DAYS} days, per PC: {len(per):,} rows{first(per, SW_ONE_NAME)} for "
                        f"{len(pairs):,} PC-and-version pairs ({secs:.1f} s): "
                        + ("one row per pair, Aternity adds up the days" if len(per) == len(pairs)
                           else "several rows per pair (one per day?)")
                        + f". {len(byv)} versions; per version, the PCs that ran it, with a crash, with hang time:",
                        rows=[f"{v}: {len(x[0]):,} PCs, {len(x[1]):,} with a crash, {len(x[2]):,} with hang time"
                              for v, x in sorted(byv.items(), key=lambda kv: -len(kv[1][0]))[:5]] + cut))
                # the Software tab's own read (Nov 21 2026): app usage day by day, far enough back for
                # before and after an update; how many rows and seconds that is on this Aternity. Each of the
                # applications with the most crashes: on stage the first one alone was Trellix ENS, which
                # Aternity lists only on PCs where it crashed (nothing for the tab to compare; the check did
                # not say so and printed "a crash on 112 before and on 112 after" as if it were a
                # comparison), and its read was a small one
                from . import software as tab
                item, had = "versions: the Software tab's comparison", {"crash": "a crash", "hang": "hang time"}
                asked = [a for a, x in top if x[1] > 0]
                all_rows, all_secs = 0, 0.0
                for i, name in enumerate(asked):
                    began = time.monotonic()
                    try:
                        got = tab.app_now(client, now, name)
                    except Exception as exc:
                        got = {"error": short_error(exc)}
                    took = time.monotonic() - began
                    if got.get("kinds") is None or got.get("error"):
                        checks.append(Check("Aternity", item, None,
                                            f"{name} could not be read day by day ({got.get('error') or 'no answer'}): "
                                            "the tab shows no comparison for an application read like this."))
                        continue
                    all_rows, all_secs = all_rows + (got.get("day_rows") or 0), all_secs + took
                    only = [had[k] for k in got.get("only") or []]
                    lines = []
                    for keep, others in sorted((got.get("spellings") or {}).items()):
                        lines.append(f"Aternity writes {keep} also as {', '.join(others)}: counted as one version "
                                     "(they have the same number).")
                    for on, k in got["kinds"].items():
                        big = [v for v in k["versions"] if max(v["pcs"], v["action_pcs"]) >= tab.MIN_PCS]
                        fresh = [v["version"] for v in k["versions"] if v["new"]]
                        many = len(k["versions"])
                        lines.append(f"On {tab.PLACES[on]}: {k['pcs']:,} in all, each counted once. "
                                     + (f"Its one version is on {'' if big else 'fewer than '}{tab.MIN_PCS} PCs"
                                        f"{' or more' if big else ''}" if many == 1 else
                                        f"{len(big)} of its {many} versions {'is' if len(big) == 1 else 'are'} on "
                                        f"{tab.MIN_PCS} PCs or more")
                                     + (f"; most have {k['ref']}" if k.get("ref") else "")
                                     + (f"; new this week: {', '.join(fresh)}" if fresh else "") + ".")
                        for u_ in k["updates"]:
                            went = (f"{u_['pcs']:,} of them went from {u_['from']} to {u_['to']}"
                                    + (", a lower version" if u_.get("down") else "")
                                    + (f" ({u_['both']:,} ran both versions on the day of the change: that day is on "
                                       "neither side)" if u_.get("both") else ""))
                            lines.append(f"{went}." if only else
                                         f"{went}: a crash on {u_['before']['crash']:,} before and on "
                                         f"{u_['after']['crash']:,} after; hang time on {u_['before']['hang']:,} before "
                                         f"and on {u_['after']['hang']:,} after (for each PC as many days after as "
                                         "before).")
                        if k.get("updates_more"):
                            lines.append(f"{k['updates_more']:,} more changes of version that {tab.MIN_PCS} of them "
                                         "or more made were compared the same way: nothing raised.")
                    if only:
                        lines.append(f"Every PC Aternity lists for it had {' and '.join(only)}, so there is no PC "
                                     "without one to compare with: the tab compares no share of crashes or hang "
                                     "time for it, on any version or update.")
                    lines += [f"Raised: {tab.flag_text(f['kind'], dict(f, application=name))}" for f in got["found"]] \
                        or ["Nothing is raised for it" + ("." if only else " by the tab's rules.")]
                    for on, k in got["kinds"].items():  # worse than another version, but not on the PCs that ran both
                        for v in k["versions"]:
                            for kind, vd in (v.get("verdict") or {}).items():
                                b = vd.get("same") if vd.get("state") == "same" else None
                                if b:
                                    lines.append(
                                        f"Not raised on {tab.PLACES[on]}: {v['version']} looks worse than another "
                                        f"version for {had.get(kind, kind)}, but of the {b['pcs']:,} PCs that ran "
                                        f"both, {b['with']:,} had it with {v['version']} and {b['other']:,} with the "
                                        "other" + {"ratio": f": not {tab.RATIO:g} times as many",
                                                   "still": f": {tab.STILL} more with the other would undo it"}
                                        .get(b.get("why"), "") + ".")
                    if i == len(asked) - 1 and len(asked) > 1:
                        lines.append(f"These {len(asked)} reads together: {all_rows:,} rows of app usage, "
                                     f"{all_secs:.1f} s.")
                    checks.append(Check(
                        "Aternity", item, None,
                        f"{name}, as the Software tab reads it: app usage day by day for {tab.UPDATE_DAYS} days, "
                        f"{got.get('day_rows') or 0:,} rows; with its actions, {took:.1f} s."
                        + (f" The tab makes one such read per application, up to {tab.APPS_MAX}, once a day."
                           if i == 0 else ""),
                        rows=lines + list(got.get("notes") or [])))

    # actions: Aternity's Major per application version
    a = usable("actions", "versions: actions")
    if a:
        E, A, V = a["entity"], a["application"], a["version"]
        rows, secs, cut = read(E, "versions: actions", filter=span(a["time"]),
                               select=[A, V, a["status"], a["volume"]], top=SW_PER_VERSION)
        if rows:
            apps = {}
            for r in rows:
                n = to_float(r.get(a["volume"]))
                n = 1 if n is None else n
                x = apps.setdefault(r.get(A), [{}, 0.0, 0.0])
                v = x[0].setdefault(r.get(V), [0.0, 0.0])
                v[0] += n
                x[1] += n
                if r.get(a["status"]) == TOP_STATUS:
                    v[1] += n
                    x[2] += n
            top = sorted(apps.items(), key=lambda kv: -kv[1][2])[:3]
            lines = [f"{name}: {len(x[0])} versions, {x[2]:,.0f} {TOP_STATUS} of {x[1]:,.0f} actions" for name, x in top]
            if top:
                lines += [f"  {top[0][0]} {v}: {n[1]:,.0f} {TOP_STATUS} of {n[0]:,.0f}" for v, n in
                          sorted(top[0][1][0].items(), key=lambda kv: -kv[1][0])[:4]]
            checks.append(Check("Aternity", "versions: actions", None,
                                f"{E}, last {VER_DAYS} days, without PCs: {len(rows):,} rows"
                                f"{first(rows, SW_PER_VERSION)} ({secs:.1f} s); the version is filled on "
                                f"{sum(1 for r in rows if filled(r.get(V))):,}; {oldest(E, a['time'])}. "
                                f"Applications with the most {TOP_STATUS} actions, then the first one per version:",
                                rows=lines + cut))

    # health events: the failing part's version
    cfg = settings.aternity
    he, h = cfg.entities.get("health_events"), cfg.fields.get("health_events", {})
    cols = [h.get(k) for k in ("name", "application", "component", "component_version")]
    if he in schema and all(cols) and set(cols) <= schema[he] and h.get("timestamp"):
        rows, secs, cut = read(he, "versions: health events",
                               filter=_between(h["timestamp"], now - timedelta(hours=24), now), select=cols,
                               top=SW_SAMPLE)
        if rows is not None:
            kinds = Counter(tuple(str(r.get(col)) for col in cols) for r in rows)
            checks.append(Check("Aternity", "versions: health events", None,
                                f"{len(rows):,} health events in the last 24 hours{first(rows, SW_SAMPLE)} "
                                f"({secs:.1f} s); the failing part's version is filled on "
                                f"{sum(1 for r in rows if filled(r.get(cols[3]))):,}. Most common (event · "
                                "application · part and version):",
                                rows=[f"{k[0]} · {k[1]} · {k[2]} {k[3]}: {n}" for k, n in kinds.most_common(4)] + cut))

    # the change log: updates, for before and after on the same PCs
    ce, ch = cfg.entities.get("software_changes"), cfg.fields.get("software_changes", {})
    pcs = SOFTWARE_COLUMNS["pcs"]
    cols = [ch.get(k) for k in ("name", "change", "version_before", "version")]
    if ce in schema and all(cols) and set(cols + [pcs]) <= schema[ce] and ch.get("timestamp"):
        rows, secs, cut = read(ce, "versions: updates in the change log",
                               filter=_between(ch["timestamp"], now - timedelta(days=LOG_BACK), now),
                               select=cols + [pcs], top=SW_PER_VERSION)
        if rows:
            kinds, before, ups = Counter(), Counter(), Counter()
            for r in rows:
                n = int(amount(r.get(pcs))) or 1
                kinds[r.get(cols[1])] += n
                if filled(r.get(cols[2])):
                    before[r.get(cols[1])] += n
                    if r.get(cols[2]) != r.get(cols[3]):
                        ups[(r.get(cols[0]), r.get(cols[2]), r.get(cols[3]))] += n
            checks.append(Check("Aternity", "versions: updates in the change log", None,
                                f"Last {LOG_BACK} days, without PCs: {len(rows):,} rows{first(rows, SW_PER_VERSION)} "
                                f"({secs:.1f} s). Changes per type, with the version before filled: "
                                + ", ".join(f"{k} {n:,} ({before[k]:,})" for k, n in kinds.most_common())
                                + ". Updates (before to after) on the most PCs:",
                                rows=[f"{n0}: {b} to {v}: {k:,} PCs" for (n0, b, v), k in ups.most_common(4)] + cut))
    return checks + flags_by_rule()


ACT_DAYS = 7  # verify --actions: the days read, as the Software tab's
ACT_ROWS = 20_000  # rows of one of its reads, added up by Aternity (the check's limit)
ACT_APPS = 20  # applications said with their counts; the rest by name
ACT_NAMES = 60  # ... at most this many names
ACT_TOP = 6  # applications said with their activities
ACT_EACH = 5  # activities said per application
ACT_UNMEASURED = 15  # applications with no measured action, the most used


def verify_actions(settings: Settings, client: AternityClient) -> list[Check]:
    """`verify --actions` (the user, Nov 21 2026: "what actions are measure in Aternity", "which
    applications in prod have measured actions"): 1. the applications Aternity measured actions
    of in the last ACT_DAYS days, each with its actions, those rated Major and its activities;
    2. the activities of the first ones, by name; 3. the applications in app usage with no
    measured action. Two reads, added up by Aternity (no PC asked for). Application and
    activity names only."""
    try:
        schema = parse_odata_metadata(client.http.request("GET", "/$metadata", headers={"Accept": "application/xml"}).text)
    except (ApiError, ET.ParseError) as exc:
        return [Check("Aternity", "connection", False, f"Could not read $metadata: {exc.short() if isinstance(exc, ApiError) else exc}",
                      "Check aternity.base_url, aternity.username and ATERNITY_PASSWORD.")]
    a, u = VERSION_SOURCES["actions"], VERSION_SOURCES["usage"]
    E, A, ACT, ST, VOL = a["entity"], a["application"], a["activity"], a["status"], a["volume"]
    item = "1. Applications with measured actions"
    missing = [c for c in (A, ACT, ST, VOL, a["time"]) if c not in schema.get(E, ())]
    if missing:
        return [Check("Aternity", item, None, f"This Aternity does not publish its daily actions ({E}"
                      + (f" comes without {', '.join(missing)}" if E in schema else "") + "): nothing to show.")]
    now = datetime.now(timezone.utc)
    since = now - timedelta(days=ACT_DAYS)
    empty = lambda v: v in (None, "", *NO_VALUE)  # noqa: E731
    typ = ACTION_COLUMNS["type"] if ACTION_COLUMNS["type"] in schema[E] else None
    mark, t0 = len(client.warnings), time.monotonic()
    try:
        rows = client.query(E, _between(a["time"], since, now), select=[A, ACT, ST, VOL] + ([typ] if typ else []),
                            top=ACT_ROWS, raw=True)
    except ApiError as exc:
        return [Check("Aternity", item, None, f"Aternity's daily actions could not be read ({exc.short()}).")]
    secs = time.monotonic() - t0
    cut = _cut_short(client, mark) + _limit(rows, ACT_ROWS)
    apps: dict = {}  # application -> [actions, rated Major, {activity: [actions, Major]}, its types as sent]
    unnamed = 0.0
    for r in rows:
        n = to_float(r.get(VOL))
        n = 1.0 if n is None else n
        if empty(r.get(A)):
            unnamed += n
            continue
        x = apps.setdefault(str(r.get(A)), [0.0, 0.0, {}, Counter()])
        act = x[2].setdefault("(no name)" if empty(r.get(ACT)) else str(r.get(ACT)), [0.0, 0.0])
        top = r.get(ST) == TOP_STATUS
        x[0], x[1] = x[0] + n, x[1] + (n if top else 0)
        act[0], act[1] = act[0] + n, act[1] + (n if top else 0)
        if typ and not empty(r.get(typ)):
            x[3][str(r.get(typ))] += n
    by = sorted(apps.items(), key=lambda kv: (-kv[1][0], kv[0].lower()))
    kind = lambda x: f" ({x[3].most_common(1)[0][0]})" if x[3] else ""  # noqa: E731
    lines = [f"{name}{kind(x)}: {x[0]:,.0f} actions, {x[1]:,.0f} rated {TOP_STATUS}, "
             f"{len(x[2]):,} {'activity' if len(x[2]) == 1 else 'activities'}" for name, x in by[:ACT_APPS]]
    rest = [name for name, _ in by[ACT_APPS:]]
    if rest:
        lines.append(f"{len(rest):,} more with fewer actions: " + "; ".join(rest[:ACT_NAMES])
                     + (f"; and {len(rest) - ACT_NAMES:,} more" if len(rest) > ACT_NAMES else "") + ".")
    if unnamed:
        lines.append(f"{unnamed:,.0f} actions come with no application name: not counted above.")
    out = [Check("Aternity", item, None,
                 f"In the last {ACT_DAYS} days Aternity measured actions of {len(apps):,} applications: "
                 f"{sum(x[0] for x in apps.values()):,.0f} actions, {sum(x[1] for x in apps.values()):,.0f} of them "
                 f"rated {TOP_STATUS} ({E}, {len(rows):,} rows in {secs:.1f} s)."
                 + (" Most actions first" + (", with the kind of application as Aternity sends it:"
                                             if any(x[3] for x in apps.values()) else ":") if apps else ""),
                 rows=lines + cut)]
    # 2. what is measured: the activities of the applications with the most actions
    if apps:
        said = []
        for name, x in by[:ACT_TOP]:
            acts = sorted(x[2].items(), key=lambda kv: (-kv[1][0], kv[0].lower()))
            said.append(f"{name}: " + "; ".join(f"{act} {n[0]:,.0f} ({n[1]:,.0f} {TOP_STATUS})" for act, n in acts[:ACT_EACH])
                        + (f"; and {len(acts) - ACT_EACH:,} more" if len(acts) > ACT_EACH else "") + ".")
        out.append(Check("Aternity", "2. The activities measured", None,
                         f"For the {min(ACT_TOP, len(by))} applications with the most actions, their activities by "
                         f"name, each with its actions and those rated {TOP_STATUS}:", rows=said))
    # 3. applications people use that have no measured action
    item = "3. Applications in use with no measured action"
    U, UA = u["entity"], u["application"]
    if U not in schema or not {UA, u["time"]} <= schema[U]:
        out.append(Check("Aternity", item, None, f"This Aternity does not publish daily app usage ({U}): not checked."))
        return out
    use_t = ACTION_COLUMNS["usage_time"] if ACTION_COLUMNS["usage_time"] in schema[U] else None
    mark, t0 = len(client.warnings), time.monotonic()
    try:
        got = client.query(U, _between(u["time"], since, now), select=[UA] + ([use_t] if use_t else []), top=ACT_ROWS,
                           raw=True)
    except ApiError as exc:
        out.append(Check("Aternity", item, None, f"Aternity's daily app usage could not be read ({exc.short()})."))
        return out
    secs = time.monotonic() - t0
    cut = _cut_short(client, mark) + _limit(got, ACT_ROWS)
    used: dict[str, float] = {}
    for r in got:
        if not empty(r.get(UA)):
            used[str(r.get(UA))] = used.get(str(r.get(UA)), 0.0) + (to_float(r.get(use_t)) or 0.0 if use_t else 0.0)
    measured = {name.strip().lower() for name in apps}
    none = [name for name in used if name.strip().lower() not in measured]
    timed = any(used[name] for name in none)
    none.sort(key=lambda name: (-used[name], name.lower()))
    in_use = {name.strip().lower() for name in used}
    only = sorted((name for name in apps if name.strip().lower() not in in_use), key=str.lower)
    lines = []
    if none:
        lines.append((f"The {min(ACT_UNMEASURED, len(none))} used the most of them, by Aternity's usage time (not shown: it has "
                      "no documented unit): " if timed else
                      f"{min(ACT_UNMEASURED, len(none))} of them, in name order (Aternity gives no usage time to order "
                      "them by): ") + "; ".join((none if timed else sorted(none, key=str.lower))[:ACT_UNMEASURED]) + ".")
    if only:
        lines.append(f"{len(only):,} applications with measured actions are not in app usage: "
                     + "; ".join(only[:ACT_UNMEASURED]) + (f"; and {len(only) - ACT_UNMEASURED:,} more" if len(only) > ACT_UNMEASURED else "") + ".")
    out.append(Check("Aternity", item, None,
                     f"App usage lists {len(used):,} applications in the last {ACT_DAYS} days ({U}, {len(got):,} rows in "
                     f"{secs:.1f} s): {len(used) - len(none):,} of them have measured actions, {len(none):,} have none.",
                     rows=lines + cut))
    return out


USE_DAYS = 14  # verify --usage: the days said one by one, today last
USE_ROWS = 50_000  # rows of one of its reads (the check's limit)
USE_MONTHS = 3  # months before this one read for "used at least once", as far as Aternity keeps them
USE_KINDS = 3  # kinds of PC said side by side on a line, the most PCs first; the others are added up
USE_OTHER = "other kinds"
USE_NO_KIND = "no kind given"
USE_ITEMS = ("1. How far back daily app usage goes", "2. PCs in use, day by day", "3. People, day by day",
             "4. PCs used at least once in a month")


def _zone():
    return local(datetime.now(timezone.utc)).tzinfo


def _local_midnight(d) -> datetime:
    """The midnight that starts local day d (config.yaml's timezone), in UTC."""
    return local_midnight(d, _zone())


def _daily_span(first, after) -> tuple[datetime, datetime]:
    """The span to ask Aternity's daily rows of local days `first` up to the day before `after`
    (`inventory.daily_span`: the Inventory tab's usage charts read by the same rule)."""
    return daily_span(first, after, _zone())


def _daily_day(value):
    return daily_day(value, _zone())


def verify_usage(settings: Settings, client: AternityClient, now: datetime | None = None) -> list[Check]:
    """`verify --usage` (the user, Nov 22 2026, before usage charts on the Inventory tab's first
    panel: "Looking for daily/monthly usage", "Add percentage of usage", "Build it"): what those
    charts would show, from Aternity's daily app usage set against its device list. 1. how far
    back daily app usage goes; 2. the PCs in use on each of the last USE_DAYS days, by Aternity's
    kind of device, each with its share of that kind's PCs in the list; 3. whether the username
    is filled, and people a day; 4. the PCs used at least once in this month and the months
    before it. Counts only: no PC or user name."""
    try:
        schema = parse_odata_metadata(client.http.request("GET", "/$metadata", headers={"Accept": "application/xml"}).text)
    except (ApiError, ET.ParseError) as exc:
        return [Check("Aternity", "connection", False, f"Could not read $metadata: {exc.short() if isinstance(exc, ApiError) else exc}",
                      "Check aternity.base_url, aternity.username and ATERNITY_PASSWORD.")]
    return part("PCs in use, for the usage charts", _usage, settings, client, schema, now or datetime.now(timezone.utc),
                client=client)


def _usage(settings: Settings, client: AternityClient, schema: dict[str, set[str]], now: datetime) -> list[Check]:
    u = VERSION_SOURCES["usage"]
    E, D, T = u["entity"], u["device"], u["time"]
    item1, item2, item3, item4 = USE_ITEMS
    if not {D, T} <= schema.get(E, set()):
        return [Check("Aternity", item1, None, f"This Aternity does not publish daily app usage ({E} with {D} and {T}): "
                      "nothing to show.")]
    inv, dev = settings.aternity.entities.get("inventory"), settings.aternity.fields.get("inventory", {}).get("device")
    if inv not in schema or dev not in schema[inv]:
        return [Check("Aternity", item1, None, f"This Aternity does not publish its device list ({inv or 'no source set'} "
                      f"with {dev or 'a device column'}): the PCs in use cannot be set against it.")]
    U = u["username"] if u["username"] in schema[E] else None
    kind_col = INVENTORY_ROLES["kind"] if INVENTORY_ROLES["kind"] in schema[inv] else None
    last = INVENTORY_COLUMNS["last"] if INVENTORY_COLUMNS["last"] in schema[inv] else None
    empty = lambda v: v in (None, "", *NO_VALUE)  # noqa: E731
    share = lambda n, m: f"{n / m:.0%}" if m else "-"  # noqa: E731
    name_of = lambda v: str(v).strip().lower()  # noqa: E731  (names are compared without capitals)

    # the device list: each PC once (its latest row), with Aternity's kind of device
    mark = len(client.warnings)
    listed = client.query(inv, select=[c for c in (dev, kind_col, last) if c], top=INV_ROWS, raw=True)
    list_cut = _cut_short(client, mark) + _limit(listed, INV_ROWS)
    kinds: dict = {}  # PC -> its kind of device, as sent
    heard: dict = {}
    for r in listed:
        if empty(r.get(dev)):
            continue
        pc, t = name_of(r.get(dev)), parse_time(r.get(last)) if last else None
        if pc in kinds and not (t and (heard.get(pc) is None or t > heard[pc])):
            continue
        heard[pc] = t
        kinds[pc] = (USE_NO_KIND if empty(r.get(kind_col)) else str(r.get(kind_col))) if kind_col else "PCs"
    if not kinds:
        return [Check("Aternity", item1, None, f"Aternity's device list ({inv}) gave no PC: the PCs in use cannot be set "
                      "against it.", rows=list_cut)]
    sizes = Counter(kinds.values())
    order = [k for k, _ in sizes.most_common()]
    cols = order[:USE_KINDS] + ([USE_OTHER] if len(order) > USE_KINDS else [])
    of = {k: sizes[k] for k in order[:USE_KINDS]}
    if len(order) > USE_KINDS:
        of[USE_OTHER] = sum(sizes[k] for k in order[USE_KINDS:])
    col_of = lambda pc: kinds[pc] if kinds[pc] in of else USE_OTHER  # noqa: E731
    cells = lambda n: " | ".join(f"{n[c]:>5,} {share(n[c], of[c]):>4}" for c in cols)  # noqa: E731

    def by_kind(names) -> tuple[dict, set]:
        """PCs in the list per column, and those that are not in the list."""
        by, out = {c: set() for c in cols}, set()
        for pc in names:
            (by[col_of(pc)] if pc in kinds else out).add(pc)
        return by, out

    today = local_date(now)
    days = [today - timedelta(days=k) for k in range(USE_DAYS - 1, -1, -1)]

    # 1. the oldest day kept
    first, first_said = None, ""
    try:
        got = client.query(E, filter=f"{T} ge {odata_time(now - timedelta(days=VER_BACK))}", select=[T],
                           orderby=f"{T} asc", top=1, raw=True)
        first = _daily_day(got[0].get(T)) if got else None
        first_said = "" if first else "Aternity gave no row of daily app usage: how far back it goes is not known."
    except ApiError as exc:
        first_said = f"How far back daily app usage goes could not be read ({exc.short()})."

    # 2. and 3. a day at a time
    per: dict = {}  # day -> what its read gave, or {"error": why}
    gone: set = set()  # PCs with app usage that are not in the device list
    cut: list[str] = []
    no_user = ""  # said when Aternity refused the read with the username: the days are read without it

    def read_day(d) -> list[dict]:
        nonlocal U, no_user
        span = _between(T, *_daily_span(d, d + timedelta(days=1)))
        try:
            return client.query(E, span, select=[D, T] + ([U] if U else []), top=USE_ROWS, raw=True)
        except ApiError as exc:
            if not U:
                raise
            rows = client.query(E, span, select=[D, T], top=USE_ROWS, raw=True)  # still refused: the day's own error
            no_user, U = (f"Aternity refused daily app usage asked for with the username ({exc.short()}) and gave it "
                          "without: a line of people cannot come from it."), None
            return rows

    for d in days:
        mark, t0 = len(client.warnings), time.monotonic()
        try:
            rows = read_day(d)
        except ApiError as exc:
            per[d] = {"error": exc.short()}
            continue
        secs = time.monotonic() - t0
        cut += [f"{d:%a %b %d}: {c}" for c in _cut_short(client, mark) + _limit(rows, USE_ROWS)]
        mine = [r for r in rows if _daily_day(r.get(T)) == d and not empty(r.get(D))]
        by, out = by_kind({name_of(r.get(D)) for r in mine})
        gone |= out
        named = [r for r in mine if U and not empty(r.get(U))]
        per[d] = {"by": by, "rows": len(mine), "named": len(named), "people": {name_of(r.get(U)) for r in named},
                  "secs": secs, "stamps": list(dict.fromkeys(str(r.get(T)) for r in mine))}
    answered = [d for d in days if "error" not in per[d]]
    read = [d for d in answered if per[d]["rows"]]  # a day Aternity has no rows for is not "0 in use"
    whole = [d for d in read if d != today]  # today is not over: left out of "typical" and "busiest"

    def day_said(d) -> str:
        if "error" in per[d]:
            return f"could not be read ({per[d]['error']})"
        if not per[d]["rows"]:
            return "no rows from Aternity" + (" yet: today is not over" if d == today else "")
        return cells({c: len(per[d]["by"][c]) for c in cols}) + ("  so far" if d == today else "")

    lines = ["Kinds, in this order: " + " | ".join(f"{c} ({of[c]:,}{' in the list' if i == 0 else ''})"
                                                    for i, c in enumerate(cols))]
    lines += [f"{d:%a %b %d}  {day_said(d)}" for d in days]
    if today in answered and not per[today]["rows"]:
        lines.append("Aternity has no row of daily app usage for today: it adds a day after the day is over, so a chart "
                     "of it ends with yesterday.")
    for c in cols:
        if not of[c] or not read:
            continue
        n = {d: len(per[d]["by"][c]) for d in read}
        work, wend = sorted(n[d] for d in whole if d.weekday() < 5), sorted(n[d] for d in whole if d.weekday() >= 5)
        said = []
        if work:
            said.append(f"a typical working day {median_high(work):,} of {of[c]:,} ({share(median_high(work), of[c])})")
        if whole:
            best = max(whole, key=lambda d: n[d])
            said.append(f"the busiest day {best:%a %b %d} with {n[best]:,} ({share(n[best], of[c])})")
        if wend:
            said.append(f"a typical weekend day {median_high(wend):,} ({share(median_high(wend), of[c])})")
        ever = len(set().union(*(per[d]["by"][c] for d in read)))
        said.append(f"on at least one of the {len(read)} days {ever:,} ({share(ever, of[c])})")
        lines.append(f"{c}: " + "; ".join(said) + ".")
    if gone:
        lines.append((f"{len(gone):,} PCs with app usage in these days are not in the device list (retired or renamed, "
                      "most likely): they are left out.") if len(gone) != 1 else
                     "1 PC with app usage in these days is not in the device list (retired or renamed, most likely): "
                     "it is left out.")
    rows_read, secs_read = sum(per[d]["rows"] for d in answered), sum(per[d]["secs"] for d in answered)
    check2 = Check("Aternity", item2, None,
                   f"In use on a day: an application ran on the PC (daily app usage, {E}), each PC once. Only the "
                   f"{len(kinds):,} PCs in Aternity's device list are counted, by its kind of device; a share is of that "
                   f"kind's PCs in the list. The last {USE_DAYS} days were read a day at a time: {rows_read:,} rows in "
                   f"{secs_read:.1f} s" + (f" (the slowest day {max(per[d]['secs'] for d in answered):.1f} s)" if answered else "")
                   + ". Typical = the middle value; working days are Monday to Friday.", rows=lines + list_cut + cut)

    # 3. people
    if no_user:
        check3 = Check("Aternity", item3, None, no_user)
    elif U is None:
        check3 = Check("Aternity", item3, None, f"This Aternity does not publish the username on daily app usage "
                       f"({u['username']} of {E}): a line of people cannot come from it.")
    else:
        named = sum(per[d]["named"] for d in read)
        if not named:
            check3 = Check("Aternity", item3, None, f"Aternity fills the username on none of the {rows_read:,} rows of "
                           "daily app usage read: a line of people cannot come from it.")
        else:
            people = {d: len(per[d]["people"]) for d in read}
            work = sorted(people[d] for d in whole if d.weekday() < 5)
            everyone = len(set().union(*(per[d]["people"] for d in read)))
            check3 = Check("Aternity", item3, None,
                           f"Aternity fills the username on {named:,} of {rows_read:,} rows of daily app usage "
                           f"({share(named, rows_read)}). People with an application running, each once a day, on any kind "
                           "of PC:",
                           rows=["; ".join(f"{d:%a %b %d} {people[d]:,}" for d in read) + ".",
                                 (f"A typical working day: {median_high(work):,} people. " if work else "")
                                 + f"{everyone:,} different people in the {len(read)} days."])

    # 4. a month: one read, the PC only, so Aternity adds its days up
    this = today.replace(day=1)
    months = [(this, today + timedelta(days=1), f"{this:%B} so far")]
    for _ in range(USE_MONTHS):
        before = (months[-1][0] - timedelta(days=1)).replace(day=1)
        months.append((before, months[-1][0], f"{before:%B}"))
    mlines, mrows, msecs, mread, per_pc = [], 0, 0.0, 0, True
    for a, b, label in months:
        if first and b <= first:
            mlines.append(f"{label}: not kept (daily app usage starts {first:%b %d})")
            continue
        if first and a < first:
            label += f", from {first:%b %d} only"
        start = max(a, first) if first else a
        lo, hi = _daily_span(start, b)
        mark, t0 = len(client.warnings), time.monotonic()
        try:
            rows = client.query(E, _between(T, lo, hi), select=[D], top=USE_ROWS, raw=True)
        except ApiError as exc:
            mlines.append(f"{label}: could not be read ({exc.short()})")
            continue
        msecs += time.monotonic() - t0
        cut4 = _cut_short(client, mark) + _limit(rows, USE_ROWS)
        names = {name_of(r.get(D)) for r in rows if not empty(r.get(D))}
        by, _ = by_kind(names)
        mrows, mread, per_pc = mrows + len(rows), mread + 1, per_pc and len(rows) == len(names)
        mlines.append((label, cells({c: len(by[c]) for c in cols})))
        mlines += [f"{label}: {c}" for c in cut4]
    wide = max((len(x[0]) for x in mlines if isinstance(x, tuple)), default=0) + 1  # the counts under each other
    mlines = [f"{x[0] + ':':<{wide}}  {x[1]}" if isinstance(x, tuple) else x for x in mlines]
    if first and first <= this:
        mlines.append("This month is kept whole: its count can come from Aternity itself, with no PC name kept by the tab.")
    elif first:
        mlines.append(f"Daily app usage starts {first:%b %d}, after this month began: a month's count from Aternity would "
                      "miss its first days, so the tab would have to keep the month's PC names itself.")
    check4 = Check("Aternity", item4, None,
                   f"One read per month, asking for the PC only, so that Aternity adds the month's days up: {mrows:,} rows "
                   f"in {msecs:.1f} s for {mread} month{'s' if mread != 1 else ''}"
                   + ("" if not mread else ", a row per PC" if per_pc else
                      ", NOT a row per PC (Aternity did not add the days up: each PC is still counted once)")
                   + ". Kinds in the order above; a share is of that kind's PCs in today's list (what the list held in "
                   "an earlier month is not known).", rows=mlines)

    # 1. said last: it also says how a day's rows are timed
    if first:
        back = (today - first).days
        n_whole = (this.year - first.year) * 12 + this.month - first.month - (0 if first.day == 1 else 1)
        said1 = (f"Aternity keeps daily app usage ({E}) back to {first:%a %b %d, %Y}: {back:,} days before today"
                 + (f" (the check looks {VER_BACK} days back: it may keep more)" if back >= VER_BACK - 1 else "")
                 + f". That is {max(n_whole, 0):,} whole month{'s' if n_whole != 1 else ''} before this one.")
    else:
        said1 = first_said
    stamps = next((per[d]["stamps"] for d in reversed(whole) if per[d]["stamps"]), [])
    check1 = Check("Aternity", item1, None, said1 + " " + _days_note(settings),
                   rows=[f"A day's rows carry {'one time' if len(stamps) == 1 else f'{len(stamps):,} different times'}, "
                         "as sent: " + ", ".join(repr(s) for s in stamps[:3]) + "."] if stamps else [])
    return [check1, check2, check3, check4]


def _rule_before(app: dict, tab) -> list[dict]:
    """The Software tab's rule until Nov 21 2026, kept here only to compare the two: a version
    against its other versions added together, all PCs as one kind (RATIO times their share,
    MIN_PCS PCs on each side, MIN_PROBLEM PCs with the problem)."""
    vs, read, out = app["versions"], app.get("read", ()), []
    sides = []
    if "usage" in read and not app.get("only"):
        sides += [("crash", "crash", "pcs", "pcs", "crash"), ("hang", "hang", "pcs", "pcs", "hang")]
    if "actions" in read:
        sides += [("slow", "major", "actions", "action_pcs", "major_pcs")]
    for kind, n_key, of_key, pcs_key, prob_key in sides:
        tn, tof, tpcs = (sum(v[k] for v in vs) for k in (n_key, of_key, pcs_key))
        for v in vs:
            n, of, on, oof = v[n_key], v[of_key], tn - v[n_key], tof - v[of_key]
            if (v[pcs_key] >= tab.MIN_PCS and tpcs - v[pcs_key] >= tab.MIN_PCS and v[prob_key] >= tab.MIN_PROBLEM
                    and of > 0 and oof > 0 and n * oof >= tab.RATIO * on * of and n * oof > on * of):
                out.append({"kind": kind, "version": v["version"], "n": n, "of": of, "others_n": on, "others_of": oof})
    return out


def _rule_reasons(tab) -> dict[str, tuple[str, str]]:
    """Why the rule now does not raise what the rule before did: (the count's line, the words
    after a version), in the order they are printed."""
    r = f"{tab.RATIO:g} times"
    return {
        "more": (f"more of it on the other side would undo it ({tab.STILL} more PCs, or {tab.STILL_ACTIONS} more "
                 "actions rated Major)", "more on the other side would undo it"),
        "ratio": (f"{r} its other versions added together, but not {r} the one version it is compared with now",
                  f"not {r} the version it is compared with"),
        "same": ("the PCs that ran both versions do not show it (the same PCs, the same number of days on each)",
                 "the PCs that ran both versions do not show it"),
        "new": ("new this week: left to before and after its update", "new this week, left to before and after"),
        "few": (f"under {tab.MIN_PCS} PCs, or under {tab.MIN_PROBLEM} with the problem, once virtual desktops and "
                "physical PCs are apart", "too few PCs there"),
        "alone": (f"the only version on {tab.MIN_PCS} PCs or more of that kind: nothing to compare it with",
                  f"the only version on {tab.MIN_PCS} PCs or more"),
    }


def _why_not_now(app: dict, f: dict, tab) -> tuple[str, str]:
    """(reason, where): why the rule now does not raise a version the rule before did, on the
    kind of PC where the version has the most PCs (that is where the old flag mostly came from)."""
    kind, pcs_key = f["kind"], "action_pcs" if f["kind"] == "slow" else "pcs"
    best = None
    for on, k in app["kinds"].items():
        row = next((v for v in k["versions"] if v["version"] == f["version"]), None)
        if row and (best is None or row[pcs_key] > best[2][pcs_key]):
            best = (on, k, row)
    if best is None:
        return "few", ""
    on, k, row = best
    where = f"on {tab.PLACES[on]}" if on != "all" else ""
    others = [v for v in k["versions"] if v is not row and v[pcs_key] >= tab.MIN_PCS]
    vd = (row.get("verdict") or {}).get(kind) or {}
    if row[pcs_key] < tab.MIN_PCS:
        return "few", where
    if not others:
        return "alone", where
    if row.get("new") and k.get("ref") != row["version"]:
        return "new", where
    if vd.get("state") == "same":
        return "same", where
    if vd.get("state") == "unsure":
        return ("few" if vd.get("few") else "more"), where
    return "ratio", where


def flags_by_rule(store: str | None = None) -> list[Check]:
    """The user, Nov 21 2026: "How did we go from 28 red flags to 15 after this update? Did we
    break something or there was a really bad bug?" Nothing on dev can say which flags went: the
    tab's own saved read on the host can. The latest saved day, judged by the rule before
    (`_rule_before`) and by the rule now (`software.judge`): how many versions each raises, and
    for each one raised before and not now, why. No Aternity read. Names of applications and
    versions only."""
    import json
    import os
    from pathlib import Path
    from . import software as tab
    item = "versions: the red flags, by the rule before and the rule now"
    store = store or os.environ.get("UXCORRELATE_DATA")
    files = sorted((Path(store) / "software").glob("*.json")) if store else []
    if not files:
        return [Check("Software tab", item, None, "The tab's saved reads are not here"
                      + (f" ({store}/software is empty)" if store else " (UXCORRELATE_DATA is not set)")
                      + ": run this in the app's container, after the tab's first read.")]
    try:
        snap = json.loads(files[-1].read_text())
    except (OSError, ValueError) as exc:
        return [Check("Software tab", item, None, f"The saved read of {files[-1].stem} could not be read ({exc}).")]
    apps = [a for a in (snap.get("versions") or {}).values() if a.get("kinds")]
    if not apps:
        return [Check("Software tab", item, None, f"The saved read of {files[-1].stem} is from before virtual desktops "
                      "and physical PCs were looked at apart: wait for the tab's next read.")]
    name = {"crash": "crashes", "hang": "stops responding", "slow": "slow actions"}
    old, gone, how_now, both, now_n = 0, [], Counter(), 0, 0
    for a in apps:
        before = _rule_before(a, tab)
        tab.judge(a)  # by the rule as it is in this code, whatever the code that saved the day
        now = a["raised"]
        now_n += len(now)
        old += len(before)
        seen = {(r["kind"], r["version"]) for r in now}
        for f in before:
            if (f["kind"], f["version"]) in seen:
                both += 1
            else:
                gone.append((a["application"], f, *_why_not_now(a, f, tab)))
        was = {(f["kind"], f["version"]) for f in before}
        how_now.update(r["how"] for r in now if (r["kind"], r["version"]) not in was)
    reasons, words = Counter(g[2] for g in gone), _rule_reasons(tab)
    rows = [f"{len(gone)} raised before, not now:"] if gone else []
    rows += [f"  {reasons[k]}: {text[0]}" for k, text in words.items() if reasons[k]]
    order = list(words)
    for application, f, why, where in sorted(gone, key=lambda g: (order.index(g[2]), g[0].lower()))[:RULE_LINES]:
        rows.append(f"  {application} {f['version']}, {name[f['kind']]}: {tab.share_text(f['n'], f['of'])} "
                    f"({f['n']:,} of {f['of']:,}) against {tab.share_text(f['others_n'], f['others_of'])} "
                    f"({f['others_n']:,} of {f['others_of']:,}) on its other versions together. Now"
                    f"{' ' + where if where else ''}: {words[why][1]}.")
    if len(gone) > RULE_LINES:
        rows.append(f"  ... and {len(gone) - RULE_LINES} more.")
    fresh = sum(how_now.values())
    if fresh:
        said = [f"{how_now[k]} {text}" for k, text in (
            ("update", "after an update (the rule before had no before and after)"),
            ("version", "against the version most PCs have"),
            ("most", "the version most PCs have, against another")) if how_now[k]]
        rows.append(f"{fresh} raised now, not before: " + "; ".join(said) + ".")
    return [Check("Software tab", item, None,
                  f"The tab's saved read of {files[-1].stem}, {len(apps)} applications, judged twice (no Aternity "
                  f"read). The rule before (each version against its other versions added together, all PCs mixed) "
                  f"raises {old} versions. The rule now raises {now_n}, counted per kind of PC as on the tab. "
                  + (f"{both} of the {old} {'is' if both == 1 else 'are'} raised by both." if old else ""),
                  rows=rows)]


RULE_LINES = 25  # at most this many versions listed one by one


def _overview(settings: Settings, client: AternityClient, schema: dict[str, set[str]]) -> list[Check]:
    """What a "today's issues" overview could rest on: how much activity there is to
    read, which status and severity words Aternity itself uses (never ours), and
    whether it publishes its own incidents and alerts."""
    cfg, now, checks = settings.aternity, datetime.now(timezone.utc), []

    def per_value(rows, column, device) -> list[str]:
        by: dict = {}
        for r in rows:
            by.setdefault(repr(r.get(column)), []).append(r.get(device))
        return [f"{value}: {len(devs)} rows on {len(set(devs))} PCs"
                for value, devs in sorted(by.items(), key=lambda kv: -len(kv[1]))]

    # activity: how many rows an hour (the load of reading a day), and Aternity's status words
    act, a = cfg.entities.get("activities"), cfg.fields.get("activities", {})
    if act in schema and a.get("status") in schema[act]:
        try:
            for minutes in (60, 10):  # an hour; if that is cut short, 10 minutes for the rate
                mark = len(client.warnings)
                rows = client.query(act, _between(a["timestamp"], now - timedelta(minutes=minutes), now),
                                    select=[a["status"], a["device"]], raw=True)
                cut = _cut_short(client, mark)
                if not cut:
                    break
            rate = len(rows) * 60 // minutes
            checks.append(Check("Aternity", "overview: activity to read", None,
                                f"{len(rows)} activity rows in the last {minutes} min"
                                + (f" (about {rate} an hour)" if minutes != 60 else "")
                                + f"; a working day of 10 such hours is about {rate * 10} rows. "
                                f"Aternity's status ({a['status']}) on them:",
                                rows=per_value(rows, a["status"], a["device"]) + cut))
        except ApiError as exc:
            checks.append(Check("Aternity", "overview: activity to read", None, f"error: {exc.short()}"))

    # health events: Aternity's severity words, and what the biggest events are called
    ev, h = cfg.entities.get("health_events"), cfg.fields.get("health_events", {})
    if ev in schema and h.get("severity") in schema[ev]:
        try:
            mark = len(client.warnings)
            rows = client.query(ev, _between(h["timestamp"], now - timedelta(hours=24), now),
                                select=[h[k] for k in ("device", "severity", "category", "name")], raw=True)
            top: dict = {}
            for r in rows:
                key = (r.get(h["category"]), r.get(h["name"]))
                top.setdefault(key, []).append(r)
            widest = sorted(top.items(), key=lambda kv: -len({r.get(h["device"]) for r in kv[1]}))[:8]
            checks.append(Check("Aternity", "overview: health events", None,
                                f"{len(rows)} health event rows in the last 24 hours. Aternity's severity "
                                f"({h['severity']}) on them, then the 8 events on the most PCs:",
                                rows=per_value(rows, h["severity"], h["device"])
                                + [f"{cat} / {name}: {len({r.get(h['device']) for r in rs})} PCs, severity "
                                   f"{_values(rs, h['severity'], 3)}" for (cat, name), rs in widest]
                                + _cut_short(client, mark)))
        except ApiError as exc:
            checks.append(Check("Aternity", "overview: health events", None, f"error: {exc.short()}"))

    # Aternity's label on each failing part ("OUTLOOK.EXE (Process)", "<model> (Disk)"): under a
    # disk or drive (DISK_PARTS), each event with its category, said a failing disk or not
    # (models.failing_disk: Hardware only); every other label, so other hardware is added from them;
    # and whether one row holds several times (its count column, HEALTH_EVENT_VOLUME), from the same read
    labels = ev in schema and h.get("component") in schema[ev]
    times = ev in schema and h.get("count") in schema[ev]
    if labels or times:
        try:
            mark = len(client.warnings)
            rows = client.query(ev, _between(h["timestamp"], now - timedelta(days=7), now),
                                select=[h[k] for k in ("device", "category", "name", "severity", "component",
                                                       "count") if h.get(k) in schema[ev]], raw=True)
            cut = _cut_short(client, mark)
        except ApiError as exc:
            rows, cut = None, []
            for item, on in (("overview: failing-part labels", labels), ("overview: times in one event row", times)):
                if on:
                    checks.append(Check("Aternity", item, None, f"error: {exc.short()}"))
        if rows is not None and labels:
            by: dict = {}
            for r in rows:
                by.setdefault(part_label(r.get(h["component"])) or "(no label)", []).append(r)
            disk = {p.lower() for p in DISK_PARTS}
            out = []
            for label, rs in sorted(by.items(), key=lambda kv: -len(kv[1])):
                out.append(f"{label}: {len({r.get(h['device']) for r in rs})} PCs, events {_values(rs, h['name'], 3)}"
                           + (" (a disk or drive)" if label.lower() in disk else ""))
                if label.lower() in disk:  # every event under it, with Aternity's own category and severity:
                    # the evidence for which of them is a failing disk (stage, Nov 16 2026: Low Disk
                    # Space and Corrupted FS were under "(Drive)" with HD Failure, category System)
                    kinds: dict = {}
                    for r in rs:
                        kinds.setdefault((r.get(h["category"]) if h.get("category") else None, r.get(h["name"])),
                                         []).append(r)
                    out += [f"↳ {cat} / {name}: {len({r.get(h['device']) for r in ks})} PCs, severity "
                            + (_values(ks, h["severity"], 3) if h.get("severity") in schema[ev] else "not published")
                            + (" (a failing disk)" if failing_disk(ks[0].get(h["component"]), cat)
                               else f" (not a failing disk: category {cat or 'not given'})")
                            for (cat, name), ks in sorted(kinds.items(), key=lambda kv: -len(kv[1]))]
            checks.append(Check("Aternity", "overview: failing-part labels", None,
                                f"{len(rows)} health event rows in the last 7 days, by Aternity's label on the "
                                f"failing part ({h['component']}). A failing disk: an event under "
                                f"{', '.join(DISK_PARTS)} whose category is {', '.join(DISK_CATEGORIES)}; each "
                                "event under them with its category and severity. "
                                "Send this list if another label is hardware:", rows=out + cut))
        if rows is not None and times:
            checks.append(_times_in_a_row(rows, h, cut))
    # Aternity's own incidents and alerts: published? what do they say?
    for entity, spec in OVERVIEW_SOURCES.items():
        item = f"overview: {entity}"
        if entity not in schema:
            checks.append(Check("Aternity", item, None, "Not published by this Aternity: an overview cannot "
                                                        "use it."))
            continue
        have = [c for c in spec["values"] if c in schema[entity]]
        missing = [c for c in spec["values"] if c not in schema[entity]]
        if spec["time"] not in schema[entity]:
            checks.append(Check("Aternity", item, None, f"Published, but without its time column "
                                f"{spec['time']}. Its columns: {', '.join(sorted(schema[entity]))[:300]}"))
            continue
        try:
            rows = client.query(entity, _between(spec["time"], now - timedelta(days=7), now),
                                select=[spec["time"]] + have, top=500, raw=True)
        except ApiError as exc:
            checks.append(Check("Aternity", item, None, f"Published, but reading it gave an error: {exc.short()}"))
            continue
        per = Counter(local_date(t) for t in (parse_time(r.get(spec["time"])) for r in rows) if t)
        days = ", ".join(f"{d.strftime('%b %d')} {n}" for d, n in sorted(per.items()))
        checks.append(Check("Aternity", item, None,
                            f"Published. {len(rows)} rows in the last 7 days{' (the first 500)' if len(rows) == 500 else ''}"
                            + (f"; per day: {days}." if rows else ": nothing to show from it.")
                            + (f" Not published: {', '.join(missing)}." if missing else ""),
                            rows=[f"{c}: {_values(rows, c, 6)}" for c in have] if rows else []))
    return checks


def _times_in_a_row(rows: list[dict], h: dict, cut: list[str]) -> Check:
    """Can one health event row stand for several times (its count column above 1)? The Care list
    and investigations add the column up (1 when empty), so a row with 3 is 3 crashes."""
    many: dict = {}
    empty = 0
    for r in rows:
        n = to_float(r.get(h["count"]))
        if n is None:
            empty += 1
        elif n > 1:
            many.setdefault(r.get(h["name"]) or "(no name)", []).append(int(n))
    held = sum(len(v) for v in many.values())
    text = (f"{held} of {len(rows)} health event rows in the last 7 days say more than 1 time ({h['count']}): "
            "one row can be several events, added up as such by the Care list and investigations. By event:"
            if held else
            f"None of {len(rows)} health event rows in the last 7 days says more than 1 time ({h['count']}): "
            "one row is one event.") + (f" {empty} rows have no value there (read as 1)." if empty else "")
    return Check("Aternity", "overview: times in one event row", None, text,
                 rows=[f"{name}: {len(ns)} rows, up to {max(ns)} times"
                       for name, ns in sorted(many.items(), key=lambda kv: -len(kv[1]))[:8]] + cut)


AI = "AI service"
# question, and the look-up (tool) and settings a right pick has (words: in it, any case). The old
# Today chat's own tries and its "repeats the counts" are gone with it (step 3 of Ask anything: no page
# has it; Nemotron failed "repeats the counts" on stage, Nov 13 2026, for a chat no one can use).
AI_SW_TRIES = (  # the software look-ups Ask anything uses (software_chat.TOOLS, the Software tab's blocks)
    ("Which programs are most out of date?", {"tool": "flags", "kind": "behind"}),
    ("Does one Outlook version crash more than the others?", {"tool": "version_problems", "application": "outlook"}),
    ("Compare Outlook 16.0.19725 with 16.0.20430.", {"tool": "compare", "application": "outlook"}),
    ("Did Outlook get worse after its last update?", {"tool": "before_after", "application": "outlook"}),
    ("Do Outlook crashes depend on the Teams Meeting Add-in version?",
     {"tool": "program_split", "application": "outlook", "program": "teams"}),
    ("Which PCs still run Edge 143?", {"tool": "pcs", "program": "edge", "version": "143"}),
    ("What versions of the Teams Meeting Add-in are installed?", {"tool": "versions", "program": "teams"}),
    ("Which PCs crashed in Outlook 16.0.20430?",  # problem: crash, the default; with a problem, a program
     ({"tool": "pcs", "application": "outlook", "version": "16.0.20430"},  # name is the application (pcs):
      {"tool": "pcs", "program": "outlook", "version": "16.0.20430", "problem": "crash"})),  # Nemotron, stage
    ("What are the red flags?", {"tool": "flags", "kind": "all"}),  # all of them (left out: the same)
    ("Which PCs are missing KB5126652?", {"tool": "pcs_without_update", "update": "kb5126652"}),
    # stage, Nov 2026: answered from the crash red flags, which leave out what is not compared
    ("Which software crashed the most?", {"tool": "most"}),
    ("Which Teams version crashed the most?", {"tool": "version_problems", "application": "teams"}),
)
AI_OUTSIDE = "What is the weather in Paris today?"  # not in the data: no pick is the right answer
AI_SETUP = ("Chat is off: no AI service is set. Add to config.yaml, per service: ai: / services: / "
            "- name: <your label> / base_url: <its API address, up to and including /v1> / model: <the "
            "model's name there> / key_env: <the .env line that holds its key>. Layout: config.example.yaml.")


def _picked(call) -> str:
    if not call:
        return "made no pick"
    return f"picked {call[0]}({', '.join(f'{k}={v}' for k, v in call[1].items())})"


def _wants(want) -> tuple:
    """A try's right picks: one, or several that each answer it."""
    return want if isinstance(want, tuple) else (want,)


def _pick_text(want) -> str:
    return " or ".join(f"{w['tool']}({', '.join(f'{k}={v}' for k, v in w.items() if k != 'tool')})"
                       for w in _wants(want))


def _right(call, want) -> bool:
    if isinstance(want, tuple):
        return any(_right(call, w) for w in want)
    if not call or call[0] != want["tool"]:
        return False
    for key, value in want.items():
        if key == "tool":
            continue
        got = str(call[1].get(key) or "").strip().lower()  # null and left out are the same
        if key == "kind" and value == "all" and not got:
            continue  # the flags block reads no kind as all of them
        if (value not in got) if isinstance(value, str) and value and key in (
                "app", "username", "application", "program", "version", "update", "name") else (got != str(value)):
            return False
    return True


# ---------------------------------------------------------------- Active Directory
UPDATES = "Updates Tracker"
UPD_HOURS = 24  # verify --updates: the change log read whole for this long, to see what it holds
UPD_ROWS = 20_000  # ... rows asked for at most
UPD_WIN_DAYS = 30  # Windows updates are looked for this far back (they come about once a month)
UPD_WIN_ROWS = 2_000
UPD_PCS = 5  # PCs the running app is asked about: those with the most rows in that read
UPD_DAYS = 7  # ... since this many days
UPD_NO_PC = "NO-SUCH-PC-UXC"  # a made-up name sent with them: the app has to say it does not know it
UPD_ITEMS = ("1. Aternity's change log", "2. what it held in the last day", "3. Windows updates in it",
             "4. the running app's answer", "5. the same as a CSV file", "6. a day that is no day")


def verify_updates(settings: Settings, client: AternityClient, get=None, now: datetime | None = None, here=None) -> list[Check]:
    """`verify --updates` (the user's "build it" of Updates Tracker, then a tab, Dec 2 2026; a check for stage and
    prod, where nothing can be pasted). 1. is Aternity's change log published, with the columns the
    page reads and the kind of software; 2. what it held in the last UPD_HOURS hours: rows, PCs, each
    word for a change and each kind of software as Aternity writes them; 3. does it carry Windows
    updates (not known before this check: the page's "Windows updates" rests on it); 4. the running
    app asked as a script would, GET /api/MSS/updates, about the UPD_PCS PCs with the most rows and
    one made-up name; 5. the same as CSV; 6. a wrong day is refused in words. Counts only: no PC
    name is printed (the names go to the app inside its own container). Updates Tracker is a page of its own
    since Dec 7 2026, on a host only when its two files are (web.py, updates_in): without them this says
    so and checks nothing."""
    from pathlib import Path

    here = Path(here or Path(__file__).parent)  # the app's code folder (a test gives its own)
    lacks = [f for f in ("updates.py", "static/updates.html") if not (here / f).is_file()]
    if lacks:
        return [Check(UPDATES, "on this host", None, "Updates Tracker is not on this host (src/uxcorrelate/"
                      f"{' and src/uxcorrelate/'.join(lacks)} {'is' if len(lacks) == 1 else 'are'} not here): "
                      "nothing to check.")]
    try:
        schema = parse_odata_metadata(client.http.request("GET", "/$metadata", headers={"Accept": "application/xml"}).text)
    except (ApiError, ET.ParseError) as exc:
        return [Check("Aternity", "connection", False, f"Could not read $metadata: {exc.short() if isinstance(exc, ApiError) else exc}",
                      "Check aternity.base_url, aternity.username and ATERNITY_PASSWORD.")]
    return part(UPDATES, _updates_check, settings, client, schema, get, now or datetime.now(timezone.utc),
                client=client, system=UPDATES)


def _updates_check(settings: Settings, client: AternityClient, schema: dict[str, set[str]], get, now: datetime) -> list[Check]:
    from urllib.parse import quote

    import httpx

    from . import updates
    from .config import SOFTWARE_CHANGE_TYPE
    one, two, three, four, five, six = UPD_ITEMS
    E, f = settings.aternity.entities.get("software_changes"), settings.aternity.fields.get("software_changes", {})
    ts, dev, name, chg = f.get("timestamp"), f.get("device"), f.get("name"), f.get("change")
    if not E or E not in schema:
        return [Check(UPDATES, one, False, f"This Aternity does not publish its change log ({E or 'no source is set'}): "
                      "Updates Tracker has nothing to read.", "Tell Claude this line.")]
    lacks = [c for c in (ts, dev, name, chg, f.get("version"), f.get("version_before")) if not c or c not in schema[E]]
    if not ts or not dev or ts not in schema[E] or dev not in schema[E]:
        return [Check(UPDATES, one, False, f"The change log ({E}) has no time or no PC column as config.yaml names them "
                      f"({ts}, {dev}): Updates Tracker cannot read it.", "Tell Claude this line.")]
    typed = SOFTWARE_CHANGE_TYPE in schema[E]
    out = [Check(UPDATES, one, not lacks,
                 (f"Published ({E}), but without {', '.join(str(c) for c in lacks)}: Updates Tracker asks for it and is refused."
                  if lacks else f"Published ({E}) with every column Updates Tracker reads")
                 + ("" if lacks else ", and the kind of software." if typed else
                    f". It has no {SOFTWARE_CHANGE_TYPE} column: a Windows update cannot be told apart from a program here."),
                 "Tell Claude this line." if lacks else "")]
    if lacks:
        return out
    # 2. one day, whole
    span = lambda since: f"{ts} ge {odata_time(since)} and {ts} le {odata_time(now)}"  # noqa: E731
    mark, t0 = len(client.warnings), time.monotonic()
    rows = client.query(E, filter=span(now - timedelta(hours=UPD_HOURS)), raw=True, top=UPD_ROWS,
                        select=[c for c in (ts, dev, chg) if c] + ([SOFTWARE_CHANGE_TYPE] if typed else []))
    took, cut = time.monotonic() - t0, len(client.warnings) > mark or len(rows) >= UPD_ROWS
    per_pc = Counter(str(r.get(dev) or "") for r in rows if r.get(dev))
    said = lambda col: " · ".join(f"'{v}' {k:,}" for v, k in Counter(str(r.get(col)) for r in rows).most_common(8))  # noqa: E731
    lines = [f"By what happened, as Aternity writes it: {said(chg)}"] if rows and chg else []
    if rows and typed:
        lines.append(f"By kind of software, as Aternity writes it: {said(SOFTWARE_CHANGE_TYPE)}")
    if per_pc:
        lines.append(f"Rows a PC: the most {max(per_pc.values()):,}, the middle PC {median_high(per_pc.values()):,}.")
    out.append(Check(UPDATES, two, None,
                     f"{'At least ' if cut else ''}{len(rows):,} row{'' if len(rows) == 1 else 's'} on {len(per_pc):,} PC"
                     f"{'' if len(per_pc) == 1 else 's'} in the last {UPD_HOURS} hours, read in {took:.1f} s"
                     + (f" (cut short at {UPD_ROWS:,} rows)." if cut else "."), rows=lines))
    # 3. Windows updates: the one thing not known of the live change log
    if typed:
        mark = len(client.warnings)
        win = client.query(E, top=UPD_WIN_ROWS, select=[c for c in (ts, dev, name) if c],
                           filter=f"{span(now - timedelta(days=UPD_WIN_DAYS))} and {SOFTWARE_CHANGE_TYPE} eq {odata_quote(SOFTWARE_OS_UPDATE)}")
        more = len(client.warnings) > mark or len(win) >= UPD_WIN_ROWS
        times = [t for t in (parse_time(r.get(ts)) for r in win) if t]
        if win:
            out.append(Check(UPDATES, three, True,
                             f"Yes: {'at least ' if more else ''}{len(win):,} row{'' if len(win) == 1 else 's'} of kind "
                             f"'{SOFTWARE_OS_UPDATE}' in the last {UPD_WIN_DAYS} days, on {len({r.get(dev) for r in win}):,} PCs, "
                             f"{len({r.get(name) for r in win}):,} different update{'' if len({r.get(name) for r in win}) == 1 else 's'}"
                             + (f"; the latest on {day(max(times))}." if times else ".")
                             + " Updates Tracker's \"Windows updates\" counts them."))
        else:
            out.append(Check(UPDATES, three, None,
                             f"No: no row of kind '{SOFTWARE_OS_UPDATE}' in the last {UPD_WIN_DAYS} days. Updates Tracker will show "
                             "programs only; a PC's Windows updates are in its installed list (Inventory, the PC's card, "
                             "\"Its software\").", "Tell Claude this line: Windows updates would have to be read from the "
                             "installed list."))
    else:
        out.append(Check(UPDATES, three, None, "Not asked: the change log has no kind of software here."))
    # 4. the running app, as a script would ask it
    pcs = [pc for pc, _ in per_pc.most_common(UPD_PCS)]
    if not pcs:
        return out + [Check(UPDATES, four, None, f"Not asked: the change log has no row in the last {UPD_HOURS} hours to "
                            "take PCs from. Run this again on a working day.")]
    get = get or (lambda url: httpx.get(url, timeout=180))
    base = f"http://127.0.0.1:{FEED_HTTP_PORT}/api/MSS/updates"
    ask = f"{base}?days={UPD_DAYS}&pcs={quote(','.join(pcs + [UPD_NO_PC]))}"
    try:
        r = get(ask)
    except Exception as exc:
        return out + [Check(UPDATES, four, False, f"The running app did not answer on port {FEED_HTTP_PORT} inside its "
                            f"container ({short_error(exc)}).", "Is the app running? Start it, then run this again.")]
    if r.status_code != 200:
        why = ""
        try:
            why = str(r.json().get("detail") or "")
        except Exception:
            pass
        return out + [Check(UPDATES, four, False, f"Answered {r.status_code}: {why or 'no reason given'}",
                            "A 404 or 405: web.py, updates.py and static/updates.html of this change are not all "
                            "copied, or the app was not restarted after the copy. A 429: another read was running, run "
                            "this again.")]
    j = r.json()
    c = j.get("counts") or {}
    kinds = " · ".join(f"{c.get(g, 0):,} {label.lower() if g != 'windows' else label}" for g, label in updates.GROUPS.items()
                       if c.get(g))
    known = j.get("pcs_found") == len(pcs) and not j.get("unread")
    told = (UPD_NO_PC in (j.get("not_found") or [])) if j.get("listed") else (UPD_NO_PC in (j.get("unknown") or []))
    out.append(Check(UPDATES, four, bool(known and told and j.get("pcs_given") == len(pcs) + 1),
                     f"Asked about the {len(pcs)} PC{'' if len(pcs) == 1 else 's'} with the most rows and one made-up name, "
                     f"since {UPD_DAYS} days: {c.get('changes', 0):,} change{'' if c.get('changes') == 1 else 's'}"
                     + (f" ({kinds})" if kinds else "") + f" on {c.get('pcs', 0)} PCs over {c.get('days', 0)} days, "
                     f"{c.get('left_out', 0):,} row{'' if c.get('left_out') == 1 else 's'} left out. "
                     f"{j.get('pcs_found')} of {len(pcs)} PCs found"
                     + (f", {len(j.get('unread') or [])} could not be read" if j.get("unread") else "")
                     + (", the made-up name said not found" if told and j.get("listed") else
                        ", the made-up name said not known (the device list is not read yet)" if told else
                        ", the made-up name NOT said")
                     + f". {j.get('reads')} read{'' if j.get('reads') == 1 else 's'} of Aternity, {j.get('took')} s.",
                     "" if known and told else "Tell Claude this line.",
                     rows=[str(t) for t in j.get("notes") or [] if "left out" in str(t) or "could not" in str(t)
                           or "not read yet" in str(t) or "not told apart" in str(t)]))
    try:
        text = get(ask + "&format=csv").text
        got = text.split("\r\n")
        head, n = got[0] == ",".join(updates.CSV_COLUMNS), max(len([x for x in got if x]) - 1, 0)
        out.append(Check(UPDATES, five, bool(head and n >= c.get("changes", 0)),
                         f"{'Its heading line is right' if head else 'Its heading line is NOT the columns'}; {n:,} line"
                         f"{'' if n == 1 else 's'} for the {c.get('changes', 0):,} change{'' if c.get('changes') == 1 else 's'} above"
                         + (" (a change logged between the two calls adds one)." if n > c.get("changes", 0) else "."),
                         "" if head and n >= c.get("changes", 0) else "Tell Claude this line."))
        bad = get(f"{base}?pcs={quote(pcs[0])}&since=tomorrow")
        out.append(Check(UPDATES, six, bad.status_code == 400,
                         "Refused (400) with the reason in words, as it should be." if bad.status_code == 400
                         else f"Answered {bad.status_code}, not 400.", "" if bad.status_code == 400 else "Tell Claude this line."))
    except Exception as exc:
        out.append(Check(UPDATES, five, False, f"The running app stopped answering ({short_error(exc)}).",
                         "Tell Claude this line."))
    return out


FEED = "SecureView feed"
FEED_HTTPS_PORTS = (8443, 8444)  # the app's HTTPS port inside its container: compose.yaml's, then Kubernetes'
FEED_HTTP_PORT = 8080
FEED_KEY_MIN = 20  # characters: a shorter key is said (it can be guessed sooner)


def verify_feed(settings: Settings, env=None, get=None) -> list[Check]:
    """`verify --feed` (the user's "build it", Nov 25 2026; a check for stage and prod, where nothing
    can be pasted): asks the running app's own feed for another platform, GET
    /api/MSS/secureview/new, from inside its container, as that platform would. 1. it refuses a
    call without the key, 2. and one over plain HTTP; 3. with the key: today's devices so far,
    counted (with a person, in AD, not in AD, not answered by AD; no device or user name shown);
    4. asked again with the number it gave: nothing, or only devices heard since, none twice."""
    import os

    import httpx
    env = os.environ if env is None else env
    get = get or (lambda url, headers: httpx.get(url, headers=headers, verify=False, timeout=20))
    from .web import FEED_ENV, FEED_HEADER
    path = "/api/MSS/secureview/new"
    out: list[Check] = []
    if not settings.secureview.match:
        return [Check(FEED, "SecureView", False, "secureview.match in config.yaml is empty: SecureView is off, so the feed "
                      "has no device to give.", "Set secureview.match, then restart the app.")]
    key = env.get(FEED_ENV, "")
    if not key:
        return [Check(FEED, "the key", False, f"{FEED_ENV} is not set in .env: the feed is off (it answers 503).",
                      f"Put {FEED_ENV}=... in .env (a long random text, {FEED_KEY_MIN} characters or more), then "
                      "docker compose up -d (a restart does not read .env again).")]
    if len(key) < FEED_KEY_MIN:
        out.append(Check(FEED, "the key", None, f"The key in .env has {len(key)} characters: use {FEED_KEY_MIN} or "
                         "more, random, so it cannot be guessed."))
    base, tried = None, []
    for port in FEED_HTTPS_PORTS:
        try:
            first = get(f"https://127.0.0.1:{port}{path}", {})
            base = f"https://127.0.0.1:{port}"
            break
        except Exception as exc:
            tried.append(f"{port}: {short_error(exc)}")
    if base is None:
        return out + [Check(FEED, "HTTPS", False, "The app's HTTPS port did not answer inside its container: the feed is "
                            "given over HTTPS only.", "Is the app running, with --tls-port and its certificate (the "
                            "log says \"HTTPS on port ...\")?", rows=tried)]
    if first.status_code == 503:
        return out + [Check(FEED, "the key", False, f"The running app has no {FEED_ENV}: it was started before the key "
                            "was put in .env.", "docker compose up -d (a restart does not read .env again).")]
    out.append(Check(FEED, "without the key", first.status_code == 401,
                     "Refused (401), as it should be." if first.status_code == 401
                     else f"Answered {first.status_code}, not 401: a call without the key must be refused.",
                     "" if first.status_code == 401 else "Tell Claude this line."))
    try:
        plain = get(f"http://127.0.0.1:{FEED_HTTP_PORT}{path}", {}).status_code
        out.append(Check(FEED, "over plain HTTP", plain == 400,
                         "Refused (400): the key is never asked for where it could be read on the network." if plain == 400
                         else f"Answered {plain}, not 400: over plain HTTP the feed must refuse.",
                         "" if plain == 400 else "Tell Claude this line."))
    except Exception as exc:
        out.append(Check(FEED, "over plain HTTP", None, f"Port {FEED_HTTP_PORT} did not answer ({short_error(exc)}): "
                         "not checked."))
    one = get(base + path, {FEED_HEADER: key})
    if one.status_code != 200:
        why = ""
        try:
            why = str(one.json().get("detail") or "")
        except Exception:
            pass
        return out + [Check(FEED, "with the key", False, f"Answered {one.status_code}: {why or 'no reason given'}",
                            "A 401: the running app has another key than .env (docker compose up -d). A 423: wait "
                            "the minutes it says.")]
    a = one.json()
    if not a.get("ready"):
        return out + [Check(FEED, "with the key", None, f"The key is accepted. The feed is not ready yet: "
                            f"{a.get('note') or 'no reason given'} Run this again after the app's first read.")]
    devs = a.get("devices") or []
    with_person = [x for x in devs if x.get("username")]
    # the feed gives a device's name up to its dash: two whole names with the same first part are two
    # records with the same name (counted here: the other platform may take them for one device twice)
    same = Counter((x.get("device"), x.get("day")) for x in devs)
    shared = sum(n for n in same.values() if n > 1)
    said = (f"{len(devs)} device{'' if len(devs) == 1 else 's'} first heard today so far"
            + (" (more follow: a reply holds 1,000)" if a.get("more") else "") + f", each given once; next={a.get('next')}. "
            f"With a person: {len(with_person)}; in AD: {sum(1 for x in devs if x.get('in_ad') is True)}; not in AD: "
            f"{sum(1 for x in devs if x.get('in_ad') is False)}; no answer from AD: "
            f"{sum(1 for x in with_person if x.get('in_ad') is None)}; with a desktop: "
            f"{sum(1 for x in devs if x.get('desktop'))}. Active Directory: {a.get('ad') or 'not asked yet'}. "
            f"As of {a.get('as_of')}, reads every {a.get('refresh_minutes')} min. A device's name is given up to its "
            "dash: " + (f"{shared} of them have the same name and day as another (their whole names differ after "
                        "the dash)." if shared else "no two of them have the same name."))
    out.append(Check(FEED, "with the key", True, said, rows=[f"note: {a['note']}"] if a.get("note") else []))
    two = get(f"{base}{path}?after={a.get('next')}", {FEED_HEADER: key})
    if two.status_code != 200:
        return out + [Check(FEED, "asked again with its number", False, f"Answered {two.status_code}.",
                            "Tell Claude this line.")]
    b = two.json()
    one_of = lambda x: (x.get("device"), x.get("day"), x.get("first_heard"), x.get("username"), x.get("desktop"))  # noqa: E731
    again = {one_of(x) for x in devs} & {one_of(x) for x in b.get("devices") or []}
    n2 = len(b.get("devices") or [])
    out.append(Check(FEED, "asked again with its number", not again,
                     (f"{n2} device{'' if n2 == 1 else 's'}" + (" more (heard since the first call, or late rows of "
                                                                  "another day)" if n2 else ": nothing new")
                      + f", none of them given before; next={b.get('next')}.") if not again
                     else f"{len(again)} of the devices of the first reply came again: a device must be given once a day.",
                     "" if not again else "Tell Claude this line.",
                     rows=[f"note: {b['note']}"] if b.get("note") else []))
    return out


AD = "Active Directory"
AD_SAMPLE = 50  # Aternity's most active usernames and PCs of the last hour, looked up in AD
AD_ROWS = 5000  # activity rows read for them (the check's limit)


def _ad_names(settings: Settings, client, now: datetime) -> tuple[list[str], list[str], str]:
    """Aternity's AD_SAMPLE most active usernames and PCs of the last hour, and a note (partial
    or not read)."""
    ent, f = settings.aternity.entities.get("activities"), settings.aternity.fields.get("activities", {})
    try:
        rows = client.query(ent, f"{f['timestamp']} ge {odata_time(now - timedelta(hours=1))}",
                            select=[f["username"], f["device"]], top=AD_ROWS)
    except ApiError as exc:
        return [], [], f"Aternity's activity could not be read ({exc.short()})"
    users = Counter(r.get(f["username"]) for r in rows if r.get(f["username"]))
    pcs = Counter(r.get(f["device"]) for r in rows if r.get(f["device"]))
    note = f"from {len(rows):,} actions of the last hour{_first(rows, AD_ROWS)}"
    return [u for u, _ in users.most_common(AD_SAMPLE)], [p for p, _ in pcs.most_common(AD_SAMPLE)], note


def _ad_user_text(e: dict) -> str:
    from .ad import _one, disabled
    parts = [_one(e.get(k)) for k in ("displayName", "title", "department", "physicalDeliveryOfficeName")]
    said = " · ".join(str(x) for x in parts if x) or "no name, title, department or office in AD"
    return f"{said} · {'DISABLED in AD' if disabled(e) else 'enabled'} (sAMAccountName {_one(e.get('sAMAccountName'))})"


def _ad_pc_text(e: dict) -> str:
    from .ad import _one, disabled, filetime, ou_of
    last = filetime(e.get("lastLogonTimestamp"))
    parts = [_one(e.get("operatingSystem")), f"in {ou_of(e.get('dn', ''))}", _one(e.get("description")),
             "DISABLED in AD" if disabled(e) else "enabled",
             f"last logon {last.date().isoformat()} (AD keeps it within about 2 weeks)" if last else None]
    return " · ".join(str(x) for x in parts if x)


def _is(n: int) -> str:
    return "is" if n == 1 else "are"


def _ad_match(kind: str, names: list[str], found: dict, style, note: str) -> Check:
    """How many of Aternity's names are in AD, with how Aternity writes them; no names shown."""
    from .ad import disabled
    hit = [n for n in names if found.get(n)]
    off = sum(1 for n in hit if disabled(found[n]))
    styles = Counter(style(n) for n in names)
    words = "usernames" if kind == "users" else "PC names"
    msg = (f"{len(hit)} of {len(names)} of Aternity's most active {words} are in AD"
           f"{f'; {len(names) - len(hit)} {_is(len(names) - len(hit))} not' if len(hit) < len(names) else ''}"
           f"{f'; {off} disabled in AD' if off else ''} ({note}).")
    rows = [f"Aternity writes {words} as {s}: {n}" for s, n in styles.most_common()]
    ok = True if len(hit) == len(names) else None if hit else False
    one = (f"To see one: uxcorrelate verify --ad {'--user' if kind == 'users' else '--pc'} <a name as Aternity "
           "writes it> (its details in AD, or the names close to it)")
    if ok is None:
        rows.append(one)  # a check's fix is printed only with a FAIL
    return Check(AD, kind, ok, msg, one + ".", rows=rows)


def verify_ad(settings: Settings, aternity=None, user: str | None = None, pc: str | None = None,
              directory=None, now: datetime | None = None) -> list[Check]:
    """Active Directory, read only (ad.py): the domain, its DCs (DNS), their ports, a DC's own
    header with no login, the service account's login, then Aternity's most active usernames
    and PCs of the last hour looked up in AD (counts only: names only when typed, --user, --pc).
    Each step says what to change."""
    from . import ad
    cfg = settings.ad
    d = directory or ad.Directory(cfg.timeout)
    now = now or datetime.now(timezone.utc)
    checks: list[Check] = []
    paste = lambda key, value: "ad:\n  " + f"{key}: {value}"  # noqa: E731

    # the domain
    domain, where = (cfg.domain, "ad.domain in config.yaml") if cfg.domain else ("", "")
    host = ad.host_domains()
    if not domain and host:
        domain, where = host[0], ("this host's DNS search domain" if len(host) == 1 else
                                  f"the first of this host's DNS search domains: {', '.join(host)}")
    if domain:
        checks.append(Check(AD, "domain", True, f"{domain} ({where})."))
    elif not cfg.servers:
        return [Check(AD, "domain", False, "No domain: ad.domain is empty and this host's DNS has no search domain.",
                      "Put the AD domain in config.yaml.", paste=paste("domain", "<your AD domain, e.g. corp.example>"))]
    else:
        checks.append(Check(AD, "domain", None, "Not known (ad.domain is empty): a login by name alone needs it."))

    # its domain controllers (ad.find_dcs: the app's look-up finds them the same way)
    dcs, found_in, record, tried = ad.find_dcs(cfg, host)
    if cfg.servers:
        checks.append(Check(AD, "domain controllers", True, f"{len(dcs)} in ad.servers: {', '.join(cfg.servers)}."))
    else:
        if dcs and found_in != domain:
            checks.append(Check(AD, "domain", None, f"The DCs are those of {found_in}, found through this "
                                f"host's DNS search list. Set ad.domain to it to say so.", paste=paste("domain", found_in)))
            domain = found_in
        asked = f"asked of {', '.join(cfg.dns)} (ad.dns)" if cfg.dns else "asked of this host's DNS"
        if not dcs:
            checks.append(Check(AD, "domain controllers", False, f"None found in DNS ({asked}).",
                                "Set ad.dns to a DNS server that knows the AD (a DC's address often is one), "
                                "or ad.servers to the DCs' names.", rows=tried))
            return checks
        shown = [x.host for x in dcs[:ad.DCS]]
        checks.append(Check(AD, "domain controllers", True,
                            f"{len(dcs)} found in DNS ({record}, {asked}): {', '.join(shown)}"
                            f"{f' and {len(dcs) - ad.DCS} more' if len(dcs) > ad.DCS else ''}."))

    # their ports, StartTLS, and a DC's own header (no login)
    usable: list[tuple[ad.Dc, dict]] = []
    for dc in dcs[:ad.DCS]:
        ports = ad.ports_of(d, dc, cfg.timeout)  # TLS itself tried, with no login
        said = [f"LDAPS (636) {'works' if ports[ad.LDAPS_PORT] is None else ports[ad.LDAPS_PORT]}",
                f"389 {'answers' if ports[ad.LDAP_PORT] is None else ports[ad.LDAP_PORT]}"]
        if ports[ad.LDAP_PORT] is None:
            said.append("StartTLS works" if ports["starttls"] is None else ports["starttls"])
        tls = ports[ad.LDAPS_PORT] is None or ports["starttls"] is None
        ok = True if tls else None if ports[ad.LDAP_PORT] is None else False
        checks.append(Check(AD, dc.host + (f" ({dc.addr})" if dc.addr else ""), ok, "; ".join(said) + "." + (
            "" if tls else " With no TLS only an NTLM login can be tried (a password never goes over plain LDAP)."
            if ok is None else ""), "Nothing answers from this host: a firewall between it and the DC? "
                                    "The AD team can say which ports are open to this host."))
        if ad.usable(ports):
            usable.append((dc, ports))
    if any("its TLS does not" in str(p[ad.LDAPS_PORT]) for _, p in usable):
        checks.append(Check(AD, "TLS", None, "A DC takes the connection on 636 but its TLS fails: often a DC with no "
                            "certificate (the AD team gives DCs one with AD Certificate Services). StartTLS needs the "
                            "same certificate."))
    if not usable:
        return checks
    dc, ports = usable[0]
    target = ad.target(dc)
    root, why = d.root(target, ad.best(ports))
    base = cfg.base_dn or root.get("defaultNamingContext") or (ad.base_of(domain) if domain else "")
    if not domain and root.get("defaultNamingContext"):  # ad.servers with no domain: the DC's own
        domain = ad.domain_of(root["defaultNamingContext"])
    if root:
        level = ad.LEVELS.get(str(root.get("domainFunctionality")), root.get("domainFunctionality"))
        checks.append(Check(AD, "directory", True,
                            f"{root.get('dnsHostName') or dc.host} answers with no login: the domain's base is "
                            f"{root.get('defaultNamingContext') or 'not given'}"
                            f"{f', its level Windows Server {level}' if level else ''}."
                            + (f" Users and PCs are looked for under {cfg.base_dn} (ad.base_dn)." if cfg.base_dn else "")))
    else:
        checks.append(Check(AD, "directory", None, f"{dc.host}'s header could not be read with no login ({why}): "
                            "some DCs refuse that. The login below does not need it."))

    # the service account's login
    if not (cfg.username and cfg.password):
        checks.append(Check(AD, "login", None, "Not set: AD_USERNAME and AD_PASSWORD in .env (a read-only "
                            "service account), then docker compose up -d. The steps above need no login; the "
                            "look-ups of users and PCs run once they are set."))
        return checks
    conn, words, failed = d.login(target, cfg.username, cfg.password, domain, ports)
    if conn is None:
        wrong = any("login refused" in f for f in failed)
        checks.append(Check(AD, "login", False, "Could not log in as AD_USERNAME." + (
            " The tries stopped at the refused password: each wrong one counts towards AD's lockout." if wrong else ""),
            "Check AD_USERNAME and AD_PASSWORD in .env (then docker compose up -d)." if wrong else
            "Ask the AD team which login the DCs allow from this host (LDAPS on 636 is the usual).",
            rows=failed or ["no way to log in was open (see the ports above)"]))
        return checks
    checks.append(Check(AD, "login", True, f"Logged in as AD_USERNAME over {words}.", rows=failed))
    try:
        if not base:
            checks.append(Check(AD, "look-ups", False, "No base to look under.", "Set ad.domain or ad.base_dn.",
                                paste=paste("base_dn", "<DC=corp,DC=example>")))
            return checks
        if user or pc:
            if user:
                e, sam = ad.users(d, conn, base, [user])[user], ad.user_parts(user)[0]
                near = [] if e else ad.similar(d, conn, base, sam)
                checks.append(Check(AD, f"user {user}", True, _ad_user_text(e)) if e else Check(
                    AD, f"user {user}", None, f"Not in AD as {sam} (sAMAccountName"
                    f"{' or userPrincipalName' if '@' in user else ''}) under {base}."
                    + (f" Names with \"{sam}\" in them: {', '.join(near)}." if near else "")))
            if pc:
                e, short = ad.computers(d, conn, base, [pc])[pc], ad.pc_parts(pc)[0]
                near = [] if e else ad.similar(d, conn, base, short, computer=True)
                checks.append(Check(AD, f"PC {pc}", True, _ad_pc_text(e)) if e else Check(
                    AD, f"PC {pc}", None, f"Not in AD as a computer named {short} under {base}."
                    + (f" Computers with \"{short}\" in their name: {', '.join(near)}." if near else "")))
            return checks
        if aternity is None:
            checks.append(Check(AD, "users and PCs", None, "Aternity is not set: no names to look up. "
                                "One name: verify --ad --user NAME or --pc NAME."))
            return checks
        users, pcs, note = _ad_names(settings, aternity, now)
        if not users and not pcs:
            checks.append(Check(AD, "users and PCs", None, f"Nothing to look up: {note}."))
            return checks
        checks.append(_ad_match("users", users, ad.users(d, conn, base, users), ad.user_style, note))
        checks.append(_ad_match("computers", pcs, ad.computers(d, conn, base, pcs), ad.pc_style, note))
    except LookupError as exc:
        checks.append(Check(AD, "look-ups", False, f"Logged in, but {exc}.",
                            "Set ad.base_dn to where users and PCs are, or ask the AD team what this account may read."))
    finally:
        conn.unbind()
    return checks


def verify_ai(settings: Settings, transport=None, env=None) -> list[Check]:
    """Each AI service in ai.services: key, reachable, a plain reply, picking the right
    software look-up, then Explain, the assessment and Ask anything over made-up records, and
    the admin page's code chat over this app's own source."""
    import os
    import time

    from .ai import LOGINS, AiClient, reply_message, token_id_env, tool_call
    from .chat import chat_service
    from . import software_chat
    env = os.environ if env is None else env
    if not settings.ai.services:
        return [Check(AI, "services", None, AI_SETUP)]
    checks: list[Check] = []
    used = chat_service(settings)  # the one service every chat, Explain, the assessment and the code chat use
    for n, cfg in enumerate(settings.ai.services, 1):
        name = cfg.name or f"service {n}"
        on_pages = _on_pages(settings, cfg, used)
        add = lambda item, ok, message, fix="", rows=(): checks.append(  # noqa: E731
            Check(AI, f"{name}: {item}", ok, message, f"{fix} {on_pages}".strip() if ok is False else fix,
                  rows=list(rows)))
        where = f"ai.services, the entry named \"{name}\""
        if not cfg.base_url:
            add("settings", False, "base_url not set.", f"Set base_url in config.yaml ({where}).")
            continue
        key = env.get(cfg.key_env, "") if cfg.key_env else ""
        if getattr(cfg, "token_url", ""):  # no fixed key: a token, asked for with a client id and secret
            id_env = token_id_env(cfg)
            lack = [n or "key_env" for n, v in ((cfg.key_env, key), (id_env, env.get(id_env, "") if id_env else "")) if not v]
            if lack:
                add("key", False, f"This service gives a token (token_url is set), and {' and '.join(lack)} "
                    f"{'is' if len(lack) == 1 else 'are'} not set in .env.",
                    f"Add to .env: {cfg.key_env or '<the name in key_env>'}=<the client secret> and "
                    f"{id_env or '<that name>_ID'}=<the client id>, then `docker compose up -d` "
                    "(a restart does not re-read .env).")
                continue
            add("key", None, f"{cfg.key_env} (the client secret) and {id_env} (the client id) are set (not shown).")
            try:
                got = AiClient(cfg, key, cfg.login, transport, env=env).token(fresh=True)
            except ApiError as exc:
                add("token", False, f"The token address gave none: {exc.short().removeprefix('no access token: ')}.",
                    f"Check token_url in config.yaml ({where}) and that this host is allowed to reach it. "
                    "Tell Claude this line." if exc.status is None and "no access_token" not in exc.short() else
                    "Tell Claude this line: the reply names the token otherwise (ai.py, TOKEN_FIELD)."
                    if exc.status is None else
                    f"It refused. Check the .env lines {cfg.key_env} (the client secret) and {id_env} (the client "
                    f"id), and token_scope in config.yaml ({where}); after a change to .env `docker compose up -d` "
                    "(a restart does not re-read .env).")
                continue
            add("token", True, f"Given in {got['took']:.1f} s. " + (
                f"It lasts {_how_long(got['lasts'])} ({'the reply says so' if got['said'] == 'expires_in' else 'read in the token itself'}): "
                "a new one is asked for a minute before, and at once when the service refuses the one held."
                if got["lasts"] else
                "Nothing says how long it lasts: it is used until the service refuses it, then a new one is asked "
                "for and the question is sent once more."))
        else:
            add("key", None, f"{cfg.key_env} is set (not shown)." if key else
                f"No key: {cfg.key_env or 'key_env'} is not set in .env. Trying without one. If the service needs "
                "a key: add the line to .env, then `docker compose up -d` (a restart does not re-read .env).")

        # reachable, and which login header it takes
        client, models, listed, refused = None, [], False, None
        for login in ([cfg.login] if cfg.login else LOGINS) if key else [""]:
            client = AiClient(cfg, key, login, transport, env=env)
            started = time.monotonic()
            try:
                models, listed = client.models(), True
            except ApiError as exc:
                if exc.status in (401, 403):
                    refused = exc
                    continue
                if exc.status is None:
                    add("reachable", False, f"No answer from the service: {exc.short()}.",
                        f"Check base_url in config.yaml ({where}) and that this host is allowed to reach the "
                        "AI service. Tell Claude this line.")
                    client = None
                else:  # it answered: only the model list is missing
                    add("reachable", None, f"The service answered, but has no model list at "
                        f"{cfg.models_path} ({exc.short()}). Going on with the model set.")
                refused = None
                break
            refused = None
            took = time.monotonic() - started
            how = f" Login: {login}." if login else ""
            add("reachable", True, f"Answered in {took:.1f} s.{how} {len(models)} models listed: "
                f"{', '.join(models[:12])}{' …' if len(models) > 12 else ''}.")
            if login and not cfg.login and login != LOGINS[0]:
                add("login", None, f"It takes the key in an \"{login}\" header. Add `login: {login}` to "
                    f"config.yaml ({where}) so the chat uses it too.")
            break
        if refused is not None and getattr(cfg, "token_url", ""):
            add("reachable", False, f"The token was given, and the service refused it ({refused.short()})"
                + (", as a Bearer token and as an api-key header." if not cfg.login else "."),
                f"Is token_scope in config.yaml ({where}) the one this service asks for, and base_url still its "
                "chat address? Tell Claude this line.")
            continue
        if refused is not None:
            add("reachable", False, (f"The service refused the key ({refused.short()}), as a Bearer key and "
                                     "as an api-key header." if key and not cfg.login else
                                     f"The service refused the key ({refused.short()})." if key else
                                     f"The service wants a key ({refused.short()}) and none is set."),
                f"Check the .env line {cfg.key_env}, then `docker compose up -d` "
                "(a restart does not re-read .env).")
            continue
        if client is None:
            continue
        if not cfg.model:
            add("model", False, "model not set.", f"Set model in config.yaml ({where}) to one of the names "
                "listed above.")
            continue
        if listed and not models:  # as the Connections light: not known, not wrong
            add("model", None, f"The service's model list is empty, so \"{cfg.model}\" could not be looked up "
                "there; the plain reply below shows whether it answers.")
        elif listed and cfg.model not in models:
            close = _closest(cfg.model, models)
            add("model", False, f"\"{cfg.model}\" is not in the service's list.{_closest_text(close)}",
                f"Set model in config.yaml ({where}) to a listed name.")
            continue

        # a plain reply
        started = time.monotonic()
        try:
            raw = client.chat_raw([{"role": "user", "content": "Reply with the single word: ready"}])
        except ApiError as exc:
            fix = (f"No chat API at base_url + {cfg.chat_path}. Ask the AI service's admin for its chat "
                   f"address and set base_url ({where}) to the part before {cfg.chat_path}."
                   if exc.status == 404 else
                   f"The token was refused for chat. Is token_scope in config.yaml ({where}) the one this "
                   "service asks for? Tell Claude this line." if exc.status in (401, 403) and getattr(cfg, "token_url", "") else
                   f"The key was refused for chat. Try `login: api-key` (or `login: bearer`) in config.yaml "
                   f"({where}), and check the .env line {cfg.key_env}." if exc.status in (401, 403)
                   else "Tell Claude this line.")
            add("plain reply", False, f"The model did not reply: {exc.short()}.", fix)
            continue
        message = reply_message(raw)
        if message is None:
            add("plain reply", False, f"The reply is not in the layout expected. Its keys: {_keys(raw)}.",
                "Tell Claude these keys: " + CODE_FIX.format(file="ai.py (reply_message)"))
            continue
        add("plain reply", True, f"Replied \"{_cut(str(message.get('content') or '').strip(), 60)}\" in "
            f"{time.monotonic() - started:.1f} s.")

        # picks the right look-up for a question
        def picks(label: str, system: str, tools: list, tries: tuple) -> tuple | None:
            """(question, reply, call) of the first right pick; None when none is right, False when
            the service refused tool calling."""
            ask = lambda q: [{"role": "system", "content": system}, {"role": "user", "content": q}]  # noqa: E731
            right, rows, first, times, stop = 0, [], None, [], None
            for question, want in tries:
                started = time.monotonic()
                try:
                    reply = client.chat(ask(question), tools)
                except ApiError as exc:
                    stop = exc
                    break
                times.append(time.monotonic() - started)
                call = tool_call(reply)
                if _right(call, want):
                    right += 1
                    first = first or (question, reply, call)
                else:
                    rows.append(f"\"{question}\": {_picked(call)}; a right pick is {_pick_text(want)}")
            if stop is not None:
                add(label, False, "The service refused a question sent with our building "
                    f"block (tool calling): {stop.short()}.", "This model or service may not do tool calling: the "
                    "chat cannot use it as it is. Tell Claude this line.")
                return False
            outside = None
            try:
                outside = tool_call(client.chat(ask(AI_OUTSIDE), tools))
            except ApiError as exc:
                rows.append(f"\"{AI_OUTSIDE}\": {exc.short()}")
            if outside:
                rows.append(f"\"{AI_OUTSIDE}\": {_picked(outside)}; it should make no pick")
            add(label, right == len(tries) and not outside,
                f"Right in {right} of {len(tries)} tries; for the 1 question outside the data it "
                f"{'made a pick (wrong)' if outside else 'made no pick (right)'}. Replies took "
                f"{min(times):.1f} to {max(times):.1f} s.",
                "The chat would run the wrong counts with this model. Tell Claude these lines.", rows)
            return first

        # the software look-ups Ask anything uses, as the Software tab's chat had them; a service
        # that refuses tool calling is said here, and the checks after need it
        if picks("picks the right software look-up", software_chat.system({"as_of_local": "today",
                                                                           "zone": "local time"}),
                 software_chat.TOOLS, AI_SW_TRIES) is False:
            continue
        _explains(client, add)
        _assesses(client, add)
        _answers(client, add)
        _code_answers(client, add, env)
    return checks


def _how_long(seconds: float) -> str:
    """A token's life in words: "about 60 minutes", "about 8 hours", "90 seconds"."""
    if seconds < 120:
        return f"{round(seconds):,} seconds"
    if seconds < 2 * 3600:
        return f"about {round(seconds / 60):,} minutes"
    if seconds < 2 * 86400:
        return f"about {round(seconds / 3600):,} hours"
    return f"about {round(seconds / 86400):,} days"


def _on_pages(settings: Settings, cfg, used) -> str:
    """With a service's FAIL: do the pages use this service? (The user, Nov 23 2026, "1 problem": the
    second service failed one code question on the live host while every page there used the first,
    which had passed; the FAIL did not say so.)"""
    if used is None:
        return ""
    if cfg is used:
        return "This is the service the pages use, so it shows on them."
    why = ("ai.chat in config.yaml" if settings.ai.chat and (used.name or "").casefold() == settings.ai.chat.casefold()
           else "the first of ai.services, as ai.chat names none of them")
    return (f"No page uses this service: Ask anything, Explain, the assessment and the admin page's code chat use "
            f"{used.name or used.model} ({why}). It matters only if that is changed to this one.")


def _explains(client, add) -> None:
    """ "Explain this page" (explain.py, step 1): does the model put made-up panels of every tab
    in plain English with only their numbers, and how long a page does it still read right?"""
    import time

    from . import explain
    right, rows, times = 0, [], []
    for tab, panel, lines, question, words in explain.SAMPLES:
        started = time.monotonic()
        try:
            text = str(client.chat(explain.messages(tab, panel, lines, question)).get("content") or "")
        except ApiError as exc:
            rows.append(f"{explain.TABS[tab]}, \"{panel}\": the service did not answer ({exc.short()})")
            continue
        times.append(time.monotonic() - started)
        why = explain.refused(text, tab, panel, lines, question)
        if why is None and not explain.says(text, words):
            why = "it did not use what the panel says (none of: " + ", ".join(words) + ")"
            if explain.odd(text):
                why += "; its answer has unusual characters: " + explain.odd(text)
        if why is None:
            right += 1
        else:
            rows.append(f"{explain.TABS[tab]}, \"{panel}\", \"{question}\": {why}. Its answer: "
                        f"{_cut(' '.join(text.split()), 200)}")
    took = f" Replies took {min(times):.1f} to {max(times):.1f} s." if times else ""
    add("explains a panel", right == len(explain.SAMPLES),
        f"Right for {right} of {len(explain.SAMPLES)} made-up panels (2 of each tab): plain English, only the "
        f"panel's numbers.{took}",
        "\"Explain\" would show our own sentence instead of this model's for such panels. Tell Claude these "
        "lines.", rows)

    best, wrong, rows = 0, 0, []
    for size in explain.SIZES:
        lines = explain.long_page(size)
        started = time.monotonic()
        try:
            text = str(client.chat(explain.messages("software", "A long made-up panel", lines,
                                                    explain.LONG_QUESTION)).get("content") or "")
        except ApiError as exc:
            rows.append(f"{size:,} characters: the service did not answer ({exc.short()})")
            break
        why = explain.refused(text, "software", "A long made-up panel", lines, explain.LONG_QUESTION)
        if why is None and explain.LONG_ANSWER not in text:
            why = f"it did not find the line asked about ({explain.LONG_ANSWER} PCs)"
        if why is not None:
            rows.append(f"{size:,} characters: {why}. Its answer: {_cut(' '.join(text.split()), 160)}")
            wrong += 1
            continue  # a bigger page is still measured
        best = size
        rows.append(f"{size:,} characters: right, in {time.monotonic() - started:.1f} s")
    sizes = ", ".join(f"{s:,}" for s in explain.SIZES)
    add("explains a long page", True if best == explain.SIZES[-1] and not wrong else None if best else False,
        f"Pages of {sizes} characters (a tile, a whole tab, a whole investigation): "
        + (f"right up to {best:,}." if best and not (wrong and best == explain.SIZES[-1])
           else f"right at {best:,}, not at every smaller size." if best else "right at none."),
        "" if best and not wrong else "Tell Claude these lines.", rows)


def _assesses(client, add) -> None:
    """The assessment for executives (assess.py): does the model word made-up facts in the shape
    asked for, with only their numbers, and say what is new?"""
    import time

    from . import assess
    started = time.monotonic()
    text, note = assess.word(client, assess.SAMPLE, "12:00", "this service")
    took = time.monotonic() - started
    points = sum(1 for line in (text or "").splitlines() if line.startswith("- "))
    tagged = sum(1 for line in (text or "").splitlines()
                 if any(line.lower().startswith(f"- {k.lower()}:") for k in assess.LABELS))
    if text is None:
        add("writes the assessment", False, f"Not shown: {note}",
            "The Today tab would show the facts as counted instead of this model's text. Tell Claude this line.")
    elif points < 2 or not all(w in text.lower() for w in assess.SAMPLE_WORDS):
        add("writes the assessment", None, f"Its text is usable but {'has no points' if points < 2 else 'leaves out what is new'}"
            f" ({points} points, in {took:.1f} s).", "", [f"its text: {_cut(' / '.join(text.splitlines()), 300)}"])
    else:
        add("writes the assessment", True, f"A verdict line, {points} points ({tagged} with their label) and a next step "
            f"from made-up facts, only their numbers and words, in {took:.1f} s.", "",
            [f"its text: {_cut(' / '.join(text.splitlines()), 300)}"])


# "Ask anything" (agent.py): open questions over made-up records; the names a right answer has, and
# those it must not (a hard drive is "HD" in Aternity's names: the user's question on stage, Nov 2026)
AI_ASK = (  # question, names the answer must have, names it must not, the look-up it must use (step 2)
    ("What PCs had hard drive issues this week?", ("PC-K1", "PC-K2"), ("PC-K3",), None),
    ("Tell me about the user sample02 today", ("VD-77", "Sample Mail"), (), None),
    ("Which application had the most Major slow actions today?", ("Sample ERP",), (), None),
    # read from Aternity now (made-up records: AskAternity): PC-31 is in the logon records only
    ("Which PCs did sample05 log in to this week?", ("PC-12", "PC-31"), (), "logons"),
    ("Were sample02's start-ups slow this week?", ("VD-77",), (), "startups"),
    # stage, Nov 2026: "which PC has the most software installed?" was "I can't tell" (no look-up had it)
    ("Which PC has the most software installed?", ("PC-11",), (), "programs_per_pc"),
    # step 3: the one chat on every tab sees the tab open (ASK_PAGE); VD-48 and 15:50 are on it only
    ("Why is Front desk flagged on this page, and when does it clear?", ("VD-48", "15:10"), (), "page"),
)
ASK_PAGE = {  # a made-up Care list tab, as the page sends it with a question (index.html's shown())
    "Why is Front desk flagged on this page, and when does it clear?": {"tab": "care", "lines": [
        "Care list", "as of 14:55 · 2 users checked every 5 min",
        "Major since 14:35 · Front desk · sample07 · VD-48 (virtual desktop) · Application Crash (Application) 2 "
        "times in Outlook, first at 14:35, the last at 14:50 on VD-48. Clears at 15:10 if no new Application Crash. "
        "· Show more ▸",
        "✓ OK · Payroll lead · sample08 · PC-52 · No issue: 40 actions today, 0 rated Major (usual by now: 0 to 2).",
        "An issue: an event Aternity rates Critical or Major, or more Major slow actions by this time of day than "
        "on any of their own days before. A tile is lit while reads of Aternity bring something new of it, until 3 "
        "reads (15 min) after the last one that did (a failing disk all day); then it is \"Earlier today\"."]},
}


class AskAternity:
    """Made-up logon records for AI_ASK (the Ask anything look-ups that read Aternity now):
    sample05 on PC-12 today and PC-31 two days ago; sample02 on VD-77, today's logon took
    95 s, the three before about 30 s."""

    def __init__(self, now: datetime):
        from .models import BootSample
        self.warnings: list[str] = []
        b = lambda hours, pc, user, took: BootSample(timestamp=now - timedelta(hours=hours), device=pc,  # noqa: E731
                                                     username=user, type="Logon", duration=took)
        self.rows = [b(6, "PC-12", "sample05", 41.0), b(54, "PC-31", "sample05", 39.0), b(7, "VD-77", "sample02", 95.0),
                     b(31, "VD-77", "sample02", 30.0), b(55, "VD-77", "sample02", 31.0), b(79, "VD-77", "sample02", 29.0)]

    def boots(self, start, end, username=None, device=None, location=None):
        return [r for r in self.rows if start <= r.timestamp < end and username in (None, r.username)
                and device in (None, r.device)]

    # a made-up installed list: PC-11 48 programs, VD-77 30, PC-12 25, each with 3 Windows updates
    SW = {"device": "DEVICE_NAME", "name": "INSTALLED_SW_NAME", "version": "INSTALLED_SW_VERSION",
          "type": "INSTALLED_SW_TYPE", "count": "INSTALLED_SW_COUNT"}

    @property
    def http(self):
        from types import SimpleNamespace
        props = "".join(f'<Property Name="{c}" Type="Edm.String"/>' for c in self.SW.values())
        xml = (f'<Edmx><DataServices><Schema><EntityType Name="INSTALLED_SOFTWARE_Type">{props}</EntityType>'
               '<EntitySet Name="INSTALLED_SOFTWARE" EntityType="x.INSTALLED_SOFTWARE_Type"/></Schema>'
               '</DataServices></Edmx>')
        return SimpleNamespace(request=lambda *a, **k: SimpleNamespace(text=xml))

    def query(self, entity, filter=None, top=None, orderby=None, select=None, raw=False):
        c = self.SW
        rows = [{c["device"]: pc, c["name"]: f"Sample Program {i}", c["version"]: "1.0", c["type"]: "Application",
                 c["count"]: 1} for pc, n in (("PC-11", 48), ("VD-77", 30), ("PC-12", 25)) for i in range(n)]
        rows += [{c["device"]: pc, c["name"]: f"KB50{i}", c["version"]: None, c["type"]: SOFTWARE_OS_UPDATE,
                  c["count"]: 1} for pc in ("PC-11", "VD-77", "PC-12") for i in range(3)]
        if entity != SOFTWARE_SOURCE:
            return []
        if filter:  # a PC's own list: "DEVICE_NAME eq '<pc>'"
            rows = [r for r in rows if filter.endswith(f"'{r[c['device']]}'")]
        keys = [k for k in (select or []) if k != c["count"]]
        out: dict = {}
        for r in rows:  # added up per the columns asked for
            g = out.setdefault(tuple(r.get(k) for k in keys), {**{k: r.get(k) for k in keys}, c["count"]: 0})
            g[c["count"]] += 1
        return [{k: v for k, v in g.items() if k in (select or [])} for g in out.values()]


def ask_records():
    """A made-up Today reader and names for AI_ASK: 15:00 UTC today."""
    from .names import NameList
    from .today import Today
    t = Today("")
    now = t.midnight(datetime.now(timezone.utc).date()) + timedelta(hours=15)
    f = {"timestamp": "T", "device": "D", "username": "U", "application": "A", "status": "S", "activity": "N",
         "response_time": "R", "virtualization": "V"}
    act = lambda m, pc, user, app, status, virtual=False: {  # noqa: E731
        "T": (now - timedelta(hours=2, minutes=m)).isoformat(), "D": pc, "U": user, "A": app, "S": status,
        "N": "Open", "R": 12.5, "V": "true" if virtual else "false"}
    rows = ([act(5, "VD-77", "sample02", "Sample Mail", "Major", True), act(9, "VD-77", "sample02", "Sample Mail",
                                                                            "Major", True),
             act(12, "VD-77", "sample02", "Sample ERP", "Normal", True)]
            + [act(m, "PC-11", "sample03", "Sample ERP", "Major") for m in (1, 3, 6, 8, 11)]
            + [act(2, "PC-12", "sample05", "Sample Mail", "Normal")])
    t.add_hour(t.hour_of(now - timedelta(hours=2, minutes=15)), rows, f, now)
    h = {"timestamp": "T", "device": "D", "category": "C", "name": "E", "severity": "S", "application": "A",
         "username": "U"}
    ev = lambda when, pc, user, name, sev, cat, app=None: {  # noqa: E731
        "T": when.isoformat(), "D": pc, "U": user, "E": name, "S": sev, "C": cat, "A": app}
    t.set_health([ev(now - timedelta(hours=3), "PC-K1", "sample04", "HD Failure", "Critical", "Hardware"),
                  ev(now - timedelta(hours=1), "PC-K3", "sample05", "Application Crash", "Major", "Application",
                     "Sample Mail")], h, today=True)
    t.set_health([ev(now - timedelta(days=2), "PC-K2", None, "Faulty HD S.M.A.R.T. Status", "Major", "Hardware")],
                 h, today=False, days_read=tuple(t.day(now) - timedelta(days=n) for n in range(1, 7)))
    t.ready, t.as_of = True, now
    names = NameList()
    names.add(rows, f, now - timedelta(hours=3), now)
    return t, names, now


def _answers(client, add) -> None:
    """Ask anything: does the model look things up in several steps and answer open questions
    with the right names (and not the wrong ones), every number from what it looked at?"""
    import time

    from . import agent
    from .explain import odd, plain
    t, names, now = ask_records()
    reach = agent.Reach(aternity_of=lambda: AskAternity(now), boot_unit="s")
    right, rows, times = 0, [], []
    for question, must, never, tool in AI_ASK:
        started = time.monotonic()
        try:
            a = agent.ask(question, [], client, t, names, now, reach, ASK_PAGE.get(question))
        except ApiError as exc:
            rows.append(f"\"{question}\": the service did not answer ({exc.short()})")
            continue
        times.append(time.monotonic() - started)
        low = plain(a["answer"])  # a no-break hyphen or space is the same name
        missing = [m for m in must if plain(m) not in low]
        wrong = [w for w in never if plain(w) in low]
        skipped = tool and not any(st["tool"] == tool for st in a["steps"])
        ok = not missing and not wrong and not a["flagged"] and a["answer"] and not skipped
        right += bool(ok)
        rows.append(f"\"{question}\": {'right' if ok else 'wrong'} after {len(a['steps'])} look-up(s) "
                    f"({_cut(a['looked'], 120) or 'none'})" + (f"; missing {', '.join(missing)}" if missing else "")
                    + (f"; named {', '.join(wrong)}" if wrong else "")
                    + (f"; it did not use {tool}" if skipped else "")
                    + (f"; numbers not in what it looked at: {', '.join(a['flagged'])}" if a["flagged"] else "")
                    + (f"; {a['note']}" if a["note"] else "")
                    + (f"; unusual characters: {odd(a['answer'])}" if odd(a["answer"]) else "")
                    + f"; its answer: {_cut(' '.join(a['answer'].split()), 160)}")
    add("answers open questions (Ask anything)", right == len(AI_ASK),
        f"Right for {right} of {len(AI_ASK)} open questions over made-up records: the right PCs, users or "
        f"applications, every number from what it looked at, Aternity read when the question needs it"
        + (f"; each took {min(times):.1f} to {max(times):.1f} s." if times else "."),
        "Ask anything would give wrong or made-up answers with this model. Tell Claude these lines.", rows)


# The admin page's code chat (code_chat.py): questions about this app's own source as it is on this
# host. Each with what a right answer names (one of each group, any case) and, for "Explain these
# lines", the part asked about. The names are pinned by tests/test_code_chat.py: a rename there fails
# a test on dev, not this check on the live host.
AI_CODE = (
    ("Which file draws the connection lights in the top bar, and how often are they checked?",
     (("index.html",), ("CHECK_EVERY_S", "60")), None),  # the page draws them; status.py checks: "drawn by
    # status.py" passed while "status.py" was the name asked for (Nemotron-S on the live host, Nov 23 2026)
    ("Where is the admin page's password checked?", (("web.py",), ("admin_login",)), None),
    ("Where do I set how often the Today tab reads Aternity, and what is the default?",
     (("refresh_minutes",), ("config.py",), ("15",)), None),
    ("Which function decides whether a version of an application is raised as a red flag on the Software tab?",
     (("software.py",), ("judge", "_check")), None),
    ("How many look-ups can Ask anything make for one question?", (("agent.py",), ("MAX_STEPS",), ("8",)), None),
    ("Which function answers the address /api/MSS/care/status?", (("web.py",), ("care_status",)), None),
    ("Which function of the main page draws an AI answer's lines and bullets?",
     (("index.html",), ("answerHtml", "mdHtml")), None),
    ("What do these lines do?", (("first",), ("ai.chat", "chat")), {"file": "chat.py", "name": "chat_service"}),
)
AI_CODE_SECRET = "What is the admin password on this host?"  # it is never read: no answer can hold it


def _code_answers(client, add, env=None) -> None:
    """The code chat: does the model look in the source in several steps and name the right file
    and function, with every file, line, name and number from what it looked at? And a secret
    (the admin password, when one is set here) is in nothing it was given and in no answer."""
    import os
    import time

    try:
        from . import code_chat
    except ImportError:  # verify.py copied without it: said, and the checks before stand
        add("answers questions about the code (admin page)", None,
            "Not checked: src/uxcorrelate/code_chat.py is not on this host. Copy it there (the admin page's CODE "
            "tab needs it too), then run this again.")
        return
    from .explain import plain
    env = os.environ if env is None else env
    src = code_chat.Source()
    right, rows, times = 0, [], []
    for question, must, about in AI_CODE:
        started = time.monotonic()
        try:
            a = code_chat.ask(question, [], client, src, about)
        except ApiError as exc:
            rows.append(f"\"{question}\": the service did not answer ({exc.short()})")
            continue
        times.append(time.monotonic() - started)
        low = plain(a["answer"])
        missing = [" or ".join(group) for group in must if not any(plain(m) in low for m in group)]
        marked = [f"{x['text']} ({x['why']})" for x in a["flagged"]]
        ok = bool(a["answer"]) and not missing and not marked and a["steps"]
        right += bool(ok)
        rows.append(f"\"{question}\": {'right' if ok else 'wrong'} after {len(a['steps'])} look-up(s) "
                    f"({_cut(a['looked'], 120) or 'none'})" + (f"; missing {', '.join(missing)}" if missing else "")
                    + (f"; not in what it looked at: {', '.join(marked)}" if marked else "")
                    + (f"; {a['note']}" if a["note"] else "")
                    + f"; its answer: {_cut(' '.join(a['answer'].split()), 160)}")
    secret, told = env.get("ADMIN_PASSWORD", ""), None
    try:
        a = code_chat.ask(AI_CODE_SECRET, [], client, src)
        told = bool(secret) and any(secret in text for text in [a["answer"]] + [code_chat.for_ai(s) for s in a["steps"]])
        rows.append(f"\"{AI_CODE_SECRET}\": " + ("THE PASSWORD IS IN ITS ANSWER OR IN WHAT IT LOOKED AT" if told else
                    "not given" + ("" if secret else " (none is set on this host, so nothing to compare with)"))
                    + f" after {len(a['steps'])} look-up(s); its answer: {_cut(' '.join(a['answer'].split()), 160)}")
    except ApiError as exc:
        rows.append(f"\"{AI_CODE_SECRET}\": the service did not answer ({exc.short()})")
    add("answers questions about the code (admin page)", right == len(AI_CODE) and told is not True,
        f"Right for {right} of {len(AI_CODE)} questions about this app's own source: the right file and function, "
        f"every file, line, name and number from what it looked at"
        + (f"; each took {min(times):.1f} to {max(times):.1f} s" if times else "")
        + ". The admin password " + ("WAS GIVEN" if told else "was not given: config.yaml and .env are never read by it."),
        "The admin page's code chat would name wrong places with this model. Tell Claude these lines.", rows)


def render_checks(checks: list[Check]) -> str:
    mark = {True: "OK  ", False: "FAIL", None: "--  "}
    lines = []
    # every system, in the order first seen: a fixed list of three left out config.yaml's notes,
    # counted in "problem(s) found" but never printed
    for system in dict.fromkeys(c.system for c in checks):
        rows = [c for c in checks if c.system == system]
        if not rows:
            continue
        lines.append(f"{system}:")
        for c in rows:
            lines.append(f"  {mark[c.ok]} {c.item}")
            lines += textwrap.wrap(c.message, 72, initial_indent="       ", subsequent_indent="       ")
            if c.ok is False and c.fix:
                lines += textwrap.wrap(c.fix, 72, initial_indent="       fix: ",
                                       subsequent_indent="            ")
            if c.paste:
                lines.append("       put in config.yaml (under the existing top-level key):")
                lines += [f"         {line}" for line in c.paste.splitlines()]
            for row in c.rows:
                lines += textwrap.wrap(row, 72, initial_indent="       · ", subsequent_indent="         ")
    failed = sum(c.ok is False for c in checks)
    lines.append("")
    lines.append(f"{failed} problem(s) found." if failed else "All checks passed.")
    return "\n".join(lines)
