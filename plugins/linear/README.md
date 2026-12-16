# Linear session pilot

This pilot handles one scheduled finding in a disposable Hermes profile.
A trusted scheduled job requests a conversation. Linear shows a plan and a
question on a preselected issue. The designated human's answer opens a private
Hermes turn. The agent can confirm a predefined public outcome. The plugin
never forwards ordinary model output, tool results or pairing notices.

## Try it in isolation

The development target is Hermes Agent v1.0.2 on Linux with Python 3.14,
SQLite and aiohttp 3.14.5. There is no qualified live release. From the
repository root, run `make installed` with a Linux Docker engine. The driver
copies the working plugin into temporary profiles, uses loopback HTTP and
substitutes a model response. It needs no credentials or external network
after the image download. Run `make consumer` for the committed archive.
See the [design and recovery notes](DESIGN.md).

## Configure a test profile

Copy this directory as `plugins/linear` beneath a fresh Hermes home. Set
`LINEAR_AGENT_TOKEN` through the profile's secret provider to a short-lived
agent bearer token with access to the test issue. Set
`LINEARSESSIONS_ALLOWED_USERS` to the operator's Linear user UUID alone.
The pilot does not mint or refresh tokens. Keep credentials out of source,
prompts and configuration files.

Merge the following settings into the profile. Replace all four identifiers
with UUIDs. Use the app user's ID, distinct from the OAuth client ID. Review
each public string before enabling the platform.

```yaml
plugins:
  enabled: [linear]
  entries:
    linear:
      settings:
        workspace: workspace-uuid
        app: app-user-uuid
        issue: issue-uuid
        operator: human-user-uuid
        plan: Confirm the test sample
        question: Which sample should I check?
        outcome: I verified the requested sample.
platforms:
  linearsessions:
    enabled: true
    typing_indicator: false
    gateway_restart_notification: false
platform_toolsets:
  cron: [linear-start]
  linearsessions: [linear-confirm]
```

Give the scheduled job only the tools it needs. Any cron turn with access to
`linear_session_start` can request this one conversation. Use a harmless
read-only task with an independently checkable outcome. The reply turn must
call `linear_session_confirm` only after verifying the stated result. Hermes
supplies the platform, chat, user and message identity. Both tools report local
acceptance only. The plugin cannot independently verify an agent's judgment.

## Operation and recovery

Run one gateway per profile on a local POSIX filesystem. No Linear call occurs
until the scheduled tool queues a request. Polling waits 30 seconds between
reads for a reply and five seconds during active work. The whole request expires
after 24 hours. Once a prompt arrives, the agent has at most 15 minutes to
confirm. Both deadlines survive a restart. Expiry or a settings change stops
polling, records `needs_review` and emits a warning. Check the provider and
local work before intervening. Expiry cannot terminate external tasks.
A fresh adapter or changed token requires a new actor and issue check.
A missing credential or failed recheck during work places it under manual
review. While waiting for an answer, a missing credential pauses requests.
Polling can resume when the credential returns within the deadline.
Incomplete verification reads before work starts back off. A confirmed identity mismatch or
archived issue ends the request before session creation.

A Stop requests local cancellation. During an active turn, losing the
original answer, receiving multiple answers, a settings change or an expired
deadline also triggers a cancellation request before polling ends.
Cancellation requests cannot reverse a completed action or prevent a write
already in flight. A Stop, a changed answer or multiple replies can leave the
issue needing human attention. The pilot does not accept delegation.

The pilot consumes a scheduled request before creating the session. Losing
the run record cannot make that request eligible again. A missing answer
fingerprint blocks confirmation. The adapter can restore that fingerprint
from its original handoff or a saved confirmation only when all other fields
match, the pending receipt still exists, and fresh Linear reads verify the
actor, issue and unchanged answer. Recovery never dispatches a second turn.
A confirmed outcome still represents the agent's attestation.

After an unresolved write or handoff, inspect Linear and the Hermes turn
before acting. The stored phase and IDs live in the plugin's profile data
alongside the receipts. A pending receipt alone never licenses a retry.
Keep the same profile for recovery. If the outcome is uncertain, reconcile
manually and keep the state for inspection. Use a fresh profile and issue for
another experiment. To retire the pilot, disable the scheduled job, platform
and plugin, restart the gateway and revoke the temporary token.
