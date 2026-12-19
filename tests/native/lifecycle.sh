#!/bin/sh
set -eu

mode=$1
archive=/linear.tar.gz
source=$(mktemp -d /tmp/linear-source.XXXXXXXX)
target="$HERMES_HOME/plugins/linear"

git_routing_vars=$(git rev-parse --local-env-vars)
for variable in $git_routing_vars; do
	unset "$variable"
done
repo="$source/linear"
git init --quiet "$repo"

commit() {
	git -C "$repo" add -A
	git -C "$repo" -c user.name='Hermes qualification fixture' \
		-c user.email='fixture@example.invalid' -c commit.gpgsign=false \
		commit --quiet -m "$1"
}

assert_checkout() {
	test "$(git -C "$target" rev-parse HEAD)" = "$(git -C "$repo" rev-parse HEAD)"
	git -C "$target" diff --exit-code HEAD
	tar -xOzf "$archive" plugins/linear/LICENSE | cmp - "$target/LICENSE"
	test -s "$target/LICENSE"
}

if [ "$mode" = lifecycle ]; then
	cat >"$repo/plugin.yaml" <<'MANIFEST'
name: linear
version: 0.0.1
description: Previous release fixture
MANIFEST
	printf 'def register(ctx):\n    pass\n' >"$repo/__init__.py"
	commit 'Previous release fixture'
	hermes plugins install --enable "file://$repo"
	test "$(git -C "$target" rev-parse HEAD)" = "$(git -C "$repo" rev-parse HEAD)"
fi

tar -xzf "$archive" --strip-components=2 -C "$repo" plugins/linear/
test -s "$repo/plugin.yaml"
if [ ! -s "$repo/LICENSE" ]; then
	echo 'Consumer archive is missing a nonempty plugins/linear/LICENSE' >&2
	exit 1
fi
commit 'Consumer archive'
if [ "$mode" = lifecycle ]; then
	hermes plugins update linear
	assert_checkout
	hermes plugins show linear
	hermes plugins config linear >"$source/settings"
	grep -q credential_provider "$source/settings"
	grep -q read_only_recovery "$source/settings"
	hermes plugins disable linear
	test -d "$target"
	enabled=$(hermes plugins list --enabled --user --plain)
	if printf '%s\n' "$enabled" | awk '$NF == "linear" { found = 1 } END { exit !found }'; then
		echo 'Linear remains enabled' >&2
		exit 1
	fi
	hermes plugins remove linear
	test ! -e "$target"
else
	hermes plugins install --no-enable "file://$repo"
	assert_checkout
fi
