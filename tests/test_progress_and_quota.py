import io
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import llm_client
import personalize_v2
import progress
import run_pipeline


class _FakeTTYStream(io.StringIO):
    def isatty(self):
        return True


class _FakePipeStream(io.StringIO):
    def isatty(self):
        return False


class ProgressTests(unittest.TestCase):
    def test_interactive_tty_spinner_updates_and_clears(self):
        stream = _FakeTTYStream()
        with progress.working("Writing messages", total=5, stream=stream, interval=0.05) as prog:
            prog.update(current=2, detail="groq")
            time.sleep(0.14)
        out = stream.getvalue()
        self.assertIn("\r", out)
        self.assertIn("Writing messages", out)
        self.assertIn("2/5", out)
        self.assertIn("groq", out)
        self.assertTrue(out.endswith("\r"))

    def test_piped_mode_prints_heartbeat_without_carriage_return(self):
        stream = _FakePipeStream()
        with progress.working("Searching Maps", total=4, stream=stream, interval=0.02, heartbeat_seconds=0.05) as prog:
            prog.update(current=1)
            time.sleep(0.14)
        out = stream.getvalue()
        self.assertNotIn("\r", out)
        self.assertIn("Searching Maps...", out)
        self.assertIn("still running", out)

    def test_stdout_restored_after_exception(self):
        orig = sys.stdout
        with self.assertRaises(RuntimeError):
            with progress.working("Working", stream=orig, interval=0.05):
                self.assertIsNot(sys.stdout, orig)
                raise RuntimeError("boom")
        self.assertIs(sys.stdout, orig)

    def test_thread_safe_printing_while_spinner_active(self):
        fake_stdout = _FakeTTYStream()
        with patch.object(sys, "stdout", fake_stdout):
            with progress.working("Processing", total=3, stream=fake_stdout, interval=0.02):
                def worker(idx):
                    for j in range(3):
                        print(f"worker-{idx}-msg-{j}")
                        time.sleep(0.01)

                threads = [threading.Thread(target=worker, args=(i,)) for i in range(3)]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join()
        out = fake_stdout.getvalue()
        for i in range(3):
            for j in range(3):
                self.assertIn(f"worker-{i}-msg-{j}\n", out)

    def test_wait_with_countdown_and_ctrl_c(self):
        tty = _FakeTTYStream()
        slept = []
        progress.wait_with_countdown(3, label="Next email", stream=tty, sleep_fn=slept.append)
        self.assertEqual(slept, [1, 1, 1])
        self.assertIn("Next email in 0:03", tty.getvalue())
        self.assertIn("Next email in 0:01", tty.getvalue())

        tty2 = _FakeTTYStream()
        with self.assertRaises(KeyboardInterrupt):
            progress.wait_with_countdown(5, label="Next email", stream=tty2, sleep_fn=lambda _s: (_ for _ in ()).throw(KeyboardInterrupt()))
        self.assertTrue(tty2.getvalue().endswith("\r"))


class ErrorClassifierAndPacingTests(unittest.TestCase):
    def setUp(self):
        llm_client.reset_for_tests()

    def test_error_classification_categories_and_retry_delay(self):
        cat, _r, ra = llm_client.classify_error("429 Too Many Requests. Please retry in 42.5s.", status_code=429)
        self.assertEqual(cat, "rate_limit")
        self.assertEqual(ra, 42.5)

        cat, _r, ra = llm_client.classify_error("rate limit reached", status_code=429, headers={"Retry-After": "18"})
        self.assertEqual(cat, "rate_limit")
        self.assertEqual(ra, 18.0)

        cat, _r, _ra = llm_client.classify_error("429 ResourceExhausted: daily quota exceeded for day (limit: 0)")
        self.assertEqual(cat, "daily_quota")

        self.assertEqual(llm_client.classify_error("401 Invalid API key", status_code=401)[0], "auth")
        self.assertEqual(llm_client.classify_error("ReadTimeout: timed out")[0], "timeout")
        self.assertEqual(llm_client.classify_error("503 Service Unavailable", status_code=503)[0], "server")
        self.assertEqual(llm_client.classify_error("ConnectionError: DNS failed")[0], "network")

    def test_pacing_gap_sleeps_remaining_time(self):
        sleeps = []
        llm_client.enforce_llm_gap(sleep_fn=sleeps.append, min_gap=3.0)
        self.assertEqual(sleeps, [])
        llm_client.enforce_llm_gap(sleep_fn=sleeps.append, min_gap=3.0)
        self.assertEqual(len(sleeps), 1)
        self.assertGreater(sleeps[0], 2.5)
        self.assertLessEqual(sleeps[0], 3.0)


class QuotaStopBehaviorTests(unittest.TestCase):
    def test_daily_quota_stops_batch_immediately_and_keeps_leads_eligible(self):
        df = pd.DataFrame([
            {
                "Channel Name": f"Academy {i}",
                "Channel URL": f"https://example.com/{i}",
                "Email": f"a{i}@example.com",
                "Relevant": "Y",
                "Priority": "P1",
                "Subscribers": 1000 - i,
                "Description Snippet": "O Level classes in Lahore",
                "City": "Lahore",
                "Levels Taught": "O level",
                "Outreach Message": "",
                "Send Via": "Email",
            }
            for i in range(4)
        ])
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            review = root / "review.xlsx"
            backup = root / "backup.xlsx"
            log_file = root / "personalize_log.txt"
            dnc = root / "dnc.txt"
            already = root / "already.txt"
            send_log = root / "send_log.txt"
            df.to_excel(review, index=False)

            calls = {"count": 0}

            def fake_llm(_prompt, enforce_gap=True):
                calls["count"] += 1
                if calls["count"] == 1:
                    return "ready", "gemini:test"
                if calls["count"] == 2:
                    return (
                        "Assalam o Alaikum,\n\n"
                        "I saw that Academy 0 teaches O level classes in Lahore.\n"
                        "At Mentis AI we build websites, AI automations and custom software for academies at affordable prices.\n"
                        "For example, we can answer admission questions on WhatsApp, send fee reminders automatically or build a student portal.\n"
                        "Would a short call be useful?\n\nAsjad from Mentis AI",
                        "gemini:test",
                    )
                raise llm_client.ProviderUnavailable(
                    "Both providers unavailable: gemini: daily quota exhausted; groq: daily quota exhausted",
                    category="daily_quota",
                    provider="gemini,groq",
                )

            with patch.object(personalize_v2, "REVIEW_FILE", review), \
                    patch.object(personalize_v2, "BACKUP_LATEST", backup), \
                    patch.object(personalize_v2, "LOG_FILE", log_file), \
                    patch.object(personalize_v2, "DO_NOT_CONTACT_FILE", dnc), \
                    patch.object(personalize_v2, "ALREADY_CONTACTED_FILE", already), \
                    patch.object(personalize_v2, "SEND_LOG_FILE", send_log), \
                    patch.object(personalize_v2, "DRY_RUN_FAKE", False), \
                    patch.object(personalize_v2, "llm_generate", side_effect=fake_llm), \
                    patch.object(sys, "argv", ["personalize_v2.py"]):
                rc = personalize_v2.main()

            self.assertEqual(rc, 0)
            # 1 test call + 1 success + 1 daily_quota stop = 3 calls (stopped immediately, did not loop 3 & 4)
            self.assertEqual(calls["count"], 3)
            saved = pd.read_excel(review).fillna("")
            self.assertEqual(saved.loc[0, "Validation"], "PASS")
            # Remaining leads remain blank/eligible, not marked [ERROR
            for idx in (1, 2, 3):
                self.assertEqual(saved.loc[idx, "Outreach Message"], "")
                self.assertTrue(personalize_v2.needs_generation(saved.loc[idx]))

    def test_rate_limit_waits_and_retries_once(self):
        df = pd.DataFrame([{
            "Channel Name": "Alpha Academy",
            "Channel URL": "https://example.com/alpha",
            "Email": "alpha@example.com",
            "Relevant": "Y",
            "Priority": "P1",
            "Subscribers": 500,
            "Description Snippet": "Matric classes in Karachi",
            "City": "Karachi",
            "Levels Taught": "Matric",
            "Outreach Message": "",
            "Send Via": "Email",
        }])
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            review = root / "review.xlsx"
            backup = root / "backup.xlsx"
            log_file = root / "personalize_log.txt"
            df.to_excel(review, index=False)

            calls = {"count": 0}
            waits = []

            def fake_llm(_prompt, enforce_gap=True):
                calls["count"] += 1
                if calls["count"] == 1:
                    return "ready", "groq:test"
                if calls["count"] == 2:
                    raise llm_client.ProviderUnavailable(
                        "Both providers unavailable: groq: per-minute rate limit",
                        category="rate_limit",
                        provider="groq",
                        retry_after=12.0,
                    )
                return (
                    "Assalam o Alaikum,\n\n"
                    "I saw that Alpha Academy teaches Matric classes in Karachi.\n"
                    "At Mentis AI we build websites, AI automations and custom software for academies at affordable prices.\n"
                    "For example, we can answer admission questions on WhatsApp, send fee reminders automatically or build a student portal.\n"
                    "Would a short call be useful?\n\nAsjad from Mentis AI",
                    "groq:test",
                )

            with patch.object(personalize_v2, "REVIEW_FILE", review), \
                    patch.object(personalize_v2, "BACKUP_LATEST", backup), \
                    patch.object(personalize_v2, "LOG_FILE", log_file), \
                    patch.object(personalize_v2, "DO_NOT_CONTACT_FILE", root / "dnc.txt"), \
                    patch.object(personalize_v2, "ALREADY_CONTACTED_FILE", root / "already.txt"), \
                    patch.object(personalize_v2, "SEND_LOG_FILE", root / "send.txt"), \
                    patch.object(personalize_v2, "DRY_RUN_FAKE", False), \
                    patch.object(personalize_v2, "llm_generate", side_effect=fake_llm), \
                    patch.object(personalize_v2, "wait_with_countdown", side_effect=lambda s, label="": waits.append((s, label))), \
                    patch.object(sys, "argv", ["personalize_v2.py"]):
                rc = personalize_v2.main()

            self.assertEqual(rc, 0)
            self.assertEqual(waits, [(12, "Rate limit wait")])
            saved = pd.read_excel(review).fillna("")
            self.assertEqual(saved.loc[0, "Validation"], "PASS")

    def test_pipeline_continues_to_send_when_write_messages_stops_early(self):
        executed = []

        def record(name, args=None):
            executed.append(name)
            class R:
                returncode = 0
            return R()

        with patch.object(run_pipeline, "SKIP_SCRAPE", True), \
                patch.object(run_pipeline, "FAKE", True), \
                patch.object(run_pipeline, "DRY_RUN", True), \
                patch.object(run_pipeline, "NO_SEND", False), \
                patch.object(run_pipeline, "run_script", side_effect=record):
            rc = run_pipeline.main()

        self.assertEqual(rc, 0)
        self.assertIn("personalize_v2.py", executed)
        self.assertIn("send_emails.py", executed)


if __name__ == "__main__":
    unittest.main()
