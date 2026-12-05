"""Tests for GmailTarget message delivery."""

import base64
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from google.auth.credentials import Credentials as BaseCredentials
from googleapiclient.errors import HttpError  # type: ignore[import-untyped]

from korgalore import AuthenticationError, ConfigurationError, InsufficientScopesError, RemoteError
from korgalore.gmail_target import MODIFY_SCOPES, SCOPES, GmailTarget, has_gmail_scopes, make_gmail_credentials
from korgalore.google_creds import CommandCredentials, OAuthFileCredentials


def make_target(**kwargs: Any) -> tuple[GmailTarget, MagicMock]:
    """A GmailTarget with valid mock credentials."""
    mock_creds = MagicMock(spec=BaseCredentials)
    mock_creds.valid = True
    return GmailTarget('test', creds=mock_creds, **kwargs), mock_creds


@pytest.fixture
def gmail() -> tuple[GmailTarget, MagicMock]:
    """A target with a mocked API service; the label map is not loaded yet."""
    target, _ = make_target()
    service = MagicMock()
    target.service = service
    return target, service


@pytest.fixture
def gmail_labels(gmail: tuple[GmailTarget, MagicMock]) -> tuple[GmailTarget, MagicMock]:
    """Like `gmail`, with the label map pre-populated to avoid a list_labels call."""
    gmail[0]._label_map = {'INBOX': 'INBOX', 'UNREAD': 'UNREAD', 'MyLabel': 'Label_123'}
    return gmail


def http_error(status: int, content: bytes) -> HttpError:
    response = MagicMock()
    response.status = status
    return HttpError(response, content)


def import_body(service: MagicMock) -> dict[str, object]:
    """The body of the last messages().import_() call."""
    body: dict[str, object] = service.users().messages().import_.call_args[1]['body']
    return body


class TestGmailTargetInit:
    """Tests for GmailTarget initialization and credential delegation."""

    def test_init_with_credentials(self) -> None:
        """Stores identifier and credentials without building API service yet."""
        target, mock_creds = make_target()

        assert target.identifier == 'test'
        assert target.creds is mock_creds
        assert target.service is None

    def test_invalid_message_date_raises(self) -> None:
        with pytest.raises(ConfigurationError, match='invalid message_date'):
            make_target(message_date='sender')

    @pytest.mark.parametrize('value', ['true', 1], ids=['str', 'int'])
    def test_invalid_never_mark_spam_raises(self, value: Any) -> None:
        """Only a real TOML boolean is accepted.

        A quoted 'false' is truthy in Python, so accepting strings would
        turn the option on when the user meant to turn it off.
        """
        with pytest.raises(ConfigurationError, match="'never_mark_spam' must be a boolean"):
            make_target(never_mark_spam=value)

    def test_reauthenticate_delegates_and_resets_service(self, gmail_labels: tuple[GmailTarget, MagicMock]) -> None:
        """Delegates reauthenticate() to creds and clears cached service state."""
        target, _ = gmail_labels
        target.creds = MagicMock(spec=OAuthFileCredentials)

        target.reauthenticate()

        target.creds.reauthenticate.assert_called_once_with()
        assert target.service is None
        assert target._label_map is None

    def test_reauthenticate_unsupported_raises(self) -> None:
        """Raises AuthenticationError when credentials do not support reauth."""
        target, _ = make_target()

        with pytest.raises(AuthenticationError, match='does not support interactive reauthentication'):
            target.reauthenticate()


class TestGmailTargetConnect:
    """Tests for GmailTarget connect method."""

    @patch('korgalore.gmail_target.build')
    def test_connect_builds_service_once(self, mock_build: MagicMock) -> None:
        """Connect builds the Gmail API service, and repeated calls don't rebuild it."""
        target, mock_creds = make_target()
        mock_service = MagicMock()
        mock_service.users().labels().list().execute.return_value = {'labels': [{'id': 'INBOX', 'name': 'INBOX'}]}
        mock_build.return_value = mock_service

        target.connect()
        mock_build.assert_called_once_with('gmail', 'v1', credentials=mock_creds, cache_discovery=False)
        assert target.service is mock_service
        assert target._label_map == {'INBOX': 'INBOX'}

        target.connect()
        target.connect()
        mock_build.assert_called_once()

    @patch('korgalore.gmail_target.build')
    def test_connect_failure_resets_state(self, mock_build: MagicMock) -> None:
        """Label probe failure resets service and label map to None."""
        target, _ = make_target()
        mock_service = MagicMock()
        mock_service.users().labels().list().execute.side_effect = http_error(403, b'Forbidden')
        mock_build.return_value = mock_service

        with pytest.raises(RemoteError):
            target.connect()

        assert target.service is None
        assert target._label_map is None

    @patch('korgalore.gmail_target.build')
    @patch('korgalore.gmail_target.Request')
    def test_connect_refreshes_invalid_credentials(self, mock_request: MagicMock, mock_build: MagicMock) -> None:
        """Refreshes invalid credentials before building the API service."""
        target, mock_creds = make_target()
        mock_creds.valid = False
        mock_service = MagicMock()
        mock_service.users().labels().list().execute.return_value = {'labels': []}
        mock_build.return_value = mock_service

        target.connect()

        mock_creds.refresh.assert_called_once_with(mock_request.return_value)
        mock_build.assert_called_once()
        assert target._label_map == {}


class TestGmailTargetListLabels:
    """Tests for GmailTarget list_labels method."""

    @pytest.mark.parametrize(
        ('response', 'expected'),
        [
            (
                {
                    'labels': [
                        {'id': 'INBOX', 'name': 'INBOX'},
                        {'id': 'SENT', 'name': 'SENT'},
                        {'id': 'Label_123', 'name': 'MyLabel'},
                    ]
                },
                [
                    {'id': 'INBOX', 'name': 'INBOX'},
                    {'id': 'SENT', 'name': 'SENT'},
                    {'id': 'Label_123', 'name': 'MyLabel'},
                ],
            ),
            ({}, []),
        ],
        ids=['labels', 'empty'],
    )
    def test_list_labels(
        self, gmail: tuple[GmailTarget, MagicMock], response: dict[str, object], expected: list[object]
    ) -> None:
        target, service = gmail
        service.users().labels().list().execute.return_value = response

        assert target.list_labels() == expected
        service.users().labels().list.assert_called_with(userId='me')

    def test_list_labels_http_error(self, gmail: tuple[GmailTarget, MagicMock]) -> None:
        target, service = gmail
        service.users().labels().list().execute.side_effect = http_error(403, b'Forbidden')

        with pytest.raises(RemoteError, match='error occurred'):
            target.list_labels()


class TestGmailTargetTranslateLabels:
    """Tests for GmailTarget translate_labels method."""

    @patch('korgalore.gmail_target.build')
    def test_translate_labels(self, mock_build: MagicMock) -> None:
        """Label names become IDs, in order; the label map is fetched only once."""
        target, _ = make_target()
        service = MagicMock()
        mock_build.return_value = service
        service.users().labels().list().execute.return_value = {
            'labels': [
                {'id': 'INBOX', 'name': 'INBOX'},
                {'id': 'UNREAD', 'name': 'UNREAD'},
                {'id': 'Label_123', 'name': 'MyLabel'},
            ]
        }

        assert target.translate_labels(['INBOX', 'MyLabel', 'UNREAD']) == ['INBOX', 'Label_123', 'UNREAD']
        assert target.translate_labels(['INBOX']) == ['INBOX']
        assert target.translate_labels(['MyLabel']) == ['Label_123']

        assert service.users().labels().list().execute.call_count == 1
        assert mock_build.call_count == 1

    @patch('korgalore.gmail_target.build')
    def test_translate_unknown_label_raises(self, mock_build: MagicMock) -> None:
        target, _ = make_target()
        service = MagicMock()
        mock_build.return_value = service
        service.users().labels().list().execute.return_value = {'labels': [{'id': 'INBOX', 'name': 'INBOX'}]}

        with pytest.raises(ConfigurationError) as exc_info:
            target.translate_labels(['NonExistent'])
        assert 'not found' in str(exc_info.value)
        assert 'NonExistent' in str(exc_info.value)

    def test_label_names_are_case_sensitive(self) -> None:
        target, _ = make_target()
        target._label_map = {'INBOX': 'INBOX', 'inbox': 'inbox_lower'}

        assert target.translate_labels(['INBOX']) == ['INBOX']
        assert target.translate_labels(['inbox']) == ['inbox_lower']


class TestGmailTargetImportMessage:
    """Tests for GmailTarget import_message method."""

    def test_import_success_with_labels(self, gmail_labels: tuple[GmailTarget, MagicMock]) -> None:
        target, service = gmail_labels
        mock_result = {'id': 'msg123', 'labelIds': ['INBOX', 'UNREAD']}
        service.users().messages().import_().execute.return_value = mock_result

        result = target.import_message(b'From: test@example.com\r\nSubject: Test\r\n\r\nBody', ['INBOX', 'UNREAD'])

        assert result == mock_result
        assert service.users().messages().import_.call_args[1]['userId'] == 'me'
        body = import_body(service)
        assert 'raw' in body
        assert body['labelIds'] == ['INBOX', 'UNREAD']

    @pytest.mark.parametrize(
        ('kwargs', 'date', 'expected'),
        [
            ({}, b'Mon, 2 Nov 2026 10:00:00 +0000', 'dateHeader'),
            ({'message_date': 'date'}, None, 'dateHeader'),
            ({'message_date': 'date'}, b'Mon, 2 Nov 2099 10:00:00 +0000', 'receivedTime'),
            ({'message_date': 'date'}, b'Thu, 1 Jan 1970 00:00:00 +0000', 'receivedTime'),
            ({'message_date': 'received'}, b'Mon, 2 Nov 2026 10:00:00 +0000', 'dateHeader'),
            ({'message_date': 'received'}, b'Mon, 2 Nov 2099 10:00:00 +0000', 'receivedTime'),
            ({'message_date': 'import'}, b'Mon, 2 Nov 2026 10:00:00 +0000', 'receivedTime'),
        ],
        ids=[
            'default-is-date',
            'no-date',
            'future-date',
            'epoch-date',
            'received-uses-date',
            'received-future-date',
            'import',
        ],
    )
    def test_import_internal_date_source(self, kwargs: dict[str, Any], date: bytes | None, expected: str) -> None:
        """Gmail takes no timestamp, only a choice between the Date header and import time.

        A Date that the other targets would not use, because it comes from
        a clock set ahead or reset to zero, gets import time instead.
        Without a Date, Gmail falls back to import time on its own.
        'received' gets Date as well, since Gmail can't use Received.
        """
        target, _ = make_target(**kwargs)
        service = MagicMock()
        target.service = service
        raw = b'Subject: Test\n\nBody\n' if date is None else b'Date: ' + date + b'\n\nBody\n'

        target.import_message(raw, [])

        assert service.users().messages().import_.call_args[1]['internalDateSource'] == expected
        # Only the stored date may change: rewriting the message would break its DKIM signature
        assert base64.urlsafe_b64decode(str(import_body(service)['raw'])) == raw.replace(b'\n', b'\r\n')

    @pytest.mark.parametrize(
        ('kwargs', 'expected'),
        [({}, False), ({'never_mark_spam': True}, True)],
        ids=['default', 'enabled'],
    )
    def test_import_never_mark_spam(self, kwargs: dict[str, Any], expected: bool) -> None:
        """Without neverMarkSpam, Gmail may file imported list mail under Spam."""
        target, _ = make_target(**kwargs)
        service = MagicMock()
        target.service = service

        target.import_message(b'Subject: Test\n\nBody\n', [])

        assert service.users().messages().import_.call_args[1]['neverMarkSpam'] is expected

    @pytest.mark.parametrize(
        ('labels', 'expected_ids'),
        [(['MyLabel'], ['Label_123']), ([], None)],
        ids=['names-translated-to-ids', 'no-labels'],
    )
    def test_import_label_ids(
        self,
        gmail_labels: tuple[GmailTarget, MagicMock],
        labels: list[str],
        expected_ids: list[str] | None,
    ) -> None:
        """Label names are translated; without labels there is no labelIds."""
        target, service = gmail_labels
        service.users().messages().import_().execute.return_value = {'id': 'msg123'}

        target.import_message(b'Test', labels)

        body = import_body(service)
        if expected_ids is None:
            assert 'labelIds' not in body
        else:
            assert body['labelIds'] == expected_ids

    @pytest.mark.parametrize(
        'payload',
        [
            b'Test message with special chars: +/=',
            bytes(b for b in range(256) if b != 0x0A),
            b'',
        ],
        ids=['ascii-punctuation', 'all-bytes-no-newline', 'empty'],
    )
    def test_import_base64_encoding(self, gmail_labels: tuple[GmailTarget, MagicMock], payload: bytes) -> None:
        """Message is base64 URL-safe encoded and decodes back to the payload."""
        target, service = gmail_labels
        service.users().messages().import_().execute.return_value = {'id': 'msg123'}

        result = target.import_message(payload, ['INBOX'])

        assert result == {'id': 'msg123'}
        encoded = import_body(service)['raw']
        assert isinstance(encoded, str)
        assert base64.urlsafe_b64decode(encoded) == payload

    def test_import_http_error(self, gmail_labels: tuple[GmailTarget, MagicMock]) -> None:
        target, service = gmail_labels
        service.users().messages().import_().execute.side_effect = http_error(500, b'Internal Server Error')

        with pytest.raises(RemoteError, match='error occurred'):
            target.import_message(b'Test', ['INBOX'])

    def test_import_unknown_label_raises(self, gmail_labels: tuple[GmailTarget, MagicMock]) -> None:
        target, _ = gmail_labels

        with pytest.raises(ConfigurationError, match='not found'):
            target.import_message(b'Test', ['UnknownLabel'])

    def test_multiple_imports(self, gmail_labels: tuple[GmailTarget, MagicMock]) -> None:
        target, service = gmail_labels
        service.users().messages().import_().execute.side_effect = [{'id': f'msg{i}'} for i in range(5)]

        results = [target.import_message(f'Message {i}'.encode(), ['INBOX']) for i in range(5)]

        assert [r['id'] for r in results] == ['msg0', 'msg1', 'msg2', 'msg3', 'msg4']


# Most config errors are found before a token path is needed, so these
# tests never touch the config directory.
UNUSED_CONFIG_DIR = Path('/nonexistent/korgalore')


class TestMakeGmailCredentials:
    """Tests for make_gmail_credentials configuration factory."""

    def test_no_credentials_or_token_command_raises(self) -> None:
        """Must specify either credentials or token_command."""
        with pytest.raises(ConfigurationError, match='must specify either'):
            make_gmail_credentials('test', {}, UNUSED_CONFIG_DIR)

    @pytest.mark.parametrize(
        'details',
        [
            {'credentials': '/tmp/creds.json', 'token_command': 'echo token'},
            {'token': '/tmp/token.json', 'token_command': 'echo token'},
        ],
        ids=['credentials-and-command', 'token-and-command'],
    )
    def test_mutually_exclusive_token_command_options_raise(self, details: dict[str, object]) -> None:
        """Specifying token_command alongside credentials or token raises ConfigurationError."""
        with pytest.raises(ConfigurationError, match='cannot specify both'):
            make_gmail_credentials('test', details, UNUSED_CONFIG_DIR)

    def test_token_command_returns_command_credentials(self) -> None:
        """Valid token_command builds CommandCredentials without running interactive OAuth."""
        creds = make_gmail_credentials('test', {'token_command': 'get-token --profile work'}, UNUSED_CONFIG_DIR)
        assert isinstance(creds, CommandCredentials)
        assert creds.command == ['get-token', '--profile', 'work']

    @pytest.mark.parametrize(
        ('details', 'expected_match'),
        [
            ({'credentials': 123}, "'credentials' must be a string"),
            ({'credentials': '/tmp/creds.json', 'token': 456}, "'token' must be a string"),
            ({'token_command': 789}, "'token_command' must be a string"),
        ],
        ids=['non-str-credentials', 'non-str-token', 'non-str-token-command'],
    )
    def test_invalid_option_types_raise(self, details: dict[str, object], expected_match: str) -> None:
        """Non-string configuration values raise ConfigurationError."""
        with pytest.raises(ConfigurationError, match=expected_match):
            make_gmail_credentials('test', details, UNUSED_CONFIG_DIR)

    @patch('korgalore.google_creds.Credentials')
    def test_default_token_file_is_in_config_dir(self, mock_credentials: MagicMock, tmp_path: Path) -> None:
        """When token is omitted, defaults to gmail-{identifier}-token.json in the config dir."""
        default_token = tmp_path / 'gmail-personal-token.json'
        default_token.write_text('{}')
        mock_credentials.from_authorized_user_file.return_value = MagicMock(valid=True)

        creds = make_gmail_credentials('personal', {'credentials': str(tmp_path / 'creds.json')}, tmp_path)
        assert isinstance(creds, OAuthFileCredentials)
        valid_before = creds.valid
        assert not valid_before
        creds.refresh(None)
        assert creds.valid

        mock_credentials.from_authorized_user_file.assert_called_once_with(str(default_token))
        assert creds._scopes == SCOPES

    def test_requires_modify_uses_modify_scopes_and_gmail_checker(self, tmp_path: Path) -> None:
        """requires_modify=True selects MODIFY_SCOPES and Gmail scope equivalence checker."""
        creds = make_gmail_credentials(
            'work',
            {'credentials': str(tmp_path / 'creds.json'), 'token': str(tmp_path / 'token.json')},
            UNUSED_CONFIG_DIR,
            requires_modify=True,
        )

        assert isinstance(creds, OAuthFileCredentials)
        assert creds._scopes == MODIFY_SCOPES
        assert creds._scope_checker is has_gmail_scopes

    def test_has_gmail_scopes_hierarchy(self) -> None:
        """Higher-privilege Gmail scopes satisfy lower-privilege required scopes."""
        assert has_gmail_scopes(['https://mail.google.com/'], MODIFY_SCOPES)
        assert has_gmail_scopes(['https://www.googleapis.com/auth/gmail.modify'], SCOPES)
        assert has_gmail_scopes(
            ['https://www.googleapis.com/auth/gmail.readonly', 'https://www.googleapis.com/auth/gmail.insert'],
            SCOPES,
        )
        assert has_gmail_scopes(
            ['https://www.googleapis.com/auth/gmail.metadata', 'https://www.googleapis.com/auth/gmail.insert'],
            SCOPES,
        )
        assert not has_gmail_scopes(['https://www.googleapis.com/auth/gmail.labels'], SCOPES)
        assert not has_gmail_scopes(SCOPES, MODIFY_SCOPES)


class TestGmailTargetDedupAndScopes:
    """Tests for intra-pull dedup cache and scope handling."""

    def test_intra_pull_dedup_skips_duplicate(self, gmail_labels: tuple[GmailTarget, MagicMock]) -> None:
        """Subsequent deliveries of same message in same pull with same labels make 0 RPCs."""
        target, service = gmail_labels
        service.users().messages().import_().execute.return_value = {'id': 'msg-1'}
        raw = b'Message-ID: <test@example.com>\r\nSubject: Hi\r\n\r\nBody'

        res1 = target.import_message(raw, ['INBOX'])
        assert res1 == {'id': 'msg-1'}
        assert service.users().messages().import_().execute.call_count == 1

        # Second delivery of same message with same label in same pull
        res2 = target.import_message(raw, ['INBOX'])
        assert res2 == {'id': 'msg-1', 'skipped': True}
        assert service.users().messages().import_().execute.call_count == 1
        service.users().messages().modify.assert_not_called()

    def test_intra_pull_dedup_adds_missing_labels(self, gmail_labels: tuple[GmailTarget, MagicMock]) -> None:
        """Subsequent delivery with new label modifies the message."""
        target, service = gmail_labels
        target.requires_modify = True
        service.users().messages().list.return_value.execute.return_value = {'messages': []}
        service.users().messages().import_.return_value.execute.return_value = {'id': 'msg-1'}
        service.users().messages().modify.return_value.execute.return_value = {'id': 'msg-1', 'modified': True}
        raw = b'Message-ID: <test@example.com>\r\nSubject: Hi\r\n\r\nBody'

        target.import_message(raw, ['INBOX'])
        res2 = target.import_message(raw, ['INBOX', 'MyLabel'])

        assert res2 == {'id': 'msg-1', 'modified': True}
        service.users().messages().modify.assert_called_once_with(
            userId='me', id='msg-1', body={'addLabelIds': ['Label_123']}
        )

    def test_pre_existing_message_omits_unread_and_skips_initial(
        self, gmail_labels: tuple[GmailTarget, MagicMock]
    ) -> None:
        """Pre-existing message found via list: skips initial_labels and omits UNREAD."""
        target, service = gmail_labels
        target.requires_modify = True
        service.users().messages().list.return_value.execute.return_value = {'messages': [{'id': 'existing-msg'}]}
        service.users().messages().modify.return_value.execute.return_value = {'id': 'existing-msg'}
        raw = b'Message-ID: <pre@example.com>\r\nSubject: Hi\r\n\r\nBody'

        res = target.import_message(raw, ['MyLabel', 'UNREAD'], initial_labels=['INBOX'])

        assert res == {'id': 'existing-msg'}
        service.users().messages().import_.assert_not_called()
        # Initial label INBOX was skipped, UNREAD was omitted, only MyLabel was added
        service.users().messages().modify.assert_called_once_with(
            userId='me', id='existing-msg', body={'addLabelIds': ['Label_123']}
        )

    def test_rule_labels_stay_off_old_message_first_seen_without_them(
        self, gmail_labels: tuple[GmailTarget, MagicMock]
    ) -> None:
        """An old message must be recognised even when the first delivery has no rule labels.

        A cross-posted message can reach two deliveries in one pull, and only
        the second may match a rule. If the first one imported blindly, the
        cache would call the message new and the second would add INBOX to
        mail that was archived long ago.
        """
        target, service = gmail_labels
        target.requires_modify = True
        messages = service.users().messages()
        messages.list.return_value.execute.return_value = {'messages': [{'id': 'old-msg'}]}
        messages.modify.return_value.execute.return_value = {'id': 'old-msg'}
        raw = b'Message-ID: <old@example.com>\r\nSubject: Hi\r\n\r\nBody'

        target.import_message(raw, ['MyLabel'])
        res = target.import_message(raw, ['MyLabel'], initial_labels=['INBOX', 'UNREAD'])

        assert res == {'id': 'old-msg', 'skipped': True}
        messages.import_.assert_not_called()
        messages.modify.assert_called_once_with(userId='me', id='old-msg', body={'addLabelIds': ['Label_123']})

    def test_http_403_scope_error_translation(self, gmail_labels: tuple[GmailTarget, MagicMock]) -> None:
        """HTTP 403 with ACCESS_TOKEN_SCOPE_INSUFFICIENT translates to InsufficientScopesError."""
        target, service = gmail_labels
        service.users().messages().import_().execute.side_effect = http_error(
            403, b'{"error": {"message": "ACCESS_TOKEN_SCOPE_INSUFFICIENT"}}'
        )

        with pytest.raises(InsufficientScopesError):
            target.import_message(b'Test', ['INBOX'])

    def test_http_401_auth_error_translation(self, gmail_labels: tuple[GmailTarget, MagicMock]) -> None:
        """HTTP 401 translates to AuthenticationError when can_reauthenticate is True."""
        target, service = gmail_labels
        target.creds = MagicMock(spec=OAuthFileCredentials)
        service.users().messages().import_().execute.side_effect = http_error(401, b'Unauthorized')

        with pytest.raises(AuthenticationError):
            target.import_message(b'Test', ['INBOX'])

    def test_pre_existing_empty_modify_labels_caches_empty_applied_set(
        self, gmail_labels: tuple[GmailTarget, MagicMock]
    ) -> None:
        """Skipping pre-existing message with no non-UNREAD labels leaves UNREAD uncached."""
        target, service = gmail_labels
        target.requires_modify = True
        service.users().messages().list.return_value.execute.return_value = {'messages': [{'id': 'existing-msg'}]}
        service.users().messages().modify.return_value.execute.return_value = {'id': 'existing-msg'}
        raw = b'Message-ID: <pre2@example.com>\r\nSubject: Hi\r\n\r\nBody'

        res1 = target.import_message(raw, ['UNREAD'], initial_labels=['INBOX'])
        assert res1 == {'id': 'existing-msg', 'skipped': True}
        assert target._imported_msgids['pre2@example.com'] == ('existing-msg', set(), False)
        service.users().messages().modify.assert_not_called()

        res2 = target.import_message(raw, ['MyLabel', 'UNREAD'])
        assert res2 == {'id': 'existing-msg'}
        service.users().messages().modify.assert_called_once_with(
            userId='me', id='existing-msg', body={'addLabelIds': ['Label_123']}
        )

    def test_intra_pull_non_modify_fallthrough_preserves_prior_applied_labels(
        self, gmail_labels: tuple[GmailTarget, MagicMock]
    ) -> None:
        """Falling through to import_ without modify unions prior applied labels in cache."""
        target, service = gmail_labels
        target.requires_modify = False
        service.users().messages().import_.return_value.execute.return_value = {'id': 'msg-1'}
        raw = b'Message-ID: <cross@example.com>\r\nSubject: Hi\r\n\r\nBody'

        target.import_message(raw, ['INBOX', 'MyLabel'])
        target.import_message(raw, ['UNREAD'])
        res3 = target.import_message(raw, ['INBOX'])

        assert res3 == {'id': 'msg-1', 'skipped': True}
        assert service.users().messages().import_.call_count == 2
        assert target._imported_msgids['cross@example.com'] == ('msg-1', {'INBOX', 'Label_123', 'UNREAD'}, True)

    def test_intra_pull_non_modify_reimport_keeps_unread(self, gmail_labels: tuple[GmailTarget, MagicMock]) -> None:
        """A re-import replaces the read state, so it must repeat what this pull already applied.

        Gmail merges ordinary labels from a duplicate import, but a duplicate
        import without UNREAD marks the message read. A later cross-post in
        the same pull must not mark read what an earlier feed delivered unread.
        """
        target, service = gmail_labels
        target.requires_modify = False
        service.users().messages().import_.return_value.execute.return_value = {'id': 'msg-1'}
        raw = b'Message-ID: <cross@example.com>\r\nSubject: Hi\r\n\r\nBody'

        target.import_message(raw, ['INBOX', 'UNREAD'])
        target.import_message(raw, ['MyLabel'])

        second_body = service.users().messages().import_.call_args_list[-1].kwargs['body']
        assert set(second_body['labelIds']) == {'INBOX', 'UNREAD', 'Label_123'}

    def test_reauthenticate_clears_dedup_cache(self, gmail_labels: tuple[GmailTarget, MagicMock]) -> None:
        """GmailTarget.reauthenticate() clears _imported_msgids."""
        target, service = gmail_labels
        target.creds = MagicMock(spec=OAuthFileCredentials)
        service.users().messages().import_().execute.return_value = {'id': 'msg-1'}
        target.import_message(b'Message-ID: <reauth@example.com>\r\n\r\nBody', ['INBOX'])
        assert target._imported_msgids

        target.reauthenticate()
        assert target._imported_msgids == {}

    def test_connect_probes_messages_list_only_when_requires_modify(
        self, gmail_labels: tuple[GmailTarget, MagicMock]
    ) -> None:
        """connect() probes messages().list() only when requires_modify is True."""
        target, service = gmail_labels
        with patch('korgalore.gmail_target.build', return_value=service):
            target.service = None
            target.connect()
            service.users().labels().list.assert_called_once_with(userId='me')
            service.users().messages().list.assert_not_called()

            target.service = None
            target._label_map = None
            target.requires_modify = True
            target.connect()
            service.users().messages().list.assert_called_once()

    def test_http_403_scope_error_action_by_credential_type(self, gmail_labels: tuple[GmailTarget, MagicMock]) -> None:
        """HTTP 403 insufficient scope message tailors remediation to credential type."""
        target, service = gmail_labels
        target.requires_modify = True
        service.users().messages().list().execute.side_effect = http_error(
            403, b'{"error": {"message": "ACCESS_TOKEN_SCOPE_INSUFFICIENT"}}'
        )

        with patch('korgalore.gmail_target.build', return_value=service):
            target.creds = MagicMock(spec=OAuthFileCredentials)
            target.creds.interactive = False
            target.service = None
            with pytest.raises(InsufficientScopesError, match='kgl auth test'):
                target.connect()
            assert target.service is None

            target.creds = MagicMock(spec=OAuthFileCredentials)
            target.creds.interactive = True
            target.service = None
            with pytest.raises(InsufficientScopesError, match='kgl auth test'):
                target.connect()
            assert target.service is None
            target.creds.reauthenticate.assert_called_once()

            target.creds = CommandCredentials('test', ['echo', 'tok'])
            target.service = None
            with pytest.raises(InsufficientScopesError, match='token_command'):
                target.connect()
            assert target.service is None

    def test_connect_scope_probe_403_interactive_reauth_retries_and_succeeds(
        self, gmail_labels: tuple[GmailTarget, MagicMock]
    ) -> None:
        """connect() catches InsufficientScopesError, reauthenticates, and retries once."""
        target, _ = gmail_labels
        target.requires_modify = True
        creds = MagicMock(spec=OAuthFileCredentials)
        creds.interactive = True
        creds.valid = True
        target.creds = creds
        target.service = None

        service1 = MagicMock()
        service1.users().labels().list().execute.return_value = {'labels': []}
        service1.users().messages().list().execute.side_effect = http_error(
            403, b'{"error": {"message": "ACCESS_TOKEN_SCOPE_INSUFFICIENT"}}'
        )

        service2: Any = MagicMock()
        service2.users().labels().list().execute.return_value = {'labels': [{'id': 'INBOX', 'name': 'INBOX'}]}
        service2.users().messages().list().execute.return_value = {'messages': []}

        with patch('korgalore.gmail_target.build', side_effect=[service1, service2]):
            target.connect()

        creds.reauthenticate.assert_called_once()
        assert target.service is service2
        assert target._label_map == {'INBOX': 'INBOX'}

    def test_vanished_message_falls_back_to_full_import(self) -> None:
        """A copy deleted between the search and modify() is imported like new mail, with all its options."""
        target, _ = make_target(message_date='import', never_mark_spam=True, requires_modify=True)
        service = MagicMock()
        target.service = service
        target._label_map = {'INBOX': 'INBOX', 'MyLabel': 'Label_123'}
        messages = service.users.return_value.messages.return_value

        raw_vanished = b'Message-ID: <vanished@example.com>\r\nSubject: Gone\r\n\r\nBody'
        messages.list.return_value.execute.return_value = {'messages': [{'id': 'msg-gone'}]}
        messages.modify.return_value.execute.side_effect = http_error(404, b'Not Found')
        messages.import_.return_value.execute.return_value = {'id': 'msg-reimported'}

        res = target.import_message(raw_vanished, ['MyLabel'], initial_labels=['INBOX'])

        assert res == {'id': 'msg-reimported'}
        messages.modify.assert_called_once_with(userId='me', id='msg-gone', body={'addLabelIds': ['Label_123']})
        import_kwargs = messages.import_.call_args[1]
        assert import_kwargs['internalDateSource'] == 'receivedTime'
        assert import_kwargs['neverMarkSpam'] is True
        assert import_body(service)['labelIds'] == ['Label_123', 'INBOX']
