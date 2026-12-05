"""Miscellaneous CLI helper tests: key display and progress bar suppression.

Progress bar suppression across Click versions:

korgalore hides its progress bars by handing Click a throwaway stream rather
than by passing ``hidden=True``, which only exists in Click 8.3.0 and newer.
These tests pin the behaviour we rely on, so that a Click release changing how
a non-terminal output stream is treated fails here instead of dumping bar
noise into somebody's debug log.
"""

import io
from pathlib import Path
from unittest.mock import MagicMock, patch

import click
import pytest
from click.testing import CliRunner
from googleapiclient.errors import HttpError  # type: ignore[import-untyped]

from korgalore import AuthenticationError, InsufficientScopesError, format_key_for_display
from korgalore.cli import auth, get_target, progress_file, pull
from korgalore.gmail_target import MODIFY_SCOPES, GmailTarget, make_gmail_credentials
from korgalore.google_creds import OAuthFileCredentials
from tests.digest_helpers import make_ctx


@pytest.mark.parametrize(
    ('key', 'expected'),
    [
        ('lei:/home/user/foo/bar/queryname', 'lei:queryname'),
        ('lei:queryname', 'lei:queryname'),
        ('lei:/', 'lei:'),
        ('lei:/path/to/query/', 'lei:query'),
        # Lore keys are already normalized to the list name
        ('lkml', 'lkml'),
        ('ksummit', 'ksummit'),
        ('my-delivery', 'my-delivery'),
        ('https://example.com/feed', 'https://example.com/feed'),
        (None, ''),
    ],
    ids=[
        'lei-path',
        'lei-short',
        'lei-empty-component',
        'lei-trailing-slash',
        'lore-lkml',
        'lore-ksummit',
        'other-name',
        'other-url',
        'none',
    ],
)
def test_format_key_for_display(key: str | None, expected: str) -> None:
    assert format_key_for_display(key) == expected


def test_progress_file_visible() -> None:
    # None means "use Click's default", i.e. stdout.
    assert progress_file(False) is None


def test_progress_file_hidden() -> None:
    stream = progress_file(True)
    assert isinstance(stream, io.StringIO)
    # A fresh stream every call: two concurrent bars must not share one.
    assert progress_file(True) is not stream


def test_hidden_bar_writes_nothing_to_stdout(capsys: pytest.CaptureFixture[str]) -> None:
    items = list(range(5))
    stream = progress_file(True)
    with click.progressbar(items, label='Hiding', show_pos=True, file=stream) as bar:
        seen = list(bar)

    # The iteration must still work -- hiding the bar is not skipping the work.
    assert seen == items
    captured = capsys.readouterr()
    assert captured.out == ''
    assert captured.err == ''
    # Click's non-terminal path echoes the label once. Directing it at our own
    # stream is what keeps it off the user's terminal, so check it landed here.
    assert isinstance(stream, io.StringIO)
    assert 'Hiding' in stream.getvalue()


def test_pull_token_command_nonexistent_executable_aborts() -> None:
    runner = CliRunner()
    mock_feed = MagicMock()
    mock_feed.feed_key = 'test-feed'
    mock_feed.get_latest_commits_for_delivery.return_value = [(0, 'deadbeef')]
    mock_feed.is_noop_commit.return_value = False
    mock_feed.get_message_at_commit.return_value = b'From: test@example.com\n\nBody\n'

    creds = make_gmail_credentials(
        'test-target',
        {'token_command': '/nonexistent/korgalore-auth-token'},
        Path('/nonexistent/korgalore'),
    )
    target = GmailTarget('test-target', creds)

    ctx_obj = {
        'config': {
            'targets': {'test-target': {'type': 'gmail', 'token_command': '/nonexistent/korgalore-auth-token'}},
            'deliveries': {'test-deliv': {'target': 'test-target', 'feeds': ['test-feed']}},
        },
        'feeds': {'test-feed': mock_feed},
        'deliveries': {'test-deliv': (mock_feed, target, ['INBOX'], None)},
        'targets': {'test-target': target},
        'bozofilter': set(),
        'hide_bar': True,
    }

    with (
        patch('korgalore.cli.map_deliveries'),
        patch('korgalore.cli.map_tracked_threads'),
        patch('korgalore.cli.retry_all_failed_deliveries'),
    ):
        res = runner.invoke(pull, ['--no-update', '--force'], obj=ctx_obj)
        assert res.exit_code == 1
        assert res.exception is not None
        assert isinstance(res.exception, SystemExit)
        mock_feed.feed_lock.assert_called_once()
        mock_feed.feed_unlock.assert_called_once()
        mock_feed.mark_failed_delivery.assert_not_called()


class _Stdin:
    """Stand-in for sys.stdin that reports a fixed isatty() answer."""

    def __init__(self, tty: bool) -> None:
        self.tty = tty

    def isatty(self) -> bool:
        return self.tty


@pytest.mark.parametrize(
    ('gui_mode', 'stdin', 'expected'),
    [
        (False, _Stdin(True), True),
        # Timers and cron jobs have no terminal to answer a browser login
        (False, _Stdin(False), False),
        # Service managers can start us with stdin closed entirely
        (False, None, False),
        # The GUI runs its own login flow from the menu
        (True, _Stdin(True), False),
    ],
    ids=['tty', 'no-tty', 'no-stdin', 'gui'],
)
def test_get_target_interactive_only_on_terminal(gui_mode: bool, stdin: _Stdin | None, expected: bool) -> None:
    """A browser OAuth flow may only start when someone is there to finish it."""
    ctx = make_ctx(
        {
            'config': {'targets': {'test': {'type': 'gmail', 'credentials': 'creds.json'}}},
            'targets': {},
            'gui_mode': gui_mode,
        }
    )
    with (
        patch('sys.stdin', stdin),
        patch('korgalore.cli.get_gmail_target', return_value='target-service') as mock_gmail,
    ):
        assert get_target(ctx, 'test') == 'target-service'
    assert mock_gmail.call_args.kwargs['interactive'] is expected


@pytest.mark.parametrize('on_terminal', [True, False], ids=['tty', 'no-tty'])
def test_auth_without_terminal_says_to_use_one(on_terminal: bool, caplog: pytest.LogCaptureFixture) -> None:
    """Off a terminal no login can start, so "requires authentication" alone would be a dead end."""
    obj = {'config': {'targets': {'test': {'type': 'gmail', 'credentials': 'creds.json'}}}, 'targets': {}}
    error = AuthenticationError("Target 'test' requires authentication.", target_id='test', target_type='gmail')
    with (
        patch('korgalore.cli.stdin_is_terminal', return_value=on_terminal),
        patch('korgalore.cli.get_target', side_effect=error),
    ):
        result = CliRunner().invoke(auth, ['test'], obj=obj)

    assert result.exit_code == 1
    assert ('from a terminal' in caplog.text) is not on_terminal


def test_auth_connects_target_successfully() -> None:
    runner = CliRunner()
    ctx_obj = {
        'config': {'targets': {'test': {'type': 'gmail', 'credentials': 'creds.json'}}},
        'targets': {},
    }
    with patch('korgalore.cli.get_target') as mock_gt:
        target = MagicMock()
        mock_gt.return_value = target
        res = runner.invoke(auth, ['test'], obj=ctx_obj)
        assert res.exit_code == 0
        target.connect.assert_called_once()


def test_auth_aborts_when_connect_raises_insufficient_scopes() -> None:
    runner = CliRunner()
    ctx_obj = {
        'config': {'targets': {'test': {'type': 'gmail', 'credentials': 'creds.json'}}},
        'targets': {},
    }
    with patch('korgalore.cli.get_target') as mock_gt:
        target = MagicMock()
        target.connect.side_effect = InsufficientScopesError('need modify', target_id='test', target_type='gmail')
        mock_gt.return_value = target
        res = runner.invoke(auth, ['test'], obj=ctx_obj)
        assert res.exit_code == 1
        target.connect.assert_called_once()


def gmail_http_403_scope_error() -> HttpError:
    resp = MagicMock()
    resp.status = 403
    return HttpError(resp, b'{"error": {"message": "ACCESS_TOKEN_SCOPE_INSUFFICIENT"}}')


def test_auth_gmail_scope_probe_403_reauthenticates(tmp_path: Path) -> None:
    runner = CliRunner()
    creds_path = tmp_path / 'creds.json'
    creds_path.write_text('{}')
    provider = OAuthFileCredentials('test', str(creds_path), str(tmp_path / 'token.json'), scopes=MODIFY_SCOPES)
    provider._creds = MagicMock(valid=True, scopes=None, granted_scopes=None)
    gt = GmailTarget('test', creds=provider, requires_modify=True)

    probe_service = MagicMock()
    probe_service.users().labels().list().execute.return_value = {'labels': []}
    probe_service.users().messages().list().execute.side_effect = [
        gmail_http_403_scope_error(),
        {'messages': []},
    ]
    ctx_obj = {
        'config': {'targets': {'test': {'type': 'gmail', 'credentials': str(creds_path)}}},
        'targets': {},
    }

    with (
        patch('korgalore.cli.get_target', return_value=gt),
        patch('korgalore.gmail_target.build', return_value=probe_service),
        patch.object(provider, 'reauthenticate') as mock_reauth,
    ):
        mock_reauth.side_effect = lambda: setattr(
            provider, '_creds', MagicMock(valid=True, scopes=None, granted_scopes=None)
        )
        res = runner.invoke(auth, ['test'], obj=ctx_obj)
        assert res.exit_code == 0
        mock_reauth.assert_called_once()
        assert probe_service.users().messages().list().execute.call_count == 2


def test_auth_gmail_token_command_scope_probe_403_aborts() -> None:
    runner = CliRunner()
    ctx_obj = {
        'config': {'targets': {'test': {'type': 'gmail', 'token_command': 'get-token'}}},
        'targets': {},
    }
    probe_service = MagicMock()
    probe_service.users().labels().list().execute.return_value = {'labels': []}
    probe_service.users().messages().list().execute.side_effect = gmail_http_403_scope_error()
    gt = GmailTarget('test', creds=MagicMock(valid=True), requires_modify=True)

    with (
        patch('korgalore.cli.get_target', return_value=gt),
        patch('korgalore.gmail_target.build', return_value=probe_service),
    ):
        res = runner.invoke(auth, ['test'], obj=ctx_obj)
        assert res.exit_code == 1
