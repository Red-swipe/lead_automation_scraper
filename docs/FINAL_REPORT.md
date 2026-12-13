# Mentis AI Lead Pipeline: Final Report

## Scope and safety

The project was reorganized and updated through the qualification, message, and
sending phases. A full folder backup was created on the Desktop before edits.
The local and GitHub repository versions matched at the starting commit; local
ignored data was preserved separately. Existing workbooks were copied into
`data/`; all 21 workbook row counts matched before and after migration. The
send log, do-not-contact list, and already-contacted list were byte-identical
after migration and remained unchanged during the scrape and verification.

No lead email was sent. The fake dry run used fictional example.com data, and
the sender history remained unchanged.

## Scrape and qualification

The real scrape returned 120 candidate rows, primarily from YouTube. Google
Maps returned no rows, and public LinkedIn returned no candidates. Website
checks visited 15 candidate sites; blocked/captcha and request failures were
skipped and recorded locally. The scrape contained 81 email values, but those
are stored only in ignored local data.

After conservative rules and existing-history deduplication, zero candidates
qualified for outreach; four remained pending manual review. No quality rule
was relaxed to fill a batch. The prior workbook was retained in local backups.

## Message and sender checks

Messages now use prompt version v6, stay under 90 words, include the STOP line,
and offer websites, AI automations, and custom software at affordable prices.
Old unsent versions are eligible for regeneration. Already-contacted rows stay
protected, including under forced regeneration.

Sending is capped at five messages per run and per day with a random 180 to 240
second delay. A normal live run still requires exact `SEND N` confirmation.
The test mode uses the configured test mailbox; no lead recipient was used in
testing.

## Verification

- Python compilation completed successfully.
- Regeneration, provider failover, send-rule, and message-style checks passed.
- The full fake dry run through `run_mentis.bat` completed without sending.
- Gemini and Groq credentials were present, but the provider connectivity check
  could not reach either provider (`ProviderUnavailable`); no credential values
  were printed.
- `GOOGLE_API_KEY` and SMTP login/password variable names were present.
  `GOOGLE_PLACES_API_KEY` was absent, so the Playwright fallback was used.
- Playwright MCP registration and Chromium installation completed.

## Remaining action

Review the four pending candidates locally and configure a working Gemini or
Groq connection before using provider-assisted clarification. No real lead
sample is reproduced in this tracked report; current qualification produced no
approved leads from which to make source-backed outreach examples.
