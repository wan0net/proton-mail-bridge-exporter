# Restartable Proton Mail export

`proton_mail_export.py` connects only to the local IMAP service exposed by
Proton Mail Bridge. It opens mailboxes read-only and writes each complete
RFC822 message to a collision-resistant `.eml` file. A SQLite checkpoint tracks
the server, Bridge account, mailbox, UIDVALIDITY, and UID, so rerunning the same
command safely resumes an interrupted export.

## Before running

1. Install, sign into, and leave Proton Mail Bridge running.
2. In Bridge, open **Mailbox details** and note the Bridge-generated IMAP
   username, password, port, and security mode. These are Bridge credentials,
   not the password used to sign in to Proton Mail.
3. Use a destination with enough space for the entire mailbox.

The default connection is `STARTTLS` on `127.0.0.1:1143`. Bridge normally uses a
local certificate, so certificate verification is off by default while the
connection remains encrypted on localhost. Use `--verify-tls` only if the local
Bridge certificate is trusted by Python.

## Run it

Pass the username and enter the password at the prompt:

```sh
python3 proton_mail_export.py \
  --username 'BRIDGE_USERNAME' \
  --output-dir '/path/to/proton-export'
```

By default, the script auto-selects the detected `All Mail` mailbox plus
selectable `Spam` and `Trash` mailboxes (which may appear as `Junk` or
`Deleted Messages`). Proton's `All Mail` can exclude Spam and Trash depending
on the account's Proton setting, so including them ensures the default export
covers those messages too. Existing normalized `Message-ID` deduplication
prevents duplicate `.eml` files when a message appears in multiple selected
mailboxes. If Bridge uses a different All Mail name, specify it:

```sh
python3 proton_mail_export.py \
  --username 'BRIDGE_USERNAME' \
  --mailbox 'All Mail' \
  --output-dir '/path/to/proton-export'
```

To export every selectable mailbox, use `--all-mailboxes`. Messages with the
same normalized `Message-ID` in more than one mailbox point to a single `.eml`
file in the checkpoint instead of being stored repeatedly.

```sh
python3 proton_mail_export.py \
  --username 'BRIDGE_USERNAME' \
  --all-mailboxes \
  --output-dir '/path/to/proton-export'
```

If Bridge is configured for implicit TLS instead:

```sh
python3 proton_mail_export.py --ssl --port 1993 --username 'BRIDGE_USERNAME'
```

`--no-ssl` enables plain localhost IMAP when explicitly required. It is not
recommended. Run `python3 proton_mail_export.py --help` for all flags, including
`--state-path`, `--batch-size`, `--retries`, and `--retry-delay`.

Configuration can also come from environment variables:

- `PROTON_EXPORT_HOST`, `PROTON_EXPORT_PORT`
- `PROTON_EXPORT_USERNAME`, `PROTON_EXPORT_PASSWORD`
- `PROTON_EXPORT_SECURITY` (`starttls`, `ssl`, or `plain`)
- `PROTON_EXPORT_OUTPUT_DIR`, `PROTON_EXPORT_VERIFY_TLS`
- `PROTON_EXPORT_BATCH_SIZE`, `PROTON_EXPORT_RETRIES`,
  `PROTON_EXPORT_RETRY_DELAY`, `PROTON_EXPORT_TIMEOUT`

Avoid putting the Bridge password directly on the command line on shared
systems, because process listings and shell history may expose it. The prompt
or a protected environment source is safer.

## Restart and integrity behavior

The default state file is
`OUTPUT_DIR/.proton-export.sqlite3`. After each `.eml` is flushed to disk and
atomically renamed into place, its identity is committed to SQLite. If the
process stops, run the same command again; already-complete files are skipped.
If a checkpointed file was removed, it is downloaded again. A UIDVALIDITY
change is treated as a different mailbox generation, preventing stale UIDs
from being mistaken for completed messages.

The script never deletes, moves, flags, or marks server mail as read: it selects
mailboxes read-only and fetches with `BODY.PEEK`. It returns a nonzero exit code
if any message or mailbox remains incomplete after retries.

## Offline checks

No Proton account is needed to run the included tests:

```sh
python3 -m unittest -v
python3 -m py_compile proton_mail_export.py
```

## License

This project is licensed under the [BSD 3-Clause License](LICENSE).
