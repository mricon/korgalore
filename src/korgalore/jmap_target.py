"""Service for delivering messages to JMAP-compatible mail servers."""

import logging
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import requests

from korgalore import ConfigurationError, RemoteError
from korgalore.message import DEFAULT_MESSAGE_DATE, RawMessage, check_message_date

logger = logging.getLogger('korgalore')


class JmapTarget:
    """Service for delivering messages to JMAP mail servers (e.g., Fastmail)."""

    DEFAULT_LABELS: list[str] = ['INBOX']

    def __init__(
        self,
        identifier: str,
        server: str,
        username: str,
        token: str | None = None,
        token_file: str | None = None,
        timeout: int = 60,
        reqsession: requests.Session | None = None,
        message_date: str = DEFAULT_MESSAGE_DATE,
        find_existing: bool = False,
    ) -> None:
        """Initialize JMAP service.

        Args:
            identifier: Target identifier for logging
            server: JMAP server URL (e.g., 'https://api.fastmail.com')
            username: Account username/email
            token: Bearer token (if provided directly)
            token_file: Path to file containing bearer token
            timeout: Request timeout in seconds (default: 60)
            reqsession: Optional requests session for HTTP calls
            message_date: 'date' or 'received' to give the server a date
                from the message headers, or 'import' to use the time of
                delivery
            find_existing: True to look for a message in the whole account
                before importing it, even when the delivery has no initial
                labels. Needed when any delivery to this target can have
                them; costs one more query per new message.

        Raises:
            ConfigurationError: If configuration is invalid
        """
        self.identifier = identifier
        self.server = server.rstrip('/')
        self.username = username
        self._reqsession = reqsession
        self.message_date = check_message_date(identifier, message_date)
        self.find_existing = find_existing

        # Load token from file or use provided token
        if token:
            self.token = token
        elif token_file:
            token_path = Path(token_file).expanduser()
            if not token_path.exists():
                raise ConfigurationError(f'Token file not found: {token_file}')
            with token_path.open() as f:
                self.token = f.read().strip()
        else:
            raise ConfigurationError(f'No token or token_file specified for JMAP target: {identifier}')

        # Request timeout
        self.timeout = timeout

        # Session state
        self.session: dict[str, Any] | None = None
        self.account_id: str | None = None
        self.api_url: str | None = None
        self.upload_url: str | None = None

        # Mailbox cache
        self._mailbox_map: dict[str, str] | None = None  # name -> id

        # Per-pull session cache: clean_msgid -> (email_id, applied_mailbox_ids, created_in_pull)
        self._imported_msgids: dict[str, tuple[str, set[str], bool]] = {}

    def _add_mailboxes(self, email_id: str, mailbox_ids: list[str]) -> bool:
        """Add mailbox IDs to an existing email via JMAP Email/set.

        Args:
            email_id: Existing JMAP email ID to update.
            mailbox_ids: Mailbox IDs to attach to the email.

        Returns:
            True if the update succeeded (or nothing needed updating), or False if
            the server reported ``notFound`` so the caller can fall back to import.

        Raises:
            RemoteError: If the HTTP request fails or JMAP returns another error.
        """
        if not mailbox_ids or not self.api_url:
            return True
        update_patch = {f'mailboxIds/{mb_id}': True for mb_id in mailbox_ids}
        request_body = {
            'using': ['urn:ietf:params:jmap:core', 'urn:ietf:params:jmap:mail'],
            'methodCalls': [
                [
                    'Email/set',
                    {
                        'accountId': self.account_id,
                        'update': {
                            email_id: update_patch,
                        },
                    },
                    'call-set',
                ]
            ],
        }
        try:
            response = self._get_session().post(
                self.api_url,
                json=request_body,
                headers={'Authorization': f'Bearer {self.token}'},
                timeout=self.timeout,
            )
            response.raise_for_status()
            result = response.json()
        except requests.RequestException as e:
            raise RemoteError(f'Failed to update mailboxes for email {email_id}: {e}') from e

        for method_response in result.get('methodResponses', []):
            method_name, method_result, _ = method_response
            if method_name == 'error':
                raise RemoteError(f'JMAP Email/set failed: {method_result}')
            if method_name == 'Email/set':
                not_updated = method_result.get('notUpdated') or {}
                if email_id in not_updated:
                    err = not_updated[email_id]
                    if isinstance(err, dict) and err.get('type') == 'notFound':
                        logger.debug('Existing JMAP message %s vanished before Email/set update', email_id)
                        return False
                    raise RemoteError(f'JMAP Email/set failed: {not_updated}')
                if not_updated:
                    raise RemoteError(f'JMAP Email/set failed: {not_updated}')
        return True

    def _get_session(self) -> requests.Session:
        """Get requests session, using provided one or falling back to requests module."""
        if self._reqsession is not None:
            return self._reqsession
        # Fall back to requests module directly (creates new connection each time)
        return requests  # type: ignore[return-value]  # ty: ignore[invalid-explicit-return]

    def connect(self) -> None:
        """Connect to JMAP server and discover session."""
        if self.session is None:
            logger.debug('Connecting to JMAP server for %s', self.identifier)
            self._discover_session()

    def _discover_session(self) -> None:
        """Discover JMAP session and API endpoints."""
        session_url = f'{self.server}/jmap/session'

        try:
            response = self._get_session().get(
                session_url, headers={'Authorization': f'Bearer {self.token}'}, timeout=self.timeout
            )
            response.raise_for_status()
        except requests.RequestException as e:
            raise RemoteError(f'Failed to discover JMAP session at {session_url}: {e}') from e

        # Bound to a local of known type as well as to the attribute, so the
        # lookups below do not have to defeat the attribute's Optional.
        session: dict[str, Any] = response.json()
        self.session = session

        # Extract endpoints and account
        self.api_url = session.get('apiUrl')
        upload_url_template = session.get('uploadUrl')

        if not self.api_url or not upload_url_template:
            raise RemoteError('Invalid JMAP session response: missing apiUrl or uploadUrl')

        # Find account by username
        accounts = session.get('accounts', {})
        for acc_id, acc_info in accounts.items():
            if acc_info.get('name') == self.username:
                self.account_id = acc_id
                break

        if not self.account_id:
            raise ConfigurationError(f'Account not found for username: {self.username}')

        # Set upload URL with account ID
        self.upload_url = upload_url_template.replace('{accountId}', self.account_id)

        logger.debug('JMAP session discovered: accountId=%s', self.account_id)

    def _upload_blob(self, raw_message: bytes) -> str:
        """Upload raw message bytes and get blob ID.

        Args:
            raw_message: Raw email bytes (RFC 2822)

        Returns:
            Blob ID string
        """
        assert self.upload_url is not None, 'Must call connect() first'
        try:
            response = self._get_session().post(
                self.upload_url,
                data=raw_message,
                headers={'Authorization': f'Bearer {self.token}', 'Content-Type': 'message/rfc822'},
                timeout=self.timeout,
            )
            response.raise_for_status()
            result = response.json()
            blob_id = result.get('blobId')

            if not blob_id or not isinstance(blob_id, str):
                raise RemoteError(f'No blobId in upload response: {result}')

            logger.debug('Uploaded blob: %s (%d bytes)', blob_id, len(raw_message))
            return blob_id
        except requests.RequestException as e:
            raise RemoteError(f'Failed to upload message blob: {e}') from e

    def list_mailboxes(self) -> list[dict[str, str]]:
        """List all mailboxes/folders.

        Returns:
            List of dicts with 'id', 'name', 'role' keys
        """
        assert self.api_url is not None, 'Must call connect() first'
        try:
            # Query all mailboxes
            request_body = {
                'using': ['urn:ietf:params:jmap:core', 'urn:ietf:params:jmap:mail'],
                'methodCalls': [
                    ['Mailbox/query', {'accountId': self.account_id}, 'call-0'],
                    [
                        'Mailbox/get',
                        {
                            'accountId': self.account_id,
                            '#ids': {'resultOf': 'call-0', 'name': 'Mailbox/query', 'path': '/ids'},
                        },
                        'call-1',
                    ],
                ],
            }

            response = self._get_session().post(
                self.api_url, json=request_body, headers={'Authorization': f'Bearer {self.token}'}, timeout=self.timeout
            )
            response.raise_for_status()
            result = response.json()

            # Extract mailboxes from Mailbox/get response
            mailboxes: list[dict[str, str]] = []
            for method_response in result.get('methodResponses', []):
                method_name, method_result, _ = method_response
                if method_name == 'Mailbox/get':
                    mailboxes.extend(
                        {'id': mailbox['id'], 'name': mailbox['name'], 'role': mailbox.get('role', '')}
                        for mailbox in method_result.get('list', [])
                    )

            logger.debug('Found %d mailboxes', len(mailboxes))
            return mailboxes
        except requests.RequestException as e:
            raise RemoteError(f'Failed to list mailboxes: {e}') from e

    def translate_folders(self, folder_names: list[str]) -> list[str]:
        """Translate folder names to mailbox IDs.

        Args:
            folder_names: List of folder names (e.g., ['INBOX', 'Sent'])

        Returns:
            List of mailbox IDs
        """
        # Lazy-load mailbox map
        if self._mailbox_map is None:
            mailboxes = self.list_mailboxes()
            # Build name -> id map (case-insensitive)
            self._mailbox_map = {}
            for mb in mailboxes:
                name = mb['name'].lower()
                self._mailbox_map[name] = mb['id']
                # Also map by role
                if mb['role']:
                    self._mailbox_map[mb['role'].lower()] = mb['id']

        # Translate each folder name
        mailbox_ids = []
        for folder_name in folder_names:
            folder_key = folder_name.lower()
            mailbox_id = self._mailbox_map.get(folder_key)

            if mailbox_id is None:
                raise ConfigurationError(f"Folder '{folder_name}' not found in JMAP account '{self.identifier}'")

            mailbox_ids.append(mailbox_id)

        return mailbox_ids

    def _check_message_exists(self, message_id: str, mailbox_ids: list[str]) -> bool:
        """Check if a message with this Message-ID exists in any of the mailboxes.

        Args:
            message_id: Message-ID header value (with angle brackets)
            mailbox_ids: List of mailbox IDs to check

        Returns:
            True if message exists in at least one of the mailboxes
        """
        assert self.api_url is not None, 'Must call connect() first'

        # Build filter: check for Message-ID in any of the target mailboxes
        if len(mailbox_ids) == 1:
            # Simple case: single mailbox
            query_filter: dict[str, Any] = {'header': ['Message-ID', message_id], 'inMailbox': mailbox_ids[0]}
        else:
            # Multiple mailboxes: use OR filter
            query_filter = {
                'operator': 'OR',
                'conditions': [{'header': ['Message-ID', message_id], 'inMailbox': mb_id} for mb_id in mailbox_ids],
            }

        try:
            request_body = {
                'using': ['urn:ietf:params:jmap:core', 'urn:ietf:params:jmap:mail'],
                'methodCalls': [
                    [
                        'Email/query',
                        {
                            'accountId': self.account_id,
                            'filter': query_filter,
                            'limit': 1,  # We only need to know if any exist
                        },
                        'call-0',
                    ]
                ],
            }

            response = self._get_session().post(
                self.api_url, json=request_body, headers={'Authorization': f'Bearer {self.token}'}, timeout=self.timeout
            )
            response.raise_for_status()
            result = response.json()

            # Check if any messages were found
            for method_response in result.get('methodResponses', []):
                method_name, method_result, _ = method_response
                if method_name == 'Email/query':
                    ids = method_result.get('ids', [])
                    if ids:
                        logger.debug('Message-ID %s already exists in target mailbox', message_id)
                        return True

            return False
        except requests.RequestException as e:
            # On error, log and proceed with import (fail-open)
            logger.debug('Failed to check for existing message: %s', e)
            return False

    def _find_existing_message(self, message_id: str) -> str | None:
        """Find any existing email in the JMAP account matching Message-ID.

        Expects angle-bracketed Message-IDs so RFC 8621 header substring matching
        is bounded and does not match substrings of unrelated Message-IDs. Unlike
        ``_check_message_exists``, query errors fail closed by raising
        ``RemoteError`` instead of returning None and risking duplicate imports
        with initial labels into INBOX.

        Args:
            message_id: Angle-bracketed RFC 5322 Message-ID header value.

        Returns:
            JMAP email ID if found in any mailbox, or None if absent.

        Raises:
            RemoteError: If the HTTP request fails or JMAP returns an error.
        """
        assert self.api_url is not None, 'Must call connect() first'
        request_body = {
            'using': ['urn:ietf:params:jmap:core', 'urn:ietf:params:jmap:mail'],
            'methodCalls': [
                [
                    'Email/query',
                    {
                        'accountId': self.account_id,
                        'filter': {'header': ['Message-ID', message_id]},
                        'limit': 1,
                    },
                    'call-0',
                ]
            ],
        }
        try:
            response = self._get_session().post(
                self.api_url,
                json=request_body,
                headers={'Authorization': f'Bearer {self.token}'},
                timeout=self.timeout,
            )
            response.raise_for_status()
            result = response.json()
        except requests.RequestException as e:
            raise RemoteError(f'Failed to query JMAP message {message_id}: {e}') from e

        for method_response in result.get('methodResponses', []):
            method_name, method_result, _ = method_response
            if method_name == 'error':
                raise RemoteError(f'JMAP Email/query failed: {method_result}')
            if method_name == 'Email/query':
                ids = method_result.get('ids', [])
                if ids:
                    return str(ids[0])
                return None

        raise RemoteError(f'Unexpected JMAP Email/query response: {result}')

    def import_message(
        self,
        raw_message: bytes,
        labels: list[str],
        feed_name: str | None = None,
        delivery_name: str | None = None,
        subfolder: str | None = None,
        initial_labels: list[str] | None = None,
    ) -> Any:
        """Import raw email message to JMAP server.

        Args:
            raw_message: Raw email bytes (may have Unix LF line endings)
            labels: List of folder names (e.g., ['INBOX', 'Lists/LKML'])
            feed_name: Optional feed name for trace header
            delivery_name: Optional delivery name for trace header
            subfolder: Ignored for JMAP (use labels for multiple folders)
            initial_labels: Optional initial folder names applied only on initial arrival

        Returns:
            JMAP import result dict
        """
        assert self.api_url is not None, 'Must call connect() first'

        msg = RawMessage(raw_message)

        # Step 1: Translate folder names to IDs (needed for both dedup check and import)
        literal_mb_ids = list(dict.fromkeys(self.translate_folders(labels))) if labels else []
        effective_initial_mb_ids: list[str] = []
        if initial_labels:
            effective_initial_mb_ids = [
                mb_id for mb_id in dict.fromkeys(self.translate_folders(initial_labels)) if mb_id not in literal_mb_ids
            ]
        # A JMAP email must live in at least one mailbox (see
        # docs/target-quirks.rst), so new mail with nowhere else to go lands
        # in INBOX. That is only a home for new mail:
        # it is never added to a copy that already exists, or an archived
        # message would come back to the inbox.
        import_mb_ids = literal_mb_ids + effective_initial_mb_ids or self.translate_folders(['inbox'])

        clean_msgid = msg.bare_message_id

        # Step 2: Check intra-pull cache
        if clean_msgid and clean_msgid in self._imported_msgids:
            existing_id, applied_mb_ids, created_in_pull = self._imported_msgids[clean_msgid]
            target_mb_ids = import_mb_ids if created_in_pull else literal_mb_ids
            missing_mb_ids = [mb_id for mb_id in target_mb_ids if mb_id not in applied_mb_ids]
            if not missing_mb_ids:
                logger.debug('Skipping duplicate JMAP import for %s in same pull', clean_msgid)
                return {'id': existing_id, 'skipped': True}

            if self._add_mailboxes(existing_id, missing_mb_ids):
                applied_mb_ids.update(missing_mb_ids)
                return {'id': existing_id, 'modified': True}
            logger.debug('Existing JMAP message %s vanished before update; falling back to import', existing_id)
            self._imported_msgids.pop(clean_msgid, None)

        # Step 3: Check if message already exists in target mailbox(es)
        if msg.message_id and self._check_message_exists(msg.message_id, literal_mb_ids or import_mb_ids):
            logger.debug('Skipping import: message %s already in target mailbox', msg.message_id)
            return {'id': '(duplicate)', 'skipped': True}

        # Step 3b: Check if message already exists anywhere in the JMAP account.
        # With find_existing this runs before every first import: a later
        # delivery in the same pull may have initial labels, and by then the
        # cache must know whether the message was new.
        if (effective_initial_mb_ids or self.find_existing) and clean_msgid:
            found_id = self._find_existing_message(f'<{clean_msgid}>')
            if found_id is not None:
                if self._add_mailboxes(found_id, literal_mb_ids):
                    self._imported_msgids[clean_msgid] = (found_id, set(literal_mb_ids), False)
                    if not literal_mb_ids:
                        logger.debug('Skipping import: message %s already exists as %s', clean_msgid, found_id)
                        return {'id': found_id, 'skipped': True}
                    return {'id': found_id, 'modified': True}
                logger.debug('Existing JMAP message %s vanished before update; falling back to import', found_id)

        # Step 4: Upload blob
        blob_id = self._upload_blob(msg.as_bytes(feed_name, delivery_name))

        # Build mailboxIds dict (id -> true)
        mailbox_ids = {mb_id: True for mb_id in import_mb_ids}

        email: dict[str, Any] = {
            'blobId': blob_id,
            'mailboxIds': mailbox_ids,
            'keywords': {},  # Can add $seen, $flagged, etc.
        }
        # Without receivedAt the server uses the latest Received header, so
        # import time has to be sent explicitly
        when = datetime.now(UTC) if self.message_date == 'import' else msg.delivery_date(self.message_date)
        if when is not None:
            email['receivedAt'] = when.strftime('%Y-%m-%dT%H:%M:%SZ')

        # Step 5: Import email
        try:
            request_body = {
                'using': ['urn:ietf:params:jmap:core', 'urn:ietf:params:jmap:mail'],
                'methodCalls': [
                    [
                        'Email/import',
                        {
                            'accountId': self.account_id,
                            'emails': {'msg1': email},
                        },
                        'call-0',
                    ]
                ],
            }

            response = self._get_session().post(
                self.api_url, json=request_body, headers={'Authorization': f'Bearer {self.token}'}, timeout=self.timeout
            )
            response.raise_for_status()
            result = response.json()

            # Check for errors
            for method_response in result.get('methodResponses', []):
                method_name, method_result, _ = method_response
                if method_name == 'Email/import':
                    # Check for successful creation first
                    created = method_result.get('created', {})
                    if 'msg1' in created:
                        msg_id = str(created['msg1']['id'])
                        logger.debug('Imported message: %s', msg_id)
                        if clean_msgid:
                            self._imported_msgids[clean_msgid] = (msg_id, set(import_mb_ids), True)
                        return created['msg1']

                    # If not created, check if there were errors (notCreated will be non-empty)
                    not_created = method_result.get('notCreated', {})
                    if not_created:
                        # Check if message already exists - this is OK, treat as success
                        if 'msg1' in not_created and not_created['msg1'].get('type') == 'alreadyExists':
                            existing_id = not_created['msg1'].get('existingId', '(unknown)')
                            logger.debug('Message already exists with id: %s', existing_id)
                            if (
                                existing_id
                                and existing_id != '(unknown)'
                                and self._add_mailboxes(existing_id, literal_mb_ids)
                                and clean_msgid
                            ):
                                self._imported_msgids[clean_msgid] = (existing_id, set(literal_mb_ids), False)
                            return {'id': existing_id}
                        # Any other error is a real failure
                        raise RemoteError(f'JMAP Email/import failed: {not_created}')

            raise RemoteError(f'Unexpected JMAP response: {result}')
        except requests.RequestException as e:
            raise RemoteError(f'Failed to import message: {e}') from e

    def list_labels(self) -> list[dict[str, str]]:
        """List all available folders/mailboxes.

        Returns:
            List of dicts with 'name' and 'id' keys (for CLI labels command)
        """
        mailboxes = self.list_mailboxes()
        return [{'name': mb['name'], 'id': mb['id']} for mb in mailboxes]

    def translate_labels(self, labels: list[str]) -> list[str]:
        """Translate folder/label names to JMAP mailbox IDs.

        Delegates to ``translate_folders`` for uniform target interface compatibility.

        Args:
            labels: List of mailbox/folder names to translate.

        Returns:
            List of corresponding JMAP mailbox IDs.
        """
        return self.translate_folders(labels)
