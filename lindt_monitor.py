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
    from playwright.sync_api import sync_playwright
    results = {}
    dates = list(dates_between(first, last))
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page(locale="en-GB", timezone_id="Europe/Zurich")
        page.set_default_timeout(15000)
        try:
            page.goto(URL, wait_until="domcontentloaded", timeout=45000)
            reject = page.get_by_role("button", name="Reject All Cookies")
            # Cookie banner may arrive after the initial calendar.
            try:
                reject.wait_for(state="visible", timeout=5000)
                reject.click()
            except Exception:
                pass
            # Observed live site uses this date chooser and a dynamic dp... calendar ID.
            chooser = page.locator("#timeslotpass_date_chooser")
            calendar = chooser.locator("[id^='dp']").filter(has=page.get_by_role("table")).first
            calendar.wait_for(state="visible")
            for d in dates:
                try:
                    target = (d.year, d.month)
                    snap = calendar.aria_snapshot()
                    current = month_id(snap)
                    if current != target:
                        direction = "Previous Month" if current > target else "Next Month"
                        calendar.get_by_role("link", name=direction).click()
                    # Wait for independently verified month AND date availability, not a loading view.
                    expected_month = d.strftime("%B %Y")
                    from playwright.sync_api import expect
                    expect(calendar).to_contain_text(expected_month, timeout=20000)
                    day_link = calendar.get_by_role("link", name=re.compile(rf"^{d.day}\s+(Sold out|Limited availability|Available tickets)", re.I))
                    # Calendar accessibility status may include visually hidden descriptors.
                    # Poll only the rendered DOM, not the website network.
                    status = None
                    for _ in range(30):
                        snap = calendar.aria_snapshot()
                        try:
                            current_month = month_id(snap)
                        except RuntimeError:
                            current_month = None
                        status = calendar_status(snap, d.day) if current_month == target else None
                        if status:
                            break
                        page.wait_for_timeout(500)
                    if not status:
                        raise RuntimeError("No definitive date status")
                    if status in ("sold out", "inactive"):
                        results[d.isoformat()] = {"status": status, "slots": []}
                        continue
                    day_link.click()
                    heading = page.get_by_role("heading", name=re.compile(rf"Available visits for the .*\b{d.day} {d.strftime('%B %Y')}\b"))
                    heading.wait_for(state="visible", timeout=20000)
                    rows = page.locator("#timeSlotsContainer [id^='timeslot_pass_']")
                    rows.first.wait_for(state="visible", timeout=20000)
                    # Wait for every displayed visit (16/16, etc.) if the count is provided.
                    counts = page.locator("#timeslots_quantity_container")
                    if counts.count():
                        m = re.search(r"(\d+)\s*/\s*(\d+)\s*displayed", counts.inner_text())
                        if m and int(m[1]) != int(m[2]):
                            raise RuntimeError("Not all visits are displayed")
                        if m and rows.count() != int(m[2]):
                            raise RuntimeError("Visit count does not match visible rows")
                    slots = []
                    for row in rows.all():
                        text = row.inner_text()
                        time = re.search(r"\b([01]\d|2[0-3]):[0-5]\d\b", text)
                        if not time:
                            raise RuntimeError("Visit time not found")
                        button = row.get_by_role("button", name="Select", exact=True)
                        if button.count() and button.is_visible() and button.is_enabled():
                            # A selectable slot confirms availability, not a particular ticket count.
                            slots.append({"time": time.group(), "detail": "Limited availability" if "limited availability" in text.lower() else "Available", "quantity": "Not displayed"})
                        elif "out of availability" not in text.lower() and "sold out" not in text.lower():
                            # Inspect accessibility text too in case the status is screen-reader-only.
                            ax = row.aria_snapshot().lower()
                            if "out of availability" not in ax and "sold out" not in ax:
                                raise RuntimeError("Ambiguous visit status")
                    if not slots:
                        # A day marked available but with no verified selectable slot is not a firm sellout.
                        raise RuntimeError("Day flagged available, but no selectable slot verified")
                    results[d.isoformat()] = {"status": "available", "slots": slots}
                except Exception as exc:
                    print(f"{d}: unverified ({type(exc).__name__})", flush=True)
                    results[d.isoformat()] = {"status": "unverified", "slots": []}
        except Exception as exc:
            print("Calendar access failed:", type(exc).__name__, flush=True)
        finally:
            browser.close()
    for d in dates:
        results.setdefault(d.isoformat(), {"status": "unverified", "slots": []})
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
            print("Browser failure:", type(exc).__name__)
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
