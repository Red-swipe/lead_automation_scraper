"""
Mentis AI Email Sender (safe Gmail sending).

Owner rules:
- TEST_MODE stays True. The default path (no --live) sends exactly ONE test
  email to the owner's own address and logs mode=TEST.
- Live sending requires the --live flag AND typing "SEND <n>" at the prompt,
  where n is the real number of emails in the batch. Anything else cancels.
- Gmail SMTP (smtp.gmail.com:465 SSL), app password from .env, never printed.
- config.json: daily_cap (only mode=LIVE sends today count), delay range.
- Send order P1, P2, P3. Skips: email typo flag, invalid email, FAIL message,
  do_not_contact.txt, already_contacted.txt, WhatsApp-only, LIVE-sent before.
- Plain text only, no links, no attachments. Deterministic subject, sign off,
  STOP line, sender name and address unchanged.
- Stops the whole run on any SMTP error. Prints a summary and reminders.
"""
import json
import os
import re
import sys
import time
import random
import smtplib
import ssl
import warnings

warnings.filterwarnings("ignore", category=FutureWarning)
warnings.filterwarnings("ignore", category=DeprecationWarning)

import pandas as pd
from email.mime.text import MIMEText

if sys.platform == "win32":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

from dotenv import load_dotenv
from prompt_builder import subject_for
from validate_message import validate_from_row, label_prefix

from paths import (ROOT, ENV_FILE, CONFIG_FILE, REVIEW_FILE, SEND_LOG_FILE, DO_NOT_CONTACT_FILE, ALREADY_CONTACTED_FILE, WHATSAPP_ONLY_FILE, DRYRUN_FILE)
SCRIPT_DIR = ROOT
load_dotenv(ENV_FILE)
LOG_FILE = SEND_LOG_FILE
DO_NOT_CONTACT = DO_NOT_CONTACT_FILE
ALREADY_CONTACTED = ALREADY_CONTACTED_FILE

DEFAULT_CONFIG = {"daily_cap": 5, "max_emails_per_run": 5, "min_delay_seconds": 180, "max_delay_seconds": 240}

TEST_MODE = True          # default path is always TEST; --live is the only live path
LIVE_REQUESTED = "--live" in sys.argv
DRY_RUN = "--dry-run" in sys.argv
TEST_TARGET = "menttis.ai@gmail.com"

SMTP_HOST = "smtp.gmail.com"
SMTP_PORT = 465
SMTP_LOGIN = (os.environ.get("GMAIL_SMTP_LOGIN") or os.environ.get("SMTP_LOGIN") or "").strip()
SMTP_PASSWORD = (os.environ.get("GMAIL_APP_PASSWORD") or os.environ.get("SMTP_PASSWORD") or "").replace(" ", "").strip()

SENDER_NAME = "Asjad from Mentis AI"
SENDER_EMAIL = "menttis.ai@gmail.com"

EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$")
PRIORITY_ORDER = {"P1": 0, "P2": 1, "P3": 2}


MAX_DAILY_SENDS = 5
MIN_SEND_DELAY = 180
MAX_SEND_DELAY = 240

def capped_live_batch(batch, cfg, sent_today):
    configured_cap=max(0,min(MAX_DAILY_SENDS,int(cfg.get("daily_cap",5))))
    run_cap=max(0,min(MAX_DAILY_SENDS,int(cfg.get("max_emails_per_run",5))))
    return list(batch[:max(0,min(configured_cap-int(sent_today),run_cap))])

def delay_bounds(cfg):
    minimum=max(MIN_SEND_DELAY,min(MAX_SEND_DELAY,int(cfg.get("min_delay_seconds",MIN_SEND_DELAY))))
    maximum=max(minimum,min(MAX_SEND_DELAY,int(cfg.get("max_delay_seconds",MAX_SEND_DELAY))))
    return minimum,maximum

def load_config():
    cfg = dict(DEFAULT_CONFIG)
    try:
        if CONFIG_FILE.exists():
            cfg.update(json.loads(CONFIG_FILE.read_text(encoding="utf-8")))
    except Exception as e:
        print(f"config.json could not be read ({e}), using defaults")
    return cfg


def load_list(path):
    items = set()
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip().lower()
            if line and not line.startswith("#"):
                items.add(line)
    return items


def load_do_not_contact():
    return load_list(DO_NOT_CONTACT)


def load_already_contacted():
    return load_list(ALREADY_CONTACTED)


def _parse_line(line):
    """Parse a log line. Format: ts | name | status | mode=X | detail.
    Old lines without a mode field are treated as TEST (the old sender always
    redirected sends to the owner's address and logged the lead email only)."""
    parts = [p.strip() for p in line.split("|")]
    if len(parts) < 3:
        return None
    ts, name, status = parts[0], parts[1], parts[2]
    mode, detail = "TEST", ""
    if len(parts) >= 4:
        if parts[3].lower().startswith("mode="):
            mode = parts[3].split("=", 1)[1].strip().upper() or "TEST"
            detail = parts[4] if len(parts) >= 5 else ""
        else:
            detail = parts[3]
    return ts, name, status, mode, detail


def load_live_sent():
    """Names and emails with a LIVE 'sent' entry."""
    sent = set()
    try:
        for line in LOG_FILE.read_text(encoding="utf-8").splitlines():
            parsed = _parse_line(line.strip())
            if not parsed:
                continue
            _ts, name, status, mode, detail = parsed
            if status.lower() == "sent" and mode == "LIVE":
                sent.add(name.lower())
                if detail:
                    sent.add(detail.lower())
                    sent.update(x.lower() for x in re.findall(
                        r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", detail))
    except FileNotFoundError:
        pass
    return sent


def count_sent_today():
    """Daily cap counts LIVE sends only."""
    today = time.strftime("%Y-%m-%d")
    count = 0
    try:
        for line in LOG_FILE.read_text(encoding="utf-8").splitlines():
            parsed = _parse_line(line.strip())
            if not parsed:
                continue
            ts, _name, status, mode, _detail = parsed
            if ts.startswith(today) and status.lower() == "sent" and mode == "LIVE":
                count += 1
    except FileNotFoundError:
        pass
    return count


def log_line(name, status, detail="", mode=None):
    mode = mode or ("LIVE" if LIVE_REQUESTED and not DRY_RUN else "TEST")
    ts = time.strftime("%Y-%m-%d %H:%M:%S")
    with open(LOG_FILE, "a", encoding="utf-8") as f:
        f.write(" | ".join([ts, name, status, f"mode={mode}", detail]).strip() + "\n")


def has_value(v):
    return not pd.isna(v) and str(v).strip() != ""


def priority_key(value):
    text = str(value or "")
    for key, rank in PRIORITY_ORDER.items():
        if key in text:
            return rank
    return 3


# Send order: structured education businesses first, individual tutors and
# online educators next, and channels over 100k subscribers last.
ACADEMY_MARKERS = ("academy", "institute", "coaching", "centre", "center",
                   "tutors", "school", "classes", "batch", "fee", "admission")


def send_rank(row):
    desc = (cell_text(row.get("Description Snippet")) + " " +
            cell_text(row.get("Channel Name"))).lower()
    if any(marker in desc for marker in ACADEMY_MARKERS):
        return 0
    try:
        subs = float(row.get("Subscribers", 0) or 0)
    except (TypeError, ValueError):
        subs = 0
    if subs > 100000:
        return 2
    return 1


def send_sort_key(row):
    try:
        subs = float(row.get("Subscribers", 0) or 0)
    except (TypeError, ValueError):
        subs = 0
    return (send_rank(row), priority_key(row.get("Priority", "")), -subs)


def cell_text(value):
    """Cell text, with NaN/None treated as empty (pandas turns blank
    cells into float NaN, and str(nan) would look like a real value)."""
    if value is None or pd.isna(value):
        return ""
    return str(value).strip()


def skip_reason(row, dnc, already, live_sent):
    """Why a Y row is not sendable, or None when it is."""
    name = cell_text(row.get("Channel Name"))
    email = cell_text(row.get("Email"))
    message = cell_text(row.get("Outreach Message"))
    flag = cell_text(row.get("Review Flag")).upper()
    manual_clear = cell_text(row.get("Manual Clear")).upper() == "Y"

    if not email:
        return "WhatsApp only (no email)"
    if label_prefix(row.get("Email", "")):
        return "email has a label prefix (needs a clean address)"
    if "EMAIL TYPO" in flag and not manual_clear:
        return "email typo flag"
    if flag and not manual_clear:
        return "manual review flag"
    if not EMAIL_RE.match(email):
        return "email format invalid"
    if not message or message.startswith("[ERROR"):
        return "quota pending (no message yet)"
    ok, reasons = validate_from_row(row, message)
    if not ok:
        return f"message FAIL ({'; '.join(reasons)[:60]})"
    lname, lemail = name.lower(), email.lower()
    if lname in dnc or lemail in dnc:
        return "do not contact"
    if lname in already or lemail in already:
        return "already contacted"
    if lname in live_sent or lemail in live_sent:
        return "already sent (LIVE)"
    return None


def build_batch(df, dnc=None, already=None, live_sent=None):
    """Ordered list of sendable rows: Y + valid email + PASS + not skipped."""
    dnc = load_do_not_contact() if dnc is None else dnc
    already = load_already_contacted() if already is None else already
    live_sent = load_live_sent() if live_sent is None else live_sent

    rows = []
    for _, row in df.iterrows():
        if str(row.get("Relevant", "")).strip().upper() != "Y":
            continue
        if skip_reason(row, dnc, already, live_sent) is not None:
            continue
        rows.append(row)

    rows.sort(key=send_sort_key)
    generic_domains = {"gmail.com", "yahoo.com", "hotmail.com", "outlook.com",
                       "live.com", "icloud.com", "yandex.com", "protonmail.com"}
    seen_emails, seen_domains, seen_people = set(), set(), set()
    unique = []
    for row in rows:
        email = cell_text(row.get("Email")).lower()
        domain = email.rsplit("@", 1)[-1]
        name = cell_text(row.get("Channel Name")).lower()
        if email in seen_emails or name in seen_people:
            continue
        if domain not in generic_domains and domain in seen_domains:
            continue
        seen_emails.add(email)
        seen_people.add(name)
        if domain not in generic_domains:
            seen_domains.add(domain)
        unique.append(row)
    return unique


def send_email(to_email, subject, body):
    msg = MIMEText(body, "plain", "utf-8")
    msg["From"] = f"{SENDER_NAME} <{SENDER_EMAIL}>"
    msg["To"] = to_email
    msg["Subject"] = subject
    context = ssl.create_default_context()
    with smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, context=context, timeout=30) as server:
        server.login(SMTP_LOGIN, SMTP_PASSWORD)
        server.sendmail(SENDER_EMAIL, [to_email], msg.as_string())


def countdown(seconds):
    from progress import wait_with_countdown
    wait_with_countdown(seconds, label="Next email")


def write_whatsapp_only(df):
    wa = df[(df["Relevant"].astype(str).str.strip().str.upper() == "Y")
            & (~df["Email"].apply(has_value))
            & (df["WhatsApp"].apply(has_value))]
    if len(wa):
        with open(WHATSAPP_ONLY_FILE, "w", encoding="utf-8") as f:
            f.write("WhatsApp only leads, manual outreach (never emailed)\n")
            f.write("=" * 50 + "\n")
            for _, r in wa.iterrows():
                f.write(f"{str(r['Channel Name']).strip()} | {str(r.get('WhatsApp', '')).strip()}\n")
        print(f"WhatsApp only leads listed in {WHATSAPP_ONLY_FILE.name} ({len(wa)}) - not emailed.")
    return len(wa)


def _run_whatsapp_digest(df, review_file, emailed_urls, sent_count):
    try:
        from whatsapp_digest import send_whatsapp_digest
        send_whatsapp_digest(
            df=df,
            review_path=review_file,
            emailed_urls=emailed_urls,
            emails_sent=sent_count,
            smtp_host=SMTP_HOST,
            smtp_port=SMTP_PORT,
            smtp_login=SMTP_LOGIN,
            smtp_password=SMTP_PASSWORD,
            sender_name=SENDER_NAME,
            sender_email=SENDER_EMAIL,
        )
    except Exception as exc:
        print(f"[whatsapp-digest] Error (run still succeeded): {type(exc).__name__}: {exc}")


def main():
    cfg = load_config()
    daily_cap = max(0, min(MAX_DAILY_SENDS, int(cfg.get("daily_cap", 5))))
    min_delay, max_delay = delay_bounds(cfg)

    live = LIVE_REQUESTED and not DRY_RUN
    print("\nMentis AI - Email Sender (Gmail SMTP)")
    print("=" * 60)
    print(f"Mode: {'LIVE (real leads)' if live else ('DRY RUN (nothing sent)' if DRY_RUN else 'TEST (your own address only)')}")
    print(f"Config: daily_cap={daily_cap}, delay {min_delay}-{max_delay}s")

    review_file = DRYRUN_FILE if "--fake" in sys.argv and DRYRUN_FILE.exists() else REVIEW_FILE
    if not review_file.exists():
        print(f"\nERROR: {review_file.name} not found.")
        return 1
    df = pd.read_excel(review_file)
    write_whatsapp_only(df)

    batch = build_batch(df)
    sent_today = count_sent_today()
    remaining_cap = max(0, daily_cap - sent_today)
    print(f"LIVE sends today: {sent_today}/{daily_cap} | eligible emails: {len(batch)}")

    if DRY_RUN:
        preview = batch[:remaining_cap] if LIVE_REQUESTED else batch[:1]
        print("\nBatch (dry run, nothing will be sent):")
        for i, row in enumerate(preview, 1):
            name = str(row["Channel Name"]).strip()
            print(f"  Lead {i}: eligible; message and address hidden")
        try:
            answer = input(f'Type SEND {len(preview)} to confirm (dry run will still not send): ')
        except EOFError:
            answer = ""
        if answer.strip() != f"SEND {len(preview)}":
            print("\nNothing sent.")
        else:
            print(f"\n[dry run] Confirmation accepted for {len(preview)} email(s). Nothing actually sent.")
        try:
            from whatsapp_digest import preview_digest
            emailed_urls = [str(r.get("Channel URL", "")).strip() for r in preview]
            preview_digest(review_path=review_file, emailed_urls=emailed_urls, emails_sent=len(preview))
        except Exception as exc:
            print(f"[whatsapp-digest] Preview failed ({type(exc).__name__}: {exc})")
        return 0

    if not batch:
        print("\nNo eligible emails to send right now.")
        if live:
            _run_whatsapp_digest(df, review_file, [], 0)
        return 0

    if live and remaining_cap <= 0:
        print(f"\nDaily cap reached ({sent_today}/{daily_cap} LIVE sends today). Nothing sent.")
        _run_whatsapp_digest(df, review_file, [], 0)
        return 0

    if live:
        sendable = capped_live_batch(batch, cfg, sent_today)
        print(f"\nLIVE batch ({len(sendable)} email(s), ordered P1 then P2 then P3):")
        for i, row in enumerate(sendable, 1):
            name = str(row["Channel Name"]).strip()
            print(f"  Lead {i}: eligible for the confirmed live batch")
        expected = f"SEND {len(sendable)}"
        try:
            answer = input(f'\nType "{expected}" to send {len(sendable)} real email(s): ')
        except EOFError:
            answer = ""
        if answer.strip() != expected:
            print("\nNothing sent.")
            return 0
        mode = "LIVE"
    else:
        # Safe default path: exactly ONE TEST email to the owner's address.
        sendable = batch[:1]
        mode = "TEST"
        print("\nTEST mode: sending one internal test message (no lead receives anything).")

    sent_count = 0
    emailed_urls = []
    from progress import working
    for i, row in enumerate(sendable, 1):
        name = str(row["Channel Name"]).strip()
        email = str(row["Email"]).strip()
        message = str(row["Outreach Message"]).strip()
        recipient = email if live else TEST_TARGET
        subject = subject_for(name)
        body = message + "\n\nIf you would rather not hear from me, just reply STOP and I will not email again."

        try:
            with working(f"Sending email {i}/{len(sendable)}", detail=mode):
                send_email(recipient, subject, body)
            log_line(name, "sent", f"{email} (delivered to {recipient})", mode=mode)
            sent_count += 1
            if live:
                emailed_urls.append(str(row.get("Channel URL", "")).strip())
            print(f"   [{mode}] message accepted by SMTP for batch item {i}")
        except smtplib.SMTPException as e:
            log_line(name, "failed", f"{email} | {e}", mode=mode)
            print(f"\nSMTP error ({type(e).__name__}); stopping the run.")
            print("Fix the SMTP/credential issue before sending again.")
            return 1
        except Exception as e:
            log_line(name, "failed", f"{email} | {e}", mode=mode)
            print(f"\nError ({type(e).__name__}); stopping the run.")
            return 1

        if mode == "LIVE" and i < len(sendable):
            delay = random.randint(min_delay, max_delay)
            countdown(delay)

    if mode == "LIVE":
        _run_whatsapp_digest(df, review_file, emailed_urls, sent_count)

    print("\n" + "=" * 60)
    print(f"DONE - {sent_count} email(s) sent this run in {mode} mode.")
    print("Summary:")
    print(f"  sent this run: {sent_count}")
    print(f"  LIVE sends today: {count_sent_today()}/{daily_cap}")
    print("  local send log updated (contents omitted)")
    print("\nReminders:")
    print("  - Check Gmail for bounces and failed deliveries.")
    print("  - Add anyone who replies STOP to the local do not contact list.")
    print("  - Wait a few days before raising the cap in config.json.")
    print("No links, no attachments, plain text only.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
