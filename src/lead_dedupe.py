"""Shared conservative identity deduplication for new lead candidates."""
from pathlib import Path
import re
from urllib.parse import urlparse
import pandas as pd
from paths import DATA_DIR, LOG_DIR

def identity_keys(row):
    keys=set()
    email=str(row.get("Email", "") or "").strip().casefold()
    if "@" in email:
        keys.add("email:"+email)
        keys.add("domain:"+email.rsplit("@",1)[1])
    for field in ("Website", "Website URL"):
        value=str(row.get(field, "") or "").strip()
        if value:
            host=urlparse(value if "://" in value else "https://"+value).hostname
            if host:
                host=host.lower().removeprefix("www.")
                if host not in {"youtube.com", "www.youtube.com", "linkedin.com", "www.linkedin.com"}: keys.add("domain:"+host)
    phone=re.sub(r"\D", "", str(row.get("Phone", "") or row.get("Phone Number", "") or ""))
    if len(phone)>=7: keys.add("phone:"+phone)
    name=re.sub(r"[^a-z0-9]", "", str(row.get("Channel Name", "") or "").casefold())
    if len(name)>=4: keys.add("name:"+name)
    return keys

def history_keys():
    keys=set()
    email_re=re.compile(r"[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}",re.I)
    phone_re=re.compile(r"(?<!\d)(?:\+?\d[\d ()-]{7,}\d)(?!\d)")
    for path in LOG_DIR.glob("*.txt"):
        try: lines=path.read_text(encoding="utf-8",errors="ignore").splitlines()
        except OSError: continue
        for line in lines:
            if path.name == "send_log.txt" and not ("mode=LIVE" in line and "| sent |" in line):
                continue
            if path.name != "send_log.txt":
                first=line.split("|",1)[0].strip()
                normalized=re.sub(r"[^a-z0-9]", "", first.casefold())
                if len(normalized)>=4:keys.add("name:"+normalized)
            for email in email_re.findall(line):
                email=email.casefold();keys.add("email:"+email);keys.add("domain:"+email.rsplit("@",1)[1])
            for phone in phone_re.findall(line):
                digits=re.sub(r"\D", "", phone)
                if len(digits)>=7:keys.add("phone:"+digits)
    # Historical workbook copies count as existing identities; data stays local and ignored.
    for path in (DATA_DIR/"leads").glob("*.xlsx"):
        try:
            book=pd.read_excel(path)
            for _,row in book.iterrows():keys.update(identity_keys(row))
        except Exception:continue
    return keys

def keep_new_rows(new_df, existing_df=None):
    seen=history_keys()
    if existing_df is not None:
        for _,row in existing_df.iterrows():seen.update(identity_keys(row))
    kept=[]
    for idx,row in new_df.iterrows():
        keys=identity_keys(row)
        if keys and keys & seen:continue
        kept.append(idx);seen.update(keys)
    return new_df.loc[kept].copy()
