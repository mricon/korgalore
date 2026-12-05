"""Tests for tracked thread delivery tuple format.

Verifies that map_tracked_threads() produces 4-tuples consistent with
map_deliveries(), so that retry_all_failed_deliveries() and perform_pull()
can unpack them without a ValueError.
"""

from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, call, patch

import pytest
from click.testing import CliRunner

from korgalore import AuthenticationError, ConfigurationError
from korgalore.cli import map_tracked_threads, track_add
from korgalore.gmail_target import GmailTarget
from korgalore.tracking import TrackedThread, TrackStatus
from tests.digest_helpers import make_ctx


def _make_tracked_thread(tmp_path: Path, labels: list[str] | None = None) -> TrackedThread:
    """Create a TrackedThread with sensible defaults."""
    now = datetime.now(UTC)
    return TrackedThread(
        track_id='track-abc123',
        msgid='<test@example.com>',
        subject='Test thread',
        target='local',
        labels=labels or ['INBOX'],
        lei_path=tmp_path / 'lei-test',
        created=now,
        last_update=now,
        last_new_message=now,
        status=TrackStatus.ACTIVE,
        message_count=1,
    )


def _map_tracked(tmp_path: Path, tracked: TrackedThread) -> tuple[MagicMock, MagicMock, dict[str, Any]]:
    """Run map_tracked_threads for one active thread.

    Returns the LeiFeed and target the delivery should be made of, and the
    resulting deliveries dict.
    """
    ctx = make_ctx(
        {
            'config': {'targets': {}, 'feeds': {}},
            'targets': {},
            'feeds': {},
            'deliveries': {},
            'data_dir': tmp_path / 'kgl-test',
        }
    )
    manifest = MagicMock()
    manifest.check_and_expire_threads.return_value = []
    manifest.get_active_threads.return_value = [tracked]
    feed = MagicMock()
    target = MagicMock()
    with (
        patch('korgalore.cli.get_tracking_manifest', return_value=manifest),
        patch('korgalore.cli.LeiFeed', return_value=feed),
        patch('korgalore.cli.get_target', return_value=target),
    ):
        map_tracked_threads(ctx)
    return feed, target, ctx.obj['deliveries']


class TestTrackedThreadDeliveryTuple:
    """Tracked thread deliveries must use the same 4-tuple as regular ones."""

    def test_tuple_unpacks_like_regular_delivery(self, tmp_path: Path) -> None:
        """The tuple must unpack as (feed, target, labels, subfolder) without error."""
        tracked = _make_tracked_thread(tmp_path)
        feed, target, deliveries = _map_tracked(tmp_path, tracked)

        # This is the exact unpacking used by retry_all_failed_deliveries
        assert list(deliveries) == [tracked.track_id]
        for delivery_name, (got_feed, got_target, labels, subfolder) in deliveries.items():
            assert delivery_name == tracked.track_id
            assert got_feed is feed
            assert got_target is target
            assert labels == ['INBOX']
            # Tracked threads do not support subfolders
            assert subfolder is None

    def test_labels_preserved(self, tmp_path: Path) -> None:
        """Labels from the tracked thread must appear in the delivery tuple."""
        tracked = _make_tracked_thread(tmp_path, labels=['patch-review', 'urgent'])
        _, _, deliveries = _map_tracked(tmp_path, tracked)

        _, _, labels, _ = deliveries[tracked.track_id]
        assert labels == ['patch-review', 'urgent']

    def test_target_rules_loaded_without_static_deliveries(self, tmp_path: Path) -> None:
        """Tracked threads get Gmail modify scope and parsed target_rules without static deliveries."""
        now = datetime.now(UTC)
        tracked = TrackedThread(
            track_id='track-rule1',
            msgid='<rule@example.com>',
            subject='Rule test',
            target='personal',
            labels=['Tracked'],
            lei_path=tmp_path / 'lei-rule1',
            created=now,
            last_update=now,
            last_new_message=now,
            status=TrackStatus.ACTIVE,
            message_count=1,
        )
        ctx = make_ctx(
            {
                'config': {
                    'targets': {
                        'personal': {
                            'type': 'gmail',
                            'credentials': 'creds.json',
                            'rules': [{'recipient': 'me@kernel.org', 'labels': ['INBOX']}],
                        }
                    },
                    'deliveries': {},
                },
                'targets': {},
                'feeds': {},
                'deliveries': {},
                'data_dir': tmp_path / 'kgl-test',
            }
        )
        manifest = MagicMock()
        manifest.check_and_expire_threads.return_value = []
        manifest.get_active_threads.return_value = [tracked]
        with (
            patch('korgalore.cli.get_tracking_manifest', return_value=manifest),
            patch('korgalore.cli.LeiFeed', return_value=MagicMock()),
            patch('korgalore.cli.get_xdg_config_dir', return_value=tmp_path),
        ):
            map_tracked_threads(ctx)

        _, target, _, _ = ctx.obj['deliveries'][tracked.track_id]
        assert isinstance(target, GmailTarget)
        assert target.requires_modify is True
        assert len(ctx.obj['target_rules']['personal']) == 1


class TestTrackAddPreFlightAndFailureHandling:
    """Tests for pre-flight validation and mid-loop failure handling in track_add."""

    @staticmethod
    def make_ctx_obj(tmp_path: Path) -> dict[str, Any]:
        return {
            'config': {'targets': {'personal': {'type': 'gmail'}}},
            'targets': {},
            'feeds': {},
            'deliveries': {},
            'bozofilter': set(),
            'data_dir': tmp_path / 'data',
            'hide_bar': True,
        }

    @pytest.mark.parametrize(
        ('connect_err', 'translate_err'),
        [
            (AuthenticationError('bad token', target_id='personal', target_type='gmail'), None),
            (None, ConfigurationError('Label missing not found')),
            # Not one of our own errors: google-auth and imaplib raise these as they are
            (ConnectionRefusedError('network down'), None),
        ],
        ids=['connect-auth-error', 'unknown-label-error', 'connect-os-error'],
    )
    def test_preflight_failure_avoids_lei_and_manifest_pollution(
        self,
        tmp_path: Path,
        connect_err: Exception | None,
        translate_err: Exception | None,
    ) -> None:
        """Target connection or label failure aborts before lei search or manifest creation."""
        target = MagicMock(spec=GmailTarget)
        target.DEFAULT_LABELS = ['INBOX']
        if connect_err is not None:
            target.connect.side_effect = connect_err
        if translate_err is not None:
            target.translate_labels.side_effect = translate_err

        manifest = MagicMock()
        manifest.get_thread_by_msgid.return_value = None

        obj = self.make_ctx_obj(tmp_path)
        obj['targets'] = {'personal': target}

        with (
            patch('korgalore.cli.get_tracking_manifest', return_value=manifest),
            patch('korgalore.cli.create_lei_thread_search') as mock_create,
            patch('korgalore.cli.close_requests_session') as mock_close,
        ):
            res = CliRunner().invoke(
                track_add,
                ['--target', 'personal', '--labels', 'NonExistent', 'test@example.com'],
                obj=obj,
            )

        assert res.exit_code == 1
        # A clean abort, not a traceback
        assert isinstance(res.exception, SystemExit)
        mock_create.assert_not_called()
        manifest.add_thread.assert_not_called()
        mock_close.assert_called_once_with()
        assert obj['targets'] == {}

    def test_unknown_rule_label_aborts_before_lei_search(self, tmp_path: Path) -> None:
        """A tracked thread uses its target's rules, so their labels are checked up front too."""

        def translate(labels: list[str]) -> list[str]:
            if 'Typo' in labels:
                raise ConfigurationError("Label 'Typo' not found")
            return labels

        target = MagicMock(spec=GmailTarget)
        target.identifier = 'personal'
        target.DEFAULT_LABELS = ['INBOX']
        target.translate_labels.side_effect = translate
        manifest = MagicMock()
        manifest.get_thread_by_msgid.return_value = None

        obj = self.make_ctx_obj(tmp_path)
        obj['config']['targets']['personal']['rules'] = [{'labels': ['Typo']}]
        obj['targets'] = {'personal': target}

        with (
            patch('korgalore.cli.get_tracking_manifest', return_value=manifest),
            patch('korgalore.cli.create_lei_thread_search') as mock_create,
            patch('korgalore.cli.close_requests_session'),
        ):
            res = CliRunner().invoke(track_add, ['--target', 'personal', 'test@example.com'], obj=obj)

        assert res.exit_code == 1
        mock_create.assert_not_called()
        manifest.add_thread.assert_not_called()

    def test_mid_loop_auth_error_records_remaining_commits_as_failed(self, tmp_path: Path) -> None:
        """Auth failure mid-delivery marks unattempted commits failed and initializes feed state."""
        target = MagicMock(spec=GmailTarget)
        target.identifier = 'personal'
        target.DEFAULT_LABELS = ['INBOX']
        manifest = MagicMock()
        manifest.get_thread_by_msgid.return_value = None
        manifest.add_thread.return_value = _make_tracked_thread(tmp_path)

        lei_feed = MagicMock()
        lei_feed.get_all_commits_in_epoch.return_value = ['c1', 'c2', 'c3']

        node = MagicMock()
        node.get_message_by_msgid.return_value = b'Subject: Test thread\n\nBody\n'

        obj = self.make_ctx_obj(tmp_path)
        obj['targets'] = {'personal': target}

        with (
            patch('korgalore.cli.get_tracking_manifest', return_value=manifest),
            patch('korgalore.cli.create_lei_thread_search', return_value=(0, b'')),
            patch('korgalore.cli.update_lei_search', return_value=(0, b'')),
            patch('korgalore.cli.get_lore_node', return_value=node),
            patch('korgalore.cli.write_archive_description'),
            patch('korgalore.cli.LeiFeed', return_value=lei_feed),
            patch('korgalore.cli.close_requests_session') as mock_close,
            patch(
                'korgalore.cli.deliver_commit',
                side_effect=['<m1@example.com>', AuthenticationError('expired', target_id='personal')],
            ),
        ):
            res = CliRunner().invoke(track_add, ['--target', 'personal', 'test@example.com'], obj=obj)

        assert res.exit_code == 1
        assert lei_feed.mark_failed_delivery.call_args_list == [
            call('track-abc123', 0, 'c2'),
            call('track-abc123', 0, 'c3'),
        ]
        lei_feed.save_delivery_info.assert_called_once_with('track-abc123', 0, latest_commit='c3')
        lei_feed.init_feed.assert_called_once_with()
        manifest.update_activity.assert_called_once_with('track-abc123', 1)
        mock_close.assert_called_once_with()
        assert obj['targets'] == {}
