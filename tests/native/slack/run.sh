#!/bin/sh
set -eu
export WALK_MODE=slack HOME=/tmp/slack-lab HERMES_HOME=/tmp/slack-lab/.hermes
export OPENAI_API_KEY=offline-fixture API_SERVER_ENABLED=true API_SERVER_HOST=127.0.0.1
API_SERVER_KEY=$(python -c 'import secrets; print(secrets.token_hex(24))')
export API_SERVER_KEY
export LINEAR_AGENT_TOKEN=synthetic-only LINEAR_SESSION_WEBHOOK_SECRET=synthetic-only
export SLACK_BOT_TOKEN=xoxb-fixture SLACK_APP_TOKEN=xapp-fixture SLACK_ALLOWED_USERS=U123456789
mkdir -p "$HERMES_HOME"
cd /opt/data/output
echo source-734 >source.txt
sh /probe/lifecycle.sh install >install.log 2>&1 || {
	cat install.log
	exit 1
}
cat >"$HERMES_HOME/config.yaml" <<EOF
plugins:
  enabled: [linear]
  entries:
    linear:
      settings:
        callback_port: 8651
        workspace: work
        app: app
        operator: owner
        team: team
        origins: {slack: [U123456789]}
        slack_dm: {workspace: T123456789, channel: D123456789}
        linear_endpoint: http://127.0.0.1:8908/graphql
platforms:
  linearsessions:
    enabled: true
model:
  default: scripted-probe
  provider: custom
  base_url: http://127.0.0.1:8765/v1
  context_length: 262144
platform_toolsets:
  api_server: [file, clarify]
  slack: [issue_entry]
terminal:
  backend: local
EOF
python /probe/model.py >model.log 2>&1 &
model=$!
python /probe/provider.py >linear.log 2>&1 &
linear=$!
python /probe/slack/slack_vendor.py >vendor.log 2>&1 &
slack=$!
PYTHONPATH=/opt/hermes python /probe/slack/gateway_loopback.py gateway run --no-supervise -v >gateway.log 2>&1 &
gateway=$!
trap 'kill "$gateway" "$model" "$linear" "$slack" 2>/dev/null || true' EXIT
python -u /probe/slack/check.py
