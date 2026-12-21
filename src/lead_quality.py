"""
Build the review workbook from qualified local candidates with
Relevant (Y/N), Relevance Reason and Review Flag columns.

Rules:
- NEVER modifies mentis_leads.xlsx or mentis_leads_with_messages.xlsx.
- Relevance comes from education level, Pakistan location, and hard excludes.
- Unclear rows remain pending; URL-keyed manual overrides may set Y or N.
- Duplicate identities are suppressed across email, domain, phone, and name.
- Routing: any lead with both Email and WhatsApp gets Send Via = Email.
- Existing valid messages are carried over keyed by Channel URL, so the
  17 already-written messages are never regenerated.
"""
import sys
import json
import re
import os
import shutil
import time
import warnings

warnings.filterwarnings("ignore", category=FutureWarning)
warnings.filterwarnings("ignore", category=DeprecationWarning)

import pandas as pd

if sys.platform == "win32":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

from paths import (LEADS_FILE as SOURCE_FILE, MESSAGES_FILE, REVIEW_FILE, DRYRUN_FILE, BACKUP_DIR, CONFIG_FILE, CONFIG_DIR, DO_NOT_CONTACT_FILE, ALREADY_CONTACTED_FILE, SEND_LOG_FILE)
from lead_dedupe import identity_keys, own_addresses
from progress import working

OUTPUT_FILE = DRYRUN_FILE if "--fake" in sys.argv else REVIEW_FILE
OVERRIDE_FILE = CONFIG_DIR / "lead_overrides.json"
LEVEL_PATTERNS = (("O/A Level", r"\bo\s*/\s*a\s*[- ]?\s*levels?\b"),
                  ("O Level", r"\bo\s*[- ]?\s*levels?\b"),
                  ("A Level", r"\ba\s*[- /]?\s*levels?\b"),
                  ("IGCSE", r"\bigcse\b"),
                  ("CAIE", r"\bcaie\b"),
                  ("Matric", r"\bmatric(?:ulation)?\b"),
                  ("FSc", r"\bf\s*\.?\s*sc\.?\b"),
                  ("Intermediate", r"\bintermediate\b"),
                  ("Cambridge", r"\bcambridge\b"))
TARGET_LEVEL_LABELS = {"O/A Level", "O Level", "A Level", "IGCSE", "CAIE", "Matric", "FSc", "Cambridge"}
TEST_PREP_EXCLUDE_RE = re.compile(r"\b(?:ielts|pte|oet|sat)\b", re.I)
EXCLUDE_TERMS = ("news", "jobs", "job updates", "vlog", "vlogger", "scholarships", "giveaway")

def _text(row, *columns):
    return " ".join("" if pd.isna(row.get(c)) else str(row.get(c, ""))
                    for c in columns if c in row).casefold()

def _quality(row, cities):
    text = _text(row, *row.index)
    try:
        subscribers = int(float(row.get("Subscribers", 0) or 0))
    except (TypeError, ValueError):
        subscribers = 0
    if subscribers > 100000:
        return "N", "Creator exceeds 100,000 subscribers"
    level_hits = [label for label, pattern in LEVEL_PATTERNS if re.search(pattern, text, re.I)]
    has_target_level = any(label in TARGET_LEVEL_LABELS for label in level_hits)
    if any(term in text for term in EXCLUDE_TERMS):
        return "N", "Excluded content category"
    if TEST_PREP_EXCLUDE_RE.search(text) and not has_target_level:
        return "N", "Excluded content category"
    country_value = row.get("Country", "")
    country = "" if pd.isna(country_value) else str(country_value).strip().casefold()
    if country and country not in {"pk", "pakistan"}:
        return "N", "Outside Pakistan target market"
    if any(x in text for x in ("india", "indian", "bangladesh", "bangladeshi")):
        return "N", "Foreign channel or business"
    location_hits = [str(city) for city in cities if re.search(
        r"(?<![a-z])" + re.escape(str(city)) + r"(?![a-z])", text, re.I)]
    pakistan = bool(location_hits) and country in {"pk", "pakistan", ""}
    education = any(term in text for term in ("academy", "academies", "coaching", "tutor", "tuition", "teacher", "school", "teaching", "classes"))
    if level_hits and pakistan and education:
        where = ", ".join(location_hits) if location_hits else "Pakistan"
        return "Y", f"Teaches {', '.join(level_hits)} in {where}"
    if education or level_hits:
        return "?", "Education level or Pakistani location needs manual review"
    return "N", "No target academic teaching signal"

def _load_overrides():
    try:
        raw = json.loads(OVERRIDE_FILE.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except (OSError, json.JSONDecodeError) as exc:
        print(f"Lead overrides warning ({type(exc).__name__})")
        return {}


def _without_automatic_duplicate_flag(value):
    parts = [part.strip() for part in ("" if pd.isna(value) else str(value)).split(";")]
    kept = []
    skip_detail = False
    for part in parts:
        if "DUPLICATE OR CONTACTED IDENTITY" in part:
            skip_detail = True
            continue
        if skip_detail and part.startswith("suppressed by prior history"):
            skip_detail = False
            continue
        skip_detail = False
        if part:
            kept.append(part)
    return "; ".join(kept)

def _history_keys():
    keys=set()
    ignored_addresses = own_addresses()
    for path in (DO_NOT_CONTACT_FILE, ALREADY_CONTACTED_FILE, SEND_LOG_FILE):
        try: lines=path.read_text(encoding="utf-8",errors="ignore").splitlines()
        except OSError as exc:
            print(f"History log warning for {path.name} ({type(exc).__name__})")
            continue
        for line in lines:
            if path.name == "send_log.txt" and not ("mode=LIVE" in line and "| sent |" in line):
                continue
            if path.name != "send_log.txt":
                first=line.split("|",1)[0].strip()
                if not ("@" in first and first.casefold() in ignored_addresses):
                    normalized=re.sub(r"[^a-z0-9]", "", first.casefold())
                    if len(normalized)>=4: keys.add("name:"+normalized)
            for email in re.findall(r"[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}",line,re.I):
                email=email.casefold()
                if email in ignored_addresses:
                    continue
                keys.update(identity_keys({"Email": email}))
    return keys


def main():
    df = pd.read_excel(SOURCE_FILE)
    df["Relevant"] = ""
    df["Relevance Reason"] = ""
    df["Review Flag"] = ""
    df["Manual Clear"] = ""
    try:
        cfg = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        print(f"Lead quality configuration warning ({type(exc).__name__})")
        cfg = {}
    cities = cfg.get("cities", ["Islamabad", "Rawalpindi", "Lahore", "Karachi"])
    llm_limit = max(0, int(cfg.get("llm_unclear_limit", 10)))
    llm_attempts = 0
    overrides = _load_overrides()
    with working("Filtering leads", total=len(df)) as prog:
        for i, row in df.iterrows():
            prog.update(current=i + 1)
            verdict, reason = _quality(row, cities)
            if verdict == "?" and "--no-llm" not in sys.argv and llm_attempts < llm_limit:
                llm_attempts += 1
                prog.update(current=i + 1, detail=f"AI review {llm_attempts}/{llm_limit}")
                try:
                    from llm_client import generate
                    snippet = str(row.get("Description Snippet", "") or "")[:800]
                    prompt = ("Classify whether this public lead is a Pakistani academy, coaching centre, or tutor teaching O level, A level, Matric, or FSc. Exclude IELTS-only, news, jobs, vloggers, foreign entities, and creators over 100000 subscribers. Reply only JSON with Relevant Y, N, or ? and a short reason.\n"
                              f"Name: {str(row.get('Channel Name',''))[:120]}\nCountry: {row.get('Country','')}\nCity: {row.get('City','')}\nDescription: {snippet}")
                    response, _provider = generate(prompt)
                    match = re.search(r"\{.*?\}", response, re.S)
                    if match:
                        result = json.loads(match.group(0))
                        llm_verdict = str(result.get("Relevant", "?")).upper()
                        if llm_verdict in {"Y", "N"}:
                            verdict = llm_verdict
                            reason = "AI review: " + str(result.get("reason", "unclear case"))[:180]
                except Exception as exc:
                    print(f"AI quality fallback ({type(exc).__name__}) for row {i}")
            override = overrides.get(str(row.get("Channel URL", "")).strip(), {})
            if isinstance(override, dict) and str(override.get("Relevant", "")).upper() in {"Y", "N"}:
                verdict = str(override["Relevant"]).upper()
                reason = "Manual override" + (": " + str(override.get("reason", "")).strip() if override.get("reason") else "")
            df.loc[i, "Relevant"] = verdict
            df.loc[i, "Relevance Reason"] = reason

    # --- Review flags -------------------------------------------------
    # Suspicious email spelling is held for manual review and never auto-corrected.
    typo_mask = df["Email"].fillna("").astype(str).str.contains(r"@(?:gmil|gamil|gmaul|gmal)\.", case=False, regex=True)
    for i in df[typo_mask].index:
        df.loc[i, "Review Flag"] = "EMAIL TYPO: looks like gmail.com misspelled, manual review required"


    # Dedupe against prior contact history and within this source by all available identities.
    seen = _history_keys()
    for i, row in df.iterrows():
        keys = identity_keys(row)
        if keys & seen:
            flag = "DUPLICATE OR CONTACTED IDENTITY; suppressed by prior history or an earlier row"
            existing = str(df.loc[i, "Review Flag"] or "").strip()
            df.loc[i, "Review Flag"] = (existing + "; " if existing else "") + flag
            df.loc[i, "Relevant"] = "N"
            df.loc[i, "Relevance Reason"] = "Identity matches existing contact history or a duplicate"
        seen.update(keys)

    # --- Email label cleanup (review file only) ------------------------
    # Cells like "Email-name@gmail.com" or "Contact: name@site.com" are not
    # addresses. The label is stripped mechanically; the address itself is
    # never guessed. Anything still invalid afterwards is flagged and left
    # alone, and the sender refuses label flagged cells.
    from validate_message import label_prefix, clean_email, EMAIL_RE
    fixed = []
    for i in df.index:
        raw = "" if pd.isna(df.at[i, "Email"]) else str(df.at[i, "Email"]).strip()
        prefix = label_prefix(raw)
        if not prefix:
            continue
        cleaned = clean_email(raw)
        name = str(df.at[i, "Channel Name"]).strip()
        if EMAIL_RE.match(cleaned):
            df.at[i, "Email"] = cleaned
            fixed.append((name, raw, cleaned))
        else:
            df.at[i, "Review Flag"] = (str(df.at[i, "Review Flag"]).strip() + "; " if df.at[i, "Review Flag"] else "") \
                + f"EMAIL LABEL: {prefix!r} prefix, no clean address could be read"
    msg_by_url = {}
    raw_by_url = {}
    version_by_url = {}
    provider_by_url = {}
    sources = []
    if REVIEW_FILE.exists():
        sources.append((REVIEW_FILE, "review (newest)"))
    if MESSAGES_FILE.exists():
        sources.append((MESSAGES_FILE, "messages (older)"))
    for f, label in reversed(sources):
        try:
            prev = pd.read_excel(f)
            if f == REVIEW_FILE:
                for col in ("Manual Clear",):
                    if col in prev.columns:
                        old_values = dict(zip(prev["Channel URL"].astype(str), prev[col]))
                        df[col] = df["Channel URL"].astype(str).map(old_values).fillna("")
                # Preserve owner-edited review holds and flags by stable URL.
                for col in ("Review Flag",):
                    if col in prev.columns:
                        old_flags = dict(zip(prev["Channel URL"].astype(str), prev[col]))
                        for i, u in enumerate(df["Channel URL"].astype(str)):
                            old_flag = old_flags.get(u, "")
                            flag = "" if pd.isna(old_flag) else _without_automatic_duplicate_flag(old_flag)
                            if flag:
                                current = _without_automatic_duplicate_flag(df.loc[i, col])
                                df.loc[i, col] = "; ".join(x for x in (current, flag) if x)
            for _, r in prev.iterrows():
                m = "" if pd.isna(r.get("Outreach Message", "")) else str(r["Outreach Message"]).strip()
                u = str(r.get("Channel URL", ""))
                if m and not m.startswith("[ERROR"):
                    msg_by_url[u] = (m, str(r.get("Send Via", "")))
                    provider = str(r.get("Generated By", "") or "").strip()
                    if provider and provider.lower() != "nan":
                        provider_by_url[u] = provider
                    v = str(r.get("Prompt Version", "") or "").strip()
                    if v and v.lower() != "nan":
                        version_by_url[u] = v
                if m:
                    raw_by_url[u] = m
        except Exception as e:
            print(f"Note: could not read {f.name} ({type(e).__name__})")
    matched = df["Channel URL"].astype(str).map(lambda u: u in msg_by_url)
    # Old Message preserves EVERY original value (valid or error) and is
    # never overwritten later. Outreach Message starts from valid ones only.
    df["Old Message"] = df["Channel URL"].astype(str).map(raw_by_url).fillna("")
    df["Outreach Message"] = [msg_by_url.get(u, ("", ""))[0] for u in df["Channel URL"].astype(str)]
    df["Send Via"] = [msg_by_url.get(u, ("", ""))[1] for u in df["Channel URL"].astype(str)]
    # The prompt version that produced each carried message must survive the
    # rebuild, otherwise approved messages would look stale and become eligible.
    df["Prompt Version"] = df["Channel URL"].astype(str).map(version_by_url).fillna("")
    df["Generated By"] = df["Channel URL"].astype(str).map(provider_by_url).fillna("")
    print(f"Carried over {int(matched.sum())} existing valid messages (keyed by Channel URL)")
    print(f"Preserved {int((df['Old Message'].fillna('').astype(str).str.strip() != '').sum())} old messages (valid and error) in Old Message column")

    # --- Routing fix: both email and WhatsApp -> Send Via = Email ------
    has_em = df["Email"].fillna("").astype(str).str.strip() != ""
    has_wa = df["WhatsApp"].fillna("").astype(str).str.strip() != ""
    both = has_em & has_wa
    df.loc[both, "Send Via"] = "Email"
    print(f"Routing fix: {int(both.sum())} leads with both email and WhatsApp set to Send Via = Email")
    # --- Priority: small and mid academies/tutors first, >1M subs last ---
    def priority(subs):
        try:
            subs = int(subs)
        except (ValueError, TypeError):
            subs = 0
        if subs < 50000:
            return "P1 (small/mid, contact first)"
        if subs < 1000000:
            return "P2 (mid/large)"
        return "P3 (over 1M subs, last)"
    df["Priority"] = df["Subscribers"].map(priority)

    # Always recalculate validation after carrying messages into the working
    # file so filters, status, and sending all see the current rules.
    from validate_message import validate_from_row
    df["Validation"] = [
        ("PASS" if validate_from_row(row, str(row.get("Outreach Message", "")).strip())[0]
         else "FAIL: " + "; ".join(validate_from_row(row, str(row.get("Outreach Message", "")).strip())[1]))
        if str(row.get("Outreach Message", "")).strip() else ""
        for _, row in df.iterrows()
    ]

    # Preserve WhatsApp digest tracking columns safely across rebuilds.
    from whatsapp_digest import WHATSAPP_COLUMNS, ensure_whatsapp_columns
    ensure_whatsapp_columns(df)
    if REVIEW_FILE.exists():
        try:
            prev_wa = pd.read_excel(REVIEW_FILE)
            for col in WHATSAPP_COLUMNS:
                if col in prev_wa.columns:
                    old_wa = dict(zip(prev_wa["Channel URL"].astype(str), prev_wa[col]))
                    for i, u in enumerate(df["Channel URL"].astype(str)):
                        val = old_wa.get(u, "")
                        if not pd.isna(val) and str(val).strip().lower() not in ("", "nan", "none"):
                            if col == "raw_phone" and str(df.at[i, col]).strip():
                                continue
                            df.at[i, col] = str(val).strip()
        except Exception as e:
            print(f"Note: could not carry WhatsApp tracking columns ({type(e).__name__})")

    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    if OUTPUT_FILE.exists():
        backup=BACKUP_DIR/f"{OUTPUT_FILE.stem}_before_quality_{time.strftime('%Y%m%d_%H%M%S')}.xlsx"
        shutil.copy2(OUTPUT_FILE,backup)
    tmp=OUTPUT_FILE.with_name(OUTPUT_FILE.name+".tmp.xlsx")
    df.to_excel(tmp,index=False)
    os.replace(tmp,OUTPUT_FILE)

    # --- Summary -------------------------------------------------------
    print(f"\nSaved: {OUTPUT_FILE.name} ({len(df)} rows, source file untouched)")
    y = df[(df["Relevant"] == "Y") & (has_em)]
    print(f"Relevant Y with email: {len(y)}")
    print(f"Relevant N: {int((df['Relevant'] == 'N').sum())}")
    print(f"Relevance counts: Y={int((df['Relevant'] == 'Y').sum())} "
          f"N={int((df['Relevant'] == 'N').sum())} "
          f"?={int((df['Relevant'] == '?').sum())}")
    unknown = df[df["Relevant"] == "?"]
    if len(unknown):
        print(f"Rows needing a manual verdict: {len(unknown)}")
    flagged = df[df["Review Flag"] != ""]
    print(f"Review flags: {len(flagged)}")

    if fixed:
        print(f"\nEmail label cleanup in this review file only ({len(fixed)} cell(s)); values omitted")
    else:
        print("\nEmail label cleanup: no labelled email cells found.")


if __name__ == "__main__":
    # No input() here: this script runs as a child of run_pipeline.py, which
    # owns the pause at the end of the run.
    main()
