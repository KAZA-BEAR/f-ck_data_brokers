"""The sign-in check never gets a draft or selects a folder."""

import imaplib
import io
import os
from unittest import mock

from fuck_data_brokers import cli, cloudmail, inbound, mailsettings, storage

from .support import FdbCase


class MailcheckTests(FdbCase):
    def setUp(self):
        super().setUp()
        self.person()
        storage.save(self.state)
        os.environ.update(FDB_SMTP_HOST='smtp.example.com', FDB_SMTP_SSL='1', FDB_SMTP_PASS='app-password-for-test',
                          FDB_IMAP_HOST='imap.example.com', FDB_IMAP_PASS='other')

    def test_only_login_and_disconnect(self):
        with mock.patch('smtplib.SMTP_SSL') as smtp, mock.patch.object(inbound, 'reach') as reach, \
                mock.patch.object(storage, 'save') as save:
            self.assertEqual(cli.main(['mailcheck']), 0)
            self.assertEqual(smtp.return_value.__enter__.return_value.method_calls,
                             [mock.call.login('avery@example.com', 'app-password-for-test')])
            self.assertEqual(reach.return_value.__enter__.return_value.method_calls,
                             [mock.call.login('avery@example.com', 'other')])
            save.assert_not_called()

    def test_failed_login_hides_provider_response(self):
        with mock.patch('smtplib.SMTP_SSL'), mock.patch.object(inbound, 'reach') as reach, \
                mock.patch('sys.stdout', new_callable=io.StringIO) as output:
            reach.return_value.__enter__.return_value.login.side_effect = imaplib.IMAP4.error('private response')
            self.assertEqual(cli.main(['mailcheck']), 1)
            self.assertIn('IMAP sign-in failed', output.getvalue())
            self.assertNotIn('private response', output.getvalue())

    def test_cloud_identity_only(self):
        for provider in ('gmail', 'graph'):
            settings = {'transport': provider}
            with mock.patch.object(mailsettings, 'load', return_value=settings), mock.patch.object(cloudmail, 'connect') as connect:
                self.assertEqual(cli.main(['mailcheck']), 0)
                connect.assert_called_once_with(settings, interactive=True)
                self.assertEqual(connect.return_value.mock_calls, [])
