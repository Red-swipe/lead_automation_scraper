"""Fact based, plain text outreach prompt builder for Mentis AI."""
import json
from paths import PRODUCTS_FILE

SENDER_NAME="Asjad from Mentis AI"
PROMPT_VERSION="v6"
OFFER_SENTENCE="At Mentis AI we build websites, AI automations and custom software for academies at affordable prices."

def subject_for(channel_name):
    return f"Websites and automation for {str(channel_name).strip()}"

def load_products():
    return json.loads(PRODUCTS_FILE.read_text(encoding="utf-8"))["products"]

def _levels(value):
    raw=[x.strip() for x in str(value or "").replace("/",",").split(",") if x.strip()]
    normalized=[]
    for level in raw:
        level=level.replace("O Levels","O level").replace("A Levels","A level")
        if level not in normalized:normalized.append(level)
    if len(normalized)>1:return ", ".join(normalized[:-1])+" and "+normalized[-1]
    return normalized[0] if normalized else ""

def _example(lead):
    notes=str(lead.get("website_notes", "")).casefold()
    website=str(lead.get("website", "") or "").strip()
    text=(str(lead.get("description", ""))+" "+str(lead.get("admission_signal", ""))).casefold()
    if not website or "no website found" in notes:
        return "For example, we can build an admissions website with a student portal and answer questions on WhatsApp."
    if "load time over 3 seconds" in notes:
        return "For example, we can review the slower pages, answer admission questions on WhatsApp and send fee reminders."
    if any(x in text for x in ("many admission inquiries","repeated admission questions","frequent admission inquiries")):
        return "For example, we can answer repeated admission questions on WhatsApp and send fee reminders automatically."
    return "For example, we can answer admission questions on WhatsApp, send fee reminders automatically or build a student portal."

def _first_fact(lead):
    name=str(lead.get("channel_name", "")).strip()
    city=str(lead.get("city", "")).strip()
    levels=_levels(lead.get("levels_taught", ""))
    subject=f"{levels} classes" if levels else "academic classes"
    where=f" in {city}" if city else ""
    return f"I saw that {name} teaches {subject}{where}."

def sample_message(lead):
    """Deterministic fake message used by fake mode and offline checks."""
    name=str(lead.get("channel_name", "")).strip()
    target="academies" if str(lead.get("lead_type", "academy"))=="academy" else "education providers"
    offer=OFFER_SENTENCE if target=="academies" else f"At Mentis AI we build websites, AI automations and custom software for {target} at affordable prices."
    return "Assalam o Alaikum,\n\n"+_first_fact(lead)+"\n"+offer+"\n"+_example(lead)+"\nWould a short call be useful?\n\nAsjad from Mentis AI"

def build_prompt(lead):
    name=str(lead.get("channel_name", "")).strip()
    levels=_levels(lead.get("levels_taught", ""))
    return f"""Write a short, plain text outreach email for Mentis AI using only these public lead facts.

Name: {name}
Levels taught: {levels}
City: {str(lead.get('city',''))}
Description: {str(lead.get('description',''))[:500]}
Website notes: {str(lead.get('website_notes',''))[:250]}

Use this structure exactly:
Assalam o Alaikum,

{_first_fact(lead)}
{OFFER_SENTENCE}
{_example(lead)}
Would a short call be useful?

Asjad from Mentis AI

The message must be under 90 words. Do not use hyphens, dashes, links, prices, invented numbers, clients, results, or claims about a problem unless the website notes support it. Say affordable. Preserve the greeting and signature. Return only the message text."""
