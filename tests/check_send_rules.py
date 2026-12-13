"""No SMTP send checks for eligibility, dedupe, order, and LIVE cap accounting."""
from datetime import datetime
import tempfile
from pathlib import Path
import pandas as pd
import send_emails as s

FAILS = []
def check(label, ok):
    print(f"[{'PASS' if ok else 'FAIL'}] {label}")
    if not ok: FAILS.append(label)

def row(name, email, desc="English lessons", subs=1000, flag="", manual="", msg=None):
    description=f"{name} teaches O level classes in Islamabad"
    sample=("Assalam o Alaikum,\n\n"
            f"I saw that {name} teaches O level classes in Islamabad.\n"
            "At Mentis AI we build websites, AI automations and custom software for academies at affordable prices.\n"
            "For example, we can answer admission questions on WhatsApp, send fee reminders automatically or build a student portal.\n"
            "Would a short call be useful?\n\nAsjad from Mentis AI")
    return {"Channel Name": name, "Email": email, "Relevant": "Y", "Description Snippet": description,
            "Subscribers": subs, "Priority": "P1", "Review Flag": flag, "Manual Clear": manual,
            "City":"Islamabad", "Levels Taught":"O level", "Send Via": "Email", "Outreach Message": msg or sample}

def main():
    good = row("Example Tutor", "one@example.com", "teaches English lessons")
    academy = row("Example Academy", "academy@example.org", "teaches mathematics classes", 5000)
    rows = [good, row("Example WhatsApp", "", "teaches English"),
            row("Example Invalid", "fail@example.com", msg="This message fails validation."),
            row("Example Flagged", "flag@example.net", flag="manual check"),
            row("Example Duplicate", "one@example.com"),
            row("Example Tutor", "second@example.net"),
            row("Example Domain Duplicate", "another@example.org"),
            row("Example Suppressed", "dnc@example.com"), row("Example Already", "already@example.com"),
            row("Live sent", "live@example.com"), academy]
    frame = pd.DataFrame(rows)
    batch = s.build_batch(frame, dnc={"dnc@example.com"}, already={"already@example.com"}, live_sent={"Live sent", "live@example.com"})
    names = [r["Channel Name"] for r in batch]
    check("excludes WhatsApp, FAIL, flag, duplicate address/domain, Example Suppressed, already, LIVE sent", set(names) == {"Example Academy", "Example Tutor"})
    check("structured academy orders before tutor", names == ["Example Academy", "Example Tutor"])
    old_log = s.LOG_FILE
    try:
        with tempfile.TemporaryDirectory() as folder:
            s.LOG_FILE = Path(folder) / "send_log.txt"
            today = datetime.now().strftime("%Y-%m-%d")
            s.LOG_FILE.write_text(f"{today} 10:00:00 | A | sent | mode=TEST | x\n{today} 10:01:00 | B | sent | mode=LIVE | y\n", encoding="utf-8")
            check("daily cap counts LIVE only", s.count_sent_today() == 1)
            cfg={"daily_cap":50,"max_emails_per_run":50,"min_delay_seconds":20,"max_delay_seconds":500}
            capped=s.capped_live_batch([{} for _ in range(12)],cfg,0)
            check("live batch never exceeds five",len(capped)==5)
            check("daily cap subtracts prior LIVE sends",len(s.capped_live_batch([{} for _ in range(8)],cfg,3))==2)
            check("random delay is clamped to 180 through 240",s.delay_bounds(cfg)==(180,240))
    finally:
        s.LOG_FILE = old_log
    print("ALL CHECKS PASSED" if not FAILS else f"CHECKS FAILED: {len(FAILS)}")
    return int(bool(FAILS))

if __name__ == "__main__": raise SystemExit(main())
