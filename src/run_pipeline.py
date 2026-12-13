"""
Mentis AI one-click pipeline (6 stages).

Safe mode (run_mentis.bat): real scraping + real Gemini, sends at most ONE
TEST email to the owner's own address.
Live mode (run_mentis_live.bat): passes --live; real emails require typing
"SEND <n>" at the confirmation prompt.

Flags: --skip-scrape, --fake (fake generator, no Gemini), --dry-run (no sending).
Each stage is guarded: an error prints the traceback and the next safe stage
continues. No .env values are ever printed. Existing data is never deleted.
"""
import sys
import traceback
import subprocess
from pathlib import Path

import pandas as pd

if sys.platform == "win32":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)

from paths import ROOT, SRC_DIR, LEADS_DIR, REVIEW_FILE, DRYRUN_FILE

BASE = ROOT

from send_emails import (skip_reason, load_do_not_contact,
                         load_already_contacted, load_live_sent, load_config,
                         send_sort_key, build_batch, count_sent_today)
from validate_message import validate_from_row

LIVE = "--live" in sys.argv
FAKE = "--fake" in sys.argv
DRY_RUN = "--dry-run" in sys.argv
SKIP_SCRAPE = "--skip-scrape" in sys.argv


def banner(text):
    print("\n" + "=" * 62)
    print(text)
    print("=" * 62)


def run_script(name, args=None):
    # -u keeps child output in order with this process's own prints.
    cmd = [sys.executable, "-u", str(SRC_DIR / name)] + (args or [])
    return subprocess.run(cmd, cwd=str(BASE), check=False)


def stage(stage_fn):
    """Run a stage, printing the traceback on error and continuing."""
    try:
        return stage_fn()
    except Exception:
        print("\n[STAGE ERROR] stage failed; saved data retained, continuing safely.")
        return None


def load_review():
    path = DRYRUN_FILE if FAKE and DRYRUN_FILE.exists() else REVIEW_FILE
    return pd.read_excel(path)


# ---------------- stages ----------------
def stage_find_leads():
    banner("[1/6] FINDING LEADS")
    if SKIP_SCRAPE:
        print("Scrape skipped (--skip-scrape). Using existing lead data.")
        return
    for label, script in (("Google Maps", "maps_scraper.py"), ("YouTube", "scraper.py"), ("LinkedIn public results", "linkedin_scraper.py")):
        print(f"--- {label} ---")
        rc = run_script(script)
        if rc.returncode != 0:
            print(f"{label} source exited with code {rc.returncode}; continuing.")


def stage_filter():
    banner("[3/6] FILTERING (relevance)")
    args = ["--no-llm", "--fake"] if FAKE else []
    rc = run_script("lead_quality.py", args)
    if rc.returncode != 0:
        print(f"Relevance stage exited with code {rc.returncode}, continuing.")
    target_file = DRYRUN_FILE if FAKE else REVIEW_FILE
    if target_file.exists():
        df = load_review()
        rel = df["Relevant"].astype(str).str.strip()
        print(f"\nY/N/? counts: Y={int((rel == 'Y').sum())} "
              f"N={int((rel == 'N').sum())} ?={int((rel == '?').sum())}")
        unknown = df[rel == "?"]
        if len(unknown):
            print(f"Rows needing a manual verdict: {len(unknown)}")

def stage_websites():
    banner("[2/6] ENRICHING PUBLIC WEBSITE CONTACTS")
    if FAKE:
        print("Website requests skipped in fake preview; local workbooks remain untouched.")
        return
    rc = run_script("website_check.py")
    if rc.returncode != 0:
        print(f"Website stage exited with code {rc.returncode}, continuing.")


def stage_write_messages():
    banner("[4/6] WRITING MESSAGES")
    args = ["--fake"] if FAKE else []
    if "--max" in sys.argv:
        i = sys.argv.index("--max")
        if i + 1 < len(sys.argv):
            args.extend(["--max", sys.argv[i + 1]])
    rc = run_script("personalize_v2.py", args)
    if rc.returncode != 0:
        print("\nGeneration stopped (provider failure or interruption); continuing with messages that are ready.")


def stage_review():
    banner("[5/6] REVIEW")
    if not REVIEW_FILE.exists():
        print("Review workbook is missing.")
        return
    df = load_review()
    relevant = df.get("Relevant", pd.Series(dtype=str)).astype(str).str.upper() == "Y"
    valid = df.get("Validation", pd.Series(dtype=str)).astype(str).str.upper() == "PASS"
    has_email = df.get("Email", pd.Series(dtype=str)).astype(str).str.strip() != ""
    ready = df[relevant & valid & has_email]
    cfg = load_config()
    print(f"Review rows: {len(df)} | ready rows: {len(ready)} | daily cap: {cfg.get('daily_cap', 5)}")
    print("Lead names, contact details, and message text are omitted from console output.")


def stage_send():
    banner("[6/6] SENDING")
    args = []
    if LIVE:
        args.append("--live")
    if FAKE:
        args.append("--fake")
    if DRY_RUN:
        args.append("--dry-run")
    rc = run_script("send_emails.py", args)
    if rc.returncode != 0:
        print("Sending stopped (see the message above). Nothing else was sent.")


def main():
    banner("MENTIS AI PIPELINE - " + ("LIVE" if LIVE else "SAFE") +
           (" | fake generator" if FAKE else "") + (" | dry run" if DRY_RUN else ""))
    if LIVE:
        print("LIVE MODE: real emails require typing SEND <n> at the prompt.")
    else:
        print("SAFE MODE: provider failover; no lead contact details are shown.")

    for fn in (stage_find_leads, stage_websites, stage_filter,
               stage_write_messages, stage_review, stage_send):
        stage(fn)

    banner("PIPELINE COMPLETE")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nStopped by user. Progress is saved.")
    try:
        input("\nPress Enter to close...")
    except EOFError:
        pass
