from io import BytesIO
import unittest

from pypdf import PdfWriter

from privacy import redact_text, safe_url, scan_bytes, secret_findings


class PrivacyTests(unittest.TestCase):
    def test_tokens_redacted_without_printing_values(self):
        private_value = "ghp_" + "X" * 36
        cleaned, removed = redact_text("Access: " + private_value)
        self.assertNotIn(private_value, cleaned)
        self.assertIn("GitHub token", removed)
        self.assertEqual(secret_findings(cleaned, "output/job.json"), [])
        report = repr(secret_findings(private_value, "notes.md"))
        self.assertNotIn(private_value, report)
        self.assertIn("GitHub token", report)

    def test_assignments_and_redaction_are_idempotent(self):
        private_value = "not-for-publication-123456789"
        raw = "pass" + "word: " + private_value
        cleaned, _ = redact_text(raw)
        self.assertNotIn(private_value, cleaned)
        self.assertEqual(redact_text(cleaned)[0], cleaned)
        self.assertEqual(secret_findings(cleaned, "text.md"), [])

    def test_url_credentials_and_query(self):
        address = "https://" + "user:pass@" + "forms.example.invalid/apply?id=12&" + "to" + "ken=private-value#session"
        self.assertEqual(safe_url(address), "https://forms.example.invalid/apply?id=12")
        self.assertTrue(secret_findings(address, "notes.txt"))
        cleaned, _ = redact_text(address)
        self.assertNotIn("private-value", cleaned)
        self.assertNotIn("user:pass", cleaned)

    def test_contacts_are_not_passwords(self):
        contact = "Email: person@example.invalid; Telegram: https://t.me/example; Phone: +374 00 000000"
        self.assertEqual(secret_findings(contact, "profile.md"), [])
        self.assertEqual(redact_text(contact)[0], contact)

    def test_pdf_metadata_checked(self):
        writer = PdfWriter()
        writer.add_blank_page(width=200, height=200)
        private_value = "ghp_" + "M" * 36
        writer.add_metadata({"/Subject": private_value})
        stream = BytesIO()
        writer.write(stream)
        findings = scan_bytes(stream.getvalue(), "resume.pdf")
        self.assertIn("GitHub token", {finding.kind for finding in findings})
        self.assertNotIn(private_value, repr(findings))

    def test_unknown_binary_blocked(self):
        self.assertTrue(scan_bytes(b"\x00\xff\x11", "unknown.bin"))


if __name__ == "__main__":
    unittest.main()
