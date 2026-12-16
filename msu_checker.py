#!/usr/bin/env python3
"""
MSU (Manonmaniam Sundaranar University, Tirunelveli) - BA English exam update checker.

What it does, each time it runs:
  1. Opens the university exam-schedule page.
  2. Finds timetable PDF links that look like B.A. / UG / English.
  3. Downloads each PDF, reads the text, and pulls out the "English" lines with dates.
  4. Compares with the last run and flags anything NEW or CHANGED.
  5. Writes report.html (open it in a browser), prints a summary,
     and optionally sends a Telegram message when something is new.

Run once:        python msu_checker.py
Run 3x daily:    python msu_checker.py --daemon      (keep the window open)
Open the report: python msu_checker.py --open
"""
import argparse
import hashlib
import html as htmllib
import io
import json
import os
import re
import sys
import time
import webbrowser
from datetime import datetime
from pathlib import Path
from urllib.parse import quote, urljoin

import requests
from bs4 import BeautifulSoup
from pypdf import PdfReader

# ----------------------------- SETTINGS ------------------------------------
PAGES = [
    "https://www.msuniv.ac.in/msuniv_exam_schedule.php",
    "https://msu.ecampuszone.com/dde/centre/exam/exam_time_table.php",
    "https://examsmsuniv.com/",
    "https://www.msuonline.in/Circulars-and-Announcements.php",
]
RUN_TIMES = ["08:00", "14:00", "20:00"]       # the 3 daily checks (24-hour clock)
MAX_DOCS = 30                                  # safety limit of PDFs per run
# A link is checked if its text/address matches one of these:
LINK_PATTERNS = [r"(^|[^a-z])b\.?a([^a-z]|$)", r"english", r"(^|[^a-z])ug([^a-z]|$)", r"bba", r"odl", r"time ?table"]
SKIP_PATTERN = r"ph\.?d"                       # ignore Ph.D timetables
# Optional Telegram alerts: set these environment variables (see README)
TELEGRAM_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT = os.environ.get("TELEGRAM_CHAT_ID", "")
# ---------------------------------------------------------------------------

HERE = Path(__file__).parent
STATE_FILE = HERE / "state.json"
HISTORY_FILE = HERE / "history.json"
REPORT_FILE = HERE / "report.html"
DATE_RE = re.compile(r"\b\d{1,2}[./-]\d{1,2}[./-]\d{2,4}\b")

SESSION = requests.Session()
SESSION.headers["User-Agent"] = "Mozilla/5.0 (personal exam-date checker)"


def load(path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def save(path, data):
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")


def fetch(url):
    err = None
    for attempt in range(3):
        try:
            r = SESSION.get(url, timeout=30)
            r.raise_for_status()
            return r.content
        except requests.RequestException as e:
            err = e
            time.sleep(3 * (attempt + 1))
    raise err


def find_links(page_html, page_url):
    soup = BeautifulSoup(page_html, "html.parser")
    found = []
    for a in soup.find_all("a", href=True):
        href = a["href"].strip().replace("\\", "/")
        if ".pdf" not in href.lower():
            continue
        url = quote(urljoin(page_url, href), safe=":/%?=&#")
        text = " ".join(a.get_text(" ", strip=True).split())
        label = (text + " " + href).lower()
        if re.search(SKIP_PATTERN, label):
            continue
        if any(re.search(p, label) for p in LINK_PATTERNS):
            found.append((text or href.rsplit("/", 1)[-1], url))
    return found


def pdf_text(data):
    reader = PdfReader(io.BytesIO(data))
    return "\n".join((p.extract_text() or "") for p in reader.pages)


def english_hits(text):
    lines = [l.strip() for l in text.splitlines() if l.strip()]
    hits, last = [], -10
    for i, line in enumerate(lines):
        if "english" in line.lower() and i - last > 3:
            snippet = " | ".join(lines[max(0, i - 2): i + 3])
            hits.append({"snippet": snippet[:300], "dates": sorted(set(DATE_RE.findall(snippet)))})
            last = i
    return hits


def title_of(text, fallback):
    lines = [l.strip() for l in text.splitlines() if l.strip()]
    return " ".join(lines[:2])[:120] if lines else fallback


def run_check():
    stamp = datetime.now().strftime("%d-%b-%Y %H:%M")
    state = load(STATE_FILE, {})
    docs, errors, seen = [], [], set()

    for page in PAGES:
        try:
            page_html = fetch(page).decode("utf-8", "ignore")
        except Exception as e:
            errors.append(f"Could not open {page}: {e}")
            continue
        # English lines written directly on the page itself
        page_text = BeautifulSoup(page_html, "html.parser").get_text("\n")
        hits = english_hits(page_text)
        if hits:
            docs.append({"name": "Exam schedule page", "url": page, "title": "Text on the page",
                         "status": "known", "hits": hits})
        for name, url in find_links(page_html, page):
            if url in seen:
                continue
            seen.add(url)
            if len(seen) > MAX_DOCS:
                break
            try:
                data = fetch(url)
                text = pdf_text(data)
            except Exception as e:
                errors.append(f"Could not read {name}: {e}")
                continue
            digest = hashlib.sha256(data).hexdigest()
            old = state.get(url)
            status = "NEW" if old is None else ("CHANGED" if old["hash"] != digest else "known")
            title = title_of(text, name)
            state[url] = {"hash": digest, "title": title,
                          "first_seen": old["first_seen"] if old else stamp}
            hits = english_hits(text)
            if hits:
                docs.append({"name": name, "url": url, "title": title, "status": status, "hits": hits})

    save(STATE_FILE, state)
    flagged = [d for d in docs if d["status"] in ("NEW", "CHANGED")]
    summary = (f"{len(docs)} document(s) mention English; "
               f"{len(flagged)} new/changed since last check." if docs else
               "No BA/English timetable found yet." )

    history = load(HISTORY_FILE, [])
    history.append({"time": stamp, "summary": summary, "errors": len(errors)})
    save(HISTORY_FILE, history[-30:])
    write_report(stamp, summary, docs, errors, history[-30:])

    print(f"\n[{stamp}] {summary}")
    for d in docs:
        print(f"  - [{d['status']}] {d['title']}")
        for h in d["hits"][:3]:
            print(f"      dates: {', '.join(h['dates']) or '-'}")
    for e in errors:
        print("  ! " + e)
    print(f"  Report: {REPORT_FILE}")

    if flagged:
        notify("MSU exam update: " + "; ".join(d["title"] for d in flagged[:3]))
        lines = [f"{d['status']}: {d['title']}\n{d['url']}\n" +
                 "\n".join(f"  dates: {', '.join(h['dates']) or '-'} | {h['snippet']}" for h in d["hits"][:3])
                 for d in flagged]
        (HERE / "alert.txt").write_text(f"Checked {stamp}\n\n" + "\n\n".join(lines), encoding="utf-8")
    return flagged


def notify(message):
    if not (TELEGRAM_TOKEN and TELEGRAM_CHAT):
        return
    try:
        requests.post(f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage",
                      data={"chat_id": TELEGRAM_CHAT, "text": message}, timeout=20)
    except requests.RequestException as e:
        print("  ! Telegram failed:", e)


def write_report(stamp, summary, docs, errors, history):
    esc = htmllib.escape
    cards = ""
    for d in docs:
        rows = "".join(
            f"<li><b>{esc(', '.join(h['dates']) or 'no date found')}</b><br><small>{esc(h['snippet'])}</small></li>"
            for h in d["hits"])
        badge = {"NEW": "#16a34a", "CHANGED": "#d97706"}.get(d["status"], "#6b7280")
        cards += (f"<div class='c'><span class='b' style='background:{badge}'>{d['status']}</span> "
                  f"<a href='{esc(d['url'])}'>{esc(d['title'])}</a><ul>{rows}</ul></div>")
    if not cards:
        cards = "<p>No BA English timetable published yet. Will check again at the next scheduled time.</p>"
    errs = "".join(f"<li>{esc(e)}</li>" for e in errors)
    hist = "".join(f"<li>{esc(h['time'])} - {esc(h['summary'])}</li>" for h in reversed(history))
    REPORT_FILE.write_text(f"""<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>MSU BA English exam checker</title>
<style>body{{font-family:system-ui,sans-serif;max-width:720px;margin:auto;padding:16px;line-height:1.4}}
.c{{border:1px solid #8884;border-radius:10px;padding:12px;margin:12px 0}}
.b{{color:#fff;border-radius:6px;padding:2px 8px;font-size:12px}}
small{{opacity:.75}}</style></head><body>
<h2>MSU Tirunelveli - BA English exam updates</h2>
<p><b>Last checked:</b> {esc(stamp)}<br><b>Result:</b> {esc(summary)}</p>
{cards}
{'<h3>Problems</h3><ul>' + errs + '</ul>' if errs else ''}
<h3>Check history</h3><ul>{hist}</ul></body></html>""", encoding="utf-8")


def daemon():
    print(f"Running. Checks at {', '.join(RUN_TIMES)}. Press Ctrl+C to stop.")
    run_check()
    done = set()
    while True:
        now = datetime.now()
        key = (now.date(), now.strftime("%H:%M"))
        if now.strftime("%H:%M") in RUN_TIMES and key not in done:
            done.add(key)
            run_check()
        time.sleep(20)


if __name__ == "__main__":
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    ap = argparse.ArgumentParser()
    ap.add_argument("--daemon", action="store_true", help="keep running, check 3 times a day")
    ap.add_argument("--open", action="store_true", help="open report.html in the browser")
    args = ap.parse_args()
    if args.daemon:
        daemon()
    else:
        run_check()
        if args.open:
            webbrowser.open(REPORT_FILE.as_uri())
