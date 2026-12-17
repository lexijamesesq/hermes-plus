# Linear session design

Each issue has one record in Hermes plugin state. A local file lock serializes
changes to that record. Preserve the profile and lock files across restarts.
The record contains issue history and may include private instructions.
Do not copy it to another deployment or commit it.

Before a write the plugin records the intended change. If a response is
lost, it checks the plan or activity against Linear. Uncertain session
creation stays blocked because a second create could duplicate the session.
Before starting a tool that could change another system, the plugin records
the tool, time and plan step. Check the actual system for the outcome.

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
operation. Deduplicate activities across reads using the issue record.

The [Linear session activities schema](https://github.com/linear/linear/blob/b797096f0d5a3a53c88e6203da9b657542e9d776/packages/sdk/src/schema.graphql#L631-L638)
specifies newest first when using `first`. The client requests creation order
and checks timestamps within and across pages before trusting a cutoff.

The listener reads up to 20 pages of 25 prompts. If the history exceeds
that limit, it refuses to act on a partial conversation. The client never
retries mutations automatically.
