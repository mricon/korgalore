"""Miscellaneous CLI helper tests: key display and progress bar suppression.

Progress bar suppression across Click versions:

korgalore hides its progress bars by handing Click a throwaway stream rather
than by passing ``hidden=True``, which only exists in Click 8.3.0 and newer.
These tests pin the behaviour we rely on, so that a Click release changing how
a non-terminal output stream is treated fails here instead of dumping bar
noise into somebody's debug log.
"""

import io
from unittest.mock import patch

import click
import pytest
from click.testing import CliRunner

from korgalore import AuthenticationError, format_key_for_display
from korgalore.cli import auth, get_target, progress_file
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
