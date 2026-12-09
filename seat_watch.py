#!/usr/bin/env python3
"""
UMD Testudo seat watcher.

Checks the Schedule of Classes for one course section and sends you a text
(or push notification) when an open seat appears.

Standard library only: no pip install needed.

Config comes from environment variables (see README.md):
  COURSE        default PHYS131
  SECTION       default 0104,0105  (comma list)
  TERM_CODE     default 202701  (Spring 2027; format YYYYMM, 01=Spring, 08=Fall)
  NOTIFY        comma list of: ntfy, email, twilio      (default: ntfy)
  ALERT_ON_WAITLIST_DROP  "1" to also alert when the waitlist shrinks (loop mode only)

  ntfy:   NTFY_TOPIC
  email:  SMTP_USER, SMTP_PASS (Gmail app password), SMS_TO (e.g. 3015551234@vtext.com)
          optional SMTP_HOST (smtp.gmail.com), SMTP_PORT (465)
  twilio: TWILIO_SID, TWILIO_TOKEN, TWILIO_FROM, TWILIO_TO

Usage:
  python seat_watch.py              # check once (used by GitHub Actions)
  python seat_watch.py --loop 120   # check every 120 s forever (run on your own computer)
  python seat_watch.py --test       # send a test notification and exit
"""

import base64
import json
import os
import re
import smtplib
import sys
import time
import urllib.parse
import urllib.request
from email.mime.text import MIMEText

COURSE = os.getenv("COURSE", "PHYS131").upper()
SECTIONS = [x.strip() for x in os.getenv("SECTION", "0104,0105").split(",") if x.strip()]
TERM = os.getenv("TERM_CODE", "202701")

SECTIONS_URL = f"https://app.testudo.umd.edu/soc/{TERM}/sections?courseIds={COURSE}"
REGISTER_URL = "https://app.testudo.umd.edu/"
UA = "Mozilla/5.0 (seat-watch; personal course availability checker)"


# ---------------------------------------------------------------- fetch/parse

def fetch_html(url: str) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.read().decode("utf-8", errors="replace")


def _num(pattern: str, chunk: str):
    m = re.search(pattern, chunk, re.S | re.I)
    return int(m.group(1)) if m else None


def parse_section(html: str, section: str) -> dict:
    """Return {'total','open','waitlist','holdfile'} for one section."""
    # Testudo marks each section with <span class="section-id"> 0105 </span>
    ids = list(re.finditer(r'class="section-id"[^>]*>\s*([0-9A-Z]+)\s*<', html))
    start = end = None
    for i, m in enumerate(ids):
        if m.group(1) == section:
            start = m.start()
            end = ids[i + 1].start() if i + 1 < len(ids) else len(html)
            break
    if start is None:
        found = [m.group(1) for m in ids]
        raise LookupError(f"Section {section} not found. Sections on page: {found or 'none'}")

    chunk = html[start:end]
    info = {
        "total": _num(r'class="total-seats-count"[^>]*>\s*(\d+)', chunk),
        "open": _num(r'class="open-seats-count"[^>]*>\s*(\d+)', chunk),
        "waitlist": _num(r'class="waitlist-count"[^>]*>\s*(\d+)', chunk),
    }
    # Holdfile shares the waitlist-count class; it's the second one if present
    wl = re.findall(r'class="waitlist-count"[^>]*>\s*(\d+)', chunk)
    info["holdfile"] = int(wl[1]) if len(wl) > 1 else None

    # Fallback: plain text "Open: 3" in case the class names ever change
    if info["open"] is None:
        text = re.sub(r"<[^>]+>", " ", chunk)
        info["open"] = _num(r"Open:\s*(\d+)", text)
        info["total"] = info["total"] or _num(r"Total:\s*(\d+)", text)
        info["waitlist"] = info["waitlist"] or _num(r"Waitlist:\s*(\d+)", text)
    if info["open"] is None:
        raise ValueError("Found the section but couldn't read its open-seat count.")
    return info


def check_all() -> dict:
    html = fetch_html(SECTIONS_URL)
    return {sec: parse_section(html, sec) for sec in SECTIONS}


# ---------------------------------------------------------------- notifiers

def notify_ntfy(title: str, body: str):
    topic = os.environ["NTFY_TOPIC"]
    req = urllib.request.Request(
        f"https://ntfy.sh/{urllib.parse.quote(topic)}",
        data=body.encode(),
        headers={"Title": title, "Priority": "urgent", "Tags": "rotating_light",
                 "Click": REGISTER_URL},
    )
    urllib.request.urlopen(req, timeout=20).read()


def notify_email(title: str, body: str):
    user, pw, to = os.environ["SMTP_USER"], os.environ["SMTP_PASS"], os.environ["SMS_TO"]
    host = os.getenv("SMTP_HOST", "smtp.gmail.com")
    port = int(os.getenv("SMTP_PORT", "465"))
    msg = MIMEText(body)  # keep it short; carrier gateways truncate long texts
    msg["Subject"] = title
    msg["From"], msg["To"] = user, to
    with smtplib.SMTP_SSL(host, port, timeout=30) as s:
        s.login(user, pw)
        s.sendmail(user, [a.strip() for a in to.split(",")], msg.as_string())


def notify_twilio(title: str, body: str):
    sid, token = os.environ["TWILIO_SID"], os.environ["TWILIO_TOKEN"]
    data = urllib.parse.urlencode({
        "From": os.environ["TWILIO_FROM"], "To": os.environ["TWILIO_TO"],
        "Body": f"{title}\n{body}",
    }).encode()
    req = urllib.request.Request(
        f"https://api.twilio.com/2010-04-01/Accounts/{sid}/Messages.json", data=data)
    req.add_header("Authorization", "Basic " + base64.b64encode(f"{sid}:{token}".encode()).decode())
    urllib.request.urlopen(req, timeout=20).read()


NOTIFIERS = {"ntfy": notify_ntfy, "email": notify_email, "twilio": notify_twilio}


def send(title: str, body: str):
    methods = [m.strip() for m in os.getenv("NOTIFY", "ntfy").split(",") if m.strip()]
    errors = []
    for m in methods:
        try:
            NOTIFIERS[m](title, body)
            print(f"  sent via {m}")
        except Exception as e:  # keep going so one broken channel doesn't block the others
            errors.append(f"{m}: {e}")
            print(f"  FAILED via {m}: {e}", file=sys.stderr)
    if errors and len(errors) == len(methods):
        raise RuntimeError("All notification methods failed: " + "; ".join(errors))


# ---------------------------------------------------------------- main

def fmt(info: dict) -> str:
    return (f"open {info['open']}/{info['total']}, waitlist {info['waitlist']}"
            + (f", holdfile {info['holdfile']}" if info.get("holdfile") is not None else ""))


def alert_open(sec: str, info: dict):
    send(f"{COURSE} {sec}: {info['open']} seat(s) OPEN",
         f"{fmt(info)}. Register now: {REGISTER_URL}")


def main():
    args = sys.argv[1:]
    if "--test" in args:
        send(f"Seat watcher test ({COURSE} {', '.join(SECTIONS)})", "If you got this, alerts work.")
        return

    if "--loop" in args:
        i = args.index("--loop")
        interval = int(args[i + 1]) if i + 1 < len(args) else 120
        interval = max(interval, 60)  # be polite to Testudo
        lasts = {}
        print(f"Watching {COURSE} {', '.join(SECTIONS)} (term {TERM}) every {interval}s. Ctrl+C to stop.")
        while True:
            try:
                for sec, info in check_all().items():
                    last = lasts.get(sec)
                    print(time.strftime("%H:%M:%S"), sec, fmt(info), flush=True)
                    was_open = last is not None and last["open"] > 0
                    if info["open"] > 0 and not was_open:
                        alert_open(sec, info)
                    elif (os.getenv("ALERT_ON_WAITLIST_DROP") == "1" and last
                          and info["waitlist"] is not None and last["waitlist"] is not None
                          and info["waitlist"] < last["waitlist"]):
                        send(f"{COURSE} {sec}: waitlist moved",
                             f"Waitlist {last['waitlist']} -> {info['waitlist']}. {fmt(info)}")
                    lasts[sec] = info
            except Exception as e:
                print(time.strftime("%H:%M:%S"), "check failed:", e, file=sys.stderr, flush=True)
            time.sleep(interval)

    # single check (GitHub Actions mode)
    for sec, info in check_all().items():
        print(f"{COURSE} {sec} term {TERM}: {fmt(info)}")
        if info["open"] > 0:
            alert_open(sec, info)


if __name__ == "__main__":
    main()
