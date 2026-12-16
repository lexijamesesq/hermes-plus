# hermes-plus

Independent Python plugins for self-hosted [Hermes Agent](https://hermesagent.com/).
Hermes runs the agent. Each plugin adds one capability through the gateway.
Pick the plugins you need and keep your own credentials, roles and deployment.

## Linear sessions

**Experimental. No supported release yet.** Use the offline demo before
considering any live integration. The [Linear pilot](plugins/linear/README.md)
can ask one question on a configured issue, route the authorized answer into
a private Hermes turn and publish a preapproved result. Ordinary model output
stays local. The result records the agent’s own confirmation.

Human delegation, unattended token renewal and continuity across messaging
platforms remain outside the pilot. No hosted agent or paid Linear account
is needed to run the tests.

## Try the consumer path

From a Git checkout, use Make and a Linux Docker engine. The first run fetches
the pinned Hermes image. The test container runs offline without credentials.

```sh
make consumer
```

This builds `dist/linear.tar.gz` from **committed HEAD**, extracts it into a
fresh profile and exercises the gateway with a simulated model and Linear
server. Only the archive and test driver are mounted. A zero exit means the
gateway processed a reply and the simulated issue received one outcome.

Use `make verify` to test changes in your working tree. See the
[contributor guide](CONTRIBUTING.md), [architecture](ARCHITECTURE.md),
[Linear design](plugins/linear/DESIGN.md) and [security policy](SECURITY.md).

Released under the [MIT license](LICENSE).
