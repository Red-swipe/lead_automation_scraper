"""Read public LinkedIn company search results without authentication."""
import json, re, time
from urllib.parse import quote_plus
from playwright.sync_api import sync_playwright
import pandas as pd
from paths import CONFIG_FILE, LEADS_FILE, LEADS_DIR, LOG_DIR
from lead_dedupe import keep_new_rows

def _log(reason, query):
    LOG_DIR.mkdir(parents=True,exist_ok=True)
    with (LOG_DIR/"scrape_skips.txt").open("a",encoding="utf-8") as f:
        f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} | LinkedIn {reason} | {query}\n")

def main():
    cfg=json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
    cities=cfg.get("cities",[])
    levels=cfg.get("education_levels",[])
    rows=[]; skipped=0
    with sync_playwright() as p:
        browser=p.chromium.launch(headless=True)
        page=browser.new_page(locale="en-PK")
        try:
            for city in cities:
                for level in levels:
                    query=f"{level} academy coaching centre {city} Pakistan"
                    url="https://www.linkedin.com/search/results/companies/?keywords="+quote_plus(query)
                    try:
                        page.goto(url,wait_until="domcontentloaded",timeout=20000)
                        page.wait_for_timeout(1200)
                        body=page.locator("body").inner_text(timeout=4000).casefold()
                        if any(term in body for term in ("captcha","verify you are human","sign in to view","join linkedin")):
                            _log("login wall or captcha; skipped",query); skipped+=1; continue
                        items=page.locator('a[href*="/company/"]').evaluate_all("""els => els.map(a => ({name:(a.innerText||a.getAttribute('aria-label')||'').trim(),url:a.href})).filter(x=>x.name&&x.url)""")
                        for item in items:
                            name=re.sub(r"\s+"," ",item["name"]).strip()
                            if not name:continue
                            rows.append({"Channel Name":name,"Subscribers":0,"Videos":0,"Country":"PK","City":city,"Levels Taught":level,"Phone":"","Email":"","Email Source URL":"","Source URL":url,"WhatsApp":"","Website":"","Channel URL":item["url"].split("?")[0],"Lead Quality":"","Has Contact Info":"No","Description Snippet":"","Found Via Query":f"LinkedIn public results: {query}"})
                    except Exception as exc:
                        _log(f"page skipped ({type(exc).__name__})",query); skipped+=1
        finally:
            browser.close()
    if rows:
        new=pd.DataFrame(rows); old=pd.read_excel(LEADS_FILE) if LEADS_FILE.exists() else None
        before=len(new); new=keep_new_rows(new,old)
        if new.empty:
            print(f"LinkedIn public search: 0 new candidates; {before} duplicates suppressed; {skipped} pages skipped")
            return 0
        merged=pd.concat([new,old],ignore_index=True) if old is not None else new
        if old is not None:
            from shutil import copy2
            from paths import BACKUP_DIR
            BACKUP_DIR.mkdir(parents=True,exist_ok=True)
            copy2(LEADS_FILE,BACKUP_DIR/f"mentis_leads_before_linkedin_{time.strftime('%Y%m%d_%H%M%S')}.xlsx")
        LEADS_DIR.mkdir(parents=True,exist_ok=True); merged.to_excel(LEADS_FILE,index=False)
        print(f"LinkedIn public search: {len(new)} new candidates; {before-len(new)} duplicates suppressed; {skipped} pages skipped")
    else: print(f"LinkedIn public search: no candidates; {skipped} pages skipped")
    return 0

if __name__=="__main__": raise SystemExit(main())
