import os
import json
import re
import sys
import time
import warnings

warnings.filterwarnings("ignore", category=FutureWarning)
warnings.filterwarnings("ignore", category=DeprecationWarning)

import pandas as pd
from googleapiclient.discovery import build

if sys.platform == "win32":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

from dotenv import load_dotenv
from paths import ENV_FILE, LEADS_DIR, LEADS_FILE, BACKUP_DIR, CONFIG_FILE
from lead_dedupe import has_value
from progress import working
load_dotenv(ENV_FILE)

API_KEY = os.environ.get("GOOGLE_API_KEY")

# ============================================================
# SEARCH KEYWORDS
# Targeting Pakistani tutors, academies, online educators
# ============================================================
try:
    SEARCH_QUERIES = json.loads(CONFIG_FILE.read_text(encoding="utf-8")).get("search_queries", [])
except (OSError, json.JSONDecodeError):
    SEARCH_QUERIES = []


MAX_RESULTS_PER_QUERY = 20  # YouTube allows max 50, keep at 20 to save quota

# ============================================================
# HELPER — extract emails from text
# ============================================================
def extract_emails(text):
    if not text:
        return ""
    pattern = r'[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}'
    emails = re.findall(pattern, text)
    return ", ".join(set(emails))

# ============================================================
# HELPER — extract WhatsApp numbers from text
# ============================================================
def extract_phone(text):
    match = re.search(r"(?:\+?92|0)[0-9 ()-]{8,15}", text or "")
    return re.sub(r"\s+", " ", match.group(0)).strip() if match else ""

def extract_whatsapp(text):
    if not text:
        return ""
    # Matches Pakistani numbers: 03xx, +923xx, 923xx and wa.me / api.whatsapp.com links
    pattern = r'(?:\+92|92|0)3[0-9]{9}'
    wa_links = re.findall(r'(?:api\.whatsapp\.com/send\?(?:[^\s"\'<>]*&)?phone=|wa\.me/)(\+?\d{10,15})', text, re.I)
    numbers = re.findall(pattern, text) + wa_links
    return ", ".join(dict.fromkeys(numbers))

# ============================================================
# HELPER — extract website links from text
# ============================================================
def extract_website(text):
    if not text:
        return ""
    pattern = r'https?://[^\s\)\"\'<>]+'
    links = re.findall(pattern, text)
    # Filter out YouTube, Facebook, Instagram links
    external = [l for l in links if not any(x in l for x in [
        "youtube.com", "youtu.be", "facebook.com",
        "instagram.com", "twitter.com", "linktr.ee"
    ])]
    return external[0] if external else ""

# ============================================================
# HELPER — qualify lead based on subscriber count + keywords
# ============================================================
def qualify_lead(subscriber_count, description):
    if subscriber_count < 500:
        return "Cold"
    
    hot_keywords = ["admission", "enroll", "batch", "paid", "fee", "register", 
                    "course", "tuition", "WhatsApp", "join", "class"]
    desc_lower = (description or "").lower()
    keyword_hits = sum(1 for kw in hot_keywords if kw.lower() in desc_lower)
    
    if subscriber_count >= 5000 and keyword_hits >= 2:
        return "Hot"
    elif subscriber_count >= 1000 and keyword_hits >= 1:
        return "Warm"
    else:
        return "Cold"

# ============================================================
# MAIN SCRAPER
# ============================================================
def scrape_youtube_leads():
    print("\nMentis AI - YouTube Lead Scraper")
    print("=" * 50)
    
    youtube = build("youtube", "v3", developerKey=API_KEY)
    
    all_leads = []
    seen_channel_ids = set()  # avoid duplicates
    skipped_no_contact = 0
    zero_result_queries = 0
    
    with working("Searching YouTube", total=len(SEARCH_QUERIES)) as prog:
        for qi, query in enumerate(SEARCH_QUERIES, 1):
            prog.update(current=qi, detail=f"{len(all_leads)} leads")
            q_new = q_dup = q_skip = 0
            
            try:
                # Step 1: Search for videos matching the query
                search_response = youtube.search().list(
                    q=query,
                    part="snippet",
                    type="video",
                    maxResults=MAX_RESULTS_PER_QUERY,
                    relevanceLanguage="en",
                    regionCode="PK"
                ).execute()
                
                # Extract unique channel IDs from search results
                channel_ids = []
                for item in search_response.get("items", []):
                    cid = item["snippet"]["channelId"]
                    if cid not in seen_channel_ids:
                        channel_ids.append(cid)
                        seen_channel_ids.add(cid)
                    else:
                        q_dup += 1
                if not search_response.get("items", []):
                    zero_result_queries += 1
                
                if not channel_ids:
                    continue
                
                # Step 2: Get full channel details (description, subscriber count, etc.)
                channels_response = youtube.channels().list(
                    part="snippet,statistics,brandingSettings",
                    id=",".join(channel_ids)
                ).execute()
                
                for channel in channels_response.get("items", []):
                    snippet = channel.get("snippet", {})
                    stats = channel.get("statistics", {})
                    
                    channel_name = snippet.get("title", "")
                    description = snippet.get("description", "")
                    country = snippet.get("country", "")
                    channel_url = f"https://www.youtube.com/channel/{channel['id']}"
                    
                    # Subscriber count (YouTube hides exact count sometimes)
                    try:
                        subscribers = int(stats.get("subscriberCount", 0))
                    except ValueError:
                        subscribers = 0
                    
                    video_count = stats.get("videoCount", 0)
                    
                    # Extract contact info
                    email = extract_emails(description)
                    whatsapp = extract_whatsapp(description)
                    website = extract_website(description)
                    
                    # Skip leads with no way to contact them
                    if not email and not whatsapp and not website:
                        skipped_no_contact += 1
                        q_skip += 1
                        continue

                    # Qualify the lead
                    quality = qualify_lead(subscribers, description)
                    
                    raw_phone = extract_phone(description) or whatsapp
                    from whatsapp_digest import pick_best_phone
                    raw_phone, wa_norm, _wa_reason = pick_best_phone(listing_phones=[whatsapp, raw_phone])
                    lead = {
                        "Channel Name": channel_name,
                        "Subscribers": subscribers,
                        "Videos": video_count,
                        "Country": country,
                        "City": next((c for c in ["Islamabad", "Rawalpindi", "Lahore", "Karachi"] if c.casefold() in description.casefold()), ""),
                        "Levels Taught": ", ".join(lvl for lvl in ["O level", "A level", "Matric", "FSc"] if lvl.casefold() in description.casefold()),
                        "Phone": extract_phone(description),
                        "raw_phone": raw_phone,
                        "whatsapp_number": wa_norm or "",
                        "Email": email,
                        "Source URL": channel_url,
                        "Email Source URL": channel_url if email else "",
                        "WhatsApp": whatsapp,
                        "Website": website,
                        "Channel URL": channel_url,
                        "Lead Quality": quality,
                        "Has Contact Info": "Yes" if (email or whatsapp) else "No",
                        "Description Snippet": description[:300].replace("\n", " "),
                        "Found Via Query": query,
                    }
                    
                    all_leads.append(lead)
                    q_new += 1
                
                prog.update(current=qi, detail=f"{len(all_leads)} leads")
                
                # Respect API rate limits
                time.sleep(0.5)
                
            except Exception as e:
                print(f"YouTube search {qi}/{len(SEARCH_QUERIES)} failed ({type(e).__name__}); continuing")
                continue
    
    # ============================================================
    # SAVE RESULTS
    # ============================================================
    if not all_leads:
        print("\nNo leads found. Check your API key.")
        if SEARCH_QUERIES and zero_result_queries == len(SEARCH_QUERIES):
            print(f"WARNING: YouTube returned zero results for all {len(SEARCH_QUERIES)} queries")
        return
    
    df = pd.DataFrame(all_leads)
    from lead_dedupe import keep_new_rows
    old = pd.read_excel(LEADS_FILE) if LEADS_FILE.exists() else None
    before_dedupe = len(df)
    df = keep_new_rows(df, old)
    print(f"Identity dedupe: {before_dedupe - len(df)} candidates matched saved history")
    
    # Keep candidate rows with the original source and location metadata.
    # Sort: Hot leads first, then by subscriber count
    quality_order = {"Hot": 0, "Warm": 1, "Cold": 2}
    df["Quality Sort"] = df["Lead Quality"].map(quality_order)
    df = df.sort_values(["Quality Sort", "Subscribers"], ascending=[True, False])
    df = df.drop(columns=["Quality Sort"])
    
    # Save to Excel
    LEADS_DIR.mkdir(exist_ok=True)
    output_file = LEADS_FILE

    # Merge by Channel URL instead of overwriting: never drop existing rows.
    # Back up the current file first (timestamped, never deleted).
    if output_file.exists():
        backup = BACKUP_DIR / f"mentis_leads_backup_{time.strftime('%Y%m%d_%H%M%S')}.xlsx"
        pd.read_excel(output_file).to_excel(backup, index=False)
        print(f"Backed up previous leads to: {backup.name}")
        old = pd.read_excel(output_file)
        new_urls = set(df["Channel URL"].astype(str))
        kept = old[~old["Channel URL"].astype(str).isin(new_urls)]
        if len(kept):
            frames = [f.dropna(axis=1, how="all") for f in (df, kept) if not f.empty]
            if frames:
                df = pd.concat(frames, ignore_index=True)
            print(f"Merged: kept {len(kept)} previous leads not found this run")
    df.to_excel(output_file, index=False)
    
    # Summary
    print("\n" + "=" * 50)
    print(f"DONE - {len(df)} leads scraped")
    print(f"FOUND (before history dedupe): {before_dedupe}")
    print(f"HOT:  {len(df[df['Lead Quality'] == 'Hot'])}")
    print(f"WARM: {len(df[df['Lead Quality'] == 'Warm'])}")
    print(f"COLD: {len(df[df['Lead Quality'] == 'Cold'])}")
    print(f"HAS EMAIL: {int(df['Email'].map(has_value).sum())}")
    print(f"WHATSAPP: {int(df['WhatsApp'].map(has_value).sum())}")
    print(f"SKIPPED (no contact info): {skipped_no_contact}")
    print(f"\nSAVED to: {output_file}")
    print("=" * 50)

# ============================================================
# RUN
# ============================================================
if __name__ == "__main__":
    scrape_youtube_leads()
    if not os.environ.get("MENTIS_PIPELINE") and sys.stdin.isatty():
        try:
            input("Press Enter to exit...")
        except EOFError:
            pass
