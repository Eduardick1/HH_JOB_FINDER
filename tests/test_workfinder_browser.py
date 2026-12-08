"""Exercise the real Chrome driver against a loopback-only synthetic HH-like UI."""

from contextlib import contextmanager
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import threading
import unittest

from test_workfinder import RESUME, workspace
from workfinder.browser import Browser, ExternalForm, NeedsUser
from workfinder.sources import PlatformPause


JOB = """<!doctype html><html><body>
<header>PRIVATE ACCOUNT <a href="/resumes">Мои резюме</a></header>
<main><h1>Frontend developer</h1><p>Company: Fixture Studio</p>
<p>Work format: remote</p><p>HTML CSS layout</p>
<button onclick="document.getElementById('form').hidden=false">Apply</button>
<a href="/negotiations/100">Chat</a>
<div role="dialog" id="form" hidden><form onsubmit="event.preventDefault();document.getElementById('form').remove();document.getElementById('result').textContent='Application sent';window.applied=(window.applied||0)+1">
<label>Cover letter<textarea id="cover"></textarea></label>
<label>Years of experience<input id="years" required></label><button>Send</button>
</form></div><p role="status" id="result"></p></main></body></html>"""
CHAT = """<!doctype html><html><body><main><h1>Fixture Studio</h1>
<a href="/vacancy/100">Frontend developer</a>
<section role="log" id="messages"><p data-direction="incoming" data-message-id="1">How much experience?</p></section>
<label>Message<textarea id="compose"></textarea></label><button onclick="const p=document.createElement('p');p.setAttribute('data-direction','outgoing');p.textContent=document.getElementById('compose').value;document.getElementById('messages').append(p);document.getElementById('compose').value='';window.sent=(window.sent||0)+1">Send</button>
</main></body></html>"""


@contextmanager
def local_site():
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_GET(self):
            if self.path == "/redirect":
                self.send_response(302)
                self.send_header("Location", "https://external-form.invalid/apply")
                self.end_headers()
                return
            pages = {"/vacancy/100": JOB, "/vacancy/101": JOB.replace('/resumes', '/multiple'), "/negotiations/100": CHAT,
                     "/resumes": '<main><a href="' + RESUME + '">My CV</a></main>',
                     "/captcha": "<main>Verify you are human</main>",
                     "/multiple": '<main><a href="' + RESUME + '">CV</a><a href="https://hh.ru/resume/' + "b" * 32 + '">Other CV</a></main>'}
            body = pages.get(self.path, "<main>Not found</main>").encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield "http://127.0.0.1:" + str(server.server_port)
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


class BrowserTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not Path("C:/Program Files/Google/Chrome/Application/chrome.exe").exists():
            raise unittest.SkipTest("Google Chrome is required for local driver integration tests")

    def test_real_form_chat_identity_confirmation_and_duplicates(self):
        with workspace() as (_, settings), local_site() as origin:
            settings = replace(settings, headless=True, browser_timeout=3000)
            with Browser(settings, test_origin=origin) as browser:
                vacancy = {"id": "hh_100", "url": origin + "/vacancy/100", "company": "Fixture Studio"}
                browser.ensure_resume(vacancy, RESUME)
                self.assertEqual(browser.start_application(vacancy), "form")
                snapshot = browser.snapshot()
                cover = next(field for field in snapshot["fields"] if field["label"] == "Cover letter")
                years = next(field for field in snapshot["fields"] if field["label"] == "Years of experience")
                button = next(button for button in snapshot["buttons"] if button["label"] == "Send")
                browser.fill(snapshot, [{"ref": years["ref"], "value": "Four years"}], "Synthetic cover letter")
                self.assertEqual(browser.locator(cover["ref"]).input_value(), "Synthetic cover letter")
                self.assertEqual(browser.submit_form(snapshot, {"target_ref": button["ref"], "action": "submit"}), "confirmed")
                self.assertEqual(browser.page.evaluate("window.applied"), 1)
                browser.open_chat(vacancy)
                self.assertEqual(browser.snapshot()["messages"][0]["direction"], "incoming")
                self.assertTrue(browser.send_message(vacancy, "Four years of experience."))
                self.assertTrue(browser.send_message(vacancy, "Four years of experience."))
                self.assertEqual(browser.page.evaluate("window.sent"), 1)
                with self.assertRaises(NeedsUser):
                    browser.chat_identity({**vacancy, "company": "Other Company"})

    def test_changed_dom_external_redirect_and_captcha_stop(self):
        with workspace() as (_, settings), local_site() as origin:
            settings = replace(settings, headless=True, browser_timeout=2000)
            with Browser(settings, test_origin=origin) as browser:
                browser.open(origin + "/vacancy/100")
                snapshot = browser.snapshot()
                browser.page.locator("h1").evaluate("e => e.textContent='Changed job'")
                with self.assertRaises(NeedsUser):
                    browser.assert_snapshot(snapshot)
                with self.assertRaises(ExternalForm):
                    browser.open(origin + "/redirect")
                with self.assertRaises(PlatformPause):
                    browser.open(origin + "/captcha")

    def test_clean_extraction_does_not_save_account_header(self):
        with workspace() as (root, settings), local_site() as origin:
            settings = replace(settings, headless=True, browser_timeout=2000)
            with Browser(settings, test_origin=origin) as browser:
                import match
                vacancy = browser.read_job(origin + "/vacancy/100", match.load_markers(root))
                self.assertEqual(vacancy["id"], "hh_100")
                self.assertIn("HTML CSS", vacancy["text"])
                self.assertNotIn("PRIVATE ACCOUNT", vacancy["text"])

    def test_multiple_resumes_stop_before_click(self):
        with workspace() as (_, settings), local_site() as origin:
            settings = replace(settings, headless=True, browser_timeout=2000)
            with Browser(settings, test_origin=origin) as browser:
                vacancy = {"id": "hh_101", "url": origin + "/vacancy/101", "company": "Fixture Studio"}
                with self.assertRaisesRegex(NeedsUser, "нескольких"):
                    browser.ensure_resume(vacancy, RESUME)


if __name__ == "__main__":
    unittest.main()
