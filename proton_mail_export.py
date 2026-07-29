#!/usr/bin/env python3
"""Restartable Proton Mail exporter using Proton Mail Bridge's IMAP service."""

from __future__ import annotations

import argparse
import base64
import contextlib
import datetime as dt
import email
import email.policy
import getpass
import hashlib
import imaplib
import logging
import os
import re
import socket
import sqlite3
import ssl
import sys
import tempfile
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Sequence


LOG = logging.getLogger("proton-export")
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 1143
ALL_MAIL_NAMES = {
    "all mail",
    "allmail",
    "all messages",
}
JUNK_NAMES = {"spam", "junk"}
TRASH_NAMES = {"trash", "deleted messages"}


def modified_utf7_encode(value: str) -> bytes:
    """Encode a Unicode mailbox name using IMAP modified UTF-7."""
    out: list[bytes] = []
    pending: list[str] = []

    def flush() -> None:
        if not pending:
            return
        encoded = base64.b64encode("".join(pending).encode("utf-16-be"))
        out.append(b"&" + encoded.rstrip(b"=").replace(b"/", b",") + b"-")
        pending.clear()

    for char in value:
        codepoint = ord(char)
        if 0x20 <= codepoint <= 0x7E:
            flush()
            out.append(b"&-" if char == "&" else char.encode("ascii"))
        else:
            pending.append(char)
    flush()
    return b"".join(out)


def modified_utf7_decode(value: bytes) -> str:
    """Decode an IMAP modified UTF-7 mailbox name."""
    result: list[str] = []
    index = 0
    while index < len(value):
        amp = value.find(b"&", index)
        if amp < 0:
            result.append(value[index:].decode("ascii", "replace"))
            break
        result.append(value[index:amp].decode("ascii", "replace"))
        end = value.find(b"-", amp)
        if end < 0:
            result.append(value[amp:].decode("ascii", "replace"))
            break
        token = value[amp + 1 : end]
        if not token:
            result.append("&")
        else:
            token = token.replace(b",", b"/")
            token += b"=" * ((4 - len(token) % 4) % 4)
            try:
                result.append(base64.b64decode(token).decode("utf-16-be"))
            except (ValueError, UnicodeDecodeError):
                result.append(value[amp : end + 1].decode("ascii", "replace"))
        index = end + 1
    return "".join(result)


def _parse_imap_string(value: bytes) -> tuple[bytes | None, bytes]:
    value = value.lstrip()
    if value.startswith(b"NIL"):
        return None, value[3:].lstrip()
    if value.startswith(b'"'):
        output = bytearray()
        escaped = False
        for index, byte in enumerate(value[1:], start=1):
            if escaped:
                output.append(byte)
                escaped = False
            elif byte == 0x5C:
                escaped = True
            elif byte == 0x22:
                return bytes(output), value[index + 1 :].lstrip()
            else:
                output.append(byte)
        raise ValueError(f"unterminated quoted IMAP string: {value!r}")
    token, _, remainder = value.partition(b" ")
    return token, remainder.lstrip()


@dataclass(frozen=True)
class Mailbox:
    wire_name: bytes
    display_name: str
    attributes: frozenset[str]

    @property
    def key(self) -> str:
        return base64.urlsafe_b64encode(self.wire_name).decode("ascii")


def parse_list_line(line: bytes) -> Mailbox:
    """Parse the common non-literal form of an IMAP LIST response."""
    match = re.match(rb"^\(([^)]*)\)\s+(.*)$", line)
    if not match:
        raise ValueError(f"unrecognized LIST response: {line!r}")
    attributes = frozenset(
        item.decode("ascii", "replace").casefold()
        for item in match.group(1).split()
    )
    _, remainder = _parse_imap_string(match.group(2))
    name, extra = _parse_imap_string(remainder)
    if name is None or extra:
        raise ValueError(f"unrecognized mailbox name in LIST response: {line!r}")
    return Mailbox(name, modified_utf7_decode(name), attributes)


def safe_component(value: str, limit: int = 64) -> str:
    normalized = re.sub(r"[^A-Za-z0-9._-]+", "_", value).strip("._")
    return (normalized or "mailbox")[:limit]


def normalize_message_id(value: str | None) -> str | None:
    if not value:
        return None
    value = re.sub(r"\s+", "", value).casefold()
    if value.startswith("<") and value.endswith(">"):
        value = value[1:-1]
    return value or None


def message_id_from_bytes(raw_headers: bytes) -> str | None:
    parsed = email.message_from_bytes(raw_headers, policy=email.policy.default)
    return normalize_message_id(parsed.get("Message-ID"))


def extract_fetch_literal(data: Sequence[object]) -> bytes:
    literals: list[bytes] = []
    for item in data:
        if isinstance(item, tuple) and len(item) >= 2 and isinstance(item[1], bytes):
            literals.append(item[1])
    if not literals:
        raise ValueError("IMAP FETCH response contained no message literal")
    return max(literals, key=len)


def atomic_write(path: Path, payload: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            prefix=f".{path.name}.",
            suffix=".tmp",
            dir=path.parent,
            delete=False,
        ) as handle:
            temp_path = Path(handle.name)
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, path)
        temp_path = None
        with contextlib.suppress(OSError):
            directory_fd = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
    finally:
        if temp_path is not None:
            with contextlib.suppress(FileNotFoundError):
                temp_path.unlink()


class ExportState:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.connection = sqlite3.connect(path)
        self.connection.execute("PRAGMA journal_mode=WAL")
        self.connection.execute("PRAGMA synchronous=FULL")
        self.connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS exported_items (
                server TEXT NOT NULL,
                account TEXT NOT NULL,
                mailbox_key TEXT NOT NULL,
                mailbox_name TEXT NOT NULL,
                uidvalidity INTEGER NOT NULL,
                uid INTEGER NOT NULL,
                message_id TEXT,
                relative_path TEXT NOT NULL,
                byte_count INTEGER NOT NULL,
                sha256 TEXT,
                deduplicated INTEGER NOT NULL DEFAULT 0,
                completed_at TEXT NOT NULL,
                PRIMARY KEY (server, account, mailbox_key, uidvalidity, uid)
            );
            CREATE INDEX IF NOT EXISTS exported_message_ids
                ON exported_items(server, account, message_id)
                WHERE message_id IS NOT NULL;
            """
        )
        self.connection.commit()

    def close(self) -> None:
        self.connection.close()

    def completed_path(
        self,
        identity: tuple[str, str, str, int, int],
        output_dir: Path,
    ) -> Path | None:
        row = self.connection.execute(
            """
            SELECT relative_path FROM exported_items
            WHERE server=? AND account=? AND mailbox_key=?
              AND uidvalidity=? AND uid=?
            """,
            identity,
        ).fetchone()
        if not row:
            return None
        candidate = output_dir / row[0]
        if candidate.is_file():
            return candidate
        LOG.warning("Checkpoint exists but file is missing; re-downloading %s", candidate)
        self.connection.execute(
            """
            DELETE FROM exported_items
            WHERE server=? AND account=? AND mailbox_key=?
              AND uidvalidity=? AND uid=?
            """,
            identity,
        )
        self.connection.commit()
        return None

    def message_id_path(
        self,
        server: str,
        account: str,
        message_id: str,
        output_dir: Path,
    ) -> Path | None:
        rows = self.connection.execute(
            """
            SELECT relative_path FROM exported_items
            WHERE server=? AND account=? AND message_id=?
            ORDER BY deduplicated ASC, completed_at ASC
            """,
            (server, account, message_id),
        ).fetchall()
        for (relative_path,) in rows:
            candidate = output_dir / relative_path
            if candidate.is_file():
                return candidate
        return None

    def mark_completed(
        self,
        *,
        identity: tuple[str, str, str, int, int],
        mailbox_name: str,
        message_id: str | None,
        relative_path: str,
        byte_count: int,
        sha256: str | None,
        deduplicated: bool,
    ) -> None:
        self.connection.execute(
            """
            INSERT OR REPLACE INTO exported_items (
                server, account, mailbox_key, uidvalidity, uid,
                mailbox_name, message_id, relative_path, byte_count,
                sha256, deduplicated, completed_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                *identity,
                mailbox_name,
                message_id,
                relative_path,
                byte_count,
                sha256,
                int(deduplicated),
                dt.datetime.now(dt.timezone.utc).isoformat(),
            ),
        )
        self.connection.commit()


@dataclass
class Settings:
    host: str
    port: int
    username: str
    password: str
    security: str
    verify_tls: bool
    timeout: float
    output_dir: Path
    state_path: Path
    batch_size: int
    retries: int
    retry_delay: float

    @property
    def server_key(self) -> str:
        return f"{self.security}://{self.host}:{self.port}"

    @property
    def account_key(self) -> str:
        return hashlib.sha256(
            f"{self.server_key}\0{self.username}".encode("utf-8")
        ).hexdigest()


def tls_context(verify: bool) -> ssl.SSLContext:
    if verify:
        return ssl.create_default_context()
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    return context


def connect(settings: Settings) -> imaplib.IMAP4:
    LOG.debug("Connecting to %s", settings.server_key)
    if settings.security == "ssl":
        client: imaplib.IMAP4 = imaplib.IMAP4_SSL(
            settings.host,
            settings.port,
            ssl_context=tls_context(settings.verify_tls),
            timeout=settings.timeout,
        )
    else:
        client = imaplib.IMAP4(settings.host, settings.port, timeout=settings.timeout)
        if settings.security == "starttls":
            status, _ = client.starttls(ssl_context=tls_context(settings.verify_tls))
            if status != "OK":
                raise RuntimeError("Bridge refused STARTTLS")
    status, _ = client.login(settings.username, settings.password)
    if status != "OK":
        raise RuntimeError("Bridge login failed")
    return client


def logout(client: imaplib.IMAP4 | None) -> None:
    if client is not None:
        with contextlib.suppress(Exception):
            client.logout()


def list_mailboxes(client: imaplib.IMAP4) -> list[Mailbox]:
    status, data = client.list("", "*")
    if status != "OK":
        raise RuntimeError("Could not list Bridge mailboxes")
    mailboxes: list[Mailbox] = []
    for item in data:
        if item is None:
            continue
        if isinstance(item, tuple):
            item = b"".join(part for part in item if isinstance(part, bytes))
        if not isinstance(item, bytes):
            continue
        try:
            mailboxes.append(parse_list_line(item))
        except ValueError as exc:
            LOG.warning("%s", exc)
    if not mailboxes:
        raise RuntimeError("Bridge returned no parseable mailboxes")
    return mailboxes


def selectable(mailbox: Mailbox) -> bool:
    return "\\noselect" not in mailbox.attributes


def resolve_mailboxes(
    available: Sequence[Mailbox],
    requested: Sequence[str],
    all_mailboxes: bool,
) -> list[Mailbox]:
    if all_mailboxes:
        selected = [mailbox for mailbox in available if selectable(mailbox)]
        if not selected:
            raise RuntimeError("No selectable mailboxes found")
        return selected

    if requested:
        selected: list[Mailbox] = []
        for wanted in requested:
            match = next(
                (
                    mailbox
                    for mailbox in available
                    if mailbox.display_name.casefold() == wanted.casefold()
                ),
                None,
            )
            if match is None:
                encoded = modified_utf7_encode(wanted)
                match = Mailbox(encoded, wanted, frozenset())
            if match not in selected:
                selected.append(match)
        return selected

    def detect(special_use: str, names: set[str]) -> Mailbox | None:
        return next(
            (
                mailbox
                for mailbox in available
                if selectable(mailbox) and special_use in mailbox.attributes
            ),
            None,
        ) or next(
            (
                mailbox
                for mailbox in available
                if selectable(mailbox)
                and mailbox.display_name.casefold().strip() in names
            ),
            None,
        )

    all_mail = detect("\\all", ALL_MAIL_NAMES)
    if all_mail:
        selected = [all_mail]
        for mailbox in (
            detect("\\junk", JUNK_NAMES),
            detect("\\trash", TRASH_NAMES),
        ):
            if mailbox is not None and mailbox not in selected:
                selected.append(mailbox)
        return selected
    names = ", ".join(mailbox.display_name for mailbox in available if selectable(mailbox))
    raise RuntimeError(
        "Could not auto-detect an All Mail mailbox. "
        f"Use --mailbox NAME or --all-mailboxes. Available: {names}"
    )


def quote_imap_mailbox(wire_name: bytes) -> bytes:
    return b'"' + wire_name.replace(b"\\", b"\\\\").replace(b'"', b'\\"') + b'"'


def select_readonly(client: imaplib.IMAP4, mailbox: Mailbox) -> tuple[int, int]:
    status, data = client.select(quote_imap_mailbox(mailbox.wire_name), readonly=True)
    if status != "OK":
        raise RuntimeError(f"Could not select mailbox {mailbox.display_name!r}")
    count = int(data[0]) if data and data[0] else 0
    _, uid_data = client.response("UIDVALIDITY")
    if not uid_data or not uid_data[0]:
        raise RuntimeError(f"No UIDVALIDITY returned for {mailbox.display_name!r}")
    match = re.search(rb"\d+", uid_data[0])
    if not match:
        raise RuntimeError(f"Invalid UIDVALIDITY for {mailbox.display_name!r}")
    return count, int(match.group())


def search_uids(client: imaplib.IMAP4) -> list[int]:
    status, data = client.uid("SEARCH", None, "ALL")
    if status != "OK":
        raise RuntimeError("UID SEARCH ALL failed")
    if not data or not data[0]:
        return []
    return [int(value) for value in data[0].split()]


class MailboxSession:
    def __init__(self, settings: Settings, mailbox: Mailbox) -> None:
        self.settings = settings
        self.mailbox = mailbox
        self.client: imaplib.IMAP4 | None = None
        self.uidvalidity: int | None = None

    def open(self, expected_uidvalidity: int | None = None) -> int:
        logout(self.client)
        self.client = connect(self.settings)
        _, current = select_readonly(self.client, self.mailbox)
        if expected_uidvalidity is not None and current != expected_uidvalidity:
            logout(self.client)
            self.client = None
            raise RuntimeError(
                f"UIDVALIDITY changed for {self.mailbox.display_name!r}: "
                f"{expected_uidvalidity} -> {current}"
            )
        self.uidvalidity = current
        return current

    def close(self) -> None:
        logout(self.client)
        self.client = None

    def fetch(self, uid: int, query: str) -> bytes:
        if self.client is None:
            raise RuntimeError("mailbox session is not connected")
        status, data = self.client.uid("FETCH", str(uid), query)
        if status != "OK":
            raise RuntimeError(f"UID FETCH {uid} failed")
        return extract_fetch_literal(data)

    def with_retry(self, uid: int, query: str) -> bytes:
        last_error: Exception | None = None
        for attempt in range(self.settings.retries + 1):
            try:
                return self.fetch(uid, query)
            except (imaplib.IMAP4.error, imaplib.IMAP4.abort, OSError, EOFError, RuntimeError) as exc:
                last_error = exc
                if attempt >= self.settings.retries:
                    break
                delay = self.settings.retry_delay * (2**attempt)
                LOG.warning(
                    "UID %d failed (%s); reconnecting in %.1fs (%d/%d)",
                    uid,
                    exc,
                    delay,
                    attempt + 1,
                    self.settings.retries,
                )
                time.sleep(delay)
                self.open(expected_uidvalidity=self.uidvalidity)
        assert last_error is not None
        raise last_error


def relative_output_path(
    settings: Settings,
    mailbox: Mailbox,
    uidvalidity: int,
    uid: int,
) -> Path:
    mailbox_hash = hashlib.sha256(mailbox.wire_name).hexdigest()[:10]
    identity_hash = hashlib.sha256(
        f"{settings.server_key}\0{settings.account_key}\0{mailbox.key}\0"
        f"{uidvalidity}\0{uid}".encode("utf-8")
    ).hexdigest()[:16]
    directory = f"{safe_component(mailbox.display_name)}-{mailbox_hash}"
    return Path(directory) / f"{uidvalidity}-{uid}-{identity_hash}.eml"


def export_mailbox(
    settings: Settings,
    state: ExportState,
    mailbox: Mailbox,
) -> tuple[int, int, int, int]:
    session = MailboxSession(settings, mailbox)
    completed = skipped = deduplicated = failed = 0
    try:
        uidvalidity = session.open()
        assert session.client is not None
        uids = search_uids(session.client)
        LOG.info(
            "Mailbox %s: %d messages (UIDVALIDITY %d)",
            mailbox.display_name,
            len(uids),
            uidvalidity,
        )
        for offset in range(0, len(uids), settings.batch_size):
            for uid in uids[offset : offset + settings.batch_size]:
                identity = (
                    settings.server_key,
                    settings.account_key,
                    mailbox.key,
                    uidvalidity,
                    uid,
                )
                if state.completed_path(identity, settings.output_dir):
                    skipped += 1
                    continue
                try:
                    headers = session.with_retry(
                        uid, "(BODY.PEEK[HEADER.FIELDS (MESSAGE-ID)])"
                    )
                    message_id = message_id_from_bytes(headers)
                    if message_id:
                        existing = state.message_id_path(
                            settings.server_key,
                            settings.account_key,
                            message_id,
                            settings.output_dir,
                        )
                        if existing:
                            relative = existing.relative_to(settings.output_dir)
                            state.mark_completed(
                                identity=identity,
                                mailbox_name=mailbox.display_name,
                                message_id=message_id,
                                relative_path=str(relative),
                                byte_count=existing.stat().st_size,
                                sha256=None,
                                deduplicated=True,
                            )
                            deduplicated += 1
                            continue

                    raw_message = session.with_retry(uid, "(BODY.PEEK[])")
                    if not message_id:
                        message_id = message_id_from_bytes(raw_message)
                    relative = relative_output_path(
                        settings, mailbox, uidvalidity, uid
                    )
                    destination = settings.output_dir / relative
                    digest = hashlib.sha256(raw_message).hexdigest()
                    atomic_write(destination, raw_message)
                    state.mark_completed(
                        identity=identity,
                        mailbox_name=mailbox.display_name,
                        message_id=message_id,
                        relative_path=str(relative),
                        byte_count=len(raw_message),
                        sha256=digest,
                        deduplicated=False,
                    )
                    completed += 1
                    total = completed + skipped + deduplicated + failed
                    if total % settings.batch_size == 0:
                        LOG.info(
                            "%s: processed %d/%d (new %d, prior %d, duplicates %d, failed %d)",
                            mailbox.display_name,
                            total,
                            len(uids),
                            completed,
                            skipped,
                            deduplicated,
                            failed,
                        )
                except Exception as exc:
                    failed += 1
                    LOG.error(
                        "Mailbox %s UID %d remains incomplete after retries: %s",
                        mailbox.display_name,
                        uid,
                        exc,
                    )
        return completed, skipped, deduplicated, failed
    finally:
        session.close()


def env(name: str, default: str | None = None) -> str | None:
    return os.environ.get(f"PROTON_EXPORT_{name}", default)


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Export complete RFC822 messages from Proton Mail through a locally "
            "running Proton Mail Bridge."
        )
    )
    parser.add_argument("--host", default=env("HOST", DEFAULT_HOST))
    parser.add_argument("--port", type=int, default=int(env("PORT", str(DEFAULT_PORT))))
    parser.add_argument("--username", default=env("USERNAME"))
    parser.add_argument("--password", default=env("PASSWORD"))
    parser.add_argument(
        "--security",
        choices=("starttls", "ssl", "plain"),
        default=env("SECURITY", "starttls"),
        help="IMAP transport (default: starttls)",
    )
    security_alias = parser.add_mutually_exclusive_group()
    security_alias.add_argument(
        "--ssl",
        action="store_true",
        help="Alias for --security ssl",
    )
    security_alias.add_argument(
        "--no-ssl",
        action="store_true",
        help="Alias for --security plain (not recommended)",
    )
    parser.add_argument(
        "--verify-tls",
        action=argparse.BooleanOptionalAction,
        default=env("VERIFY_TLS", "false").casefold() in {"1", "true", "yes"},
        help="Verify the Bridge TLS certificate (default: off for Bridge's local certificate)",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=Path(env("OUTPUT_DIR", "./proton-mail-export")),
    )
    parser.add_argument(
        "--state-path",
        type=Path,
        default=None,
        help="SQLite checkpoint path (default: OUTPUT_DIR/.proton-export.sqlite3)",
    )
    parser.add_argument(
        "--mailbox",
        action="append",
        default=[],
        help="Mailbox to export; repeat for more than one (default: auto-detect All Mail, Spam, and Trash)",
    )
    parser.add_argument(
        "--all-mailboxes",
        action="store_true",
        help="Export every selectable mailbox; duplicate Message-IDs share one .eml",
    )
    parser.add_argument(
        "--batch-size",
        type=int,
        default=int(env("BATCH_SIZE", "100")),
        help="Progress/checkpoint reporting batch size (default: 100)",
    )
    parser.add_argument(
        "--retries",
        type=int,
        default=int(env("RETRIES", "4")),
        help="Retries per IMAP operation (default: 4)",
    )
    parser.add_argument(
        "--retry-delay",
        type=float,
        default=float(env("RETRY_DELAY", "1.0")),
        help="Initial retry delay in seconds; exponential backoff (default: 1)",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=float(env("TIMEOUT", "60")),
        help="Socket timeout in seconds (default: 60)",
    )
    parser.add_argument("-v", "--verbose", action="count", default=0)
    args = parser.parse_args(argv)
    if args.ssl:
        args.security = "ssl"
    elif args.no_ssl:
        args.security = "plain"
    if args.all_mailboxes and args.mailbox:
        parser.error("--all-mailboxes cannot be combined with --mailbox")
    if args.batch_size < 1:
        parser.error("--batch-size must be at least 1")
    if args.retries < 0:
        parser.error("--retries cannot be negative")
    if args.retry_delay < 0 or args.timeout <= 0:
        parser.error("--retry-delay must be nonnegative and --timeout must be positive")
    return args


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )
    if not args.username:
        LOG.error(
            "Bridge username is required; use --username or PROTON_EXPORT_USERNAME"
        )
        return 2
    password = args.password
    if password is None:
        if not sys.stdin.isatty():
            LOG.error(
                "Bridge password is required; use --password or PROTON_EXPORT_PASSWORD"
            )
            return 2
        password = getpass.getpass("Proton Bridge password: ")

    output_dir = args.output_dir.expanduser().resolve()
    state_path = (
        args.state_path.expanduser().resolve()
        if args.state_path
        else output_dir / ".proton-export.sqlite3"
    )
    output_dir.mkdir(parents=True, exist_ok=True)
    settings = Settings(
        host=args.host,
        port=args.port,
        username=args.username,
        password=password,
        security=args.security,
        verify_tls=args.verify_tls,
        timeout=args.timeout,
        output_dir=output_dir,
        state_path=state_path,
        batch_size=args.batch_size,
        retries=args.retries,
        retry_delay=args.retry_delay,
    )
    LOG.info(
        "Export destination: %s (checkpoint: %s)",
        settings.output_dir,
        settings.state_path,
    )
    if settings.security == "plain":
        LOG.warning("Using unencrypted IMAP; only use this with trusted localhost Bridge")

    client: imaplib.IMAP4 | None = None
    state: ExportState | None = None
    try:
        client = connect(settings)
        available = list_mailboxes(client)
        selected = resolve_mailboxes(available, args.mailbox, args.all_mailboxes)
        logout(client)
        client = None
        LOG.info("Selected mailbox(es): %s", ", ".join(m.display_name for m in selected))

        state = ExportState(settings.state_path)
        totals = [0, 0, 0, 0]
        mailbox_failures = 0
        for mailbox in selected:
            try:
                result = export_mailbox(settings, state, mailbox)
                totals = [left + right for left, right in zip(totals, result)]
            except Exception as exc:
                mailbox_failures += 1
                LOG.exception("Mailbox %s could not be completed: %s", mailbox.display_name, exc)
        LOG.info(
            "Finished: %d new, %d already complete, %d duplicate references, "
            "%d message failures, %d mailbox failures",
            totals[0],
            totals[1],
            totals[2],
            totals[3],
            mailbox_failures,
        )
        return 1 if totals[3] or mailbox_failures else 0
    except KeyboardInterrupt:
        LOG.warning("Interrupted; completed messages are checkpointed and restartable")
        return 130
    except (imaplib.IMAP4.error, imaplib.IMAP4.abort, OSError, RuntimeError) as exc:
        LOG.error("Export failed: %s", exc)
        return 1
    finally:
        logout(client)
        if state is not None:
            state.close()


if __name__ == "__main__":
    raise SystemExit(main())
