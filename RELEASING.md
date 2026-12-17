# Qualifying a plugin release

No plugin has a supported release. The manifest version identifies a
development candidate. Packaging is available locally. Publishing and
deployment are disabled.

## Before the first release

The maintainer records evidence for each item against one candidate commit.
An unresolved item blocks release.

- Review the whole plugin against the [design questions](ARCHITECTURE.md).
  Check extension support against upstream documentation and the pinned host.
  Resolve outstanding identity, cancellation and recovery findings.
- Run `make typecheck` across production code and tests against each pinned
  host. Record the checker version and resolve any diagnostics.
- Run `make verify` and `make consumer` from a clean checkout of the
  candidate. The PR smoke test covers only one issue lifecycle.
- Exercise the installed archive on every advertised host version, including
  fresh install, restart, profile isolation, configuration changes, upgrade
  from each supported predecessor, disable and rollback. Record versions,
  platforms and artifact digest. Never infer support from a source test.
- Verify duplicate delivery, process death on both sides of an effect,
  throttling, authorization loss, stale confirmation and Stop during work.
  Prove uncertain effects stay pending until reconciled.
- Run one controlled live conversation on a disposable profile. Measure API
  usage and idle model calls. Check the result at its source and confirm that
  private text stayed private. Test credential revocation and cleanup.
- Obtain independent validation of the exact artifact. Publish limitations,
  migration instructions and recovery steps. Require the consumer check in
  branch protection after the workflow has run successfully.

## Version and delivery contract

Each plugin owns its own semantic version in `plugins/<name>/plugin.yaml`.
An intentional release changes that version through review. Changes to the
public configuration, tools or persisted state require compatibility notes.
Before enabling publication, add an outgoing version check and exercise the
publisher in a disposable repository.

The intended publisher runs only on a qualified merge to main. It packages
the reviewed revision, verifies the archive, records its SHA-256 and publishes
an immutable `<name>--v<version>` tag and matching GitHub release. A repeat
run must verify the existing target and artifact, resume incomplete work
and refuse conflicts. Never move a tag or publish merely because the first
manifest exists. Keep write permission confined to publication.

Operators pin a release and verify the digest. Deployment belongs to the
consumer. For rollback, stop intake, preserve state and reconcile external
effects before restoring a compatible previous version. If state cannot be
read safely, leave the plugin disabled pending migration.
