"""
Shared orchestrator for every site (each site's orchestrator.py is just its config).

  Phase 1  full scrape with the main scraper → master CSV (rows saved as they finish)
  Phase 2  same scraper re-runs ONLY the failed/missing routes → good rows merged in
  Phase 3  AI healer → <site>_candidate.py, treated as a transaction:
             1. candidate runs the FAILED routes          (staging, never "latest")
             2. if every one of them now passes → candidate runs the routes that
                ALREADY passed (regression)
             3. COMMIT only if all routes pass with verified data:
                   back up main scraper → candidate becomes main → master CSV replaced
                   with the candidate's rows (one code version, all routes)
                ROLLBACK otherwise: main scraper and master CSV untouched,
                   candidate + its patch saved in rejected/

Success is defined once, in rules.row_verdict(): checkout-verified 'available' rows
whose fare lines add up, or confirmed 'no_flights' rows.
"""

import ast
import csv
import difflib
import glob
import json
import os
import queue
import random
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from datetime import date, datetime, timedelta
from typing import Dict, List, Optional, Tuple

from . import rules

API_KEY = os.getenv("NVIDIA_API_KEY", "")
LLM_URL = "https://integrate.api.nvidia.com/v1/chat/completions"
LLM_MODEL = "nvidia/nemotron-3-ultra-550b-a55b"

HEAL_ROUNDS = 3
_PROCESS_START = time.monotonic()
HEALER_BUDGET_S = int(os.getenv("HEALER_TIME_BUDGET_S", "3600"))
STALL_TIMEOUT_S = 20 * 60          # scraper printed nothing for 20 min → killed
HTML_PER_FAILURE = 8000
MAX_FAILURES_IN_PROMPT = 4
MAX_CODE_CHARS = 60000


class Site:
    def __init__(self, name: str, label: str, source: str, folder: str, block_markers=()):
        self.name = name                    # easemytrip
        self.label = label                  # EASEMYTRIP
        self.source = source                # EaseMyTrip
        self.folder = os.path.abspath(folder)
        self.block_markers = tuple(block_markers)

    def path(self, *parts) -> str:
        return os.path.join(self.folder, *parts)

    @property
    def script(self) -> str:
        return self.path(f"{self.name}.py")

    @property
    def candidate(self) -> str:
        return self.path(f"{self.name}_candidate.py")


# ---------------------------------------------------------------------------
# Logging: terminal + RunningLogs.txt (exact copy). The previous log is archived
# to logs/ before RunningLogs.txt is cleared, so --resume never loses history.
# ---------------------------------------------------------------------------

class _Tee:
    def __init__(self, stream, fh):
        self.stream, self.fh = stream, fh

    def write(self, data):
        self.stream.write(data)
        self.stream.flush()
        self.fh.write(data)
        self.fh.flush()

    def flush(self):
        self.stream.flush()
        self.fh.flush()

    def isatty(self):
        return self.stream.isatty()


def _setup_logging(site: Site) -> None:
    for s in (sys.__stdout__, sys.__stderr__):
        try:
            s.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    log_file = site.path("RunningLogs.txt")
    if os.path.exists(log_file) and os.path.getsize(log_file) > 0:
        os.makedirs(site.path("logs"), exist_ok=True)
        stamp = datetime.fromtimestamp(os.path.getmtime(log_file)).strftime("%Y%m%d_%H%M%S")
        shutil.move(log_file, site.path("logs", f"RunningLogs_{stamp}.txt"))
    fh = open(log_file, "w", encoding="utf-8")
    sys.stdout = _Tee(sys.__stdout__, fh)
    sys.stderr = _Tee(sys.__stderr__, fh)


def log(msg: str = "") -> None:
    print(msg, flush=True)


# ---------------------------------------------------------------------------
# CSV + manifest helpers
# ---------------------------------------------------------------------------

def _read_rows(path: Optional[str]) -> Dict[str, dict]:
    """key → row. If a key appears twice, a final (good/no_flights) row wins over a failed one."""
    rows: Dict[str, dict] = {}
    if not path or not os.path.exists(path):
        return rows
    with open(path, encoding="utf-8") as f:
        for r in csv.DictReader(f):
            k = rules.row_key(r)
            if k not in rows or rules.row_verdict(rows[k], None)[0] == "failed":
                rows[k] = r
    return rows


def _atomic_write_csv(path: str, rows: List[dict]) -> None:
    fd, tmp = tempfile.mkstemp(suffix=".csv.tmp", dir=os.path.dirname(path))
    try:
        with os.fdopen(fd, "w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=rules.CSV_HEADERS, extrasaction="ignore")
            w.writeheader()
            w.writerows(rows)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except Exception:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def _atomic_write_text(path: str, text: str) -> None:
    fd, tmp = tempfile.mkstemp(suffix=".tmp", dir=os.path.dirname(path))
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def _placeholder(site: Site, key: str, base_date: date) -> dict:
    t = rules.target_from_key(key)
    return {
        "record_id": "", "extraction_timestamp": rules.now_ist_str(), "source": site.source,
        "source_type": "OTA", "origin": t["origin"], "destination": t["dest"],
        "flight_date": rules.travel_date(base_date, t["window"]).isoformat(),
        "advance_purchase_window": f"T+{t['window']}", "carrier_name": "Unknown",
        "carrier_code": "XX", "flight_number": "XX-0000", "stops": 0, "fare_class": "Economy",
        "base_fare": 0, "taxes": 0, "discount": 0, "total_fare": 0, "currency": "INR",
        "status": "fallback",
    }


class Run:
    """One master CSV + its manifest (base date and the exact list of routes expected)."""

    def __init__(self, site: Site, master: str, base_date: date, keys: List[str]):
        self.site, self.master, self.base_date, self.keys = site, master, base_date, keys

    @property
    def manifest_path(self) -> str:
        return self.master[:-4] + ".manifest.json"

    def save_manifest(self) -> None:
        _atomic_write_text(self.manifest_path, json.dumps(
            {"site": self.site.label, "base_date": self.base_date.isoformat(), "keys": self.keys,
             "created": rules.now_ist_str()}, indent=2))

    def rows(self) -> Dict[str, dict]:
        return _read_rows(self.master)

    def verdicts(self, rows: Optional[Dict[str, dict]] = None) -> Dict[str, Tuple[str, str]]:
        rows = self.rows() if rows is None else rows
        out = {}
        for k in self.keys:
            out[k] = rules.row_verdict(rows[k], self.base_date) if k in rows else ("failed", "missing (never scraped)")
        return out

    def failing(self) -> List[str]:
        """Failed or missing routes that can still be scraped (travel date not in the past)."""
        today = rules.today_ist()
        out = []
        for k, (v, _) in self.verdicts().items():
            if rules.is_final(v):
                continue
            if rules.travel_date(self.base_date, rules.target_from_key(k)["window"]) < today:
                continue
            out.append(k)
        return out

    def expired(self) -> List[str]:
        today = rules.today_ist()
        return [k for k, (v, _) in self.verdicts().items()
                if not rules.is_final(v) and rules.travel_date(self.base_date, rules.target_from_key(k)["window"]) < today]

    def merge(self, new_rows: Dict[str, dict], label: str) -> int:
        """Swap in rows that pass the verdict (same-code retries only; candidates go through commit())."""
        current = self.rows()
        n = 0
        for k, r in new_rows.items():
            if k in self.keys and rules.is_final(rules.row_verdict(r, self.base_date)[0]):
                current[k] = r
                n += 1
        if n:
            self.write_complete(current)
            log(f"[+] {label}: merged {n} verified row(s) into {os.path.basename(self.master)}")
        else:
            log(f"[-] {label}: nothing to merge")
        return n

    def write_complete(self, rows: Dict[str, dict]) -> None:
        """Atomic rewrite with exactly one row per expected route, in order. Routes that
        were never scraped get an explicit fallback row instead of silently missing."""
        ordered = [rows.get(k) or _placeholder(self.site, k, self.base_date) for k in self.keys]
        _atomic_write_csv(self.master, ordered)


def _latest_master(site: Site) -> Optional[str]:
    """Only top-level output/<LABEL>_flights_*.csv files are masters; retry and candidate
    output lives in output/staging/ and can never be picked by --resume."""
    files = [f for f in glob.glob(site.path("output", f"{site.label}_flights_*.csv"))]
    return max(files, key=os.path.getmtime) if files else None


def _load_run(site: Site, master: str) -> Run:
    man = master[:-4] + ".manifest.json"
    if os.path.exists(man):
        m = json.load(open(man, encoding="utf-8"))
        return Run(site, master, date.fromisoformat(m["base_date"]), m["keys"])
    # Older CSV without a manifest: infer the base date from its rows
    rows = _read_rows(master)
    bases = []
    for r in rows.values():
        try:
            w = int(str(r["advance_purchase_window"]).replace("T+", ""))
            bases.append(date.fromisoformat(r["flight_date"]) - timedelta(days=w))
        except Exception:
            continue
    base = max(set(bases), key=bases.count) if bases else rules.today_ist()
    keys = [rules.target_key(t) for t in rules.expected_targets()]
    run = Run(site, master, base, keys)
    log(f"[~] No manifest for {os.path.basename(master)} — inferred base date {base}")
    run.save_manifest()
    return run


# ---------------------------------------------------------------------------
# Running a scraper
# ---------------------------------------------------------------------------

def _clear_debug(site: Site) -> None:
    d = site.path("debug")
    if os.path.isdir(d):
        for f in glob.glob(os.path.join(d, "*")):
            try:
                os.remove(f)
            except Exception:
                pass
    log("[*] Cleared debug/ so the next run's failures are the only ones there.")


def _clear_staging(site: Site) -> None:
    d = site.path("output", "staging")
    if os.path.isdir(d):
        shutil.rmtree(d, ignore_errors=True)


def run_scraper(site: Site, script: str, keys: List[str], out_path: str, base_date: date) -> Dict[str, dict]:
    """Runs the scraper as a subprocess on exactly these routes, writing to out_path.
    Returns the rows it wrote (possibly partial if it crashed)."""
    targets = [rules.target_from_key(k) for k in keys]
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    cmd = [sys.executable, "-u", script, "--targets", json.dumps(targets),
           "--out", out_path, "--base-date", base_date.isoformat()]
    log(f"[*] Running {os.path.basename(script)} on {len(keys)} route(s) → {os.path.relpath(out_path, site.folder)}")
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                            encoding="utf-8", errors="replace", bufsize=1, cwd=site.folder)
    q: "queue.Queue[Optional[str]]" = queue.Queue()

    def _pump():
        for line in proc.stdout:
            q.put(line)
        q.put(None)

    threading.Thread(target=_pump, daemon=True).start()
    last = time.time()
    tail: List[str] = []
    done_since = None
    while True:
        try:
            line = q.get(timeout=5)
        except queue.Empty:
            # Every route already has its row → give the scraper 60s to shut down, then stop it
            if all(k in _read_rows(out_path) for k in keys):
                done_since = done_since or time.time()
                if time.time() - done_since > 60:
                    log("[~] All routes are saved but the scraper hasn't exited after 60s — stopping it")
                    proc.kill()
                    break
            if time.time() - last > STALL_TIMEOUT_S:
                log(f"[!] Scraper printed nothing for {STALL_TIMEOUT_S // 60} min — killing it")
                proc.kill()
                break
            continue
        if line is None:
            break
        last = time.time()
        tail = (tail + [line])[-80:]
        sys.stdout.write(line)
    proc.wait()
    if proc.returncode not in (0, None) and not done_since:
        log(f"[!] Scraper exited with code {proc.returncode}")
        # The process itself crashed: keep its last output so the healer can see why
        os.makedirs(site.path("debug"), exist_ok=True)
        with open(site.path("debug", f"process_crash_{datetime.now():%H%M%S}.txt"), "w", encoding="utf-8") as f:
            f.write(f"--- SCRAPER PROCESS CRASHED (exit {proc.returncode}) ---\n" + "".join(tail))
    rows = _read_rows(out_path)
    missing = [k for k in keys if k not in rows]
    if missing:
        log(f"[!] {len(missing)} route(s) produced no row (crash?): {', '.join(missing)}")
    return rows


# ---------------------------------------------------------------------------
# Failure classification (blocks vs code problems)
# ---------------------------------------------------------------------------

def _blocked_keys(site: Site, keys: List[str]) -> List[str]:
    """A route counts as blocked when every recorded failed attempt was a bot block."""
    fails = rules.read_failures(site.path("debug"))
    out = []
    for k in keys:
        entries = fails.get(k, [])
        if entries and all(e.get("kind") == "block" or _looks_blocked(site, e.get("message", "")) for e in entries):
            out.append(k)
    return out


def _looks_blocked(site: Site, text: str) -> bool:
    t = (text or "").lower()
    return any(m.lower() in t for m in list(rules.BLOCK_MARKERS) + list(site.block_markers))


# ---------------------------------------------------------------------------
# Healer: prompt building, LLM call, patch application
# ---------------------------------------------------------------------------

class _DOMSanitizer:
    BLOCK = {"script", "style", "svg", "noscript", "iframe", "canvas"}
    KEEP_ATTRS = {"id", "class", "data-testid", "data-test", "data-test-attrib", "data-flight-id",
                  "type", "role", "href", "og", "ds", "fn", "price", "aircode"}

    @classmethod
    def clean(cls, html: str) -> str:
        from html.parser import HTMLParser

        out: List[str] = []
        skip = [0]

        class P(HTMLParser):
            def handle_starttag(self, tag, attrs):
                if tag in cls.BLOCK:
                    skip[0] += 1
                    return
                if skip[0] or tag in ("meta", "link", "img", "path", "circle", "rect"):
                    return
                a = " ".join(f'{k}="{v}"' if v else k for k, v in attrs if k in cls.KEEP_ATTRS)
                out.append(f"<{tag} {a}>" if a else f"<{tag}>")

            def handle_endtag(self, tag):
                if tag in cls.BLOCK:
                    skip[0] = max(0, skip[0] - 1)
                    return
                if not skip[0] and tag not in ("meta", "link", "img", "path", "circle", "rect"):
                    out.append(f"</{tag}>")

            def handle_data(self, data):
                if not skip[0] and data.strip():
                    out.append(data.strip())

        P().feed(html)
        return re.sub(r">\s+<", "><", "".join(out))


_FOCUS_WORDS = ["Book Now", "BOOK NOW", "Book", "VIEW FARES", "View Fares", "VIEW PRICES",
                "Price Summary", "Fare Summary", "Base Fare", "Total Amount", "Grand Total", "₹"]


def _html_excerpt(html: str) -> str:
    s = _DOMSanitizer.clean(html)
    for w in _FOCUS_WORDS:
        i = s.find(w)
        if i != -1:
            return "...[TRUNCATED]..." + s[max(0, i - 2000): i + HTML_PER_FAILURE - 2000] + "...[TRUNCATED]..."
    return s[:HTML_PER_FAILURE] + "...[TRUNCATED]..."


def _collect_failures(site: Site, blocked: List[str]) -> List[dict]:
    """Unique code failures (bot blocks excluded) with their traceback and page HTML."""
    out, seen = [], set()
    for txt in sorted(glob.glob(site.path("debug", "*.txt"))):
        tb = open(txt, encoding="utf-8", errors="replace").read()
        m = re.search(r"_([A-Z]{3})_([A-Z]{3})_T(\d+)", os.path.basename(txt))
        key = rules.key_of(*m.groups()) if m else ""
        if key in blocked or _looks_blocked(site, tb):
            continue
        sig = tb.strip()[-200:]
        if sig in seen:
            continue
        seen.add(sig)
        html_path = txt[:-4] + ".html"
        html = ""
        if os.path.exists(html_path):
            raw = open(html_path, encoding="utf-8", errors="replace").read()
            html = "[Bot-block page — not a code issue]" if _looks_blocked(site, raw[:20000]) else _html_excerpt(raw)
        out.append({"name": os.path.basename(txt)[:-4], "key": key, "traceback": tb, "html": html})
    return out[:MAX_FAILURES_IN_PROMPT]


def _functions_for_prompt(code: str, failures: List[dict], script_name: str) -> str:
    """extract_flight_records + every function in the traceback frames + the functions those
    call (one level), from the code being patched — not just one function."""
    tree = ast.parse(code)
    funcs: Dict[str, ast.AST] = {}
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name not in funcs:
            funcs[node.name] = node

    def callees(node) -> List[str]:
        names = []
        for n in ast.walk(node):
            if isinstance(n, ast.Call):
                f = n.func
                nm = f.id if isinstance(f, ast.Name) else (f.attr if isinstance(f, ast.Attribute) else None)
                if nm and nm in funcs and nm not in names:
                    names.append(nm)
        return names

    wanted: List[str] = []
    for f in failures:
        for nm in re.findall(rf'File ".*?{re.escape(script_name)}", line \d+, in (\w+)', f["traceback"]):
            if nm in funcs and nm not in wanted:
                wanted.append(nm)
    for root in ("extract_flight_records", "_pick_cheapest_card"):
        if root in funcs and root not in wanted:
            wanted.insert(0, root)
    for nm in list(wanted):
        for c in callees(funcs[nm]):
            if c not in wanted:
                wanted.append(c)

    parts, total = [], 0
    for nm in wanted:
        seg = ast.get_source_segment(code, funcs[nm]) or ""
        if total + len(seg) > MAX_CODE_CHARS:
            continue
        parts.append(seg)
        total += len(seg)
    return "\n\n".join(parts)


def _build_prompt(site: Site, code: str, failures: List[dict]) -> str:
    p = ["You are repairing a Playwright flight-fare scraper whose site layout changed.\n",
         "RULES (patches breaking these are rejected automatically):",
         '1. Output ONLY a raw JSON array: [{"find": "exact old code", "replace": "new code"}]. No markdown.',
         "2. Each 'find' must be copied character-for-character from the code below and must occur",
         "   exactly ONCE in the file (include enough surrounding lines to make it unique).",
         "3. Never add, remove or change any line that calls `rules.` — those enforce exact airports,",
         "   travel dates and fare verification. Fix selectors/clicks/parsing around them instead.",
         "4. Fares must come from the checkout/review page. Never use search-results prices.",
         "5. If the failures are bot blocks/captchas, return [] — code changes can't fix those.\n",
         f"--- CODE FROM {site.name}.py ---\n```python\n{_functions_for_prompt(code, failures, site.name + '.py')}\n```\n",
         "--- FAILURES ---"]
    for i, f in enumerate(failures, 1):
        p.append(f"FAILURE #{i} ({f['name']}):\nTRACEBACK / ERROR:\n{f['traceback']}\n")
        if f["html"]:
            p.append(f"PAGE HTML (sanitized excerpt):\n{f['html']}\n")
    return "\n".join(p)


def _ask_llm(site: Site, prompt: str) -> Optional[List[dict]]:
    import requests

    _atomic_write_text(site.path("prompt.md"), prompt)
    log(f"[*] Prompt saved to prompt.md (~{len(prompt) // 4} tokens). Asking {LLM_MODEL}...")
    payload = {"model": LLM_MODEL, "max_tokens": 16384, "temperature": 0.2,
               "messages": [{"role": "user", "content": prompt}]}
    try:
        res = requests.post(LLM_URL, json=payload, timeout=300,
                            headers={"Authorization": f"Bearer {API_KEY}", "Content-Type": "application/json"}).json()
    except Exception as e:
        log(f"[-] LLM request failed: {e}")
        return None
    if "choices" not in res:
        log(f"[-] LLM API error: {str(res)[:500]}")
        return None
    choice = res["choices"][0]
    content = (choice.get("message") or {}).get("content") or ""
    log(f"\n--- LLM RESPONSE (finish_reason={choice.get('finish_reason')}) ---\n{content}\n--------------------------------\n")
    body = re.sub(r"^```(?:json)?\s*|\s*```$", "", content.strip())
    for cand in (body, body[body.find("["): body.rfind("]") + 1] if "[" in body else ""):
        try:
            parsed = json.loads(cand)
        except (ValueError, json.JSONDecodeError):
            continue
        if isinstance(parsed, list) and all(isinstance(x, dict) and isinstance(x.get("find"), str)
                                            and isinstance(x.get("replace"), str) for x in parsed):
            return parsed
    log("[-] LLM answer is not a JSON array of {find, replace} patches.")
    return None


def apply_patches(base_code: str, patches: List[dict]) -> Tuple[Optional[str], List[dict]]:
    """Returns (candidate_code, applied_patches) or (None, []) when nothing safe was applied."""
    code, applied = base_code, []
    for p in patches:
        find, repl = p["find"], p["replace"]
        n = code.count(find) if find.strip() else 0
        if n != 1:
            log(f"[-] Patch skipped: 'find' occurs {n} times (must be exactly once): {find.strip()[:60]!r}")
            continue
        code = code.replace(find, repl, 1)
        applied.append(p)
    if not applied:
        log("[-] No patch could be applied — candidate would be identical, not running it.")
        return None, []
    if code == base_code:
        log("[-] Patches change nothing — not running an identical candidate.")
        return None, []
    if rules.rules_lines(code) != rules.rules_lines(base_code):
        log("[-] Candidate rejected: it changes lines that call `rules.` (airport/date/fare checks).")
        return None, []
    try:
        ast.parse(code)
    except SyntaxError as e:
        log(f"[-] Candidate rejected: syntax error {e}")
        return None, []
    from . import patch_validator
    ok_ast, reason_ast = patch_validator.validate_candidate_ast(base_code, code)
    if not ok_ast:
        log(f"[-] Candidate rejected by AST Security Allowlist: {reason_ast}")
        return None, []
    return code, applied


# ---------------------------------------------------------------------------
# Transaction: commit / rollback / crash recovery
# ---------------------------------------------------------------------------

def _journal(site: Site) -> str:
    return site.path("output", ".commit_journal.json")


def recover_interrupted_commit(site: Site) -> None:
    """If a previous commit crashed halfway, put the old scraper back (the master CSV is
    replaced last, so it is still the old one)."""
    j = _journal(site)
    if not os.path.exists(j):
        return
    try:
        info = json.load(open(j, encoding="utf-8"))
        if info.get("stage") == "data_written":
            log("[~] Previous commit finished writing data before it was interrupted — keeping it.")
        elif os.path.exists(info["backup"]):
            shutil.copy2(info["backup"], site.script)
            log(f"[!] Previous commit was interrupted — restored {site.name}.py from {os.path.basename(info['backup'])}")
    finally:
        os.remove(j)


def commit(site: Site, run: Run, cand_code: str, base_code_main: str, patches: List[dict],
           rows: Dict[str, dict]) -> None:
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    os.makedirs(site.path("backups"), exist_ok=True)
    os.makedirs(site.path("patches"), exist_ok=True)
    backup = site.path("backups", f"{site.name}.py.{stamp}.bak")
    shutil.copy2(site.script, backup)
    _atomic_write_text(_journal(site), json.dumps({"stage": "start", "backup": backup}))

    diff = "".join(difflib.unified_diff(base_code_main.splitlines(True), cand_code.splitlines(True),
                                        f"{site.name}.py (before)", f"{site.name}.py (after)"))
    _atomic_write_text(site.path("patches", f"{stamp}.json"), json.dumps(patches, indent=2))
    _atomic_write_text(site.path("patches", f"{stamp}.diff"), diff)

    _atomic_write_text(site.script, cand_code)            # 1. code
    run.write_complete(rows)                              # 2. data = commit point
    _atomic_write_text(_journal(site), json.dumps({"stage": "data_written", "backup": backup}))
    os.remove(_journal(site))
    try:
        os.remove(site.candidate)
    except OSError:
        pass
    log(f"[+] COMMITTED: candidate is now {site.name}.py (backup: backups/{os.path.basename(backup)}, "
        f"patch: patches/{stamp}.diff). Master CSV rewritten with {len(rows)} verified rows.")


def reject(site: Site, code: str, patches: List[dict], reason: str) -> None:
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    os.makedirs(site.path("rejected"), exist_ok=True)
    _atomic_write_text(site.path("rejected", f"{site.name}_candidate_{stamp}.py"), code)
    _atomic_write_text(site.path("rejected", f"{site.name}_candidate_{stamp}.json"),
                       json.dumps({"reason": reason, "patches": patches}, indent=2))
    log(f"[-] ROLLBACK: {reason}. Candidate saved to rejected/{site.name}_candidate_{stamp}.py; "
        f"{site.name}.py and the master CSV are unchanged.")


# ---------------------------------------------------------------------------
# Phases
# ---------------------------------------------------------------------------

def _summary(run: Run, title: str) -> None:
    v = run.verdicts()
    good = [k for k, (x, _) in v.items() if x == "good"]
    nof = [k for k, (x, _) in v.items() if x == "no_flights"]
    bad = [k for k, (x, _) in v.items() if not rules.is_final(x)]
    log(f"\n[=] {title}: {len(good)} verified, {len(nof)} no-flights, {len(bad)} failed (of {len(run.keys)})")
    for k in bad:
        log(f"      ✗ {k}: {v[k][1]}")
    for k in nof:
        log(f"      ∅ {k}: no flights")
    exp = run.expired()
    if exp:
        log(f"[~] Travel date already passed for: {', '.join(exp)} — can't be retried")


def phase2(site: Site, run: Run, cooldown: bool = True) -> None:
    failing = run.failing()
    if not failing:
        return
    blocked = _blocked_keys(site, failing)
    log(f"\n=== PHASE 2: RETRY {len(failing)} route(s) with the same scraper ===")
    if cooldown:
        if len(blocked) * 2 >= len(failing):
            wait = random.uniform(8 * 60, 15 * 60)
            log(f"[*] {len(blocked)}/{len(failing)} failures were bot blocks — cooling down {wait / 60:.1f} min")
        else:
            wait = random.uniform(30, 60)
            log(f"[*] Cooldown {wait:.0f}s")
        time.sleep(wait)
    _clear_debug(site)
    out = site.path("output", "staging", "phase2.csv")
    rows = run_scraper(site, site.script, failing, out, run.base_date)
    run.merge(rows, "Phase 2")
    _clear_staging(site)


def phase3(site: Site, run: Run) -> None:
    failing = run.failing()
    if not failing:
        return
    blocked = _blocked_keys(site, failing)
    if len(blocked) == len(failing):
        log(f"\n[-] All {len(failing)} remaining failures are bot blocks — code changes can't fix that. "
            f"Skipping the AI healer. Re-run later with --resume.")
        return

    main_code = open(site.script, encoding="utf-8").read()
    base_code, base_patches = main_code, []          # what the next round patches
    all_keys = list(run.keys)
    before = run.verdicts()

    for rnd in range(1, HEAL_ROUNDS + 1):
        if time.monotonic() - _PROCESS_START > HEALER_BUDGET_S:
            log("[~] Elapsed time exceeded 60-min healer budget — skipping AI healer to preserve data.")
            break
        log(f"\n=== PHASE 3: AI HEALER round {rnd}/{HEAL_ROUNDS} — {len(failing)} failing route(s) ===")
        if rnd > 1:
            log("[*] Waiting 60s (NVIDIA rate limit)...")
            time.sleep(60)

        failures = _collect_failures(site, _blocked_keys(site, failing))
        if not failures:
            log("[-] No code-failure traces in debug/ to learn from. Stopping the healer.")
            break
        log(f"[*] {len(failures)} unique code failure(s) go into the prompt.")
        patches = _ask_llm(site, _build_prompt(site, base_code, failures))
        if not patches:
            continue
        cand_code, applied = apply_patches(base_code, patches)
        if cand_code is None:
            continue
        _atomic_write_text(site.candidate, cand_code)
        lineage = base_patches + applied

        # Step 1: candidate on the failed routes only
        _clear_debug(site)
        fix_rows = run_scraper(site, site.candidate, failing,
                               site.path("output", "staging", f"r{rnd}_failed.csv"), run.base_date)
        fixed = [k for k in failing if k in fix_rows
                 and rules.is_final(rules.row_verdict(fix_rows[k], run.base_date)[0])]
        log(f"[*] Candidate fixed {len(fixed)}/{len(failing)} failing route(s).")

        if len(fixed) < len(failing):
            if fixed:
                log("[*] Partial fix — next round builds on this candidate (nothing committed yet).")
                base_code, base_patches = cand_code, lineage
            continue

        # Step 2: regression on the routes that already passed
        passing = [k for k in all_keys if k not in failing and k not in run.expired()]
        reg_rows: Dict[str, dict] = {}
        if passing:
            log(f"\n[*] All failed routes fixed. Regression check: candidate re-runs the {len(passing)} "
                f"route(s) that already passed...")
            reg_rows = run_scraper(site, site.candidate, passing,
                                   site.path("output", "staging", f"r{rnd}_regression.csv"), run.base_date)
        broken = []
        for k in passing:
            v = rules.row_verdict(reg_rows[k], run.base_date)[0] if k in reg_rows else "failed"
            if v != before[k][0] and not (before[k][0] == "no_flights" and v == "good"):
                broken.append(f"{k} ({before[k][0]} → {v})")
        if broken:
            reject(site, cand_code, lineage, f"candidate broke {len(broken)} route(s) that worked: {', '.join(broken)}")
            base_code, base_patches = main_code, []
            continue

        # Step 3: all routes pass → commit code + data together
        rows = dict(reg_rows)
        rows.update({k: fix_rows[k] for k in failing})
        for k in run.expired():                      # past dates keep whatever they had
            if k in run.rows():
                rows[k] = run.rows()[k]
        commit(site, run, cand_code, main_code, lineage, rows)
        _clear_staging(site)
        return

    if os.path.exists(site.candidate):
        reject(site, open(site.candidate, encoding="utf-8").read(), base_patches,
               f"healer could not make all routes pass in {HEAL_ROUNDS} rounds")
        os.remove(site.candidate)
    _clear_staging(site)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main(site: Site) -> None:
    import argparse

    ap = argparse.ArgumentParser()
    ap.add_argument("--resume", action="store_true", help="Continue the latest master CSV from Phase 2")
    ap.add_argument("--ai", action="store_true", help="With --resume: go straight to Phase 3")
    args = ap.parse_args()

    _setup_logging(site)
    os.makedirs(site.path("output"), exist_ok=True)

    lock = site.path("output", ".orchestrator.lock")
    if os.path.exists(lock):
        try:
            pid = int(open(lock).read().strip())
            os.kill(pid, 0)
            log(f"[-] Another orchestrator (pid {pid}) is running for {site.label}. Exiting.")
            return
        except (ValueError, OSError):
            pass                                    # stale lock
    open(lock, "w").write(str(os.getpid()))

    try:
        recover_interrupted_commit(site)
        _clear_staging(site)
        if os.path.exists(site.candidate):
            os.remove(site.candidate)

        if args.resume:
            master = _latest_master(site)
            if not master:
                log("[-] No master CSV to resume from.")
                return
            run = _load_run(site, master)
            log(f"\n=== RESUMING {os.path.basename(master)} (base date {run.base_date}) ===")
            run.write_complete(run.rows())          # make missing routes explicit
            _summary(run, "Current state")
            if not args.ai:
                phase2(site, run, cooldown=False)
        else:
            base = rules.today_ist()
            keys = [rules.target_key(t) for t in rules.expected_targets()]
            master = site.path("output", f"{site.label}_flights_{datetime.now():%Y%m%d_%H%M%S}.csv")
            run = Run(site, master, base, keys)
            run.save_manifest()
            log(f"\n=== PHASE 1: FULL SCRAPE — {len(keys)} routes, base date {base} (T+N counted from this) ===")
            _clear_debug(site)
            run_scraper(site, site.script, keys, master, base)
            run.write_complete(run.rows())          # missing routes (crash) become explicit fallbacks
            _summary(run, "After Phase 1")
            if run.failing():
                phase2(site, run)
                _summary(run, "After Phase 2")

        if run.failing():
            phase3(site, run)
        _summary(run, "FINAL")
        log(f"[=] Master CSV: {run.master}")
    finally:
        _clear_staging(site)
        try:
            os.remove(lock)
        except OSError:
            pass
