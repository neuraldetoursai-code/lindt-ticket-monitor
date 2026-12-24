"""Lindt ticket watcher. No reservations, carts or purchases."""
import json
import os
import re
import smtplib
import ssl
import sys
from datetime import date, datetime, timedelta
from email.message import EmailMessage
from pathlib import Path
from zoneinfo import ZoneInfo

URL = "https://tickets.lindt-home-of-chocolate.com/selection/timeslotpass?productId=101502126146&lang=en"
TZ = ZoneInfo("Europe/Zurich")
START, END = date(2026, 12, 24), date(2027, 1, 2)
STATE = Path("lindt_state.json")
STATUSES = r"Sold out|Inactive|Limited availability|Available tickets"


def now():
    return datetime.now(TZ)


def save(state):
    tmp = STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(STATE)


def send(subject, body):
    sender = os.environ.get("GMAIL_USER", "").strip()
    password = os.environ.get("GMAIL_APP_PASSWORD", "").replace(" ", "")
    recipients = [x.strip() for x in os.environ.get("ALERT_RECIPIENTS", "").split(",") if x.strip()]
    if not sender or not password or not recipients:
        raise RuntimeError("Missing Gmail secrets")
    message = EmailMessage()
    message["From"] = sender
    message["To"] = ", ".join(recipients)
    message["Subject"] = subject
    message.set_content(body)
    with smtplib.SMTP_SSL("smtp.gmail.com", 465, context=ssl.create_default_context(), timeout=30) as smtp:
        smtp.login(sender, password)
        refused = smtp.send_message(message)
        if refused:
            raise RuntimeError("One or more recipients were not accepted")
    print("Email accepted by Gmail:", subject, flush=True)


def dates_between(first, last):
    while first <= last:
        yield first
        first += timedelta(days=1)


def calendar_status(snapshot, day):
    match = re.search(rf"(?<!\d){day}\s+({STATUSES})(?![a-z])", snapshot, re.I)
    return match.group(1).lower() if match else None


def month_id(snapshot):
    match = re.search(r"\b(December 2026|January 2027)\b", snapshot)
    if not match:
        raise RuntimeError("Expected calendar month not visible")
    return (2026, 12) if match.group(1).startswith("December") else (2027, 1)


def inspect_calendar(first, last):
    """Read the museum's own calendar and timeslot responses without booking."""
    import concurrent.futures
    import http.cookiejar
    import urllib.parse
    import urllib.request
    from html import unescape

    base = URL.split("/selection/")[0]
    opener = urllib.request.build_opener(
        urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar())
    )
    days = list(dates_between(first, last))
    results = {d.isoformat(): {"status": "unverified", "slots": []} for d in days}

    def request(url, params=None):
        if params is not None:
            url += "?" + urllib.parse.urlencode(params)
        headers = {
            "User-Agent": "Mozilla/5.0",
            "Cache-Control": "no-cache",
            "Pragma": "no-cache",
            "Referer": URL,
        }
        if params is not None:
            headers["X-Requested-With"] = "XMLHttpRequest"
        with opener.open(urllib.request.Request(url, headers=headers), timeout=25) as response:
            if response.status != 200:
                raise RuntimeError("Booking website returned a non-success response")
            return response.read().decode("utf-8")

    try:
        home = request(URL)
        if "calendarConfiguration" not in home or "101502126146" not in home:
            raise RuntimeError("Booking calendar not found")
    except Exception as exc:
        print("Booking website unavailable:", type(exc).__name__, flush=True)
        return results

    month_data = {}
    for year, month in sorted({(d.year, d.month) for d in days}):
        try:
            data = json.loads(request(base + "/ajax/selection/timeslotpass/range", {
                "productId": 101502126146, "month": month, "year": year,
            }))
            if not isinstance(data, list) or any(
                not isinstance(item, dict) or not {"performanceDate", "numPerformances", "availability"} <= item.keys()
                for item in data
            ):
                raise RuntimeError("Invalid monthly calendar response")
            entries = {}
            for item in data:
                d = datetime.strptime(item["performanceDate"], "%d.%m.%Y").date()
                if (d.year, d.month) == (year, month):
                    entries[d] = item
            # A completely empty response cannot establish that every date is inactive.
            if not entries:
                raise RuntimeError("No dated entries in monthly calendar")
            month_data[year, month] = entries
        except Exception as exc:
            print(f"{year}-{month:02}: calendar unverified ({type(exc).__name__})", flush=True)

    def inspect_day(d):
        entries = month_data.get((d.year, d.month))
        if entries is None:
            return d, {"status": "unverified", "slots": []}
        item = entries.get(d)
        if item is None:
            return d, {"status": "inactive", "slots": [], "checked_slots": 0}
        try:
            body = request(base + "/ajax/selection/timeslots", {
                "year": d.year, "month": d.month, "day": d.day,
                "productId": 101502126146, "rateInsteadOfTimeslotsTable": "false",
                "minQuantity": "",
            })
            title = re.search(r"Available visits for the\s+([^<]+)", body)
            matching_date = f"{d.day} {d.strftime('%B %Y')}"
            if not title or title.group(1).strip().split(", ", 1)[-1] != matching_date:
                raise RuntimeError("Response does not confirm the requested visit date")
            rows = re.findall(r'<li class="([^"]*timeslot_pass[^"]*)"[^>]*>(.*?)</li>', body, re.S)
            expected = int(item["numPerformances"])
            if not rows or len(rows) != expected:
                raise RuntimeError("Missing or inconsistent timeslot count")
            slots, seen = [], set()
            for css, raw in rows:
                tm = re.search(r"\b([01]\d|2[0-3]):[0-5]\d\b", raw)
                if not tm or tm.group() in seen:
                    raise RuntimeError("Missing or repeated visit time")
                seen.add(tm.group())
                css_tokens = set(css.split())
                labels = [unescape(x).strip().lower() for x in re.findall(r'aria-description="([^"]+)"', raw)]
                if "sold_out" in css_tokens and "sold out" in labels:
                    continue
                book = re.search(r'<a\b[^>]*\bid="book_[^"]+"[^>]*>', raw, re.I)
                if not book or re.search(r'aria-disabled="true"|\bdisabled="disabled"', book.group(), re.I):
                    raise RuntimeError("Visit status is ambiguous")
                if "limited availability" in labels and "limited" in css_tokens:
                    detail = "Limited availability"
                elif any(label in {"available", "available tickets", "tickets available", "good availability"} for label in labels):
                    detail = "Available"
                else:
                    raise RuntimeError("Unrecognized availability status")
                slots.append({"time": tm.group(), "detail": detail, "quantity": "Not displayed"})
            return d, {"status": "available" if slots else "sold out", "slots": slots, "checked_slots": len(rows)}
        except Exception as exc:
            print(f"{d}: unverified ({type(exc).__name__}: {exc})", flush=True)
            return d, {"status": "unverified", "slots": []}

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        for d, value in pool.map(inspect_day, days):
            results[d.isoformat()] = value
            print(f"{d}: {value['status']} — {value.get('checked_slots', 0)} slots checked", flush=True)
    return results

def report(state, day):
    daystr = day.isoformat()
    runs = [r for r in state["runs"] if r["timestamp"].startswith(daystr)]
    full = sum(r["outcome"] == "verified" for r in runs)
    partial = sum(r["outcome"] == "partial" for r in runs)
    failed = sum(r["outcome"] == "unverified" for r in runs)
    lines = [f"Daily Lindt ticket report — {daystr} (Zurich time)", "",
             f"Actual recorded checks: {len(runs)}",
             f"Fully verified: {full}; partial: {partial}; unverified: {failed}",
             f"Urgent emails accepted by Gmail: {sum(r.get('alert_sent', False) for r in runs)}",
             "Scheduled runs can be delayed or missed; only recorded checks are counted.", ""]
    for r in runs:
        summary = []
        for d, value in r["dates"].items():
            slots = ", ".join(s["time"] for s in value["slots"])
            summary.append(f"{d}: {value['status']}" + (f" ({slots})" if slots else ""))
        lines.append(f"{r['timestamp']} | {r['outcome']} | " + "; ".join(summary))
        if r.get("alert_error"):
            lines.append("  Urgent email failed; check GitHub Actions.")
    lines += ["", "Booking: " + URL]
    send("Lindt daily ticket availability report — " + daystr, "\n".join(lines))
    state["reports"].append(daystr)
    save(state)


def main():
    state = json.loads(STATE.read_text()) if STATE.exists() else {"runs": [], "notified": {}, "reports": []}
    stamp = now()
    today = stamp.date()
    if today < START:
        return 0
    if os.environ.get("SEND_TEST", "").lower() == "true" and today <= END:
        try:
            send("TEST — Lindt monitoring bot", "Your email setup is working. This is a test; no tickets are implied.\n" + URL)
        except Exception as exc:
            print("TEST email failed:", type(exc).__name__)
            return 1
    if today <= END:
        try:
            results = inspect_calendar(today, END)
        except Exception as exc:
            print("Calendar check failure:", type(exc).__name__)
            results = {d.isoformat(): {"status": "unverified", "slots": []} for d in dates_between(today, END)}
        verified = sum(v["status"] != "unverified" for v in results.values())
        outcome = "verified" if verified == len(results) else "partial" if verified else "unverified"
        run = {"timestamp": stamp.isoformat(timespec="seconds"), "outcome": outcome, "dates": results, "alert_sent": False}
        state["runs"].append(run)
        save(state)
        pending = []
        for d, value in results.items():
            if value["status"] == "unverified":
                continue
            old = state["notified"].get(d, {})
            current = {s["time"]: s["detail"] for s in value["slots"]}
            # Clear disappeared slots only after a verified observation.
            state["notified"][d] = {t: old[t] for t in current if t in old}
            for s in value["slots"]:
                if s["time"] not in old or (old[s["time"]] == "Limited availability" and s["detail"] == "Available"):
                    pending.append((d, s))
        if pending:
            body = ["Lindt museum tickets were just found!", f"Checked: {stamp.isoformat(timespec='seconds')} (Zurich time)", ""]
            for d, s in pending:
                body.append(f"{d} at {s['time']} — {s['detail']}; ticket quantity: {s['quantity']}")
            body.extend(["", "Book promptly: " + URL, "Availability may change; no reservation was made."])
            try:
                send("URGENT: Lindt Chocolate Museum tickets available", "\n".join(body))
                run["alert_sent"] = True
                for d, s in pending:
                    state["notified"].setdefault(d, {})[s["time"]] = s["detail"]
            except Exception as exc:
                run["alert_error"] = True
                print("Urgent email failed:", type(exc).__name__)
        save(state)
        print(f"{stamp.isoformat(timespec='seconds')} — {outcome}; verified {verified}/{len(results)} dates; new slots: {len(pending)}")
    # Report each completed monitoring day once; retry when mail fails.
    for day in dates_between(START, min(today - timedelta(days=1), END)):
        if day.isoformat() not in state["reports"]:
            try:
                report(state, day)
            except Exception as exc:
                print("Daily email failed:", type(exc).__name__)
                return 1
    if today > END and END.isoformat() in state["reports"]:
        if os.environ.get("GITHUB_OUTPUT"):
            with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as f:
                f.write("finished=true\n")
        print("Monitoring period finished. No further booking-site checks.")
    if today <= END and (outcome != "verified" or run.get("alert_error")):
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
