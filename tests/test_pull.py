"""Tests for ``kgl pull`` and the cli functions it is built from.

Covers feed failures (``--fail-on-feed-error``), delivery state set up for
freshly cloned feeds, the lore node cache and the deliver_commit
regressions. A failed feed update is logged and skipped so the other feeds
still run. With --fail-on-feed-error, pull still does all its work, but
exits with status 3 at the end when any feed failed to update. Delivery
failures don't count.
"""

import logging
from collections.abc import Iterator
from datetime import UTC, datetime
from email.headerregistry import MessageIDHeader
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import click
import pytest
from click.testing import CliRunner
from google.auth.exceptions import TransportError

from korgalore import AuthenticationError, ConfigurationError, GitError, PublicInboxError, RemoteError, StateError
from korgalore.cli import (
    SKIPPED_NOOP_COMMIT,
    check_rule_labels,
    deliver_commit,
    get_lore_node,
    perform_pull,
    pull,
    raise_first_target_failure,
    update_all_feeds,
)
from korgalore.lore_feed import LoreFeed
from korgalore.maildir_target import MaildirTarget
from korgalore.pi_feed import PIFeed
from tests.conftest import make_pi_feed
from tests.digest_helpers import DAILY, InboxRepo, make_ctx


class _GoogleUnreachable(TransportError):
    """google-auth's TransportError, built without its untyped __init__."""

    def __init__(self) -> None:
        Exception.__init__(self, 'unable to reach oauth2.googleapis.com')


def _make_feed(feed_key: str, status: int = PIFeed.STATUS_UPDATED, error: Exception | None = None) -> MagicMock:
    """Create a mock feed that updates with ``status`` or raises ``error``."""
    feed = MagicMock(spec=LoreFeed)
    feed.feed_key = feed_key
    feed.feed_url = f'https://example.com/{feed_key}'
    if error is not None:
        feed.update_feed.side_effect = error
    else:
        feed.update_feed.return_value = status
    feed.has_pending_commits.return_value = False
    feed.get_latest_commits_for_delivery.return_value = [(0, f'{feed_key}-commit')]
    feed.STATUS_UPDATED = PIFeed.STATUS_UPDATED
    feed.STATUS_INITIALIZED = PIFeed.STATUS_INITIALIZED
    feed.STATUS_NOCHANGE = PIFeed.STATUS_NOCHANGE
    return feed


def _make_obj(
    feeds: dict[str, MagicMock], with_deliveries: bool = True, labels: list[str] | None = None
) -> dict[str, Any]:
    """Build ctx.obj with one delivery per feed, all to the same target."""
    target = MagicMock()
    target.identifier = 'test-target'
    deliveries: dict[str, tuple[Any, Any, list[str], Any]] = {}
    if with_deliveries:
        deliveries = {f'd-{key}': (feed, target, labels or [], None) for key, feed in feeds.items()}
    return {
        'config': {'deliveries': {d: {} for d in deliveries}},
        'feeds': feeds,
        'deliveries': deliveries,
        'targets': {},
        'bozofilter': set(),
        'hide_bar': True,
    }


@pytest.fixture
def pull_env() -> Iterator[MagicMock]:
    """Stub out config mapping, locking and state; yield the deliver_commit mock.

    By default every delivery succeeds and returns a fresh message-id.
    """
    mock_deliver = MagicMock(side_effect=lambda dname, *args, **kwargs: f'<{dname}@example.org>')
    with (
        patch('korgalore.cli.map_deliveries'),
        patch('korgalore.cli.map_tracked_threads'),
        patch('korgalore.cli.lock_all_feeds'),
        patch('korgalore.cli.unlock_all_feeds'),
        patch('korgalore.cli.retry_all_failed_deliveries'),
        patch('korgalore.cli.update_tracked_thread_activity'),
        patch('korgalore.cli.close_requests_session'),
        patch('korgalore.cli.get_tracking_manifest'),
        patch('korgalore.cli.deliver_commit', mock_deliver),
    ):
        yield mock_deliver


class TestUpdateAllFeedsRecordsFailures:
    """update_all_feeds() keeps a list of failed feeds in ctx.obj."""

    @pytest.mark.parametrize(
        ('status', 'updated', 'initialized'),
        [
            pytest.param(PIFeed.STATUS_NOCHANGE, [], [], id='nochange-in-neither-list'),
            pytest.param(PIFeed.STATUS_INITIALIZED, [], ['f'], id='initialized-in-second-list-only'),
            pytest.param(PIFeed.STATUS_UPDATED, ['f'], [], id='updated-in-first-list-only'),
            pytest.param(
                PIFeed.STATUS_UPDATED | PIFeed.STATUS_INITIALIZED, ['f'], ['f'], id='both-flags-in-both-lists'
            ),
        ],
    )
    def test_status_decides_the_list(self, status: int, updated: list[str], initialized: list[str]) -> None:
        """update_all_feeds returns (updated_feeds, initialized_feeds)."""
        ctx = make_ctx(_make_obj({'f': _make_feed('f', status)}))

        assert update_all_feeds(ctx) == (updated, initialized)

    def test_failed_feed_recorded_and_others_still_run(self) -> None:
        good_a = _make_feed('good-a')
        bad = _make_feed('bad', error=RemoteError('503 Service Unavailable'))
        good_b = _make_feed('good-b')
        ctx = make_ctx(_make_obj({'good-a': good_a, 'bad': bad, 'good-b': good_b}))

        updated, initialized = update_all_feeds(ctx)

        assert updated == ['good-a', 'good-b']
        assert initialized == []
        assert ctx.obj['failed_feeds'] == ['bad']
        good_b.update_feed.assert_called_once()

    @pytest.mark.parametrize('error', [RemoteError('boom'), PublicInboxError('lei up failed')])
    def test_each_handled_error_type_counts(self, error: Exception) -> None:
        ctx = make_ctx(_make_obj({'bad': _make_feed('bad', error=error)}))
        update_all_feeds(ctx)
        assert ctx.obj['failed_feeds'] == ['bad']

    def test_all_ok_gives_empty_list(self) -> None:
        ctx = make_ctx(_make_obj({'good': _make_feed('good')}))
        update_all_feeds(ctx)
        assert ctx.obj['failed_feeds'] == []

    def test_list_replaced_on_every_call(self) -> None:
        """A feed that recovers must not stay in the list (the GUI case)."""
        flaky = _make_feed('flaky')
        flaky.update_feed.side_effect = [RemoteError('timeout'), PIFeed.STATUS_NOCHANGE]
        ctx = make_ctx(_make_obj({'flaky': flaky}))

        update_all_feeds(ctx)
        assert ctx.obj['failed_feeds'] == ['flaky']
        update_all_feeds(ctx)
        assert ctx.obj['failed_feeds'] == []


class TestPerformPull:
    """perform_pull() keeps its return value and resets the list each pull."""

    def test_return_value_unchanged(self, pull_env: MagicMock) -> None:
        """gui.py unpacks perform_pull() as a 2-tuple."""
        feeds = {'good': _make_feed('good'), 'bad': _make_feed('bad', error=RemoteError('boom'))}
        ctx = make_ctx(_make_obj(feeds))

        changes, msgids = perform_pull(ctx, no_update=False, force=False, delivery_name=None)

        assert changes == {'d-good': 1}
        assert msgids == {'<d-good@example.org>'}
        assert ctx.obj['failed_feeds'] == ['bad']

    def test_failure_recorded_on_early_return(self, pull_env: MagicMock) -> None:
        """No deliveries to run still leaves the failed feeds in ctx.obj."""
        feeds = {'bad': _make_feed('bad', error=RemoteError('boom'))}
        ctx = make_ctx(_make_obj(feeds, with_deliveries=False))

        assert perform_pull(ctx, no_update=False, force=False, delivery_name=None) == ({}, set())
        assert ctx.obj['failed_feeds'] == ['bad']

    def test_no_update_resets_list(self, pull_env: MagicMock) -> None:
        """--no-update updates nothing, so an old failure must not linger."""
        ctx = make_ctx(_make_obj({'good': _make_feed('good')}))
        ctx.obj['failed_feeds'] = ['stale']

        perform_pull(ctx, no_update=True, force=False, delivery_name=None)

        assert ctx.obj['failed_feeds'] == []

    @pytest.mark.parametrize(
        'error',
        [
            RemoteError('network down'),
            # IMAP4_SSL() raises these before ImapTarget can wrap anything
            ConnectionRefusedError('connection refused'),
            TimeoutError('timed out'),
            # google-auth raises this when a token refresh cannot reach Google
            _GoogleUnreachable(),
        ],
        ids=['remote-error', 'connection-refused', 'timeout', 'google-transport'],
    )
    def test_target_connect_error_isolated(self, pull_env: MagicMock, error: Exception) -> None:
        """A target that cannot connect only loses its own deliveries for this pull."""
        feed1 = _make_feed('feed1')
        feed2 = _make_feed('feed2')
        t1 = MagicMock()
        t1.identifier = 'target1'
        t2 = MagicMock()
        t2.identifier = 'target2'
        t2.connect.side_effect = error

        obj = {
            'config': {'deliveries': {'d1': {}, 'd2': {}}},
            'feeds': {'feed1': feed1, 'feed2': feed2},
            'deliveries': {
                'd1': (feed1, t1, [], None),
                'd2': (feed2, t2, [], None),
            },
            'targets': {'target1': t1, 'target2': t2},
            'bozofilter': set(),
            'hide_bar': True,
        }
        ctx = make_ctx(obj)
        changes, _ = perform_pull(ctx, no_update=False, force=False, delivery_name=None)
        assert changes == {'d1': 1}
        assert 'd2' not in changes
        feed2.mark_failed_delivery.assert_not_called()

    def test_target_auth_error_recorded_after_unlock(self) -> None:
        """An auth failure is recorded for the caller; other targets still deliver."""
        feed1 = _make_feed('feed1')
        feed2 = _make_feed('feed2')
        t1 = MagicMock()
        t1.identifier = 'target1'
        t2 = MagicMock()
        t2.identifier = 'target2'
        auth_error = AuthenticationError('bad token', target_id='target2', target_type='gmail')
        t2.connect.side_effect = auth_error

        obj = {
            'config': {'deliveries': {'d1': {}, 'd2': {}}},
            'feeds': {'feed1': feed1, 'feed2': feed2},
            'deliveries': {
                'd1': (feed1, t1, [], None),
                'd2': (feed2, t2, [], None),
            },
            'targets': {'target1': t1, 'target2': t2},
            'bozofilter': set(),
            'hide_bar': True,
        }
        ctx = make_ctx(obj)
        mock_deliver = MagicMock(side_effect=lambda dname, *args, **kwargs: f'<{dname}@example.org>')
        with (
            patch('korgalore.cli.map_deliveries'),
            patch('korgalore.cli.map_tracked_threads'),
            patch('korgalore.cli.lock_all_feeds'),
            patch('korgalore.cli.unlock_all_feeds') as mock_unlock,
            patch('korgalore.cli.retry_all_failed_deliveries'),
            patch('korgalore.cli.update_tracked_thread_activity'),
            patch('korgalore.cli.close_requests_session'),
            patch('korgalore.cli.get_tracking_manifest'),
            patch('korgalore.cli.deliver_commit', mock_deliver),
        ):
            changes, msgids = perform_pull(ctx, no_update=False, force=False, delivery_name=None)

        # What did get delivered is still reported, so callers can show it
        assert changes == {'d1': 1}
        assert msgids == {'<d1@example.org>'}
        assert ctx.obj['failed_targets'] == {'target2': auth_error}
        mock_unlock.assert_called_once_with(ctx)
        feed2.mark_failed_delivery.assert_not_called()

    def test_auth_error_preferred_over_config_error(self) -> None:
        """The GUI only offers its auth button for an AuthenticationError, so that one wins."""
        auth_error = AuthenticationError('bad token', target_id='target2', target_type='gmail')
        failed: dict[str, Exception] = {
            'target1': ConfigurationError('bad config'),
            'target2': auth_error,
            'target3': RemoteError('transient'),
        }
        with pytest.raises(AuthenticationError) as exc_info:
            raise_first_target_failure(failed)
        assert exc_info.value is auth_error

    def test_transient_failures_are_not_raised(self) -> None:
        """A target that could not connect this time does not fail the whole run."""
        raise_first_target_failure({'target1': RemoteError('network down'), 'target2': TimeoutError()})

    def test_failed_targets_reset_each_pull(self, pull_env: MagicMock) -> None:
        """The GUI reuses one ctx, so an old target failure must not linger."""
        ctx = make_ctx(_make_obj({'good': _make_feed('good')}))
        ctx.obj['failed_targets'] = {'stale': AuthenticationError('old', target_id='stale')}

        perform_pull(ctx, no_update=True, force=False, delivery_name=None)

        assert ctx.obj['failed_targets'] == {}

    def test_two_pull_pending_commits_recovered_without_feed_update(self, tmp_path: Path) -> None:
        """Pull 2 delivers pending commits stranded when Pull 1 connect failed."""
        feed_dir = tmp_path / 'feed'
        repo = InboxRepo(feed_dir)
        when = datetime(2026, 10, 1, 8, 0, tzinfo=UTC)
        c1 = repo.add(b'From: a@example.com\nSubject: First\nMessage-ID: <1@example.com>\n\nFirst\n', when)
        c2 = repo.add(b'From: b@example.com\nSubject: Second\nMessage-ID: <2@example.com>\n\nSecond\n', when)

        feed = make_pi_feed(feed_dir, key='test-feed')
        feed.save_delivery_info('d1', epoch=0, latest_commit=c1)
        feed.save_feed_state(epoch=0, latest_commit=c2)

        maildir = MaildirTarget('local', str(tmp_path / 'maildir'))

        def make_pull_obj() -> dict[str, Any]:
            return {
                'config': {'deliveries': {'d1': {}}},
                'feeds': {'test-feed': feed},
                'deliveries': {'d1': (feed, maildir, [], None)},
                'targets': {'local': maildir},
                'bozofilter': set(),
                'hide_bar': True,
            }

        with (
            patch('korgalore.cli.map_deliveries'),
            patch('korgalore.cli.map_tracked_threads'),
            patch('korgalore.cli.update_tracked_thread_activity'),
            patch('korgalore.cli.close_requests_session'),
            patch.object(feed, 'update_feed', side_effect=[PIFeed.STATUS_UPDATED, PIFeed.STATUS_NOCHANGE], create=True),
        ):
            # Pull 1: feed reports updated, target connect fails before delivery
            with patch.object(maildir, 'connect', side_effect=RemoteError('temporary failure')):
                changes1, _ = perform_pull(make_ctx(make_pull_obj()), no_update=False, force=False, delivery_name=None)
            assert changes1 == {}
            assert feed.has_pending_commits('d1')

            # Pull 2: feed has no new upstream commits, yet pending c2 is delivered
            changes2, msgids2 = perform_pull(
                make_ctx(make_pull_obj()), no_update=False, force=False, delivery_name=None
            )
            assert changes2 == {'d1': 1}
            assert msgids2 == {'<2@example.com>'}
            assert not feed.has_pending_commits('d1')

    def test_digest_config_error_isolated_then_aborts_pull(self) -> None:
        """A failing digest isolates its target so healthy digests run, then pull exits 1."""
        feed1 = _make_feed('feed1')
        feed2 = _make_feed('feed2')
        t1 = MagicMock()
        t1.identifier = 'target1'
        t2 = MagicMock()
        t2.identifier = 'target2'
        obj = {
            'config': {'deliveries': {'dig1': {}, 'dig2': {}}},
            'feeds': {'feed1': feed1, 'feed2': feed2},
            'deliveries': {
                'dig1': (feed1, t1, [], None),
                'dig2': (feed2, t2, [], None),
            },
            'digest_schedules': {'dig1': DAILY, 'dig2': DAILY},
            'targets': {'target1': t1, 'target2': t2},
            'bozofilter': set(),
            'hide_bar': True,
        }
        sent_digests: list[str] = []

        def fake_send_digest(dname: str, *args: Any, **kwargs: Any) -> list[dict[str, str]]:
            if dname == 'dig1':
                raise ConfigurationError('unknown label')
            sent_digests.append(dname)
            return [{'Subject': 'ok', 'Message-ID': '<d2@x>'}]

        with (
            patch('korgalore.cli.map_deliveries'),
            patch('korgalore.cli.map_tracked_threads'),
            patch('korgalore.cli.retry_all_failed_deliveries'),
            patch('korgalore.cli.update_tracked_thread_activity'),
            patch('korgalore.cli.close_requests_session'),
            patch('korgalore.cli.get_tracking_manifest'),
            patch('korgalore.cli.send_digest', side_effect=fake_send_digest),
        ):
            res = CliRunner().invoke(pull, ['--no-update'], obj=obj)

        assert res.exit_code == 1
        assert sent_digests == ['dig2']
        feed1.feed_unlock.assert_called_once()
        feed2.feed_unlock.assert_called_once()

    def test_retry_all_failed_deliveries_without_failed_targets_skips_failed_target(self) -> None:
        """retry_all_failed_deliveries isolates target errors even without passed failed_targets."""
        from korgalore.cli import retry_all_failed_deliveries

        feed1 = _make_feed('feed1')
        feed1.get_failed_commits_for_delivery.return_value = [(0, 'c1'), (0, 'c2')]

        feed2 = _make_feed('feed2')
        feed2.get_failed_commits_for_delivery.return_value = [(0, 'c3')]

        t1 = MagicMock()
        t1.identifier = 'target1'
        t2 = MagicMock()
        t2.identifier = 'target2'

        obj = {
            'deliveries': {
                'd1': (feed1, t1, [], None),
                'd2': (feed2, t2, [], None),
            },
            'targets': {'target1': t1, 'target2': t2},
            'bozofilter': set(),
            'hide_bar': True,
        }
        ctx = make_ctx(obj)

        delivered: list[str] = []

        def fake_deliver_commit(dname: str, target: Any, *args: Any, **kwargs: Any) -> str:
            if target.identifier == 'target1':
                raise AuthenticationError('auth failed', target_id='target1')
            delivered.append(dname)
            return f'<{dname}@example.org>'

        with patch('korgalore.cli.deliver_commit', side_effect=fake_deliver_commit):
            retry_all_failed_deliveries(ctx)

        # target1 failed on c1, so c2 was skipped; target2's c3 was successfully delivered
        assert delivered == ['d2']


class TestPullExitStatus:
    """The exit status of the pull command itself."""

    @staticmethod
    def _invoke(obj: dict[str, Any], *args: str) -> Any:
        return CliRunner().invoke(pull, list(args), obj=obj)

    @pytest.mark.parametrize(
        'error',
        [
            AuthenticationError('bad token', target_id='target2', target_type='gmail'),
            ConfigurationError('unknown label'),
        ],
        ids=['auth-error', 'config-error'],
    )
    def test_target_failure_reports_deliveries_then_exits_1(
        self, pull_env: MagicMock, caplog: pytest.LogCaptureFixture, error: Exception
    ) -> None:
        """A broken target fails the run, but the user still sees what was delivered."""
        feed1 = _make_feed('feed1')
        feed2 = _make_feed('feed2')
        t1 = MagicMock()
        t1.identifier = 'target1'
        t2 = MagicMock()
        t2.identifier = 'target2'
        t2.connect.side_effect = error
        obj = {
            'config': {'deliveries': {'d1': {}, 'd2': {}}},
            'feeds': {'feed1': feed1, 'feed2': feed2},
            'deliveries': {'d1': (feed1, t1, [], None), 'd2': (feed2, t2, [], None)},
            'targets': {'target1': t1, 'target2': t2},
            'bozofilter': set(),
            'hide_bar': True,
        }

        with caplog.at_level(logging.INFO, logger='korgalore'):
            result = self._invoke(obj)

        assert result.exit_code == 1, result.output
        assert '  d1: 1' in caplog.messages
        # Said once, where it happened; the exit must not repeat it
        assert result.output.count(str(error)) == 1

    def test_feed_failure_exits_3(self, pull_env: MagicMock) -> None:
        feeds = {
            'good-a': _make_feed('good-a'),
            'bad': _make_feed('bad', error=RemoteError('503 Service Unavailable')),
            'good-b': _make_feed('good-b'),
        }
        result = self._invoke(_make_obj(feeds), '--fail-on-feed-error')

        assert result.exit_code == 3, result.output
        assert 'Feeds that failed to update:' in result.output
        assert '  bad' in result.output
        # The other feeds and their deliveries still ran
        delivered = sorted(c.args[0] for c in pull_env.call_args_list)
        assert delivered == ['d-good-a', 'd-good-b']

    def test_feed_failure_without_flag_exits_0(self, pull_env: MagicMock) -> None:
        feeds = {'good': _make_feed('good'), 'bad': _make_feed('bad', error=RemoteError('boom'))}
        result = self._invoke(_make_obj(feeds))

        assert result.exit_code == 0, result.output
        assert 'Feeds that failed to update:' not in result.output

    def test_all_ok_exits_0(self, pull_env: MagicMock) -> None:
        result = self._invoke(_make_obj({'good': _make_feed('good')}), '--fail-on-feed-error')
        assert result.exit_code == 0, result.output

    def test_delivery_failure_does_not_count(self, pull_env: MagicMock) -> None:
        """A failed delivery doesn't change what the feed archive holds."""
        pull_env.side_effect = None
        pull_env.return_value = None  # deliver_commit() returns None on failure
        result = self._invoke(_make_obj({'good': _make_feed('good')}), '--fail-on-feed-error')

        pull_env.assert_called_once()
        assert result.exit_code == 0, result.output

    def test_no_update_exits_0(self, pull_env: MagicMock) -> None:
        bad = _make_feed('bad', error=RemoteError('boom'))
        result = self._invoke(_make_obj({'bad': bad}), '--no-update', '--fail-on-feed-error')

        assert result.exit_code == 0, result.output
        bad.update_feed.assert_not_called()


class TestDeliveryStateInitOnClone:
    """perform_pull initialises delivery state for newly cloned feeds.

    When update_all_feeds() reports newly initialised feeds, delivery state
    is set up immediately so the next pull cycle can deliver new commits
    without wasting a run.
    """

    @staticmethod
    def _pull(
        feeds: dict[str, MagicMock], initialized: list[str], no_update: bool = False
    ) -> tuple[Any, dict[str, MagicMock]]:
        """Pull with every feed lacking delivery state; return update mock and feeds."""
        for feed in feeds.values():
            feed.load_delivery_info.side_effect = StateError('no state')
        ctx = make_ctx(_make_obj(feeds, labels=['label']))
        with patch('korgalore.cli.update_all_feeds', return_value=([], initialized)) as mock_update:
            perform_pull(ctx, no_update=no_update, force=False, delivery_name=None)
        return mock_update, feeds

    def test_initialized_feed_gets_delivery_state(self, pull_env: MagicMock) -> None:
        """Every delivery of a newly initialised feed gets its state saved."""
        feed = _make_feed('new-feed')
        feed.feed_key = 'new-feed'
        target = MagicMock()
        deliveries = {
            'delivery-a': (feed, target, ['label-a'], None),
            'delivery-b': (feed, target, ['label-b'], None),
        }
        obj = _make_obj({'new-feed': feed}, with_deliveries=False)
        obj['deliveries'] = deliveries
        obj['config'] = {'deliveries': {d: {} for d in deliveries}}
        feed.load_delivery_info.side_effect = StateError('no state')

        with patch('korgalore.cli.update_all_feeds', return_value=([], ['new-feed'])):
            perform_pull(make_ctx(obj), no_update=False, force=False, delivery_name=None)

        assert sorted(c.args[0] for c in feed.save_delivery_info.call_args_list) == ['delivery-a', 'delivery-b']

    def test_existing_state_not_reinitialised(self, pull_env: MagicMock) -> None:
        """If delivery state already exists, save_delivery_info is not called."""
        feed = _make_feed('new-feed')
        ctx = make_ctx(_make_obj({'new-feed': feed}))

        with patch('korgalore.cli.update_all_feeds', return_value=([], ['new-feed'])):
            perform_pull(ctx, no_update=False, force=False, delivery_name=None)

        feed.load_delivery_info.assert_called_once_with('d-new-feed')
        feed.save_delivery_info.assert_not_called()

    def test_no_init_when_no_update(self, pull_env: MagicMock) -> None:
        """With no_update=True, no initialisation is attempted."""
        mock_update, feeds = self._pull({'new-feed': _make_feed('new-feed')}, ['new-feed'], no_update=True)

        mock_update.assert_not_called()
        feeds['new-feed'].load_delivery_info.assert_not_called()
        feeds['new-feed'].save_delivery_info.assert_not_called()

    def test_unrelated_feed_not_initialized(self, pull_env: MagicMock) -> None:
        """Deliveries for non-initialized feeds are not touched."""
        _, feeds = self._pull(
            {'init-feed': _make_feed('init-feed'), 'other-feed': _make_feed('other-feed')}, ['init-feed']
        )

        feeds['init-feed'].save_delivery_info.assert_called_once_with('d-init-feed')
        feeds['other-feed'].load_delivery_info.assert_not_called()
        feeds['other-feed'].save_delivery_info.assert_not_called()


class TestGetLoreNode:
    """get_lore_node() caches one node per origin."""

    @staticmethod
    def _make_ctx() -> click.Context:
        """Create a Click context with an empty lore_nodes cache."""
        return make_ctx({'lore_nodes': {}})

    def test_same_origin_returns_same_node(self) -> None:
        """Two URLs on the same host return the same cached node."""
        ctx = self._make_ctx()
        with patch('korgalore.cli.make_lore_node') as mock_make:
            mock_make.return_value = MagicMock()
            node1 = get_lore_node(ctx, 'https://lore.kernel.org/lkml')
            node2 = get_lore_node(ctx, 'https://lore.kernel.org/netdev')

        assert node1 is node2
        # Only one node should have been created
        mock_make.assert_called_once()

    def test_different_origins_return_different_nodes(self) -> None:
        """URLs on different hosts get separate nodes, e.g. subspace next to lore."""
        ctx = self._make_ctx()
        with patch('korgalore.cli.make_lore_node') as mock_make:
            mock_make.side_effect = [MagicMock(name='lore'), MagicMock(name='subspace')]
            node_lore = get_lore_node(ctx, 'https://lore.kernel.org/lkml')
            node_subspace = get_lore_node(ctx, 'https://subspace.kernel.org/_lists/helpdesk')

        assert node_lore is not node_subspace
        assert mock_make.call_count == 2
        assert len(ctx.obj['lore_nodes']) == 2

    def test_default_url_is_lore(self) -> None:
        """Default call creates a lore.kernel.org node."""
        ctx = self._make_ctx()
        with patch('korgalore.cli.make_lore_node') as mock_make:
            mock_make.return_value = MagicMock()
            get_lore_node(ctx)

        mock_make.assert_called_once_with(url='https://lore.kernel.org/all')

    def test_node_closed_on_context_close(self) -> None:
        """Created nodes are closed when the context tears down."""
        ctx = self._make_ctx()
        mock_node = MagicMock()
        with patch('korgalore.cli.make_lore_node', return_value=mock_node):
            get_lore_node(ctx, 'https://lore.kernel.org/lkml')

        mock_node.close.assert_not_called()
        ctx.close()
        mock_node.close.assert_called_once()


class TestDeliverBadObjectCommit:
    """Regression: deliver_commit must handle bad-object commits gracefully.

    When a commit in the failed delivery list is no longer available
    locally (bad object / missing packfile), deliver_commit must not
    crash the entire retry loop.  It should record the failure and
    move on.

    See: c4de9f25-0c60-49e4-925f-7749eba57264@app.fastmail.com
    """

    def test_bad_object_during_retry_records_failure(self) -> None:
        """deliver_commit marks a bad-object commit as failed, not crashed."""
        feed = MagicMock()
        feed.is_noop_commit.side_effect = GitError('Bad object: deadbeef')

        result = deliver_commit('test-delivery', MagicMock(), feed, 0, 'deadbeef' * 5, ['label'], was_failing=True)

        assert result is None
        feed.mark_failed_delivery.assert_called_once_with('test-delivery', 0, 'deadbeef' * 5)


class TestDeliverUnparseableMsgid:
    """deliver_commit must deliver a message whose Message-ID crashes the parser.

    CPython 3.11 and older 3.12 releases raise IndexError from the stdlib
    Message-ID parser on IDs such as ``<<id@host>>``; the patch stands in
    for them. The header is only used for bookkeeping, so it must not stop
    delivery.

    See: 05a7f241-be66-4586-9097-26e18eacf5b1@oss.qualcomm.com
    """

    def test_message_is_delivered(self) -> None:
        feed = MagicMock()
        feed.feed_key = 'netdev'
        feed.is_noop_commit.return_value = False
        feed.get_message_at_commit.return_value = b'From: a@example.com\nMessage-ID: <<bad@example.com>>\n\nbody\n'
        target = MagicMock()

        with patch.object(MessageIDHeader, 'value_parser', side_effect=IndexError('list index out of range')):
            result = deliver_commit('d', target, feed, 0, 'commit1', ['label'])

        assert result == '<<bad@example.com>>'
        target.import_message.assert_called_once()
        feed.mark_failed_delivery.assert_not_called()


class TestRetryNoopDoesNotRewindPointer:
    """Regression: retrying a noop commit must not rewind the delivery pointer.

    When a noop commit (rm/purge) is in the failed list and gets retried,
    deliver_commit must pass was_failing through so the entry is removed
    from the failed list. (That mark_successful_delivery then does not
    save_delivery_info for retried commits is tested in test_pi_feed.py.)

    See: e77298ce-1e3e-449f-9864-b4fcf77a00b4@app.fastmail.com
    """

    def test_noop_retry_passes_was_failing(self) -> None:
        """deliver_commit passes was_failing to mark_successful_delivery for noops."""
        feed = MagicMock()
        feed.is_noop_commit.return_value = True

        result = deliver_commit('test-delivery', MagicMock(), feed, 0, 'abc123', ['label'], was_failing=True)

        assert result == SKIPPED_NOOP_COMMIT
        feed.mark_successful_delivery.assert_called_once_with('test-delivery', 0, 'abc123', was_failing=True)


class TestDeliveryRulesExecution:
    """Tests for evaluating rules and passing initial_labels during deliver_commit and pull."""

    def test_deliver_commit_passes_initial_labels_when_rule_matches(self) -> None:
        from korgalore.rules import parse_rules

        feed = MagicMock()
        feed.feed_key = 'lkml'
        feed.is_noop_commit.return_value = False
        feed.get_message_at_commit.return_value = (
            b'From: alice@example.com\r\nTo: bob@kernel.org\r\nMessage-ID: <m1@example.org>\r\n\r\nBody'
        )
        target = MagicMock()
        rules = parse_rules([{'recipient': 'bob@kernel.org', 'labels': ['INBOX']}], "delivery 'd'")

        deliver_commit('d', target, feed, 0, 'commit1', ['Lists/LKML'], rules=rules)

        assert target.import_message.call_args.kwargs['initial_labels'] == ['INBOX']

    def test_deliver_commit_passes_none_when_rule_does_not_match(self) -> None:
        from korgalore.rules import parse_rules

        feed = MagicMock()
        feed.feed_key = 'lkml'
        feed.is_noop_commit.return_value = False
        feed.get_message_at_commit.return_value = (
            b'From: alice@example.com\r\nTo: list@vger.kernel.org\r\nMessage-ID: <m2@example.org>\r\n\r\nBody'
        )
        target = MagicMock()
        rules = parse_rules([{'recipient': 'bob@kernel.org', 'labels': ['INBOX']}], "delivery 'd'")

        deliver_commit('d', target, feed, 0, 'commit2', ['Lists/LKML'], rules=rules)

        assert target.import_message.call_args.kwargs['initial_labels'] is None

    def test_perform_pull_and_retry_combine_target_and_delivery_rules(self) -> None:
        from korgalore.cli import retry_all_failed_deliveries
        from korgalore.rules import parse_rules

        feed = _make_feed('lkml')
        feed.is_noop_commit.return_value = False
        feed.get_message_at_commit.return_value = (
            b'From: dev@example.org\r\n'
            b'To: me@kernel.org\r\n'
            b'Subject: [PATCH] Fix bug\r\n'
            b'Message-ID: <patch@example.org>\r\n\r\nBody'
        )
        feed.get_failed_commits_for_delivery.return_value = []
        feed.get_latest_commits_for_delivery.return_value = [(0, 'c1')]

        tracked_feed = _make_feed('track-abc')
        tracked_feed.is_noop_commit.return_value = False
        tracked_feed.get_message_at_commit.return_value = (
            b'From: dev@example.org\r\nTo: me@kernel.org\r\nMessage-ID: <reply@example.org>\r\n\r\nBody'
        )
        tracked_feed.get_failed_commits_for_delivery.return_value = [(0, 'retry-1')]
        tracked_feed.get_latest_commits_for_delivery.return_value = [(0, 'c2')]

        target = MagicMock()
        target.identifier = 'personal'
        target_rules = parse_rules([{'recipient': 'me@kernel.org', 'labels': ['INBOX']}], "target 'personal'")
        delivery_rules = parse_rules([{'subject': 'PATCH', 'labels': ['Patches']}], "delivery 'd-lkml'")

        ctx = make_ctx(
            {
                'config': {'deliveries': {'d-lkml': {}, 'track-abc': {}}},
                'feeds': {'lkml': feed, 'track-abc': tracked_feed},
                'deliveries': {
                    'd-lkml': (feed, target, ['Lists/LKML'], None),
                    'track-abc': (tracked_feed, target, ['Tracked'], None),
                },
                'target_rules': {'personal': target_rules},
                'delivery_rules': {'d-lkml': delivery_rules},
                'targets': {'personal': target},
                'bozofilter': set(),
                'hide_bar': True,
            }
        )

        retry_all_failed_deliveries(ctx)
        assert target.import_message.call_args.kwargs['initial_labels'] == ['INBOX']

        target.import_message.reset_mock()
        tracked_feed.get_failed_commits_for_delivery.return_value = []
        with (
            patch('korgalore.cli.map_deliveries'),
            patch('korgalore.cli.map_tracked_threads'),
            patch('korgalore.cli.lock_all_feeds'),
            patch('korgalore.cli.unlock_all_feeds'),
            patch('korgalore.cli.retry_all_failed_deliveries'),
            patch('korgalore.cli.update_tracked_thread_activity'),
            patch('korgalore.cli.close_requests_session'),
            patch('korgalore.cli.get_tracking_manifest'),
        ):
            perform_pull(ctx, no_update=True, force=True, delivery_name=None)

        calls = target.import_message.call_args_list
        assert [c.kwargs['delivery_name'] for c in calls] == ['d-lkml', 'track-abc']
        assert calls[0].kwargs['initial_labels'] == ['INBOX', 'Patches']
        assert calls[1].kwargs['initial_labels'] == ['INBOX']


def _picky_target(identifier: str, known: set[str]) -> MagicMock:
    """A target whose translate_labels() rejects every label it does not know."""

    def translate(labels: list[str]) -> list[str]:
        for label in labels:
            if label not in known:
                raise ConfigurationError(f"Label '{label}' not found")
        return labels

    target = MagicMock()
    target.identifier = identifier
    target.translate_labels.side_effect = translate
    return target


class TestRuleLabelsCheckedAtConnect:
    """A rule's labels are only used when the rule matches, which can be days later.

    Without an early check, a typo in a rule would stop its target at some
    random time, on the first message that happens to match.
    """

    @pytest.mark.parametrize(
        ('target_rules', 'delivery_rules', 'named'),
        [
            ({'t1': [{'labels': ['Typo']}]}, {}, "target 't1'"),
            ({}, {'d1': [{'labels': ['INBOX']}, {'labels': ['Typo']}]}, "delivery 'd1'"),
        ],
        ids=['target-rule', 'delivery-rule'],
    )
    def test_unknown_label_names_its_source(
        self, target_rules: dict[str, Any], delivery_rules: dict[str, Any], named: str
    ) -> None:
        from korgalore.rules import parse_rules

        target = _picky_target('t1', {'INBOX'})
        ctx = make_ctx(
            {
                'deliveries': {'d1': (MagicMock(), target, [], None)},
                'target_rules': {k: parse_rules(v, 'test') for k, v in target_rules.items()},
                'delivery_rules': {k: parse_rules(v, 'test') for k, v in delivery_rules.items()},
            }
        )

        with pytest.raises(ConfigurationError, match=f"{named}: Label 'Typo' not found"):
            check_rule_labels(ctx, target)

    def test_rules_of_other_targets_are_not_checked(self) -> None:
        """Labels are per account, so one target must not answer for another's rules."""
        from korgalore.rules import parse_rules

        target = _picky_target('t1', {'INBOX'})
        other = _picky_target('t2', {'Elsewhere'})
        rules = parse_rules([{'labels': ['Elsewhere']}], 'test')
        ctx = make_ctx(
            {
                'deliveries': {'d2': (MagicMock(), other, [], None)},
                'target_rules': {'t2': rules},
                'delivery_rules': {'d2': rules},
            }
        )

        check_rule_labels(ctx, target)

        target.translate_labels.assert_not_called()

    def test_pull_fails_target_before_delivering(self, pull_env: MagicMock) -> None:
        """The pull stops the target up front, and other targets still get their mail."""
        from korgalore.rules import parse_rules

        feed1 = _make_feed('feed1')
        feed2 = _make_feed('feed2')
        good = _picky_target('good', set())
        bad = _picky_target('bad', {'INBOX'})
        ctx = make_ctx(
            {
                'config': {'deliveries': {'d1': {}, 'd2': {}}},
                'feeds': {'feed1': feed1, 'feed2': feed2},
                'deliveries': {'d1': (feed1, good, [], None), 'd2': (feed2, bad, [], None)},
                'targets': {'good': good, 'bad': bad},
                'target_rules': {'bad': parse_rules([{'labels': ['Typo']}], 'test')},
                'bozofilter': set(),
                'hide_bar': True,
            }
        )

        changes, _ = perform_pull(ctx, no_update=False, force=False, delivery_name=None)

        assert changes == {'d1': 1}
        assert isinstance(ctx.obj['failed_targets']['bad'], ConfigurationError)
        assert [call.args[0] for call in pull_env.call_args_list] == ['d1']
