"""Google OAuth2 and command credential providers for korgalore."""

import logging
import os
import subprocess
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from google.auth.credentials import Credentials as BaseCredentials
from google.auth.exceptions import RefreshError
from google.auth.external_account_authorized_user import Credentials as ExternalAccountCredentials
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow  # type: ignore[import-untyped]

from korgalore import (
    AuthenticationError,
    ConfigurationError,
    InsufficientScopesError,
    RemoteError,
    atomic_write,
    split_command,
)

logger = logging.getLogger('korgalore')


def effective_creds_scopes(creds: Any) -> Any:
    """Return concrete granted scopes, falling back to configured scopes.

    Args:
        creds: Google credentials instance loaded from disk or OAuth flow.

    Returns:
        Granted scope collection if present as a concrete sequence or set,
        otherwise the credential's configured ``scopes`` attribute or ``None``.
    """
    # Prefer granted_scopes only when it is a concrete collection so tokens
    # without explicit granted_scopes still fall back to .scopes.
    granted = getattr(creds, 'granted_scopes', None)
    if isinstance(granted, (list, tuple, set, frozenset)):
        return granted
    return getattr(creds, 'scopes', None)


def default_scope_checker(granted_scopes: Any, required_scopes: Sequence[str]) -> bool:
    """Check whether concrete granted scopes cover every required scope."""
    if not isinstance(granted_scopes, (list, tuple, set, frozenset)):
        return True
    granted = {s.rstrip('/') for s in granted_scopes if isinstance(s, str) and s}
    return all(req.rstrip('/') in granted for req in required_scopes)


# InstalledAppFlow.run_local_server() returns either flavour depending on what
# the client_secrets file describes. Both expose the valid/expired/refresh_token
# attributes and the to_json() and refresh() methods used below, so the code
# does not care which one it gets -- but the declared type has to allow both.
OAuthCredentials = Credentials | ExternalAccountCredentials


class OAuthFileCredentials(BaseCredentials):
    """Credentials backed by Google OAuth client secrets and a token file."""

    def __init__(
        self,
        identifier: str,
        credentials_file: str,
        token_file: str | Path,
        scopes: Sequence[str],
        interactive: bool = True,
        target_type: str = 'gmail',
        scope_checker: Callable[[Any, Sequence[str]], bool] | None = None,
    ) -> None:
        """Initialize file-backed OAuth credentials for a Google target.

        Stores configuration and paths only; token loading and network
        refresh are deferred until ``refresh()`` is called during
        ``connect()`` so idle pulls perform no credential I/O.

        Args:
            identifier: Unique identifier for this target.
            credentials_file: Path to the Google OAuth credentials JSON file.
            token_file: Path to store/load the OAuth token.
            scopes: OAuth scopes to request when running interactive auth.
            interactive: If True, run OAuth flow interactively when needed.
                         If False, raise ``AuthenticationError`` on
                         ``refresh()`` instead (for GUI/unattended mode).
            target_type: Target type string reported in AuthenticationError.
            scope_checker: Optional callable validating granted scopes against
                           required scopes.

        Raises:
            ConfigurationError: If credentials file path is empty.
        """
        self._creds: OAuthCredentials | None = None
        super().__init__()  # type: ignore[no-untyped-call]
        self.identifier = identifier
        self._interactive = interactive
        self._scopes = list(scopes)
        self._target_type = target_type
        self._scope_checker = scope_checker or default_scope_checker

        if not credentials_file:
            raise ConfigurationError(f"No credentials file specified for target '{identifier}'.")
        # Store expanded paths for potential re-authentication
        self._credentials_file = Path(os.path.expandvars(credentials_file)).expanduser()
        self._token_file = Path(os.path.expandvars(os.fspath(token_file))).expanduser()

    def _load_token_file(self) -> bool:
        """Load stored OAuth credentials from disk if not already loaded.

        Returns:
            True if credentials were loaded from disk during this call.
        """
        if self._creds is not None or not self._token_file.exists():
            return False
        # The file token.json stores the user's access and refresh tokens
        try:
            self._creds = Credentials.from_authorized_user_file(str(self._token_file))  # type: ignore[no-untyped-call]
            return True
        except Exception as e:
            logger.warning(
                "Failed to load token file '%s' for target '%s': %s",
                self._token_file,
                self.identifier,
                e,
            )
            self._creds = None
            return False

    @property
    def token(self) -> str | None:
        """Current OAuth2 access token, or None if not loaded."""
        if self._creds and self._creds.token is not None:
            return str(self._creds.token)
        return None

    @token.setter
    def token(self, value: str | None) -> None:
        if self._creds:
            self._creds.token = value

    @property
    def expiry(self) -> Any:
        """Expiration timestamp of the current access token, or None."""
        return self._creds.expiry if self._creds else None

    @expiry.setter
    def expiry(self, value: Any) -> None:
        if self._creds:
            self._creds.expiry = value

    def _has_required_scopes(self, creds: Any) -> bool:
        """Return True if credentials satisfy all required scopes."""
        return self._scope_checker(effective_creds_scopes(creds), self._scopes)

    @property
    def valid(self) -> bool:
        """Whether loaded OAuth2 credentials are valid and satisfy required scopes."""
        if self._creds and not self._has_required_scopes(self._creds):
            return False
        return bool(self._creds and self._creds.valid)

    @property
    def interactive(self) -> bool:
        """Whether this credential provider may prompt interactively."""
        return self._interactive

    def _missing_scopes_error(self) -> InsufficientScopesError:
        """Build an InsufficientScopesError with remediation instructions."""
        return InsufficientScopesError(
            f"OAuth token for '{self.identifier}' lacks required scopes. Run 'kgl auth {self.identifier}'.",
            target_id=self.identifier,
            target_type=self._target_type,
        )

    def _save_token(self) -> None:
        """Persist current OAuth credentials to the configured token file."""
        if self._creds is None:
            return
        self._token_file.parent.mkdir(parents=True, exist_ok=True)
        atomic_write(self._token_file, self._creds.to_json())  # type: ignore[no-untyped-call]

    def _quarantine_token(self) -> None:
        """Rename a revoked or invalid token file aside to ``.invalid``."""
        if self._token_file.exists():
            invalid_token_file = self._token_file.with_name(f'{self._token_file.name}.invalid')
            invalid_token_file.unlink(missing_ok=True)
            self._token_file.rename(invalid_token_file)

    def refresh(self, request: Any = None) -> None:
        """Load stored credentials or refresh the access token.

        On first call with an unloaded but still valid stored token, avoids
        an unnecessary network refresh. Subsequent calls (such as when
        ``google-auth`` retries after a mid-session HTTP 401) always refresh.

        Args:
            request: Optional Google auth transport request object.

        Raises:
            ConfigurationError: If client secrets file is missing when
                                authentication is needed.
            AuthenticationError: If refresh fails or authentication is needed
                                 in non-interactive mode.
            InsufficientScopesError: If the loaded or refreshed token lacks
                                     required OAuth scopes.
        """
        just_loaded = self._load_token_file()
        if self._creds and not self._has_required_scopes(self._creds):
            if not self._interactive:
                raise self._missing_scopes_error()
            logger.info("OAuth token for '%s' lacks required scopes; re-authenticating...", self.identifier)
        else:
            if just_loaded and self._creds and self._creds.valid:
                return

            req = request or Request()
            # If there are no (valid) credentials available, refresh or let the user log in
            if self._creds and self._creds.refresh_token:
                try:
                    self._creds.refresh(req)  # type: ignore[no-untyped-call]
                    if not self._has_required_scopes(self._creds):
                        if not self._interactive:
                            raise self._missing_scopes_error()
                        logger.info(
                            "OAuth token for '%s' lacks required scopes; re-authenticating...",
                            self.identifier,
                        )
                    else:
                        self._save_token()
                        return
                except RefreshError as e:
                    logger.warning('OAuth token for target %s has expired or been revoked.', self.identifier)
                    self._quarantine_token()
                    self._creds = None
                    if not self._interactive:
                        # In non-interactive mode (GUI), fail fast so the UI can prompt re-auth
                        raise AuthenticationError(
                            f"OAuth token for '{self.identifier}' is invalid. Please re-authenticate.",
                            target_id=self.identifier,
                            target_type=self._target_type,
                        ) from e

        if not self._credentials_file.exists():
            raise ConfigurationError(
                f"Credentials file not found for target '{self.identifier}': {self._credentials_file}"
            )
        if not self._interactive:
            # Never block unattended timers/GUI threads on a local browser server
            raise AuthenticationError(
                f"Target '{self.identifier}' requires authentication.",
                target_id=self.identifier,
                target_type=self._target_type,
            )
        self.reauthenticate()

    def reauthenticate(self) -> None:
        """Perform OAuth re-authentication flow.

        Opens a browser window for the user to log in and authorize the app.
        Updates credentials upon successful authentication.

        Raises:
            ConfigurationError: If credentials file is not found.
            AuthenticationError: If the local OAuth authorization flow fails.
            InsufficientScopesError: If the user completes OAuth consent without
                                     granting all required scopes.
        """
        if not self._credentials_file.exists():
            raise ConfigurationError(
                f"Credentials file not found for target '{self.identifier}': {self._credentials_file}"
            )
        logger.critical('Log in to account for %s', self.identifier)
        try:
            flow = InstalledAppFlow.from_client_secrets_file(str(self._credentials_file), self._scopes)
            new_creds = flow.run_local_server(port=0)
        except Exception as e:
            raise AuthenticationError(
                f"OAuth flow failed for target '{self.identifier}': {e}",
                target_id=self.identifier,
                target_type=self._target_type,
            ) from e
        # Validate scopes on the fresh credentials before updating self._creds or
        # saving token.json so partial consent never overwrites a working token.
        if not self._has_required_scopes(new_creds):
            raise self._missing_scopes_error()
        self._creds = new_creds
        self._save_token()


def parse_token_command(command: Any, context: str) -> list[str]:
    """Validate and parse a ``token_command`` value into an argument vector.

    Args:
        command: Raw configuration value expected to be a non-empty command string.
        context: Human-readable caller label for error messages.

    Returns:
        Argument vector with tilde and environment variables expanded.

    Raises:
        ConfigurationError: If ``command`` is not a string, has invalid shell
                            quoting, or splits into an empty argument list.
    """
    if not isinstance(command, str):
        raise ConfigurationError(f"{context}: 'token_command' must be a string.")
    try:
        args = split_command(command)
    except ValueError as e:
        raise ConfigurationError(f"Invalid 'token_command' syntax for {context}: {e}") from e
    if not args:
        raise ConfigurationError(f"{context}: 'token_command' cannot be empty.")
    return args


def run_token_command(command: Sequence[str], context: str, timeout: int = 30) -> str:
    """Execute an external token helper and return its bearer token output.

    Runs ``command`` directly without a shell and verifies that standard output
    contains a single non-empty, whitespace-free token.

    Args:
        command: Argument vector passed directly to ``subprocess.run``.
        context: Human-readable caller label for debug logs and errors.
        timeout: Maximum execution time in seconds before failing.

    Returns:
        Stripped bearer token read from standard output.

    Raises:
        ConfigurationError: If the executable cannot be launched.
        RemoteError: If the command times out, exits non-zero, or returns an
                     empty or whitespace-containing token.
    """
    try:
        res = subprocess.run(
            command,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding='utf-8',
            errors='replace',
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as e:
        raise RemoteError(f'token_command timed out after {timeout}s for {context}') from e
    except OSError as e:
        raise ConfigurationError(f'Failed to execute token_command for {context}: {e}') from e

    err_msg = ''
    if res.stderr:
        logger.debug('token_command stderr for %s:\n%s', context, res.stderr)
        lines = [line.strip() for line in res.stderr.splitlines() if line.strip()]
        if lines:
            err_msg = f': {lines[-1]}'

    if res.returncode != 0:
        raise RemoteError(f'token_command for {context} failed with exit code {res.returncode}{err_msg}')

    token = res.stdout.strip()
    if not token or any(c.isspace() for c in token):
        raise RemoteError(f'token_command for {context} returned empty or invalid token{err_msg}')

    return token


class CommandCredentials(BaseCredentials):
    """Credentials obtained by executing an external token command."""

    def __init__(self, identifier: str, command: Sequence[str]) -> None:
        """Initialize command-backed bearer credentials.

        Args:
            identifier: Unique identifier for the target.
            command: Parsed command argument vector to run on refresh.
        """
        super().__init__()  # type: ignore[no-untyped-call]
        self.identifier = identifier
        self.command = list(command)

    def refresh(self, request: Any = None) -> None:
        """Run the configured token command and capture the bearer token.

        Args:
            request: Ignored; present to satisfy the ``google.auth`` interface.

        Raises:
            ConfigurationError: If the token command cannot be executed.
            RemoteError: If the token command fails, times out, or emits invalid
                         output.
        """
        # The helper does not say how long the token lives, so expiry stays
        # unset and the token counts as valid until the API rejects it. On
        # that 401 the API client calls refresh() and retries the request.
        self.token = run_token_command(self.command, f"target '{self.identifier}'")
