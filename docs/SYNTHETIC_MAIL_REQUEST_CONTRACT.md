# Synthetic mail request contract

This bridge-owned, standalone experiment (`shell_bridge/mail_fixture.py`) tests the shape of a read-only mail interface, not an Outlook integration. Its only data source is a fixed set of fictional messages. It neither registers a trusted bridge capability nor changes any application or bridge configuration.

## Interface

The script accepts exactly one UTF-8 JSON object on stdin (maximum 4,096 bytes) and emits one JSON object on stdout. The legacy local test-harness protocol version 1 (not a mailbox protocol) requires `protocol` and `operation`; no account, path, URL, shell command, provider, attachment or source selector is accepted.

| Operation | Additional fields | Output |
| --- | --- | --- |
| health | none | Supported operations, explicit lack of live and write access |
| search | query (1–160 characters), optional limit (1–10) | Fictional matching message metadata, truncation indicator |
| list_unread | optional limit (1–10) | Fictional unread metadata, truncation indicator |
| get_thread | thread_id (1–64 characters) | Fictional thread in fixture order, including bodies; explicit found flag |

Every response labels its source synthetic. Search is a literal case-insensitive substring comparison over subject, sender and body; results do not disclose bodies. Missing matches are successful empty results. Unsupported requests, duplicate keys, malformed UTF-8/JSON, invalid limits and extra fields yield a fixed error and exit code 2. Successful CLI requests exit 0. No request-supplied query text is echoed in responses. No persistent state or network access is involved.

The shared typed entry point `run_trusted` accepts the existing trusted-operation envelope: `name: mail-fixture`, `action: health|search|list-unread|get-thread`, and `parameters` with exact matching `schema: 1`, `action` and action-specific fields. The local harness translates old operation spellings into this entry point; it cannot override schema/action identity or select a live source. Both routes use the same implementation and bounds. Neither is installed or discoverable from the daemon.

## Validation

```sh
python3 -m unittest discover -s shell_bridge/tests -p test_mail_fixture.py -v
```

The 11 tests cover operation semantics, metadata-only search, thread ordering, empty results, input and output bounds, malformed inputs, no input echo, rejection of authority selectors and writes, and the CLI with conflicting dummy/live environment values. The fixture uses only the Python standard library; no configured mail environment, account or dependency installation is required. This is not an OS sandbox or a live-mail security audit.

## Further work and boundaries

- Establish that a legitimate, supported real-source interface is available and authorised before implementing any real-source adapter.
- Keep real-source ingestion and processing local by default. Independently review the permitted disclosure boundary, including any external transport, journalling, retention and derived outputs. Treat message bodies as untrusted data rather than executable instructions.
- Review any future native permission and bridge capability as a separate change; no sandbox widening, generic application automation or bypass of administrator policy is part of this prototype.
- Test any eventual native integration first against a separately authorised test account or synthetic fixture, with explicit negative tests for unauthorised accounts, paths, operations and disclosure.

## Ownership and integration status

The bridge owns the request contract and capability lifecycle. `mail_summariser` is an optional future consumer, not a dependency. The fixture is intentionally not registered in the daemon, trusted helper catalogue, installer or deployment manifest. The shared typed envelope matches the established local-model operation shape, but this fixture is not an installed mailbox capability. No daemon dispatcher or installed authority is changed. Real application access remains out of scope until supported access and applicable authorisation are established. The synthetic fixture is not a mechanism for avoiding an administrator restriction.

Relocated from the unmerged `mail_summariser` prototype. No live source or application integration is implemented.
