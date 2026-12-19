HERMES := nousresearch/hermes-agent@sha256:23c880e74ba785f7a6a39455a712bf2a1d4c798d63aa29034919a1464383c68f
# Hosted runners can exhaust Docker Hub authentication limits.
ifeq ($(GITHUB_ACTIONS),true)
HERMES := mirror.gcr.io/$(HERMES)
endif

RUN := docker run --rm --init --network none --cap-drop ALL --security-opt no-new-privileges \
	--mount "type=bind,source=$(CURDIR)/tests,target=/work/tests,readonly" \
	--workdir /work --env PYTHONDONTWRITEBYTECODE=1 --entrypoint python

SOURCE := --mount "type=bind,source=$(CURDIR)/plugins,target=/work/plugins,readonly"
NATIVE := HERMES="$(HERMES)" sh tests/native/run.sh
SCENARIOS := plan ask offline steer resume restart cron slack lifecycle
ARCHIVE := dist/linear.tar.gz

.DEFAULT_GOAL := verify
.PHONY: verify unit installed native package consumer consumer-smoke typecheck validate
verify: unit validate typecheck installed

validate:
	$(RUN) $(SOURCE) --user hermes $(HERMES) -m hermes_cli.main plugins validate /work/plugins/linear

unit:
	$(RUN) $(SOURCE) --env PYTHONPATH=/work/plugins $(HERMES) -m unittest discover -s tests -v

installed:
	for scenario in $(SCENARIOS); do $(NATIVE) "$$scenario" || exit 1; done

native:
	$(NATIVE) "$(SCENARIO)"

# The consumer archive is built from HEAD, including the project license.
package:
	mkdir -p dist
	set -eu; revision=$$(git rev-parse HEAD); staging=$$(mktemp -d dist/.linear.XXXXXXXX); \
	trap 'rm -rf "$$staging"' EXIT; \
	git show "$$revision:LICENSE" > "$$staging/LICENSE"; \
	git archive --format=tar.gz --prefix=plugins/linear/ --add-file="$$staging/LICENSE" \
		--prefix= -o "$$staging/linear.tar.gz" "$$revision" plugins/linear; \
	tar -xOzf "$$staging/linear.tar.gz" plugins/linear/LICENSE | cmp - "$$staging/LICENSE"; \
	mv "$$staging/linear.tar.gz" "$(ARCHIVE)"

consumer-smoke: package
	$(NATIVE) plan "$(ARCHIVE)"

consumer: package
	for scenario in $(SCENARIOS); do $(NATIVE) "$$scenario" "$(ARCHIVE)" || exit 1; done

typecheck:
	image=$$(docker build --quiet --build-arg HERMES=$(HERMES) checks) && \
	$(RUN) $(SOURCE) "$$image" -m mypy --cache-dir=/tmp/mypy --follow-imports=silent --strict plugins tests
