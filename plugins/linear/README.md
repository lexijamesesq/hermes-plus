# Linear sessions for Hermes

Experimental. Use a disposable profile for supervised checks. Start with
`make consumer` at the repository root to run the committed package offline.
The fixtures use a scripted model and simulated Linear and Slack services.
The gateways, file operations and peer call run in the pinned Hermes image.

## Configure a profile

Build with `make package`. Extract `dist/linear.tar.gz` into an empty directory.
Use the plugin directory as a local Git source for Hermes. The
[installation fixture](../../tests/native/lifecycle.sh) shows the exact steps,
including the license check. Install with `hermes plugins install --no-enable
file:///absolute/path/to/linear` and review the grants before enabling it.

Use a Linear OAuth app with agent sessions enabled. Supply its app token as
`LINEAR_AGENT_TOKEN` and its webhook signing secret as
`LINEAR_SESSION_WEBHOOK_SECRET` through the profile secret manager. For
renewable credentials, set `credential_provider` to a Python entry point in
`hermes_plus.linear_credentials` that returns an app token on demand.
Providers can accept an optional `rejected` keyword. After HTTP 401, the
next lookup reports the rejection if it concerns the most recently issued
token. The HTTP client does not retry the request. The workflow can still
retry a pending update on its next pass.
Send Agent session events to the HTTPS route for
`/webhooks/linear-session`. Forward only this path to loopback port 8651.
Enable the authenticated Hermes API server at 127.0.0.1 port 8642 with
`API_SERVER_ENABLED`, `API_SERVER_HOST` and `API_SERVER_KEY`. Keep it private.

Merge these settings into the profile. Replace the example IDs and substitute
your existing read-only issue toolset for `issue_reader`. The app ID here
is the app user's Linear viewer ID. Give each profile only the origins it needs.

```yaml
plugins:
  enabled: [linear]
  entries:
    linear:
      settings:
        workspace: organization-id
        team: team-id
        app: app-user-id
        operator: human-user-id
        delegation: false
        jobs: [approved-job-id]
        origins: {slack: [U123456789]}
        slack_dm: {workspace: T123456789, channel: D123456789}
platforms:
  linearsessions:
    enabled: true
platform_toolsets:
  api_server: [issue_status, clarify, issue_reader]
  slack: [issue_entry]
  cron: [issue_entry]
```

Keep the operator in `SLACK_ALLOWED_USERS` for DM pickup. Review the actual
tool list, including automatically enabled plugin tools and the profile's
`known_plugin_toolsets`. All Runs share the API server grants. Keep write
access off during qualification. With verified read-only grants, set
`read_only_recovery: true` under the plugin settings to let the next answer
continue a question interrupted by a gateway crash. Disable this before
adding any write grant. Enable delegation only for a separately
authorized check. Restart the gateway and confirm the adapter is connected.

## Take up an issue

Ask the agent to use `issue_pickup` for an existing issue with a public
finding, title and short plan. Leave execution to the new run. The agent
can call `issue_update` to share progress and replace the entire checklist.
Use Linear to answer a question, correct the work or request Stop. A Stop
request leaves any action already in flight uncertain. Verify its effects
before sending plain `Resume`. Check the final evidence at its source and
the return to the original Slack thread for DM requests.

## Withdraw

Pause new requests and reconcile each session against Hermes and the source
of the work. Preserve the profile and records. Disable webhook delivery,
remove the route and grants, run `hermes plugins disable linear` and restart.
Check the listener and tools are absent before `hermes plugins remove linear`.
Restore the previous reviewed package and matching configuration only after
settling outstanding work. This version has no state migration from earlier
experiments. See [design limits](DESIGN.md) before connecting real systems.
