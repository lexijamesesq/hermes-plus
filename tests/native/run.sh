#!/bin/sh
set -eu

cd "$(dirname "$0")/../.."
mode=${1:-}
case "$mode" in
slack) script=/probe/slack/run.sh ;;
ask | offline | plan | steer | restart | cron | resume) script=/probe/connected.sh ;;
lifecycle) script=/probe/lifecycle.sh ;;
*)
	echo 'Expected plan, ask, offline, steer, resume, restart, cron, slack or lifecycle' >&2
	exit 2
	;;
esac

scratch=$(mktemp -d "${TMPDIR:-/tmp}/native-archive.XXXXXXXX")
trap 'rm -rf "$scratch"' EXIT
archive=${2:-}
if [ -z "$archive" ]; then
	mkdir -p "$scratch/plugins"
	cp -R plugins/linear "$scratch/plugins/"
	cp LICENSE "$scratch/plugins/linear/"
	archive="$scratch/linear.tar.gz"
	tar --exclude=__pycache__ -czf "$archive" -C "$scratch" plugins/linear
fi
archive=$(cd "$(dirname "$archive")" && pwd)/$(basename "$archive")
test -f "$archive"

out=$(mktemp -d "${TMPDIR:-/tmp}/native-$mode.XXXXXXXX")
# The image's hermes UID can differ from the invoking user's UID.
chmod a+wx "$out"
echo "$out"
docker run --rm --init --network none --cap-drop ALL --security-opt no-new-privileges \
	--user hermes --entrypoint sh \
	--mount "type=bind,source=$archive,target=/linear.tar.gz,readonly" \
	--mount "type=bind,source=$PWD/tests/native,target=/probe,readonly" \
	--mount "type=bind,source=$out,target=/opt/data/output" \
	"${HERMES:?Set HERMES to the pinned Hermes image}" "$script" "$mode"
