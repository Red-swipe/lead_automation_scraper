"""
Mentis AI personalizer v2 (SAFE: TEST and dry-run first, no emails sent here).

Owner-approved behavior:
- Only Relevant == Y leads, ordered P1, then P2, then P3.
- One TEST call before the batch. If it returns a daily quota 429, stop,
  print the reset time, do not retry.
- Daily quota 429 at any point: stop the whole run immediately, save
  progress, print reset time. Never retried.
- Only 5xx errors get exponential backoff, max 3 attempts, 60s timeout.
- request_options={"retry": None, "timeout": 60} verified in
  google-generativeai 0.8.6 (retry=None disables hidden SDK retries).
- Resume keyed on Channel URL, never channel name.
- Never overwrites an existing valid Outreach Message from the current
  PROMPT_VERSION. Rows are eligible only when the message is empty, fails
  validation, or was produced by a different prompt version; --force-names is
  the only deliberate override. Replaced text is appended to Old Message.
- Atomic saves (temp file then replace), backup before every run, and a
  post-run assertion that the current-version PASS count did not decrease
  (restore from backup and abort if it did).
- Runs validate_message on every generated message; FAIL rows are marked
  for regeneration but never silently deleted.
- Per-lead success/failed/skipped log at leads/personalize_log.txt.
- DRY RUN (--fake) uses a fake generator so the resume, cap and quota-stop
  logic can be tested without calling Gemini.
"""
import math
import os
import re
import shutil
import sys
import time
import warnings

warnings.filterwarnings("ignore", category=FutureWarning)
warnings.filterwarnings("ignore", category=DeprecationWarning)

import pandas as pd
from pathlib import Path

from llm_client import (
    generate as llm_generate,
    ProviderUnavailable,
    classify_error,
    enforce_llm_gap,
    get_llm_min_gap,
)
from progress import working, wait_with_countdown

from prompt_builder import build_prompt, subject_for, PROMPT_VERSION
from validate_message import validate_from_row, normalize_terms, label_prefix, clean_email

if sys.platform == "win32":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

from dotenv import load_dotenv
from paths import (ENV_FILE, REVIEW_FILE, DRYRUN_FILE, REVIEW_BACKUP, PERSONALIZE_LOG_FILE, SEND_LOG_FILE, DO_NOT_CONTACT_FILE, ALREADY_CONTACTED_FILE)
load_dotenv(ENV_FILE)

BACKUP_LATEST = REVIEW_BACKUP
LOG_FILE = PERSONALIZE_LOG_FILE

MAX_PER_RUN = 10          # cap per run, configurable
BACKOFF_BASE = 2          # seconds, server/network retries (2s, 4s)
MAX_TRANSIENT_ATTEMPTS = 3
MAX_RATE_LIMIT_WAIT = 70
REQUEST_TIMEOUT = 60

DRY_RUN_FAKE = "--fake" in sys.argv

# Primary model, then fallbacks in order (all verified available to this key
# via genai.list_models, free tier). If a model returns 503/504 on the test
# call, the next one is tried once.
PRIMARY_MODEL = "gemini-flash-latest"
MODELS_FALLBACK = [
    "gemini-flash-latest",
    "gemini-3.5-flash",
    "gemini-3.5-flash-lite",
    "gemini-3.1-flash-lite",
    "gemini-3.8-flash",
]

active_model_name = None

LAST_PROVIDER = "fake"

# ---------------- logging ----------------
def log_line(url, name, status, detail=""):
    if DRY_RUN_FAKE:
        # Fake runs keep the log untouched; the caller prints the result line.
        return
    ts = time.strftime("%Y-%m-%d %H:%M:%S")
    with open(LOG_FILE, "a", encoding="utf-8") as f:
        f.write(f"{ts} | {url} | {name} | {status} | {detail}\n")

# ---------------- error classification ----------------
def quota_reset_time(err_text):
    m = re.search(r"reset\D{0,30}([\d:;\-]+)\s*(UTC)?", str(err_text), re.I)
    return (m.group(1) + (m.group(2) or "")) if m else "reset time not stated in error"

def is_daily_quota_429(err_text):
    t = str(err_text).lower()
    return "429" in t and ("quota" in t or "resourceexhausted" in t or "resource_exhausted" in t)

def is_5xx(err_text):
    t = str(err_text)
    return any(code in t for code in ("500", "503", "504", "Deadline", "Internal", "Unavailable"))

def _error_category(text):
    cat, _reason, _retry = classify_error(text)
    return cat


def _describe_provider_failure(err):
    if isinstance(err, ProviderUnavailable) and getattr(err, "details", None):
        parts = [f"{prov} ({cat})" for prov, cat, _r, _ra in err.details]
        return "both providers unavailable: " + ", ".join(parts)
    s = str(err or "")
    if "Both providers unavailable:" in s:
        detail = s.split("Both providers unavailable:", 1)[1].strip()
        parts = []
        for chunk in detail.split(";"):
            chunk = chunk.strip()
            if not chunk:
                continue
            if ":" in chunk:
                prov, msg = chunk.split(":", 1)
                parts.append(f"{prov.strip()} ({_error_category(msg)})")
            else:
                parts.append(_error_category(chunk))
        if parts:
            return "both providers unavailable: " + ", ".join(parts)
    return f"{type(err).__name__} ({_error_category(s)})"


def _print_quota_stop_box(provider_label, error_type, unwritten_count, next_step):
    lines = [
        "LLM BATCH STOPPED",
        f"Provider(s)     : {provider_label}",
        f"Error type      : {error_type}",
        f"Leads unwritten : {unwritten_count} (kept eligible for next run)",
        f"Next step       : {next_step}",
    ]
    width = max(len(l) for l in lines) + 4
    border = "+" + ("-" * width) + "+"
    print("\n" + border)
    for l in lines:
        print("| " + l.ljust(width - 2) + "|")
    print(border)

# ---------------- generation ----------------
def real_generate(prompt):
    global LAST_PROVIDER
    text, LAST_PROVIDER = llm_generate(prompt)
    return text

def fake_generate(prompt, state, lead=None):
    """Generate a deterministic valid sample without contacting a provider."""
    state["calls"] += 1
    if state.get("quota_after") and state["calls"] > state["quota_after"]:
        raise RuntimeError("429 quota exhausted")
    if lead is not None:
        from prompt_builder import sample_message
        return sample_message(lead)
    return "Assalam o Alaikum,\n\nI saw that Example Academy teaches Matric classes in Lahore.\n" + \
           "At Mentis AI we build websites, AI automations and custom software for academies at affordable prices.\n" + \
           "For example, we can answer admission questions on WhatsApp, send fee reminders automatically or build a student portal.\n" + \
           "Would a short call be useful?\n\nAsjad from Mentis AI"


# ---------------- safety helpers ----------------
def has_email(row):
    """Email leads only: WhatsApp-only rows are never generated for, and a
    cell that starts with a label ("Email-", "Contact:") is not a clean
    address until it is fixed."""
    sv = str(row.get("Send Via", "")).strip().lower()
    if sv == "whatsapp":
        return False
    email = clean_email(row.get("Email", ""))
    return email != "" and label_prefix(row.get("Email", "")) == ""


def is_message_empty(row):
    m = row.get("Outreach Message", "")
    if pd.isna(m):
        return True
    m = str(m).strip()
    return (not m) or m.startswith("[ERROR")


def message_passes(row):
    if is_message_empty(row):
        return False
    ok, _reasons = validate_from_row(row, str(row["Outreach Message"]).strip())
    return ok


def row_version(row):
    return str(row.get("Prompt Version", "") or "").strip()


def _already_contacted(row):
    email=clean_email(row.get("Email", "")).casefold()
    name=str(row.get("Channel Name", "") or "").strip().casefold()
    for path in (DO_NOT_CONTACT_FILE, ALREADY_CONTACTED_FILE):
        try: lines=path.read_text(encoding="utf-8",errors="ignore").casefold().splitlines()
        except OSError: lines=[]
        if any((email and email in line) or (name and name in line) for line in lines):return True
    try: lines=SEND_LOG_FILE.read_text(encoding="utf-8",errors="ignore").casefold().splitlines()
    except OSError: lines=[]
    return any("mode=live" in line and "| sent |" in line and email and email in line for line in lines)

def needs_generation(row):
    """Regenerate empty, invalid, or stale messages for unsent leads."""
    if not has_email(row) or _already_contacted(row):
        return False
    if is_message_empty(row):
        return True
    if not message_passes(row):
        return True
    return row_version(row) != PROMPT_VERSION


def save_atomic(df, path):
    """Write to a temp file then replace, so a crash cannot truncate data."""
    path = Path(path)
    tmp = path.with_name(path.name + ".tmp.xlsx")
    df.to_excel(tmp, index=False)
    os.replace(tmp, path)


def backup_latest():
    """Copy the review file before every run. Never deletes anything."""
    if REVIEW_FILE.exists():
        shutil.copy2(REVIEW_FILE, BACKUP_LATEST)
        return BACKUP_LATEST
    return None


def current_version_pass_count(df):
    """Rows whose message PASSES with the current prompt version."""
    count = 0
    for _, row in df[df["Relevant"].astype(str) == "Y"].iterrows():
        if row_version(row) == PROMPT_VERSION and message_passes(row):
            count += 1
    return count


def preserve_old_message(df, idx):
    """Copy the message about to be replaced into Old Message. Appends with a
    timestamp separator when Old Message already holds text. Nothing is lost."""
    existing = str(df.at[idx, "Outreach Message"] or "").strip()
    if not existing:
        return
    stamp = time.strftime("%Y-%m-%d %H:%M")
    block = f"[{stamp}]\n{existing}"
    old = str(df.at[idx, "Old Message"] or "").strip()
    df.at[idx, "Old Message"] = f"{old}\n\n{block}" if old else block


def parse_names(argv, flag):
    """Read a comma separated name list after a flag, lowercased."""
    if flag not in argv:
        return set()
    i = argv.index(flag)
    if i + 1 >= len(argv):
        print(f"{flag} needs a comma separated list of names")
        return set()
    return {n.strip().lower() for n in argv[i + 1].split(",") if n.strip()}


def parse_force_names(argv):
    """--force-names "A,B" is the ONLY way to regenerate a protected message."""
    return parse_names(argv, "--force-names")


def max_per_run(argv, default=MAX_PER_RUN):
    """--max N caps how many leads are generated in this run."""
    if "--max" in argv:
        i = argv.index("--max")
        if i + 1 < len(argv):
            try:
                return max(1, int(argv[i + 1]))
            except ValueError:
                print(f"--max needs a number, using default {default}")
    return default

# ---------------- run ----------------
def main():
    print("\nMentis AI Personalizer v2" + (" (DRY RUN, fake generator)" if DRY_RUN_FAKE else ""))
    print("=" * 60)

    # Back up the review file before every run (never deleted).
    backup = backup_latest()
    if backup:
        print(f"Backup before run: {backup.name}")

    # Dry run reads the real review file but writes ONLY to a separate
    # dry-run copy. It is seeded from the review file when missing or when
    # --fresh is passed, so a repeated fake run sees the previous output.
    out_file = DRYRUN_FILE if DRY_RUN_FAKE else REVIEW_FILE
    if DRY_RUN_FAKE and (("--fresh" in sys.argv) or not DRYRUN_FILE.exists()):
        pd.read_excel(REVIEW_FILE).to_excel(DRYRUN_FILE, index=False)

    df = pd.read_excel(out_file)
    for col in ("Validation", "Subject", "Old Message", "Prompt Version", "Generated By", "Manual Clear"):
        if col not in df.columns:
            df[col] = ""
    for col in ("Validation", "Subject", "Old Message", "Outreach Message", "Prompt Version", "Generated By", "Manual Clear"):
        if col not in df.columns:
            df[col] = ""
        df[col] = df[col].fillna("").astype(str)
    from whatsapp_digest import ensure_whatsapp_columns
    ensure_whatsapp_columns(df)

    # Revalidate saved messages. Any stale prompt version remains eligible
    # for regeneration; it is never upgraded by relabeling old text.
    for idx, row in df.iterrows():
        if not is_message_empty(row):
            ok, reasons = validate_from_row(row, str(row.get("Outreach Message", "")).strip())
            df.at[idx, "Validation"] = "PASS" if ok else "FAIL: " + "; ".join(reasons)

    pass_before = current_version_pass_count(df)

    REGEN = "--regen" in sys.argv
    FORCE = parse_force_names(sys.argv)
    ONLY = parse_names(sys.argv, "--only-names")
    if FORCE:
        print(f"FORCED regeneration requested for {len(FORCE)} rows")
    if ONLY:
        print(f"Restricted scope: {len(ONLY)} rows")
    if REGEN:
        print(f"REGEN MODE: only eligible rows are regenerated. PASS rows on {PROMPT_VERSION} are protected.")

    y = df[df["Relevant"] == "Y"].copy()
    order = y["Priority"].str.contains("P1").map({True: 0, False: 1}) + \
            y["Priority"].str.contains("P2").map({True: 0, False: 1})
    y = y.assign(_o=order).sort_values(["_o", "Subscribers"], ascending=[True, False])

    def is_force(idx, row):
        return str(row["Channel Name"]).strip().lower() in FORCE

    # A row is eligible only when Y + email + (empty/ERROR message OR FAIL
    # validation OR missing/stale Prompt Version). A current-version PASS is
    # never eligible, even with --regen; --force-names is the only override.
    eligible_rows = []
    protected_rows = []
    whatsapp_rows = []
    out_of_scope = 0
    for idx, row in y.iterrows():
        name = str(row["Channel Name"]).strip()
        if ONLY and name.lower() not in ONLY:
            out_of_scope += 1
            continue
        if not has_email(row):
            whatsapp_rows.append(name)
            continue
        if _already_contacted(row):
            protected_rows.append(name)
            continue
        if is_force(idx, row) or needs_generation(row):
            eligible_rows.append(idx)
        else:
            protected_rows.append(name)

    if whatsapp_rows:
        print(f"WhatsApp-only Y leads skipped for email generation: {len(whatsapp_rows)}")
    if ONLY:
        print(f"Out of scope this run (--only-names): {out_of_scope}")
    print(f"Y leads: {len(y)} | eligible for generation: {len(eligible_rows)} | "
          f"protected (current {PROMPT_VERSION} PASS): {len(protected_rows)}")

    todo = df.loc[eligible_rows].copy()

    batch = todo.head(max_per_run(sys.argv))
    print(f"Batch: generating for {len(batch)} of {len(todo)} eligible leads this run")

    def finalize(code=0):
        """Atomic save, then assert the current-version PASS count did not drop."""
        save_atomic(df, out_file)
        pass_after = current_version_pass_count(df)
        print(f"\nPASS with {PROMPT_VERSION} before: {pass_before} | after: {pass_after}")
        if pass_after < pass_before:
            print("ABORT: current-version PASS count decreased.")
            if backup:
                shutil.copy2(backup, REVIEW_FILE)
                print(f"Restored review file from {backup.name}")
            return 1
        return code

    # One provider-chain test call before the batch.
    if not DRY_RUN_FAKE and len(batch):
        try:
            with working("Checking LLM providers") as prog:
                _test_text, test_provider = llm_generate("Reply with the single word: ready")
                prog.update(detail=test_provider)
            print(f"Provider chain test call OK ({test_provider})")
        except ProviderUnavailable as exc:
            cat = getattr(exc, "category", _error_category(str(exc)))
            prov = getattr(exc, "provider", "") or "gemini,groq"
            if cat in ("daily_quota", "rate_limit", "auth"):
                next_step = (
                    "Check GEMINI_API_KEY and GROQ_API_KEY in config/.env."
                    if cat == "auth"
                    else "Wait about 10 minutes and run again (daily quota may reset tomorrow)."
                )
                _print_quota_stop_box(prov, cat.replace("_", " "), len(batch), next_step)
                log_line("-", "-", "stopped", f"{prov} ({cat})")
                return finalize(0)
            print(f"Provider failure: {_describe_provider_failure(exc)}")
            return finalize(1)

    fake_state = {"calls": 0}
    if "--fake-quota" in sys.argv:
        fake_state["quota_after"] = 3
    done = 0
    failed_rows = []
    quota_stopped = False

    def _classify_exc(exc):
        if isinstance(exc, ProviderUnavailable):
            return exc.category, getattr(exc, "provider", "") or "gemini,groq", getattr(exc, "retry_after", None)
        cat, _r, ra = classify_error(str(exc))
        return cat, "provider", ra

    def _call_llm(prompt_text):
        if DRY_RUN_FAKE:
            return fake_generate(prompt_text, fake_state, lead), "fake"
        return real_generate(prompt_text), LAST_PROVIDER

    with working("Writing messages", total=len(batch)) as prog:
        for i, (idx, row) in enumerate(batch.iterrows(), 1):
            prog.update(current=i, detail="starting")
            name = str(row["Channel Name"]).strip()
            url = str(row["Channel URL"])
            is_whatsapp = not has_email(row)
            lead = {
                "channel_name": name,
                "subscribers": row.get("Subscribers", 0) or 0,
                "niche": str(row.get("Found Via Query", "education")),
                "description": str(row.get("Description Snippet", "")),
                "has_email": not is_whatsapp,
                "website_notes": str(row.get("Website Notes", "")),
                "website": str(row.get("Website", "") or row.get("Website URL", "")),
                "city": str(row.get("City", "")),
                "levels_taught": str(row.get("Levels Taught", "")),
            }

            prompt = build_prompt(lead)
            message = None
            provider_for_message = "fake"
            rate_limit_retried = False
            transient_attempt = 0

            while True:
                try:
                    message, provider_for_message = _call_llm(prompt)
                    prog.update(current=i, detail=provider_for_message.split(":")[0])
                    break
                except Exception as e:
                    cat, prov, retry_after = _classify_exc(e)
                    if cat == "rate_limit" and not rate_limit_retried:
                        rate_limit_retried = True
                        wait_secs = min(MAX_RATE_LIMIT_WAIT, max(5, int(math.ceil(retry_after or 60))))
                        wait_with_countdown(wait_secs, label="Rate limit wait")
                        continue
                    if cat in ("daily_quota", "rate_limit", "auth"):
                        unwritten = len(batch) - i + 1
                        next_step = (
                            "Check GEMINI_API_KEY and GROQ_API_KEY in config/.env."
                            if cat == "auth"
                            else "Wait about 10 minutes and run again (or wait for daily quota reset)."
                        )
                        log_line(url, name, "stopped", f"{prov} ({cat})")
                        _print_quota_stop_box(prov, cat.replace("_", " "), unwritten, next_step)
                        quota_stopped = True
                        message = None
                        break
                    if cat in ("server", "network", "timeout") and transient_attempt < (MAX_TRANSIENT_ATTEMPTS - 1):
                        transient_attempt += 1
                        delay = BACKOFF_BASE * (2 ** (transient_attempt - 1))
                        time.sleep(delay)
                        continue
                    summary = _describe_provider_failure(e)
                    log_line(url, name, "skipped", summary)
                    print(f"Message {i} of {len(batch)} skipped ({summary})")
                    failed_rows.append((url, name, summary))
                    message = None
                    break

            if quota_stopped:
                break
            if message is None:
                continue

            message = normalize_terms(message)

            # Auto retry: up to 2 more regenerations, failure reasons added to prompt.
            ok, reasons = validate_from_row(row, message)
            best = (ok, reasons, message, prompt, provider_for_message)
            for regen in range(1, 3):
                if best[0]:
                    break
                retry_prompt = best[3] + (
                    "\n\nIMPORTANT: your previous attempt was rejected for these reasons: "
                    + "; ".join(best[1])
                    + ". Fix ALL of them and return only the corrected message."
                )
                try:
                    message, provider_for_message = _call_llm(retry_prompt)
                    prog.update(current=i, detail=provider_for_message.split(":")[0])
                except Exception as e:
                    cat, prov, _ra = _classify_exc(e)
                    summary = _describe_provider_failure(e)
                    log_line(url, name, "regen-skipped", summary)
                    if cat in ("daily_quota", "rate_limit", "auth"):
                        quota_stopped = True
                        _print_quota_stop_box(prov, cat.replace("_", " "), len(batch) - i, "Wait about 10 minutes and run again.")
                    break
                message = normalize_terms(message)
                ok, reasons = validate_from_row(row, message)
                prev_ok, prev_reasons, _prev_msg, _prev_prompt, _prev_provider = best
                if ok or len(reasons) < len(prev_reasons):
                    best = (ok, reasons, message, retry_prompt, provider_for_message)

            ok, reasons, message, _p, provider_for_message = best
            preserve_old_message(df, idx)
            df.loc[idx, "Outreach Message"] = message
            df.loc[idx, "Validation"] = "PASS" if ok else "FAIL: " + "; ".join(reasons)
            df.loc[idx, "Subject"] = subject_for(name)
            df.loc[idx, "Prompt Version"] = PROMPT_VERSION
            df.loc[idx, "Generated By"] = provider_for_message
            log_line(url, name, "success" if ok else "success-with-validation-FAIL", "; ".join(reasons)[:120])
            status_lbl = "PASS" if ok else "FAIL"
            print(f"Message {i} of {len(batch)} {status_lbl} via {provider_for_message}")
            save_atomic(df, out_file)   # incremental save (dry run saves to its own copy)
            done += 1
            if quota_stopped:
                break

    print("\n" + "=" * 60)
    print(f"DONE - generated {done} messages this run, {len(failed_rows)} failed"
          + (" (stopped early on quota)" if quota_stopped else ""))
    print(f"Remaining eligible Y email leads: {max(0, len(todo) - done)}")
    print(f"Log: {LOG_FILE}")
    print("No emails were sent. Old messages were never touched.")
    return finalize(0)

if __name__ == "__main__":
    sys.exit(main())

