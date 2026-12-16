#!/usr/bin/env python3
"""
Avengers: Doomsday 4DX watcher
PVR Nexus Mall (Kukatpally, Hyderabad) - English 4DX - 21 to 24 Dec 2026

Checks PVR INOX, BookMyShow and District once per run and sends ONE Telegram message:
  nothing bookable -> "PVR: false, BookMyShow: false, District: false"
  something bookable -> a big alert with the shows and booking links

The script does nothing after 24 Dec 2026, 23:59 IST.

Secrets (GitHub Actions): TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID
Optional env: MODE = check | debug | test-telegram     (default: check)
              SEND_FALSE_UPDATES = true | false         (default: true)
"""

import colorsys
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple

# --------------------------------------------------------------------------
# CONFIG
# --------------------------------------------------------------------------
IST = timezone(timedelta(hours=5, minutes=30))
END_OF_WATCH = datetime(2026, 12, 24, 23, 59, 59, tzinfo=IST)
TARGET_DATES = [date(2026, 12, d) for d in (21, 22, 23, 24)]
# Only used in MODE=debug: dates that are already open, so the first run can prove the
# parsers work on live pages. They never trigger a "True".
PROBE_DATES = [date(2026, 12, 19), date(2026, 12, 20)]

MOVIE = "doomsday"
FORMAT = "4dx"
LANGUAGE = "english"

PVR_URL = "https://www.pvrcinemas.com/moviesessions/Hyderabad/AVENGERS-DOOMSDAY/35312"
BMS_URL = ("https://in.bookmyshow.com/cinemas/HYD/pvr-nexus-mall-kukatpally-hyderabad/"
           "buytickets/PVFS/{ymd}")
DISTRICT_URL = ("https://www.district.in/movies/"
                "pvr-nexus-mall-formerly-forum-sujana-kukatpally-hyderabad-CD1022267"
                "?fromdate={iso}")

STATE_FILE = Path("state.json")
DEBUG_DIR = Path("debug")
WEEKDAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]

TIME_RE = re.compile(r"^\d{1,2}:\d{2}\s*(?:AM|PM)$", re.I)
LANGS = {"english", "hindi", "telugu", "tamil", "kannada", "malayalam", "marathi",
         "bengali", "punjabi", "gujarati", "bhojpuri", "odia", "assamese", "urdu"}
BLOCK_WORDS = ("access denied", "captcha", "unusual traffic", "verify you are human",
               "request blocked", "you have been blocked", "are you a robot",
               "just a moment", "403 forbidden")


# --------------------------------------------------------------------------
# DATA TYPES
# --------------------------------------------------------------------------
@dataclass
class Tok:
    """One visible piece of text on a page, with the styling hints we need."""
    text: str
    rgb: Tuple[int, int, int] = (0, 0, 0)
    opacity: float = 1.0
    flags: str = ""          # e.g. "soldout", "aria-disabled" found on the tile


@dataclass
class Show:
    time: str
    label: str = ""
    bookable: bool = True
    source: str = ""
    day: Optional[date] = None


@dataclass
class SourceResult:
    name: str
    ok: bool = True                                   # False = blocked / crashed
    shows: List[Show] = field(default_factory=list)   # matching shows on TARGET dates
    notes: List[str] = field(default_factory=list)
    # date -> None (date not open) or (matching shows listed, of which bookable)
    info: Dict[date, Optional[Tuple[int, int]]] = field(default_factory=dict)

    @property
    def bookable(self) -> List[Show]:
        return [s for s in self.shows if s.bookable]

    @property
    def listed_only(self) -> List[Show]:
        return [s for s in self.shows if not s.bookable]

    @property
    def found(self) -> bool:
        return bool(self.bookable)

    @property
    def dates_open(self) -> List[date]:
        return [d for d in TARGET_DATES if self.info.get(d) is not None]

    def word(self) -> str:
        if self.found:
            return "True"
        return "false" if self.ok else "ERROR"


# --------------------------------------------------------------------------
# HELPERS
# --------------------------------------------------------------------------
def norm_time(text: str) -> str:
    t = re.sub(r"\s+", " ", text.strip().upper())
    t = re.sub(r"(\d)(AM|PM)$", r"\1 \2", t)
    try:
        return datetime.strptime(t, "%I:%M %p").strftime("%I:%M %p")
    except ValueError:
        return t


def parse_rgb(css: str) -> Tuple[int, int, int]:
    nums = re.findall(r"[\d.]+", css or "")
    if len(nums) >= 3:
        return tuple(int(float(x)) for x in nums[:3])  # type: ignore
    return (0, 0, 0)


def _hsl(rgb):
    r, g, b = (v / 255.0 for v in rgb)
    h, l, s = colorsys.rgb_to_hls(r, g, b)
    return h * 360.0, s, l


def looks_grey(rgb, min_l):
    _, s, l = _hsl(rgb)
    return s < 0.15 and l >= min_l


def looks_red(rgb):
    h, s, _ = _hsl(rgb)
    return s >= 0.35 and (h <= 18 or h >= 342)


def is_bookable(source: str, tok: Tok) -> bool:
    """Greyed-out / sold-out tiles do not count as available.

    PVR   : green = available, amber = filling fast, RED = sold out, grey = lapsed
    BMS   : green = available, orange = fast filling, grey = unavailable
    District: black = available, yellow = filling fast, red = almost full (still
              bookable), grey = unavailable
    """
    if tok.flags or tok.opacity < 0.75:
        return False
    if source == "PVR":
        return not (looks_red(tok.rgb) or looks_grey(tok.rgb, 0.30))
    if source == "District":
        return not looks_grey(tok.rgb, 0.45)
    return not looks_grey(tok.rgb, 0.30)


def strip_has(tokens: List[Tok], d: date) -> bool:
    """Is this date present in the page's date strip (e.g. 'MON 21 DEC' / '21 Mon')?"""
    day = str(d.day)
    wd = WEEKDAYS[d.weekday()]
    combo = re.compile(r"^(?:%s[a-z]*\s+%s|%s\s+%s[a-z]*)(?:\s+dec[a-z]*)?$" % (wd, day, day, wd),
                       re.I)
    for i, t in enumerate(tokens):
        txt = t.text.strip()
        if combo.match(txt):
            return True
        if txt != day:
            continue
        for j in (i - 1, i + 1):
            if 0 <= j < len(tokens):
                n = tokens[j].text.strip().lower()
                if n.startswith(wd) and len(n) <= 9:
                    return True
    return False


# --------------------------------------------------------------------------
# PARSERS  (pure functions: tokens in -> shows out; these are unit-tested)
# --------------------------------------------------------------------------
RATING_IN_PARENS = re.compile(r"\((?:U|A|S|UA\d*\+?|A\d*\+?|PG\d*\+?)\)\s*$", re.I)


def parse_bms(tokens: List[Tok]) -> List[Show]:
    """BookMyShow cinema page: one row per movie+language+format.
    Row header looks like 'English, MS INFVSN 4DX 3D', followed by time tiles."""
    rows, cur, prev = [], None, ""
    for tok in tokens:
        t = tok.text.strip()
        if RATING_IN_PARENS.search(t):
            title = (prev + " " + t) if t.startswith("(") else t
            cur = {"title": title, "header": [], "times": []}
            rows.append(cur)
        elif cur is not None:
            if TIME_RE.match(t):
                cur["times"].append(tok)
            elif not cur["times"]:
                cur["header"].append(t)
        prev = t
    shows = []
    for row in rows:
        if MOVIE not in row["title"].lower():
            continue
        head = " ".join(row["header"]).lower()
        if LANGUAGE not in head or FORMAT not in head:
            continue
        label = " ".join(row["header"]).strip()
        for tk in row["times"]:
            shows.append(Show(norm_time(tk.text), label, is_bookable("BookMyShow", tk)))
    return shows


RATING_ONLY = re.compile(r"^(?:U|A|S|UA\d{0,2}\+?)(?:\s*\|.*)?$")


def parse_district(tokens: List[Tok]) -> List[Show]:
    """District cinema page: a card per movie, language heading, then tiles
    (time, seat label such as '4DX'/'RECLINERS', caption such as '3D')."""
    starts = [i - 1 for i, t in enumerate(tokens)
              if i > 0 and RATING_ONLY.match(t.text.strip())]
    shows = []
    for k, s in enumerate(starts):
        e = starts[k + 1] if k + 1 < len(starts) else len(tokens)
        if MOVIE not in tokens[s].text.lower():
            continue
        lang = None
        for j in range(s, e):
            txt = tokens[j].text.strip()
            if txt.lower() in LANGS:
                lang = txt.lower()
            elif TIME_RE.match(txt):
                following = []
                m = j + 1
                while m < e and not TIME_RE.match(tokens[m].text.strip()) and len(following) < 4:
                    following.append(tokens[m].text.strip())
                    m += 1
                if lang == LANGUAGE and any(FORMAT in f.lower() for f in following):
                    label = " ".join(following)
                    shows.append(Show(norm_time(txt), label, is_bookable("District", tokens[j])))
    return shows


def _is_section_heading(t: str) -> bool:
    u = t.strip()
    if not re.fullmatch(r"[A-Z0-9][A-Z0-9 ]{1,15}", u):
        return False
    return u not in ("3D", "2D") and u.lower() not in LANGS


def parse_pvr(tokens: List[Tok]) -> Optional[List[Show]]:
    """PVR INOX movie page for one date. Returns None if Nexus Kukatpally is not listed,
    [] if listed but without 4DX English shows."""
    k = next((i for i, t in enumerate(tokens)
              if "nexus" in t.text.lower() and "kukatpally" in t.text.lower()), None)
    if k is None:
        return None
    end = len(tokens)
    for i in range(k + 1, len(tokens)):
        tl = tokens[i].text.strip().lower()
        other_cinema = re.match(r"^(pvr|inox)\b", tl) and not ("nexus" in tl and "kukatpally" in tl)
        if other_cinema or "unable to spot" in tl:
            end = i
            break
    seg = tokens[k + 1:end]
    h = next((i for i, t in enumerate(seg) if t.text.strip().upper() == "4DX"), None)
    if h is None:
        return []
    shows = []
    for i in range(h + 1, len(seg)):
        t = seg[i].text.strip()
        if t.upper() != "4DX" and _is_section_heading(t):
            break                       # next format section (IMAX, PXL ...) starts
        if TIME_RE.match(t):
            lang_tok = seg[i - 1].text.strip().upper() if i - 1 > h else ""
            if not lang_tok.startswith("ENGLISH"):
                continue
            label = ""
            if i + 1 < len(seg) and not TIME_RE.match(seg[i + 1].text.strip()):
                label = seg[i + 1].text.strip()
            shows.append(Show(norm_time(t), label, is_bookable("PVR", seg[i])))
    return shows


# --------------------------------------------------------------------------
# BROWSER LAYER  (Playwright; imported lazily so the parsers can be tested alone)
# --------------------------------------------------------------------------
JS_EXTRACT = r"""
() => {
  const out = [];
  const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
  let n;
  while ((n = walker.nextNode())) {
    const text = (n.nodeValue || '').replace(/\s+/g, ' ').trim();
    if (!text) continue;
    const el = n.parentElement;
    if (!el) continue;
    const tag = el.tagName;
    if (tag === 'SCRIPT' || tag === 'STYLE' || tag === 'NOSCRIPT' || tag === 'TITLE') continue;
    if (!el.getClientRects().length) continue;
    const cs = getComputedStyle(el);
    if (cs.visibility === 'hidden') continue;
    let op = 1, flags = '', node = el, depth = 0;
    while (node && depth < 4) {
      const s = getComputedStyle(node);
      op *= parseFloat(s.opacity || '1');
      flags += ' ' + (node.getAttribute ? (node.getAttribute('class') || '') : '');
      if (node.getAttribute && node.getAttribute('aria-disabled') === 'true') flags += ' aria-disabled';
      if (node.hasAttribute && node.hasAttribute('disabled')) flags += ' disabled';
      if (s.pointerEvents === 'none') flags += ' pointer-none';
      node = node.parentElement; depth++;
    }
    out.push({t: text, c: cs.color, o: op, f: flags.toLowerCase()});
  }
  return out;
}
"""

JS_CLICK_DATE = r"""
(arg) => {
  const re = new RegExp('^\\s*(?:[A-Za-z]{3,9}\\s+)?' + arg.day + '\\s+' + arg.wd + '[a-z]*\\s*$', 'i');
  const els = Array.from(document.querySelectorAll('div,span,li,button,a,p'))
    .filter(e => e.innerText && re.test(e.innerText.trim()));
  if (!els.length) return false;
  els.sort((a, b) => a.innerText.length - b.innerText.length);
  els[0].click();
  return true;
}
"""

SOLD_CLASS = re.compile(r"(?:^|[-_])(?:soldout|sold-out|sold_out|housefull|lapsed|unavailable)(?:$|[-_])")


def class_flags(raw: str) -> str:
    out = []
    for c in (raw or "").split():
        if ":" in c:                      # tailwind variants like disabled:opacity-50
            continue
        if c in ("aria-disabled", "disabled", "pointer-none") or SOLD_CLASS.search(c):
            out.append(c)
    return " ".join(out)


def extract_tokens(page) -> List[Tok]:
    raw = page.evaluate(JS_EXTRACT)
    return [Tok(r["t"], parse_rgb(r["c"]), float(r["o"]), class_flags(r["f"])) for r in raw]


def save_debug(page, toks: List[Tok], tag: str) -> None:
    try:
        DEBUG_DIR.mkdir(exist_ok=True)
        lines = ["%s\t%s\t%.2f\t%s" % (t.text, t.rgb, t.opacity, t.flags) for t in toks]
        (DEBUG_DIR / (tag + ".txt")).write_text("\n".join(lines), encoding="utf-8")
        page.screenshot(path=str(DEBUG_DIR / (tag + ".png")), full_page=True, timeout=15000)
    except Exception:
        pass


def detect_block(status: int, toks: List[Tok]) -> str:
    if status in (401, 403, 429, 503):
        return "HTTP %s (site refused the request)" % status
    blob = " ".join(t.text.lower() for t in toks[:60])
    for w in BLOCK_WORDS:
        if w in blob:
            return "blocked page (%s)" % w
    if len(toks) < 15:
        return "page came back almost empty"
    return ""


def load_page(page, url: str, tag: str):
    """Returns (tokens, problem). problem == '' means the page loaded and looks real."""
    try:
        resp = page.goto(url, wait_until="domcontentloaded", timeout=45000)
        status = resp.status if resp else 0
        try:
            page.wait_for_load_state("networkidle", timeout=20000)
        except Exception:
            pass
        page.wait_for_timeout(3000)
        toks = extract_tokens(page)
    except Exception as e:
        return [], "load failed (%s)" % type(e).__name__
    save_debug(page, toks, tag)
    return toks, detect_block(status, toks)


def new_context(browser):
    ua = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
          "(KHTML, like Gecko) Chrome/%s Safari/537.36" % browser.version)
    ctx = browser.new_context(
        user_agent=ua, locale="en-IN", timezone_id="Asia/Kolkata",
        viewport={"width": 1366, "height": 900},
        geolocation={"latitude": 17.4849, "longitude": 78.4138}, permissions=["geolocation"])
    ctx.add_init_script("Object.defineProperty(navigator, 'webdriver', {get: () => undefined});")
    ctx.set_default_timeout(30000)
    return ctx


def record(r: SourceResult, d: date, shows: List[Show]) -> None:
    for s in shows:
        s.source, s.day = r.name, d
    r.info[d] = (len(shows), sum(1 for s in shows if s.bookable))
    if d in TARGET_DATES:
        r.shows.extend(shows)


def fetch_bms(browser, dates: List[date]) -> SourceResult:
    r = SourceResult("BookMyShow")
    ctx = new_context(browser)
    try:
        page = ctx.new_page()
        for d in dates:
            ymd = d.strftime("%Y%m%d")
            toks, problem = load_page(page, BMS_URL.format(ymd=ymd), "bms_" + d.strftime("%m%d"))
            if problem:
                r.ok = False
                r.notes.append("%s: %s" % (d.strftime("%d %b"), problem))
                if not problem.startswith("load failed"):
                    break                # blocked -> stop hitting the site
                continue
            if ymd not in page.url or not strip_has(toks, d):
                r.info[d] = None
                r.notes.append("%s: not open yet" % d.strftime("%d %b"))
                continue
            record(r, d, parse_bms(toks))
    except Exception as e:
        r.ok = False
        r.notes.append("error: %s" % type(e).__name__)
    finally:
        ctx.close()
    return r


def fetch_district(browser, dates: List[date]) -> SourceResult:
    r = SourceResult("District")
    ctx = new_context(browser)
    try:
        page = ctx.new_page()
        for d in dates:
            toks, problem = load_page(page, DISTRICT_URL.format(iso=d.isoformat()),
                                      "district_" + d.strftime("%m%d"))
            if problem:
                r.ok = False
                r.notes.append("%s: %s" % (d.strftime("%d %b"), problem))
                if not problem.startswith("load failed"):
                    break
                continue
            if not strip_has(toks, d):
                r.info[d] = None
                r.notes.append("%s: not open yet" % d.strftime("%d %b"))
                continue
            record(r, d, parse_district(toks))
    except Exception as e:
        r.ok = False
        r.notes.append("error: %s" % type(e).__name__)
    finally:
        ctx.close()
    return r


def fetch_pvr(browser, dates: List[date]) -> SourceResult:
    r = SourceResult("PVR")
    ctx = new_context(browser)
    try:
        page = ctx.new_page()
        cur, problem = load_page(page, PVR_URL, "pvr_landing")
        if problem:
            r.ok = False
            r.notes.append(problem)
            return r
        for d in dates:
            if not strip_has(cur, d):
                r.info[d] = None
                r.notes.append("%s: not open yet" % d.strftime("%d %b"))
                continue
            clicked = page.evaluate(JS_CLICK_DATE, {"day": str(d.day), "wd": WEEKDAYS[d.weekday()]})
            if not clicked:
                r.ok = False
                r.notes.append("%s: could not click the date tab" % d.strftime("%d %b"))
                continue
            try:
                page.wait_for_load_state("networkidle", timeout=10000)
            except Exception:
                pass
            page.wait_for_timeout(3500)
            cur = extract_tokens(page)
            save_debug(page, cur, "pvr_" + d.strftime("%m%d"))
            parsed = parse_pvr(cur)
            if parsed is None:
                r.info[d] = (0, 0)
                r.notes.append("%s: Nexus Kukatpally has no shows listed" % d.strftime("%d %b"))
                continue
            record(r, d, parsed)
    except Exception as e:
        r.ok = False
        r.notes.append("error: %s" % type(e).__name__)
    finally:
        ctx.close()
    return r


def run_checks(debug: bool) -> List[SourceResult]:
    from playwright.sync_api import sync_playwright
    dates = (PROBE_DATES if debug else []) + TARGET_DATES
    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=True, args=["--disable-blink-features=AutomationControlled"])
        try:
            return [fetch_pvr(browser, dates), fetch_bms(browser, dates),
                    fetch_district(browser, dates)]
        finally:
            browser.close()


# --------------------------------------------------------------------------
# MESSAGES
# --------------------------------------------------------------------------
def status_line(results: List[SourceResult]) -> str:
    return ", ".join("%s: %s" % (r.name, r.word()) for r in results)


def _fmt_dates(ds) -> str:
    return ", ".join(d.strftime("%d %b") for d in ds)


def build_quiet_message(results: List[SourceResult], now: datetime) -> str:
    lines = [status_line(results)]
    for r in results:
        if not r.ok:
            why = "; ".join(r.notes[:2]) or "unknown error"
            lines.append("WARNING: %s could not be checked (%s). Its result is unknown." % (r.name, why))
        if r.listed_only:
            ds = sorted({s.day for s in r.listed_only})
            lines.append("Note: %s lists %d matching 4DX show(s) (%s) but they look sold out/greyed."
                         % (r.name, len(r.listed_only), _fmt_dates(ds)))
        elif r.dates_open and not r.found and r.ok:
            lines.append("Note: %s has opened %s but no 4DX English show is listed there yet."
                         % (r.name, _fmt_dates(r.dates_open)))
    lines.append("Checked %s IST | 4DX English | 21-24 Dec" % now.strftime("%d %b, %I:%M %p"))
    return "\n".join(lines)


def build_found_message(results: List[SourceResult], new_keys: set, now: datetime) -> str:
    agg: Dict[Tuple[date, str], dict] = {}
    for r in results:
        for s in r.bookable:
            e = agg.setdefault((s.day, s.time), {"src": [], "new": False})
            if r.name not in e["src"]:
                e["src"].append(r.name)
            if "%s|%s|%s" % (r.name, s.day.isoformat(), s.time) in new_keys:
                e["new"] = True
    first = min(d for d, _ in agg)
    any_new = any(e["new"] for e in agg.values())

    out = []
    out.append("!!! AVENGERS: DOOMSDAY - 4DX ENGLISH TICKETS ARE OPEN !!!")
    if any_new:
        out.append(">>> NEW SLOTS JUST APPEARED <<<")
    out.append("")
    out.append(status_line(results))
    out.append("")
    out.append(
        "Ayush, this is the alert you have been waiting for. 4DX shows of Avengers: Doomsday "
        "in English at PVR Nexus Mall, Kukatpally, Hyderabad are showing as bookable for your "
        "dates (21 to 24 December) on the app(s) marked True above. 4DX is a limited-capacity "
        "format and its seats tend to disappear quickly once bookings open, so do not wait for "
        "the next hourly check and do not swipe this message away. Open the PVR, BookMyShow or "
        "District app on your phone right now (you are already signed in), choose PVR Nexus "
        "Mall Kukatpally, pick the 4DX English show you want and complete the payment "
        "immediately. If one app is slow or says sold out, try another one: all three sell "
        "seats for the same show.")
    out.append("")
    out.append("SHOWS AVAILABLE RIGHT NOW")
    by_date: Dict[date, list] = {}
    for (d, t), e in agg.items():
        by_date.setdefault(d, []).append((t, e))
    for d in sorted(by_date):
        out.append(d.strftime("%a %d %b %Y"))
        for t, e in sorted(by_date[d], key=lambda x: datetime.strptime(x[0], "%I:%M %p")
                           if re.match(r"^\d\d:\d\d [AP]M$", x[0]) else datetime.min):
            out.append("  - %s  (%s)%s" % (t, ", ".join(e["src"]), "  [NEW]" if e["new"] else ""))
    out.append("")
    out.append("BOOK HERE")
    out.append("PVR: " + PVR_URL)
    out.append("BookMyShow: " + BMS_URL.format(ymd=first.strftime("%Y%m%d")))
    out.append("District: " + DISTRICT_URL.format(iso=first.isoformat()))
    for r in results:
        if not r.ok:
            out.append("")
            out.append("WARNING: %s could not be checked this time (%s)."
                       % (r.name, "; ".join(r.notes[:2]) or "unknown error"))
    out.append("")
    out.append("Checked %s IST. This message repeats every hour while shows stay available. "
               "To stop it: GitHub > Actions > this workflow > ... > Disable workflow."
               % now.strftime("%d %b, %I:%M %p"))
    return "\n".join(out)


def build_debug_message(results: List[SourceResult], now: datetime) -> str:
    lines = ["DEBUG RUN %s IST" % now.strftime("%d %b, %I:%M %p")]
    for r in results:
        lines.append("")
        lines.append("%s: %s" % (r.name, "reachable" if r.ok else "PROBLEM"))
        for d in sorted(r.info):
            v = r.info[d]
            tag = "(probe)" if d in PROBE_DATES else "(target)"
            if v is None:
                lines.append("  %s %s: not open" % (d.strftime("%d %b"), tag))
            else:
                lines.append("  %s %s: open, 4DX English shows listed %d, bookable %d"
                             % (d.strftime("%d %b"), tag, v[0], v[1]))
        for n in r.notes:
            if "not open" not in n:
                lines.append("  - " + n)
    lines.append("")
    lines.append("Screenshots and text dumps: Actions run > Artifacts.")
    return "\n".join(lines)


# --------------------------------------------------------------------------
# TELEGRAM + STATE
# --------------------------------------------------------------------------
def tg_send(text: str) -> bool:
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat:
        print("Telegram secrets are missing (TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID).")
        return False
    data = urllib.parse.urlencode({
        "chat_id": chat, "text": text[:4000], "disable_web_page_preview": "true"}).encode()
    req = urllib.request.Request("https://api.telegram.org/bot%s/sendMessage" % token, data=data)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.status == 200
    except urllib.error.HTTPError as e:
        print("Telegram rejected the message: HTTP", e.code)
    except Exception as e:
        print("Telegram send failed:", type(e).__name__)
    return False


def load_state() -> dict:
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {"seen": []}


# --------------------------------------------------------------------------
# MAIN
# --------------------------------------------------------------------------
def main() -> int:
    mode = (os.environ.get("MODE") or "check").strip().lower()

    if mode == "test-telegram":
        ok = tg_send("Test OK: your Doomsday 4DX watcher can reach this chat.")
        print("Test message sent." if ok else "Test message FAILED.")
        return 0 if ok else 1

    now = datetime.now(IST)
    if now > END_OF_WATCH:
        print("Past 24 Dec 2026 23:59 IST - nothing to check any more.")
        return 0

    debug = mode == "debug"
    try:
        results = run_checks(debug)
    except Exception as e:
        tg_send("WARNING: the Doomsday watcher crashed (%s). Check the GitHub Actions log." % type(e).__name__)
        raise

    state = load_state()
    seen = set(state.get("seen", []))
    current = {"%s|%s|%s" % (s.source, s.day.isoformat(), s.time)
               for r in results for s in r.bookable}
    new_keys = current - seen
    errored = {r.name for r in results if not r.ok}
    keep = {k for k in seen if k.split("|")[0] in errored}
    new_seen = sorted(current | keep)

    any_found = any(r.found for r in results)
    sent_ok = True
    if debug:
        sent_ok &= tg_send(build_debug_message(results, now))
    if any_found:
        sent_ok &= tg_send(build_found_message(results, new_keys, now))
    else:
        send_false = (os.environ.get("SEND_FALSE_UPDATES", "true").strip().lower() != "false")
        if send_false or errored or debug:
            sent_ok &= tg_send(build_quiet_message(results, now))

    print(status_line(results))
    if new_seen != sorted(seen):
        state["seen"] = new_seen
        state["updated"] = now.isoformat(timespec="minutes")
        STATE_FILE.write_text(json.dumps(state, indent=1), encoding="utf-8")
    return 0 if sent_ok else 1


if __name__ == "__main__":
    sys.exit(main())
