import contextlib
import io
import json
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

import match as app

ROOT = Path(__file__).resolve().parents[1]


@contextlib.contextmanager
def workspace():
    with tempfile.TemporaryDirectory(prefix="hh-match-test-") as folder:
        root = Path(folder)
        shutil.copytree(ROOT / "rules", root / "rules")
        (root / "inbox").mkdir()
        (root / "output").mkdir()
        yield root


class MatchTests(unittest.TestCase):
    def parse_html(self, root, content):
        path = root / "inbox/job.html"
        path.write_text(content, encoding="utf-8")
        return app.parse_source(path, app.load_markers(root))

    def test_header_menu_forms_and_hidden_data_are_excluded(self):
        with workspace() as root:
            content = ('<header>ACCOUNT OWNER <span>balance</span></header>'
                       '<nav>MY RESUMES</nav><main><h1>Frontend developer</h1>'
                       '<div role="navigation">PERSONAL MESSAGES</div>'
                       '<div hidden>HIDDEN SESSION</div><aside>OTHER JOBS</aside>'
                       '<p>Company: Example Studio</p><p>Work format: remote</p>'
                       '<p>HTML React TypeScript</p><p>Напишите слово «ПРОЕКТ».</p>'
                       '<form>ACCOUNT FORM<input value="private"></form></main>'
                       '<footer>MY ACCOUNT ID</footer><script>ACCOUNT STATE</script>')
            result = self.parse_html(root, content)
            for marker in ('ACCOUNT', 'MY RESUMES', 'PERSONAL', 'HIDDEN', 'OTHER JOBS'):
                self.assertNotIn(marker, json.dumps(result))
            self.assertEqual(result['title'], 'Frontend developer')
            self.assertEqual(result['text_extraction']['method'], 'main')
            self.assertIn('Напишите слово «ПРОЕКТ».', result['text'])

    def test_jsonld_only_is_supported(self):
        with workspace() as root:
            job = {'@type': 'JobPosting', 'title': 'Wix developer',
                   'hiringOrganization': {'name': 'Example'},
                   'description': '<p>Wix CMS remote</p><p>Answer the question: why this role?</p>'}
            result = self.parse_html(root, '<header>ACCOUNT</header><script type="application/ld+json">' + json.dumps(job) + '</script>')
            self.assertEqual(result['text_extraction']['method'], 'json_ld')
            self.assertNotIn('ACCOUNT', result['text'])
            self.assertIn('Answer the question', result['text'])

    def test_visible_description_is_not_truncated_to_short_jsonld(self):
        with workspace() as root:
            job = {'@type': 'JobPosting', 'title': 'Frontend developer', 'description': 'HTML React remote'}
            tail = 'Ответьте на вопрос: какие задачи вам интересны?'
            body = '<article><h1>Frontend developer</h1>' + '<p>HTML CSS TypeScript remote</p>' * 500 + '<p>' + tail + '</p></article>'
            result = self.parse_html(root, '<script type="application/ld+json">' + json.dumps(job) + '</script>' + body)
            self.assertGreater(len(result['text']), 10000)
            self.assertIn(tail, result['text'])
            self.assertEqual(app.must_include(result['text'], app.load_markers(root)), [tail])

    def test_unbounded_html_is_refused(self):
        with workspace() as root:
            with self.assertRaisesRegex(ValueError, 'TXT/MD'):
                self.parse_html(root, '<div>ACCOUNT</div><h1>Frontend developer</h1><p>HTML remote</p>')

    def test_microdata_scope_and_links(self):
        with workspace() as root:
            address = 'https://forms.example.invalid/apply?id=5&' + 'to' + 'ken=not-public'
            result = self.parse_html(root, '<header>ACCOUNT</header><div itemscope itemtype="https://schema.org/JobPosting"><h1>HTML developer</h1><p>HTML remote</p><a href="' + address + '">Заполните анкету</a></div>')
            self.assertEqual(result['text_extraction']['method'], 'jobposting_microdata')
            self.assertEqual(result['links'][0]['url'], 'https://forms.example.invalid/apply?id=5')

    def test_credentials_removed_from_plain_text(self):
        with workspace() as root:
            private_value = 'ghp_' + 'Q' * 36
            path = root / 'inbox/job.txt'
            path.write_text('Должность: Frontend developer\nФормат: remote\nHTML\n' + private_value, encoding='utf-8')
            item = app.parse_source(path, app.load_markers(root))
            self.assertNotIn(private_value, item['text'])
            self.assertTrue(item['warnings'])

    def test_cloud_run_without_inbox_preserves_status_and_text(self):
        with workspace() as root:
            path = root / 'inbox/job.md'
            path.write_text('# Frontend developer\n\nCompany: Example\nWork format: remote\n'
                            'https://hh.ru/vacancy/123456\nHTML React TypeScript JavaScript\n\n'
                            'Начните письмо с «ДА».', encoding='utf-8')
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(app.run(root), 0)
            output = root / 'output/hh_123456.json'
            original = json.loads(output.read_text(encoding='utf-8'))
            self.assertNotIn('source_files', original)
            self.assertEqual(original['source_count'], 1)
            self.assertEqual(original['must_include'], ['Начните письмо с «ДА».'])
            rows = app.read_tracker(root / 'tracker.csv')
            rows['hh_123456']['статус'] = 'черновик'
            rows['hh_123456']['заметка'] = 'Заполню сам'
            app.write_tracker(root / 'tracker.csv', rows)
            path.unlink()
            (root / 'inbox').rmdir()
            with patch('socket.socket', side_effect=AssertionError('No network')), contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(app.run(root), 0)
            updated = json.loads(output.read_text(encoding='utf-8'))
            self.assertEqual(original['text'], updated['text'])
            self.assertEqual(original['must_include'], updated['must_include'])
            self.assertEqual(app.read_tracker(root / 'tracker.csv')['hh_123456']['статус'], 'черновик')
            self.assertEqual(len(app.read_tracker(root / 'tracker.csv')), 1)

    def test_legacy_json_is_not_treated_as_clean(self):
        with workspace() as root:
            path = root / 'output/hh_111.json'
            path.write_text(json.dumps({'schema_version': 1, 'text': 'ACCOUNT'}), encoding='utf-8')
            with self.assertRaises(ValueError):
                app.read_cached(path)


if __name__ == '__main__':
    unittest.main()
