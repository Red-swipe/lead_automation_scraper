"""
Mentis AI one-click pipeline (6 stages).

Safe mode (run_mentis.bat): real scraping + real Gemini, sends at most ONE
TEST email to the owner's own address.
Live mode: passes --live; real emails require typing "SEND <n>" at the prompt.

Flags: --skip-scrape, --fake (fake generator, no Gemini), --dry-run (no sending).
Each stage is guarded: an error prints the traceback and the next safe stage
continues. No .env values are ever printed. Existing data is never deleted.
"""
import os
import re
import subprocess
import sys
import time
import warnings

warnings.filterwarnings("ignore", category=FutureWarning)
warnings.filterwarnings("ignore", category=DeprecationWarning)

import pandas as pd

if sys.platform == "win32":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)

from paths import (
    ROOT, SRC_DIR, LEADS_FILE, REVIEW_FILE, DRYRUN_FILE,
    SEND_LOG_FILE, PERSONALIZE_LOG_FILE, LOG_DIR,
)
from lead_dedupe import has_value as _has_value
from progress import format_duration, working
from send_emails import load_config, build_batch

BASE = ROOT
DIGEST_LOG_FILE = LOG_DIR / "whatsapp_digest.log"

LIVE = "--live" in sys.argv
FAKE = "--fake" in sys.argv
DRY_RUN = "--dry-run" in sys.argv
NO_SEND = "--no-send" in sys.argv
SKIP_SCRAPE = "--skip-scrape" in sys.argv

RUN_STATE = {
    "step_failures": [],
    "warnings": [],
    "leads_before": 0,
    "leads_after": 0,
    "new_leads": 0,
    "eligible_emails": 0,
    "messages_written": 0,
    "messages_failed": 0,
    "message_fail_reasons": [],
    "quota_stopped": False,
    "emails_sent": 0,
    "whatsapp_links_sent": 0,
}


def banner(text):
    print("\n" + "=" * 62)
    print(text)
    print("=" * 62)


def run_script(name, args=None):
    # -u keeps child output in order with this process's own prints.
    env = os.environ.copy()
    env["MENTIS_PIPELINE"] = "1"
    env.setdefault("PYTHONUNBUFFERED", "1")
    env.setdefault("PYTHONIOENCODING", "utf-8")
    env.setdefault("PYTHONWARNINGS", "ignore::FutureWarning,ignore::DeprecationWarning")
    cmd = [sys.executable, "-u", str(SRC_DIR / name)] + (args or [])
    return subprocess.run(cmd, cwd=str(BASE), env=env, check=False)


def stage(step_num, label, stage_fn):
    """Run a stage with timing, printing any error and continuing safely."""
    started = time.monotonic()
    try:
        result = stage_fn()
        elapsed = format_duration(time.monotonic() - started)
        print(f"Step {step_num} ({label}) done in {elapsed}")
        return result
    except Exception as exc:
        elapsed = format_duration(time.monotonic() - started)
        RUN_STATE["step_failures"].append(f"Step {step_num} ({label}): {type(exc).__name__}")
        print(f"\n[STAGE ERROR] Step {step_num} ({label}) failed in {elapsed}: {type(exc).__name__}; saved data retained.")
        return None


def load_review():
    path = DRYRUN_FILE if FAKE and DRYRUN_FILE.exists() else REVIEW_FILE
    return pd.read_excel(path)


def _count_log_since(path, prefix_ts):
    if not path.exists():
        return []
    out = []
    try:
        for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
            ts = line.split("|", 1)[0].strip()
            if ts >= prefix_ts:
                out.append(line)
    except OSError:
        pass
    return out


# ---------------- stages ----------------
def stage_find_leads():
    banner("[1/6] FINDING LEADS")
    if LEADS_FILE.exists():
        try:
            RUN_STATE["leads_before"] = len(pd.read_excel(LEADS_FILE))
        except Exception:
            RUN_STATE["leads_before"] = 0
    if SKIP_SCRAPE:
        print("Scrape skipped (--skip-scrape). Using existing lead data.")
        RUN_STATE["leads_after"] = RUN_STATE["leads_before"]
        return
    for label, script in (("Google Maps", "maps_scraper.py"), ("YouTube", "scraper.py")):
        print(f"--- {label} ---")
        rc = run_script(script)
        if rc.returncode != 0:
            RUN_STATE["warnings"].append(f"{label} exited with code {rc.returncode}")
            print(f"{label} source exited with code {rc.returncode}; continuing.")
    if LEADS_FILE.exists():
        try:
            RUN_STATE["leads_after"] = len(pd.read_excel(LEADS_FILE))
            RUN_STATE["new_leads"] = max(0, RUN_STATE["leads_after"] - RUN_STATE["leads_before"])
        except Exception:
            pass


def stage_websites():
    banner("[2/6] ENRICHING PUBLIC WEBSITE CONTACTS")
    if FAKE:
        print("Website requests skipped in fake preview; local workbooks remain untouched.")
        return
    rc = run_script("website_check.py")
    if rc.returncode != 0:
        RUN_STATE["warnings"].append(f"Website enrichment exited with code {rc.returncode}")
        print(f"Website stage exited with code {rc.returncode}, continuing.")


def stage_filter():
    banner("[3/6] FILTERING (relevance)")
    args = ["--no-llm"] if NO_SEND else []
    if FAKE:
        args.append("--fake")
    rc = run_script("lead_quality.py", args)
    if rc.returncode != 0:
        RUN_STATE["warnings"].append(f"Relevance filter exited with code {rc.returncode}")
        print(f"Relevance stage exited with code {rc.returncode}, continuing.")
    target_file = DRYRUN_FILE if FAKE else REVIEW_FILE
    if target_file.exists():
        df = load_review()
        RUN_STATE["leads_after"] = len(df)
        rel = df["Relevant"].astype(str).str.strip()
        print(f"\nY/N/? counts: Y={int((rel == 'Y').sum())} "
              f"N={int((rel == 'N').sum())} ?={int((rel == '?').sum())}")
        unknown = df[rel == "?"]
        if len(unknown):
            print(f"Rows needing a manual verdict: {len(unknown)}")
        email_mask = df.get("Email", pd.Series(index=df.index, dtype=object)).map(_has_value)
        print(f"Found: {len(df)} | has email: {int(email_mask.sum())}")
        rejected = df[rel == "N"]
        print("Rejected by reason:")
        if "Relevance Reason" in rejected:
            for reason, count in rejected["Relevance Reason"].value_counts(dropna=False).items():
                print(f"  {reason}: {count}")
        print(f"Eligible (Relevant Y with email): {int(((rel == 'Y') & email_mask).sum())}")


def stage_write_messages():
    banner("[4/6] WRITING MESSAGES")
    if NO_SEND:
        print("Message generation skipped (--no-send).")
        return
    started_ts = time.strftime("%Y-%m-%d %H:%M:%S")
    args = ["--fake"] if FAKE else []
    if "--max" in sys.argv:
        i = sys.argv.index("--max")
        if i + 1 < len(sys.argv):
            args.extend(["--max", sys.argv[i + 1]])
    rc = run_script("personalize_v2.py", args)
    if rc.returncode != 0:
        RUN_STATE["step_failures"].append(f"Step 4 (Writing messages) exited with code {rc.returncode}")
        print("\nGeneration stopped (error or interruption); continuing with messages that are ready.")
    for line in _count_log_since(PERSONALIZE_LOG_FILE, started_ts):
        parts = [p.strip() for p in line.split("|")]
        if len(parts) < 4:
            continue
        status = parts[3].lower()
        detail = parts[4] if len(parts) >= 5 else ""
        if status.startswith("success"):
            RUN_STATE["messages_written"] += 1
        elif status == "stopped":
            RUN_STATE["quota_stopped"] = True
            if detail and detail not in RUN_STATE["message_fail_reasons"]:
                RUN_STATE["message_fail_reasons"].append(detail)
        elif status in ("skipped", "failed"):
            RUN_STATE["messages_failed"] += 1
            if detail and detail not in RUN_STATE["message_fail_reasons"]:
                RUN_STATE["message_fail_reasons"].append(detail)
    if RUN_STATE["quota_stopped"]:
        RUN_STATE["warnings"].append(
            "Message writing stopped early on LLM quota/rate limit ("
            + (", ".join(RUN_STATE["message_fail_reasons"]) or "check data/logs/personalize_log.txt")
            + ")."
        )


def stage_review():
    banner("[5/6] REVIEW")
    target = DRYRUN_FILE if FAKE and DRYRUN_FILE.exists() else REVIEW_FILE
    if not target.exists():
        RUN_STATE["warnings"].append("Review workbook is missing.")
        print("Review workbook is missing.")
        return
    with working("Reviewing lead readiness"):
        df = load_review()
        batch = build_batch(df)
        RUN_STATE["eligible_emails"] = len(batch)
        cfg = load_config()
    print(f"Review rows: {len(df)} | eligible email leads: {len(batch)} | daily cap: {cfg.get('daily_cap', 5)}")
    print("Lead names, contact details, and message text are omitted from console output.")


def stage_send():
    banner("[6/6] SENDING")
    if NO_SEND:
        print("Sending disabled (--no-send). No email was sent.")
        return
    started_ts = time.strftime("%Y-%m-%d %H:%M:%S")
    args = []
    if LIVE:
        args.append("--live")
    if FAKE:
        args.append("--fake")
    if DRY_RUN:
        args.append("--dry-run")
    rc = run_script("send_emails.py", args)
    if rc.returncode != 0:
        RUN_STATE["step_failures"].append(f"Step 6 (Sending) exited with code {rc.returncode}")
        print("Sending stopped (see the message above). Nothing else was sent.")
    for line in _count_log_since(SEND_LOG_FILE, started_ts):
        parts = [p.strip() for p in line.split("|")]
        if len(parts) >= 3 and parts[2].lower() == "sent":
            RUN_STATE["emails_sent"] += 1
    for line in _count_log_since(DIGEST_LOG_FILE, started_ts):
        parts = [p.strip() for p in line.split("|")]
        if len(parts) >= 2 and parts[1].lower() == "sent":
            m = re.search(r"ready=(\d+)", line)
            if m:
                RUN_STATE["whatsapp_links_sent"] += int(m.group(1))
        elif len(parts) >= 2 and parts[1].lower() == "failed":
            RUN_STATE["warnings"].append("WhatsApp digest failed (check data/logs/whatsapp_digest.log).")


def _print_final_summary(total_elapsed):
    has_failures = bool(RUN_STATE["step_failures"])
    has_warnings = bool(RUN_STATE["warnings"])
    expected_action = (
        RUN_STATE["new_leads"] > 0
        or RUN_STATE["messages_written"] > 0
        or RUN_STATE["emails_sent"] > 0
        or RUN_STATE["whatsapp_links_sent"] > 0
        or (DRY_RUN and RUN_STATE["eligible_emails"] > 0)
    )
    clean_complete = (not has_failures) and (not has_warnings) and expected_action
    title = "PIPELINE COMPLETE" if clean_complete else "PIPELINE FINISHED WITH WARNINGS"

    banner(title)
    print(f"Total time          : {total_elapsed}")
    print(f"Leads in sheet      : {RUN_STATE['leads_after']} (new this run: {RUN_STATE['new_leads']})")
    print(f"Eligible email leads: {RUN_STATE['eligible_emails']}")
    print(f"Messages written    : {RUN_STATE['messages_written']} | failed/skipped: {RUN_STATE['messages_failed']}")
    if RUN_STATE["message_fail_reasons"]:
        print(f"Message error(s)    : {'; '.join(RUN_STATE['message_fail_reasons'])}")
    print(f"Emails sent         : {RUN_STATE['emails_sent']}")
    print(f"WhatsApp links sent : {RUN_STATE['whatsapp_links_sent']}")

    attention = list(RUN_STATE["step_failures"]) + list(RUN_STATE["warnings"])
    if not expected_action and not attention:
        attention.append("No new leads, messages, emails, or WhatsApp links were processed this run.")
    if attention:
        print("\nNeeds attention:")
        for item in attention:
            print(f"  - {item}")
        print("  - Check logs in data/logs/ (send_log.txt, personalize_log.txt, whatsapp_digest.log).")
    print("=" * 62)
    return 1 if has_failures else 0


def main():
    run_start = time.monotonic()
    banner("MENTIS AI PIPELINE - " + ("LIVE" if LIVE else "SAFE") +
           (" | fake generator" if FAKE else "") + (" | dry run" if DRY_RUN else ""))
    print(f"Python: {sys.executable} ({sys.version.split()[0]})")
    if LIVE:
        print("LIVE MODE: real emails require typing SEND <n> at the prompt.")
    else:
        print("SAFE MODE: provider failover; no lead contact details are shown.")

    stages = (
        (1, "Find leads", stage_find_leads),
        (2, "Enrich websites", stage_websites),
        (3, "Filter relevance", stage_filter),
        (4, "Write messages", stage_write_messages),
        (5, "Review", stage_review),
        (6, "Send & digest", stage_send),
    )
    for num, label, fn in stages:
        stage(num, label, fn)

    total_elapsed = format_duration(time.monotonic() - run_start)
    return _print_final_summary(total_elapsed)


if __name__ == "__main__":
    exit_code = 0
    try:
        exit_code = main()
    except KeyboardInterrupt:
        print("\nStopped by user. Progress is saved.")
        exit_code = 130
    if not os.environ.get("MENTIS_BAT") and sys.stdin.isatty():
        try:
            input("\nPress Enter to close...")
        except EOFError:
            pass
    sys.exit(exit_code)
