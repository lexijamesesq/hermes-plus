# Contributing to hermes-plus

Start with the [design questions](ARCHITECTURE.md). For a proposed change,
describe the user outcome, what Hermes already supplies, one way the change
could fail, how to prove success and how to undo it. Agree on new plugins,
breaking changes and changes to supported versions with the maintainer first.

## Local development

Use Git 2.39 or newer, Make and a Docker engine running Linux containers. On macOS with
OrbStack, select it for this shell with `export DOCKER_CONTEXT=orbstack`.
The Makefile pins the development image by digest. The first pull and the checker build need network access. Tests run with networking disabled except for loopback.
Use only synthetic identities and disposable profiles.

| Command | What it proves |
| --- | --- |
| `make unit` | Working source passes Python unittest discovery, including HTTP loopback, pagination and failure handling. |
| `make validate` | The pinned Hermes CLI validates the plugin manifest and default registrations. |
| `make installed` | The working plugin loads into fresh Hermes profiles. Scenarios exercise gateway behavior with a simulated model and provider. |
| `make released` | The gateway handles signed replies, interruption and independent pickup. |
| `make consumer-pickup` | The archive loads the scheduled pickup skill and exercises it with and without the job, toolset and read grants. |
| `make consumer-released` | The committed archive handles signed input across a gateway restart. |
| `make typecheck` | Strict mypy checks production and tests against the real Hermes image. |
| `make verify` | Unit, signed callback and installed scenarios pass along with plugin validation and strict type checking. |
| `make package` | Git can export the committed Linear directory and license into `dist/linear.tar.gz`. Uncommitted changes stay out. |
| `make consumer-smoke` | The committed archive installs without a source mount and completes one issue through Hermes tools. |
| `make consumer` | The committed archive passes the interactive callback scenario and the installed suite. |

Run `make consumer-pickup` locally with the default image. For the same
isolated check on Hermes 1.0.7 use the alternate image below. This checks
one workflow and does not change the supported version.

```sh
make consumer-pickup HERMES=nousresearch/hermes-agent@sha256:23c880e74ba785f7a6a39455a712bf2a1d4c798d63aa29034919a1464383c68f
```

Use the standard library’s `unittest` for focused behavior and isolated
processes for Hermes scenarios that share global registries. Keep external
services at the HTTP boundary. Exercise real gateway and storage interfaces.
The restart scenario runs the pinned gateway as the image's unprivileged
user. It kills the process during a model call, adds a clarification while
offline and checks that the restarted gateway completes the same issue once.
Reserve live checks for a disposable, separately authorized environment.

The [checker image](checks/Dockerfile) adds only development tools to the
pinned host. The installed consumer runs in the original image. Mypy reads
imported interfaces and reports errors in our own modules. It has no blanket
import exemptions. The checker runs offline with read-only source mounts.

To update the checker, review the version range and regenerate the hashed
lock with uv. Choose a cutoff date that satisfies the base image’s package
age policy. Review the lock diff and run `make verify`.

```sh
uv pip compile --python-version 3.14 --universal --generate-hashes --no-header \
  --upgrade --exclude-newer 2026-12-12 checks/requirements.in -o checks/requirements.txt
```

## Before opening a pull request

1. Write the smallest test that fails for the intended reason on the previous
   version. For a defect, reproduce the user-visible failure. A broken import
   or fixture proves nothing. For documentation, follow the instructions from
   a clean checkout.
2. Make the test pass, then simplify. Annotate Python interfaces, validate
   outside data before decisions and keep blocking work off the event loop.
   Include denial, interruption and privacy cases where relevant. Keep
   examples free of secrets and deployment-specific names.
3. Run the focused test and its surrounding suite. Run `make verify` locally
   for plugin, test or build changes before publication. Run the repository hooks, including
   `pre-commit run --all-files`. Commit the candidate and run
   `make consumer-smoke`. For packaging or installation changes, also run
   `make consumer` to exercise the full archive suite. Check the working tree is clean.
4. Have a non-author engineer challenge the design and independently exercise
   the candidate against the original outcome. Give them the exact revision,
   scope and constraints. Ask for a counterexample beyond your own tests.
   Resolve findings and have them recheck the corrected revision. Maintainers
   arrange this step before publication and help contributors obtain it.
5. In the PR verification section, give the revision, failing control, commands
   and results, independent reviewer and evidence, remaining gaps and rollback
   limits. Repeat affected checks and review after changes. Never publish tokens,
   private conversations or raw sensitive logs.

Open a public issue to discuss a contribution. The maintainer integrates
external contributions on a repository branch after review. The shared
workflow accepts same-repository heads. Report vulnerabilities
[privately](SECURITY.md).

## Hosted checks

The shared workflow owns scanning, classification and PR review. Functional
changes also run `make consumer-smoke` in Package Validation against the
authenticated head in an isolated read-only job. Mechanical and documentation
changes skip that job. The local pre-push hook runs unit tests,
manifest validation and strict type checking on every push, including
deletions. Contributors run the full installed suite locally before independent
validation. Hosted review is the final check.

## Release responsibility

The [release checklist](RELEASING.md) applies to the complete plugin,
including previously merged changes. Passing an individual PR does not
establish compatibility or authorize publication.
