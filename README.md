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

A consumer verifies the workspace, app, session and sender before claiming an
activity. Each Hermes profile needs its own private data directory. A successful
claim gives one caller permission to dispatch the activity. Keep database calls
off the gateway event loop.

If dispatch fails or a process exits, reconcile unresolved activity IDs against
the original session and any external effects. Settle a claim only after
verifying the outcome. A missing acknowledgement alone cannot tell you if an
action ran. The store retains IDs for replay protection and stores no prompt text.
Retention policy and integration with Hermes remain open.
