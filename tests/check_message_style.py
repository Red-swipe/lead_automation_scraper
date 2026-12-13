"""Offline checks for the current outreach format; all lead data is fictional."""
import sys
from pathlib import Path
from validate_message import validate_message
from prompt_builder import subject_for, sample_message, PROMPT_VERSION

SAMPLE={"channel_name":"Example Academy","levels_taught":"O level, A level","city":"Islamabad","description":"Example Academy teaches O level and A level classes in Islamabad.","website":"https://example.com","website_notes":"","lead_type":"academy"}


def check(label, condition):
    print(("PASS" if condition else "FAIL")+" | "+label)
    return bool(condition)

def main():
    message=sample_message(SAMPLE)
    ok,reasons=validate_message(message,"Example Academy",SAMPLE["description"],"Islamabad O level A level",0,False)
    fails=[]
    if not check("current prompt version is bumped",PROMPT_VERSION=="v6"):fails.append("version")
    if not check("sample follows new greeting and offer",ok):fails.append("sample valid")
    if not check("validator counts the STOP line under 90 words",len((message+"\nIf you would rather not hear from me, just reply STOP and I will not email again.").split())<90):fails.append("word count")
    if not check("subject uses the requested academy format",subject_for("Example Academy")=="Websites and automation for Example Academy"):fails.append("subject")
    if not check("email contains no hyphen",not any(ch in message for ch in "-\u2010\u2011\u2012\u2013\u2014\u2015\u2212")):fails.append("hyphen")
    old=message.replace("Assalam o Alaikum,\n\n","").replace("At Mentis AI we build websites, AI automations and custom software for academies at affordable prices.","Mentis AI builds AI assistants that answer student inquiries on WhatsApp, plus fee reminders and websites.")
    if not check("old format without greeting fails",not validate_message(old,"Example Academy",SAMPLE["description"],"Islamabad O level A level",0,False)[0]):fails.append("old format")
    long_message=message.replace("Would a short call be useful?","Would a short call be useful? "+("Please let me know. "*30))
    if not check("overlong messages fail",not validate_message(long_message,"Example Academy",SAMPLE["description"],"Islamabad O level A level",0,False)[0]):fails.append("long")
    print("ALL STYLE CHECKS PASSED" if not fails else f"STYLE CHECKS FAILED: {len(fails)}")
    return 1 if fails else 0

if __name__=="__main__":raise SystemExit(main())
