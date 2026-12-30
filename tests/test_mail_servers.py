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

from .mail_servers import BAD, NO, GmailFake, GraphFake, ImapServer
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
            self.assertIn(b'<done@x>', server.contents('Data brokers/done')[0])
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
            # What the tool sent before sorting existed. imaplib itself asks for CAPABILITY, once or twice by Python version.
            sent = [' '.join(entry) for entry in server.log if entry[0] != 'CAPABILITY']
            self.assertEqual(sent, [
                'LOGIN avery@example.com "app-password-for-test"',
                'LIST "" *',
                'EXAMINE INBOX',
                'SEARCH SINCE ' + inbound.imap_day(request['sent_at']),
                'FETCH 1 (INTERNALDATE BODY.PEEK[HEADER.FIELDS (FROM SUBJECT MESSAGE-ID IN-REPLY-TO REFERENCES)])',
                'FETCH 1 (BODY.PEEK[])',
                'EXAMINE Junk',
                'SEARCH SINCE ' + inbound.imap_day(request['sent_at']),
                'LOGOUT',
            ])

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


class MoveOnlyTests(MailServerChecks):
    def setUp(self):
        super().setUp()
        self.request, self.sender = self.imap_broker_mail()
        self.enable()
        os.environ['FDB_IMAP_HOST'] = 'imap.example.com'
        self.done = raw_mail(self.sender, 'Re: ' + self.request['ref'], 'We have deleted your data.', '<done@x>')
        self.other = raw_mail('news@example.org', 'Unrelated', 'Hello.', '<other@x>')

    def run_inbox(self, server):
        report = {}
        found = inbound.inbox(self.state, 'app-password-for-test', server.connect, report=report)
        self.assertTrue(server.never_destructive(), server.log)
        return [item['kind'] for item in found], report

    def test_a_server_without_move_keeps_its_mail_and_gets_no_folders(self):
        # UIDPLUS alone would allow copying and expunging, which lost mail. X-MOVE-ISH is not MOVE.
        with ImapServer({'INBOX': [self.done, raw_mail(self.sender, 'Re: ' + self.request['ref'], 'We received your request.', '<ack@x>')]},
                        capabilities=('IMAP4REV1', 'UIDPLUS', 'X-MOVE-ISH')) as server:
            kinds, report = self.run_inbox(server)
            self.assertEqual(len(kinds), 2)
            self.assertEqual(report['filed'], 0)
            self.assertEqual(len(report['sort_notes']), 1, report['sort_notes'])
            self.assertIn('MOVE', report['sort_notes'][0])
            self.assertEqual(server.writes(), [])
            self.assertEqual(len(server.boxes['INBOX']), 2)

    def test_move_named_only_after_sign_in_or_as_part_of_imap4rev2_is_used(self):
        for capabilities in (('IMAP4REV1', 'move'), ('IMAP4REV2',)):
            with self.subTest(capabilities=capabilities), ImapServer({'INBOX': [self.done]}, capabilities=capabilities) as server:
                self.state.pop('read', None)
                self.assertEqual(self.run_inbox(server)[1]['filed'], 1)
                self.assertEqual(server.contents('Data brokers/done'), [self.done])

    def test_a_refused_move_leaves_the_mail_and_never_copies_or_expunges(self):
        for refusal in (NO, BAD):
            with self.subTest(refusal=refusal), ImapServer({'INBOX': [self.done]}) as server:
                self.state.pop('read', None)
                self.state['sort_held'] = ['<done@x>']  # left by the earlier copy-and-expunge way of filing
                server.faults = {'MOVE': refusal, 'EXPUNGE': NO}
                kinds, report = self.run_inbox(server)
                self.assertEqual(kinds, ['done'])
                self.assertEqual(report['filed'], 0)
                self.assertEqual(len(report['sort_notes']), 1, report['sort_notes'])
                self.assertEqual(server.contents('INBOX'), [self.done])
                self.assertEqual(server.contents('Data brokers/done'), [])
                self.assertNotIn('sort_held', self.state)
                server.faults = {}
                self.assertEqual(self.run_inbox(server)[1]['filed'], 1, 'the next run tries again')
                self.assertEqual(server.contents('Data brokers/done'), [self.done])

    def test_mail_stays_when_the_server_gives_no_uidvalidity(self):
        with ImapServer({'INBOX': [self.done]}, validity=0) as server:
            kinds, report = self.run_inbox(server)
            self.assertEqual(kinds, ['done'])
            self.assertEqual(report['filed'], 0)
            self.assertEqual(len(report['sort_notes']), 1, report['sort_notes'])
            self.assertEqual(server.writes(), [])

    def test_a_uid_sent_after_the_headers_is_found(self):
        with ImapServer({'INBOX': [self.other, self.done]}, uid_last=True) as server:
            kinds, report = self.run_inbox(server)
            self.assertEqual((kinds, report['filed'], report['sort_notes']), (['done'], 1, []))
            self.assertEqual(server.contents('Data brokers/done'), [self.done])

    def test_mail_without_a_uid_is_read_and_left_in_place(self):
        with ImapServer({'INBOX': [self.done]}, no_uid=True) as server:
            kinds, report = self.run_inbox(server)
            self.assertEqual((kinds, report['filed']), (['done'], 0))
            self.assertEqual(len(report['sort_notes']), 1, report['sort_notes'])
            self.assertEqual(server.contents('INBOX'), [self.done])

    def test_the_text_read_is_that_of_the_message_moved_when_numbers_shift(self):
        twin = raw_mail(self.sender, 'Re: ' + self.request['ref'], 'We received your request.', '<twin@x>')
        with ImapServer({'INBOX': [self.other, self.done, twin]}) as server:
            def shift(server):  # another app deletes the first message between the headers and the text
                server.boxes['INBOX'].pop(0)
            fetched = server._fetch

            def fetch(conn, messages, att, by_uid):
                fetched(conn, messages, att, by_uid)
                if 'HEADER' in att:
                    shift(server)
            server._fetch = fetch
            kinds, report = self.run_inbox(server)
            self.assertEqual((kinds, report['filed']), (['done', 'received'], 2))
            self.assertEqual(server.contents('INBOX'), [])
            self.assertFalse([entry for entry in server.log if entry[0] == 'FETCH' and '[]' in entry[-1]], 'text is fetched by UID')

    def test_the_same_uid_in_two_folders_moves_only_the_reply(self):
        with ImapServer({'INBOX': [self.other], 'Junk': [self.done]}) as server:
            self.assertEqual(self.run_inbox(server)[1]['filed'], 1)
            self.assertEqual(server.contents('INBOX'), [self.other])
            self.assertEqual(server.contents('Data brokers/done'), [self.done])

    def test_mail_deleted_before_filing_is_not_counted_as_filed(self):
        with ImapServer({'INBOX': [self.done]}) as server:
            server.hooks['SELECT'] = lambda server: server.boxes['INBOX'].clear()
            kinds, report = self.run_inbox(server)
            self.assertEqual((kinds, report['filed']), (['done'], 0))

    def test_a_run_with_nothing_to_move_writes_nothing(self):
        with ImapServer({'INBOX': [self.done]}) as server:
            self.run_inbox(server)
            server.log.clear()
            self.run_inbox(server)
            self.assertEqual(server.writes(), [])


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
