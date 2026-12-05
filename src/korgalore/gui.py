"""GNOME Taskbar Application for Korgalore."""

import contextlib
import logging
import math
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import click

import liblore
from korgalore import AuthenticationError, __version__
from korgalore.bozofilter import ensure_bozofilter_exists, load_bozofilter
from korgalore.cli import (
    get_target,
    get_xdg_config_dir,
    load_config,
    perform_pull,
    perform_yank,
    raise_first_target_failure,
    refresh_subfolder_templates,
    validate_config_file,
)

# Optional GTK/AppIndicator3 support, resolved at import time by gtk_compat,
# which also handles the AyatanaAppIndicator3 naming used on some systems.
# All four namespaces are None unless HAS_GTK is True.
from korgalore.gtk_compat import HAS_GTK, AppIndicator3, Gio, GLib, Gtk

logger = logging.getLogger('korgalore.gui')


def target_can_reauthenticate(target: Any) -> bool:
    """Return True if target supports interactive browser re-authentication.

    Args:
        target: Target service instance or None.

    Returns:
        True when the target advertises interactive re-authentication support.
    """
    return bool(getattr(target, 'can_reauthenticate', False))


class KorgaloreApp:
    """Korgalore Taskbar Application."""

    def __init__(self, ctx: click.Context):
        self.ctx = ctx
        self.ind = AppIndicator3.Indicator.new(
            'korgalore-indicator', 'mail-read-symbolic', AppIndicator3.IndicatorCategory.APPLICATION_STATUS
        )
        self.ind.set_title('Korgalore')
        self.ind.set_status(AppIndicator3.IndicatorStatus.ACTIVE)

        # Config path and mtime tracking for change detection
        self.cfgpath: Path = ctx.obj.get('cfgpath', get_xdg_config_dir() / 'korgalore.toml')
        self._config_mtime = self._get_config_mtime()

        # Load config
        config = ctx.obj.get('config', {})
        gui_config = config.get('gui', {})
        self.sync_interval = gui_config.get('sync_interval', 300)
        logger.info('Auto-sync interval set to %d seconds', self.sync_interval)

        # State
        self.is_syncing = False
        self.last_sync_time = 0.0
        self.next_sync_time = 0.0
        self.auth_needed_target: str | None = None  # Target ID needing re-auth

        # Network monitoring
        self.network_monitor = Gio.NetworkMonitor.get_default()
        self.network_available = self.network_monitor.get_network_available()
        self.network_monitor.connect('network-changed', self._on_network_changed)
        logger.info('Network available: %s', self.network_available)

        self.ind.set_menu(self.build_menu())

        self.sync_thread: threading.Thread | None = None
        self.stop_event = threading.Event()

    def _get_config_mtime(self) -> float:
        """Return the newest mtime of config files."""
        mtime = 0.0
        with contextlib.suppress(OSError):
            mtime = self.cfgpath.stat().st_mtime
        conf_d = self.cfgpath.parent / 'conf.d'
        try:
            # Check conf.d directory itself (detects added/removed files)
            mtime = max(mtime, conf_d.stat().st_mtime)
            for f in conf_d.glob('*.toml'):
                mtime = max(mtime, f.stat().st_mtime)
        except OSError:
            pass
        return mtime

    def _check_reload_config(self) -> None:
        """Reload configuration if files have changed on disk."""
        current_mtime = self._get_config_mtime()
        if current_mtime <= self._config_mtime:
            return
        logger.info('Configuration files changed on disk, reloading...')
        is_valid, error_msg = validate_config_file(self.cfgpath)
        if is_valid:
            self.ctx.obj['config'] = load_config(self.cfgpath)
            self.ctx.obj['targets'] = {}
            self.ctx.obj['feeds'] = {}
            self.ctx.obj['deliveries'] = {}
            gui_config = self.ctx.obj['config'].get('gui', {})
            self.sync_interval = gui_config.get('sync_interval', 300)
            self._config_mtime = current_mtime
            logger.info('Configuration reloaded successfully.')
        else:
            logger.error('Changed config has errors, keeping previous: %s', error_msg)
            # Update mtime so we don't retry every sync cycle
            self._config_mtime = current_mtime

    def build_menu(self) -> Any:
        menu = Gtk.Menu()

        # Header
        item_header = Gtk.MenuItem(label='Korgalore')
        item_header.set_sensitive(False)
        menu.append(item_header)

        menu.append(Gtk.SeparatorMenuItem())

        # Sync Now
        self.item_sync = Gtk.MenuItem(label='Sync Now')
        self.item_sync.connect('activate', self.on_sync_now)
        menu.append(self.item_sync)

        # Yank
        item_yank = Gtk.MenuItem(label='Yank...')
        item_yank.connect('activate', self.on_yank)
        menu.append(item_yank)

        # Authenticate (hidden by default, shown when auth is needed)
        self.item_auth = Gtk.MenuItem(label='Authenticate...')
        self.item_auth.connect('activate', self.on_authenticate)
        self.item_auth.set_no_show_all(True)  # Don't show in show_all()
        menu.append(self.item_auth)

        # Separator
        menu.append(Gtk.SeparatorMenuItem())

        # Status Label (Disabled item acting as status)
        self.item_status = Gtk.MenuItem(label='Idle')
        self.item_status.set_sensitive(False)
        menu.append(self.item_status)

        # Next Sync Info
        self.item_next_sync = Gtk.MenuItem(label='Next sync: --:--')
        self.item_next_sync.set_sensitive(False)
        menu.append(self.item_next_sync)

        # Separator
        menu.append(Gtk.SeparatorMenuItem())

        # Edit Config
        item_edit_config = Gtk.MenuItem(label='Edit Config...')
        item_edit_config.connect('activate', self.on_edit_config)
        menu.append(item_edit_config)

        # Edit Bozofilter
        item_edit_bozofilter = Gtk.MenuItem(label='Edit Bozofilter...')
        item_edit_bozofilter.connect('activate', self.on_edit_bozofilter)
        menu.append(item_edit_bozofilter)

        # Separator
        menu.append(Gtk.SeparatorMenuItem())

        # About
        item_about = Gtk.MenuItem(label='About')
        item_about.connect('activate', self.on_about)
        menu.append(item_about)

        # Quit
        item_quit = Gtk.MenuItem(label='Quit')
        item_quit.connect('activate', self.quit)
        menu.append(item_quit)

        menu.show_all()
        return menu

    def run(self) -> None:
        """Start the application."""
        # Start background sync thread
        self.sync_thread = threading.Thread(target=self.background_worker, daemon=True)
        self.sync_thread.start()

        # Start timer update loop (every 1 second)
        GLib.timeout_add_seconds(1, self.update_timers)

        # Handle Ctrl+C
        signal.signal(signal.SIGINT, lambda *args: self.quit())

        # Start GTK loop
        Gtk.main()

    def quit(self, source: Any = None) -> None:
        logger.info('Quitting Korgalore GUI...')
        self.stop_event.set()
        self._shutdown_lore_nodes()
        Gtk.main_quit()

    def _shutdown_lore_nodes(self) -> None:
        """Terminally shut down all LoreNodes so worker threads stop.

        The sync worker and the yank/auth helpers are daemon threads that
        only check ``stop_event`` between operations, so a thread blocked
        in a socket read would otherwise linger until the read timeout
        expires. ``shutdown()`` closes the node-owned session to interrupt
        the read immediately and makes every operation started afterwards
        raise, which also covers a worker that races past ``stop_event``.
        """
        for node in self.ctx.obj.get('lore_nodes', {}).values():
            try:
                node.shutdown()
            except Exception as e:
                # Never let teardown block the exit path.
                logger.debug('Error shutting down LoreNode: %s', str(e))

    def _cancel_lore_nodes(self) -> None:
        """Cancel in-flight LoreNode requests, leaving the nodes usable.

        Unlike ``shutdown()``, ``cancel_active()`` only affects operations
        already in progress: it closes each node-owned session so a thread
        blocked in a socket read raises at once, but operations started
        afterwards proceed normally and open a fresh session. That is what
        we want when the network drops, since the node has to keep working
        once it comes back.
        """
        for node in self.ctx.obj.get('lore_nodes', {}).values():
            try:
                node.cancel_active()
            except Exception as e:
                # A node we cannot cancel is no reason to skip the rest.
                logger.debug('Error cancelling LoreNode requests: %s', str(e))

    def update_status(self, text: str, icon_name: str | None = None) -> None:
        """Update UI status (thread-safe)."""

        def _update() -> bool:
            self.item_status.set_label(text)
            if icon_name:
                self.ind.set_icon(icon_name)
            return False

        GLib.idle_add(_update)

    def _on_network_changed(self, monitor: Any, network_available: bool) -> None:
        """Handle network availability changes."""
        was_available = self.network_available
        self.network_available = network_available
        logger.info('Network availability changed: %s -> %s', was_available, network_available)

        if network_available and not was_available:
            # Network just came back up - schedule sync after short delay
            # to allow network stack to fully stabilize
            logger.info('Network restored, scheduling sync in 10 seconds')
            self.next_sync_time = time.time() + 10
            self.update_status('Network restored, syncing soon...', 'network-idle-symbolic')
        elif not network_available:
            # Network went down. run_sync() only checks availability before
            # it starts, so a sync already in flight would keep retrying
            # every configured origin against a network that is gone,
            # waiting out the read timeout each time. Cancel it instead.
            if self.is_syncing:
                logger.info('Network lost during sync, cancelling in-flight requests')
                self._cancel_lore_nodes()
            self.update_status('Network unavailable', 'network-offline-symbolic')

    def update_timers(self) -> bool:
        """Update last/next sync timers in menu."""
        now = time.time()

        # Next Sync
        if not self.network_available:
            self.item_next_sync.set_label('Next sync: Waiting for network')
        elif self.is_syncing:
            self.item_next_sync.set_label('Next sync: In progress...')
        elif self.next_sync_time > now:
            diff = int(self.next_sync_time - now)
            if diff > 60:
                mins = round(diff / 60)
                text = f'Next sync: ~{mins} min'
            elif diff >= 10:
                secs = math.ceil(diff / 10) * 10
                text = f'Next sync: ~{secs} sec'
            else:
                text = f'Next sync: in {diff}s'
            self.item_next_sync.set_label(text)
        else:
            # Should be syncing soon or now
            self.item_next_sync.set_label('Next sync: Soon...')

        return True  # Keep calling this

    def on_sync_now(self, source: Any) -> None:
        if self.is_syncing:
            return
        # Run sync in a separate thread to not block UI
        threading.Thread(target=self.run_sync, daemon=True).start()

    def on_yank(self, source: Any) -> None:
        """Show the yank dialog."""
        # Must run dialog on main thread
        GLib.idle_add(self._show_yank_dialog)

    def _show_yank_dialog(self) -> bool:
        """Display the yank dialog (called from GLib.idle_add)."""
        config = self.ctx.obj.get('config', {})
        targets = config.get('targets', {})
        target_names = list(targets.keys())

        if not target_names:
            dialog = Gtk.MessageDialog(
                transient_for=None,
                flags=0,
                message_type=Gtk.MessageType.ERROR,
                buttons=Gtk.ButtonsType.OK,
                text='No targets configured',
            )
            dialog.format_secondary_text('Please configure at least one target in your configuration file.')
            dialog.run()
            dialog.destroy()
            return False

        # Create dialog
        dialog = Gtk.Dialog(title='Yank Message', transient_for=None, flags=0)
        dialog.add_buttons(Gtk.STOCK_CANCEL, Gtk.ResponseType.CANCEL, Gtk.STOCK_OK, Gtk.ResponseType.OK)
        dialog.set_default_size(450, -1)

        content_area = dialog.get_content_area()
        content_area.set_spacing(10)
        content_area.set_margin_start(15)
        content_area.set_margin_end(15)
        content_area.set_margin_top(15)
        content_area.set_margin_bottom(15)

        # Message-ID or URL entry
        label_msgid = Gtk.Label(label='Message-ID or lore.kernel.org URL:')
        label_msgid.set_halign(Gtk.Align.START)
        content_area.pack_start(label_msgid, False, False, 0)

        entry_msgid = Gtk.Entry()
        entry_msgid.set_placeholder_text('e.g., <msgid@example.com> or https://lore.kernel.org/...')
        content_area.pack_start(entry_msgid, False, False, 0)

        # Target dropdown (only show if multiple targets)
        combo_target: Any = None
        if len(target_names) > 1:
            label_target = Gtk.Label(label='Target:')
            label_target.set_halign(Gtk.Align.START)
            content_area.pack_start(label_target, False, False, 5)

            combo_target = Gtk.ComboBoxText()
            for name in target_names:
                combo_target.append_text(name)
            combo_target.set_active(0)
            content_area.pack_start(combo_target, False, False, 0)

        # Thread checkbox
        check_thread = Gtk.CheckButton(label='Yank entire thread')
        content_area.pack_start(check_thread, False, False, 10)

        dialog.show_all()
        response = dialog.run()

        if response == Gtk.ResponseType.OK:
            msgid_or_url = entry_msgid.get_text().strip()
            if combo_target is not None:
                target_name = combo_target.get_active_text()
            else:
                target_name = target_names[0]
            fetch_thread = check_thread.get_active()

            dialog.destroy()

            if msgid_or_url and target_name:
                # Run yank in background thread
                threading.Thread(
                    target=self._run_yank, args=(target_name, msgid_or_url, fetch_thread), daemon=True
                ).start()
        else:
            dialog.destroy()

        return False

    def _run_yank(self, target_name: str, msgid_or_url: str, fetch_thread: bool) -> None:
        """Execute the yank operation in background."""
        self.update_status('Yanking...', 'system-run-symbolic')

        try:
            uploaded, failed = perform_yank(self.ctx, target_name, msgid_or_url, thread=fetch_thread)

            if failed > 0:
                self.update_status(f'Yanked {uploaded}, {failed} failed', 'dialog-warning-symbolic')
                logger.warning('Yank completed: %d uploaded, %d failed', uploaded, failed)
            else:
                self.update_status(f'Yanked {uploaded} message(s)', 'mail-unread-symbolic')
                logger.info('Yank completed: %d message(s) uploaded', uploaded)

        except liblore.RemoteError as e:
            logger.error('Yank failed: %s', str(e))
            self.update_status(f'Yank failed: {e}', 'dialog-error-symbolic')
        except Exception as e:
            logger.error('Yank failed: %s', str(e))
            logger.debug('Traceback:', exc_info=True)
            self.update_status(f'Yank failed: {e}', 'dialog-error-symbolic')

    def on_edit_config(self, source: Any) -> None:
        """Open the configuration file in the user's preferred editor."""
        # Run in background thread to not block UI while waiting for editor
        threading.Thread(target=self._run_edit_config, daemon=True).start()

    def _run_edit_config(self) -> None:
        """Execute config editing and validate after editor closes."""
        cfgpath = get_xdg_config_dir() / 'korgalore.toml'
        logger.info('Opening configuration file: %s', cfgpath)
        try:
            proc = subprocess.Popen(['xdg-open', str(cfgpath)])
            proc.wait()

            # Validate after editor closes
            is_valid, error_msg = validate_config_file(cfgpath)
            if is_valid:
                logger.info('Configuration file is valid, reloading...')
                # Reload config and clear cached instances
                self.ctx.obj['config'] = load_config(cfgpath)
                self.ctx.obj['targets'] = {}
                self.ctx.obj['feeds'] = {}
                self.ctx.obj['deliveries'] = {}
                # Update sync interval if changed
                gui_config = self.ctx.obj['config'].get('gui', {})
                self.sync_interval = gui_config.get('sync_interval', 300)
                # Update mtime to avoid redundant reload on next sync
                self._config_mtime = self._get_config_mtime()
                logger.info('Configuration reloaded successfully.')
            else:
                logger.error('Configuration file has errors: %s', error_msg)
                self.update_status(f'Config error: {error_msg}', 'dialog-warning-symbolic')
        except Exception as e:
            logger.error('Failed to open config file: %s', str(e))
            logger.debug('Traceback:', exc_info=True)

    def on_edit_bozofilter(self, source: Any) -> None:
        """Open the bozofilter file in the user's preferred editor."""
        threading.Thread(target=self._run_edit_bozofilter, daemon=True).start()

    def _run_edit_bozofilter(self) -> None:
        """Execute bozofilter editing and reload after editor closes."""
        config_dir = get_xdg_config_dir()
        bozofilter_path = ensure_bozofilter_exists(config_dir)

        logger.info('Opening bozofilter file: %s', bozofilter_path)
        try:
            proc = subprocess.Popen(['xdg-open', str(bozofilter_path)])
            proc.wait()
            # Reload bozofilter after editor closes
            self.ctx.obj['bozofilter'] = load_bozofilter(config_dir)
            logger.info('Bozofilter reloaded successfully.')
        except Exception as e:
            logger.error('Failed to edit bozofilter: %s', str(e))
            logger.debug('Traceback:', exc_info=True)

    def on_about(self, source: Any) -> None:
        """Show the About dialog."""
        GLib.idle_add(self._show_about_dialog)

    def _show_about_dialog(self) -> bool:
        """Display the About dialog (called from GLib.idle_add)."""
        dialog = Gtk.AboutDialog()
        dialog.set_program_name('Korgalore')
        dialog.set_version(__version__)
        dialog.set_logo_icon_name('mail-read')
        dialog.set_comments('Deliver public-inbox mail to your preferred email client')
        dialog.set_website('https://korgalore.docs.kernel.org')
        dialog.set_website_label('korgalore.docs.kernel.org')
        dialog.set_license_type(Gtk.License.GPL_2_0)
        dialog.run()
        dialog.destroy()
        return False

    def background_worker(self) -> None:
        """Periodically run sync."""
        logger.info('Background worker started')
        # Initial sync after a short delay
        time.sleep(2)
        if not self.stop_event.is_set():
            self.run_sync()

        while not self.stop_event.is_set():
            # Sleep in 1-second chunks, checking if it's time to sync
            # This handles both the regular interval and manual sync resets
            time.sleep(1)
            if self.stop_event.is_set():
                return
            if time.time() >= self.next_sync_time and not self.is_syncing:
                self.run_sync()

    def run_sync(self) -> None:
        """Execute the pull logic."""
        if self.is_syncing:
            return

        # Check network availability before attempting sync
        if not self.network_available:
            logger.info('Skipping sync: network unavailable')
            self.update_status('Network unavailable', 'network-offline-symbolic')
            # Schedule next check at normal interval; network-changed callback
            # will trigger sooner if network comes back
            self.next_sync_time = time.time() + self.sync_interval
            return

        # Check for config changes before syncing
        self._check_reload_config()

        self.is_syncing = True
        GLib.idle_add(lambda: self.item_sync.set_sensitive(False))
        self.update_status('Syncing...', 'system-run-symbolic')
        # Ensure next sync shows as processing
        self.next_sync_time = 0

        try:
            logger.info('Starting sync...')

            # Refresh strftime templates for date-based subfolders
            refresh_subfolder_templates(self.ctx)

            # Run the pull command logic
            # We wrap this to catch any exceptions and update UI
            _, unique_msgids = perform_pull(
                self.ctx,
                no_update=False,
                force=False,
                delivery_name=None,
                status_callback=lambda s: self.update_status(s, 'system-run-symbolic'),
            )
            # An auth failure is handled below, so the user gets the auth button
            raise_first_target_failure(self.ctx.obj.get('failed_targets', {}))

            self.last_sync_time = time.time()

            count = len(unique_msgids)

            if count > 0:
                logger.info('Sync complete: %d new messages', count)
                self.update_status(f'Idle ({count} new)', 'mail-unread-symbolic')
            else:
                logger.info('Sync complete: no new messages')
                self.update_status('Idle', 'mail-read-symbolic')

        except AuthenticationError as e:
            logger.error('Authentication required for %s: %s', e.target_id, str(e))
            target = self.ctx.obj.get('targets', {}).get(e.target_id)
            if target is None and e.target_id:
                try:
                    target = get_target(self.ctx, e.target_id)
                except Exception:
                    target = None
            if target_can_reauthenticate(target):
                self.auth_needed_target = e.target_id
                self.update_status(f'Auth required: {e.target_id}', 'dialog-password-symbolic')
                GLib.idle_add(self._show_auth_button)
            else:
                self.auth_needed_target = None
                self.update_status(f'Auth failed: {e.target_id}', 'dialog-error-symbolic')
        except liblore.OperationCancelledError:
            # Raised when the nodes are cancelled mid-sync, either by quit()
            # shutting them down or by the network dropping. Neither is an
            # error state: the UI is going away, or it is already showing
            # the offline status and waiting for the network to return.
            logger.info('Sync cancelled')
        except Exception as e:
            logger.error('Sync failed: %s', str(e))
            logger.debug('Traceback:', exc_info=True)
            self.update_status(f'Error: {e}', 'dialog-error-symbolic')
        finally:
            self.is_syncing = False
            # Reset countdown timer after sync completes, unless something
            # scheduled a sooner sync while we were finishing. A network
            # flap does exactly that: the down callback cancels this sync,
            # and the up callback asks for a sync in 10 seconds, which we
            # must not push back to the full interval. run_sync() zeroes
            # next_sync_time on entry, so anything positive was set by a
            # callback rather than left over from before.
            resume_at = time.time() + self.sync_interval
            if not 0 < self.next_sync_time < resume_at:
                self.next_sync_time = resume_at
            GLib.idle_add(lambda: self.item_sync.set_sensitive(True))

    def _show_auth_button(self) -> bool:
        """Show the authenticate button (called from GLib.idle_add)."""
        self.item_auth.show()
        return False

    def _hide_auth_button(self) -> bool:
        """Hide the authenticate button (called from GLib.idle_add)."""
        self.item_auth.hide()
        return False

    def on_authenticate(self, source: Any) -> None:
        """Handle authenticate menu item click."""
        if not self.auth_needed_target:
            return
        # Run authentication in a separate thread to not block UI
        threading.Thread(target=self._run_authenticate, daemon=True).start()

    def _run_authenticate(self) -> None:
        """Execute the re-authentication flow."""
        target_id = self.auth_needed_target
        if not target_id:
            return

        self.update_status(f'Authenticating {target_id}...', 'system-run-symbolic')
        GLib.idle_add(lambda: self.item_auth.set_sensitive(False))

        try:
            # Find the target in our context, or instantiate it
            targets = self.ctx.obj.get('targets', {})
            target = targets.get(target_id)
            if target is None:
                try:
                    target = get_target(self.ctx, target_id)
                except Exception as e:
                    logger.error('Failed to get target %s: %s', target_id, e)
                    self.update_status('Error: Target not found', 'dialog-error-symbolic')
                    return

            # Run the Gmail/IMAP OAuth2 re-authentication flow (this opens a browser)
            if target_can_reauthenticate(target):
                target.reauthenticate()
            else:
                logger.error('Target %s does not support re-authentication', target_id)
                self.update_status('Error: Auth not supported', 'dialog-error-symbolic')
                return

            # Success - clear the auth needed state
            self.auth_needed_target = None
            GLib.idle_add(self._hide_auth_button)
            logger.info('Re-authentication successful for %s', target_id)

            # Automatically start sync after successful authentication
            GLib.idle_add(lambda: self.item_auth.set_sensitive(True))
            self.run_sync()
            return

        except Exception as e:
            logger.error('Re-authentication failed: %s', str(e))
            logger.debug('Traceback:', exc_info=True)
            self.update_status(f'Auth failed: {target_id}', 'dialog-error-symbolic')
        finally:
            GLib.idle_add(lambda: self.item_auth.set_sensitive(True))


def start_gui(ctx: click.Context) -> None:
    """Entry point for the GUI."""
    if not HAS_GTK:
        if 'pipx/venvs' in sys.prefix:
            raise RuntimeError(
                'GUI dependencies not available.\n'
                'Install the "gui" extra: pipx install "korgalore[gui]"\n'
                'You may also need system packages: '
                'libgirepository1.0-dev, libcairo2-dev, gir1.2-appindicator3-0.1'
            )
        raise RuntimeError(
            'GUI dependencies not available.\n'
            'Install the "gui" extra: pip install "korgalore[gui]"\n'
            'You may also need system packages: '
            'libgirepository1.0-dev, libcairo2-dev, gir1.2-appindicator3-0.1'
        )

    root_logger = logging.getLogger('korgalore')
    debug_mode = root_logger.isEnabledFor(logging.DEBUG)

    if not debug_mode:
        # Redirect stdout/stderr to /dev/null to prevent EIO errors when the
        # terminal is closed, since the GUI is designed to run detached.
        devnull = os.open(os.devnull, os.O_WRONLY)
        os.dup2(devnull, sys.stdout.fileno())
        os.dup2(devnull, sys.stderr.fileno())
        os.close(devnull)

    # Configure logging to systemd journal.
    root_logger.handlers.clear()
    if not debug_mode:
        root_logger.setLevel(logging.CRITICAL)

    try:
        from systemd.journal import JournalHandler  # type: ignore

        handler = JournalHandler(SYSLOG_IDENTIFIER='korgalore')
        handler.setLevel(logging.DEBUG if debug_mode else logging.CRITICAL)
        root_logger.addHandler(handler)
    except ImportError:
        if debug_mode:
            # Keep stderr logging when running with -v DEBUG
            handler = logging.StreamHandler()
            handler.setLevel(logging.DEBUG)
        else:
            handler = logging.NullHandler()
        root_logger.addHandler(handler)

    app = KorgaloreApp(ctx)
    app.run()
