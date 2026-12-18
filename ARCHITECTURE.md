# Designing a Hermes extension

A self-hosted agent should be able to start work, ask for help, accept a
correction and leave a verifiable result. The person supervising it should
be able to follow and stop the work without moving execution to another host.

## Design review

Apply these questions before accepting a feature. Record the answers relevant
to the change in its design or pull request. Revisit them across the complete
plugin before a release.

1. **Does it fit Hermes?** Use Python in the gateway process. Share its
   event loop, identity, lifecycle and cancellation model. A second runtime
   would add a protocol, failure modes and installation requirements.
2. **Can a stranger use it?** Start from an empty profile, public instructions
   and the distributed artifact. Require no private documents or infrastructure.
3. **Does it use supported interfaces?** Prefer documented registration,
   tools and platform adapters. If a needed interface is missing, document the
   limitation and raise it upstream. Avoid patches, private hooks and sidecars.
4. **Who owns policy?** The plugin validates inputs and enforces its safety
   boundaries. The operator supplies roles, grants, profiles, secrets and
   scheduling. A repository example must work with synthetic identities.
5. **Can it be removed?** Version each plugin independently. Explain how
   to disable it, recover pending work and restore the previous version
   without replaying effects or losing evidence.
6. **What did a consumer actually run?** Prove installation and behavior of
   the exact archive against each claimed Hermes version. Keep source tests,
   simulations and live evidence distinct.
7. **What justifies ownership?** Compare built-in tools, configuration and
   maintained integrations first. Name the missing behavior, ongoing cost,
   failure mode and smallest extension that closes the gap.
8. **What happens when Hermes catches up?** Keep durable records portable.
   Document how to reconcile outstanding effects, migrate and retire the
   plugin when an upstream feature meets the need.

## Linear ownership

Hermes owns execution, memory, authorization and scheduling. Linear owns the
issue conversation. The adapter translates between them and persists just
enough local evidence to avoid replaying uncertain work. Linear session
operations use a narrow GraphQL client. Existing issue tools handle routine
issue changes. Idle polling must never start a model turn.

The unit of work is an existing Linear issue. The agent supplies the
session title, finding, checklist, progress, result and evidence. An
authorized Hermes turn can begin without an assignment, a scheduled job or
a human approval step. The deployment supplies identity grants and disclosure
policy. The plugin checks identity and shape. Only the source system can
confirm that the reported work happened.

The signed callback pilot transfers ownership at successful turn completion.
Hermes owns the scheduled job, private session, history and interruption.
Linear owns release order. A readable prompt may still be queued. Only the
named activity from a signed event can enter a turn. Hermes's generic
webhook route can suppress an identical retry after failed destination
storage. Use the documented platform callback pattern until the shared
route can establish both origin and successful delivery before deduplication.
The pilot uses the existing provider and public issue tools. The previous
path stays available for rollback during qualification. Retire it when the
callback passes live acceptance and outstanding sessions are reconciled.

In the earlier polling pilot the originating turn can publish until the agent asks or the designated
operator intervenes. The plugin verifies the Linear session and sender,
reserves the message and supplies issue context to a private Hermes turn.
The turn gets authority only for that issue. The origin cannot race it
to publish a stale result. Reconcile uncertain delivery with the original
system before another attempt. See the [receipt contract](plugins/linear/DESIGN.md).

Slack remains a separate Hermes platform. The optional direct message
route records the bound human, workspace, channel and thread. A signed
reply continues the private issue conversation once. A confirmed result
can return through the connected Slack handler without another model
turn. Both the origin grant and the explicit Slack user allowlist must
still match. A conversation link grants no authority.

## Open compatibility questions

The pilot exercises session context and cancellation against a pinned image.
Confirm the support contract for `bound_session_env` and
`cancel_session_processing` before claiming compatibility. Verify how Hermes
interprets successful sends when a private reply is suppressed. Exercise
real process loss, token renewal, cancellation races and recovery before
trusting a live deployment. A passing simulated conversation cannot settle
these questions.
