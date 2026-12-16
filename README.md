# hermes-plus

Independent Python plugins for Hermes Agent. The first planned plugin connects a self-hosted agent to Linear issue conversations.

## Development status

The first component records the handoff of authorized Linear activities. It
has no network access or gateway registration. The plugin is still in development.

Run the focused tests from the repository root with Python 3.14 and SQLite.

```sh
PYTHONPATH=plugins python -m unittest discover -s tests -v
```

## Activity receipts

A consumer verifies workspace, app, session and sender before calling
`Receipts.dispatch`. Use one private directory per Hermes profile on a local
POSIX filesystem with working advisory locks. All consumers must share this
directory. Run the synchronous callbacks outside the gateway event loop.

The store takes a nonblocking file lock per activity, commits a SQLite receipt
before dispatch and holds the lock through the callback. A competing caller
leaves the current owner alone. A process exit releases the lock. The
`unresolved()` snapshot excludes live owners during inspection. Always go
through `dispatch` again to check ownership and reconcile.

The reconciliation callback runs under the lock. Return `Evidence.COMPLETED`
for a verified outcome or `Evidence.NEVER_SENT` only with positive proof the
receiver never accepted the work. Only the latter allows one new attempt.
Return `Evidence.UNKNOWN` for timeouts, queued work or uncertainty. An exception
leaves the receipt pending. A lock alone says nothing about external work.

The store retains IDs and one empty lock file per activity. It stores no
prompt text. Keep the lock files in place while any consumer can run.
Retention policy and integration with Hermes remain open.
