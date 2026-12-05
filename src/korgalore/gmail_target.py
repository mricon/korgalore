import base64
import logging
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, NoReturn

from google.auth.credentials import Credentials as BaseCredentials
from google.auth.transport.requests import Request
from googleapiclient.discovery import Resource, build  # type: ignore[import-untyped]
from googleapiclient.errors import HttpError  # type: ignore[import-untyped]

from korgalore import (
    AuthenticationError,
    ConfigurationError,
    InsufficientScopesError,
    RemoteError,
)
from korgalore.google_creds import CommandCredentials, OAuthFileCredentials, parse_token_command
from korgalore.message import DEFAULT_MESSAGE_DATE, RawMessage, check_message_date, is_plausible_date

logger = logging.getLogger('korgalore')

# If modifying these scopes, delete the file token.json.
# We need scopes for reading and inserting new emails, but not
# modifying existing ones.
SCOPES = [
    'https://www.googleapis.com/auth/gmail.labels',
    'https://www.googleapis.com/auth/gmail.insert',
]

# Required when initial_labels or delivery rules are configured so we can look
# up existing messages across the mailbox and add literal labels without
# re-inserting: a re-import would merge in the initial labels too (see
# docs/target-quirks.rst).
MODIFY_SCOPES = [
    'https://www.googleapis.com/auth/gmail.labels',
    'https://www.googleapis.com/auth/gmail.modify',
]


def has_gmail_scopes(granted_scopes: Any, required_scopes: Sequence[str]) -> bool:
    """Check if granted Gmail OAuth scopes satisfy the required scopes.

    Args:
        granted_scopes: Scope collection recorded on credentials, or a
            non-collection value when scope metadata is unavailable.
        required_scopes: Gmail OAuth scope URIs required by the target.

    Returns:
        True if all required scopes (or broader Gmail scope equivalents) are
        covered, or if scope metadata is unavailable.
    """
    # Treat missing or non-collection scope metadata (such as tokens without
    # explicit scope claims) as provisionally valid; API calls still enforce
    # permissions via HTTP 403.
    if not isinstance(granted_scopes, (list, tuple, set, frozenset)):
        return True
    granted = {s.rstrip('/') for s in granted_scopes if isinstance(s, str) and s}
    if 'https://mail.google.com' in granted:
        return True
    modify_scope = 'https://www.googleapis.com/auth/gmail.modify'
    insert_scope = 'https://www.googleapis.com/auth/gmail.insert'
    labels_scope = 'https://www.googleapis.com/auth/gmail.labels'
    readonly_scope = 'https://www.googleapis.com/auth/gmail.readonly'
    metadata_scope = 'https://www.googleapis.com/auth/gmail.metadata'
    for req in required_scopes:
        norm_req = req.rstrip('/')
        if norm_req in granted:
            continue
        # gmail.modify is a strict superset of gmail.insert, and modify/readonly/
        # metadata all cover label reads needed for gmail.labels translation.
        if norm_req == insert_scope and modify_scope in granted:
            continue
        if norm_req == labels_scope and granted & {modify_scope, readonly_scope, metadata_scope}:
            continue
        return False
    return True


class GmailTarget:
    """Target class for delivering email messages to Gmail via the API."""

    DEFAULT_LABELS: list[str] = ['INBOX', 'UNREAD']

    def __init__(
        self,
        identifier: str,
        creds: BaseCredentials,
        message_date: str = DEFAULT_MESSAGE_DATE,
        never_mark_spam: object = False,
        requires_modify: bool = False,
    ) -> None:
        """Initialize a GmailTarget instance.

        Args:
            identifier: Unique identifier for this Gmail target.
            creds: Google API credentials instance.
            message_date: 'date' or 'received' to date messages by their
                Date header, or 'import' to use the time of delivery.
                Gmail can't take the Received date, so 'received' gets
                Date as well.
            never_mark_spam: True to stop Gmail from filing imported messages
                under Spam. Typed as object because it comes straight from
                the config file and is checked here.
            requires_modify: Whether initial-arrival rules or ``initial_labels``
                require ``gmail.modify`` scope to search and relabel
                existing messages.

        Raises:
            ConfigurationError: If an option has the wrong value.
        """
        self.identifier = identifier
        self.creds = creds
        self.message_date = check_message_date(identifier, message_date)
        # A quoted 'false' in the TOML file would be truthy, so insist on a
        # real boolean instead of guessing what the user meant
        if not isinstance(never_mark_spam, bool):
            raise ConfigurationError(f"Gmail target '{identifier}': 'never_mark_spam' must be a boolean.")
        self.never_mark_spam = never_mark_spam
        self.requires_modify = requires_modify
        self.service: Resource | None = None
        self._label_map: dict[str, str] | None = None
        # Per-pull session cache: clean_msgid -> (remote_id, applied_ids, created_in_pull)
        self._imported_msgids: dict[str, tuple[str, set[str], bool]] = {}

    @property
    def can_reauthenticate(self) -> bool:
        """Return True if target credentials support interactive reauthentication."""
        return isinstance(self.creds, OAuthFileCredentials)

    def _handle_http_error(self, error: HttpError) -> NoReturn:
        """Translate a Gmail API HttpError into a korgalore domain exception.

        Args:
            error: Google API HTTP error raised during a Gmail request.

        Raises:
            AuthenticationError: On HTTP 401 when credentials support interactive
                                 re-authentication.
            InsufficientScopesError: On HTTP 403 caused by missing OAuth scopes.
            RemoteError: For all other Gmail API errors or non-reauthenticable 401s.
        """
        status = getattr(error.resp, 'status', None)
        content = error.content.decode('utf-8', errors='replace') if hasattr(error, 'content') else str(error)
        if status == 401:
            if self.can_reauthenticate:
                raise AuthenticationError(
                    f"Gmail authentication expired or invalid for target '{self.identifier}': {error}",
                    target_id=self.identifier,
                    target_type='gmail',
                ) from error
            raise RemoteError(f"Gmail authentication failed for target '{self.identifier}': {error}") from error
        if status == 403:
            if 'ACCESS_TOKEN_SCOPE_INSUFFICIENT' in content or 'insufficientPermissions' in content:
                hint = 'https://www.googleapis.com/auth/gmail.modify' if self.requires_modify else 'required'
                if self.can_reauthenticate:
                    action = f"Run 'kgl auth {self.identifier}' to re-authenticate."
                else:
                    action = (
                        f"Update 'token_command' for target '{self.identifier}' to issue a token with {hint} scope."
                    )
                raise InsufficientScopesError(
                    f"Gmail target '{self.identifier}' lacks {hint} OAuth scope. {action}",
                    target_id=self.identifier,
                    target_type='gmail',
                ) from error
            raise RemoteError(f'An error occurred: {error}') from error
        raise RemoteError(f'An error occurred: {error}') from error

    def connect(self) -> None:
        """Establish connection to the Gmail API service.

        Creates the Gmail API service object if not already connected.

        Raises:
            ConfigurationError: If credentials file is missing or token_command
                                cannot be executed.
            AuthenticationError: If OAuth token refresh or authentication fails.
            InsufficientScopesError: If the loaded or refreshed token lacks
                                     required OAuth scopes.
            RemoteError: If token_command fails, times out, or returns an
                         invalid token.
        """
        if self.service is not None:
            return

        if not self.creds.valid:
            self.creds.refresh(Request())  # type: ignore[no-untyped-call]

        logger.debug('Connecting to Gmail service for %s', self.identifier)
        for attempt in range(2):
            self.service = build('gmail', 'v1', credentials=self.creds, cache_discovery=False)
            try:
                self._label_map = {label['name']: label['id'] for label in self.list_labels()}
                if self.requires_modify:
                    # Probe messages.list so tokens lacking metadata/modify claims fail upfront.
                    self._find_existing_message('korgalore-scope-probe')
                return
            except InsufficientScopesError:
                self.service = None
                self._label_map = None
                if attempt == 0 and isinstance(self.creds, OAuthFileCredentials) and self.creds.interactive:
                    logger.info("Target '%s' lacks required scopes; re-authenticating...", self.identifier)
                    self.reauthenticate()
                    continue
                raise
            except Exception:
                self.service = None
                self._label_map = None
                raise

    def _api(self) -> Any:
        """Return the connected Gmail API service, connecting first if needed.

        googleapiclient is untyped, so self.service can only be Any | None.
        Going through here keeps the None out of the call chains below without
        a suppression at every use site.
        """
        self.connect()
        return self.service

    def list_labels(self) -> list[dict[str, str]]:
        """List all labels in the user's mailbox.

        Returns:
            List of label objects
        """
        try:
            results = self._api().users().labels().list(userId='me').execute()
            labels: list[dict[str, str]] = results.get('labels', [])
            return labels

        except HttpError as error:
            self._handle_http_error(error)

    def translate_labels(self, labels: list[str]) -> list[str]:
        """Translate label names to Gmail label IDs.

        Args:
            labels: List of label names to translate.

        Returns:
            List of corresponding Gmail label IDs.

        Raises:
            ConfigurationError: If any label is not found in Gmail.
        """
        # Translate label names to their corresponding IDs
        if self._label_map is None:
            self.connect()
        assert self._label_map is not None
        translated: list[str] = []
        for label in labels:
            label_id = self._label_map.get(label, None)
            if label_id is None:
                raise ConfigurationError(f"Label '{label}' not found in Gmail '{self.identifier}'.")
            translated.append(label_id)
        return translated

    def _label_names(self, label_ids: Sequence[str]) -> list[str]:
        """Map label IDs back to human-readable label names using the loaded label map."""
        if not label_ids:
            return []
        id_to_name = {lid: name for name, lid in self._label_map.items()} if self._label_map else {}
        return [id_to_name.get(lid, lid) for lid in label_ids]

    def _find_existing_message(self, message_id: str) -> str | None:
        """Find an existing Gmail message matching an RFC 822 Message-ID.

        Args:
            message_id: Raw or angle-bracketed Message-ID header value.

        Returns:
            Gmail message ID if a matching message exists anywhere in the
            account (including Spam and Trash), or None otherwise.

        Raises:
            AuthenticationError: If Gmail authentication is invalid.
            InsufficientScopesError: If the token lacks ``gmail.modify`` scope.
            RemoteError: If the Gmail search request fails.
        """
        clean_msgid = message_id.strip('<>').strip()
        escaped = clean_msgid.replace('\\', '\\\\').replace('"', '\\"')
        query = f'rfc822msgid:"{escaped}"'
        try:
            # Include Spam and Trash so previously trashed or archived messages
            # are still found and never re-imported with initial labels.
            results = (
                self._api().users().messages().list(userId='me', q=query, maxResults=1, includeSpamTrash=True).execute()
            )
            messages = results.get('messages', [])
            if messages:
                msg_id = messages[0].get('id')
                return str(msg_id) if msg_id is not None else None
            return None
        except HttpError as error:
            self._handle_http_error(error)

    def import_message(
        self,
        raw_message: bytes,
        labels: list[str],
        feed_name: str | None = None,
        delivery_name: str | None = None,
        subfolder: str | None = None,
        initial_labels: list[str] | None = None,
    ) -> Any:
        """Import a raw email message into Gmail.

        Args:
            raw_message: The raw email message as bytes.
            labels: List of literal label names to apply to the message.
            feed_name: Optional feed name for trace header.
            delivery_name: Optional delivery name for trace header.
            subfolder: Ignored for Gmail (use labels for folder assignment).
            initial_labels: Optional label names applied only on initial arrival.

        Returns:
            The Gmail API response object for the imported or modified message.

        Raises:
            ConfigurationError: If any requested label does not exist in Gmail.
            AuthenticationError: If Gmail authentication is invalid.
            InsufficientScopesError: If the token lacks required OAuth scopes.
            RemoteError: If the Gmail API call fails.
        """
        literal_ids = list(dict.fromkeys(self.translate_labels(labels))) if labels else []
        literal_id_set = set(literal_ids)
        initial_ids = list(dict.fromkeys(self.translate_labels(initial_labels))) if initial_labels else []
        effective_initial_ids = [lid for lid in initial_ids if lid not in literal_id_set]

        msg = RawMessage(raw_message)
        clean_msgid = msg.bare_message_id

        try:
            # Check intra-pull session dedup cache
            if clean_msgid and clean_msgid in self._imported_msgids:
                remote_id, applied_ids, created_in_pull = self._imported_msgids[clean_msgid]
                if created_in_pull:
                    # Message was freshly inserted in this pull, so all literal and
                    # initial labels from later cross-posts still apply (including UNREAD).
                    target_ids = literal_ids + effective_initial_ids
                else:
                    # Pre-existing message: omit UNREAD so already-read mail stays read.
                    target_ids = [lid for lid in literal_ids if lid != 'UNREAD']
                missing_ids = [lid for lid in target_ids if lid not in applied_ids]
                if not missing_ids:
                    logger.debug('Skipping duplicate Gmail import for %s in same pull', clean_msgid)
                    return {'id': remote_id, 'skipped': True}

                if self.requires_modify:
                    missing_names = self._label_names(missing_ids)
                    logger.debug(
                        'Adding Gmail labels %s to duplicate message %s (%s)',
                        missing_names,
                        clean_msgid,
                        remote_id,
                    )
                    try:
                        res = (
                            self._api()
                            .users()
                            .messages()
                            .modify(userId='me', id=remote_id, body={'addLabelIds': missing_ids})
                            .execute()
                        )
                        applied_ids.update(missing_ids)
                        return res
                    except HttpError as error:
                        if getattr(error.resp, 'status', None) == 404:
                            logger.debug(
                                'Existing Gmail message %s vanished before modify; falling back to import',
                                remote_id,
                            )
                            self._imported_msgids.pop(clean_msgid, None)
                        else:
                            self._handle_http_error(error)
                # If not requires_modify or modify hit 404, fall through to import

            # Look for an older copy before every first import, not only when
            # this delivery has initial labels: a later delivery in the same
            # pull may have them, and by then the cache must know whether the
            # message was new.
            if clean_msgid and self.requires_modify:
                existing_id = self._find_existing_message(clean_msgid)
                if existing_id is not None:
                    # Avoid re-marking pre-existing (possibly already read) messages as UNREAD.
                    modify_label_ids = [lid for lid in literal_ids if lid != 'UNREAD']
                    if not modify_label_ids:
                        logger.debug('Skipping Gmail import: message %s already exists as %s', clean_msgid, existing_id)
                        self._imported_msgids[clean_msgid] = (existing_id, set(), False)
                        return {'id': existing_id, 'skipped': True}
                    modify_names = self._label_names(modify_label_ids)
                    logger.debug(
                        'Adding Gmail labels %s to existing message %s (%s)',
                        modify_names,
                        clean_msgid,
                        existing_id,
                    )
                    try:
                        res = (
                            self._api()
                            .users()
                            .messages()
                            .modify(
                                userId='me',
                                id=existing_id,
                                body={'addLabelIds': modify_label_ids},
                            )
                            .execute()
                        )
                        self._imported_msgids[clean_msgid] = (existing_id, set(modify_label_ids), False)
                        return res
                    except HttpError as error:
                        if getattr(error.resp, 'status', None) == 404:
                            logger.debug(
                                'Existing Gmail message %s vanished before modify; falling back to import',
                                existing_id,
                            )
                        else:
                            self._handle_http_error(error)

            # Upload the message
            encoded_message = base64.urlsafe_b64encode(msg.as_bytes(feed_name, delivery_name)).decode()
            message_body: dict[str, Any] = {'raw': encoded_message}

            # Gmail merges ordinary labels from a duplicate import, but the read
            # state follows the latest one (see docs/target-quirks.rst). Repeat
            # what this pull already applied, or an UNREAD from an earlier feed
            # would be lost.
            cached = self._imported_msgids.get(clean_msgid) if clean_msgid else None
            prior_ids = sorted(cached[1]) if cached and cached[2] else []
            combined_ids = list(dict.fromkeys([*prior_ids, *literal_ids, *effective_initial_ids]))
            if combined_ids:
                message_body['labelIds'] = combined_ids

            combined_names = self._label_names(combined_ids)
            logger.debug(
                'Importing message %s to Gmail with labels: %s',
                clean_msgid or '(no-msgid)',
                combined_names,
            )

            result = (
                self._api()
                .users()
                .messages()
                .import_(
                    userId='me',
                    body=message_body,
                    internalDateSource=self._internal_date_source(msg),
                    neverMarkSpam=self.never_mark_spam,
                )
                .execute()
            )
            remote_id = result.get('id')
            if clean_msgid and remote_id:
                existing_entry = self._imported_msgids.get(clean_msgid)
                prior_applied = existing_entry[1] if existing_entry else set()
                prior_created = existing_entry[2] if existing_entry else True
                self._imported_msgids[clean_msgid] = (str(remote_id), prior_applied | set(combined_ids), prior_created)

            return result

        except HttpError as error:
            self._handle_http_error(error)

    def _internal_date_source(self, msg: RawMessage) -> str:
        """Choose how Gmail dates the message.

        Gmail takes no timestamp, only a choice between the Date header and
        import time, so it can't get the Received date that other targets
        use in 'received' mode, or as a fallback in 'date' mode. The most
        we can do is refuse a Date the other targets would not use either.
        Without a Date, Gmail uses import time on its own.
        """
        if self.message_date == 'import':
            return 'receivedTime'
        sent = msg.sent_date
        if sent is not None and not is_plausible_date(sent):
            return 'receivedTime'
        return 'dateHeader'

    def reauthenticate(self) -> None:
        """Perform OAuth re-authentication flow.

        Delegates interactive re-authentication to the underlying credentials
        provider and clears cached API state so the next operation reconnects
        with the updated credentials.

        Raises:
            ConfigurationError: If credentials file is not found.
            AuthenticationError: If interactive re-authentication is unsupported
                                 or the OAuth flow fails.
        """
        if not isinstance(self.creds, OAuthFileCredentials):
            raise AuthenticationError(
                f"Target '{self.identifier}' does not support interactive reauthentication.",
                target_id=self.identifier,
                target_type='gmail',
            )
        self.creds.reauthenticate()
        self.service = None
        self._label_map = None
        self._imported_msgids.clear()


def make_gmail_credentials(
    identifier: str,
    details: Mapping[str, Any],
    config_dir: Path,
    interactive: bool = True,
    requires_modify: bool = False,
) -> BaseCredentials:
    """Create credentials for a Gmail target from configuration.

    Args:
        identifier: Unique identifier for the Gmail target.
        details: Target configuration mapping from ``korgalore.toml``.
        config_dir: Configuration directory that holds the default token file.
        interactive: Whether interactive OAuth browser flows are permitted.
        requires_modify: Whether OAuth file credentials must include
                         ``gmail.modify`` scope.

    Returns:
        Configured credentials instance compatible with ``GmailTarget``.

    Raises:
        ConfigurationError: If required configuration keys are missing,
                            mutually exclusive, or invalid.
    """
    has_creds = 'credentials' in details
    has_token = 'token' in details
    has_cmd = 'token_command' in details

    if has_cmd:
        if has_creds or has_token:
            raise ConfigurationError(
                f"Gmail target '{identifier}' cannot specify both 'token_command' and 'credentials'/'token'."
            )
        command = parse_token_command(details['token_command'], f"Gmail target '{identifier}'")
        return CommandCredentials(identifier=identifier, command=command)

    if not has_creds:
        raise ConfigurationError(f"Gmail target '{identifier}' must specify either 'credentials' or 'token_command'.")

    creds_raw = details['credentials']
    if not isinstance(creds_raw, str):
        raise ConfigurationError(f"Gmail target '{identifier}': 'credentials' must be a string.")

    token_raw = details.get('token')
    if token_raw is not None and not isinstance(token_raw, str):
        raise ConfigurationError(f"Gmail target '{identifier}': 'token' must be a string.")

    token_file: str | Path = token_raw or config_dir / f'gmail-{identifier}-token.json'

    return OAuthFileCredentials(
        identifier=identifier,
        credentials_file=creds_raw,
        token_file=token_file,
        scopes=MODIFY_SCOPES if requires_modify else SCOPES,
        interactive=interactive,
        target_type='gmail',
        scope_checker=has_gmail_scopes,
    )
