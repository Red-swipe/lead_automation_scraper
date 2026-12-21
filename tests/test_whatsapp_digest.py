import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import whatsapp_digest as wd


class PhoneNormalizationTests(unittest.TestCase):
    def test_valid_pakistani_formats(self):
        cases = {
            "03001234567": "923001234567",
            "+92 300 1234567": "923001234567",
            "0092300 1234567": "923001234567",
            "923001234567": "923001234567",
            "(0300)-123.4567": "923001234567",
            "+92-321-9876543": "923219876543",
            "3001234567": "923001234567",
        }
        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                norm, reason = wd.normalize_pakistani_phone(raw)
                self.assertEqual(norm, expected)
                self.assertEqual(reason, "ok")

    def test_invalid_and_landline_numbers(self):
        cases = [
            "",
            "   ",
            "0511234567",
            "+92 51 2345678",
            "042-35812345",
            "02112345678",
            "12345",
            "92300123456789",
            "not-a-phone",
        ]
        for raw in cases:
            with self.subTest(raw=raw):
                norm, reason = wd.normalize_pakistani_phone(raw)
                self.assertIsNone(norm)
                self.assertTrue(reason)

    def test_pick_best_phone_prefers_valid_site_mobile(self):
        raw, norm, reason = wd.pick_best_phone(
            site_phones=["051-2223344", "+92 300 1112233"],
            listing_phones=["0321-9998888"],
        )
        self.assertEqual(norm, "923001112233")
        self.assertIn("site", reason)
        self.assertEqual(raw, "+92 300 1112233")

    def test_pick_best_phone_falls_back_to_listing_mobile(self):
        raw, norm, reason = wd.pick_best_phone(
            site_phones=["051-2223344"],
            listing_phones=["0321-9998888"],
        )
        self.assertEqual(norm, "923219998888")
        self.assertIn("listing", reason)
        self.assertEqual(raw, "0321-9998888")


class LinkBuilderTests(unittest.TestCase):
    def test_build_whatsapp_link_encodes_tricky_characters(self):
        msg = "Assalamualaikum Sir's Academy?\nWe build AI & sites — شکریہ"
        link = wd.build_whatsapp_link("+92 300 1234567", msg)
        self.assertTrue(link.startswith("https://wa.me/923001234567?text="))
        query = link.split("?text=", 1)[1]
        self.assertNotIn("+", query)
        self.assertNotIn(" ", query)
        self.assertIn("%20", query)
        self.assertIn("%0A", query)
        self.assertIn("%27", query)  # apostrophe
        self.assertIn("%3F", query)  # question mark
        self.assertIn("%26", query)  # ampersand
        self.assertIn("%D8%B4%DA%A9%D8%B1%DB%8C%DB%81", query)  # Urdu شکریہ


class MessageValidationTests(unittest.TestCase):
    def test_fallback_message_passes_validation(self):
        msg = wd.fallback_whatsapp_message({"channel_name": "Alpha O-Level Academy"})
        ok, reasons = wd.validate_whatsapp_message(msg)
        self.assertTrue(ok, reasons)
        self.assertLessEqual(len(msg), 450)
        self.assertNotIn("-", msg)
        self.assertIn("Alpha O Level Academy", msg)

    def test_rejects_hyphen_brackets_and_placeholder(self):
        bad_messages = [
            "Assalamualaikum, we build low-cost sites for academies. Open to a look?",
            "Assalamualaikum, we build sites for {academy}. Open to a look?",
            "Assalamualaikum, we build sites for [academy]. Open to a look?",
            "Assalamualaikum, we build sites for <academy>. Open to a look?",
            "Assalamualaikum, this is a placeholder message for your academy. Open?",
            "Assalamualaikum, " + ("word " * 100) + "open?",
            "Hello, we build websites for academies. Open to a look?",
            "Assalamualaikum, great day 😀🎉🔥 open to a look?",
        ]
        for msg in bad_messages:
            with self.subTest(msg=msg[:40]):
                ok, _ = wd.validate_whatsapp_message(msg)
                self.assertFalse(ok)

    def test_generate_retries_once_then_uses_fallback(self):
        calls = []

        def bad_llm(prompt):
            calls.append(prompt)
            return "Assalamualaikum, we make low-cost tools [name]. Open?", "gemini:test"

        msg, provider = wd.generate_whatsapp_message({"channel_name": "Bright Academy"}, llm_fn=bad_llm)
        self.assertEqual(len(calls), 2)
        self.assertEqual(provider, "fallback")
        self.assertTrue(wd.validate_whatsapp_message(msg)[0])
        self.assertIn("Bright Academy", msg)

    def test_generate_returns_valid_llm_output(self):
        def good_llm(_prompt):
            return (
                "Assalamualaikum, saw Bright Academy online. We build websites, AI automations "
                "and custom software at a low price for academies. Would you be open to a quick look?",
                "groq:llama",
            )

        msg, provider = wd.generate_whatsapp_message({"channel_name": "Bright Academy"}, llm_fn=good_llm)
        self.assertEqual(provider, "groq:llama")
        self.assertTrue(wd.validate_whatsapp_message(msg)[0])


class DigestBuilderAndDedupeTests(unittest.TestCase):
    def test_digest_html_and_text_with_mixed_leads(self):
        df = pd.DataFrame([
            {
                "Channel Name": "First Academy",
                "Channel URL": "https://example.com/1",
                "City": "Lahore",
                "Relevant": "Y",
                "Phone": "03001234567",
                "WhatsApp": "",
            },
            {
                "Channel Name": "Landline Academy",
                "Channel URL": "https://example.com/2",
                "City": "Islamabad",
                "Relevant": "Y",
                "Phone": "051-2345678",
                "WhatsApp": "",
            },
            {
                "Channel Name": "Already Sent Academy",
                "Channel URL": "https://example.com/3",
                "City": "Karachi",
                "Relevant": "Y",
                "Phone": "03211234567",
                "WhatsApp": "",
                "whatsapp_status": wd.STATUS_LINK_SENT,
                "whatsapp_link_sent_at": "2026-12-20 10:00:00",
            },
            {
                "Channel Name": "Emailed Academy",
                "Channel URL": "https://example.com/4",
                "City": "Rawalpindi",
                "Relevant": "Y",
                "Phone": "+92 333 4445566",
                "WhatsApp": "",
            },
        ])

        with patch.object(wd, "_load_blocked_identities", return_value=(set(), set())):
            ready, manual = wd.prepare_digest_leads(
                df,
                emailed_urls=[
                    "https://example.com/2",
                    "https://example.com/3",
                    "https://example.com/4",
                ],
                fake=True,
            )
        # Emailed this run comes first, followed by WhatsApp-only leads; Already Sent Academy excluded.
        self.assertEqual([r["name"] for r in ready], ["Emailed Academy", "First Academy"])
        self.assertEqual(ready[0]["section"], "emailed")
        self.assertEqual(ready[0]["email_status"], "Emailed this run")
        self.assertEqual(ready[1]["section"], "whatsapp_only")
        self.assertEqual(ready[1]["email_status"], "WhatsApp only")
        self.assertEqual([m["name"] for m in manual], ["Landline Academy"])
        self.assertEqual(manual[0]["raw_phone"], "051-2345678")

        html_out = wd.build_digest_html("21 Dec 2026", 1, ready, manual)
        self.assertIn("21 Dec 2026", html_out)
        self.assertIn("Emailed this run", html_out)
        self.assertIn("WhatsApp only", html_out)
        self.assertIn("Emailed Academy", html_out)
        self.assertIn("First Academy", html_out)
        self.assertIn("Open WhatsApp", html_out)
        self.assertIn("#25D366", html_out)
        self.assertIn("padding:12px 14px", html_out)
        self.assertIn("Needs manual check", html_out)
        self.assertIn("051-2345678", html_out)
        self.assertIn("https://wa.me/923334445566?text=", html_out)

        text_out = wd.build_digest_text("21 Dec 2026", 1, ready, manual)
        self.assertIn("Emailed this run", text_out)
        self.assertIn("WhatsApp only", text_out)
        self.assertIn("Emailed Academy", text_out)
        self.assertIn("First Academy", text_out)
        self.assertIn("https://wa.me/923334445566?text=", text_out)
        self.assertIn("051-2345678", text_out)

        self.assertEqual(wd.build_digest_subject("21 Dec 2026", 2), "WhatsApp links, 21 Dec 2026, 2 leads")
        self.assertEqual(wd.build_digest_subject("21 Dec 2026", 1), "WhatsApp links, 21 Dec 2026, 1 lead")

    def test_digest_respects_whatsapp_digest_max_cap_and_two_sections(self):
        rows = []
        emailed_urls = []
        for i in range(20):
            url = f"https://example.com/{i}"
            rows.append({
                "Channel Name": f"Academy {i}",
                "Channel URL": url,
                "City": "Lahore",
                "Relevant": "Y",
                "Phone": f"030012345{i:02d}",
                "WhatsApp": "",
                "Email": f"a{i}@example.com" if i < 18 else "",
            })
            if i < 18:
                emailed_urls.append(url)
        df = pd.DataFrame(rows)

        with patch.object(wd, "_load_blocked_identities", return_value=(set(), set())):
            # Default cap is 10 when WHATSAPP_DIGEST_MAX is not set.
            with patch.dict("os.environ", {}, clear=False):
                import os
                os.environ.pop("WHATSAPP_DIGEST_MAX", None)
                self.assertEqual(wd.get_digest_max(), 10)
                ready, _manual = wd.prepare_digest_leads(df.copy(), emailed_urls=emailed_urls, fake=True)
                self.assertEqual(len(ready), 10)

            # Custom WHATSAPP_DIGEST_MAX caps ready leads.
            with patch.dict("os.environ", {"WHATSAPP_DIGEST_MAX": "3"}):
                ready, _manual = wd.prepare_digest_leads(df.copy(), emailed_urls=emailed_urls, fake=True)
                self.assertEqual(len(ready), 3)
                self.assertEqual([r["name"] for r in ready], ["Academy 0", "Academy 1", "Academy 2"])

            # When emailed_urls is empty, WhatsApp-only leads (no usable email) are included.
            with patch.dict("os.environ", {"WHATSAPP_DIGEST_MAX": "10"}):
                ready, manual = wd.prepare_digest_leads(df.copy(), emailed_urls=[], fake=True)
                self.assertEqual([r["name"] for r in ready], ["Academy 18", "Academy 19"])
                self.assertEqual(manual, [])

    def test_two_section_ordering_and_cap_of_10(self):
        rows = [
            {
                "Channel Name": "Emailed One",
                "Channel URL": "https://example.com/e1",
                "City": "Lahore",
                "Relevant": "Y",
                "Email": "e1@example.com",
                "Phone": "03001110001",
                "Levels Taught": "O Level",
                "Subscribers": 5000,
            },
            {
                "Channel Name": "Emailed Two",
                "Channel URL": "https://example.com/e2",
                "City": "Karachi",
                "Relevant": "Y",
                "Email": "e2@example.com",
                "Phone": "03001110002",
                "Levels Taught": "Matric",
                "Subscribers": 6000,
            },
            # WhatsApp-only: 2 target levels, PK city, smaller size -> should rank highest
            {
                "Channel Name": "WA Best Small",
                "Channel URL": "https://example.com/wa1",
                "City": "Lahore",
                "Country": "PK",
                "Relevant": "Y",
                "Email": "",
                "Phone": "03002220001",
                "Levels Taught": "O Level, A Level",
                "Subscribers": 200,
            },
            # WhatsApp-only: 2 target levels, PK city, larger size -> after WA Best Small
            {
                "Channel Name": "WA Best Large",
                "Channel URL": "https://example.com/wa2",
                "City": "Islamabad",
                "Country": "PK",
                "Relevant": "Y",
                "Email": "",
                "Phone": "03002220002",
                "Levels Taught": "O Level, A Level",
                "Subscribers": 8000,
            },
            # WhatsApp-only: 1 target level, non-PK city -> lower than PK city
            {
                "Channel Name": "WA NonPK",
                "Channel URL": "https://example.com/wa3",
                "City": "Dubai",
                "Country": "",
                "Relevant": "Y",
                "Email": "",
                "Phone": "03002220003",
                "Levels Taught": "IGCSE",
                "Subscribers": 100,
            },
        ]
        # Add 7 more WhatsApp-only PK leads with 1 target level so total candidates > 10
        for i in range(7):
            rows.append({
                "Channel Name": f"WA Mid {i}",
                "Channel URL": f"https://example.com/wam{i}",
                "City": "Karachi",
                "Country": "PK",
                "Relevant": "Y",
                "Email": "",
                "Phone": f"0300333000{i}",
                "Levels Taught": "Matric",
                "Subscribers": 300 + i * 100,
            })

        df = pd.DataFrame(rows)
        with patch.object(wd, "_load_blocked_identities", return_value=(set(), set())):
            ready, _manual = wd.prepare_digest_leads(
                df,
                emailed_urls=["https://example.com/e1", "https://example.com/e2"],
                fake=True,
                max_ready=10,
            )

        self.assertEqual(len(ready), 10)
        self.assertEqual([r["name"] for r in ready[:4]], [
            "Emailed One",
            "Emailed Two",
            "WA Best Small",
            "WA Best Large",
        ])
        self.assertNotIn("WA NonPK", [r["name"] for r in ready])

    def test_whatsapp_only_fallback_when_both_providers_fail(self):
        from llm_client import ProviderUnavailable

        df = pd.DataFrame([{
            "Channel Name": "Fallback Coaching",
            "Channel URL": "https://example.com/fb",
            "City": "Lahore",
            "Relevant": "Y",
            "Email": "",
            "Phone": "03001234567",
            "Levels Taught": "O Level",
        }])

        def failing_llm(_prompt):
            raise ProviderUnavailable("Both providers unavailable: gemini=429 quota, groq=timeout")

        with patch.object(wd, "_load_blocked_identities", return_value=(set(), set())):
            ready, manual = wd.prepare_digest_leads(df, emailed_urls=[], llm_fn=failing_llm, fake=False)

        self.assertEqual(manual, [])
        self.assertEqual(len(ready), 1)
        self.assertEqual(ready[0]["name"], "Fallback Coaching")
        self.assertEqual(ready[0]["provider"], "fallback")
        self.assertTrue(ready[0]["whatsapp_link"].startswith("https://wa.me/923001234567?text="))

    def test_send_digest_sends_when_zero_emailed_but_whatsapp_only_exists(self):
        df = pd.DataFrame([{
            "Channel Name": "WA Only Academy",
            "Channel URL": "https://example.com/waonly",
            "City": "Lahore",
            "Relevant": "Y",
            "Email": "",
            "Phone": "03001234567",
            "WhatsApp": "",
        }])
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "review.xlsx"
            df.to_excel(path, index=False)
            with patch.object(wd, "_load_blocked_identities", return_value=(set(), set())), \
                    patch.object(wd, "send_multipart_email") as smtp_mock:
                ok = wd.send_whatsapp_digest(
                    df, path, [], 0,
                    "smtp.gmail.com", 465, "u", "p", "Sender", "s@example.com", fake=True
                )
            self.assertTrue(ok)
            smtp_mock.assert_called_once()
            self.assertEqual(df.at[0, "whatsapp_status"], wd.STATUS_LINK_SENT)
            self.assertTrue(str(df.at[0, "whatsapp_link_sent_at"]).strip())

    def test_send_digest_failure_does_not_raise_or_mark_sent(self):
        df = pd.DataFrame([{
            "Channel Name": "Alpha Academy",
            "Channel URL": "https://example.com/a",
            "City": "Lahore",
            "Relevant": "Y",
            "Phone": "03001234567",
            "WhatsApp": "",
        }])
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "review.xlsx"
            df.to_excel(path, index=False)
            with patch.object(wd, "send_multipart_email", side_effect=RuntimeError("SMTP down")):
                ok = wd.send_whatsapp_digest(
                    df, path, ["https://example.com/a"], 1,
                    "smtp.gmail.com", 465, "u", "p", "Sender", "s@example.com", fake=True
                )
            self.assertFalse(ok)
            self.assertNotEqual(df.at[0, "whatsapp_status"], wd.STATUS_LINK_SENT)

    def test_send_digest_skips_when_zero_ready_leads(self):
        df = pd.DataFrame([{
            "Channel Name": "No Phone Academy",
            "Channel URL": "https://example.com/np",
            "City": "Lahore",
            "Relevant": "Y",
            "Phone": "0511234567",
            "WhatsApp": "",
        }])
        with patch.object(wd, "send_multipart_email") as smtp_mock:
            ok = wd.send_whatsapp_digest(
                df, None, [], 0,
                "smtp.gmail.com", 465, "u", "p", "Sender", "s@example.com", fake=True
            )
        self.assertFalse(ok)
        smtp_mock.assert_not_called()


if __name__ == "__main__":
    unittest.main()
