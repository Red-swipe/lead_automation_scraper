"""
Google Maps lead source (Places API New). OPTIONAL: runs only when
GOOGLE_PLACES_API_KEY exists in .env (the value is never printed).

Caps per run: MAX_TEXT_SEARCHES = 16, MAX_DETAIL_CALLS = 60.
Area: Islamabad and Rawalpindi academies, schools and coaching centres.
Rows merge into leads/mentis_leads.xlsx by place URL or phone; existing rows
are never dropped. Any error is printed and the run continues.

No new dependencies: plain urllib.
"""
import json
import os
import re
import sys
import time
import atexit
import urllib.error
import urllib.request

import pandas as pd

if sys.platform == "win32":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

from dotenv import load_dotenv

from paths import ROOT, ENV_FILE, LEADS_DIR, LEADS_FILE, BACKUP_DIR, CONFIG_FILE, LOG_DIR
from progress import working

BASE = ROOT
load_dotenv(ENV_FILE)

MAX_TEXT_SEARCHES = 16
MAX_DETAIL_CALLS = 60
TIMEOUT = 30
_PLAYWRIGHT = None
_BROWSER = None
_PUBLIC_PAGE = None

try:
    _cfg = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
    QUERIES = _cfg.get("maps_queries", [])
except (OSError, json.JSONDecodeError) as exc:
    print(f"Maps query configuration warning ({type(exc).__name__})")
    QUERIES = []


TEXT_SEARCH_URL = "https://places.googleapis.com/v1/places:searchText"
PLACE_DETAILS_URL = "https://places.googleapis.com/v1/places/{place_id}"
FIELD_MASK = ",".join([
    "places.id",
    "places.displayName",
    "places.formattedAddress",
    "places.nationalPhoneNumber",
    "places.internationalPhoneNumber",
    "places.websiteUri",
])


def api_key_present():
    key = (os.environ.get("GOOGLE_PLACES_API_KEY") or "").strip()
    return bool(key)


def _post(url, payload, key, field_mask):
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, method="POST")
    req.add_header("Content-Type", "application/json")
    req.add_header("X-Goog-Api-Key", key)
    req.add_header("X-Goog-FieldMask", field_mask)
    with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
        return json.loads(resp.read().decode("utf-8"))


def search_text(query, key):
    return _post(TEXT_SEARCH_URL, {"textQuery": query, "pageSize": 20}, key, FIELD_MASK)


def place_details(place_id, key):
    req = urllib.request.Request(PLACE_DETAILS_URL.format(place_id=place_id))
    req.add_header("X-Goog-Api-Key", key)
    req.add_header("X-Goog-FieldMask", "id,displayName,formattedAddress,nationalPhoneNumber,internationalPhoneNumber,websiteUri")
    with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
        return json.loads(resp.read().decode("utf-8"))


def playwright_place_details(place):
    """Open one public Maps place and extract visible contact details."""
    page = _public_page()
    page.goto(place.get("url", ""), wait_until="domcontentloaded", timeout=30000)
    page.wait_for_timeout(700)
    def aria(selector):
        element = page.locator(selector).first
        return element.get_attribute("aria-label") if element.count() else ""
    address_label = aria('button[data-item-id="address"]') or aria('button[aria-label^="Address:"]')
    phone_label = aria('button[data-item-id^="phone"]') or aria('button[aria-label^="Phone:"]')
    phone = re.search(r"(?:\+?92|0)[0-9 ()-]{8,15}", phone_label)
    website_element = page.locator('a[data-item-id="authority"]').first
    website = website_element.get_attribute("href") if website_element.count() else ""
    return {"formattedAddress": re.sub(r"^Address:\s*", "", address_label).strip(),
            "nationalPhoneNumber": phone.group(0) if phone else "", "websiteUri": website or ""}


def _close_public_browser():
    global _PLAYWRIGHT, _BROWSER, _PUBLIC_PAGE
    if _BROWSER:
        _BROWSER.close()
    if _PLAYWRIGHT:
        _PLAYWRIGHT.stop()
    _PLAYWRIGHT = _BROWSER = _PUBLIC_PAGE = None


def _public_page():
    global _PLAYWRIGHT, _BROWSER, _PUBLIC_PAGE
    if _PUBLIC_PAGE is None:
        from playwright.sync_api import sync_playwright
        _PLAYWRIGHT = sync_playwright().start()
        _BROWSER = _PLAYWRIGHT.chromium.launch(headless=True)
        _PUBLIC_PAGE = _BROWSER.new_page(locale="en-PK")
        atexit.register(_close_public_browser)
    return _PUBLIC_PAGE


def city_from_query(query):
    return next((city for city in ("Islamabad", "Rawalpindi", "Lahore", "Karachi")
                 if re.search(r"(?<![a-z])" + re.escape(city) + r"(?![a-z])", query, re.I)), "")


def place_url(place_id):
    return f"https://www.google.com/maps/place/?q=place_id:{place_id}"


def normalize_phone(value):
    digits = "".join(ch for ch in str(value or "") if ch.isdigit())
    if digits.startswith("92") and len(digits) > 10:
        digits = "0" + digits[2:]
    return digits


def has_contact(row):
    return bool(str(row.get("Email", "")).strip()) or bool(str(row.get("WhatsApp", "")).strip())


def _log_skip(message):
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    with (LOG_DIR / "scrape_skips.txt").open("a", encoding="utf-8") as f:
        f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} | {message}\n")

def playwright_search(query):
    """Read public Maps results; stop on captcha or block pages."""
    from urllib.parse import quote_plus
    url="https://www.google.com/maps/search/"+quote_plus(query)
    page = _public_page()
    try:
        page.goto(url,wait_until="domcontentloaded",timeout=30000)
        page.wait_for_timeout(1200)
        body=page.locator("body").inner_text(timeout=30000).casefold()
        if any(term in body for term in ("captcha", "unusual traffic", "verify you are human")):
            _log_skip(f"Google Maps blocked or captcha; skipped query {query}")
            return []
        items=page.locator('a[href*="/maps/place/"]').evaluate_all("""els => els.map(a => ({name:(a.getAttribute('aria-label')||a.innerText||'').trim(),url:a.href,context:(a.closest('[role=article]')?.innerText||'')})).filter(x=>x.name&&x.url)""")
        out=[];seen=set()
        for item in items:
            key=item['url'].split('?')[0]
            if key in seen:continue
            seen.add(key)
            phone=re.search(r"(?:\+?92|0)[0-9 ()-]{8,15}",item.get('context',''))
            out.append({"id":key,"url":key,"displayName":{"text":item['name']},"nationalPhoneNumber":phone.group(0) if phone else "","websiteUri":"","formattedAddress":""})
        return out
    except Exception as exc:
        _log_skip(f"Google Maps page skipped ({type(exc).__name__}) for query {query}")
        print(f"Google Maps page failed ({type(exc).__name__}) for a query")
        return []

def main():
    print("\nMentis AI - Google Maps leads")
    print("=" * 50)

    use_playwright = not api_key_present()
    if use_playwright:
        print("Google Maps: Places key unavailable; using public Playwright results")
        key = ""
    else:
        key = os.environ["GOOGLE_PLACES_API_KEY"].strip()
    rows = []
    searches = details = 0
    errors = 0
    zero_result_queries = 0
    detail_cap_logged = False
    total_queries = min(len(QUERIES), MAX_TEXT_SEARCHES)

    with working("Searching Google Maps", total=total_queries) as prog:
        for query in QUERIES:
            if searches >= MAX_TEXT_SEARCHES:
                print(f"Google Maps: search cap of {MAX_TEXT_SEARCHES} reached, stopping searches")
                break
            searches += 1
            prog.update(current=searches, detail=f"{len(rows)} found")
            try:
                if use_playwright:
                    places = playwright_search(query)
                else:
                    result = search_text(query, key)
                    places = result.get("places", []) or []
            except urllib.error.HTTPError as e:
                errors += 1
                _log_skip(f"Google Maps HTTP error ({type(e).__name__}) for query {query}")
                continue
            except Exception as e:
                errors += 1
                _log_skip(f"Google Maps request failed ({type(e).__name__}) for query {query}")
                continue

            prog.update(current=searches, detail=f"{len(places)} results")
            if not places:
                zero_result_queries += 1
            for place in places:
                place_id = place.get("id", "")
                name = str((place.get("displayName") or {}).get("text", "")).strip()
                if not place_id or not name:
                    continue
                if details < MAX_DETAIL_CALLS:
                    try:
                        place = place_details(place_id, key) if not use_playwright else playwright_place_details(place)
                        details += 1
                    except Exception as exc:
                        errors += 1
                        _log_skip(f"Place details failed ({type(exc).__name__})")
                elif not detail_cap_logged:
                    detail_cap_logged = True
                    print(f"Google Maps: detail cap of {MAX_DETAIL_CALLS} reached")
                source_url = place.get("url") or place_url(place_id)
                phone = place.get("nationalPhoneNumber") or place.get("internationalPhoneNumber") or ""
                website = place.get("websiteUri") or ""
                address = place.get("formattedAddress") or ""
                from whatsapp_digest import normalize_pakistani_phone
                raw_phone = str(phone).strip()
                wa_norm, _wa_reason = normalize_pakistani_phone(raw_phone)
                rows.append({
                    "Channel Name": name,
                    "Subscribers": 0,
                    "Videos": 0,
                    "Country": "PK",
                    "City": next((c for c in ["Islamabad", "Rawalpindi", "Lahore", "Karachi"] if c.casefold() in str(address).casefold()), "") or city_from_query(query),
                    "Levels Taught": ", ".join(lvl for lvl in ["O level", "A level", "Matric", "FSc"] if lvl.casefold() in (name + " " + str(address)).casefold()),
                    "Phone": raw_phone,
                    "raw_phone": raw_phone,
                    "whatsapp_number": wa_norm or "",
                    "Email": "",
                    "Email Source URL": "",
                    "Source URL": source_url,
                    "WhatsApp": wa_norm or "",
                    "Website": str(website).strip(),
                    "Channel URL": source_url,
                    "Lead Quality": "Warm",
                    "Has Contact Info": "Yes" if (phone or website) else "No",
                    "Description Snippet": str(address)[:300],
                    "Found Via Query": f"maps: {query}",
                })

            time.sleep(0.2)

    if not rows:
        print(f"Google Maps: no rows added (errors: {errors})")
        if searches and zero_result_queries == searches:
            print(f"WARNING: Google Maps returned zero results for all {searches} queries")
        return 0

    new_df = pd.DataFrame(rows)
    from lead_dedupe import keep_new_rows
    old = pd.read_excel(LEADS_FILE) if LEADS_FILE.exists() else None
    before_dedupe = len(new_df)
    new_df = keep_new_rows(new_df, old)
    print(f"Identity dedupe: {before_dedupe - len(new_df)} candidates matched saved history")
    LEADS_DIR.mkdir(exist_ok=True)

    added = kept = 0
    if LEADS_FILE.exists():
        backup = BACKUP_DIR / f"mentis_leads_backup_maps_{time.strftime('%Y%m%d_%H%M%S')}.xlsx"
        old = pd.read_excel(LEADS_FILE)
        old.to_excel(backup, index=False)
        print(f"Backed up previous leads to: {backup.name}")

        old_urls = set(old["Channel URL"].astype(str))
        old_phones = {normalize_phone(p) for p in old.get("WhatsApp", []) if normalize_phone(p)}
        is_new = [
            (str(r["Channel URL"]) not in old_urls)
            and (not normalize_phone(r["WhatsApp"]) or normalize_phone(r["WhatsApp"]) not in old_phones)
            for _, r in new_df.iterrows()
        ]
        added = int(sum(is_new))
        kept = len(old)
        merged = pd.concat([new_df.loc[pd.Series(is_new, index=new_df.index)], old], ignore_index=True)
    else:
        added = len(new_df)
        merged = new_df

    merged.to_excel(LEADS_FILE, index=False)
    print(f"Google Maps: {added} new rows added, {kept} existing rows kept, "
          f"{searches} searches, {details} detail calls, {errors} errors")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as e:
        print(f"Google Maps: error, continuing ({type(e).__name__})")
        sys.exit(0)
