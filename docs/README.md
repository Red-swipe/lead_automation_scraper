# Mentis AI Lead Pipeline

Low volume, manually reviewed outreach to Pakistani academies, coaching centres,
and tutors teaching O level, A level, Matric, or FSc.

## Run

Start `run_mentis.bat` from an interactive Windows console:

1. **Preview** runs fake generation and dry-run sending. It sends nothing.
2. **Test** sends one test message to `menttis.ai@gmail.com`.
3. **Live** requires typing `SEND N`, where N is the exact number shown for the
   capped batch.

The live sender enforces a maximum of five messages per day and five per run,
with a random 180 to 240 second gap. If fewer than five leads pass every check,
the run sends fewer. The sender stops after an SMTP error. Do not use live mode
for development or tests.

Useful commands from the repository root:

```powershell
$env:PYTHONPATH = (Join-Path (Get-Location) 'src')
python src/run_pipeline.py --fake --dry-run --skip-scrape
python src/run_pipeline.py --no-send
python tests/check_regen.py
python tests/check_llm_failover.py
python tests/check_send_rules.py
python tests/check_message_style.py
```

## Layout and local data

- `src/`: pipeline, path definitions, scraping, lead checks, message generation,
  and sending.
- `config/`: `.env`, `.env.example`, JSON configuration and products, and
  Python requirements.
- `data/leads/`: scraped and review workbooks, manual overrides, and histories.
- `data/logs/`: local pipeline logs and skipped-source records.
- `data/backups/`: timestamped local workbook backups.
- `tests/`: standalone checks.
- `docs/`: this guide and the aggregate verification report.
- `archive/`: unused legacy scripts.

All `data/` files and `config/.env` are gitignored. Keep
`send_log.txt`, `do_not_contact.txt`, and `already_contacted.txt` intact.
They prevent duplicate contact and honor opt-outs.

## Lead sources and qualification

The target cities and search queries are in `config/config.json`. The pipeline
checks Google Maps through Places API when `GOOGLE_PLACES_API_KEY` is available;
otherwise it uses public Google Maps pages with Playwright. It also uses the
YouTube Data API and each
candidate website's public contact/about/admissions pages. Captchas and blocked
pages are skipped and logged locally. The scraper records an email only when
it is visible on a checked page; it does not guess addresses.

Use `--no-send` for a scrape and filter run that also skips message generation
and the email sender.

Candidates must have evidence of a target education level and a supported
Pakistani city. Exclusions include foreign locations, IELTS-only content,
news, jobs, vloggers, and YouTube channels above 100,000 subscribers. Existing
contact history is included in deduplication. Unclear cases can be marked
manually in the `config/lead_overrides.json` using source URL keys
and Y/N decisions; unresolved cases remain pending.

## Messages and providers

Messages offer websites, AI automations, and custom software at affordable
prices. Examples are selected from website and inquiry evidence; no price,
client, or result is invented. Messages are plain text, under 90 words, and
include the existing STOP line. Prompt version is tracked so unsent old-version
messages are regenerated. Previously contacted leads remain protected.

Gemini and Groq are configured through `GEMINI_API_KEY` and `GROQ_API_KEY`,
with provider failover. YouTube expects `GOOGLE_API_KEY`. SMTP accepts
`GMAIL_SMTP_LOGIN` or `SMTP_LOGIN`, and
`GMAIL_APP_PASSWORD` or `SMTP_PASSWORD`. The Places API key was absent at
verification time, so Google Maps used its Playwright fallback.

## Review and sending safeguards

Review the local workbook in `data/leads/`. Pending cases require manual
review; do not lower qualification checks to fill a batch. The sender checks
the do-not-contact list, previously contacted records, prior LIVE sends, the
daily cap, the explicit `SEND N` confirmation, and stops on SMTP errors.
The TEST option targets only the configured test mailbox.

## WhatsApp digest

After a live run finishes sending its emails (including the 180 to 240 second
spacing), the pipeline sends one extra `multipart/alternative` digest email to
`WHATSAPP_DIGEST_RECIPIENT` (default `asjadabbas008@gmail.com`). Each valid
Pakistani mobile lead gets a tappable green `Open WhatsApp` button using a
`wa.me` link with a short pretyped message. Nothing is sent automatically on
WhatsApp.

- New env variables: `WHATSAPP_DIGEST_RECIPIENT` (defaults to
  `asjadabbas008@gmail.com` when omitted) and `WHATSAPP_DIGEST_MAX` (caps total
  ready links across both sections in a digest, defaults to `10`).
- Each digest has two ready sections: **Emailed this run** (leads emailed in
  that run with a valid Pakistani mobile) and **WhatsApp only** (qualified
  `Relevant == Y` leads with no usable email, passing quality, dedupe,
  `do_not_contact.txt`, `already_contacted.txt`, LIVE `send_log.txt`, and
  review-flag checks, sorted by target level match, Pakistani city, and
  smaller subscriber count first).
- WhatsApp-only messages are generated directly via `generate_whatsapp_message`
  with its validation, retry, and safe fallback template (never depending on
  `Outreach Message`, and never dropped if LLM providers fail).
- The digest is sent in LIVE mode whenever at least 1 ready link exists across
  either section, even if 0 emails were sent in that run.
- Tracking columns added safely to the review workbook: `raw_phone`,
  `whatsapp_number`, `whatsapp_message`, `whatsapp_link_sent_at`, and
  `whatsapp_status` (`link_ready`, `link_sent_in_digest`, `no_whatsapp`).
- Leads already marked `link_sent_in_digest` (or with `whatsapp_link_sent_at`
  set) are never resent in a later digest.
- Invalid or landline numbers for emailed-this-run leads appear in a separate
  **Needs manual check** table with their raw number and no WhatsApp link.
- Digest failures are logged to `data/logs/whatsapp_digest.log` and never stop
  or roll back sent emails.

Preview the digest locally without SMTP or LLM calls:

```powershell
$env:PYTHONPATH = (Join-Path (Get-Location) 'src')
python src/send_emails.py --fake --dry-run
# or directly:
python src/whatsapp_digest.py
```

The HTML preview is saved to `outputs/whatsapp_digest_preview.html` (gitignored).
