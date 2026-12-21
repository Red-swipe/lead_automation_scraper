import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import lead_dedupe
import lead_quality
import maps_scraper
import personalize_v2
import run_pipeline
import validate_message
from llm_client import ProviderUnavailable


class IdentityTests(unittest.TestCase):
    def test_shared_hosts_do_not_create_domain_keys_but_exact_identities_remain(self):
        gmail = lead_dedupe.identity_keys({"Email": "one@gmail.com", "Phone": "03001234567", "Channel Name": "Alpha Academy"})
        other_gmail = lead_dedupe.identity_keys({"Email": "two@gmail.com", "Phone": "03007654321", "Channel Name": "Beta Academy"})
        self.assertIn("email:one@gmail.com", gmail)
        self.assertNotIn("domain:gmail.com", gmail)
        self.assertFalse(gmail & other_gmail)
        self.assertIn("domain:academy.example", lead_dedupe.identity_keys({"Website": "https://academy.example"}))

    def test_shared_service_hosts_are_excluded_from_email_and_website_keys(self):
        for host in ("gmail.com", "yahoo.com", "hotmail.com", "outlook.com", "live.com", "icloud.com",
                     "facebook.com", "instagram.com", "google.com", "wa.me", "linktr.ee", "youtube.com", "linkedin.com"):
            with self.subTest(host=host):
                keys = lead_dedupe.identity_keys({"Email": "person@" + host, "Website": host})
                self.assertFalse(any(k.startswith("domain:") for k in keys))

    def test_history_ignores_owner_and_test_addresses(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "logs").mkdir()
            (root / "leads").mkdir()
            (root / "config.json").write_text(json.dumps({"test_recipient": "qa@example.com"}), encoding="utf-8")
            (root / "logs" / "already_contacted.txt").write_text(
                "menttis.ai@gmail.com\nqa@example.com\nowner@example.org\n", encoding="utf-8")
            with patch.object(lead_dedupe, "LOG_DIR", root / "logs"), patch.object(lead_dedupe, "DATA_DIR", root), \
                    patch.object(lead_dedupe, "CONFIG_FILE", root / "config.json"), \
                    patch.dict("os.environ", {"SMTP_LOGIN": "owner@example.org"}):
                keys = lead_dedupe.history_keys()
            self.assertNotIn("email:menttis.ai@gmail.com", keys)
            self.assertNotIn("email:qa@example.com", keys)
            self.assertNotIn("email:owner@example.org", keys)


class QualityTests(unittest.TestCase):
    def test_nan_and_blank_country_are_empty_and_city_can_be_in_any_field(self):
        row = pd.Series({"Channel Name": "Northside Academy", "Country": float("nan"), "City": float("nan"),
                         "Description Snippet": "O-Level classes serving Lahore", "Subscribers": float("nan")})
        self.assertEqual(lead_quality._quality(row, ["Lahore"])[0], "Y")
        row["Country"] = ""
        self.assertEqual(lead_quality._quality(row, ["Lahore"])[0], "Y")

    def test_requested_education_level_spellings_match(self):
        variants = ("O Level", "O-Level", "O/A Level", "O Levels", "A Levels", "Matric", "FSc", "F.Sc", "Intermediate", "Cambridge")
        for level in variants:
            with self.subTest(level=level):
                row = pd.Series({"Channel Name": "Bright Academy", "Description Snippet": f"{level} tuition in Karachi",
                                 "Country": "PK", "City": "", "Subscribers": 100})
                verdict, _ = lead_quality._quality(row, ["Karachi"])
                self.assertEqual(verdict, "Y")

    def test_automatic_duplicate_flag_is_removed_and_manual_flag_kept(self):
        old = "MANUAL: check source; DUPLICATE OR CONTACTED IDENTITY; suppressed by prior history or an earlier row"
        self.assertEqual(lead_quality._without_automatic_duplicate_flag(old), "MANUAL: check source")
        self.assertEqual(lead_quality._without_automatic_duplicate_flag("DUPLICATE OR CONTACTED IDENTITY"), "")


class MapsAndPipelineTests(unittest.TestCase):
    def test_maps_uses_query_city_when_address_is_missing(self):
        self.assertEqual(maps_scraper.city_from_query("O level coaching centre in Rawalpindi"), "Rawalpindi")
        self.assertEqual(maps_scraper.city_from_query("academy near Islamabad"), "Islamabad")
        self.assertEqual(maps_scraper.city_from_query("online academy"), "")

    def test_maps_place_details_reads_requested_fields(self):
        response = {"formattedAddress": "F-7, Islamabad", "nationalPhoneNumber": "0511234567", "websiteUri": "https://example.org"}
        class FakeResponse:
            def __enter__(self): return self
            def __exit__(self, *args): return False
            def read(self): return json.dumps(response).encode()
        with patch.object(maps_scraper.urllib.request, "urlopen", return_value=FakeResponse()):
            self.assertEqual(maps_scraper.place_details("places/abc", "key"), response)

    def test_empty_contact_values_are_not_counted(self):
        self.assertFalse(lead_dedupe.has_value(float("nan")))
        self.assertFalse(lead_dedupe.has_value(""))
        self.assertTrue(lead_dedupe.has_value("person@example.org"))

    def test_linkedin_is_removed_and_no_send_skips_send_stage(self):
        source = (Path(__file__).resolve().parents[1] / "src" / "run_pipeline.py").read_text(encoding="utf-8")
        self.assertNotIn("linkedin_scraper.py", source)
        with patch.object(run_pipeline, "NO_SEND", True), patch.object(run_pipeline, "run_script") as runner:
            run_pipeline.stage_send()
            run_pipeline.stage_write_messages()
            runner.assert_not_called()


class LeadQualityTestPrepTests(unittest.TestCase):
    def test_ielts_pte_oet_sat_kept_with_target_level_and_excluded_without(self):
        with_level = pd.Series({
            "Channel Name": "Apex Academy",
            "Description Snippet": "IELTS, PTE, OET, SAT and O Level coaching in Lahore",
            "Country": "PK",
            "City": "Lahore",
            "Subscribers": 1200,
        })
        verdict, _ = lead_quality._quality(with_level, ["Lahore"])
        self.assertEqual(verdict, "Y")

        for term in ("IELTS", "PTE", "OET", "SAT"):
            with self.subTest(term=term):
                without_level = pd.Series({
                    "Channel Name": f"Apex {term} Prep",
                    "Description Snippet": f"{term} coaching academy in Lahore",
                    "Country": "PK",
                    "City": "Lahore",
                    "Subscribers": 1200,
                })
                v, reason = lead_quality._quality(without_level, ["Lahore"])
                self.assertEqual(v, "N")
                self.assertEqual(reason, "Excluded content category")


class ValidateMessageV2Tests(unittest.TestCase):
    def test_hyphen_and_punctuation_normalized_name_matching(self):
        row = pd.Series({
            "Channel Name": "Al-Noor O/A-Level & Science Academy",
            "Description Snippet": "Physics and chemistry classes in Lahore",
            "Found Via Query": "O Level academy Lahore",
            "City": "Lahore",
            "Levels Taught": "O Level",
            "Subscribers": 500,
            "Email": "info@alnoor.pk",
            "Send Via": "Email",
        })
        msg = (
            "Assalam o Alaikum,\n\n"
            "Al Noor O A Level Science Academy shares physics classes for students in Lahore. "
            "We build websites, AI automations, and custom software at an affordable price so your team saves time every week. "
            "Would you be open to a quick look?\n\n"
            "Asjad from Mentis AI"
        )
        ok, reasons = validate_message.validate_from_row(row, msg)
        self.assertTrue(ok, reasons)

    def test_city_and_levels_fallback_fact_when_description_short_or_empty(self):
        row = pd.Series({
            "Channel Name": "Beacon Tutors",
            "Description Snippet": "Classes",
            "Found Via Query": "tutoring",
            "City": "Islamabad",
            "Levels Taught": "O Level, IGCSE",
            "Subscribers": 300,
            "Email": "hello@beacontutors.pk",
            "Send Via": "Email",
        })
        msg = (
            "Assalam o Alaikum,\n\n"
            "Beacon Tutors supports students across Islamabad with O Level guidance. "
            "We build websites, AI automations, and custom software at an affordable price so your team saves time every week. "
            "Would you be open to a quick look?\n\n"
            "Asjad from Mentis AI"
        )
        ok, reasons = validate_message.validate_from_row(row, msg)
        self.assertTrue(ok, reasons)


class PersonalizeContinueOnFailureTests(unittest.TestCase):
    def test_transient_failure_retries_then_skips_only_that_lead_and_continues_batch(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            review_path = root / "review.xlsx"
            log_path = root / "personalize_log.txt"
            df = pd.DataFrame([
                {
                    "Channel Name": "Fail First Academy",
                    "Channel URL": "https://example.com/1",
                    "Email": "one@example.com",
                    "Relevant": "Y",
                    "Priority": "P1",
                    "Subscribers": 2000,
                    "Description Snippet": "O Level maths coaching in Lahore",
                    "City": "Lahore",
                    "Levels Taught": "O Level",
                    "Outreach Message": "",
                    "Validation": "",
                    "Prompt Version": "",
                    "Generated By": "",
                    "Manual Clear": "",
                },
                {
                    "Channel Name": "Second Success Academy",
                    "Channel URL": "https://example.com/2",
                    "Email": "two@example.com",
                    "Relevant": "Y",
                    "Priority": "P1",
                    "Subscribers": 1000,
                    "Description Snippet": "A Level physics coaching in Karachi",
                    "City": "Karachi",
                    "Levels Taught": "A Level",
                    "Outreach Message": "",
                    "Validation": "",
                    "Prompt Version": "",
                    "Generated By": "",
                    "Manual Clear": "",
                },
            ])
            df.to_excel(review_path, index=False)

            call_prompts = []

            def fake_llm_generate(prompt):
                call_prompts.append(prompt)
                if "Reply with the single word: ready" in prompt:
                    return "ready", "groq:test"
                if "Fail First Academy" in prompt:
                    raise ProviderUnavailable("Both providers unavailable: gemini=503 unavailable, groq=timeout")
                return (
                    "Assalam o Alaikum,\n\n"
                    "Second Success Academy teaches physics for students in Karachi. "
                    "We build websites, AI automations, and custom software at an affordable price so your team saves time every week. "
                    "Would you be open to a quick look?\n\n"
                    "Asjad from Mentis AI",
                    "groq:test",
                )

            with patch.object(personalize_v2, "DRY_RUN_FAKE", False), \
                    patch.object(personalize_v2, "REVIEW_FILE", review_path), \
                    patch.object(personalize_v2, "LOG_FILE", log_path), \
                    patch.object(personalize_v2, "backup_latest", return_value=None), \
                    patch.object(personalize_v2, "llm_generate", side_effect=fake_llm_generate), \
                    patch.object(personalize_v2.time, "sleep") as sleep_mock, \
                    patch.object(sys, "argv", ["personalize_v2.py"]):
                rc = personalize_v2.main()

            self.assertEqual(rc, 0)
            # 1 provider test call + 3 attempts for Fail First Academy + 1 attempt for Second Success Academy
            self.assertEqual(len(call_prompts), 5)
            sleep_mock.assert_any_call(2)
            sleep_mock.assert_any_call(4)
            self.assertEqual(sleep_mock.call_count, 2)

            saved = pd.read_excel(review_path).fillna("")
            self.assertEqual(saved.loc[0, "Outreach Message"], "")
            self.assertEqual(saved.loc[1, "Validation"], "PASS")
            self.assertIn("Second Success Academy", saved.loc[1, "Outreach Message"])
            self.assertIn("skipped", log_path.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
