"""Enrich candidate rows from public academy websites, without guessing contacts."""
import os,re,time,json,shutil
from datetime import datetime, timezone
from html import unescape
from urllib.parse import urljoin,urlparse
import requests
import pandas as pd
from paths import LEADS_FILE, LOG_DIR, CONFIG_FILE, BACKUP_DIR

TIMEOUT=10
EMAIL_RE=re.compile(r"[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}",re.I)
PHONE_RE=re.compile(r"(?:\+?92|0)[0-9 ()-]{8,15}")
LINK_RE=re.compile(r"contact|about|admission|reach[-_ ]?us",re.I)

def log_skip(url,reason):
    LOG_DIR.mkdir(parents=True,exist_ok=True)
    with (LOG_DIR/"scrape_skips.txt").open("a",encoding="utf-8") as f:
        f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} | website {reason} | {url}\n")

def extract_contact_details(start_url,cities):
    urls=[start_url]; host=urlparse(start_url).hostname; seen=set()
    result={"email":"","email_source":"","phone":"","city":"","levels":"","notes":[]}
    while urls and len(seen)<3:
        current=urls.pop(0)
        if current in seen:continue
        seen.add(current)
        started=time.monotonic()
        try: response=requests.get(current,timeout=TIMEOUT,headers={"User-Agent":"MentisAILeadResearch/1.0"},allow_redirects=True)
        except requests.exceptions.RequestException as exc:
            result["notes"].append(type(exc).__name__);log_skip(current,"request failed");continue
        elapsed=time.monotonic()-started
        html=response.text or ""; lower=html.casefold()
        if response.status_code in (401,403,429,503) or any(x in lower for x in ("captcha","verify you are human","unusual traffic")):
            result["notes"].append("blocked or captcha; skipped");log_skip(current,"blocked or captcha");continue
        if response.status_code>=400: result["notes"].append(f"HTTP {response.status_code}");continue
        text=unescape(re.sub(r"<[^>]+>"," ",html))
        if elapsed>3 and "load time over 3 seconds" not in result["notes"]:result["notes"].append("load time over 3 seconds")
        if current==start_url and not start_url.casefold().startswith("https://"):result["notes"].append("no https")
        if current==start_url and not re.search(r'<meta[^>]+name=["\']viewport["\']',html,re.I):result["notes"].append("mobile viewport: no")
        if not result["email"]:
            found=EMAIL_RE.findall(text)
            if found:result["email"]=found[0].rstrip(".,;:!?)");result["email_source"]=response.url
        if not result["phone"]:
            match=PHONE_RE.search(text)
            if match:result["phone"]=re.sub(r"\s+"," ",match.group(0)).strip()
        if not result["city"]:
            result["city"]=next((c for c in cities if c.casefold() in text.casefold()),"")
        if not result["levels"]:
            result["levels"] = ", ".join(level for level in ("O level","A level","Matric","FSc") if level.casefold() in text.casefold() or (level=="FSc" and "f.sc" in text.casefold()))
        for href in re.findall(r"href=[\"']([^\"']+)[\"']",html,re.I):
            link=urljoin(response.url,unescape(href)).split("#",1)[0]; parsed=urlparse(link)
            if parsed.scheme in ("http","https") and parsed.hostname==host and LINK_RE.search(parsed.path) and link not in seen and link not in urls:urls.append(link)
        if result["email"] and result["phone"] and result["city"] and result["levels"]:break
    return result

def main():
    if not LEADS_FILE.exists():print("Candidate workbook missing.");return 1
    df=pd.read_excel(LEADS_FILE).fillna("")
    BACKUP_DIR.mkdir(parents=True,exist_ok=True)
    backup=BACKUP_DIR/f"mentis_leads_before_website_{time.strftime('%Y%m%d_%H%M%S')}.xlsx"
    shutil.copy2(LEADS_FILE,backup)
    for col in ("City","Levels Taught","Phone","Email Source URL","Website URL","Website Notes","Website Checked At"):
        if col not in df:df[col]=""
    try:
        cfg=json.loads(CONFIG_FILE.read_text(encoding="utf-8"));cities=cfg.get("cities",[]);limit=int(cfg.get("website_enrichment_limit",25))
    except (OSError,json.JSONDecodeError):cities=[];limit=25
    checked=skipped=0; now=datetime.now(timezone.utc)
    for i,row in df.iterrows():
        if checked>=limit:break
        site=str(row.get("Website","") or "").strip()
        if not site or site.lower().startswith(("https://whatsapp.com","https://chat.whatsapp.com","https://wa.me","https://t.me")):
            skipped+=1;continue
        stamp=str(row.get("Website Checked At","") or "").strip()
        if stamp:
            try:
                if (now-datetime.fromisoformat(stamp)).days<30:continue
            except ValueError:pass
        if not site.startswith(("http://","https://")):site="https://"+site
        details=extract_contact_details(site,cities)
        if not str(row.get("Email","") or "").strip() and details["email"]:
            df.at[i,"Email"]=details["email"];df.at[i,"Email Source URL"]=details["email_source"]
        elif str(row.get("Email Source URL","") or "").strip()=="" and str(row.get("Email","") or "").strip():
            df.at[i,"Email Source URL"]=str(row.get("Source URL","") or "")
        if not str(row.get("Phone","") or "").strip() and details["phone"]:df.at[i,"Phone"]=details["phone"]
        if not str(row.get("City","") or "").strip() and details["city"]:df.at[i,"City"]=details["city"]
        if not str(row.get("Levels Taught","") or "").strip() and details["levels"]:df.at[i,"Levels Taught"]=details["levels"]
        df.at[i,"Website URL"]=site
        df.at[i,"Website Notes"]="; ".join(details["notes"])
        df.at[i,"Website Checked At"]=now.isoformat(timespec="seconds")
        checked+=1
    tmp=LEADS_FILE.with_name(LEADS_FILE.name+".tmp.xlsx");df.to_excel(tmp,index=False);os.replace(tmp,LEADS_FILE)
    print(f"Website enrichment: {checked} websites checked; {skipped} rows had no usable website; contact data was recorded only when found on a page.")
    return 0

if __name__=="__main__":raise SystemExit(main())
