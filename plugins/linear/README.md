# Linear issue sessions

An agent working on an existing issue can publish its own plan, progress
and result. Use a disposable profile and simulated provider during development.

## Try it in isolation

The development target is Hermes Agent v1.0.2 on Linux with Python 3.14,
SQLite and aiohttp 3.14.5. There is no qualified live release. From the
repository root, run `make installed` with a Linux Docker engine. The driver
copies the working plugin into temporary profiles, uses loopback HTTP and
substitutes a model response. It needs no credentials or external network
after the image download. Run `make consumer` for the committed archive.
See the [design and recovery notes](DESIGN.md).

## Agent-led work

The installed tests use these settings with synthetic identities. The host
also needs the `linear-work` toolset on the originating platform and a scoped
`LINEAR_AGENT_TOKEN` for the Linear app user. Use a dedicated profile.

```yaml
plugins:
  enabled: [linear]
  entries:
    linear:
      settings:
        workspace: workspace-uuid
        app: linear-app-user-uuid
        operator: linear-human-uuid
        origins:
          slack: [authorized-user-id]
platforms:
  linearsessions:
    enabled: true
    typing_indicator: false
platform_toolsets:
  linearsessions: [linear-work]
```

Set `LINEARSESSIONS_ALLOWED_USERS` to the same single human UUID as
`operator`. The listener needs that exact grant. A question requires
a connected listener. Keep the tools needed for the actual work available
to the private turn through the deployment's tool policy. Grant tools
that finish with the turn. Exclude detached jobs and arbitrary execution.
Issue turns reject `delegate_task` because Hermes can run the
child independently after the parent turn ends.

Grant only trusted IDs on each platform. A grant covers every accessible
issue in the configured workspace. Keep private material out of tool inputs.
Hermes runs the work locally. The agent decides which issue-safe text to send.

1. Call `linear_session_start` with the issue UUID, title, finding and plan.
   Give each step content and a status of `pending`, `inProgress`,
   `completed` or `canceled`.
2. Call `linear_session_update` with the issue, last accepted revision,
   progress and full revised plan when something meaningful changes.
3. When input is necessary, use `linear_session_ask` with the issue,
   revision and question. Wait for the operator's answer. Skip this step
   when the task needs no decision.
4. Verify the outcome in its source system. Call `linear_session_complete`
   with the issue, revision, final plan, result and checkable evidence.
   Keep the last published steps in order. Finish or cancel every step and
   complete at least one. Publish changes to the steps in an update first.

### How direction reaches the agent

The listener checks for authorized messages even without an open question.
The first instruction transfers publication to a private conversation for
that Linear session. Each new turn receives the finding, latest plan,
previous questions, decisions and progress with the current revision.
The listener groups messages received together in order. Only explicit
issue tools can publish. The adapter refuses ordinary sends, so Hermes
may log a delivery failure for private model output.

Keep the profile private. It stores public updates and operator input locally
while the issue is active. Completion drops that working history from plugin
state. Hermes retains its own conversation history.

### Stop and recovery

When the listener sees Stop, the plugin blocks further issue publications
and ordinary tool calls in the turn that picked up the issue. The plugin
also requests interruption of any private issue turn. It leaves later turns
in the original chat alone. While an ordinary tool is running the plugin
stores the tool name, start time and current plan step locally. Each call
has its own record so one return cannot clear another pending call.
A tool may still finish an action after interruption. A return only tells
Hermes that the call ended. It cannot establish the outcome at the source. Check the source before you
repeat an action. Notes sent while paused stay with the issue. Only the
designated operator can continue by sending `Resume` alone.

If an outside change may have started, Resume opens a verification turn.
The deployment can list trusted, narrowly scoped read tools under
`verification_tools` in plugin settings. The default list is empty.
Keep shells, delegation, generic requests and code execution off this
list. The tool middleware limits the turn to these reads and issue
reports. It blocks completion and asks the agent to report what remains
uncertain. After the agent asks, send corrections first. Send `Verified`
alone only when you have established the outcome at its source and it is
safe to continue. This releases the restriction.

After a lost tool response, retry the identical call to check recorded
progress. The listener checks pending activity against Linear before
continuing. A reply received while Hermes is offline can start a turn
after a clean restart. If Hermes lost a turn, review its notice and any
pending actions. A fresh `Resume` then authorizes the plugin to discard
that lost turn in the dedicated conversation and deliver held instructions.
Hermes can release queued messages during discard. Keep this conversation
exclusive to the plugin.

Hermes command approvals stay private. The adapter declines the request
so the agent can choose a permitted alternative. If the turn ends with
the issue still open, the listener explains the blocker and how to resume.
A Linear reply cannot approve a command.

Use an isolated test profile. The middleware covers calls routed through
it. It cannot contain arbitrary host code. Uncertain session creation,
unconfirmed notices and prolonged service outages may require manual
inspection of the issue and gateway.

## Legacy scheduled fixture

This pilot handles one scheduled finding in a disposable Hermes profile.
A trusted scheduled job requests a conversation. Linear shows a plan and a
question on a preselected issue. The designated human's answer opens a private
Hermes turn. The agent can confirm a predefined public outcome. The plugin
never forwards ordinary model output, tool results or pairing notices.

### Configure a test profile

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
        recovery_target: "slack:C01234567"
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

Replace the example recovery target with an approved private operator
destination in this profile. Use an explicit `platform:chat_id` supported by
[Hermes send](https://hermesagent.com/docs/reference/cli-commands#hermes-send).
Do not use the Linear conversation itself. Confirm authorization and test the
destination separately before enabling the pilot. Existing pilot profiles
need the new setting. Changing a destination requires a gateway restart.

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
review. While idle, the adapter checks for a restored credential after a
missing token or an HTTP 401 or 403 on a read. If access is still missing or
refused after two minutes, the adapter requests review. A verified dismissal
or archive ends an ordinary wait quietly when cancellation succeeds.
If a write is uncertain, closure alone cannot settle it. A matching final
result can still settle the handoff. Other closed cases require review.
Incomplete verification reads before work starts back off. A confirmed identity mismatch or
archived issue ends the request before session creation.

A Stop sends a fixed Hermes `/stop` command for the original private
session and cancels the adapter task waiting for it. The gateway owns the
worker separately. Only the adapter builds this command. Linear answer text
cannot invoke gateway commands. A request to stop does not prove all work
has ended. During an active turn, losing the
original answer, receiving multiple answers, a settings change or an expired
deadline also triggers a cancellation request before polling ends.
Cancellation requests cannot reverse a completed action or prevent a write
already in flight. A Stop, a changed answer or multiple replies can leave the
issue needing human attention. The pilot does not accept delegation.

A refused Stop leaves the pilot under review and triggers the independent
notice. If saving the hold fails, the running adapter rejects late confirmation,
requests interruption and tries to notify without writing to the failed
store. It retries saving the hold while running. This fallback lives in
memory until storage recovers. After a process loss during a storage outage,
inspect the original work before trusting the older record.

The pilot consumes a scheduled request before creating the session. Losing
the run record cannot make that request eligible again. A missing answer
fingerprint blocks confirmation. The adapter can restore that fingerprint
from its original handoff or a saved confirmation only when all other fields
match, the pending receipt still exists, and fresh Linear reads verify the
actor, issue and unchanged answer. Recovery never dispatches a second turn.
A confirmed outcome still represents the agent's attestation.

### When the network drops during publication

When a plan update loses its reply, the adapter checks the exact plan entries
and verifies that the next public activity is absent. It checks the current
prompts before proceeding. A completion also requires the original confirmation
and a pending receipt. The adapter never repeats an uncertain plan update.

An interrupted question or result may already exist in Linear. The adapter
checks the current app and issue, then looks for one matching public activity
from that app on the same session. A confirmed question resumes polling. A
confirmed result with a matching local confirmation settles the handoff,
even if the receipt was lost. A nonfinal response cannot settle a turn. Neither
path repeats a mutation. Up to three reads, normally at least a minute apart,
survive a restart. If notice delivery fails, the adapter checks for a final
result again when delivery is due and the provider allows another read.
This check cannot restart work. A missing session ID cannot be recovered by guessing which
conversation belongs to this request. A rate limit on opening a session
does not delay the independent notice. The adapter saves the provider's
retry delay in seconds across restarts. Local deadlines and the access
grace period can expire while Linear requests are blocked. If a single
provider delay exceeds five minutes during an uncertain publication, the
adapter requests review without waiting out the delay or contacting Linear
early.

### Monitoring recovery

Watch the Hermes runtime status for the `linearsessions` platform. While a
notice is outstanding or the profile is unreadable, the listener reports
`retrying` with `needs_attention` and code `linear_notice_pending`. A new
adapter checks persisted delivery state before reporting a healthy connection.
Successful delivery or verified completion clears a pending notice once
storage recovers. A failed profile read during active work revokes local
confirmation and requests a gateway interruption.

Use an independent observer in the gateway's PID namespace. Check the
profile's live gateway process as well as the platform status. A dead process
can leave a snapshot marked `running`. Treat missing or stale observations
as unknown. The status file can share a storage failure with the profile.
The plugin does not install a monitor or guarantee notification delivery.

### When automatic recovery cannot decide

The running adapter uses `hermes send` with the configured recovery target.
The message contains a fixed explanation and the checks
to make. It excludes the user's answer, model output, errors and tokens.
The adapter retries failed or skipped delivery every five minutes, including
after restart when it can persist the retry time. If a write fails, the
running process keeps the timer or delivery receipt in memory and retries
receipt persistence. A reported delivery ends retries. A crash between sending and
recording success can duplicate a notice. Delivery does not prove a person
read it. This path needs a running adapter, readable profile state and a
working independent destination. A host outage or failure to load the plugin
requires external monitoring. A saved request or run lets the platform reconnect
without a Linear token to handle recovery. Use one dedicated process per
profile. Routed profiles are refused. The child CLI receives the profile home,
home directory, language and search path only. Configure the destination in
that profile and verify it independently before enabling the pilot.

After an unresolved write or handoff, inspect Linear and the Hermes turn
before acting. The stored phase and IDs live in the plugin's profile data
alongside the receipts. A pending receipt alone never licenses a retry.
Keep the same profile for recovery. If the outcome is uncertain, reconcile
manually and keep the state for inspection. Use a fresh profile and issue for
another experiment. To retire the pilot, disable the scheduled job, platform
and plugin, restart the gateway and revoke the temporary token.
