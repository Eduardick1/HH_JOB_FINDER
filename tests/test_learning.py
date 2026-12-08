import contextlib
import copy
import io
import json
from pathlib import Path
import shutil
import tempfile
import unittest

import yaml

import match as app

ROOT = Path(__file__).resolve().parents[1]


@contextlib.contextmanager
def workspace():
    with tempfile.TemporaryDirectory(prefix="hh-learning-test-") as folder:
        root = Path(folder)
        shutil.copytree(ROOT / "rules", root / "rules")
        (root / "inbox").mkdir()
        (root / "output").mkdir()
        yield root


class MarkerTests(unittest.TestCase):
    def test_all_twelve_previous_variants(self):
        markers = app.load_markers(ROOT)
        phrases = [
            'Напишите слово', 'Начните письмо с', 'Начните сопроводительное письмо с',
            'Укажите', 'Ответьте на вопрос', 'Write word', 'Write the word',
            'Start letter with', 'Start your letter with', 'Start cover letter with',
            'Start your cover letter with', 'Answer the question',
        ]
        for phrase in phrases:
            with self.subTest(phrase=phrase):
                original = phrase + ' «ПРОЕКТ».'
                self.assertEqual(app.must_include(original, markers), [original])

    def test_comments_literal_metacharacters_and_original_spelling(self):
        with workspace() as root:
            (root / 'rules/markers.txt').write_text(
                '# Не искать эту строку\n\n'
                'подтвердите приём # vacancy=hh_12; date=2026-12-08\n'
                'напишите C# # vacancy=hh_13; date=2026-12-08\n'
                'ответьте [да].* # vacancy=hh_14; date=2026-12-08\n'
                'ПОДТВЕРДИТЕ ПРИЕМ # дубликат\n', encoding='utf-8')
            markers = app.load_markers(root)
            text = 'ПОДТВЕРДИТЕ\r\nПРИЕМ: завтра.\r\n\r\nНапишите C# в первой строке.'
            self.assertEqual(app.must_include(text, markers),
                             ['ПОДТВЕРДИТЕ\r\nПРИЕМ: завтра.', 'Напишите C# в первой строке.'])
            self.assertFalse(markers.search('vacancy=hh_12 date=2026-12-08'))
            self.assertFalse(markers.search('ответьте да потом произвольный текст'))
            self.assertTrue(markers.search('Ответьте [да].* буквально'))

    def test_word_boundaries(self):
        markers = app.load_markers(ROOT)
        self.assertFalse(markers.search('суперукажите'))
        self.assertFalse(markers.search('укажитетекст'))
        self.assertTrue(markers.search('«Укажите», пожалуйста'))

    def test_literal_punctuation_variants_are_not_merged(self):
        with workspace() as root:
            (root / 'rules/markers.txt').write_text('code-word\ncode word\n', encoding='utf-8')
            markers = app.load_markers(root)
            self.assertTrue(markers.search('code-word'))
            self.assertTrue(markers.search('code word'))
            self.assertFalse(markers.search('codeXword'))

    def test_missing_or_empty_file_has_clear_error(self):
        with workspace() as root:
            path = root / 'rules/markers.txt'
            path.unlink()
            with self.assertRaisesRegex(ValueError, 'markers.txt'):
                app.load_markers(root)
            path.write_text('# Комментарий\n\n', encoding='utf-8')
            with self.assertRaisesRegex(ValueError, 'markers.txt'):
                app.load_markers(root)

    def test_new_marker_applies_to_cloud_json_without_inbox(self):
        with workspace() as root:
            path = root / 'inbox/job.md'
            path.write_text('# Frontend developer\n\nWork format: remote\n'
                            'https://hh.ru/vacancy/654321\nHTML React\n\n'
                            'Поделитесь примером: ссылка на проект.', encoding='utf-8')
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(app.run(root), 0)
            output = root / 'output/hh_654321.json'
            self.assertEqual(json.loads(output.read_text(encoding='utf-8'))['must_include'], [])
            markers = root / 'rules/markers.txt'
            with markers.open('a', encoding='utf-8') as stream:
                stream.write('\nподелитесь примером # vacancy=hh_654321; date=2026-12-08\n')
            path.unlink()
            (root / 'inbox').rmdir()
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(app.run(root), 0)
            result = json.loads(output.read_text(encoding='utf-8'))
            self.assertEqual(result['must_include'], ['Поделитесь примером: ссылка на проект.'])

    def test_new_marker_in_short_jsonld_is_not_lost(self):
        with workspace() as root:
            (root / 'rules/markers.txt').write_text('поделитесь примером # vacancy=hh_91; date=2026-12-08\n', encoding='utf-8')
            job = {'@type': 'JobPosting', 'title': 'Frontend developer',
                   'description': 'Поделитесь примером: ваш проект.'}
            body = ('<script type="application/ld+json">' + json.dumps(job) + '</script>'
                    '<main><h1>Frontend developer</h1>' + '<p>HTML React remote</p>' * 20 + '</main>')
            path = root / 'inbox/job.html'
            path.write_text(body, encoding='utf-8')
            markers = app.load_markers(root)
            parsed = app.parse_source(path, markers)
            merged = app.merge_sources([parsed, parsed], markers)
            self.assertEqual(merged['must_include'], ['Поделитесь примером: ваш проект.'])


class SkillConfirmationTests(unittest.TestCase):
    def setUp(self):
        self.rules = copy.deepcopy(app.load_rules(ROOT))
        self.vacancy = {key: app.UNKNOWN for key in app.FIELDS}
        self.vacancy.update(title='Frontend developer', work_format='remote', warnings=[], applicant_locations=[],
                            text='HTML CSS JavaScript TypeScript React Vue Angular Git testing')

    def test_existing_skills_keep_their_score(self):
        result = app.evaluate(copy.deepcopy(self.vacancy), self.rules, [], [])
        self.assertEqual(result['score'], 95)
        self.assertEqual(result['unconfirmed_skills'], [])

    def test_unconfirmed_skill_has_no_points_but_stays_in_denominator(self):
        original = app.evaluate(copy.deepcopy(self.vacancy), self.rules, [], [])
        self.rules['skills']['react']['profile_confirmed'] = False
        result = app.evaluate(copy.deepcopy(self.vacancy), self.rules, [], [])
        self.assertEqual(result['skill_weights']['total'], original['skill_weights']['total'])
        self.assertEqual(result['skill_weights']['matched'], original['skill_weights']['matched'] - self.rules['skills']['react']['weight'])
        self.assertEqual([item['id'] for item in result['unconfirmed_skills']], ['react'])
        self.assertNotIn('react', [item['id'] for item in result['matched_skills']])
        self.assertLess(result['score'], original['score'])
        self.assertTrue(any('react' in item for item in result['profile_todos']))

    def test_confirmation_restores_scoring(self):
        self.rules['skills']['react']['profile_confirmed'] = True
        result = app.evaluate(copy.deepcopy(self.vacancy), self.rules, [], [])
        self.assertEqual(result['score'], 95)

    def test_confirmation_flag_must_be_boolean(self):
        with workspace() as root:
            self.rules['skills']['react']['profile_confirmed'] = 'false'
            (root / 'rules/search.yaml').write_text(yaml.safe_dump(self.rules, allow_unicode=True), encoding='utf-8')
            with self.assertRaisesRegex(ValueError, 'profile_confirmed'):
                app.load_rules(root)


if __name__ == '__main__':
    unittest.main()
