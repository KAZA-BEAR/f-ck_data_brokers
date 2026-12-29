"""Filing broker mail into folders by request status."""

import contextlib
import io
import json
import os
from pathlib import Path
from unittest import mock

from fuck_data_brokers import cli, cloudmail, commands, gmail, inbound, mailapi, mailsettings, mailsort, storage, tracker

from .support import FdbCase
from .test_inbox import InboxTests, imap_heads


class SortTests(FdbCase):
    def raw_mail(self, sender, subject, body, ident=None):
        return InboxTests.raw_mail(self, sender, subject, body, ident)

    def enable(self, parent='Data brokers'):
        mailsettings.save({'email': 'avery@example.com', 'transport': 'smtp',
                           'sort': {'enabled': True, 'parent': parent}})

    def mailbox(self, folders, delimiter='/'):
        """A writable stand-in: folders maps a wire name to {sequence: raw}."""
        boxes = {name: dict(messages) for name, messages in folders.items()}
        uids = {name: {number: str(100 + int(number)).encode() for number in messages} for name, messages in boxes.items()}
        calls = []

        class Mailbox:
            def __init__(self, host, ssl_context=None):
                self.open = None
                self.here = None

            def __enter__(self):
                return self

            def __exit__(self, *problem):
                return False

            def login(self, user, password):
                calls.append(('login', user))

            def list(self):
                lines = [('(\\HasNoChildren) "' + delimiter + '" ' + name).encode() for name in boxes]
                return 'OK', lines

            def select(self, folder, readonly=False):
                calls.append(('select', folder, readonly))
                if folder not in boxes:
                    return 'NO', [b'Mailbox does not exist']
                self.open, self.here = boxes[folder], folder
                return 'OK', [b'1']

            def search(self, charset, *criteria):
                return 'OK', [b' '.join(sorted(self.open or {}))]

            def fetch(self, number, what):
                if isinstance(number, str):
                    number = number.encode()
                calls.append(('fetch', what, self.here))
                if what == '(UID)':
                    uid = uids.get(self.here, {}).get(number, b'')
                    return 'OK', [number + b' (UID ' + uid + b')']
                if what.startswith('(INTERNALDATE'):
                    return imap_heads(self.open, number)
                raw = (self.open or {}).get(number)
                return 'OK', [(b'x', raw), b')'] if raw else [number + b' (BODY[] NIL)']

            def create(self, folder):
                calls.append(('create', folder))
                boxes.setdefault(folder, {})
                uids.setdefault(folder, {})
                return 'OK', [b'']

            def uid(self, command, uid, *args):
                uid = uid.encode() if isinstance(uid, str) else uid
                calls.append(('uid', command, uid) + args)
                source = None
                for name, mapping in uids.items():
                    for number, value in mapping.items():
                        if value == uid:
                            source, seq = name, number
                if source is None:
                    return 'NO', [b'']
                if command == 'MOVE':
                    dest = args[0]
                    raw = boxes[source].pop(seq)
                    boxes.setdefault(dest, {})
                    new = str(len(boxes[dest]) + 1).encode()
                    boxes[dest][new] = raw
                    uids[source].pop(seq)
                    uids.setdefault(dest, {})[new] = uid
                    return 'OK', [b'']
                return 'NO', [b'']

            def expunge(self):
                return 'OK', [b'']

        return Mailbox, boxes, calls

    def test_sort_is_off_until_turned_on_and_status_says_so(self):
        self.person()
        storage.save(self.state)
        self.assertFalse(mailsort.config()['enabled'])
        self.assertIn('off', tracker.status(self.state)['auto_sort'])
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(cli.main(['sort', 'on']), 0)
        self.assertTrue(mailsort.config()['enabled'])
        self.assertIn('Data brokers', out.getvalue())
        self.assertIn('on, into', tracker.status(storage.load())['auto_sort'])
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(['sort', 'off']), 0)
        self.assertFalse(mailsort.config()['enabled'])

    def test_disabled_inbox_stays_read_only_and_moves_nothing(self):
        request = self.sent_request()
        sender = self.state['brokers'][request['broker']]['email']
        Mailbox, boxes, calls = self.mailbox({'INBOX': {b'1': self.raw_mail(sender, 'Re: ' + request['ref'], 'We have deleted your data.', '<d@example.com>')}})
        os.environ['FDB_IMAP_HOST'] = 'imap.example.com'
        found = inbound.inbox(self.state, 'app-password-for-test', Mailbox)
        self.assertEqual([item['kind'] for item in found], ['done'])
        self.assertTrue(all(call[2] for call in calls if call[0] == 'select'))
        self.assertFalse(any(call[0] in ('create', 'uid') for call in calls))
        self.assertEqual(list(boxes), ['INBOX'])

    def test_recognized_mail_is_filed_by_status_and_strangers_go_to_read_yourself(self):
        request = self.sent_request()
        sender = self.state['brokers'][request['broker']]['email']
        self.enable()
        Mailbox, boxes, calls = self.mailbox({
            'INBOX': {
                b'1': self.raw_mail(sender, 'Re: ' + request['ref'], 'We have deleted your data.', '<ok@example.com>'),
                b'2': self.raw_mail('other@somewhere-else.example', 'Re: ' + request['ref'], 'Please reply.', '<odd@example.com>'),
                b'3': self.raw_mail('news@example.org', 'Unrelated', 'Hello.', '<no@example.com>'),
            }
        })
        os.environ['FDB_IMAP_HOST'] = 'imap.example.com'
        report = {}
        found = inbound.inbox(self.state, 'app-password-for-test', Mailbox, report=report)
        self.assertEqual(sorted(item['kind'] for item in found), ['done', 'stranger'])
        self.assertEqual(report['filed'], 2)
        self.assertEqual(set(boxes['"Data brokers/done"']), {b'1'})
        self.assertEqual(set(boxes['"Data brokers/read_yourself"']), {b'1'})
        self.assertEqual(list(boxes['INBOX']), [b'3'])
        self.assertTrue(any(call[0] == 'create' for call in calls))
        self.assertTrue(any(call[:2] == ('uid', 'MOVE') for call in calls))

    def test_a_dot_delimiter_and_a_custom_parent_are_used(self):
        request = self.sent_request()
        sender = self.state['brokers'][request['broker']]['email']
        self.enable('Filed')
        Mailbox, boxes, _ = self.mailbox({'INBOX': {b'1': self.raw_mail(sender, 'Re: ' + request['ref'], 'We have deleted your data.', '<dot@example.com>')}}, delimiter='.')
        os.environ['FDB_IMAP_HOST'] = 'imap.example.com'
        inbound.inbox(self.state, 'app-password-for-test', Mailbox)
        self.assertIn('Filed.done', boxes)
        self.assertEqual(list(boxes['INBOX']), [])

    def test_already_read_mail_you_must_read_is_filed_to_read_yourself(self):
        request = self.sent_request()
        raw = self.raw_mail('other@somewhere-else.example', 'Re: ' + request['ref'], 'Please reply.', '<odd-later@example.com>')
        Mailbox, boxes, _ = self.mailbox({'INBOX': {b'1': raw}})
        os.environ['FDB_IMAP_HOST'] = 'imap.example.com'
        self.assertEqual([item['kind'] for item in inbound.inbox(self.state, 'app-password-for-test', Mailbox)], ['stranger'])
        self.assertEqual(request['state'], 'sent')
        self.enable()
        report = {}
        self.assertEqual(inbound.inbox(self.state, 'app-password-for-test', Mailbox, report=report), [])
        self.assertEqual(report['filed'], 1)
        self.assertEqual(list(boxes['INBOX']), [])
        self.assertTrue(boxes['"Data brokers/read_yourself"'])
        self.assertFalse(boxes.get('"Data brokers/sent"'))

    def test_mail_already_read_is_filed_when_sort_is_turned_on_later(self):
        request = self.sent_request()
        sender = self.state['brokers'][request['broker']]['email']
        raw = self.raw_mail(sender, 'Re: ' + request['ref'], 'We have deleted your data.', '<later@example.com>')
        Mailbox, boxes, _ = self.mailbox({'INBOX': {b'1': raw}})
        os.environ['FDB_IMAP_HOST'] = 'imap.example.com'
        self.assertEqual([item['kind'] for item in inbound.inbox(self.state, 'app-password-for-test', Mailbox)], ['done'])
        self.assertEqual(list(boxes['INBOX']), [b'1'])
        self.enable()
        report = {}
        self.assertEqual(inbound.inbox(self.state, 'app-password-for-test', Mailbox, report=report), [])
        self.assertEqual(report['filed'], 1)
        self.assertEqual(list(boxes['INBOX']), [])
        self.assertTrue(boxes['"Data brokers/done"'])

    def test_a_later_run_refiles_when_the_request_advances_and_is_idle_when_it_does_not(self):
        request = self.sent_request()
        sender = self.state['brokers'][request['broker']]['email']
        self.enable()
        first = self.raw_mail(sender, 'Re: ' + request['ref'], 'We received your request.', '<ack@example.com>')
        Mailbox, boxes, _ = self.mailbox({'INBOX': {b'1': first}})
        os.environ['FDB_IMAP_HOST'] = 'imap.example.com'
        inbound.inbox(self.state, 'app-password-for-test', Mailbox)
        self.assertEqual(request['state'], 'acknowledged')
        self.assertTrue(boxes['"Data brokers/acknowledged"'])
        request['state'] = 'done'
        report = {}
        inbound.inbox(self.state, 'app-password-for-test', Mailbox, report=report)
        self.assertEqual(report['filed'], 1)
        self.assertFalse(boxes.get('"Data brokers/acknowledged"'))
        self.assertTrue(boxes['"Data brokers/done"'])
        report = {}
        inbound.inbox(self.state, 'app-password-for-test', Mailbox, report=report)
        self.assertEqual(report['filed'], 0)

    def test_gmail_files_with_labels_when_sort_is_on(self):
        self.person()
        mailsettings.save({'transport': 'gmail', 'client_id': 'desktop', 'email': 'avery@example.com',
                           'sort': {'enabled': True, 'parent': 'Data brokers'}})
        letter = tracker.prepare(self.state, 1)[0]
        tracker.mark_sent(self.state, [letter['ref']])
        sender = self.state['brokers'][letter['broker']]['email']
        raw = ('From: %s\r\nSubject: Re: %s\r\nMessage-ID: <g@example.com>\r\n\r\nWe have deleted your data.' % (sender, letter['ref'])).encode()
        head = {'internalDate': '1780000000000', 'payload': {'headers': [
            {'name': 'From', 'value': sender}, {'name': 'Subject', 'value': 'Re: ' + letter['ref']},
            {'name': 'Message-ID', 'value': '<g@example.com>'}]}}
        results = [{'emailAddress': 'avery@example.com'}, {'messages': [{'id': 'one'}]}, head, {'raw': gmail.encoded(raw)},
                   {'messages': []}, {'labels': []},
                   {'id': 'Label_parent'}, {'id': 'Label_done'}, {'labelIds': ['INBOX']}, {'id': 'one'}]
        with mock.patch.dict(os.environ, {'FDB_GMAIL_ACCESS_TOKEN': 'fake'}), mock.patch.object(mailapi, 'request', side_effect=results) as api:
            found = inbound.inbox(self.state)
        self.assertEqual([item['kind'] for item in found], ['done'])
        modify = [call for call in api.call_args_list if str(call.args[1]).endswith('/modify')]
        self.assertEqual(len(modify), 1)
        body = json.loads(modify[0].args[3])
        self.assertEqual(body['addLabelIds'], ['Label_done'])
        self.assertEqual(body['removeLabelIds'], ['INBOX'])

    def test_graph_moves_into_a_child_folder_when_sort_is_on(self):
        self.person()
        mailsettings.save({'transport': 'graph', 'tenant': 'common', 'client_id': 'fake-app', 'email': 'avery@example.com',
                           'sort': {'enabled': True, 'parent': 'Data brokers'}})
        letter = tracker.prepare(self.state, 1)[0]
        tracker.mark_sent(self.state, [letter['ref']])
        sender = self.state['brokers'][letter['broker']]['email']
        head = {'from': {'emailAddress': {'address': sender}}, 'subject': 'Re: ' + letter['ref'], 'id': 'msg1',
                'internetMessageId': '<m1>', 'receivedDateTime': '2099-01-01T00:00:00Z'}
        message = ('From: %s\r\nMessage-ID: <m1>\r\nSubject: Re: %s\r\n\r\nWe have deleted your data.' % (sender, letter['ref'])).encode()

        def graph(host, path, headers, body=None, expect=(200,), raw=False, limit=0):
            if path.startswith('/v1.0/me?'):
                return {'mail': 'avery@example.com'}
            if '/mailFolders/inbox/messages' in path:
                return {'value': [head]}
            if path.endswith('/$value'):
                return message
            if '/mailFolders/junkemail/messages' in path or 'mailFolders?' in path or 'childFolders?' in path:
                return {'value': []}
            if path == '/v1.0/me/mailFolders' and body:
                return {'id': 'parent-id'}
            if path.endswith('/childFolders') and body:
                return {'id': 'done-id'}
            if path.startswith('/v1.0/me/messages/msg1?'):
                return {'parentFolderId': 'inbox'}
            if path.endswith('/move'):
                return {'id': 'msg1'}
            raise AssertionError(path)

        with mock.patch.dict(os.environ, {'FDB_GRAPH_ACCESS_TOKEN': 'test-token'}), mock.patch.object(mailapi, 'request', side_effect=graph) as api:
            found = inbound.inbox(self.state)
        self.assertEqual([item['kind'] for item in found], ['done'])
        move = [call for call in api.call_args_list if str(call.args[1]).endswith('/move')]
        self.assertEqual(len(move), 1)
        self.assertEqual(json.loads(move[0].args[3]), {'destinationId': 'done-id'})

    def test_gmail_asks_to_change_mail_only_when_sort_is_on(self):
        self.person()
        mailsettings.save({'transport': 'gmail', 'client_id': 'desktop', 'email': 'avery@example.com'})
        with mock.patch('fuck_data_brokers.gmail.authorization', return_value={'code': 'c', 'code_verifier': 'v', 'redirect_uri': 'http://127.0.0.1/', 'grant_type': 'authorization_code'}) as auth, \
                mock.patch.dict(os.environ, {'FDB_GMAIL_CLIENT_SECRET': 'fake'}), mock.patch.object(mailapi, 'request', return_value={'access_token': 't'}):
            gmail.google({'client_id': 'desktop'})
        self.assertFalse(mailsort.write_needed())
        mailsettings.save({'transport': 'gmail', 'client_id': 'desktop', 'email': 'avery@example.com',
                           'sort': {'enabled': True, 'parent': 'Data brokers'}})
        self.assertTrue(mailsort.write_needed())
        auth.assert_called()

    def test_inbox_prints_how_many_messages_were_filed(self):
        request = self.sent_request()
        sender = self.state['brokers'][request['broker']]['email']
        self.enable()
        Mailbox, _, _ = self.mailbox({'INBOX': {b'1': self.raw_mail(sender, 'Re: ' + request['ref'], 'We have deleted your data.', '<p@example.com>')}})
        out = io.StringIO()
        with mock.patch.object(inbound, 'reach', lambda connect, host, options=None: Mailbox(host)), \
                mock.patch.dict(os.environ, {'FDB_IMAP_HOST': 'imap.example.com', 'FDB_IMAP_PASS': 'app-password-for-test'}), \
                contextlib.redirect_stdout(out):
            commands.do_inbox(self.state)
        self.assertIn('Filed 1 messages into "Data brokers/" by status.', out.getvalue())

    def test_sort_help_and_unreadable_settings(self):
        with contextlib.redirect_stdout(io.StringIO()) as shown, self.assertRaises(SystemExit):
            cli.main(['sort', '--help'])
        self.assertIn('request state', shown.getvalue())
        Path(self.folder.name, 'mail.json').write_text(json.dumps({'email': 'avery@example.com', 'transport': 'smtp', 'sort': {'enabled': 'yes'}}), encoding='utf-8')
        with self.assertRaises(Exception):
            mailsettings.load()
        self.assertEqual(mailsort.status_folder({'requests': {'req-aaaaaaaa': {'state': 'done'}}}, {'ref': 'req-aaaaaaaa', 'kind': 'done'}), 'done')
        self.assertEqual(mailsort.status_folder({'requests': {}}, {'ref': 'req-aaaaaaaa', 'kind': 'stranger'}), 'read_yourself')
        self.assertGreaterEqual(set(mailsort.status_keys()), set(tracker.STATE_WORDS) - {'draft'})
        self.assertIn('read_yourself', mailsort.status_keys())

    def test_gmail_refile_drops_the_old_status_label_and_skips_mail_already_in_place(self):
        self.person()
        mailbox = gmail.Gmail.__new__(gmail.Gmail)
        mailbox.headers = {}
        mailbox.labels = {'Data brokers': 'Label_parent', 'Data brokers/sent': 'Label_sent', 'Data brokers/done': 'Label_done'}
        calls = []

        def api(host, path, headers, body=None, expect=(200,), raw=False, limit=0):
            calls.append((path, json.loads(body) if body else None))
            if path.endswith('?format=minimal'):
                return {'labelIds': ['Label_sent']}
            return {}

        with mock.patch.object(mailapi, 'request', side_effect=api):
            self.assertTrue(mailbox.file('one', 'Data brokers', 'done'))
        self.assertEqual(calls[-1][1], {'addLabelIds': ['Label_done'], 'removeLabelIds': ['Label_sent']})

        calls.clear()

        def already(host, path, headers, body=None, expect=(200,), raw=False, limit=0):
            calls.append(path)
            if path.endswith('?format=minimal'):
                return {'labelIds': ['Label_done']}
            raise AssertionError(path)

        with mock.patch.object(mailapi, 'request', side_effect=already):
            self.assertFalse(mailbox.file('one', 'Data brokers', 'done'))
        self.assertEqual(calls, ['/gmail/v1/users/me/messages/one?format=minimal'])

    def test_graph_skips_a_message_already_in_the_status_folder(self):
        mailbox = cloudmail.Graph.__new__(cloudmail.Graph)
        mailbox.headers = {}
        mailbox.folders_by_name = {'/Data brokers': 'parent-id', 'parent-id/done': 'done-id'}
        calls = []

        def api(host, path, headers, body=None, expect=(200,), raw=False, limit=0):
            calls.append(path)
            if path.endswith('?$select=parentFolderId'):
                return {'parentFolderId': 'done-id'}
            raise AssertionError(path)

        with mock.patch.object(mailapi, 'request', side_effect=api):
            self.assertFalse(mailbox.file('msg1', 'Data brokers', 'done'))
        self.assertEqual(calls, ['/v1.0/me/messages/msg1?$select=parentFolderId'])
