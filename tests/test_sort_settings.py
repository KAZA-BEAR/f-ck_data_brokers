"""What `sort` saves, and what it says."""

import contextlib
import io
import json
import os
from pathlib import Path
from unittest import mock

from fuck_data_brokers import cli, commands, errors, mailsettings, mailsort, prompts, storage, tracker

from .support import FdbCase


class SortSettingsTests(FdbCase):
    def setUp(self):
        super().setUp()
        self.person()
        storage.save(self.state)
        self.file = Path(self.folder.name, 'mail.json')

    def sort(self, *args, **env):
        with mock.patch.dict(os.environ, env), contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(cli.main(['sort', *args]), 0)
        return out.getvalue()

    def saved(self):
        return json.loads(self.file.read_text(encoding='utf-8')) if self.file.exists() else None

    def test_a_setting_from_the_environment_is_never_saved(self):
        shown = self.sort('--folder', 'Filed', FDB_SORT='on')
        self.assertEqual(mailsort.config(), {'enabled': False, 'parent': 'Filed'})
        self.assertIn('FDB_SORT', shown)
        shown = self.sort('on', FDB_SORT_FOLDER='Just now', FDB_SORT='off')
        self.assertEqual(mailsort.config(), {'enabled': True, 'parent': 'Filed'})
        self.assertIn('FDB_SORT', shown)
        self.assertIn('FDB_SORT_FOLDER', shown)

    def test_the_menu_does_not_save_a_folder_from_the_environment(self):
        with mock.patch.dict(os.environ, {'FDB_SORT_FOLDER': 'Just now'}), mock.patch.object(prompts, 'read_prompt', side_effect=['y', '']), \
                contextlib.redirect_stdout(io.StringIO()):
            commands.do_sort(self.state, None)
        self.assertEqual(mailsort.config(), {'enabled': True, 'parent': 'Data brokers'})

    def test_turning_sort_off_on_a_fresh_setup_writes_nothing(self):
        self.sort('off')
        self.assertIsNone(self.saved())
        self.sort('on')
        self.sort('off')
        self.assertIsNone(self.saved())

    def test_sort_settings_alone_do_not_belong_to_an_address(self):
        self.sort('on')
        self.assertEqual(self.saved(), {'sort': {'enabled': True}})
        moved = dict(self.state['profile'], email='avery.new@example.com')
        self.assertEqual(mailsort.config(mailsettings.load(moved))['enabled'], True)
        self.assertEqual(mailsettings.endpoint(moved, 'SMTP')['user'], 'avery.new@example.com')
        with mock.patch.object(prompts, 'read_prompt', return_value='y'), contextlib.redirect_stdout(io.StringIO()) as out:
            cli.main(['letters', '--limit', '1'])
        self.assertIn('Sending costs nothing', out.getvalue())

    def test_setting_up_a_mailbox_keeps_the_sort_settings(self):
        self.sort('on', '--folder', 'Filed')
        mailsettings.save({'email': 'avery@example.com', 'transport': 'smtp', 'SMTP': {'server': 'smtp.example.com'}})
        self.assertEqual(mailsort.config(), {'enabled': True, 'parent': 'Filed'})
        self.sort('off')
        self.assertEqual(self.saved()['SMTP'], {'server': 'smtp.example.com'})
        self.assertEqual(mailsort.config(), {'enabled': False, 'parent': 'Filed'})
        with self.assertRaises(errors.Oops):
            mailsettings.load(dict(self.state['profile'], email='avery.new@example.com'))

    def test_broken_sort_settings_are_refused(self):
        for broken in ({'sort': None}, {'sort': []}, {'sort': {'parent': '..'}}, {'sort': {}, 'remember': True}):
            self.file.write_text(json.dumps(broken), encoding='utf-8')
            with self.subTest(broken=broken), self.assertRaises(errors.Oops):
                mailsettings.load()

    def test_a_folder_chosen_while_sort_is_off_is_confirmed(self):
        self.assertIn('"Filed"', self.sort('--folder', 'Filed'))

    def test_the_words_match_what_sorting_does(self):
        shown = self.sort('on')
        self.assertIn('accepted', shown)
        self.assertIn('MOVE', shown)
        helps = []
        for name in ('sort', 'inbox'):
            with contextlib.redirect_stdout(io.StringIO()) as out, self.assertRaises(SystemExit):
                cli.main([name, '--help'])
            helps.append(' '.join(out.getvalue().split()))
        readme = Path(__file__).resolve().parent.parent.joinpath('README.md').read_text(encoding='utf-8')
        for text in (shown, *helps):
            self.assertNotIn('recognized', text)
        for text in (helps[0], readme):
            self.assertTrue('MOVE' in text and 'acknowledged' in text)
        self.assertFalse('Data brokers/sent' in readme)
        self.assertNotIn('done, sent', helps[0])
        mailsettings.save({'transport': 'gmail', 'client_id': 'desktop', 'email': 'avery@example.com'})
        self.assertNotIn('IMAP', self.sort('on'))

    def test_one_filed_message_is_singular(self):
        done = {'new_brokers': 0, 'letters_written': 0, 'reminders_written': 0, 'sent': [], 'waiting_to_send': 0, 'forms_waiting': 0,
                'complaints_ready': 0, 'notes': [], 'filed': 1, 'sort_parent': 'INBOX.Data brokers'}
        for count, words in ((1, 'Filed 1 message into'), (2, 'Filed 2 messages into')):
            with mock.patch.object(tracker, 'routine', return_value=dict(done, filed=count)), contextlib.redirect_stdout(io.StringIO()) as out:
                commands.do_auto(self.state, 1, False, True)
            self.assertIn(words + ' "INBOX.Data brokers" by status.', out.getvalue())
