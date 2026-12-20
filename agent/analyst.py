#!/usr/bin/env python3
"""Market Analyst agent, v1.

Principle: code computes every number; the model only writes the words.

  python agent/analyst.py            # same as --dry-run
  python agent/analyst.py --dry-run  # compute facts, print prompts; no API call, no file
  python agent/analyst.py --run      # also call the model, check its numbers, save analysis.json
"""
from __future__ import annotations

import argparse
import calendar
import json
import os
import re
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

AGENT_DIR = Path(__file__).resolve().parent
REPO_ROOT = AGENT_DIR.parent
ENV_PATH = AGENT_DIR / ".env"
COMPANIES_PATH = REPO_ROOT / "docs" / "data" / "companies.json"
OUTPUT_PATH = REPO_ROOT / "docs" / "data" / "analysis.json"

WORKER_HISTORY_URL = "https://watchlist-quotes.dashboardtesting.workers.dev/history"
WORKER_ORIGIN = "http://localhost:8000"
HTTP_TIMEOUT_S = 20

MODEL = "claude-sonnet-5-5"
MAX_TOKENS = 400
MAX_ATTEMPTS = 2  # first try + one retry

# A window's first close must be within this many days of the ideal start date,
# otherwise the history is too short and the fact is reported as missing.
WINDOW_TOLERANCE_DAYS = 7

SYSTEM_PROMPT = """You write short, neutral notes about a company for a personal stock watchlist.

Rules:
- Use only the facts supplied by the user. Every number you write must be copied exactly as it appears in the facts (same digits, same rounding). Do not compute new numbers, ratios or differences.
- If a fact is marked MISSING, say that it is unavailable rather than guessing or estimating it.
- Neutral, descriptive tone. No price targets, no buy/sell/hold or similar recommendation language, no predictions or forecasts about the price or results.
- "summary": 2-3 sentences.
- "watch": up to 2 short items (one line each) naming things the facts suggest are worth keeping an eye on, phrased neutrally.
- Do not mention how many days away anything is.
- Describe watch items as things the facts show; do not phrase them as questions about what the next report will show.

Reply with JSON only, no prose and no code fences, in exactly this shape:
{"summary": "...", "watch": ["...", "..."]}"""


class Secret:
    """Holds the API key so an accidental print/log/repr never shows it."""

    __slots__ = ("_value",)

    def __init__(self, value: str):
        self._value = value

    def reveal(self) -> str:
        return self._value

    def __repr__(self) -> str:
        return "Secret(<redacted>)"

    __str__ = __repr__


# ---------------------------------------------------------------- step 1: key

def load_api_key(path: Path) -> Secret:
    """Tiny .env parser. Error messages never include any value from the file.
    If the .env file doesn't exist (e.g. in GitHub Actions), the ANTHROPIC_API_KEY
    environment variable is used instead."""
    if not path.is_file():
        env_key = os.environ.get("ANTHROPIC_API_KEY", "").strip()
        if env_key and env_key != "your-key-here":
            return Secret(env_key)
        sys.exit(f"Stopping: {path.relative_to(REPO_ROOT)} not found and the "
                 "ANTHROPIC_API_KEY environment variable is not set. "
                 "Copy agent/.env.example to agent/.env and put your key in it, or set the variable.")
    key = None
    with path.open(encoding="utf-8") as fh:
        for raw in fh:
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            name, _, value = line.partition("=")
            name = name.strip()
            if name.startswith("export "):
                name = name[len("export "):].strip()
            if name != "ANTHROPIC_API_KEY":
                continue
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                value = value[1:-1]
            key = value
    if not key or key == "your-key-here":
        sys.exit("Stopping: ANTHROPIC_API_KEY is missing or still the placeholder in agent/.env.")
    return Secret(key)


# ------------------------------------------------------------ step 2-3: data

def load_companies(path: Path) -> list:
    with path.open(encoding="utf-8") as fh:
        data = json.load(fh)
    if not isinstance(data, list):
        raise ValueError("companies.json should be a list of companies")
    return data


class FetchError(Exception):
    pass


def fetch_history(ticker: str) -> list:
    """Returns [{date, close}] oldest first, or raises FetchError with a readable reason."""
    url = f"{WORKER_HISTORY_URL}?{urllib.parse.urlencode({'symbol': ticker})}"
    req = urllib.request.Request(url, headers={
        "Origin": WORKER_ORIGIN,
        "Accept": "application/json",
        "User-Agent": "market-analyst-agent/1",
    })
    try:
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_S) as res:
            body = json.load(res)
    except urllib.error.HTTPError as e:
        reason = ""
        try:
            reason = json.load(e).get("error", "")
        except Exception:
            pass
        raise FetchError(f"Worker returned HTTP {e.code}" + (f" ({reason})" if reason else ""))
    except urllib.error.URLError as e:
        raise FetchError(f"could not reach Worker ({e.reason})")
    except TimeoutError:
        raise FetchError("Worker request timed out")
    except json.JSONDecodeError:
        raise FetchError("Worker returned a response that is not JSON")

    points = []
    for p in body.get("points") or []:
        try:
            d = date.fromisoformat(str(p["date"])[:10])
            c = float(p["close"])
        except (KeyError, TypeError, ValueError):
            continue
        if c > 0:
            points.append((d, c))
    points.sort(key=lambda x: x[0])
    if len(points) < 2:
        raise FetchError("Worker returned fewer than 2 usable closes")
    return points


# ---------------------------------------------------------- step 4: compute

def months_before(d: date, months: int) -> date:
    """Same as the dashboard's JS `new Date(y, m - months, d)`: day overflow rolls forward."""
    y, m = divmod(d.year * 12 + (d.month - 1) - months, 12)
    first = date(y, m + 1, 1)
    return first + timedelta(days=d.day - 1)


def pct_str(new: float, old: float) -> str:
    pct = round((new - old) / old * 100, 1)
    if pct == 0:
        pct = 0.0  # avoid "-0.0%"
    return f"{'+' if pct > 0 else ''}{pct:.1f}%"


def window_change(points: list, months: int):
    """% change from the first close on/after the cutoff to the latest close,
    matching the dashboard's 6M range. None if history doesn't reach back far enough."""
    last_date = points[-1][0]
    cutoff = months_before(last_date, months)
    in_range = [p for p in points if p[0] >= cutoff]
    if len(in_range) < 2 or (in_range[0][0] - cutoff).days > WINDOW_TOLERANCE_DAYS:
        return None
    start, end = in_range[0], in_range[-1]
    return pct_str(end[1], start[1]), start[0].isoformat()


def revenue_facts(company: dict) -> dict:
    rev = company.get("revenue") or {}
    quarters = []
    for q in rev.get("quarters") or []:
        try:
            quarters.append((date.fromisoformat(q["periodEnd"]), q["label"], float(q["value"])))
        except (KeyError, TypeError, ValueError):
            continue
    quarters.sort(key=lambda x: x[0])
    if not quarters:
        return {}
    unit = rev.get("unit", "")
    if unit != "USD billions":
        # Only the unit we know how to format; anything else is reported as missing.
        return {}
    end, label, value = quarters[-1]
    out = {
        "latestQuarter": label,
        "latestQuarterRevenue": f"${value:.3f} bn",
    }
    # Same quarter a year earlier: period end ~365 days before (allow a few weeks of drift).
    prior = [q for q in quarters[:-1] if abs((end - q[0]).days - 365) <= 20]
    if prior and prior[-1][2] > 0:
        p_end, p_label, p_value = prior[-1]
        out["priorYearQuarter"] = p_label
        out["priorYearQuarterRevenue"] = f"${p_value:.3f} bn"
        out["revenueChangeYoY"] = pct_str(value, p_value)
    return out


# Order and human labels used in the prompt. Every value is a ready-to-quote string.
FACT_LABELS = [
    ("latestClose", "Latest close"),
    ("latestCloseDate", "Latest close date"),
    ("change6m", "6-month price change"),
    ("change6mFrom", "6-month window starts"),
    ("change1y", "1-year price change"),
    ("change1yFrom", "1-year window starts"),
    ("latestQuarter", "Latest reported quarter"),
    ("latestQuarterRevenue", "Latest quarter revenue"),
    ("priorYearQuarter", "Same quarter a year earlier"),
    ("priorYearQuarterRevenue", "Revenue in that quarter"),
    ("revenueChangeYoY", "Revenue change vs same quarter a year earlier"),
    ("nextEarnings", "Next earnings date"),
]


def compute_facts(company: dict, points: list, today: date) -> dict:
    last_date, last_close = points[-1]
    facts = {
        "latestClose": f"${last_close:,.2f}",
        "latestCloseDate": last_date.isoformat(),
    }
    for key, months in (("change6m", 6), ("change1y", 12)):
        res = window_change(points, months)
        if res:
            facts[key], facts[key + "From"] = res
    facts.update(revenue_facts(company))
    ne = company.get("nextEarnings")
    if ne:
        try:
            ne_date = date.fromisoformat(ne)
            if ne_date >= today:  # a past date is omitted
                facts["nextEarnings"] = ne_date.isoformat()
        except ValueError:
            pass
    return facts


# ------------------------------------------------------------ step 5: prompt

def build_prompt(company: dict, facts: dict) -> str:
    lines = [
        f"Company: {company.get('name', company['ticker'])} ({company['ticker']})",
        f"Chokepoint thesis: {company.get('thesis', 'MISSING')}",
        "",
        "Facts (computed from data; quote numbers exactly as written):",
    ]
    for key, label in FACT_LABELS:
        lines.append(f"- {label}: {facts.get(key, 'MISSING')}")
    return "\n".join(lines)


def fact_source_text(company: dict, facts: dict) -> str:
    """Everything the model was given; numbers it writes must come from here."""
    return SYSTEM_PROMPT + "\n" + build_prompt(company, facts)


# ------------------------------------------------------------ step 7: check

# Digits with optional thousands commas and decimals, then an optional "%" (a single
# space before it is allowed, never a newline). The number and the "%" are captured
# separately so nothing else (spaces, newlines, "$", trailing ".") ends up in the value.
NUM_RE = re.compile(r"(\d+(?:,\d{3})*(?:\.\d+)?)(?: ?(%))?")


def numbers_in(text: str) -> list:
    """[(Decimal value, is_percent, as_written)] in order of appearance.
    Decimal compares by value, so 217.20 == 217.2 and 01 == 1."""
    return [(Decimal(m.group(1).replace(",", "")), bool(m.group(2)), m.group(0))
            for m in NUM_RE.finditer(text)]


def allowed_numbers(source: str):
    """(all values in the facts, values written as percentages in the facts)."""
    nums = numbers_in(source)
    return {v for v, _, _ in nums}, {v for v, pct, _ in nums if pct}


# A number (digits or a spelled-out small number) next to "day(s)"/"week(s)",
# e.g. "3 days", "3-day", "three weeks". Such a phrase is only allowed if it appears,
# case- and spacing-insensitively, in the facts.
_NUMBER_WORDS = ("one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|"
                 "thirteen|fourteen|fifteen|twenty|thirty|a few|several|a couple of")
DURATION_RE = re.compile(
    rf"\b(?:\d+(?:[.,]\d+)*|{_NUMBER_WORDS})\s*-?\s*(?:days?|weeks?)\b", re.IGNORECASE)


def _squash(s: str) -> str:
    return re.sub(r"[\s-]+", " ", s.lower()).strip()


def unsupported_durations(text: str, source: str) -> list:
    src = _squash(source)
    bad = []
    for m in DURATION_RE.finditer(text):
        phrase = m.group(0)
        if _squash(phrase) not in src and phrase not in bad:
            bad.append(phrase)
    return bad


def check_numbers(note: dict, source: str):
    """Returns (unsupported, extracted, allowed_values, allowed_percents).
    A percentage must match a percentage fact ("26%" can't borrow the 26 in "FY26");
    a bare number may match any number in the facts, so "25.8 percent" matches "+25.8%"."""
    allowed, allowed_pct = allowed_numbers(source)
    text = " ".join([note["summary"], *note["watch"]])
    extracted = numbers_in(text)
    bad = []
    for value, pct, written in extracted:
        ok = value in allowed_pct if pct else value in allowed
        if not ok and written not in bad:
            bad.append(written)
    bad += [p for p in unsupported_durations(text, source) if p not in bad]
    return bad, extracted, allowed, allowed_pct


def unsupported_numbers(note: dict, source: str) -> list:
    return check_numbers(note, source)[0]


def fmt_values(values) -> str:
    return ", ".join(sorted({format(v.normalize(), "f") for v in values}, key=Decimal))


def parse_note(text: str) -> dict:
    t = text.strip()
    if t.startswith("```"):
        t = re.sub(r"^```[a-zA-Z]*\s*|\s*```$", "", t)
    data = json.loads(t)
    if not isinstance(data, dict) or not isinstance(data.get("summary"), str):
        raise ValueError('reply is not an object with a "summary" string')
    watch = data.get("watch", [])
    if not isinstance(watch, list) or not all(isinstance(w, str) for w in watch):
        raise ValueError('"watch" is not a list of strings')
    return {"summary": data["summary"].strip(), "watch": [w.strip() for w in watch[:2] if w.strip()]}


# --------------------------------------------------------------- step 6: API

def scrub(msg: str, key: Secret) -> str:
    return msg.replace(key.reveal(), "[redacted]")


def debug_dump(ticker: str, attempt: int, problem: str, text: str, key: Secret,
               check=None) -> None:
    """--debug output for a rejected attempt. The model's text is scrubbed of the key
    just in case; nothing else printed here comes from the .env file."""
    print(f"  --- debug {ticker} attempt {attempt}: {problem}")
    print("  raw model text:")
    for line in (scrub(text, key) or "<empty>").splitlines():
        print(f"    | {line}")
    if check:
        bad, extracted, allowed, allowed_pct = check
        shown = ", ".join(f"{w!r}{' (pct)' if p else ''}" for _, p, w in extracted) or "<none>"
        print(f"  extracted: {shown}")
        print(f"  allowed values: {fmt_values(allowed)}")
        print(f"  allowed percentages: {fmt_values(allowed_pct)}")
        print(f"  unsupported: {bad}")
    print("  ---")


def analyse_company(client, key: Secret, company: dict, facts: dict, usage: dict,
                    debug: bool = False):
    """Returns (note or None, status message)."""
    import anthropic

    prompt = build_prompt(company, facts)
    source = fact_source_text(company, facts)
    feedback = ""
    for attempt in range(1, MAX_ATTEMPTS + 1):
        content = prompt + (f"\n\n{feedback}" if feedback else "")
        try:
            resp = client.messages.create(
                model=MODEL,
                max_tokens=MAX_TOKENS,
                # Short, fully specified writing task: no thinking, so the small
                # max_tokens budget goes to the answer.
                thinking={"type": "between_tools"},
                system=SYSTEM_PROMPT,
                messages=[{"role": "user", "content": content}],
            )
        except anthropic.AuthenticationError:
            return None, "API rejected the key (authentication error)"
        except anthropic.RateLimitError:
            return None, "API rate limit reached"
        except anthropic.APIStatusError as e:
            return None, f"API error HTTP {e.status_code}: {scrub(str(getattr(e, 'message', '')), key)}"
        except anthropic.APIConnectionError:
            return None, "could not reach the API"

        usage["input"] += resp.usage.input_tokens
        usage["output"] += resp.usage.output_tokens

        if resp.stop_reason == "refusal":
            return None, "model declined the request (refusal)"
        text = "".join(b.text for b in resp.content if getattr(b, "type", "") == "text")
        check = None
        if resp.stop_reason == "max_tokens":
            problem, feedback = "reply was cut off at max_tokens", (
                "Your previous reply was too long and got cut off. Keep it shorter. JSON only.")
            kind = "error"
        else:
            try:
                note = parse_note(text)
            except (json.JSONDecodeError, ValueError) as e:
                problem, kind = f"reply was not valid JSON ({e})", "error"
                feedback = 'Your previous reply was not valid JSON. Reply with only {"summary": "...", "watch": [...]}.'
            else:
                check = check_numbers(note, source)
                bad = check[0]
                if not bad:
                    return note, f"ok (attempt {attempt})"
                problem, kind = f"unsupported numbers {bad}", "rejected"
                feedback = (f"Your previous reply contained numbers or phrases not in the facts: {', '.join(bad)}. "
                            "Use only numbers exactly as written in the facts, and do not say how many "
                            "days or weeks away anything is.")
        if debug:
            debug_dump(company["ticker"], attempt, problem, text, key, check)
        if attempt < MAX_ATTEMPTS:
            print(f"  {company['ticker']}: {problem}; retrying once")
    label = "REJECTED" if kind == "rejected" else "ERROR"
    return None, f"{label}: {problem} after {MAX_ATTEMPTS} attempts"


# ------------------------------------------------------------ step 8: save

def write_atomic(path: Path, data: dict) -> None:
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2, ensure_ascii=False)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


# -------------------------------------------------------------------- main

def gather(today: date):
    """Steps 2-4: returns [(company, facts)] for companies whose history loaded."""
    ready = []
    for company in load_companies(COMPANIES_PATH):
        ticker = company.get("ticker")
        if not ticker:
            print("Skipping an entry with no ticker")
            continue
        try:
            points = fetch_history(ticker)
        except FetchError as e:
            print(f"Skipping {ticker}: {e}")
            continue
        ready.append((company, compute_facts(company, points, today)))
    return ready


def dry_run(ready: list) -> None:
    for company, facts in ready:
        prompt = build_prompt(company, facts)
        est = (len(SYSTEM_PROMPT) + len(prompt)) // 4
        print("=" * 72)
        print(f"{company['ticker']}  facts:")
        print(json.dumps(facts, indent=2, ensure_ascii=False))
        print("-" * 72)
        print("SYSTEM PROMPT:")
        print(SYSTEM_PROMPT)
        print("-" * 72)
        print("USER PROMPT:")
        print(prompt)
        print("-" * 72)
        print(f"Rough input estimate: ~{est} tokens (chars / 4), up to {MAX_TOKENS} output tokens per call")
    print("=" * 72)
    print(f"Dry run: {len(ready)} company prompt(s) built. No API call made, no file written.")


def full_run(key: Secret, ready: list, debug: bool = False) -> int:
    try:
        import anthropic
    except ImportError:
        sys.exit("Stopping: the anthropic package is not installed. See agent/README.md.")
    client = anthropic.Anthropic(api_key=key.reveal())

    results, usage_by_ticker = {}, {}
    for company, facts in ready:
        ticker = company["ticker"]
        usage = {"input": 0, "output": 0}
        note, status = analyse_company(client, key, company, facts, usage, debug)
        usage_by_ticker[ticker] = usage
        print(f"{ticker}: {status}")
        if note:
            results[ticker] = {"summary": note["summary"], "watch": note["watch"], "facts": facts}

    if results:
        write_atomic(OUTPUT_PATH, {
            "generatedAt": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "model": MODEL,
            "companies": results,
        })
        print(f"Saved {len(results)} compan{'y' if len(results) == 1 else 'ies'} "
              f"to {OUTPUT_PATH.relative_to(REPO_ROOT)}")
    else:
        print("No company produced an accepted note; analysis.json was not changed.")

    print("\nToken usage (input / output):")
    tin = tout = 0
    for ticker, u in usage_by_ticker.items():
        print(f"  {ticker:<6} {u['input']:>6} / {u['output']:>6}")
        tin, tout = tin + u["input"], tout + u["output"]
    print(f"  {'TOTAL':<6} {tin:>6} / {tout:>6}")
    return 0 if len(results) == len(ready) else 1


def main() -> int:
    ap = argparse.ArgumentParser(description="Market Analyst agent")
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="compute facts and print prompts (default)")
    mode.add_argument("--run", action="store_true", help="call the model and save analysis.json")
    ap.add_argument("--debug", action="store_true",
                    help="with --run: for each rejected attempt, print the model's raw text, "
                         "the numbers extracted and the allowed set")
    args = ap.parse_args()
    if args.debug and not args.run:
        ap.error("--debug only applies to --run")

    key = load_api_key(ENV_PATH)
    ready = gather(date.today())
    if not ready:
        print("No companies could be prepared; nothing to do.")
        return 1
    if args.run:
        return full_run(key, ready, args.debug)
    dry_run(ready)
    return 0


if __name__ == "__main__":
    sys.exit(main())
