import sqlite3
import tempfile
import unittest
from pathlib import Path

import proton_mail_export as exporter


class RecordingIMAP:
    def __init__(self):
        self.select_calls = []

    def select(self, mailbox, readonly=False):
        self.select_calls.append((mailbox, readonly))
        return "OK", [b"7"]

    def response(self, name):
        if name == "UIDVALIDITY":
            return "OK", [b"123"]
        raise AssertionError(f"Unexpected response request: {name}")


class SelectReadonlyTests(unittest.TestCase):
    def assert_selected_as(self, wire_name, expected):
        client = RecordingIMAP()
        mailbox = exporter.Mailbox(wire_name, "display name", frozenset())

        self.assertEqual(exporter.select_readonly(client, mailbox), (7, 123))
        self.assertEqual(client.select_calls, [(expected, True)])

    def test_quotes_mailbox_name_containing_spaces(self):
        self.assert_selected_as(b"All Mail", b'"All Mail"')

    def test_escapes_double_quote_and_backslash_inside_quoted_name(self):
        wire_name = b'Projects "Active" \\ 2026'
        expected = b'"Projects \\"Active\\" \\\\ 2026"'
        self.assert_selected_as(wire_name, expected)

    def test_preserves_modified_utf7_bytes_inside_quotes(self):
        wire_name = exporter.modified_utf7_encode("Envoyés Mail")
        self.assert_selected_as(wire_name, b'"' + wire_name + b'"')


class EncodingTests(unittest.TestCase):
    def test_modified_utf7_round_trip(self):
        for value in ("All Mail", "Envoyés", "日本語 & Stuff", "&"):
            self.assertEqual(
                exporter.modified_utf7_decode(exporter.modified_utf7_encode(value)),
                value,
            )

    def test_list_parser(self):
        mailbox = exporter.parse_list_line(
            b'(\\HasNoChildren \\All) "/" "All Mail"'
        )
        self.assertEqual(mailbox.display_name, "All Mail")
        self.assertIn("\\all", mailbox.attributes)

    def test_default_selects_all_mail_junk_and_trash_by_special_use(self):
        inbox = exporter.Mailbox(b"INBOX", "INBOX", frozenset())
        all_mail = exporter.Mailbox(
            b"All Mail", "All Mail", frozenset({"\\all"})
        )
        junk = exporter.Mailbox(
            b"Unwanted", "Unwanted", frozenset({"\\junk"})
        )
        trash = exporter.Mailbox(
            b"Bin", "Bin", frozenset({"\\trash"})
        )
        self.assertEqual(
            exporter.resolve_mailboxes(
                [inbox, all_mail, junk, trash], [], False
            ),
            [all_mail, junk, trash],
        )

    def test_default_selects_all_mail_spam_and_trash_by_name(self):
        all_mail = exporter.Mailbox(
            b"All Messages", "All Messages", frozenset()
        )
        spam = exporter.Mailbox(b"Spam", "Spam", frozenset())
        trash = exporter.Mailbox(
            b"Deleted Messages", "Deleted Messages", frozenset()
        )
        self.assertEqual(
            exporter.resolve_mailboxes([all_mail, spam, trash], [], False),
            [all_mail, spam, trash],
        )

    def test_default_selection_does_not_duplicate_mailboxes(self):
        all_mail = exporter.Mailbox(
            b"All Mail", "All Mail", frozenset({"\\all"})
        )
        junk_and_trash = exporter.Mailbox(
            b"Discarded", "Discarded", frozenset({"\\junk", "\\trash"})
        )
        self.assertEqual(
            exporter.resolve_mailboxes([all_mail, junk_and_trash], [], False),
            [all_mail, junk_and_trash],
        )

    def test_archive_is_not_an_all_mail_fallback(self):
        archive = exporter.Mailbox(b"Archive", "Archive", frozenset())
        with self.assertRaisesRegex(
            RuntimeError, "Could not auto-detect an All Mail mailbox"
        ):
            exporter.resolve_mailboxes([archive], [], False)

    def test_default_ignores_unselectable_special_mailboxes(self):
        all_mail = exporter.Mailbox(
            b"All Mail", "All Mail", frozenset({"\\all"})
        )
        spam = exporter.Mailbox(
            b"Spam", "Spam", frozenset({"\\noselect"})
        )
        self.assertEqual(
            exporter.resolve_mailboxes([all_mail, spam], [], False),
            [all_mail],
        )


class StateTests(unittest.TestCase):
    def test_checkpoint_is_valid_only_while_file_exists(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            state = exporter.ExportState(root / "state.sqlite3")
            identity = ("server", "account", "mailbox", 12, 34)
            message_path = root / "Inbox" / "12-34.eml"
            exporter.atomic_write(message_path, b"Subject: hello\r\n\r\nBody")
            state.mark_completed(
                identity=identity,
                mailbox_name="Inbox",
                message_id="id@example.test",
                relative_path="Inbox/12-34.eml",
                byte_count=28,
                sha256="abc",
                deduplicated=False,
            )
            self.assertEqual(state.completed_path(identity, root), message_path)
            message_path.unlink()
            self.assertIsNone(state.completed_path(identity, root))
            count = state.connection.execute(
                "SELECT COUNT(*) FROM exported_items"
            ).fetchone()[0]
            self.assertEqual(count, 0)
            state.close()

    def test_message_id_dedup_path(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            state = exporter.ExportState(root / "state.sqlite3")
            target = root / "All_Mail" / "1.eml"
            exporter.atomic_write(target, b"Message-ID: <A@B>\r\n\r\n")
            state.mark_completed(
                identity=("server", "account", "all", 1, 1),
                mailbox_name="All Mail",
                message_id="a@b",
                relative_path="All_Mail/1.eml",
                byte_count=23,
                sha256="abc",
                deduplicated=False,
            )
            self.assertEqual(
                state.message_id_path("server", "account", "a@b", root),
                target,
            )
            state.close()


if __name__ == "__main__":
    unittest.main()
