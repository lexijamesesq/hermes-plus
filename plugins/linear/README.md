# Linear issue sessions

An agent working on an existing issue can publish its own plan, progress
and result. Use a disposable profile and simulated provider during development.

## Try it in isolation

The development target is Hermes Agent v1.0.6 on Linux with Python 3.14,
and aiohttp 3.14.5. There is no qualified live release. From the
repository root, run `make installed` with a Linux Docker engine. The driver
copies the working plugin into temporary profiles, uses loopback HTTP and
substitutes a model response. It needs no credentials or external network
after the image download. Run `make consumer` for the committed archive.
See the [design and recovery notes](DESIGN.md).

## Signed callback pilot

Use a fresh profile for this supervised, read-only experiment. Run
`make released` to exercise both independent work and operator guidance
with a scripted model and simulated Linear. Run `make consumer-released`
to exercise the interactive case against the committed archive.

Start with the platform and toolsets below. Under the Linear plugin settings,
supply the workspace, app user, operator and origins. Add these settings.

```yaml
team: team-uuid
callback_port: 8472
callback_host: 127.0.0.1
verification_tools: [read_ticket]
```

Set `LINEARSESSIONS_ALLOWED_USERS` to the operator UUID, a comma and the
app user UUID, in that order without spaces. The app is the sender for the
agent's first private turn. Only the named human can steer. Configure
`LINEAR_SESSION_WEBHOOK_SECRET` in the gateway secret store and supply
the app credential described below. Route the Linear app's signed
AgentSessionEvent requests to `POST /webhooks/linear-session` on the
adapter port through a private upstream behind HTTPS. Do not configure
the generic webhook route for this path. Leave delegation disabled outside isolated qualification.

Grant the originating job or chat the `linear-work` toolset. The start
tool nominates an issue. Finish the originating turn successfully before
the gateway opens the session. Let the private conversation handle all
issue work. Give it only reviewed synchronous reads and the issue tools.
Use the actual registered read names in `verification_tools` and separately
enable the corresponding toolsets in Hermes. Check the resolved list.

### Picking up work from an existing routine

The callback plugin provides the read-only Hermes skill `linear:issue-pickup`.
Load it with `skill_view` when a chat takes up an issue. For scheduled work,
add it to the existing job's skills and give that job the `linear-work`
toolset alongside its usual discovery tools. Allow the job's exact ID in
the plugin settings, for example `origins: {cron: ["a1b2c3d4e5f6"]}`.
Keep the routine's own instructions for choosing work. Document which
sources the private worker can check. The skill supplies no permissions,
creates no jobs and does not scan a board.

The routine can finish its normal checks, select one ready issue and
nominate it as its last step. A run without work needs no session. The
private turn receives the finding and plan, so include the requested
outcome and the source for checking it. Verify the session and result
on the issue. To withdraw access, remove the job ID from the grant and
the skill and toolset from the job. Restart the gateway after changing
plugin settings.

### Slack pickup

For optional pickup in a private Slack conversation, enable the same
toolset for Slack and grant one human and their direct message in the
primary Slack workspace. Keep the existing Slack adapter and its own
allowlist. Include the human’s exact ID in `SLACK_ALLOWED_USERS` and the
plugin origin list. The return checks both again. Use these synthetic
examples under the plugin settings.

```yaml
origins:
  slack: [U123]
slack_dm:
  workspace: T123
  channel: D123
```

The gateway supplies the sender, workspace, DM and thread. A top-level
request starts a thread on that message. The agent can nominate the issue
without delegating it. Keep the checklist focused on outcomes. Replace
obsolete steps when changing direction. Use progress for material findings.
Keep private Slack details out of every public field.

After a confirmed completion, the plugin returns the result and evidence
to the original thread through the connected Slack Bolt client. It checks
the workspace first. Hermes conversation cards appeared in the transcript
without sending a Slack message in the gateway test. Using the registered
Slack handler avoids another connection and model turn. The return is
best effort. If delivery is uncertain, compare the thread with Linear.
There is no automatic resend. Removing the Slack origin and DM settings
and restarting the gateway disables returns, including for open sessions.

To test direct delegation separately, set `delegation: true` in the
plugin settings. Use a new issue with the app as delegate. Linear opens
the session. The plugin checks the signed creation event and reads the
pending session and latest issue change from Linear. The creator can
represent an assignee when automation runs. Require the operator as
the change actor too. Reject comment origins and source metadata in
either the event or session. The latest history entry must delegate to
the app and span the session creation time. Linear can group edits into
one entry. This check can miss a delegation if a newer edit arrives
first. It cannot establish causation from timestamps alone. After
admission, recheck the saved session and current authority on restart.
Keep this experiment disabled pending live qualification.

A temporary receipt precedes the first model turn. The agent reads the
issue through its existing tools and publishes its finding and plan on
that session. Grant the start tool inside the private session for this
purpose. It cannot open a second session there. A mention alone grants
no access. Remove the setting and restart to disable new delegations.
An existing session can still receive authorized follow-ups.

The signed notification identifies the released activity. The adapter
checks that record with Linear and uses the author's current text.
It stores issue metadata, plan, finding and receipt IDs in Hermes plugin
state. Replies that arrive during work wait in receipt order. The adapter
checks each delayed reply again before starting its turn. Stop discards
outstanding replies. Ordinary channel sends are refused and can produce
local delivery warnings.

A reply sent during downtime requires a signed redelivery from Linear.
The normal timestamp window is one minute. A signed retry can instead
fall between the most recent question and reconnect, for up to eight
hours. This covers multiple released replies during the same outage.
Stop closes that interval so an old Resume cannot reopen the session. The same identity checks and activity deduplication
apply. An expired or undelivered webhook cannot be recovered by reading
the conversation because queued messages can already be visible there.

This is a supervised candidate. Real retry timestamps, live cancellation,
unconfirmed writes and crash recovery during work still need qualification.
Stop blocks further issue steps and requests interruption. Verify outstanding
reads at the source. Send `Resume` alone to continue. Plain text and bold
text both work. Adding other words keeps work stopped. For a failed pickup or
missing answer, pause intake and reconcile the issue with the source before
another attempt. Disable the route and plugin together. Preserve the profile
and restore the previous pin and configuration only after reconciliation.
The earlier polling pilot cannot consume callback receipts.

## Earlier polling pilot

The installed tests use these settings with synthetic identities. The host
also needs the `linear-work` toolset on the originating platform and credentials
for the Linear app user. Use one gateway per dedicated profile.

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

By default the plugin reads a scoped `LINEAR_AGENT_TOKEN`. To supply rotating
credentials, set `credential_provider` under `settings` to the name of one
trusted Python entry point installed in the gateway environment. For example,
a provider package can declare this in its `pyproject.toml`.

```toml
[project.entry-points."hermes_plus.linear_credentials"]
example = "example_auth:token"
```

The plugin calls `token(rejected: str | None) -> str` on a worker thread.
The provider owns credential lookup, caching, expiry and replacement. Use
bounded timeouts and keep the same app identity and scopes. The plugin stops
waiting after 25 seconds. It cannot kill a blocked provider thread. Late
results are discarded. On failure the listener backs off for a minute per
issue, which can delay Stop. Restart the gateway if the provider hangs. After HTTP 401,
the next lookup receives the rejected token and must return a different one
or raise. The plugin checks authority again before continuing. It never
replays a write to renew access. A missing, ambiguous or failing provider
blocks access even when a static token exists. Restart after changing providers.

Set `LINEARSESSIONS_ALLOWED_USERS` to the same single human UUID as
`operator`. The listener needs that exact grant. A question requires
a connected listener. Keep the tools needed for the actual work available
to the private turn through the deployment's tool policy. Grant tools
that finish with the turn. Exclude detached jobs and arbitrary execution.
Issue turns reject `delegate_task` because Hermes can run the
child independently after the parent turn ends.

Review the actual tools in a new private turn. On the pinned version,
Hermes can enable new plugin toolsets even when absent from
`platform_toolsets`. Save the platform selection with `hermes tools` so
Hermes records the reviewed sets in `known_plugin_toolsets`. Recheck after
installing plugins. Keep unrelated credentials out of this profile.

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

### Optional webhook delivery

For faster steering, set `webhook_wake: true` in the Linear plugin settings
and connect a [Hermes webhook route](https://hermesagent.com/docs/user-guide/messaging/webhooks)
to the same profile. Configure these fields on the route in addition to
the signing secret supplied by the deployment.

```yaml
signature: linear
events: [AgentSessionEvent]
deliver_only: true
deliver: linearsessions
deliver_extra:
  chat_id: wake
prompt: "{agentSession.issue.id}"
```

The route sends an issue ID to the listener without starting a model turn.
The listener ignores unknown issues and acknowledges delivery. For a known
issue it suspends new changes until it checks Linear, even for a late event.
Only the verified session can supply instructions. A wake cannot override
provider backoff. The listener still checks for missed messages because
a duplicate delivery can be acknowledged even after the first attempt failed.

This route has only been tested on loopback with synthetic events. Verify
the event shape and signature with the installed app before enabling it.
[Linear webhooks](https://linear.app/developers/webhooks) require public
HTTPS. Expose only the configured route. Protect the full request body at
every hop and keep it out of logs. Leave the option off without a receiver.

### When Linear cannot be reached

Keep the listener running. Before a tool can change another system, the
gateway must have checked the issue for instructions within the last ten
seconds using the current account. A failed check, disconnected listener
or pending instruction blocks new changes. A tool that already started
can still finish. Only explicitly configured verification tools may read
through a gap in connectivity.

When Hermes queues a reply for a turn, it sends a temporary receipt to
the same session. This confirms receipt only. The listener waits up to
two seconds and skips retries. Normal rate limits still apply. Linear
replaces the receipt with the next agent activity, but a delayed request
can arrive after a newer update. A receipt never resumes stopped work.

The listener aims to check active work every five seconds. Each round
includes up to two due idle issues. These become eligible after ten seconds
without webhooks or one minute with them. A larger backlog takes longer.
For larger batches the listener allows one second per request, including
time spent waiting for Linear. In offline tests starting eight turns
together with one page each and 900 ms reads briefly blocked healthy
changes during the first five seconds. Work then continued. With webhooks
off, Stop on an idle issue could take 18 seconds to appear. A lost webhook
can delay an idle reply by a minute or longer with a backlog.
Long histories, slow responses and provider limits can delay checks. If the control check
expires, work waits for a fresh read. A refused read backs off for that
issue. Rate limits apply across the app user's requests in this gateway.

When access returns, the listener checks Stop and other instructions first.
A live turn can continue after a clean check. If it ended with an action
blocked, look for a question on the issue. The gateway never automatically
replays the refused call. If a notice fails, the listener checks its ID
on the session, including archived activities. Only a confirmed absence
allows another attempt with the same ID. Fresh input takes priority.
A disabled gateway cannot deliver its own alerts.

### Stop and recovery

If the turn that picked up the issue ends during a checklist update,
Hermes checks the plan in Linear and asks whether to continue in the
same session. A pending Stop or other instruction takes priority.
This check requires a saved session ID. A missing progress post or
an interrupted update from a later Linear reply can still leave the
session quiet. Check the issue before continuing. Do not start a
second session to replace an uncertain one.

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
reports. The agent receives the interrupted tool name, time and plan step.
A configured lookup must return a JSON object with `success` set to true
and no error to support completion. The agent must judge whether the
source actually proves the result and provide evidence. A successful
lookup alone cannot establish the outcome. A text-only MCP result without
that success field does not qualify.

After a qualifying lookup, publishing a progress update restores ordinary
tool access in the same turn. Use this only when the source confirms the
change took effect and further steps remain. Include the evidence in the
update. The plugin cannot judge the meaning of a tool result or prevent an
agent from reporting the wrong conclusion. Choose trusted tools and agents
accordingly. If the source is inconclusive or the change did not happen,
ask before proceeding.

When the evidence is inconclusive, the agent can ask in Linear. Choose
whether the action finished with or without the change. Choose **Not sure**
if it might still be running. Free text can clarify the question. Linear
delivers choices as ordinary replies, so identical typed text has the
same effect. After a confirmed change, report the result or publish progress before
continuing. When the action finished without the change, the agent must
ask before retrying. Only the separate **Retry the action** choice or its
exact text alone authorizes that retry. An uncertain reply keeps the
action blocked.

If the gateway connects with unfinished pickup work and no private turn,
it asks for direction on the issue once. No model runs until a reply.
An outstanding tool limits that reply to verification. The plugin never
discards the original conversation.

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

## When a session ends

A profile keeps one record per issue. It cannot start the same issue again
after completion. The listener keeps the conversation until it checks for
input once more after a confirmed result. Failed reads retry under the
usual provider limits. A correction visible through that check can amend
the answer in the same session. Only configured read-only checks and a
revised result are available. If the turn ends without a revised answer,
the listener asks for direction. Stop still takes priority. Once a check
finds no new instructions, the listener drops the conversation and stops
reading that issue. Later messages cannot reopen it.

The listener retires dismissed or archived sessions and
archived issues. Check any unfinished outside action at its source before
moving work elsewhere. A refused read delays checks for that issue by at
least a minute. Restore the grant to resume checks.

## Retiring the scheduled prototype

Disable the old schedule before switching. Reconcile each outstanding action
with its source and retain the original profile and receipts for inspection.
This plugin does not import scheduled runs or send the prototype’s fallback
notices. Use a fresh profile. To roll back, stop this listener first and
reconcile pending actions before restoring the old profile and package.
