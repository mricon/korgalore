"""Conditional initial-arrival delivery rules matching message headers.

Rules attach labels (such as ``INBOX`` or ``UNREAD``) to messages only when they
first arrive in a stateful target (``gmail`` or ``jmap``), avoiding resurrecting
already read, archived, or trashed threads when delayed list copies or
cross-posts arrive later.

Evaluation semantics:
    * All configured criteria within a single rule are combined with logical AND.
    * Multiple values within a single criterion (such as a list of patterns) are
      combined with logical OR.
    * Multiple matching rules contribute their labels in declaration order,
      deduplicated into the final ``initial_labels`` list passed to the target.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from email.message import EmailMessage
from typing import Any

from liblore.utils import clean_header

from korgalore import ConfigurationError

ALLOWED_RULE_KEYS = frozenset(
    {
        'labels',
        'recipient',
        'to',
        'cc',
        'from',
        'not_recipient',
        'not_to',
        'not_cc',
        'not_from',
        'subject',
        'not_subject',
        'header',
    }
)

RECIPIENT_HEADERS = ('To', 'Cc', 'Resent-To', 'Resent-Cc')
TO_HEADERS = ('To', 'Resent-To')
CC_HEADERS = ('Cc', 'Resent-Cc')
FROM_HEADERS = ('From',)

ADDRESS_CHECKS = (
    ('recipient', RECIPIENT_HEADERS, True),
    ('to', TO_HEADERS, True),
    ('cc', CC_HEADERS, True),
    ('from_addrs', FROM_HEADERS, True),
    ('not_recipient', RECIPIENT_HEADERS, False),
    ('not_to', TO_HEADERS, False),
    ('not_cc', CC_HEADERS, False),
    ('not_from', FROM_HEADERS, False),
)


def bad_rule(desc: str, why: str, field: str | None = None) -> ConfigurationError:
    """Format a ConfigurationError for invalid rule configurations."""
    if field:
        return ConfigurationError(f"{desc}: {why} in '{field}'")
    return ConfigurationError(f'{desc}: {why}')


def extract_addresses(msg: EmailMessage, header_names: tuple[str, ...]) -> list[str]:
    """Extract lowercase email addresses from the given message headers.

    Args:
        msg: Message parsed with a modern email policy, such as by
            ``liblore.utils.parse_message()``.
        header_names: Header field names to gather values from.

    Returns:
        Normalized lowercase ``local@domain`` addresses extracted from all
        matching header instances.
    """
    addrs: list[str] = []
    for name in header_names:
        for header in msg.get_all(name, ()):
            # The policy has already parsed the header, including RFC 2047
            # display names, so use its addresses: re-parsing the decoded text
            # could be fooled by a display name that holds an address.
            for address in getattr(header, 'addresses', ()):
                addr = address.addr_spec.strip().lower()
                if addr:
                    addrs.append(addr)
    return addrs


def address_matches(addr: str, pattern: str) -> bool:
    """Return whether a normalized lowercase address matches an exact or @domain pattern."""
    if pattern.startswith('@'):
        local, sep, domain = addr.rpartition('@')
        return bool(local and sep and domain == pattern[1:])
    return addr == pattern


def parse_string_or_list(value: Any, field: str, desc: str) -> list[str]:
    """Validate and normalize a matcher value as a string or non-empty list of strings."""
    if isinstance(value, str):
        raw_items = [value]
    elif isinstance(value, list):
        if not value:
            raise bad_rule(desc, f"'{field}' must not be empty")
        raw_items = value
    else:
        raise bad_rule(desc, f"'{field}' must be a string or list of strings")

    result: list[str] = []
    for item in raw_items:
        if not isinstance(item, str):
            raise bad_rule(desc, f"'{field}' entries must be strings")
        result.append(item)
    return result


def parse_address_patterns(value: Any, field: str, desc: str) -> tuple[str, ...]:
    """Validate email or @domain address patterns."""
    raw_items = parse_string_or_list(value, field, desc)
    patterns: list[str] = []
    for item in raw_items:
        normalized = item.strip().lower()
        if not normalized or any(ch.isspace() for ch in normalized):
            raise bad_rule(desc, f'invalid address pattern {item!r}', field)
        if normalized.startswith('@'):
            domain = normalized[1:]
            if not domain or '@' in domain:
                raise bad_rule(desc, f'invalid domain pattern {item!r}', field)
        else:
            local, sep, domain = normalized.partition('@')
            if not local or not sep or not domain or '@' in domain:
                raise bad_rule(desc, f'invalid email pattern {item!r}', field)
        patterns.append(normalized)
    return tuple(patterns)


def parse_regex_patterns(value: Any, field: str, desc: str) -> tuple[re.Pattern[str], ...]:
    """Validate and compile case-insensitive regex patterns."""
    raw_items = parse_string_or_list(value, field, desc)
    compiled: list[re.Pattern[str]] = []
    for item in raw_items:
        try:
            compiled.append(re.compile(item, re.IGNORECASE))
        except re.error as e:
            raise ConfigurationError(f"{desc}: invalid regex {item!r} in '{field}': {e}") from e
    return tuple(compiled)


def parse_rule_labels(value: Any, desc: str) -> tuple[str, ...]:
    """Validate rule output labels."""
    if not isinstance(value, list) or not value:
        raise bad_rule(desc, "'labels' must be a non-empty list of non-empty strings")
    labels: list[str] = []
    for item in value:
        if not isinstance(item, str) or not item.strip():
            raise bad_rule(desc, "'labels' entries must be non-empty strings")
        if '%' in item:
            raise bad_rule(desc, f"'labels' must not contain strftime templates (found '{item}')")
        labels.append(item.strip())
    return tuple(labels)


def parse_header_matchers(value: Any, desc: str) -> tuple[tuple[str, tuple[re.Pattern[str], ...]], ...]:
    """Validate the [header] table mapping header names to regex patterns."""
    if not isinstance(value, Mapping) or not value:
        raise bad_rule(desc, "'header' must be a non-empty table mapping header names to patterns")
    matchers: list[tuple[str, tuple[re.Pattern[str], ...]]] = []
    for hdr_name, hdr_pats in value.items():
        if not isinstance(hdr_name, str) or not hdr_name.strip():
            raise bad_rule(desc, "'header' keys must be non-empty strings")
        compiled = parse_regex_patterns(hdr_pats, f'header.{hdr_name}', desc)
        matchers.append((hdr_name, compiled))
    return tuple(matchers)


@dataclass(frozen=True, slots=True)
class DeliveryRule:
    """Compiled rule producing ``initial_labels`` when all matchers match a message.

    Attributes:
        labels: Ordered label/folder names emitted when the rule matches.
        recipient: Positive address/domain patterns matched against ``To``, ``Cc``,
            ``Resent-To``, and ``Resent-Cc``.
        to: Positive address/domain patterns matched against ``To`` and ``Resent-To``.
        cc: Positive address/domain patterns matched against ``Cc`` and ``Resent-Cc``.
        from_addrs: Positive address/domain patterns matched against ``From``.
        not_recipient: Negative address/domain patterns that veto a match when
            present in any recipient header.
        not_to: Negative address/domain patterns checked against ``To`` and
            ``Resent-To``.
        not_cc: Negative address/domain patterns checked against ``Cc`` and
            ``Resent-Cc``.
        not_from: Negative address/domain patterns that veto a match on ``From``.
        subject: Positive case-insensitive regexes tested against decoded subjects.
        not_subject: Negative case-insensitive regexes tested against decoded subjects.
        header: Sequence of ``(header_name, patterns)`` pairs that must each match
            at least one decoded header value.
    """

    labels: tuple[str, ...]
    recipient: tuple[str, ...] = ()
    to: tuple[str, ...] = ()
    cc: tuple[str, ...] = ()
    from_addrs: tuple[str, ...] = ()
    not_recipient: tuple[str, ...] = ()
    not_to: tuple[str, ...] = ()
    not_cc: tuple[str, ...] = ()
    not_from: tuple[str, ...] = ()
    subject: tuple[re.Pattern[str], ...] = ()
    not_subject: tuple[re.Pattern[str], ...] = ()
    header: tuple[tuple[str, tuple[re.Pattern[str], ...]], ...] = ()

    def matches(self, msg: EmailMessage) -> bool:
        """Evaluate whether all configured criteria satisfy the given message.

        Args:
            msg: Parsed email message to test.

        Returns:
            True if every configured matcher succeeds, or False on the first
            mismatch.
        """
        for attr, headers, positive in ADDRESS_CHECKS:
            patterns = getattr(self, attr)
            if patterns:
                addrs = extract_addresses(msg, headers)
                if any(address_matches(a, p) for a in addrs for p in patterns) != positive:
                    return False

        if self.subject or self.not_subject:
            subjects = [clean_header(raw) for raw in msg.get_all('Subject', ())]
            if self.subject and not any(pat.search(s) for s in subjects for pat in self.subject):
                return False
            if self.not_subject and any(pat.search(s) for s in subjects for pat in self.not_subject):
                return False

        for hdr_name, pats in self.header:
            values = [clean_header(raw) for raw in msg.get_all(hdr_name, ())]
            if not any(pat.search(val) for val in values for pat in pats):
                return False

        return True


def parse_rules(rules_cfg: Any, context: str) -> list[DeliveryRule]:
    """Parse and validate a list of rule tables from configuration.

    Args:
        rules_cfg: Raw ``rules`` configuration value from TOML, or None.
        context: Human-readable target or delivery label for error reporting.

    Returns:
        List of compiled ``DeliveryRule`` objects in configuration order.

    Raises:
        ConfigurationError: If ``rules_cfg`` is not a list of tables or any rule
                            contains unknown keys, invalid patterns, or bad labels.
    """
    if rules_cfg is None:
        return []
    if not isinstance(rules_cfg, list):
        raise ConfigurationError(f"Invalid 'rules' for {context}: must be a list of tables")

    parsed: list[DeliveryRule] = []
    for idx, entry in enumerate(rules_cfg, start=1):
        rule_desc = f'Rule #{idx} for {context}'
        if not isinstance(entry, Mapping):
            raise bad_rule(rule_desc, 'must be a table')
        unknown = sorted(set(entry.keys()) - ALLOWED_RULE_KEYS)
        if unknown:
            raise bad_rule(rule_desc, f'unknown keys: {", ".join(unknown)}')
        if 'labels' not in entry:
            raise bad_rule(rule_desc, "missing required 'labels' key")

        kwargs: dict[str, Any] = {'labels': parse_rule_labels(entry['labels'], rule_desc)}
        for key in ('recipient', 'to', 'cc'):
            if key in entry:
                kwargs[key] = parse_address_patterns(entry[key], key, rule_desc)
        if 'from' in entry:
            kwargs['from_addrs'] = parse_address_patterns(entry['from'], 'from', rule_desc)
        for key in ('not_recipient', 'not_to', 'not_cc', 'not_from'):
            if key in entry:
                kwargs[key] = parse_address_patterns(entry[key], key, rule_desc)
        for key in ('subject', 'not_subject'):
            if key in entry:
                kwargs[key] = parse_regex_patterns(entry[key], key, rule_desc)
        if 'header' in entry:
            kwargs['header'] = parse_header_matchers(entry['header'], rule_desc)

        parsed.append(DeliveryRule(**kwargs))
    return parsed


def evaluate_rules(rules: Sequence[DeliveryRule], msg: EmailMessage) -> list[str]:
    """Evaluate compiled rules against a message and collect matching labels.

    Args:
        rules: Compiled rules to evaluate in order.
        msg: Parsed email message being delivered.

    Returns:
        Ordered, deduplicated list of initial labels from all matching rules.
    """
    matched: list[str] = []
    seen: set[str] = set()
    for rule in rules:
        if rule.matches(msg):
            for label in rule.labels:
                if label not in seen:
                    seen.add(label)
                    matched.append(label)
    return matched
