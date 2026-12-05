"""Tests for Google OAuth2 and token_command credential providers."""

import os
import subprocess
from collections.abc import Sequence
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from google.auth.exceptions import RefreshError

from korgalore import AuthenticationError, ConfigurationError, InsufficientScopesError, RemoteError
from korgalore.google_creds import (
    CommandCredentials,
    OAuthFileCredentials,
    default_scope_checker,
    parse_token_command,
    run_token_command,
)

TEST_SCOPES = ['https://example.invalid/scope.a', 'https://example.invalid/scope.b']

Loaded = tuple[OAuthFileCredentials, MagicMock, Path]


class TestOAuthFileCredentials:
    """Tests for OAuthFileCredentials initialization, refresh, and reauth."""

    @patch('korgalore.google_creds.Credentials')
    def test_loads_existing_valid_token(self, mock_credentials: MagicMock, tmp_path: Path) -> None:
        """Token loading waits for refresh(); valid token skips network refresh."""
        token = tmp_path / 'token.json'
        token.write_text('{}')
        mock_creds = MagicMock()
        mock_creds.valid = True
        mock_creds.token = 'access-tok'
        mock_credentials.from_authorized_user_file.return_value = mock_creds

        provider = OAuthFileCredentials('test', str(tmp_path / 'creds.json'), token, scopes=TEST_SCOPES)

        valid_before = provider.valid
        assert not valid_before
        mock_credentials.from_authorized_user_file.assert_not_called()

        provider.refresh()
        assert provider.valid
        assert provider.token == 'access-tok'
        mock_credentials.from_authorized_user_file.assert_called_once_with(str(token))
        mock_creds.refresh.assert_not_called()

    @patch('korgalore.google_creds.Credentials')
    @patch('korgalore.google_creds.Request')
    def test_refreshes_expired_token(
        self, mock_request: MagicMock, mock_credentials: MagicMock, tmp_path: Path
    ) -> None:
        """Refreshes expired credentials with refresh token and saves the result."""
        token = tmp_path / 'token.json'
        token.write_text('{"token": "stale"}')
        mock_creds = MagicMock()
        mock_creds.valid = False
        mock_creds.expired = True
        mock_creds.refresh_token = 'refresh_token_value'
        mock_creds.to_json.return_value = '{"token": "refreshed"}'
        mock_credentials.from_authorized_user_file.return_value = mock_creds

        provider = OAuthFileCredentials('test', str(tmp_path / 'creds.json'), token, scopes=TEST_SCOPES)
        provider.refresh()

        mock_creds.refresh.assert_called_once()
        assert token.read_text() == '{"token": "refreshed"}'
        assert (token.stat().st_mode & 0o777) == 0o600

    @patch('korgalore.google_creds.Credentials')
    @patch('korgalore.google_creds.Request')
    def test_failed_save_keeps_old_token(
        self, mock_request: MagicMock, mock_credentials: MagicMock, tmp_path: Path
    ) -> None:
        """A save that dies half-way must not leave a truncated token behind.

        The token file holds the refresh token. If it is lost, the user has
        to log in again in a browser, which a headless pull cannot do.
        """
        token = tmp_path / 'token.json'
        token.write_text('{"token": "stale"}')
        mock_creds = MagicMock()
        mock_creds.valid = False
        mock_creds.expired = True
        mock_creds.refresh_token = 'refresh_token_value'
        # A lone surrogate cannot be encoded, so the write fails after the
        # file has been opened, like a crash in the middle of writing.
        mock_creds.to_json.return_value = '{"token": "\udc80"}'
        mock_credentials.from_authorized_user_file.return_value = mock_creds

        with pytest.raises(UnicodeEncodeError):
            OAuthFileCredentials('test', str(tmp_path / 'creds.json'), token, scopes=TEST_SCOPES).refresh()

        assert token.read_text() == '{"token": "stale"}'
        assert [p.name for p in tmp_path.iterdir()] == ['token.json']

    @patch('korgalore.google_creds.InstalledAppFlow')
    def test_new_token_is_private_whatever_the_umask(self, mock_flow_class: MagicMock, tmp_path: Path) -> None:
        """The token file is created 0600; it is never readable by others, even briefly."""
        creds = tmp_path / 'creds.json'
        creds.write_text('{}')
        token = tmp_path / 'token.json'
        mock_flow_class.from_client_secrets_file.return_value.run_local_server.return_value.to_json.return_value = '{}'

        old_umask = os.umask(0)
        try:
            OAuthFileCredentials('test', str(creds), token, scopes=TEST_SCOPES).refresh()
        finally:
            os.umask(old_umask)

        assert (token.stat().st_mode & 0o777) == 0o600

    @patch('korgalore.google_creds.Credentials')
    @patch('korgalore.google_creds.Request')
    def test_second_refresh_on_loaded_valid_creds_forces_token_refresh(
        self, mock_request: MagicMock, mock_credentials: MagicMock, tmp_path: Path
    ) -> None:
        """A second refresh() after mid-session 401 refreshes even if locally valid."""
        token = tmp_path / 'token.json'
        token.write_text('{"token": "initial"}')
        mock_creds = MagicMock()
        mock_creds.valid = True
        mock_creds.refresh_token = 'refresh_token_value'
        mock_creds.to_json.return_value = '{"token": "forced-refresh"}'
        mock_credentials.from_authorized_user_file.return_value = mock_creds

        provider = OAuthFileCredentials('test', str(tmp_path / 'creds.json'), token, scopes=TEST_SCOPES)
        provider.refresh()
        mock_creds.refresh.assert_not_called()

        provider.refresh()
        mock_creds.refresh.assert_called_once()
        assert token.read_text() == '{"token": "forced-refresh"}'

    @patch('korgalore.google_creds.Credentials')
    @patch('korgalore.google_creds.Request')
    def test_revoked_token_is_set_aside(
        self, mock_request: MagicMock, mock_credentials: MagicMock, tmp_path: Path
    ) -> None:
        """A revoked token is moved aside and raises AuthenticationError when non-interactive."""
        token = tmp_path / 'token.json'
        token.write_text('{"token": "revoked"}')
        invalid = tmp_path / 'token.json.invalid'
        invalid.write_text('{"token": "older"}')
        mock_creds = MagicMock()
        mock_creds.valid = False
        mock_creds.expired = True
        mock_creds.refresh_token = 'refresh_token_value'
        mock_creds.refresh.side_effect = RefreshError
        mock_credentials.from_authorized_user_file.return_value = mock_creds

        provider = OAuthFileCredentials(
            'test', str(tmp_path / 'creds.json'), token, scopes=TEST_SCOPES, interactive=False
        )
        with pytest.raises(AuthenticationError, match='invalid'):
            provider.refresh()

        assert not token.exists()
        assert invalid.read_text() == '{"token": "revoked"}'

    @patch('korgalore.google_creds.InstalledAppFlow')
    @patch('korgalore.google_creds.Credentials')
    @patch('korgalore.google_creds.Request')
    def test_revoked_token_interactive_reauthenticates(
        self, mock_request: MagicMock, mock_credentials: MagicMock, mock_flow_class: MagicMock, tmp_path: Path
    ) -> None:
        """Interactive refresh falls back to OAuth reauthentication when refresh is revoked."""
        creds = tmp_path / 'creds.json'
        creds.write_text('{}')
        token = tmp_path / 'token.json'
        token.write_text('{"token": "revoked"}')
        old_creds = MagicMock()
        old_creds.valid = False
        old_creds.refresh_token = 'refresh_token_value'
        old_creds.refresh.side_effect = RefreshError
        mock_credentials.from_authorized_user_file.return_value = old_creds

        fresh_creds = MagicMock()
        fresh_creds.valid = True
        fresh_creds.to_json.return_value = '{"token": "fresh"}'
        mock_flow = MagicMock()
        mock_flow.run_local_server.return_value = fresh_creds
        mock_flow_class.from_client_secrets_file.return_value = mock_flow

        provider = OAuthFileCredentials('test', str(creds), token, scopes=TEST_SCOPES, interactive=True)
        provider.refresh()

        mock_flow.run_local_server.assert_called_once_with(port=0)
        assert provider.valid
        assert token.read_text() == '{"token": "fresh"}'
        assert token.with_name('token.json.invalid').exists()

    @patch('korgalore.google_creds.InstalledAppFlow')
    def test_runs_oauth_flow_and_saves_token_when_no_token(self, mock_flow_class: MagicMock, tmp_path: Path) -> None:
        """Runs the OAuth flow interactively and saves the returned credentials."""
        creds = tmp_path / 'creds.json'
        creds.write_text('{}')
        token = tmp_path / 'token.json'
        mock_creds = MagicMock()
        mock_creds.valid = True
        mock_creds.to_json.return_value = '{"token": "fresh"}'
        mock_flow = MagicMock()
        mock_flow.run_local_server.return_value = mock_creds
        mock_flow_class.from_client_secrets_file.return_value = mock_flow

        provider = OAuthFileCredentials('test', str(creds), token, scopes=TEST_SCOPES)
        provider.refresh()

        mock_flow_class.from_client_secrets_file.assert_called_once_with(str(creds), TEST_SCOPES)
        mock_flow.run_local_server.assert_called_once_with(port=0)
        assert provider.valid
        assert token.read_text() == '{"token": "fresh"}'
        assert (token.stat().st_mode & 0o777) == 0o600

    def test_missing_credentials_file_raises(self, tmp_path: Path) -> None:
        """Missing credentials file raises ConfigurationError when refresh() runs."""
        provider = OAuthFileCredentials(
            'test', str(tmp_path / 'creds.json'), tmp_path / 'token.json', scopes=TEST_SCOPES
        )
        with pytest.raises(ConfigurationError) as exc_info:
            provider.refresh()
        assert 'not found' in str(exc_info.value)
        assert 'creds.json' in str(exc_info.value)

    @patch('korgalore.google_creds.Credentials')
    def test_expands_user_paths(self, mock_credentials: MagicMock, tmp_path: Path) -> None:
        """Tilde and environment variables in paths are expanded."""
        token = tmp_path / 'token.json'
        token.write_text('{}')
        creds = tmp_path / 'creds.json'
        creds.write_text('{}')
        mock_credentials.from_authorized_user_file.return_value = MagicMock(valid=True)

        with patch.dict('os.environ', {'HOME': str(tmp_path)}):
            provider = OAuthFileCredentials('test', '~/creds.json', '$HOME/token.json', scopes=TEST_SCOPES)
            valid_before = provider.valid
            assert not valid_before
            provider.refresh()
            assert provider.valid

        mock_credentials.from_authorized_user_file.assert_called_once_with(str(token))

    def test_corrupt_token_file_falls_back_gracefully(self, tmp_path: Path) -> None:
        """Corrupt or truncated token.json logs warning and raises AuthenticationError on refresh."""
        token = tmp_path / 'token.json'
        token.write_text('not valid json{')
        creds = tmp_path / 'creds.json'
        creds.write_text('{}')

        provider = OAuthFileCredentials('test', str(creds), token, scopes=TEST_SCOPES, interactive=False)
        assert not provider.valid
        with pytest.raises(AuthenticationError, match='requires authentication'):
            provider.refresh()
        assert not provider.valid

    def test_stored_token_insufficient_scopes_raises(self, tmp_path: Path) -> None:
        """Non-interactive OAuthFileCredentials raises InsufficientScopesError when scopes missing."""
        token = tmp_path / 'token.json'
        token.write_text('{}')
        mock_creds = MagicMock()
        mock_creds.valid = True
        mock_creds.scopes = ['https://example.invalid/scope.a']

        with patch('korgalore.google_creds.Credentials') as mock_c:
            mock_c.from_authorized_user_file.return_value = mock_creds
            provider = OAuthFileCredentials(
                'test',
                str(tmp_path / 'creds.json'),
                token,
                scopes=TEST_SCOPES,
                interactive=False,
            )
            with pytest.raises(InsufficientScopesError):
                provider.refresh()

    def test_default_scope_checker_and_custom_checker(self, tmp_path: Path) -> None:
        """Default checker validates normalized subsets and custom checkers override it."""
        assert default_scope_checker(
            ['https://example.invalid/scope.a/', 'https://example.invalid/scope.b'], TEST_SCOPES
        )
        assert default_scope_checker(None, TEST_SCOPES)
        assert not default_scope_checker(['https://example.invalid/scope.a'], TEST_SCOPES)

        token = tmp_path / 'token.json'
        token.write_text('{}')
        mock_creds = MagicMock()
        mock_creds.valid = True
        mock_creds.granted_scopes = ['https://example.invalid/scope.a']
        called: list[tuple[object, list[str]]] = []

        def custom_checker(granted: object, required: Sequence[str]) -> bool:
            called.append((granted, list(required)))
            return True

        with patch('korgalore.google_creds.Credentials') as mock_c:
            mock_c.from_authorized_user_file.return_value = mock_creds
            provider = OAuthFileCredentials(
                'test',
                str(tmp_path / 'creds.json'),
                token,
                scopes=TEST_SCOPES,
                interactive=False,
                scope_checker=custom_checker,
            )
            provider.refresh()
            assert provider.valid

        assert called == [
            (['https://example.invalid/scope.a'], TEST_SCOPES),
            (['https://example.invalid/scope.a'], TEST_SCOPES),
        ]

    def test_refresh_interactive_lacks_scopes_reauthenticates(self, tmp_path: Path) -> None:
        """Interactive refresh calls reauthenticate when loaded token lacks scopes."""
        creds_file = tmp_path / 'creds.json'
        creds_file.write_text('{}')
        token = tmp_path / 'token.json'
        token.write_text('{}')
        mock_creds = MagicMock()
        mock_creds.valid = True
        mock_creds.granted_scopes = ['https://example.invalid/scope.a']

        with (
            patch('korgalore.google_creds.Credentials') as mock_c,
            patch.object(OAuthFileCredentials, 'reauthenticate') as mock_reauth,
        ):
            mock_c.from_authorized_user_file.return_value = mock_creds
            provider = OAuthFileCredentials(
                'test',
                str(creds_file),
                token,
                scopes=TEST_SCOPES,
                interactive=True,
            )
            provider.refresh()
            mock_reauth.assert_called_once()

    def test_refresh_non_interactive_lacks_scopes_raises(self, tmp_path: Path) -> None:
        """Non-interactive refresh raises InsufficientScopesError when loaded token lacks scopes."""
        creds_file = tmp_path / 'creds.json'
        creds_file.write_text('{}')
        token = tmp_path / 'token.json'
        token.write_text('{}')
        mock_creds = MagicMock()
        mock_creds.valid = True
        mock_creds.granted_scopes = ['https://example.invalid/scope.a']

        with (
            patch('korgalore.google_creds.Credentials') as mock_c,
            patch.object(OAuthFileCredentials, 'reauthenticate') as mock_reauth,
        ):
            mock_c.from_authorized_user_file.return_value = mock_creds
            provider = OAuthFileCredentials(
                'test',
                str(creds_file),
                token,
                scopes=TEST_SCOPES,
                interactive=False,
            )
            with pytest.raises(InsufficientScopesError, match='kgl auth test'):
                provider.refresh()
            mock_reauth.assert_not_called()

    def test_refresh_partial_granted_scopes_raises_when_non_interactive(self, tmp_path: Path) -> None:
        """Partial granted_scopes after token refresh raises when non-interactive."""
        creds_file = tmp_path / 'creds.json'
        creds_file.write_text('{}')
        token = tmp_path / 'token.json'
        token.write_text('{"original": true}')
        mock_creds = MagicMock()
        mock_creds.valid = False
        mock_creds.refresh_token = 'rtok'
        mock_creds.scopes = TEST_SCOPES
        mock_creds.granted_scopes = TEST_SCOPES

        def partial_refresh(req: object) -> None:
            mock_creds.granted_scopes = ['https://example.invalid/scope.a']

        mock_creds.refresh.side_effect = partial_refresh

        with patch('korgalore.google_creds.Credentials') as mock_c:
            mock_c.from_authorized_user_file.return_value = mock_creds
            provider = OAuthFileCredentials(
                'test',
                str(creds_file),
                token,
                scopes=TEST_SCOPES,
                interactive=False,
            )
            with pytest.raises(InsufficientScopesError, match='kgl auth test'):
                provider.refresh()
        assert token.read_text() == '{"original": true}'

    def test_refresh_partial_granted_scopes_reauthenticates_when_interactive(self, tmp_path: Path) -> None:
        """Partial granted_scopes after token refresh reauthenticates when interactive."""
        creds_file = tmp_path / 'creds.json'
        creds_file.write_text('{}')
        token = tmp_path / 'token.json'
        token.write_text('{"original": true}')
        mock_creds = MagicMock()
        mock_creds.valid = False
        mock_creds.refresh_token = 'rtok'
        mock_creds.scopes = TEST_SCOPES
        mock_creds.granted_scopes = TEST_SCOPES

        def partial_refresh(req: object) -> None:
            mock_creds.granted_scopes = ['https://example.invalid/scope.a']

        mock_creds.refresh.side_effect = partial_refresh

        with (
            patch('korgalore.google_creds.Credentials') as mock_c,
            patch.object(OAuthFileCredentials, 'reauthenticate') as mock_reauth,
        ):
            mock_c.from_authorized_user_file.return_value = mock_creds
            provider = OAuthFileCredentials(
                'test',
                str(creds_file),
                token,
                scopes=TEST_SCOPES,
                interactive=True,
            )
            provider.refresh()
            mock_reauth.assert_called_once()
        assert token.read_text() == '{"original": true}'

    def test_reauthenticate_partial_consent_raises_without_saving(self, tmp_path: Path) -> None:
        """Partial browser consent raises InsufficientScopesError before saving token."""
        creds_file = tmp_path / 'creds.json'
        creds_file.write_text('{}')
        token = tmp_path / 'token.json'
        token.write_text('{"old": true}')

        partial_creds = MagicMock()
        partial_creds.granted_scopes = ['https://example.invalid/scope.a']
        mock_flow = MagicMock()
        mock_flow.run_local_server.return_value = partial_creds

        with patch(
            'korgalore.google_creds.InstalledAppFlow.from_client_secrets_file', return_value=mock_flow
        ) as mock_fc:
            provider = OAuthFileCredentials(
                'test',
                str(creds_file),
                token,
                scopes=TEST_SCOPES,
                interactive=True,
            )
            with pytest.raises(InsufficientScopesError, match='kgl auth test'):
                provider.reauthenticate()
            mock_fc.assert_called_once_with(str(creds_file), TEST_SCOPES)
        assert provider._creds is None
        assert token.read_text() == '{"old": true}'


class TestOAuthFileCredentialsRefresh:
    """Tests for refresh(), which runs long after the constructor.

    GmailTarget.connect() calls it for a token that has expired, and the
    API client calls it when Gmail answers 401 in the middle of a pull.
    """

    @pytest.fixture
    def loaded(self, tmp_path: Path) -> Loaded:
        """A provider that loaded a valid token without a browser login."""
        token = tmp_path / 'token.json'
        token.write_text('{"token": "old"}')
        with patch('korgalore.google_creds.Credentials') as mock_credentials:
            mock_creds = MagicMock(valid=True)
            mock_credentials.from_authorized_user_file.return_value = mock_creds
            provider = OAuthFileCredentials(
                'test', str(tmp_path / 'creds.json'), token, scopes=TEST_SCOPES, interactive=False
            )
            provider._load_token_file()
        return provider, mock_creds, token

    def test_refresh_saves_new_token(self, loaded: Loaded) -> None:
        """A refreshed access token is saved, so the next run does not refresh again."""
        provider, mock_creds, token = loaded
        mock_creds.to_json.return_value = '{"token": "new"}'

        provider.refresh(MagicMock())

        mock_creds.refresh.assert_called_once()
        assert token.read_text() == '{"token": "new"}'

    def test_revoked_refresh_token_sets_token_aside(self, loaded: Loaded) -> None:
        """A revoked token is moved aside, and the error lets the GUI offer a login."""
        provider, mock_creds, token = loaded
        mock_creds.refresh.side_effect = RefreshError

        with pytest.raises(AuthenticationError, match='invalid'):
            provider.refresh(MagicMock())

        assert not token.exists()
        assert token.with_name('token.json.invalid').read_text() == '{"token": "old"}'

    def test_no_token_non_interactive_raises(self, tmp_path: Path) -> None:
        """Without a token, a non-interactive refresh must not start a browser login."""
        creds = tmp_path / 'creds.json'
        creds.write_text('{}')
        provider = OAuthFileCredentials('test', str(creds), tmp_path / 'token.json', TEST_SCOPES, interactive=False)

        with (
            patch('korgalore.google_creds.InstalledAppFlow') as mock_flow_class,
            pytest.raises(AuthenticationError, match='requires authentication'),
        ):
            provider.refresh(MagicMock())

        mock_flow_class.from_client_secrets_file.assert_not_called()


class TestTokenCommandHelpers:
    """Tests for target-agnostic parse_token_command and run_token_command helpers."""

    def test_parse_expands_env_and_home(self, tmp_path: Path) -> None:
        """Splits quoted args and expands environment variables and tildes."""
        with patch.dict('os.environ', {'HOME': str(tmp_path), 'HELPER_ARG': 'work account'}):
            args = parse_token_command('~/bin/get-token --profile "$HELPER_ARG"', "target 'test'")

        assert args == [f'{tmp_path}/bin/get-token', '--profile', 'work account']

    @pytest.mark.parametrize(
        ('value', 'expected_match'),
        [
            (123, 'must be a string'),
            ('   ', 'cannot be empty'),
            ('unclosed "quote', 'syntax'),
        ],
        ids=['non-string', 'whitespace-only', 'bad-quoting'],
    )
    def test_parse_invalid_values_raise(self, value: object, expected_match: str) -> None:
        """Invalid command strings raise ConfigurationError."""
        with pytest.raises(ConfigurationError, match=expected_match):
            parse_token_command(value, "target 'test'")

    @patch('korgalore.google_creds.subprocess.run')
    def test_run_returns_stripped_token(self, mock_run: MagicMock) -> None:
        """Executes command without a shell and returns the stripped bearer token."""
        mock_run.return_value = subprocess.CompletedProcess(
            args=['get-token'], returncode=0, stdout='  valid-bearer-token\n', stderr=''
        )

        assert run_token_command(['get-token'], "target 'test'") == 'valid-bearer-token'
        mock_run.assert_called_once_with(
            ['get-token'],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding='utf-8',
            errors='replace',
            timeout=30,
            check=False,
        )

    @patch('korgalore.google_creds.subprocess.run')
    def test_run_nonzero_exit_raises_remote_error(self, mock_run: MagicMock) -> None:
        """Non-zero exit raises RemoteError including the last non-empty stderr line."""
        mock_run.return_value = subprocess.CompletedProcess(
            args=['get-token'], returncode=1, stdout='', stderr='ignored line\nauth failed\n'
        )

        with pytest.raises(RemoteError, match='auth failed'):
            run_token_command(['get-token'], "target 'test'")

    @pytest.mark.parametrize(
        'stdout',
        ['   \n', 'multi word token\n'],
        ids=['empty', 'embedded-whitespace'],
    )
    @patch('korgalore.google_creds.subprocess.run')
    def test_run_invalid_output_raises_remote_error(self, mock_run: MagicMock, stdout: str) -> None:
        """Empty or whitespace-containing stdout raises RemoteError."""
        mock_run.return_value = subprocess.CompletedProcess(args=['get-token'], returncode=0, stdout=stdout, stderr='')

        with pytest.raises(RemoteError, match='empty or invalid'):
            run_token_command(['get-token'], "target 'test'")

    @patch('korgalore.google_creds.subprocess.run')
    def test_run_timeout_raises_remote_error(self, mock_run: MagicMock) -> None:
        """Subprocess timeout raises RemoteError."""
        mock_run.side_effect = subprocess.TimeoutExpired(cmd='get-token', timeout=30)

        with pytest.raises(RemoteError, match='timed out after 30s'):
            run_token_command(['get-token'], "target 'test'")

    @patch('korgalore.google_creds.subprocess.run')
    def test_run_oserror_raises_configuration_error(self, mock_run: MagicMock) -> None:
        """Missing executable raises ConfigurationError."""
        mock_run.side_effect = FileNotFoundError('No such file or directory')

        with pytest.raises(ConfigurationError, match='Failed to execute'):
            run_token_command(['nonexistent-cmd'], "target 'test'")


class TestCommandCredentials:
    """Tests for CommandCredentials."""

    @patch('korgalore.google_creds.subprocess.run')
    def test_refresh_sets_token_and_marks_valid(self, mock_run: MagicMock) -> None:
        """CommandCredentials.refresh() invokes run_token_command and populates token."""
        mock_run.return_value = subprocess.CompletedProcess(
            args=['get-token'], returncode=0, stdout='valid-bearer-token\n', stderr=''
        )

        creds = CommandCredentials('test', ['get-token'])
        assert not creds.valid

        creds.refresh(None)

        assert creds.valid
        assert creds.token == 'valid-bearer-token'
