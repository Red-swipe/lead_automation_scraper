"""WhatsApp digest helper: Pakistani phone normalization, wa.me link builder,
short message generation/validation, HTML/plain-text digest builder, and safe
SMTP delivery.

Hard rules:
- No WhatsApp automation (no APIs, Selenium, Twilio, or bots). Only wa.me links
  that the owner taps manually.
- Reuses the existing Gemini/Groq failover chain in llm_client.py.
- Digest failures are logged and never stop or roll back sent emails.
"""
import html
import json
import os
import re
import smtplib
import ssl
import sys
import time
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path
from urllib.parse import quote

import pandas as pd
from dotenv import load_dotenv

from paths import (
    ALREADY_CONTACTED_FILE,
    CONFIG_FILE,
    DO_NOT_CONTACT_FILE,
    ENV_FILE,
    LOG_DIR,
    ROOT,
    SEND_LOG_FILE,
)
from lead_dedupe import identity_keys, own_addresses
from validate_message import DASH_CHARS, EMAIL_RE

load_dotenv(ENV_FILE)

DEFAULT_DIGEST_RECIPIENT = "asjadabbas008@gmail.com"
DEFAULT_DIGEST_MAX = 10
OUTPUTS_DIR = ROOT / "outputs"
PREVIEW_HTML_FILE = OUTPUTS_DIR / "whatsapp_digest_preview.html"
DIGEST_LOG_FILE = LOG_DIR / "whatsapp_digest.log"

WHATSAPP_COLUMNS = (
    "raw_phone",
    "whatsapp_number",
    "whatsapp_message",
    "whatsapp_link_sent_at",
    "whatsapp_status",
)

STATUS_LINK_READY = "link_ready"
STATUS_LINK_SENT = "link_sent_in_digest"
STATUS_NO_WHATSAPP = "no_whatsapp"

MAX_MESSAGE_CHARS = 450
_SPLIT_RE = re.compile(r"[,;/|\n]+")
_STRIP_PHONE_RE = re.compile(r"[\s().\-\u2010-\u2015\u2212+]")
_PLACEHOLDER_RE = re.compile(r"\bplaceholder\b", re.I)
_EMOJI_RE = re.compile(
    "[\U0001F300-\U0001FAFF\U00002600-\U000027BF\U0001F1E6-\U0001F1FF]"
)


def _clean_cell(value):
    if value is None:
        return ""
    try:
        if pd.isna(value):
            return ""
    except (TypeError, ValueError):
        pass
    text = str(value).strip()
    return "" if text.lower() in ("nan", "none") else text


def log_digest(event, detail="", console_msg=None):
    """Append full detail to data/logs/whatsapp_digest.log; print only safe summary to console."""
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    ts = time.strftime("%Y-%m-%d %H:%M:%S")
    line = f"{ts} | {event}" + (f" | {detail}" if detail else "")
    try:
        with DIGEST_LOG_FILE.open("a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass
    if console_msg:
        print(f"[whatsapp-digest] {console_msg}")
    elif event in ("sent", "skipped", "failed"):
        print(f"[whatsapp-digest] {event}" + (f": {detail}" if detail else ""))


def get_digest_recipient():
    return (os.environ.get("WHATSAPP_DIGEST_RECIPIENT") or "").strip() or DEFAULT_DIGEST_RECIPIENT


def get_digest_max():
    raw = (os.environ.get("WHATSAPP_DIGEST_MAX") or "").strip()
    if not raw:
        return DEFAULT_DIGEST_MAX
    try:
        return max(0, int(raw))
    except ValueError:
        return DEFAULT_DIGEST_MAX


def ensure_whatsapp_columns(df):
    """Safely add WhatsApp tracking columns with empty defaults; never drops data."""
    for col in WHATSAPP_COLUMNS:
        if col not in df.columns:
            df[col] = ""
        df[col] = df[col].fillna("").astype(str)
    return df


# ---------------------------------------------------------------------------
# 1. Phone normalization (Pakistan)
# ---------------------------------------------------------------------------
def normalize_pakistani_phone(raw_phone):
    """Normalize a Pakistani mobile number to 12 digits starting with 923.

    Returns (normalized_number_or_None, reason).
    Examples:
        03001234567       -> ("923001234567", "ok")
        +92 300 1234567   -> ("923001234567", "ok")
        0092300 1234567   -> ("923001234567", "ok")
        923001234567      -> ("923001234567", "ok")
        0511234567        -> (None, "landline or non-mobile")
    """
    raw = _clean_cell(raw_phone)
    if not raw:
        return None, "empty phone number"

    cleaned = _STRIP_PHONE_RE.sub("", raw)
    if not cleaned.isdigit():
        return None, "contains non-digit characters"

    if cleaned.startswith("0092"):
        cleaned = "92" + cleaned[4:]
    elif cleaned.startswith("0") and len(cleaned) == 11 and cleaned.startswith("03"):
        cleaned = "92" + cleaned[1:]
    elif len(cleaned) == 10 and cleaned.startswith("3"):
        cleaned = "92" + cleaned

    if len(cleaned) == 12 and cleaned.startswith("923"):
        return cleaned, "ok"

    if cleaned.startswith("92") and not cleaned.startswith("923"):
        return None, "landline or non-mobile"
    if cleaned.startswith("0") and not cleaned.startswith("03"):
        return None, "landline or non-mobile"
    return None, f"invalid Pakistani mobile ({len(cleaned)} digits)"


def _iter_phone_candidates(*sources):
    for src in sources:
        text = _clean_cell(src)
        if not text:
            continue
        for part in _SPLIT_RE.split(text):
            part = part.strip()
            if part:
                yield part


def pick_best_phone(site_phones=(), listing_phones=()):
    """Prefer a valid mobile found on the official site, then listing numbers.

    Returns (raw_phone, normalized_number_or_None, reason).
    """
    first_raw = ""
    first_reason = "no phone number found"

    for candidate in _iter_phone_candidates(*site_phones):
        if not first_raw:
            first_raw = candidate
        norm, reason = normalize_pakistani_phone(candidate)
        if norm:
            return candidate, norm, "ok (site)"
        if first_raw == candidate:
            first_reason = reason

    for candidate in _iter_phone_candidates(*listing_phones):
        if not first_raw:
            first_raw = candidate
        norm, reason = normalize_pakistani_phone(candidate)
        if norm:
            return candidate, norm, "ok (listing)"
        if first_raw == candidate:
            first_reason = reason

    return first_raw, None, first_reason


# ---------------------------------------------------------------------------
# 2. Link builder
# ---------------------------------------------------------------------------
def build_whatsapp_link(number, message):
    """Build a wa.me link with RFC 3986 percent-encoding (spaces -> %20)."""
    digits = _STRIP_PHONE_RE.sub("", str(number or ""))
    encoded = quote(str(message or ""), safe="")
    return f"https://wa.me/{digits}?text={encoded}"


# ---------------------------------------------------------------------------
# 3. Short WhatsApp message generation & validation
# ---------------------------------------------------------------------------
def _clean_name_for_message(name):
    text = _clean_cell(name)
    for ch in DASH_CHARS:
        text = text.replace(ch, " ")
    text = re.sub(r"[{}\[\]<>]", "", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text or "your academy"


def fallback_whatsapp_message(lead):
    """Safe code-written template with academy name filled in properly."""
    name = _clean_name_for_message(lead.get("channel_name") or lead.get("Channel Name") or "")
    msg = (
        f"Assalamualaikum, I came across {name} and wanted to reach out briefly. "
        "We build websites, AI automations and custom software at a low price for academies in Pakistan. "
        "Would you be open to a quick look?"
    )
    if len(msg) > MAX_MESSAGE_CHARS:
        msg = (
            "Assalamualaikum, we build websites, AI automations and custom software "
            "at a low price for academies in Pakistan. "
            "Would you be open to a quick look?"
        )
    return msg


def validate_whatsapp_message(message):
    """Validate a generated WhatsApp message. Returns (ok, reasons)."""
    reasons = []
    text = _clean_cell(message)
    if not text:
        return False, ["empty message"]
    if len(text) > MAX_MESSAGE_CHARS:
        reasons.append(f"too long ({len(text)} chars, max {MAX_MESSAGE_CHARS})")
    if not text.lower().startswith("assalamualaikum"):
        reasons.append("does not start with Assalamualaikum")
    if any(ch in text for ch in ("{", "}")):
        reasons.append("contains curly braces")
    if any(ch in text for ch in ("[", "]")):
        reasons.append("contains square brackets")
    if any(ch in text for ch in ("<", ">")):
        reasons.append("contains angle brackets")
    if _PLACEHOLDER_RE.search(text):
        reasons.append("contains the word placeholder")
    if any(ch in text for ch in DASH_CHARS):
        reasons.append("contains hyphen or dash")
    if len(_EMOJI_RE.findall(text)) > 1:
        reasons.append("too many emojis (max 1)")
    return len(reasons) == 0, reasons


def _build_whatsapp_prompt(lead, retry_reasons=None):
    name = _clean_name_for_message(lead.get("channel_name") or lead.get("Channel Name") or "")
    city = _clean_cell(lead.get("city") or lead.get("City") or "")
    levels = _clean_cell(lead.get("levels_taught") or lead.get("Levels Taught") or "")
    prompt = (
        "Write one short, casual, polite WhatsApp message for a Pakistani academy owner.\n"
        f"Academy name: {name}\n"
        f"City: {city}\n"
        f"Levels: {levels}\n\n"
        "Rules:\n"
        "1. Start with exactly: Assalamualaikum\n"
        "2. Mention the academy name naturally.\n"
        "3. Include one clear line saying we offer websites, AI automations and custom software at a low price for academies.\n"
        "4. End with a soft question asking if they would be open to a quick look.\n"
        "5. Maximum 450 characters total.\n"
        "6. Do NOT use any hyphens, dashes, curly braces, square brackets, angle brackets, or placeholders.\n"
        "7. At most one emoji (zero is also fine).\n"
        "8. Do not copy an email template; sound like a friendly human texting on WhatsApp.\n"
        "Return only the message text."
    )
    if retry_reasons:
        prompt += (
            "\n\nYour previous attempt was rejected for: "
            + "; ".join(retry_reasons)
            + ". Fix all issues and return only the message text."
        )
    return prompt


def generate_whatsapp_message(lead, llm_fn=None, fake=False):
    """Generate and validate a short WhatsApp message.

    Returns (message, provider_label). Uses fallback template on failure or
    repeated validation failure.
    """
    name = _clean_name_for_message(lead.get("channel_name") or lead.get("Channel Name") or "")
    if fake:
        msg = fallback_whatsapp_message(lead)
        log_digest("message", f"{name} -> fallback (fake/dry-run)")
        return msg, "fallback"

    if llm_fn is None:
        from llm_client import generate as llm_generate
        llm_fn = llm_generate

    retry_reasons = None
    for attempt in (1, 2):
        prompt = _build_whatsapp_prompt(lead, retry_reasons=retry_reasons)
        try:
            text, provider = llm_fn(prompt)
            text = _clean_cell(text)
        except Exception as exc:
            log_digest("message_error", f"{name} attempt {attempt} failed ({type(exc).__name__})")
            break

        if not text:
            log_digest("message_error", f"{name} attempt {attempt} returned empty")
            break

        ok, reasons = validate_whatsapp_message(text)
        if ok:
            log_digest("message", f"{name} -> {provider}")
            return text, provider

        retry_reasons = reasons
        log_digest("message_retry", f"{name} attempt {attempt} rejected ({'; '.join(reasons)})")

    msg = fallback_whatsapp_message(lead)
    log_digest("message", f"{name} -> fallback")
    return msg, "fallback"


# ---------------------------------------------------------------------------
# 4. Digest email formatting (HTML + plain text)
# ---------------------------------------------------------------------------
def build_digest_subject(run_date_str, lead_count):
    label = "lead" if lead_count == 1 else "leads"
    return f"WhatsApp links, {run_date_str}, {lead_count} {label}"


def _build_ready_rows_html(ready_leads):
    rows = []
    for idx, lead in enumerate(ready_leads, 1):
        name = html.escape(_clean_cell(lead.get("name")))
        city = html.escape(_clean_cell(lead.get("city")) or "—")
        email_status = html.escape(_clean_cell(lead.get("email_status")) or "Not emailed")
        message = html.escape(_clean_cell(lead.get("whatsapp_message")))
        number = html.escape(_clean_cell(lead.get("whatsapp_number")))
        link = html.escape(_clean_cell(lead.get("whatsapp_link")), quote=True)
        bg = "#ffffff" if idx % 2 else "#f9fafb"
        rows.append(
            f'<tr style="background-color:{bg};border-bottom:1px solid #e5e7eb;">'
            f'<td style="padding:10px 6px;font-size:13px;color:#111827;vertical-align:top;">{idx}</td>'
            f'<td style="padding:10px 6px;font-size:13px;color:#111827;vertical-align:top;">'
            f'<div style="font-weight:bold;color:#111827;">{name}</div>'
            f'<div style="font-size:11px;color:#6b7280;margin-top:2px;">{number}</div>'
            f'<div style="font-size:12px;color:#666666;margin-top:6px;line-height:1.4;">{message}</div>'
            f'</td>'
            f'<td style="padding:10px 6px;font-size:12px;color:#374151;vertical-align:top;">{city}</td>'
            f'<td style="padding:10px 6px;font-size:12px;color:#374151;vertical-align:top;">{email_status}</td>'
            f'<td style="padding:10px 6px;vertical-align:top;text-align:center;">'
            f'<a href="{link}" style="display:inline-block;background-color:#25D366;color:#ffffff;'
            f'text-decoration:none;font-size:13px;font-weight:bold;padding:12px 14px;'
            f'border-radius:6px;white-space:nowrap;">Open WhatsApp</a>'
            f'</td>'
            f'</tr>'
        )
    return "\n".join(rows)


def _build_manual_rows_html(manual_leads):
    rows = []
    for idx, lead in enumerate(manual_leads, 1):
        name = html.escape(_clean_cell(lead.get("name")))
        city = html.escape(_clean_cell(lead.get("city")) or "—")
        raw_phone = html.escape(_clean_cell(lead.get("raw_phone")) or "None")
        reason = html.escape(_clean_cell(lead.get("reason")) or "No valid WhatsApp number")
        bg = "#ffffff" if idx % 2 else "#f9fafb"
        rows.append(
            f'<tr style="background-color:{bg};border-bottom:1px solid #e5e7eb;">'
            f'<td style="padding:8px 6px;font-size:12px;color:#111827;vertical-align:top;">{idx}</td>'
            f'<td style="padding:8px 6px;font-size:12px;color:#111827;vertical-align:top;">'
            f'<div style="font-weight:bold;">{name}</div>'
            f'<div style="font-size:11px;color:#6b7280;">{reason}</div>'
            f'</td>'
            f'<td style="padding:8px 6px;font-size:12px;color:#374151;vertical-align:top;">{city}</td>'
            f'<td style="padding:8px 6px;font-size:12px;color:#374151;vertical-align:top;">{raw_phone}</td>'
            f'</tr>'
        )
    return "\n".join(rows)


def _is_whatsapp_only_lead(lead):
    section = _clean_cell(lead.get("section")).lower()
    if section:
        return section == "whatsapp_only"
    return _clean_cell(lead.get("email_status")).lower().startswith("whatsapp")


def _build_ready_table_html(leads):
    rows = _build_ready_rows_html(leads)
    return (
        '<table width="100%" cellpadding="0" cellspacing="0" border="0" '
        'style="width:100%;border-collapse:collapse;border:1px solid #e5e7eb;background-color:#ffffff;">'
        '<thead><tr style="background-color:#f3f4f6;text-align:left;">'
        '<th style="padding:10px 6px;font-size:12px;color:#374151;border-bottom:1px solid #d1d5db;">Number</th>'
        '<th style="padding:10px 6px;font-size:12px;color:#374151;border-bottom:1px solid #d1d5db;">Academy</th>'
        '<th style="padding:10px 6px;font-size:12px;color:#374151;border-bottom:1px solid #d1d5db;">City</th>'
        '<th style="padding:10px 6px;font-size:12px;color:#374151;border-bottom:1px solid #d1d5db;">Email status</th>'
        '<th style="padding:10px 6px;font-size:12px;color:#374151;border-bottom:1px solid #d1d5db;text-align:center;">Open WhatsApp</th>'
        '</tr></thead>'
        f'<tbody>{rows}</tbody></table>'
    )


def build_digest_html(run_date_str, emails_sent, ready_leads, manual_leads):
    """Build mobile-friendly inline-CSS HTML digest readable at 360px wide."""
    ready_count = len(ready_leads)
    manual_count = len(manual_leads)
    emailed_ready = [r for r in ready_leads if not _is_whatsapp_only_lead(r)]
    wa_only_ready = [r for r in ready_leads if _is_whatsapp_only_lead(r)]

    sections_html = []
    if emailed_ready:
        sections_html.append(
            f'<h2 style="font-size:16px;color:#111827;margin:18px 0 8px 0;">'
            f'Emailed this run ({len(emailed_ready)})</h2>'
            + _build_ready_table_html(emailed_ready)
        )
    if wa_only_ready:
        sections_html.append(
            f'<h2 style="font-size:16px;color:#111827;margin:18px 0 8px 0;">'
            f'WhatsApp only ({len(wa_only_ready)})</h2>'
            + _build_ready_table_html(wa_only_ready)
        )
    if not sections_html:
        sections_html.append(
            '<p style="font-size:13px;color:#6b7280;margin:12px 0;">'
            'No ready WhatsApp links for this run.</p>'
        )

    manual_section = ""
    if manual_leads:
        manual_rows = _build_manual_rows_html(manual_leads)
        manual_section = (
            '<h2 style="font-size:16px;color:#111827;margin:24px 0 8px 0;">Needs manual check</h2>'
            '<p style="font-size:12px;color:#6b7280;margin:0 0 10px 0;">'
            'These leads had no valid Pakistani mobile number, so no WhatsApp link was generated.</p>'
            '<table width="100%" cellpadding="0" cellspacing="0" border="0" '
            'style="width:100%;border-collapse:collapse;border:1px solid #e5e7eb;background-color:#ffffff;">'
            '<thead><tr style="background-color:#f3f4f6;text-align:left;">'
            '<th style="padding:8px 6px;font-size:12px;color:#374151;border-bottom:1px solid #d1d5db;">Number</th>'
            '<th style="padding:8px 6px;font-size:12px;color:#374151;border-bottom:1px solid #d1d5db;">Academy</th>'
            '<th style="padding:8px 6px;font-size:12px;color:#374151;border-bottom:1px solid #d1d5db;">City</th>'
            '<th style="padding:8px 6px;font-size:12px;color:#374151;border-bottom:1px solid #d1d5db;">Raw phone</th>'
            '</tr></thead>'
            f'<tbody>{manual_rows}</tbody></table>'
        )

    return (
        '<!DOCTYPE html><html><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1.0">'
        '</head>'
        '<body style="margin:0;padding:12px;background-color:#f3f4f6;'
        'font-family:Arial,Helvetica,sans-serif;color:#111827;">'
        '<div style="max-width:680px;margin:0 auto;background-color:#ffffff;'
        'padding:14px;border:1px solid #e5e7eb;border-radius:8px;">'
        '<h1 style="font-size:18px;margin:0 0 8px 0;color:#111827;">Mentis AI WhatsApp Digest</h1>'
        f'<p style="font-size:13px;color:#374151;margin:0 0 14px 0;line-height:1.5;">'
        f'<strong>Date:</strong> {html.escape(run_date_str)} &nbsp;|&nbsp; '
        f'<strong>Emails sent:</strong> {int(emails_sent)} &nbsp;|&nbsp; '
        f'<strong>Links ready:</strong> {ready_count} &nbsp;|&nbsp; '
        f'<strong>Needs manual check:</strong> {manual_count}</p>'
        f'{"".join(sections_html)}'
        f'{manual_section}'
        '<p style="font-size:11px;color:#6b7280;margin:18px 0 0 0;line-height:1.4;">'
        'Tap a button to open WhatsApp with the message pretyped. Nothing is sent automatically.</p>'
        '</div></body></html>'
    )


def _append_ready_text_section(lines, title, leads):
    if not leads:
        return
    lines.append(f"{title} ({len(leads)})")
    lines.append("-" * 40)
    for idx, lead in enumerate(leads, 1):
        lines.append(
            f"{idx}. {_clean_cell(lead.get('name'))} "
            f"({_clean_cell(lead.get('city')) or '—'}) | "
            f"Email: {_clean_cell(lead.get('email_status')) or 'Not emailed'}"
        )
        lines.append(f"   Number: {_clean_cell(lead.get('whatsapp_number'))}")
        lines.append(f"   Message: {_clean_cell(lead.get('whatsapp_message'))}")
        lines.append(f"   Link: {_clean_cell(lead.get('whatsapp_link'))}")
        lines.append("")


def build_digest_text(run_date_str, emails_sent, ready_leads, manual_leads):
    """Build plain-text alternative listing name, number, and raw wa.me link."""
    emailed_ready = [r for r in ready_leads if not _is_whatsapp_only_lead(r)]
    wa_only_ready = [r for r in ready_leads if _is_whatsapp_only_lead(r)]

    lines = [
        f"Mentis AI WhatsApp Digest - {run_date_str}",
        f"Emails sent: {int(emails_sent)} | Links ready: {len(ready_leads)} | Needs manual check: {len(manual_leads)}",
        "=" * 60,
        "",
    ]
    _append_ready_text_section(lines, "Emailed this run", emailed_ready)
    _append_ready_text_section(lines, "WhatsApp only", wa_only_ready)

    if manual_leads:
        lines.append("Needs manual check")
        lines.append("-" * 40)
        for idx, lead in enumerate(manual_leads, 1):
            lines.append(
                f"{idx}. {_clean_cell(lead.get('name'))} "
                f"({_clean_cell(lead.get('city')) or '—'}) | "
                f"Raw phone: {_clean_cell(lead.get('raw_phone')) or 'None'} | "
                f"Reason: {_clean_cell(lead.get('reason')) or 'No valid WhatsApp number'}"
            )
    return "\n".join(lines).strip() + "\n"


# ---------------------------------------------------------------------------
# 5. Prepare leads from DataFrame (with dedupe & relevance ranking)
# ---------------------------------------------------------------------------
_TARGET_LEVEL_PATTERNS = (
    re.compile(r"\bo\s*[- /]?\s*levels?\b|\bo\s*/\s*a\s*[- ]?\s*levels?\b", re.I),
    re.compile(r"\ba\s*[- /]?\s*levels?\b|\bo\s*/\s*a\s*[- ]?\s*levels?\b", re.I),
    re.compile(r"\bmatric(?:ulation)?\b", re.I),
    re.compile(r"\bf\s*\.?\s*sc\.?\b|\bintermediate\b", re.I),
    re.compile(r"\bcambridge\b|\bigcse\b", re.I),
)

_DEFAULT_PK_CITIES = {
    "islamabad", "rawalpindi", "lahore", "karachi", "faisalabad", "multan",
    "peshawar", "quetta", "sialkot", "gujranwala", "hyderabad", "bahawalpur",
    "abbottabad", "sargodha", "gujrat", "mardan", "sukkur", "larkana", "pakistan",
}


def _load_pakistan_cities():
    cities = set(_DEFAULT_PK_CITIES)
    try:
        cfg = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        for city in cfg.get("cities", ()):
            c = _clean_cell(city).lower()
            if c:
                cities.add(c)
    except (OSError, ValueError, TypeError):
        pass
    return cities


def _already_sent_in_digest(row):
    status = _clean_cell(row.get("whatsapp_status")).lower()
    sent_at = _clean_cell(row.get("whatsapp_link_sent_at"))
    return status == STATUS_LINK_SENT or bool(sent_at)


def _has_usable_email(row):
    send_via = _clean_cell(row.get("Send Via")).lower()
    if send_via in ("whatsapp", "whatsapp only", "whatsapp-only"):
        return False
    email = _clean_cell(row.get("Email"))
    return bool(email and EMAIL_RE.match(email))


def _has_uncleared_flag(row):
    flag = _clean_cell(row.get("Review Flag")).upper()
    manual_clear = _clean_cell(row.get("Manual Clear")).upper() == "Y"
    return bool(flag and not manual_clear)


def _add_phone_keys(keys, value):
    text = _clean_cell(value)
    if not text:
        return
    digits = re.sub(r"\D", "", text)
    if len(digits) >= 7:
        keys.add("phone:" + digits)
    norm, _ = normalize_pakistani_phone(text)
    if norm:
        keys.add("phone:" + norm)


def _row_identity_keys(row, norm_phone=None):
    keys = set(identity_keys(row))
    for field in ("WhatsApp", "whatsapp_number", "raw_phone"):
        _add_phone_keys(keys, row.get(field))
    if norm_phone:
        keys.add("phone:" + norm_phone)
    return keys


def _load_blocked_identities():
    """Load blocked keys & exact names from do_not_contact, already_contacted, and LIVE send_log."""
    blocked_keys = set()
    blocked_names = set()
    ignored_addresses = own_addresses()
    email_re = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Z]{2,}", re.I)
    phone_re = re.compile(r"(?<!\d)(?:\+?\d[\d ()-]{7,}\d)(?!\d)")

    for path in (DO_NOT_CONTACT_FILE, ALREADY_CONTACTED_FILE, SEND_LOG_FILE):
        try:
            lines = path.read_text(encoding="utf-8", errors="ignore").splitlines()
        except OSError:
            continue

        is_send_log = (path == SEND_LOG_FILE)
        for raw_line in lines:
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue

            if is_send_log:
                parts = [p.strip() for p in line.split("|")]
                if len(parts) < 4:
                    continue
                status = parts[2].lower()
                mode_part = parts[3].lower()
                if status != "sent" or "mode=live" not in mode_part:
                    continue
                lead_name = parts[1].strip()
                if lead_name:
                    blocked_names.add(lead_name.casefold())
                    norm_name = re.sub(r"[^a-z0-9]", "", lead_name.casefold())
                    if len(norm_name) >= 4:
                        blocked_keys.add("name:" + norm_name)
                search_text = parts[4] if len(parts) >= 5 else ""
            else:
                first = line.split("|", 1)[0].strip()
                if first and not ("@" in first and first.casefold() in ignored_addresses):
                    blocked_names.add(first.casefold())
                    norm_name = re.sub(r"[^a-z0-9]", "", first.casefold())
                    if len(norm_name) >= 4:
                        blocked_keys.add("name:" + norm_name)
                search_text = line

            for raw_email in email_re.findall(search_text):
                email = raw_email.casefold()
                if email in ignored_addresses:
                    continue
                blocked_keys.update(identity_keys({"Email": email}))
            for raw_phone in phone_re.findall(search_text):
                _add_phone_keys(blocked_keys, raw_phone)

    return blocked_keys, blocked_names


def _is_blocked_by_history(row, row_keys, blocked_keys, blocked_names):
    name = _clean_cell(row.get("Channel Name")).casefold()
    email = _clean_cell(row.get("Email")).casefold()
    if name and name in blocked_names:
        return True
    if email and email in blocked_names:
        return True
    return bool(row_keys & blocked_keys)


def _resolve_row_phone(row):
    raw_existing = _clean_cell(row.get("raw_phone"))
    wa_existing = _clean_cell(row.get("whatsapp_number"))
    site_candidates = [raw_existing] if raw_existing else []
    listing_candidates = [row.get("WhatsApp"), row.get("Phone")]
    if wa_existing:
        norm, reason = normalize_pakistani_phone(wa_existing)
        raw_phone = raw_existing or _clean_cell(row.get("WhatsApp")) or _clean_cell(row.get("Phone"))
    else:
        raw_phone, norm, reason = pick_best_phone(site_candidates, listing_candidates)
    return raw_phone, norm, reason


def _whatsapp_only_sort_key(row, idx, pk_cities):
    level_text = " ".join(
        _clean_cell(row.get(col))
        for col in ("Levels Taught", "Relevance Reason", "Description Snippet", "Channel Name")
    )
    level_count = sum(1 for pat in _TARGET_LEVEL_PATTERNS if pat.search(level_text))

    city = _clean_cell(row.get("City")).lower()
    country = _clean_cell(row.get("Country")).lower()
    city_in_pk = 1 if (city and (any(c in city for c in pk_cities) or country in ("pk", "pakistan"))) else 0

    try:
        raw_subs = row.get("Subscribers", 0)
        subs = 0.0 if pd.isna(raw_subs) or str(raw_subs).strip() == "" else max(0.0, float(raw_subs))
    except (TypeError, ValueError):
        subs = 0.0

    return (-level_count, -city_in_pk, subs, idx)


def _build_ready_lead_entry(df, idx, row, norm, raw_phone, reason, email_status, section, llm_fn, fake):
    name = _clean_cell(row.get("Channel Name"))
    city = _clean_cell(row.get("City"))
    df.at[idx, "whatsapp_number"] = norm
    log_digest("phone_ok", f"{name} | {raw_phone!r} -> {norm} ({reason})")

    existing_msg = _clean_cell(row.get("whatsapp_message"))
    if existing_msg and validate_whatsapp_message(existing_msg)[0]:
        wa_msg = existing_msg
        provider = "saved"
    else:
        lead_dict = {
            "channel_name": name,
            "city": city,
            "levels_taught": _clean_cell(row.get("Levels Taught")),
        }
        wa_msg, provider = generate_whatsapp_message(lead_dict, llm_fn=llm_fn, fake=fake)
        df.at[idx, "whatsapp_message"] = wa_msg

    df.at[idx, "whatsapp_status"] = STATUS_LINK_READY
    wa_link = build_whatsapp_link(norm, wa_msg)
    return {
        "idx": idx,
        "name": name,
        "city": city,
        "email_status": email_status,
        "section": section,
        "raw_phone": raw_phone,
        "whatsapp_number": norm,
        "whatsapp_message": wa_msg,
        "whatsapp_link": wa_link,
        "provider": provider,
    }


def prepare_digest_leads(df, emailed_urls=None, llm_fn=None, fake=False, max_ready=None):
    """Prepare ready and manual-check lead dicts from review DataFrame.

    Two sections:
    1. Emailed this run: leads emailed in the current run (Channel URL in emailed_urls)
       with a valid Pakistani mobile (invalid/missing mobiles go to manual_leads).
    2. WhatsApp only: Relevant == Y, no usable email (empty or WhatsApp-only),
       no un-cleared Review Flag, not in do_not_contact/already_contacted/LIVE send_log
       or duplicate identities, and valid Pakistani mobile. Sorted by target level
       match count, Pakistani city, and smaller Subscribers first.

    - Leads already marked link_sent_in_digest (or non-empty whatsapp_link_sent_at)
      are skipped.
    - Total ready links across both sections is capped by max_ready
      (defaults to WHATSAPP_DIGEST_MAX, 10).
    - Updates df columns (raw_phone, whatsapp_number, whatsapp_message,
      whatsapp_status) in place.
    """
    ensure_whatsapp_columns(df)
    emailed_set = {_clean_cell(u) for u in (emailed_urls or ()) if _clean_cell(u)}
    cap = get_digest_max() if max_ready is None else max(0, int(max_ready))

    emailed_indices = []
    emailed_idx_set = set()
    for idx, row in df.iterrows():
        if _clean_cell(row.get("Relevant")).upper() != "Y":
            continue
        if _already_sent_in_digest(row):
            continue
        url = _clean_cell(row.get("Channel URL"))
        if url and url in emailed_set:
            emailed_indices.append(idx)
            emailed_idx_set.add(idx)

    ready_leads = []
    manual_leads = []
    seen_keys = set()
    seen_numbers = set()

    for idx in emailed_indices:
        row = df.loc[idx]
        name = _clean_cell(row.get("Channel Name"))
        city = _clean_cell(row.get("City"))
        email_status = "Emailed this run"
        raw_phone, norm, reason = _resolve_row_phone(row)
        df.at[idx, "raw_phone"] = raw_phone

        if not norm:
            df.at[idx, "whatsapp_number"] = ""
            df.at[idx, "whatsapp_status"] = STATUS_NO_WHATSAPP
            log_digest("phone_rejected", f"{name} | raw={raw_phone!r} | reason={reason}")
            manual_leads.append({
                "idx": idx,
                "name": name,
                "city": city,
                "email_status": email_status,
                "raw_phone": raw_phone,
                "reason": reason,
            })
            continue

        seen_keys.update(_row_identity_keys(row, norm_phone=norm))
        seen_numbers.add(norm)

        if len(ready_leads) >= cap:
            continue

        ready_leads.append(
            _build_ready_lead_entry(
                df, idx, row, norm, raw_phone, reason,
                email_status=email_status, section="emailed",
                llm_fn=llm_fn, fake=fake,
            )
        )

    if len(ready_leads) < cap:
        blocked_keys, blocked_names = _load_blocked_identities()
        pk_cities = _load_pakistan_cities()
        wa_candidates = []
        for idx, row in df.iterrows():
            if idx in emailed_idx_set:
                continue
            if _clean_cell(row.get("Relevant")).upper() != "Y":
                continue
            if _already_sent_in_digest(row):
                continue
            if _has_usable_email(row):
                continue
            if _has_uncleared_flag(row):
                continue
            row_keys = _row_identity_keys(row)
            if _is_blocked_by_history(row, row_keys, blocked_keys, blocked_names):
                continue
            wa_candidates.append((_whatsapp_only_sort_key(row, idx, pk_cities), idx))

        wa_candidates.sort(key=lambda item: item[0])

        for _sort_key, idx in wa_candidates:
            if len(ready_leads) >= cap:
                break
            row = df.loc[idx]
            raw_phone, norm, reason = _resolve_row_phone(row)
            if not norm:
                continue
            row_keys = _row_identity_keys(row, norm_phone=norm)
            if norm in seen_numbers or (row_keys & seen_keys) or (row_keys & blocked_keys):
                continue

            df.at[idx, "raw_phone"] = raw_phone
            seen_keys.update(row_keys)
            seen_numbers.add(norm)

            ready_leads.append(
                _build_ready_lead_entry(
                    df, idx, row, norm, raw_phone, reason,
                    email_status="WhatsApp only", section="whatsapp_only",
                    llm_fn=llm_fn, fake=fake,
                )
            )

    return ready_leads, manual_leads


def _save_df_atomic(df, path):
    path = Path(path)
    tmp = path.with_name(path.name + ".tmp.xlsx")
    df.to_excel(tmp, index=False)
    os.replace(tmp, path)


def write_digest_preview(run_date_str, emails_sent, ready_leads, manual_leads, output_path=None):
    """Write HTML preview to outputs/whatsapp_digest_preview.html (no SMTP)."""
    target = Path(output_path) if output_path else PREVIEW_HTML_FILE
    target.parent.mkdir(parents=True, exist_ok=True)
    html_body = build_digest_html(run_date_str, emails_sent, ready_leads, manual_leads)
    target.write_text(html_body, encoding="utf-8")
    return target


def send_multipart_email(to_email, subject, text_body, html_body,
                         smtp_host, smtp_port, smtp_login, smtp_password,
                         sender_name, sender_email):
    msg = MIMEMultipart("alternative")
    msg["From"] = f"{sender_name} <{sender_email}>"
    msg["To"] = to_email
    msg["Subject"] = subject
    msg.attach(MIMEText(text_body, "plain", "utf-8"))
    msg.attach(MIMEText(html_body, "html", "utf-8"))
    context = ssl.create_default_context()
    with smtplib.SMTP_SSL(smtp_host, smtp_port, context=context, timeout=30) as server:
        server.login(smtp_login, smtp_password)
        server.sendmail(sender_email, [to_email], msg.as_string())


def send_whatsapp_digest(df, review_path, emailed_urls, emails_sent,
                         smtp_host, smtp_port, smtp_login, smtp_password,
                         sender_name, sender_email, llm_fn=None, fake=False):
    """Build and send the WhatsApp digest email.

    Never raises: any failure is logged and returns False so sent emails are
    never rolled back or interrupted.
    """
    from progress import working
    try:
        run_date_str = time.strftime("%d %b %Y")
        with working("Preparing WhatsApp digest") as prog:
            ready_leads, manual_leads = prepare_digest_leads(
                df, emailed_urls=emailed_urls, llm_fn=llm_fn, fake=fake
            )
            prog.update(detail=f"{len(ready_leads)} ready")
        if not ready_leads:
            log_digest("skipped", f"0 leads with valid WhatsApp links ({len(manual_leads)} manual check)")
            if review_path:
                _save_df_atomic(df, review_path)
            return False

        recipient = get_digest_recipient()
        subject = build_digest_subject(run_date_str, len(ready_leads))
        text_body = build_digest_text(run_date_str, emails_sent, ready_leads, manual_leads)
        html_body = build_digest_html(run_date_str, emails_sent, ready_leads, manual_leads)

        with working("Sending WhatsApp digest", detail=f"{len(ready_leads)} links"):
            send_multipart_email(
                to_email=recipient,
                subject=subject,
                text_body=text_body,
                html_body=html_body,
                smtp_host=smtp_host,
                smtp_port=smtp_port,
                smtp_login=smtp_login,
                smtp_password=smtp_password,
                sender_name=sender_name,
                sender_email=sender_email,
            )

        sent_at = time.strftime("%Y-%m-%d %H:%M:%S")
        for lead in ready_leads:
            idx = lead["idx"]
            df.at[idx, "whatsapp_status"] = STATUS_LINK_SENT
            df.at[idx, "whatsapp_link_sent_at"] = sent_at

        if review_path:
            _save_df_atomic(df, review_path)

        emailed_cnt = sum(1 for r in ready_leads if not _is_whatsapp_only_lead(r))
        wa_only_cnt = sum(1 for r in ready_leads if _is_whatsapp_only_lead(r))
        log_digest(
            "sent",
            f"to={recipient} | ready={len(ready_leads)} | emailed={emailed_cnt} | wa_only={wa_only_cnt} | manual={len(manual_leads)} | subject={subject!r}",
            console_msg=f"sent ({len(ready_leads)} links: {emailed_cnt} emailed, {wa_only_cnt} WhatsApp only; {len(manual_leads)} manual check)",
        )
        return True
    except Exception as exc:
        log_digest("failed", f"{type(exc).__name__}: {exc}")
        return False


def preview_digest(review_path=None, emailed_urls=None, emails_sent=0, output_path=None):
    """Build preview HTML and print privacy-safe counts and link statuses.

    Makes ZERO SMTP connections and ZERO LLM calls.
    """
    from paths import DRYRUN_FILE, REVIEW_FILE
    from progress import working

    source = Path(review_path) if review_path else (REVIEW_FILE if REVIEW_FILE.exists() else DRYRUN_FILE)
    if not source.exists():
        print(f"[whatsapp-digest] Preview skipped: {source.name} not found.")
        return None

    df = pd.read_excel(source)
    run_date_str = time.strftime("%d %b %Y")
    with working("Preparing WhatsApp digest preview") as prog:
        ready_leads, manual_leads = prepare_digest_leads(
            df, emailed_urls=emailed_urls or [], fake=True
        )
        prog.update(detail=f"{len(ready_leads)} links")
    out = write_digest_preview(run_date_str, emails_sent, ready_leads, manual_leads, output_path=output_path)

    emailed_ready = [r for r in ready_leads if not _is_whatsapp_only_lead(r)]
    wa_only_ready = [r for r in ready_leads if _is_whatsapp_only_lead(r)]
    print("\n" + "=" * 60)
    print("WHATSAPP DIGEST PREVIEW (zero SMTP, zero LLM calls)")
    print(f"Subject: {build_digest_subject(run_date_str, len(ready_leads))}")
    print(
        f"Ready links: {len(ready_leads)} "
        f"(Emailed this run: {len(emailed_ready)}, WhatsApp only: {len(wa_only_ready)}) | "
        f"Needs manual check: {len(manual_leads)}"
    )
    print(f"HTML preview written to: {out}")
    print(f"Full lead details logged to: {DIGEST_LOG_FILE}")
    for idx, lead in enumerate(ready_leads, 1):
        sec = "WhatsApp only" if _is_whatsapp_only_lead(lead) else "Emailed"
        print(f"  Lead {idx} of {len(ready_leads)} [{sec}] ready via {lead.get('provider', 'fallback')}")
    print("=" * 60)
    return out


if __name__ == "__main__":
    if sys.platform == "win32":
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    preview_digest()
