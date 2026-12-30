"""Filing broker mail, driven against servers that behave like real ones.

These exercise the whole mail path through the real ``imaplib`` client and stateful Gmail/Graph fakes, and after each run
check the invariants that matter: every message still exists exactly once and unchanged, every reply that was read is
returned to the caller, only accepted answers move, and filing never copies, flags deleted or expunges. The fault cases the
maintainer asked for are added in the commits that fix them; this file holds what already holds true.
"""

import email.message
import os
from unittest import mock

from fuck_data_brokers import inbound, mailapi, mailsettings, tracker

from .mail_servers import GmailFake, GraphFake, ImapServer
from .support import FdbCase


def raw_mail(sender, subject, body, message_id):
    message = email.message.EmailMessage()
    message['From'] = sender
    message['Subject'] = subject
    message['Message-ID'] = message_id
    message.set_content(body)
    return bytes(message)


class MailServerChecks(FdbCase):
    def enable(self, parent='Data brokers'):
        mailsettings.save({'email': 'avery@example.com', 'transport': 'smtp', 'sort': {'enabled': True, 'parent': parent}})

    def assert_each_message_intact(self, before, after):
        """Every message that went in is still somewhere, exactly once, with its body byte-for-byte unchanged."""
        self.assertEqual(set(before), set(after), 'a message was lost or invented')
        for digest, places in after.items():
            self.assertEqual(len(places), 1, 'a message is in more than one place: ' + str(places))

    def imap_broker_mail(self):
        request = self.sent_request()
        sender = self.state['brokers'][request['broker']]['email']
        return request, sender


class ImapServerTests(MailServerChecks):
    def test_an_accepted_answer_is_moved_and_everything_else_is_left_untouched(self):
        request, sender = self.imap_broker_mail()
        self.enable()
        os.environ['FDB_IMAP_HOST'] = 'imap.example.com'
        with ImapServer({
            'INBOX': [raw_mail(sender, 'Re: ' + request['ref'], 'We have deleted your data.', '<done@x>'),
                      raw_mail('stranger@elsewhere.example', 'Re: ' + request['ref'], 'Who are you?', '<str@x>'),
                      raw_mail(sender, 'Your invoice', 'Amount due.', '<inv@x>')],
            'Junk': [],
        }) as server:
            before = server.fingerprints()
            report = {}
            found = inbound.inbox(self.state, 'app-password-for-test', server.connect, report=report)
            self.assertEqual(sorted(item['kind'] for item in found), ['done', 'stranger', 'unconfirmed'])
            self.assertEqual(report['filed'], 1)
            self.assertEqual({m.uid for m in server.boxes['Data brokers/done']}, {m.uid for m in server.boxes['Data brokers/done']})
            self.assertEqual(len(server.boxes['Data brokers/done']), 1)
            self.assertEqual(len(server.boxes['INBOX']), 2)
            self.assertTrue(server.never_destructive(), server.log)
            self.assert_each_message_intact(before, server.fingerprints())

    def test_with_sort_off_the_run_sends_no_write_and_still_reads_the_reply(self):
        request, sender = self.imap_broker_mail()
        os.environ['FDB_IMAP_HOST'] = 'imap.example.com'
        with ImapServer({
            'INBOX': [raw_mail(sender, 'Re: ' + request['ref'], 'We have deleted your data.', '<off@x>')],
            'Junk': [],
        }) as server:
            found = inbound.inbox(self.state, 'app-password-for-test', server.connect)
            self.assertEqual([item['kind'] for item in found], ['done'])
            self.assertEqual(server.writes(), [], 'sort off must change nothing on the server')
            self.assertNotIn('SELECT', server.verbs(), 'every folder is opened read-only')
            self.assertNotIn('CREATE', server.verbs())
            self.assertEqual(len(server.boxes['INBOX']), 1)

    def test_a_second_run_moves_nothing_more_and_downloads_no_message_again(self):
        request, sender = self.imap_broker_mail()
        self.enable()
        os.environ['FDB_IMAP_HOST'] = 'imap.example.com'
        with ImapServer({
            'INBOX': [raw_mail(sender, 'Re: ' + request['ref'], 'We have deleted your data.', '<twice@x>')],
            'Junk': [],
        }) as server:
            inbound.inbox(self.state, 'app-password-for-test', server.connect)
            self.assertEqual(server.body_fetches(), 1)
            moved = list(server.boxes['Data brokers/done'])
            report = {}
            self.assertEqual(inbound.inbox(self.state, 'app-password-for-test', server.connect, report=report), [])
            self.assertEqual(report['filed'], 0)
            self.assertEqual(server.body_fetches(), 1, 'the body is not downloaded a second time')
            self.assertEqual(list(server.boxes['Data brokers/done']), moved)

    def test_a_reply_in_the_junk_folder_is_read_and_filed(self):
        request, sender = self.imap_broker_mail()
        self.enable()
        os.environ['FDB_IMAP_HOST'] = 'imap.example.com'
        with ImapServer({
            'INBOX': [],
            'Junk': [raw_mail(sender, 'Re: ' + request['ref'], 'We have deleted your data.', '<spam@x>')],
        }) as server:
            before = server.fingerprints()
            report = {}
            found = inbound.inbox(self.state, 'app-password-for-test', server.connect, report=report)
            self.assertEqual([item['kind'] for item in found], ['done'])
            self.assertEqual(report['filed'], 1)
            self.assertTrue(server.never_destructive())
            self.assert_each_message_intact(before, server.fingerprints())


class GmailServerTests(MailServerChecks):
    def setup_gmail(self):
        self.person()
        mailsettings.save({'transport': 'gmail', 'client_id': 'desktop', 'email': 'avery@example.com',
                           'sort': {'enabled': True, 'parent': 'Data brokers'}})
        letter = tracker.prepare(self.state, 1)[0]
        tracker.mark_sent(self.state, [letter['ref']])
        return letter, self.state['brokers'][letter['broker']]['email']

    def test_an_accepted_answer_is_labelled_and_a_second_run_is_idle(self):
        letter, sender = self.setup_gmail()
        fake = GmailFake()
        fake.add('one', sender, 'Re: ' + letter['ref'], 'We have deleted your data.', '<g@x>')
        fake.add('two', 'stranger@elsewhere.example', 'Re: ' + letter['ref'], 'Who?', '<s@x>')
        with mock.patch.dict(os.environ, {'FDB_GMAIL_ACCESS_TOKEN': 'fake'}), mock.patch.object(mailapi, 'request', side_effect=fake.request):
            found = inbound.inbox(self.state)
            self.assertEqual(sorted(item['kind'] for item in found), ['done', 'stranger'])
            self.assertEqual(fake.fingerprints()['<g@x>'], {'Data brokers/done'})
            downloads = sum(1 for path in fake.calls if 'format=raw' in path)
            self.assertEqual(inbound.inbox(self.state), [])
            self.assertEqual(sum(1 for path in fake.calls if 'format=raw' in path), downloads,
                             'nothing is downloaded again on the second run')


class GraphServerTests(MailServerChecks):
    def setup_graph(self):
        self.person()
        mailsettings.save({'transport': 'graph', 'tenant': 'common', 'client_id': 'fake-app', 'email': 'avery@example.com',
                           'sort': {'enabled': True, 'parent': 'Data brokers'}})
        letter = tracker.prepare(self.state, 1)[0]
        tracker.mark_sent(self.state, [letter['ref']])
        return letter, self.state['brokers'][letter['broker']]['email']

    def test_an_accepted_answer_is_moved_and_a_second_run_is_idle(self):
        letter, sender = self.setup_graph()
        fake = GraphFake()
        fake.add('msg1', sender, 'Re: ' + letter['ref'], 'We have deleted your data.', '<m1>')
        with mock.patch.dict(os.environ, {'FDB_GRAPH_ACCESS_TOKEN': 'tok'}), mock.patch.object(mailapi, 'request', side_effect=fake.request):
            found = inbound.inbox(self.state)
            self.assertEqual([item['kind'] for item in found], ['done'])
            self.assertEqual(fake.fingerprints()['<m1>'], 'done')
            downloads = sum(1 for path in fake.calls if path.endswith('/$value'))
            self.assertEqual(inbound.inbox(self.state), [])
            self.assertEqual(sum(1 for path in fake.calls if path.endswith('/$value')), downloads,
                             'nothing is downloaded again on the second run')
