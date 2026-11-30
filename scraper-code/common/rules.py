"""
Rules every scraper must obey.

This file lives OUTSIDE the scraper files on purpose. The AI healer can only patch
<site>.py, and any patch that changes a line calling `rules.` is rejected, so the
healer can never loosen these checks (exact airports, travel date, "is this fare real").

Used by:
  - the scrapers: CLI/targets, travel date, card route check, "no flights" evidence,
    checkout verification, final record validation, failure reporting
  - the orchestrator: row verdicts (good / no_flights / failed), expected targets
"""

import argparse
import csv
import json
import os
import re
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from typing import Dict, Iterable, List, Optional, Tuple

IST = timezone(timedelta(hours=5, minutes=30))

# ---------------------------------------------------------------------------
# What gets scraped (single source of truth for all sites)
# ---------------------------------------------------------------------------

ROUTES: List[Tuple[str, str]] = [
    ("DEL", "BOM"), ("DEL", "BLR"), ("BOM", "BLR"),
    ("DEL", "CCU"), ("BLR", "HYD"), ("MAA", "DEL"),
]
ADVANCE_WINDOWS: List[int] = [1, 7, 15, 30, 45]

CSV_HEADERS = [
    "record_id", "extraction_timestamp", "source", "source_type",
    "origin", "destination", "flight_date", "advance_purchase_window",
    "carrier_name", "carrier_code", "flight_number", "stops",
    "fare_class", "base_fare", "taxes", "discount", "total_fare", "currency", "status",
]

# A route with no flights is only recorded as "no_flights" after this many
# separate searches agree (one bad page load can't fake it)
NO_FLIGHTS_CONFIRMATIONS = 2


def _env_routes() -> List[Tuple[str, str]]:
    """YG_ROUTES="DEL-BOM,BOM-BLR" narrows the run (testing only)."""
    raw = os.getenv("YG_ROUTES", "").strip()
    if not raw:
        return ROUTES
    out = []
    for part in raw.split(","):
        o, _, d = part.strip().upper().partition("-")
        if len(o) == 3 and len(d) == 3:
            out.append((o, d))
    return out or ROUTES


def _env_windows() -> List[int]:
    """YG_WINDOWS="7,15" narrows the run (testing only)."""
    raw = os.getenv("YG_WINDOWS", "").strip()
    if not raw:
        return ADVANCE_WINDOWS
    try:
        return [int(x) for x in raw.split(",") if x.strip()] or ADVANCE_WINDOWS
    except ValueError:
        return ADVANCE_WINDOWS


def expected_targets() -> List[dict]:
    return [{"origin": o, "dest": d, "window": w} for o, d in _env_routes() for w in _env_windows()]


def key_of(origin: str, dest: str, window) -> str:
    w = str(window).replace("T+", "")
    return f"{origin}-{dest}-T+{w}"


def target_key(t: dict) -> str:
    return key_of(t["origin"], t["dest"], t["window"])


def row_key(row: dict) -> str:
    return key_of(row.get("origin", ""), row.get("destination", ""), row.get("advance_purchase_window", ""))


def target_from_key(key: str) -> dict:
    o, d, w = key.split("-", 2)
    return {"origin": o, "dest": d, "window": int(w.replace("T+", ""))}


# ---------------------------------------------------------------------------
# Dates (always India time, so an EC2 box on UTC gets the same dates as your Mac)
# ---------------------------------------------------------------------------

def today_ist() -> date:
    return datetime.now(IST).date()


def now_ist_str() -> str:
    return datetime.now(IST).strftime("%Y-%m-%dT%H:%M:%S+05:30")


def travel_date(base_date: date, window: int) -> date:
    """T+N is always counted from the run's base date, never from 'now' — so a run
    (or a retry) that crosses midnight still searches the same dates."""
    return base_date + timedelta(days=int(window))


# ---------------------------------------------------------------------------
# Command line shared by every scraper
# ---------------------------------------------------------------------------

class RunSpec:
    def __init__(self, targets: List[dict], out_path: str, base_date: date):
        self.targets = targets
        self.out_path = out_path
        self.base_date = base_date


def parse_cli(script_file: str, label: str) -> RunSpec:
    """--targets '[{"origin":..,"dest":..,"window":..}]'  --out <csv>  --base-date YYYY-MM-DD"""
    parser = argparse.ArgumentParser()
    parser.add_argument("--targets", type=str, help="JSON list of routes")
    parser.add_argument("--out", type=str, help="CSV path to write")
    parser.add_argument("--base-date", type=str, help="Date T+N is counted from (YYYY-MM-DD, IST)")
    parser.add_argument("--only", type=str, help="Legacy: only this ORIGIN-DEST")
    args = parser.parse_args()

    if args.targets:
        targets = json.loads(args.targets)
    else:
        targets = [t for t in expected_targets()
                   if not args.only or f"{t['origin']}-{t['dest']}" == args.only]

    base = datetime.strptime(args.base_date, "%Y-%m-%d").date() if args.base_date else today_ist()

    if args.out:
        out_path = args.out
    else:
        out_dir = os.path.join(os.path.dirname(os.path.abspath(script_file)), "output")
        out_path = os.path.join(out_dir, f"{label}_flights_{datetime.now():%Y%m%d_%H%M%S}.csv")
    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    return RunSpec(targets, out_path, base)


class CsvSink:
    """Header written once; every route's rows appended (and flushed) as soon as they exist."""

    def __init__(self, path: str):
        self.path = path
        with open(path, "w", newline="", encoding="utf-8") as f:
            csv.DictWriter(f, fieldnames=CSV_HEADERS).writeheader()

    def append(self, records: List[dict]) -> None:
        if not records:
            return
        with open(self.path, "a", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=CSV_HEADERS, extrasaction="ignore")
            w.writerows(records)
            f.flush()
            os.fsync(f.fileno())


# ---------------------------------------------------------------------------
# Airports
# ---------------------------------------------------------------------------

CITY_NAMES: Dict[str, List[str]] = {
    "DEL": ["New Delhi", "Delhi"],
    "BOM": ["Mumbai", "Bombay"],
    "BLR": ["Bengaluru", "Bangalore"],
    "CCU": ["Kolkata", "Calcutta"],
    "HYD": ["Hyderabad"],
    "MAA": ["Chennai", "Madras"],
}

# Secondary airports the OTAs mix into results for the cities above
NEARBY_CODES = {"NMI", "HDO", "DXN"}
NEARBY_NAMES = ["Navi Mumbai", "Hindon", "Noida International", "Jewar"]

# Indian airport codes, used to read route codes off card text
# (so random 3-letter words on a card are never mistaken for airports)
KNOWN_AIRPORTS = set("""
DEL BOM BLR MAA CCU HYD COK AMD PNQ GOI GOX JAI LKO PAT GAU BBI IXC SXR ATQ IXB TRV IXR
NAG IDR BHO VNS IXE IXM CJB TRZ VTZ RPR IXJ DED IXA IMF DIB IXL IXZ UDR JDH BDQ STV RAJ
VGA TIR HBX IXG IXU NDC ISK KLH AGR GWL JLR HJR KNU IXD GOP DBR IXS AJL SHL DMU TEZ JRH
IXI LUH DHM KUU BUP SLV IXY PBD BHU BHJ JGA DIU NMI HDO DXN KQH HSR SAG CDP RJA TCR VDY
BEK IXK JSA IXP PGH HGI AIP CNN MYQ IXT KJB TNI GAY BKB IXH AYJ DGH JRG RDP SXV
""".split())


def route_matches(card_origin: Optional[str], card_dest: Optional[str], origin: str, dest: str) -> bool:
    """Exact airports only. A Navi Mumbai / Hindon / Noida card is never the route we searched."""
    if not card_origin or not card_dest:
        return False
    return card_origin.strip().upper() == origin and card_dest.strip().upper() == dest


def card_route(card_text: str) -> Optional[Tuple[str, str]]:
    """Read (origin, destination) off a results card whose airport codes sit on their
    own lines. First code = departure, last code = arrival (a layover code in between
    is ignored). Returns None when the card doesn't show readable codes — such a card
    is never accepted."""
    codes = [c for c in re.findall(r"(?m)^\s*\(?([A-Z]{3})\)?\s*$", card_text or "") if c in KNOWN_AIRPORTS]
    if len(codes) < 2:
        return None
    return codes[0], codes[-1]


# ---------------------------------------------------------------------------
# "No flights" — only on positive evidence
# ---------------------------------------------------------------------------

class NoFlights(Exception):
    """Raised when the page clearly shows there is nothing to book for this exact route/date."""


class InvalidRecord(Exception):
    """Raised when a checkout-page record fails verification (the attempt is retried)."""


NO_FLIGHT_PATTERNS = [
    r"no flights? (?:were |are )?(?:found|available)",
    r"(?:could ?n[o']?t|could not|unable to) find (?:any )?flights?",
    r"no results? (?:were )?found",
    r"flights? (?:are |is )?sold out",
    r"no flights? (?:match|matching|for (?:this|the selected|your))",
    r"oops[!,.]? no flights?",
    r"no direct or connecting flights",
]


def no_flights_text(page_text: str) -> Optional[str]:
    t = (page_text or "").lower()
    for p in NO_FLIGHT_PATTERNS:
        m = re.search(p, t)
        if m:
            return m.group(0)
    return None


def check_no_flights_text(page_text: str) -> None:
    """Raise NoFlights if the page itself says there are no flights."""
    phrase = no_flights_text(page_text)
    if phrase:
        raise NoFlights(f"page says '{phrase}'")


def check_cards_route(card_routes: Iterable[Optional[Tuple[str, str]]], origin: str, dest: str,
                      complete: bool) -> None:
    """Every readable card is for a different airport pair (e.g. only DEL->NMI on a sold-out
    day) → NoFlights. Only when the whole result list was read (complete=True) and at least
    one card was readable; unreadable cards are never evidence of anything."""
    readable = [r for r in card_routes if r]
    if not complete or not readable:
        return
    if any(route_matches(o, d, origin, dest) for o, d in readable):
        return
    pairs = ", ".join(sorted({f"{o}->{d}" for o, d in readable}))
    raise NoFlights(f"only other airports listed ({pairs})")


# ---------------------------------------------------------------------------
# Checkout verification + record validation
# ---------------------------------------------------------------------------

_MONTHS = ["January", "February", "March", "April", "May", "June", "July",
           "August", "September", "October", "November", "December"]


def _date_regexes(d: date) -> List[str]:
    full = _MONTHS[d.month - 1]
    mon = full[:3]
    mon_alt = f"(?:{full}|{mon}|Sept)" if d.month == 9 else f"(?:{full}|{mon})"
    day = rf"0?{d.day}"
    return [
        rf"(?<!\d){day}\s*(?:st|nd|rd|th)?[\s\-,]*{mon_alt}(?![a-z])",        # 2 Nov / 02-Nov / 31Oct2026
        rf"(?<![A-Za-z]){mon_alt}[\s\-,]*{day}(?!\d)",                         # Nov 2 / November 02
        rf"(?<!\d){d.day:02d}[/\-.]{d.month:02d}[/\-.]{d.year}(?!\d)",         # 02/11/2026
        rf"(?<!\d){d.day}[/\-.]{d.month}[/\-.]{d.year}(?!\d)",                 # 2/11/2026
        rf"{d.year}-{d.month:02d}-{d.day:02d}",                                # 2026-11-02
    ]


def _has_place(text: str, code: str) -> bool:
    if re.search(rf"(?<![A-Z]){code}(?![A-Z])", text):
        return True
    clean = text
    for n in NEARBY_NAMES:
        clean = re.sub(re.escape(n), " ", clean, flags=re.I)
    return any(re.search(rf"\b{re.escape(n)}\b", clean, re.I) for n in CITY_NAMES.get(code, []))


def verify_checkout(checkout_text: str, origin: str, dest: str, travel: date) -> List[str]:
    """Checks the CHECKOUT page (not the results page) shows the route and date we searched.
    Returns a list of problems (empty = verified)."""
    t = checkout_text or ""
    problems = []
    nearby = [c for c in NEARBY_CODES if c not in (origin, dest) and re.search(rf"(?<![A-Z]){c}(?![A-Z])", t)]
    nearby += [n for n in NEARBY_NAMES if re.search(rf"\b{re.escape(n)}\b", t, re.I)]
    if nearby:
        problems.append(f"checkout mentions another airport ({', '.join(nearby)})")
    if not _has_place(t, origin):
        problems.append(f"checkout does not show origin {origin}")
    if not _has_place(t, dest):
        problems.append(f"checkout does not show destination {dest}")
    if not any(re.search(p, t, re.I) for p in _date_regexes(travel)):
        problems.append(f"checkout does not show travel date {travel:%d %b %Y}")
    return problems


FLIGHT_NO_RE = re.compile(r"^[A-Z0-9]{2}\s?-?\s?\d{1,5}$")

# Indian domestic carriers (IATA codes) — used to read every leg's flight number off a checkout page
AIRLINE_CODES = ["6E", "AI", "IX", "SG", "QP", "UK", "I5", "9I", "S5", "G8", "OG", "2T", "S9"]
_LEG_RE = re.compile(r"(?<![A-Z0-9])(" + "|".join(AIRLINE_CODES) + r")\s?-?\s?(\d{2,4})(?!\d)")


def checkout_legs(checkout_text: str) -> List[str]:
    """Flight numbers on the checkout page, in order of first appearance, normalised to XX-123."""
    out: List[str] = []
    for code, num in _LEG_RE.findall(checkout_text or ""):
        fn = f"{code}-{int(num)}"
        if fn not in out:
            out.append(fn)
    return out


def _norm_fn(fn: str) -> str:
    m = re.match(r"^([A-Z0-9]{2})\s?-?\s?0*(\d{1,5})$", (fn or "").strip().upper())
    return f"{m.group(1)}-{int(m.group(2))}" if m else (fn or "").strip().upper()


def _num(v) -> Optional[float]:
    try:
        return float(str(v).replace(",", "").strip())
    except (TypeError, ValueError):
        return None


def value_problems(row: dict) -> List[str]:
    """Is this an actual checkout fare? (used by the scraper AND re-checked by the orchestrator)"""
    p = []
    base, tax, disc, total = (_num(row.get(k)) for k in ("base_fare", "taxes", "discount", "total_fare"))
    if base is None or base <= 0:
        p.append("base fare missing")
    if total is None or total <= 0:
        p.append("total missing")
    if tax is None or tax < 0:
        p.append("taxes missing")
    if disc is None or disc < 0:
        p.append("discount invalid")
    if not p and abs(base + tax - disc - total) > 1:
        p.append(f"fare lines don't add up: {base:.0f} + {tax:.0f} - {disc:.0f} != {total:.0f}")
    if total and not (500 <= total <= 300000):
        p.append(f"total {total:.0f} outside a plausible domestic fare")
    carrier = (row.get("carrier_name") or "").strip()
    if not carrier or carrier.lower() == "unknown":
        p.append("carrier missing")
    fn = (row.get("flight_number") or "").strip().upper()
    legs = [x.strip() for x in fn.split("/")]           # connections: "IX-1361/IX-1066"
    if not fn or any(not FLIGHT_NO_RE.match(x) or re.sub(r"\D", "", x).strip("0") == "" or x.startswith("XX")
                     for x in legs):
        p.append(f"flight number '{fn}' invalid")
    if (row.get("currency") or "INR") != "INR":
        p.append("currency not INR")
    return p


def finalize_record(record: dict, *, origin: str, dest: str, window: int, base_date: date,
                    checkout_text: str) -> dict:
    """Last step before a record may be written as 'available'. Stamps the route/date
    fields from what was SEARCHED, verifies the checkout page and the fare values.
    Raises InvalidRecord (the attempt is retried) if anything is off."""
    travel = travel_date(base_date, window)
    record["origin"] = origin
    record["destination"] = dest
    record["flight_date"] = travel.isoformat()
    record["advance_purchase_window"] = f"T+{window}"
    record["extraction_timestamp"] = now_ist_str()
    # Connecting itinerary: record every leg ("IX-1361/IX-1066"), read off the checkout page —
    # only when the page shows exactly stops+1 flight numbers starting with the card's flight
    try:
        stops = int(record.get("stops") or 0)
    except (TypeError, ValueError):
        stops = 0
    if stops > 0 and "/" not in str(record.get("flight_number", "")):
        legs = checkout_legs(checkout_text)
        if len(legs) == stops + 1 and legs[0] == _norm_fn(str(record.get("flight_number", ""))):
            record["flight_number"] = "/".join(legs)
        else:
            print(f"    [~] {stops}-stop itinerary: could not read every leg on checkout "
                  f"(found {legs[:6]}) — keeping first leg {record.get('flight_number')}")
    problems = verify_checkout(checkout_text, origin, dest, travel) + value_problems(record)
    if problems:
        raise InvalidRecord("; ".join(problems))
    record["status"] = "available"
    return record


def no_flights_record(fallback_record: dict) -> dict:
    r = dict(fallback_record)
    r.update({"status": "no_flights", "carrier_name": "None", "carrier_code": "--",
              "flight_number": "--", "base_fare": 0, "taxes": 0, "discount": 0,
              "total_fare": 0, "extraction_timestamp": now_ist_str()})
    return r


# ---------------------------------------------------------------------------
# Row verdicts (orchestrator) — one definition of success, used everywhere
# ---------------------------------------------------------------------------

def row_verdict(row: dict, base_date: Optional[date]) -> Tuple[str, str]:
    """('good' | 'no_flights' | 'failed', reason)"""
    status = (row.get("status") or "").strip()
    try:
        window = int(str(row.get("advance_purchase_window", "")).replace("T+", ""))
    except ValueError:
        return "failed", "bad window"
    if base_date is not None:
        want = travel_date(base_date, window).isoformat()
        if (row.get("flight_date") or "") != want:
            return "failed", f"flight_date {row.get('flight_date')} != {want}"
    if status == "no_flights":
        if all((_num(row.get(k)) or 0) == 0 for k in ("base_fare", "taxes", "total_fare")):
            return "no_flights", "no flights for this route/date"
        return "failed", "no_flights row carries fares"
    if status != "available":
        return "failed", f"status {status or 'missing'}"
    probs = value_problems(row)
    if probs:
        return "failed", "; ".join(probs)
    return "good", ""


def is_final(verdict: str) -> bool:
    return verdict in ("good", "no_flights")


# ---------------------------------------------------------------------------
# Failure reporting (scraper → orchestrator)
# ---------------------------------------------------------------------------

BLOCK_MARKERS = [
    "hard_block", "captcha", "soft_block", "phantom_200", "network_block", "needs session rebuild",
    "network problem", "access denied", "you are offline", "pardon our interruption",
    "unusual traffic", "request blocked", "are you a robot", "verify you are human",
]


def classify_error(message: str) -> str:
    m = (message or "").lower()
    if any(b in m for b in BLOCK_MARKERS):
        return "block"
    return "code"


def report_failure(script_file: str, origin: str, dest: str, window: int, attempt: int,
                   message: str, kind: Optional[str] = None) -> None:
    """One JSON line per failed attempt in debug/failures.jsonl — the orchestrator uses it
    to tell bot blocks (back off, don't heal) from code failures (heal)."""
    try:
        d = os.path.join(os.path.dirname(os.path.abspath(script_file)), "debug")
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "failures.jsonl"), "a", encoding="utf-8") as f:
            f.write(json.dumps({
                "key": key_of(origin, dest, window), "attempt": attempt,
                "kind": kind or classify_error(message), "message": (message or "")[:500],
                "at": now_ist_str(),
            }) + "\n")
    except Exception:
        pass


def read_failures(debug_dir: str) -> Dict[str, List[dict]]:
    out: Dict[str, List[dict]] = {}
    path = os.path.join(debug_dir, "failures.jsonl")
    if not os.path.exists(path):
        return out
    with open(path, encoding="utf-8") as f:
        for line in f:
            try:
                e = json.loads(line)
                out.setdefault(e["key"], []).append(e)
            except Exception:
                continue
    return out


def rules_lines(code: str) -> Counter:
    """Every line that calls into this module. The healer may not add, remove or change
    any of them (compared as a multiset of stripped lines)."""
    return Counter(l.strip() for l in code.splitlines() if re.search(r"\brules\.", l))
