# hermes-plus

Independent Python plugins for Hermes Agent. The first plugin connects a self-hosted agent to Linear issue conversations.

## Development status

The [Linear pilot](plugins/linear/README.md) connects a scheduled finding
to one issue, one authorized reply and a predefined public outcome. It is an
experimental integration. Use a disposable Hermes profile and a test issue.

Run the focused tests from the repository root with Python 3.14, SQLite and
`aiohttp` 3.14.5, as supplied by the Hermes Agent v1.0.2 Linux image.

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
The [Hermes adapter](plugins/linear/adapter.py) uses these receipts for
answer delivery. Automatic retention limits remain open.

## Linear sessions

The client uses a caller-owned HTTP session. Supply a current Linear agent
access token for each operation. Use a trusted issue ID when opening a session.
Check the app identity and the intended issue before publishing. Use only
explicit public summaries and questions. A text field cannot distinguish
private material from public material.

Read an existing conversation with the workspace ID, app user ID, session
ID, issue UUID and authorized human ID from a trusted binding. The client
checks each page against those IDs, ignores other senders and returns
prompts in chronological order from the latest authorized Stop onward.
Handle Stop before dispatching newer work. A read does not cancel a running
operation. Deduplicate activities across reads through the receipt store.

The [Linear session activities schema](https://github.com/linear/linear/blob/b797096f0d5a3a53c88e6203da9b657542e9d776/packages/sdk/src/schema.graphql#L631-L638)
specifies newest first when using `first`. The client requests creation order
and checks timestamps within and across pages before trusting a cutoff.

After reconciling all returned work, persist the newest processed prompt ID
for that exact binding and pass it as `reconciled` on the next poll. Never
advance past unresolved work. A default read covers up to 20 pages of 25
prompts. If that limit is exceeded, the client raises an error without
returning partial work. A caller can explicitly raise `page_limit` for recovery
after checking the available API budget. Keep the previous checkpoint until
recovery succeeds. The client never retries mutations automatically.
Reconcile uncertain writes against Linear before considering another attempt.
