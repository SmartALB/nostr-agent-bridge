import importlib.util
import tempfile
import unittest
from importlib.machinery import SourceFileLoader
from pathlib import Path
from unittest.mock import patch


CONTROL_PATH = Path(__file__).with_name("libexec") / "media_control.py"
if not CONTROL_PATH.exists():
    CONTROL_PATH = Path("/usr/local/libexec/nostr-media-control")
LOADER = SourceFileLoader("media_control", str(CONTROL_PATH))
SPEC = importlib.util.spec_from_loader("media_control", LOADER)
assert SPEC and SPEC.loader
media = importlib.util.module_from_spec(SPEC)
LOADER.exec_module(media)


class MediaControlTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        self.outbox = root / "outbox"
        self.outbox.mkdir()
        self.ledger = root / "media.sqlite3"
        self.patches = [
            patch.object(media, "OUTBOX", self.outbox),
            patch.object(media, "LEDGER", self.ledger),
        ]
        for item in self.patches:
            item.start()

    def tearDown(self) -> None:
        for item in reversed(self.patches):
            item.stop()
        self.temp.cleanup()

    def test_free_license_allowlist(self) -> None:
        self.assertTrue(media.free_license("Public domain", "pd", "Public domain"))
        self.assertTrue(media.free_license("CC BY-SA 4.0", "", ""))
        self.assertTrue(media.free_license("CC0", "", ""))
        self.assertFalse(media.free_license("All rights reserved", "", ""))
        self.assertFalse(media.free_license("CC BY-NC 4.0", "", ""))
        self.assertFalse(media.free_license("CC BY-ND 4.0", "", ""))
        self.assertFalse(media.free_license("Not public domain", "", ""))
        self.assertFalse(
            media.free_license(
                "CC BY 4.0", "", "Creative Commons Attribution-NonCommercial 4.0"
            )
        )
        self.assertFalse(
            media.free_license("CC BY 4.0", "", "All rights reserved")
        )
        self.assertFalse(media.free_license("", "", ""))

    def test_redirect_to_unapproved_host_is_blocked_before_request(self) -> None:
        handler = media.SafeRedirectHandler({"upload.wikimedia.org"})
        request = media.urllib.request.Request(
            "https://upload.wikimedia.org/example.jpg"
        )
        with self.assertRaises(media.MediaError):
            handler.redirect_request(
                request,
                None,
                302,
                "Found",
                {},
                "http://127.0.0.1/private",
            )

    def test_safe_filename_has_no_path_components(self) -> None:
        name = media.safe_filename("../../RMS Titanic / photo.jpg", "request-1234")
        self.assertNotIn("/", name)
        self.assertNotIn("..", name)
        self.assertTrue(name.endswith(".jpg"))
        pdf_name = media.safe_filename("../../manual.pdf", "request-1234", ".pdf")
        self.assertNotIn("/", pdf_name)
        self.assertTrue(pdf_name.endswith(".pdf"))

    def test_url_and_invalid_device_are_rejected_before_search(self) -> None:
        with patch.object(media, "search_commons") as search:
            with self.assertRaises(media.MediaError):
                media.send_media("phone", "https://evil.example/image", "request-1234")
            with self.assertRaises(media.MediaError):
                media.send_media("../phone", "Titanic ship", "request-1235")
        search.assert_not_called()

    def test_same_request_is_sent_only_once(self) -> None:
        candidate = {
            "title": "RMS Titanic sea trials.jpg",
            "download_url": "https://upload.wikimedia.org/example.jpg",
            "description_url": "https://commons.wikimedia.org/wiki/File:Example.jpg",
            "license": "Public domain",
            "artist": "Unknown",
        }

        def fake_download(_candidate, target):
            target.write_bytes(b"download")

        def fake_validate(_source, output):
            output.write_bytes(b"validated jpeg")

        completed = media.subprocess.CompletedProcess(
            [], 0, "✅ image.jpg an Test Phone gesendet (WLAN).\n", ""
        )
        with (
            patch.object(media, "search_commons", return_value=candidate) as search,
            patch.object(media, "download", side_effect=fake_download),
            patch.object(media, "validate_and_reencode", side_effect=fake_validate),
            patch.object(media.subprocess, "run", return_value=completed) as run,
        ):
            first = media.send_media(
                "phone", "RMS Titanic ship photograph", "request-idempotent-1"
            )
            second = media.send_media(
                "phone", "RMS Titanic ship photograph", "request-idempotent-1"
            )
        self.assertEqual(first, second)
        search.assert_called_once()
        run.assert_called_once()
        self.assertIn("send-verified", run.call_args.args[0])
        self.assertEqual(len(list(self.outbox.iterdir())), 1)

    def test_started_request_is_not_repeated_after_uncertain_failure(self) -> None:
        connection = media.init_ledger()
        media.reserve_action(
            connection, "request-uncertain-1", "phone", "Titanic photograph"
        )
        connection.close()
        with (
            patch.object(media, "search_commons") as search,
            self.assertRaises(media.MediaError),
        ):
            media.send_media(
                "phone", "Titanic photograph", "request-uncertain-1"
            )
        search.assert_not_called()

    def test_pdf_is_sanitized_and_sent_only_once(self) -> None:
        candidate = {
            "title": "Example manual.pdf",
            "download_url": "https://upload.wikimedia.org/example.pdf",
            "description_url": "https://commons.wikimedia.org/wiki/File:Example.pdf",
            "license": "CC BY-SA 4.0",
            "artist": "Example Author",
            "page_count": "4",
        }

        def fake_download(_candidate, target, **_kwargs):
            target.write_bytes(b"%PDF-raw\n%%EOF")

        def fake_sanitize(_source, output):
            output.write_bytes(b"%PDF-1.7\nsanitized\n%%EOF")

        completed = media.subprocess.CompletedProcess(
            [], 0, "✅ manual.pdf an Test Phone gesendet (WLAN).\n", ""
        )
        with (
            patch.object(media, "search_commons_pdf", return_value=candidate) as search,
            patch.object(media, "download", side_effect=fake_download),
            patch.object(
                media, "validate_and_sanitize_pdf", side_effect=fake_sanitize
            ),
            patch.object(media.subprocess, "run", return_value=completed) as run,
        ):
            first = media.send_pdf(
                "phone", "Example manual", "request-pdf-idempotent-1"
            )
            second = media.send_pdf(
                "phone", "Example manual", "request-pdf-idempotent-1"
            )
        self.assertEqual(first, second)
        search.assert_called_once()
        run.assert_called_once()
        self.assertIn("send-verified", run.call_args.args[0])
        files = list(self.outbox.iterdir())
        self.assertEqual(len(files), 1)
        self.assertTrue(files[0].name.endswith(".pdf"))


if __name__ == "__main__":
    unittest.main()
