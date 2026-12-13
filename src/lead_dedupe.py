"""Shared conservative identity deduplication for lead candidates."""
import json
import os
import re
from urllib.parse import urlparse

import pandas as pd

from paths import CONFIG_FILE, DATA_DIR, LOG_DIR

SHARED_HOSTS = {
    "gmail", "yahoo", "hotmail", "outlook", "live", "icloud", "facebook",
    "instagram", "google", "wa.me", "linktr.ee", "youtube", "linkedin",
}


def _add_domain_key(keys, host):
    host = (host or "").lower().removeprefix("www.").rstrip(".")
    if not host:
        return
    service = host.split(".")[0]
    if host in SHARED_HOSTS or service in SHARED_HOSTS:
        return
    keys.add("domain:" + host)


def identity_keys(row):
    """Return exact email/phone/name and non-shared domain identity keys."""
    keys = set()
    email_value = row.get("Email", "")
    email = "" if pd.isna(email_value) else str(email_value).strip().casefold()
    if "@" in email:
        keys.add("email:" + email)
        _add_domain_key(keys, email.rsplit("@", 1)[1])
    for field in ("Website", "Website URL"):
        raw_value = row.get(field, "")
        value = "" if pd.isna(raw_value) else str(raw_value).strip()
        if value:
            host = urlparse(value if "://" in value else "https://" + value).hostname
            if host:
                _add_domain_key(keys, host)
    phone_value = row.get("Phone", "")
    if pd.isna(phone_value) or not str(phone_value).strip():
        phone_value = row.get("Phone Number", "")
    phone = re.sub(r"\D", "", "" if pd.isna(phone_value) else str(phone_value))
    if len(phone) >= 7:
        keys.add("phone:" + phone)
    name_value = row.get("Channel Name", "")
    name = re.sub(r"[^a-z0-9]", "", "" if pd.isna(name_value) else str(name_value).casefold())
    if len(name) >= 4:
        keys.add("name:" + name)
    return keys


def has_value(value):
    """Treat pandas NaN and textual empty markers as blank contact fields."""
    return not pd.isna(value) and str(value).strip().casefold() not in {"", "nan", "none"}


def own_addresses():
    addresses = {"menttis.ai@gmail.com"}
    try:
        cfg = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        addresses.add(str(cfg.get("test_recipient", "")).strip().casefold())
    except (OSError, ValueError) as exc:
        print(f"History sender configuration warning ({type(exc).__name__})")
    addresses.update(str(os.environ.get(key, "")).strip().casefold()
                     for key in ("GMAIL_SMTP_LOGIN", "SMTP_LOGIN"))
    return {address for address in addresses if address}


def history_keys():
    keys = set()
    ignored_addresses = own_addresses()
    email_re = re.compile(r"[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}", re.I)
    phone_re = re.compile(r"(?<!\d)(?:\+?\d[\d ()-]{7,}\d)(?!\d)")
    for path in LOG_DIR.glob("*.txt"):
        try:
            lines = path.read_text(encoding="utf-8", errors="ignore").splitlines()
        except OSError as exc:
            print(f"History log warning for {path.name} ({type(exc).__name__})")
            continue
        for line in lines:
            if path.name == "send_log.txt" and not ("mode=LIVE" in line and "| sent |" in line):
                continue
            if path.name != "send_log.txt":
                first = line.split("|", 1)[0].strip()
                normalized = re.sub(r"[^a-z0-9]", "", first.casefold())
                if len(normalized) >= 4:
                    keys.add("name:" + normalized)
            for raw_email in email_re.findall(line):
                email = raw_email.casefold()
                if email in ignored_addresses:
                    continue
                keys.add("email:" + email)
                _add_domain_key(keys, email.rsplit("@", 1)[1])
            for phone in phone_re.findall(line):
                digits = re.sub(r"\D", "", phone)
                if len(digits) >= 7:
                    keys.add("phone:" + digits)
    for path in (DATA_DIR / "leads").glob("*.xlsx"):
        try:
            book = pd.read_excel(path)
            for _, row in book.iterrows():
                candidate = row.copy()
                raw_email = candidate.get("Email", "")
                if has_value(raw_email) and str(raw_email).strip().casefold() in ignored_addresses:
                    candidate["Email"] = ""
                keys.update(identity_keys(candidate))
        except Exception as exc:
            print(f"History workbook warning for {path.name} ({type(exc).__name__})")
    return keys


def keep_new_rows(new_df, existing_df=None):
    seen = history_keys()
    if existing_df is not None:
        for _, row in existing_df.iterrows():
            seen.update(identity_keys(row))
    kept = []
    for idx, row in new_df.iterrows():
        keys = identity_keys(row)
        if keys and keys & seen:
            continue
        kept.append(idx)
        seen.update(keys)
    return new_df.loc[kept].copy()
