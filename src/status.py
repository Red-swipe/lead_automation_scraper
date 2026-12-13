"""Read-only aggregate lead status; never prints lead identity details."""
from pathlib import Path
import os
import pandas as pd
from dotenv import load_dotenv
from paths import ENV_FILE, REVIEW_FILE
from send_emails import build_batch, count_sent_today

load_dotenv(ENV_FILE)

def key_status(name):
    value=(os.getenv(name) or "").strip().strip("\"' ")
    return f"{name}: {'present' if value else 'missing'}"

def main():
    if not REVIEW_FILE.exists():
        print("Review workbook is missing.")
        return 1
    df=pd.read_excel(REVIEW_FILE).fillna("")
    rel=df.get("Relevant",pd.Series(dtype=str)).astype(str).str.upper()
    validation=df.get("Validation",pd.Series(dtype=str)).astype(str).str.upper()
    messages=df.get("Outreach Message",pd.Series([""]*len(df))).astype(str).str.strip()
    print(f"Rows: {len(df)} | relevant Y={sum(rel == 'Y')} N={sum(rel == 'N')} pending={sum(rel == '?')}")
    print(f"Messages: PASS={sum(validation == 'PASS')} FAIL={sum(validation.str.startswith('FAIL'))} missing={sum(messages == '')}")
    print(f"Eligible rows: {len(build_batch(df))} | LIVE sends today: {count_sent_today()}")
    print("Keys:")
    print(key_status("GEMINI_API_KEY")); print(key_status("GROQ_API_KEY"))
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
