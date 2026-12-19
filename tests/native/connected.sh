#!/bin/sh
set -eu
export WALK_MODE="$1" HOME=/tmp/lab HERMES_HOME=/tmp/lab/.hermes
export OPENAI_API_KEY=offline-fixture API_SERVER_ENABLED=true API_SERVER_HOST=127.0.0.1
API_SERVER_KEY=$(python -c 'import secrets; print(secrets.token_hex(24))')
export API_SERVER_KEY
export LINEAR_AGENT_TOKEN=synthetic-only LINEAR_SESSION_WEBHOOK_SECRET=synthetic-only
mkdir -p "$HERMES_HOME"
cd /opt/data/output
echo source-734 >source.txt
sh /probe/lifecycle.sh install >install.log 2>&1 || {
	cat install.log
	exit 1
}
job_id=
job_grant='[]'
if [ "$WALK_MODE" = cron ]; then
	printf '%s\n' 'SYN-107' >routine-input.txt
	hermes cron create 30m 'Collect release issues from /opt/data/output/routine-input.txt and register the discovered issue for pickup.' --name ReleaseNotes --deliver local
	job_id=$(PYTHONPATH=/opt/hermes python -c 'from cron.jobs import list_jobs; print(list_jobs()[0]["id"])')
	job_grant=$(printf '["%s"]' "$job_id")
fi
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
        jobs: $job_grant
        delegation: true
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
  api_server: [file, clarify, issue_status]
  cron: [file, issue_entry]
terminal:
  backend: local
EOF
if [ "$1" = offline ]; then
	sed -i 's/api_server: .*/api_server: [clarify, issue_status]/; /delegation: true/a\        read_only_recovery: true' "$HERMES_HOME/config.yaml"
fi
if [ "$1" = cron ]; then
	specialist_key=$(python -c 'import secrets; print(secrets.token_hex(24))')
	mkdir -p /tmp/specialist/.hermes
	printf '%s\n' source-734 >/tmp/specialist/evidence.txt
	sed -n '/^model:/,/^platform_toolsets:/{ /^platform_toolsets:/!p; }' "$HERMES_HOME/config.yaml" >/tmp/specialist/.hermes/config.yaml
	printf 'platform_toolsets:\n  api_server: [file]\n  cli: [file]\n' >>/tmp/specialist/.hermes/config.yaml
	sed -i 's/api_server: \[file, clarify, issue_status\]/api_server: [file, terminal]/' "$HERMES_HOME/config.yaml"
	hermes peer add specialist --url http://127.0.0.1:8643 --key "$specialist_key"
	HOME=/tmp/specialist HERMES_HOME=/tmp/specialist/.hermes API_SERVER_PORT=8643 API_SERVER_KEY="$specialist_key" hermes gateway run >specialist.log 2>&1 &
fi
python /probe/model.py >model.log 2>&1 &
python /probe/provider.py >linear.log 2>&1 &
hermes gateway run --no-supervise >gateway.log 2>&1 &
gateway=$!
trap 'kill "$gateway" || true' EXIT
python -u /probe/drive.py "$1" "$job_id" >run.log 2>&1 &
tester=$!
if [ "$1" = restart ] || [ "$1" = offline ]; then
	while ! test -f restart; do
		kill -0 "$tester" || {
			tail -c 420 run.log
			exit 1
		}
		sleep .25
	done
	if [ "$1" = offline ]; then
		kill -KILL "$gateway"
	else
		kill -TERM "$gateway"
	fi
	wait "$gateway" || true
	hermes gateway run --no-supervise >second.log 2>&1 &
	gateway=$!
	touch restarted
fi
wait "$tester" || {
	tail -c 900 run.log
	tail -c 460 gateway.log
	exit 1
}
tail -c 620 run.log
