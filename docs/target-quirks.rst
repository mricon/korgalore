Target Quirks
=============

Mail services do not always behave the way their documentation says, and
some behaviour is not documented at all. This page collects what we found
out about each kind of target, so that it does not have to be found out
again. Korgalore's code relies on these facts, so check this page before
you change how a target delivers mail.

Each entry says how we know it: from a test on a real account (with the
date), or from the code that works around it.

Gmail
-----

Importing the same Message-ID twice
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Gmail keeps one message per Message-ID. When korgalore imports a message
whose Message-ID is already in the mailbox, the API returns the ID of the
existing message and reports no error. Google does not document this.

* **The body is never replaced.** The first copy stays. A message that is
  sent again with changes needs a new Message-ID to show up in Gmail.
* **Labels are merged.** The labels of the new import are added to the
  existing message, and its old labels stay. So when a cross-posted
  message arrives again from a second list with the ``INBOX`` label, a
  message that you already archived comes back to your inbox.
* **The read state follows the latest import.** When the new import does
  not include ``UNREAD``, Gmail marks the message as read, even if it was
  unread before.

Korgalore's :ref:`conditional-delivery-rules` exist because of this: a
rule's labels are applied only when a message first arrives.

Tested on 2026-11-30 (three imports of one Message-ID, two different
bodies) and on 2026-12-05 (one import with ``[A, UNREAD]``, then one with
``[INBOX, B]``: the message ended up with ``A``, ``B`` and ``INBOX``, and
was marked read).

What korgalore's token can do
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Korgalore asks for the ``gmail.insert`` and ``gmail.labels`` scopes. With
these, it can import messages and manage labels, but it **cannot list,
search or read messages**. That means:

* It cannot check whether a Message-ID is already in the mailbox. That
  needs ``gmail.modify`` (or a scope that can read), so korgalore asks for
  ``gmail.modify`` when a target has :ref:`conditional-delivery-rules`.
* The answer to an import does not include the labels the message ended up
  with. To see the result of a test, look in the Gmail web interface.

Message dates
~~~~~~~~~~~~~

An import can only date a message by its ``Date:`` header or by the time
of the import. Gmail cannot use the ``Received:`` headers. See the Message
Dates section in :doc:`configuration` for how korgalore handles this.

Long HTML messages
~~~~~~~~~~~~~~~~~~

The Gmail web interface cuts off HTML bodies longer than about 102 KB and
shows a "View entire message" link instead. Korgalore splits digests into
parts of at most 90 KB so that each part shows in full (see
``DIGEST_PART_MAX`` in ``digest.py``).

JMAP
----

Every message needs a mailbox
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

RFC 8621 does not allow an email that is in no mailbox. So when a delivery
gives no ``labels``, korgalore imports the message into ``INBOX``. This
``INBOX`` is only for new messages: korgalore never adds it to a message
that is already in the account, or a message you archived would come back
to your inbox.

Message dates
~~~~~~~~~~~~~

If an import does not set ``receivedAt``, the server uses the latest
``Received:`` header. To use the time of import, korgalore has to send that
time itself (see ``JmapTarget.import_message``).

Searching by Message-ID
~~~~~~~~~~~~~~~~~~~~~~~

The ``header`` filter of ``Email/query`` finds the given text anywhere in
the header value, so it can also match part of a longer Message-ID.
Korgalore searches for the Message-ID with its angle brackets, which keeps
the match exact. If a message has a Message-ID without brackets (this is
malformed, but it happens), korgalore searches for it exactly as written.
Brackets that it added itself would never match.

Duplicates
~~~~~~~~~~

Whether ``Email/import`` refuses a message that the account already has
depends on the server. When it does, the server answers ``alreadyExists``
with the ID of the existing message. Korgalore cannot count on this, so it
looks for the Message-ID in the target mailboxes before it imports.

IMAP
----

Message dates
~~~~~~~~~~~~~

The server sets ``INTERNALDATE`` to the time of delivery unless the
``APPEND`` command gives a date. Clients such as the Gmail web interface
sort by this date, so korgalore gives one from the message headers. It
leaves the date out only when the time of delivery is what it wants
anyway: with ``message_date = 'import'``, or when no header has a usable
date (see ``ImapTarget.import_message``).

Searching by Message-ID
~~~~~~~~~~~~~~~~~~~~~~~

``SEARCH HEADER`` also matches part of the header value, and it compares
against the header as it was written. Korgalore handles Message-IDs the
same way as for JMAP (see above).

Maildir
-------

A maildir has no date of its own for a message. Korgalore sets the
modification time of the message file, and mail clients use that.

Testing a quirk yourself
------------------------

When you need to find out how a service behaves, a small throw-away test is
often quicker and more reliable than the documentation:

* Use a Message-ID that cannot belong to real mail, for example
  ``<korgalore-test-20261205224948@example.invalid>``, and the same kind of
  address for ``From:`` and ``To:``.
* Create your own test labels or folders, so you can see exactly what
  changed, and delete them afterwards.
* Use a new target object for each import, so that korgalore's own caches
  play no part.
* For Gmail, check the result in the web interface (see above for why).
  Delete the test message there when you are done.

Add what you find to this page, with the date of the test.
