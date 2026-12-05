"""Tests for conditional initial-arrival delivery rules."""

from typing import Any

import pytest
from liblore.utils import parse_message

from korgalore import ConfigurationError
from korgalore.rules import evaluate_rules, parse_rules


def make_msg(raw: bytes) -> Any:
    return parse_message(raw)


class TestRuleValidation:
    """Strict schema validation in parse_rules()."""

    def test_none_returns_empty(self) -> None:
        assert parse_rules(None, "delivery 'd'") == []

    def test_zero_matchers_rule_allowed(self) -> None:
        rules = parse_rules([{'labels': ['INBOX']}], "delivery 'd'")
        assert len(rules) == 1
        assert rules[0].labels == ('INBOX',)
        assert rules[0].matches(make_msg(b'From: anyone@example.com\r\n\r\nBody'))

    @pytest.mark.parametrize(
        ('bad_rules', 'match'),
        [
            ('not-a-list', 'must be a list'),
            ([123], 'must be a table'),
            ([{'recipient': 'a@b.com'}], "missing required 'labels'"),
            ([{'labels': []}], 'non-empty list'),
            ([{'labels': 'INBOX'}], 'non-empty list'),
            ([{'labels': [123]}], 'non-empty strings'),
            ([{'labels': ['   ']}], 'non-empty strings'),
            ([{'labels': ['Archive/%Y']}], 'strftime templates'),
            ([{'labels': ['INBOX'], 'first_only': True}], 'unknown keys: first_only'),
            ([{'labels': ['INBOX'], 'unknown': 'val'}], 'unknown keys: unknown'),
            ([{'labels': ['INBOX'], 'recipient': 42}], 'string or list of strings'),
            ([{'labels': ['INBOX'], 'recipient': []}], 'must not be empty'),
            ([{'labels': ['INBOX'], 'recipient': [123]}], 'entries must be strings'),
            ([{'labels': ['INBOX'], 'from': 'notanemail'}], 'invalid email pattern'),
            ([{'labels': ['INBOX'], 'from': '@'}], 'invalid domain pattern'),
            ([{'labels': ['INBOX'], 'from': 'a@b@c.com'}], 'invalid email pattern'),
            ([{'labels': ['INBOX'], 'to': 'has space@example.com'}], 'invalid address pattern'),
            ([{'labels': ['INBOX'], 'subject': '['}], 'invalid regex'),
            ([{'labels': ['INBOX'], 'not_subject': ['ok', '(']}], 'invalid regex'),
            ([{'labels': ['INBOX'], 'subject': []}], 'must not be empty'),
            ([{'labels': ['INBOX'], 'header': 'List-Id'}], 'non-empty table'),
            ([{'labels': ['INBOX'], 'header': {}}], 'non-empty table'),
            ([{'labels': ['INBOX'], 'header': {'  ': 'foo'}}], 'keys must be non-empty strings'),
            ([{'labels': ['INBOX'], 'header': {'List-Id': []}}], 'must not be empty'),
            ([{'labels': ['INBOX'], 'header': {'List-Id': '[unclosed'}}], 'invalid regex'),
        ],
        ids=[
            'rules-not-list',
            'entry-not-table',
            'missing-labels',
            'empty-labels',
            'labels-string',
            'label-int',
            'label-whitespace',
            'label-strftime',
            'first-only-rejected',
            'unknown-key',
            'recipient-int',
            'recipient-empty-list',
            'recipient-list-int',
            'invalid-email-no-at',
            'invalid-domain-bare-at',
            'invalid-email-two-ats',
            'invalid-addr-whitespace',
            'invalid-subject-regex',
            'invalid-not-subject-regex',
            'empty-subject-list',
            'header-string',
            'header-empty-dict',
            'header-blank-key',
            'header-empty-patterns',
            'header-invalid-regex',
        ],
    )
    def test_invalid_configs_rejected(self, bad_rules: Any, match: str) -> None:
        with pytest.raises(ConfigurationError, match=match):
            parse_rules(bad_rules, "delivery 'd'")


class TestAddressMatching:
    """Address matchers: recipient, to, cc, from, not_recipient, not_from."""

    def test_recipient_checks_to_cc_and_resent_headers(self) -> None:
        msg = make_msg(
            b'From: Sender <sender@example.org>\r\n'
            b'To: Alice <Alice@Example.com>\r\n'
            b'Cc: Bob <bob@kernel.org>\r\n'
            b'Resent-To: charlie@test.net\r\n'
            b'Resent-Cc: dave@other.net\r\n\r\nBody'
        )
        assert evaluate_rules(parse_rules([{'recipient': 'alice@example.com', 'labels': ['A']}], 'test'), msg) == ['A']
        assert evaluate_rules(parse_rules([{'recipient': 'bob@kernel.org', 'labels': ['B']}], 'test'), msg) == ['B']
        assert evaluate_rules(parse_rules([{'recipient': 'charlie@test.net', 'labels': ['C']}], 'test'), msg) == ['C']
        assert evaluate_rules(parse_rules([{'recipient': 'dave@other.net', 'labels': ['D']}], 'test'), msg) == ['D']

    def test_to_and_cc_do_not_cross_match(self) -> None:
        msg = make_msg(b'From: a@example.com\r\nTo: to-user@example.com\r\nCc: cc-user@example.com\r\n\r\nBody')
        to_rule = parse_rules([{'to': 'cc-user@example.com', 'labels': ['X']}], 'test')
        cc_rule = parse_rules([{'cc': 'to-user@example.com', 'labels': ['Y']}], 'test')
        assert evaluate_rules(to_rule, msg) == []
        assert evaluate_rules(cc_rule, msg) == []

        to_ok = parse_rules([{'to': 'to-user@example.com', 'labels': ['X']}], 'test')
        cc_ok = parse_rules([{'cc': 'cc-user@example.com', 'labels': ['Y']}], 'test')
        assert evaluate_rules(to_ok, msg) == ['X']
        assert evaluate_rules(cc_ok, msg) == ['Y']

    def test_domain_suffix_does_not_falsely_match_superstring_domain(self) -> None:
        rule = parse_rules([{'recipient': '@domain.com', 'labels': ['INBOX']}], 'test')
        exact = make_msg(b'To: user@DOMAIN.COM\r\n\r\nBody')
        lookalike = make_msg(b'To: user@notdomain.com\r\n\r\nBody')
        subdomain = make_msg(b'To: user@sub.domain.com\r\n\r\nBody')

        assert evaluate_rules(rule, exact) == ['INBOX']
        assert evaluate_rules(rule, lookalike) == []
        assert evaluate_rules(rule, subdomain) == []

    def test_folded_and_encoded_display_name_addresses(self) -> None:
        raw = (
            b'From: =?utf-8?q?Doe,_John?= <john@example.com>\r\n'
            b'To: linux-input@vger.kernel.org,\r\n'
            b'  "Maintainer, Jane" <JANE@KERNEL.ORG>\r\n\r\nBody'
        )
        msg = make_msg(raw)
        rule = parse_rules([{'from': 'john@example.com', 'to': 'jane@kernel.org', 'labels': ['INBOX']}], 'test')
        assert evaluate_rules(rule, msg) == ['INBOX']

    def test_rfc2047_quoted_display_name_with_embedded_addr_does_not_spoof(self) -> None:
        raw = b'To: =?utf-8?q?Quoted_=22Name=22_=3Cbob=40kernel.org=3E=2C_ci?= <real@example.com>\r\n\r\nBody'
        msg = make_msg(raw)
        spoofed = parse_rules([{'recipient': 'bob@kernel.org', 'labels': ['INBOX']}], 'test')
        real = parse_rules([{'recipient': 'real@example.com', 'labels': ['INBOX']}], 'test')

        assert evaluate_rules(spoofed, msg) == []
        assert evaluate_rules(real, msg) == ['INBOX']

    def test_negative_address_matchers(self) -> None:
        rules = parse_rules(
            [
                {
                    'recipient': '@example.com',
                    'not_recipient': ['bot@example.com', '@noreply.com'],
                    'not_from': '@bots.org',
                    'labels': ['INBOX'],
                }
            ],
            'test',
        )
        ok = make_msg(b'From: human@kernel.org\r\nTo: alice@example.com, bob@example.org\r\n\r\nBody')
        blocked_rcpt = make_msg(b'From: human@kernel.org\r\nTo: alice@example.com, bot@example.com\r\n\r\nBody')
        blocked_from = make_msg(b'From: ci@bots.org\r\nTo: alice@example.com\r\n\r\nBody')

        assert evaluate_rules(rules, ok) == ['INBOX']
        assert evaluate_rules(rules, blocked_rcpt) == []
        assert evaluate_rules(rules, blocked_from) == []

    @pytest.mark.parametrize(
        ('matcher', 'raw', 'expected'),
        [
            ('not_to', b'To: bot@example.com\r\n\r\nBody', []),
            ('not_to', b'Cc: bot@example.com\r\n\r\nBody', ['INBOX']),
            ('not_to', b'Resent-To: bot@example.com\r\n\r\nBody', []),
            ('not_cc', b'Cc: bot@example.com\r\n\r\nBody', []),
            ('not_cc', b'To: bot@example.com\r\n\r\nBody', ['INBOX']),
            ('not_cc', b'Resent-Cc: bot@example.com\r\n\r\nBody', []),
        ],
        ids=[
            'not-to-blocks-to',
            'not-to-ignores-cc',
            'not-to-blocks-resent',
            'not-cc-blocks-cc',
            'not-cc-ignores-to',
            'not-cc-blocks-resent',
        ],
    )
    def test_not_to_and_not_cc_check_only_their_headers(self, matcher: str, raw: bytes, expected: list[str]) -> None:
        """Every positive address matcher has a negative twin looking at the same headers."""
        rules = parse_rules([{matcher: 'bot@example.com', 'labels': ['INBOX']}], 'test')
        assert evaluate_rules(rules, make_msg(raw)) == expected


class TestSubjectAndHeaderMatching:
    """Subject regexes, header regexes, logical AND/OR combinations."""

    def test_subject_and_not_subject_with_encoded_and_folded_headers(self) -> None:
        rules = parse_rules(
            [
                {
                    'subject': [r'\[PATCH', r'\[GIT PULL\]'],
                    'not_subject': [r'\[RFC', r'\bWIP\b'],
                    'labels': ['Review'],
                }
            ],
            'test',
        )
        match = make_msg(b'Subject: =?utf-8?q?=5BPATCH_v2=5D?= input:\r\n  fix <bug@kernel.org>\r\n\r\nBody')
        excluded = make_msg(b'Subject: [RFC PATCH] input: test\r\n\r\nBody')
        no_subj = make_msg(b'From: a@b.com\r\n\r\nBody')

        assert evaluate_rules(rules, match) == ['Review']
        assert evaluate_rules(rules, excluded) == []
        assert evaluate_rules(rules, no_subj) == []

    def test_missing_subject_passes_not_subject_only_rule(self) -> None:
        rules = parse_rules([{'not_subject': r'\[WIP\]', 'labels': ['INBOX']}], 'test')
        assert evaluate_rules(rules, make_msg(b'From: a@b.com\r\n\r\nBody')) == ['INBOX']

    def test_header_table_and_multiple_instances(self) -> None:
        rules = parse_rules(
            [
                {
                    'header': {
                        'List-Id': r'<linux-input\.vger\.kernel\.org>',
                        'X-Tag': ['urgent', 'security'],
                    },
                    'labels': ['Urgent'],
                }
            ],
            'test',
        )
        msg = make_msg(b'list-id: <linux-input.vger.kernel.org>\r\nX-Tag: normal\r\nX-Tag: Security-Fix\r\n\r\nBody')
        missing_one = make_msg(b'List-Id: <linux-input.vger.kernel.org>\r\n\r\nBody')

        assert evaluate_rules(rules, msg) == ['Urgent']
        assert evaluate_rules(rules, missing_one) == []

    def test_multiple_matching_rules_preserve_order_and_deduplicate(self) -> None:
        rules = parse_rules(
            [
                {'recipient': 'alice@example.com', 'labels': ['INBOX', 'Direct']},
                {'subject': 'urgent', 'labels': ['Direct', 'UNREAD', 'Urgent']},
            ],
            'test',
        )
        msg = make_msg(b'To: alice@example.com\r\nSubject: Urgent patch\r\n\r\nBody')
        assert evaluate_rules(rules, msg) == ['INBOX', 'Direct', 'UNREAD', 'Urgent']
