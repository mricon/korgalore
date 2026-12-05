"""Tests for CLI delivery mapping and subfolder template handling."""

import re
from datetime import datetime
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import click
import pytest
from click.testing import CliRunner

from korgalore import ConfigurationError
from korgalore.cli import get_target, map_deliveries, refresh_subfolder_templates, track_add
from korgalore.gmail_target import GmailTarget
from korgalore.imap_target import ImapTarget
from korgalore.maildir_target import MaildirTarget
from tests.digest_helpers import make_ctx


def run_map(tmp_path: Path, target: str = 'maildir', **delivery: Any) -> click.Context:
    """Run map_deliveries for one delivery against a maildir or imap target.

    Extra keyword arguments (subfolder, labels) become delivery settings.
    Returns the context so callers can inspect ctx.obj.
    """
    if target == 'maildir':
        maildir_path = tmp_path / 'mail'
        target_cfg: dict[str, Any] = {'type': 'maildir', 'path': str(maildir_path)}
        target_obj: Any = MaildirTarget('local', str(maildir_path))
        name = 'local'
    else:
        pw_file = tmp_path / 'password.txt'
        pw_file.write_text('secret')
        target_cfg = {
            'type': 'imap',
            'server': 'imap.example.com',
            'username': 'user@example.com',
            'password_file': str(pw_file),
        }
        target_obj = ImapTarget('imap-server', 'imap.example.com', 'user@example.com', password_file=str(pw_file))
        name = 'imap-server'

    ctx = make_ctx(
        {
            'config': {'targets': {name: target_cfg}, 'feeds': {}},
            'targets': {name: target_obj},
            'feeds': {},
            'deliveries': {},
        }
    )
    deliveries = {'test-delivery': {'feed': 'https://lore.kernel.org/test', 'target': name, **delivery}}
    with patch('korgalore.cli.get_feed_for_delivery') as mock_feed:
        mock_feed.return_value = MagicMock(feed_key='test')
        map_deliveries(ctx, deliveries)
    return ctx


class TestSubfolderTemplateMaildir:
    """Tests for strftime template expansion in Maildir subfolders."""

    @pytest.mark.parametrize('template', ['%Y/%m', 'Archive/%Y/%m/%d'], ids=['year-month', 'nested-archive'])
    def test_strftime_template_expanded_and_stored(self, tmp_path: Path, template: str) -> None:
        """Templates are expanded now, and the original is kept for GUI refresh."""
        ctx = run_map(tmp_path, subfolder=template)

        _, _, _, subfolder = ctx.obj['deliveries']['test-delivery']
        # Expanded the same way production does
        assert subfolder == datetime.now().astimezone().strftime(template)
        assert ctx.obj['subfolder_templates']['test-delivery'] == template

    def test_refresh_subfolder_templates(self, tmp_path: Path) -> None:
        """refresh_subfolder_templates re-expands stored templates."""
        ctx = run_map(tmp_path, subfolder='%Y-%m-%d_%H')

        _, _, _, initial_subfolder = ctx.obj['deliveries']['test-delivery']
        assert re.match(r'^\d{4}-\d{2}-\d{2}_\d{2}$', initial_subfolder)

        # Refresh should re-expand (will be same if run immediately)
        refresh_subfolder_templates(ctx)

        _, _, _, refreshed_subfolder = ctx.obj['deliveries']['test-delivery']
        # Re-expanding the stored template must not have degraded it to the
        # raw '%Y-%m-%d_%H' string.
        assert re.match(r'^\d{4}-\d{2}-\d{2}_\d{2}$', refreshed_subfolder)
        assert refreshed_subfolder == initial_subfolder


class TestSubfolderMapping:
    """Subfolder values that are accepted, and what they map to."""

    @pytest.mark.parametrize('target', ['maildir', 'imap'], ids=['maildir', 'imap'])
    def test_subfolder_without_template_unchanged(self, tmp_path: Path, target: str) -> None:
        """Subfolder without % is not treated as template, on any target."""
        ctx = run_map(tmp_path, target, subfolder='Lists/LKML')

        _, _, _, subfolder = ctx.obj['deliveries']['test-delivery']
        assert subfolder == 'Lists/LKML'
        assert 'test-delivery' not in ctx.obj['subfolder_templates']

    def test_empty_subfolder_treated_as_none(self, tmp_path: Path) -> None:
        ctx = run_map(tmp_path, subfolder='')

        _, _, _, subfolder = ctx.obj['deliveries']['test-delivery']
        assert subfolder is None

    def test_labels_without_percent_allowed(self, tmp_path: Path) -> None:
        ctx = run_map(tmp_path, labels=['INBOX', 'Lists/LKML'])

        _, _, labels, _ = ctx.obj['deliveries']['test-delivery']
        assert labels == ['INBOX', 'Lists/LKML']


class TestMapDeliveriesRejections:
    """Delivery settings that map_deliveries refuses."""

    @pytest.mark.parametrize(
        ('target', 'delivery', 'messages'),
        [
            (
                'imap',
                {'subfolder': '%Y/%m'},
                ['strftime templates in subfolder are only supported for Maildir', 'ImapTarget'],
            ),
            (
                'maildir',
                {'labels': ['INBOX', 'Archive/%Y']},
                ['strftime templates in labels are not supported', 'Archive/%Y'],
            ),
            ('maildir', {'subfolder': ['Lists', 'LKML']}, ['must be a string, not a list']),
        ],
        ids=['imap-subfolder-template', 'labels-percent', 'subfolder-list'],
    )
    def test_rejected(self, tmp_path: Path, target: str, delivery: dict[str, Any], messages: list[str]) -> None:
        with pytest.raises(ConfigurationError) as exc_info:
            run_map(tmp_path, target, **delivery)

        for message in messages:
            assert message in str(exc_info.value)

    def test_digest_with_rules_rejected(self, tmp_path: Path) -> None:
        with pytest.raises(ConfigurationError, match='rules are not supported on digest deliveries'):
            run_map(tmp_path, mode='digest', rules=[{'labels': ['INBOX']}])

    def test_delivery_rules_with_unknown_target_report_the_missing_target(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A typo in the target name must not be reported as a target type problem."""
        ctx = make_ctx({'config': {'targets': {}, 'feeds': {}}, 'targets': {}, 'feeds': {}, 'deliveries': {}})
        deliveries = {'d': {'feed': 'https://lore.kernel.org/test', 'target': 'missing', 'rules': [{'labels': ['X']}]}}
        with patch('korgalore.cli.get_feed_for_delivery'), pytest.raises(click.Abort):
            map_deliveries(ctx, deliveries)
        assert 'Target "missing" not found in configuration.' in caplog.messages

    @pytest.mark.parametrize('target_type', ['maildir', 'imap'])
    def test_delivery_rules_targeting_unsupported_target_rejected(self, tmp_path: Path, target_type: str) -> None:
        with pytest.raises(ConfigurationError, match="rules are only supported on deliveries to 'gmail' and 'jmap'"):
            run_map(tmp_path, target=target_type, rules=[{'labels': ['INBOX']}])


class TestRuleMapping:
    """Tests for target and delivery rules parsed during map_deliveries."""

    def test_maps_target_and_delivery_rules(self) -> None:
        target_obj = MagicMock()
        ctx = make_ctx(
            {
                'config': {
                    'targets': {
                        'my-gmail': {
                            'type': 'gmail',
                            'credentials': 'creds.json',
                            'rules': [{'recipient': 'me@example.com', 'labels': ['INBOX']}],
                        }
                    },
                    'feeds': {},
                },
                'targets': {'my-gmail': target_obj},
                'feeds': {},
                'deliveries': {},
            }
        )
        deliveries = {
            'lkml': {
                'feed': 'https://lore.kernel.org/lkml',
                'target': 'my-gmail',
                'labels': ['Lists/LKML'],
                'rules': [{'subject': 'PATCH', 'labels': ['Patches']}],
            }
        }
        with (
            patch('korgalore.cli.get_feed_for_delivery', return_value=MagicMock(feed_key='lkml')),
            patch('korgalore.cli.get_target', return_value=target_obj) as mock_gt,
        ):
            map_deliveries(ctx, deliveries)
            mock_gt.assert_called_once_with(ctx, 'my-gmail')

        assert len(ctx.obj['deliveries']['lkml']) == 4
        assert len(ctx.obj['target_rules']['my-gmail']) == 1
        assert len(ctx.obj['delivery_rules']['lkml']) == 1

    def test_unsupported_target_type_with_rules_rejected(self) -> None:
        ctx = make_ctx(
            {
                'config': {
                    'targets': {
                        'local': {
                            'type': 'maildir',
                            'path': '/tmp/mail',
                            'rules': [{'labels': ['INBOX']}],
                        }
                    },
                    'feeds': {},
                },
                'targets': {},
                'feeds': {},
                'deliveries': {},
            }
        )
        deliveries = {'lkml': {'feed': 'https://lore.kernel.org/lkml', 'target': 'local'}}
        with (
            patch('korgalore.cli.get_feed_for_delivery', return_value=MagicMock(feed_key='lkml')),
            pytest.raises(ConfigurationError, match="rules are only supported on 'gmail' and 'jmap' targets"),
        ):
            map_deliveries(ctx, deliveries)

    def test_invalid_target_rule_rejected(self) -> None:
        ctx = make_ctx(
            {
                'config': {
                    'targets': {
                        'my-gmail': {
                            'type': 'gmail',
                            'credentials': 'creds.json',
                            'rules': [{'subject': '[', 'labels': ['INBOX']}],
                        }
                    },
                    'feeds': {},
                },
                'targets': {},
                'feeds': {},
                'deliveries': {},
            }
        )
        deliveries = {'lkml': {'feed': 'https://lore.kernel.org/lkml', 'target': 'my-gmail'}}
        with (
            patch('korgalore.cli.get_feed_for_delivery', return_value=MagicMock(feed_key='lkml')),
            pytest.raises(ConfigurationError, match='invalid regex'),
        ):
            map_deliveries(ctx, deliveries)

    def test_get_target_computes_requires_modify_without_deliveries(self, tmp_path: Path) -> None:
        ctx = make_ctx(
            {
                'config': {
                    'targets': {
                        'my-gmail': {
                            'type': 'gmail',
                            'credentials': 'creds.json',
                            'rules': [{'recipient': 'me@example.com', 'labels': ['INBOX']}],
                        }
                    },
                    'deliveries': {},
                },
                'targets': {},
            }
        )
        with patch('korgalore.cli.get_xdg_config_dir', return_value=tmp_path):
            target = get_target(ctx, 'my-gmail')
        assert isinstance(target, GmailTarget)
        assert target.requires_modify is True

    def test_get_target_makes_jmap_look_for_older_copies_when_it_has_rules(self) -> None:
        """Without the account-wide lookup, a rule label could land on mail that is not new."""
        targets = {
            name: {'type': 'jmap', 'server': 'https://jmap.example.com', 'username': 'u', 'token': 't', **extra}
            for name, extra in (('ruled', {'rules': [{'labels': ['INBOX']}]}), ('plain', {}))
        }
        ctx = make_ctx({'config': {'targets': targets, 'deliveries': {}}, 'targets': {}})

        assert get_target(ctx, 'ruled').find_existing is True
        assert get_target(ctx, 'plain').find_existing is False

    def test_track_add_validates_target_rules_and_labels_before_lei_search(self, tmp_path: Path) -> None:
        runner = CliRunner()
        bad_rules_obj = {
            'config': {
                'targets': {
                    'my-gmail': {
                        'type': 'gmail',
                        'credentials': 'creds.json',
                        'rules': [{'subject': '[', 'labels': ['INBOX']}],
                    }
                }
            },
            'targets': {},
            'data_dir': tmp_path,
        }
        with (
            patch('korgalore.cli.get_xdg_config_dir', return_value=tmp_path),
            patch('korgalore.cli.create_lei_thread_search') as mock_lei,
        ):
            res = runner.invoke(track_add, ['https://lore.kernel.org/r/msg@example.com'], obj=bad_rules_obj)
            assert res.exit_code == 1
            mock_lei.assert_not_called()

        bad_labels_obj = {
            'config': {
                'targets': {
                    'my-gmail': {
                        'type': 'gmail',
                        'credentials': 'creds.json',
                    }
                }
            },
            'targets': {},
            'data_dir': tmp_path,
        }
        with (
            patch('korgalore.cli.get_xdg_config_dir', return_value=tmp_path),
            patch('korgalore.cli.create_lei_thread_search') as mock_lei,
        ):
            res = runner.invoke(
                track_add,
                ['https://lore.kernel.org/r/msg@example.com', '-l', 'Archive/%Y'],
                obj=bad_labels_obj,
            )
            assert res.exit_code == 1
            mock_lei.assert_not_called()
