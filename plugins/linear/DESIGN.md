# How an issue moves through Hermes

| Responsibility | Native owner | What the plugin adds |
| --- | --- | --- |
| Discovery | Hermes cron or Slack and the agent's issue tools | Check the calling job or DM and accept a public finding, title and checklist through `issue_pickup`. |
| Delegation | Linear creates the session | Check the delegate and human actor against the issue history. Reuse that session. |
| Work | Hermes Runs in the local gateway | Associate the Linear session with a Hermes conversation and run. Supply the issue and finding as input. |
| Questions and corrections | Linear releases a prompted webhook. Runs provides clarify and steer. | Verify the signature and fetch that activity as the app. Route an authorized answer to the pending control or steer the active run. |
| Interruption | Linear Stop signal and Runs stop | Record the hold. Accept a standalone Resume after cancellation and use the same conversation. |
| Visibility | Linear activities and session plan | Translate public updates, replace the checklist and publish the model's reported evidence. |
| Specialist | Hermes peer and a separately configured agent | No plugin transport. The requesting agent checks the result and owns the public response. |
| Return | Hermes Slack sender | Use the original DM thread after checking the configured recipient again. |

The plugin stores bindings in Hermes plugin state. The gateway task reads local
run status once a second for active work. It makes no periodic Linear query.
Hermes owns run IDs, request idempotency and conversation history. Only a
signed event releases input. A visible queued message may still be pending.

## Compatibility and limits

The Hermes validator flags two private imports in the tested 1.0.7 image.
The session context supplies the bound Slack actor, workspace and thread.
The outbound helper sends to that thread after the originating turn ends.
Replace these imports when the public plugin API exposes both operations.
Check both on any change of Hermes version.

The delegated entry check correlates a human change in recent issue history
with session creation within 30 seconds. That correlation needs live evidence.
The local scenarios exercise one issue at a time. They do not establish
concurrent delivery safety or recovery from a lost webhook. The plugin keeps delivered
activity IDs on the issue binding to skip sequential redelivery. The plugin saves the
session ID before launching the run. A matching pickup retry uses that
session and the same Runs idempotency key. If the session creation response
itself is lost, inspect Linear before trying again.

A failed status read no longer ends monitoring for other issues. The relay
supplies Linear with an activity ID for a question or result and checks
that ID after an unconfirmed write. A Slack failure is logged separately
after recording the Linear result. Check the thread before resending. Cancellation cannot undo an external effect.

If a read-only run loses its pending question during a restart, the next
released answer can settle the lost execution through Runs resolve-unknown.
The follow-up uses the same session. Enable this only on a profile whose
effective API tools cannot change external state. The option does not
restrict tools. It is off by default.

The offline specialist scenario uses two gateways on one test host. It
demonstrates an evidence return, not isolation of the two operating system
identities. The isolated file tools in the fixture carry broader permissions
than a read-only deployment should receive. A valid final message checks the
shape of the evidence. Verify the underlying work separately.
