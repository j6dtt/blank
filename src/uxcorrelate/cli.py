"""Command-line entry point: `uxcorrelate <command>`."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import logging
import os
import re
import signal
import sys
from datetime import datetime, timedelta, timezone

from .config import load_settings
from .correlate import InvestigationRequest, investigate
from .http import ApiError
from .models import parse_time
from .report import render_logons, render_text

log = logging.getLogger("uxcorrelate")


def parse_duration(text: str) -> timedelta:
    m = re.fullmatch(r"(\d+)\s*([mhd])", text.strip().lower())
    if not m:
        raise argparse.ArgumentTypeError("use e.g. 30m, 4h, 2d")
    n, unit = int(m.group(1)), m.group(2)
    return {"m": timedelta(minutes=n), "h": timedelta(hours=n), "d": timedelta(days=n)}[unit]


def build_sources(settings):
    """Return (aternity, netim, default_start, default_end)."""
    from .aternity import AternityClient
    from .netim import NetimClient
    aternity = AternityClient(settings.aternity)
    netim = NetimClient(settings.netim) if settings.netim.base_url else None
    end = datetime.now(timezone.utc)
    return aternity, netim, end - timedelta(hours=4), end


def _time_arg(flag: str, text: str):
    """A time typed on the command line, or a plain error (it was a traceback, or None later)."""
    when = parse_time(text)
    if when is None:
        raise SystemExit(f"{flag} {text!r} is not a time: write it as 2026-11-10T09:00 (UTC) "
                         "or 2026-11-10T09:00-05:00.")
    return when


def cmd_investigate(args) -> int:
    settings = load_settings(args.config)
    if args.bucket:
        settings.bucket_minutes = args.bucket
    aternity, netim, start, end = build_sources(settings)
    if args.end:
        end = _time_arg("--end", args.end)
    if args.start:
        start = _time_arg("--start", args.start)
    elif args.last:
        start = end - args.last
    req = InvestigationRequest(start=start, end=end, username=args.user,
                               device=args.device, application=args.app)
    result = investigate(req, aternity, netim, settings)
    output = json.dumps(result, indent=2) if args.json else render_text(result)
    if args.out:
        with open(args.out, "w") as fh:
            fh.write(output)
        print(f"Wrote {args.out}")
    else:
        print(output)
    return 0


def cmd_logons(args) -> int:
    from .aternity import AternityClient
    from .logons import logon_report
    settings = load_settings(args.config)
    end = _time_arg("--end", args.end) if args.end else datetime.now(timezone.utc)
    start = _time_arg("--start", args.start) if args.start else end - (args.last or timedelta(hours=24))
    result = logon_report(AternityClient(settings.aternity), start, end, username=args.user,
                          device=args.device, location=args.location, top=args.top,
                          unit=settings.boot_unit)
    print(json.dumps(result, indent=2) if args.json else render_logons(result))
    return 0


# left out of the access log: Kubernetes' checks, every open page asking for the top bar's lights, and
# the page's beacon of each tab opened (counted for the admin page)
QUIET = ("/api/health", "/api/status", "/api/seen")  # /api/seen: the admin page's tab beacon


class NoHealthCheck(logging.Filter):
    """Drops the access-log lines of the checks: the paths in QUIET, and Docker's own check of the
    page (HEALTHCHECK in the Dockerfile: "/" from inside the container, every 30 s)."""
    def filter(self, record):
        a = record.args
        if not (isinstance(a, tuple) and len(a) >= 3):
            return True
        return not (a[2] in QUIET or (str(a[0]).startswith("127.0.0.1") and a[2] == "/"))


def cmd_serve(args) -> int:
    import uvicorn
    from .web import create_app

    logging.getLogger("uvicorn.access").addFilter(NoHealthCheck())
    app = create_app(args.config)
    configs = [uvicorn.Config(app, host=args.host, port=args.port)]
    if args.tls_port:
        unreadable = [f for f in (args.cert, args.key) if not (f and os.access(f, os.R_OK))]
        if unreadable:
            log.warning("HTTPS (port %s) is off: %s missing or not readable by this container. "
                        "The page is on http port %s only.", args.tls_port, ", ".join(map(str, unreadable)),
                        args.port)
        else:
            # the HTTPS port is reached directly (Docker, a Kubernetes load balancer): a forwarded
            # address or scheme is taken only from the container itself. FORWARDED_ALLOW_IPS is for
            # the http port behind a proxy (the ingress); on this port a browser could claim any
            # address, or HTTPS on plain http (the admin login)
            configs.append(uvicorn.Config(app, host=args.host, port=args.tls_port, forwarded_allow_ips="127.0.0.1",
                                          ssl_certfile=args.cert, ssl_keyfile=args.key))
            log.info("HTTPS on port %s with %s", args.tls_port, args.cert)

    class Server(uvicorn.Server):  # one stop for every port, below
        @contextlib.contextmanager
        def capture_signals(self):
            yield

    servers = [Server(c) for c in configs]

    def stop(*_):
        for s in servers:
            s.should_exit = True
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, stop)

    async def every_port():
        await asyncio.gather(*(s.serve() for s in servers))
    asyncio.run(every_port())
    return 0


def cmd_aternity_sample(args) -> int:
    from .aternity import AternityClient
    client = AternityClient(load_settings(args.config).aternity)
    rows = client.query(args.entity, filter=args.filter, top=args.top)
    print(json.dumps(rows, indent=2, default=str))
    if rows:
        print("\nColumns:", ", ".join(sorted(rows[0])), file=sys.stderr)
    return 0


def cmd_netim_check(args) -> int:
    from .netim import NetimClient
    client = NetimClient(load_settings(args.config).netim)
    devices = client.devices()
    print(f"NetIM reachable: {len(devices)} devices")
    for d in devices[: args.top]:
        print(f"  {d.id:<10} {d.name:<30} {d.ip_address or '':<16} {d.device_type or ''}")
    if args.metric_classes:
        print(json.dumps(client.metric_classes(), indent=2))
    return 0


def cmd_verify(args) -> int:
    from .aternity import AternityClient
    from .netim import NetimClient
    from .verify import Check, part, render_checks, verify_ai, verify_aternity, verify_vdi_network, verify_netim
    from .config import config_notes
    from .models import set_zone
    settings = load_settings(args.config)
    set_zone(settings.timezone)  # days per day in config.yaml's timezone, as the page's
    # what config.yaml has that is not used, first in every kind of verify
    checks: list[Check] = [Check("config.yaml", "settings", False, n, "Correct it or take it out of config.yaml.")
                           for n in config_notes(args.config)]
    # each part guarded (verify.part): every result is printed at the end, and one error had printed none
    if (args.overview or args.versions or args.software or args.clients or args.inventory
            or args.actions or args.usage or args.updates):  # one Aternity part only
        from .verify import (verify_actions, verify_clients, verify_inventory, verify_overview, verify_software,
                             verify_updates, verify_usage, verify_versions)
        client = AternityClient(settings.aternity)
        item, run = (("overview", lambda: verify_overview(settings, client)) if args.overview else
                     ("versions", lambda: verify_versions(settings, client)) if args.versions else
                     ("clients", lambda: verify_clients(settings, client, (args.except_ or "").split(","),
                                                        args.hours)) if args.clients else
                     ("inventory", lambda: verify_inventory(settings, client, args.columns)) if args.inventory else
                     ("actions", lambda: verify_actions(settings, client)) if args.actions else
                     ("usage", lambda: verify_usage(settings, client)) if args.usage else
                     ("updates", lambda: verify_updates(settings, client)) if args.updates else
                     ("software", lambda: verify_software(settings, client, pc=args.pc)))
        checks += part(item, run, client=client)
        print(render_checks(checks))
        return 1 if any(c.ok is False for c in checks) else 0
    if args.ad:  # only Active Directory (read only): the domain, its DCs, the login, names looked up
        from .verify import AD, verify_ad
        client = AternityClient(settings.aternity) if settings.aternity.base_url else None
        checks += part(AD, lambda: verify_ad(settings, client, user=args.user, pc=args.pc), client=client, system=AD)
        print(render_checks(checks))
        return 1 if any(c.ok is False for c in checks) else 0
    if args.feed:  # only SecureView's feed for another platform, asked of the running app as that platform would
        from .verify import FEED, verify_feed
        checks += part(FEED, verify_feed, settings, system=FEED)
        print(render_checks(checks))
        return 1 if any(c.ok is False for c in checks) else 0
    if args.ai:  # only the AI services: seconds, not the minutes the Riverbed checks take
        checks += part("AI services", verify_ai, settings, system="AI service")
        print(render_checks(checks))
        return 1 if any(c.ok is False for c in checks) else 0
    for system, base_url, run, client_cls, cfg in (
        ("Aternity", settings.aternity.base_url, verify_aternity, AternityClient, settings.aternity),
        ("NetIM", settings.netim.base_url, verify_netim, NetimClient, settings.netim),
    ):
        if not base_url:
            checks.append(Check(system, "base_url", False, "Not set.",
                                f"Set {system.lower()}.base_url in config.yaml."))
            continue
        checks += part(system, run, settings, client_cls(cfg), system=system)
    if settings.aternity.base_url and settings.netim.base_url:
        checks += part("which addresses NetIM can place", verify_vdi_network, settings,
                       AternityClient(settings.aternity), NetimClient(settings.netim), system="NetIM")
    if settings.ai.services:
        checks += part("AI services", verify_ai, settings, system="AI service")
    if settings.ad.domain or settings.ad.servers or settings.ad.username:  # set up: checked too
        from .verify import AD, verify_ad
        client = AternityClient(settings.aternity) if settings.aternity.base_url else None
        checks += part(AD, lambda: verify_ad(settings, client), client=client, system=AD)
    print(render_checks(checks))
    return 1 if any(c.ok is False for c in checks) else 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="uxcorrelate", description=__doc__)
    p.add_argument("-c", "--config", help="YAML config file (or set UXCORRELATE_CONFIG)")
    sub = p.add_subparsers(dest="command", required=True)

    inv = sub.add_parser("investigate", help="correlate a user's experience with infrastructure")
    inv.add_argument("-u", "--user", help="Aternity username")
    inv.add_argument("-d", "--device", help="Aternity device (hostname)")
    inv.add_argument("-a", "--app", help="Aternity application name")
    inv.add_argument("--start", help="ISO-8601 start time (UTC if no offset)")
    inv.add_argument("--end", help="ISO-8601 end time (default: now)")
    inv.add_argument("--last", type=parse_duration, help="window length ending at --end, e.g. 4h")
    inv.add_argument("--bucket", type=int, help="a problem counts for a slow action up to this many minutes before or after it")
    inv.add_argument("--json", action="store_true", help="emit JSON instead of text")
    inv.add_argument("-o", "--out", help="write the report to a file")
    inv.set_defaults(func=cmd_investigate)

    lg = sub.add_parser("logons", help="find the slowest Windows boots and logons")
    lg.add_argument("-u", "--user", help="Aternity username")
    lg.add_argument("-d", "--device", help="Aternity device (hostname)")
    lg.add_argument("-l", "--location", help="Aternity location")
    lg.add_argument("--start", help="ISO-8601 start time (UTC if no offset)")
    lg.add_argument("--end", help="ISO-8601 end time (default: now)")
    lg.add_argument("--last", type=parse_duration, help="window length ending at --end (default 24h)")
    lg.add_argument("--top", type=int, default=20, help="how many of the slowest to list")
    lg.add_argument("--json", action="store_true", help="emit JSON instead of text")
    lg.set_defaults(func=cmd_logons)

    srv = sub.add_parser("serve", help="run the web UI and REST API")
    srv.add_argument("--host", default="127.0.0.1")
    srv.add_argument("--port", type=int, default=8080)
    srv.add_argument("--tls-port", type=int, help="also serve HTTPS on this port (needs --cert and --key)")
    srv.add_argument("--cert", help="certificate file (PEM) for --tls-port")
    srv.add_argument("--key", help="private key file (PEM) for --tls-port")
    srv.set_defaults(func=cmd_serve)

    smp = sub.add_parser("aternity-sample", help="print sample rows of an Aternity OData entity")
    smp.add_argument("entity", help="e.g. BUSINESS_ACTIVITIES_RAW")
    smp.add_argument("--filter", help="OData $filter")
    smp.add_argument("--top", type=int, default=3)
    smp.set_defaults(func=cmd_aternity_sample)

    chk = sub.add_parser("netim-check", help="verify NetIM connectivity and list devices")
    chk.add_argument("--top", type=int, default=20)
    chk.add_argument("--metric-classes", action="store_true", help="also dump metric classes")
    chk.set_defaults(func=cmd_netim_check)

    ver = sub.add_parser("verify", help="check every configured name against live Aternity and NetIM")
    ver.add_argument("--overview", action="store_true",
                     help="only the checks for a \"today's issues\" overview (Aternity)")
    ver.add_argument("--ai", action="store_true", help="only the AI services (ai.services in config.yaml)")
    ver.add_argument("--software", action="store_true",
                     help="only what Aternity's installed software list holds (no PC names shown)")
    ver.add_argument("--pc", help="with --software: only this PC's list, to compare with its Settings > Apps; "
                                  "with --ad: this PC's computer object in AD")
    ver.add_argument("--ad", action="store_true",
                     help="only Active Directory (read only): its domain controllers, the login, users and PCs")
    ver.add_argument("--user", help="with --ad: this user in AD, as Aternity writes the username")
    ver.add_argument("--versions", action="store_true",
                     help="only each application's version on crashes, hangs and actions (no PC names shown)")
    ver.add_argument("--clients", action="store_true",
                     help="only the devices people sit at to use virtual desktops (CLIENT_DEVICE_NAME), by name, "
                          "and LOCATION_ON_VPN against them")
    ver.add_argument("--inventory", action="store_true",
                     help="only when Aternity last heard from each PC (TIME_LAST_REPORTING): does it keep PCs that "
                          "are gone, and their software (no PC names shown)")
    ver.add_argument("--columns", action="store_true",
                     help="with --inventory: only what the device list holds about each PC (its 5th answer)")
    ver.add_argument("--actions", action="store_true",
                     help="only which applications have measured actions, their activities, and the applications "
                          "in use with none (no PC or user names shown)")
    ver.add_argument("--feed", action="store_true",
                     help="only SecureView's feed for another platform (GET /api/MSS/secureview/new): asks the "
                          "running app as that platform would, counts what it gives (no device or user names shown)")
    ver.add_argument("--updates", action="store_true",
                     help="only the UPDATES tab: what Aternity's change log holds (does it carry Windows updates?), "
                          "then the running app asked as a script would (GET /api/MSS/updates); counts only, no PC names")
    ver.add_argument("--usage", action="store_true",
                     help="only the PCs in use: per day and per month by kind of PC with their share of Aternity's "
                          "device list, how far back daily app usage goes, people a day (no PC or user names shown)")
    ver.add_argument("--except", dest="except_", metavar="BEGINNING",
                     help="with --clients: set apart the devices whose names start with this (several: WT,TC)")
    ver.add_argument("--hours", type=int, default=1, help="with --clients: the last N hours (1 to 24; default 1)")
    ver.set_defaults(func=cmd_verify)

    args = p.parse_args(argv)
    # progress lines go to stderr (docker compose logs), reports to stdout
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", datefmt="%H:%M:%S")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # no line per HTTP call
    try:
        return args.func(args)
    except (ApiError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
