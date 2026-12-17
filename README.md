# hermes-plus

Independent Python plugins for self-hosted [Hermes Agent](https://hermesagent.com/).
Hermes runs the agent. Each plugin adds one capability through the gateway.
Pick the plugins you need and keep your own credentials, roles and deployment.

## Linear sessions

**Experimental. No supported release yet.** An authorized Hermes agent
can open a session on an existing Linear issue, name the work, publish a
finding, revise its checklist and finish with evidence. The agent chooses
which updates to share. Ordinary model output stays local.

The [Linear guide](plugins/linear/README.md) covers the offline checks and
current limits. The agent can ask for input or finish independently.
The designated operator can redirect the same issue and clarify an earlier
answer. The plugin carries the finding and decisions into private Hermes
turns. Stop requests an interruption in that private conversation. The
operator can send Resume to continue. Recovery from interrupted actions
and service outages remains experimental.

## Try the consumer path

From a Git checkout, use Make and a Linux Docker engine. The first run fetches
the pinned Hermes image. The test container runs offline without credentials.

```sh
make consumer
```

This builds `dist/linear.tar.gz` from **committed HEAD**, extracts it into a
fresh profile and exercises the gateway with a simulated model and Linear
server. Only the archive and test driver are mounted. The checks exercise the
issue tools through Hermes middleware and the older conversation through
the gateway. They use synthetic accounts and simulated Linear responses.

Use `make verify` to test changes in your working tree. See the
[contributor guide](CONTRIBUTING.md), [architecture](ARCHITECTURE.md),
[Linear design](plugins/linear/DESIGN.md) and [security policy](SECURITY.md).

Released under the [MIT license](LICENSE).
