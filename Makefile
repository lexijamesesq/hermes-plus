HERMES := nousresearch/hermes-agent:v1.0.6@sha256:31757ca295c4f050a47c2712bf9f2dcb5bc5d0ce3478c9709aa730d81388638b
# Hosted runners can exhaust Docker Hub authentication limits.
ifeq ($(GITHUB_ACTIONS),true)
HERMES := mirror.gcr.io/$(HERMES)
endif

RUN := docker run --rm --network none --cap-drop ALL --security-opt no-new-privileges \
	--mount "type=bind,source=$(CURDIR)/tests,target=/work/tests,readonly" \
	--workdir /work --env PYTHONDONTWRITEBYTECODE=1 --entrypoint python

SOURCE := --mount "type=bind,source=$(CURDIR)/plugins,target=/work/plugins,readonly"

.PHONY: verify unit installed package consumer consumer-smoke typecheck validate
verify: unit validate released installed typecheck

validate:
	$(RUN) $(SOURCE) --user hermes $(HERMES) -m hermes_cli.main plugins validate /work/plugins/linear

unit:
	$(RUN) $(SOURCE) --env PYTHONPATH=/work/plugins $(HERMES) -m unittest discover -s tests -v

installed:
	$(RUN) $(SOURCE) --init --user hermes --env PYTHONPATH=/opt/hermes $(HERMES) tests/installed.py

# Package only committed plugin files. A consumer has no source checkout.
package:
	mkdir -p dist
	git show HEAD:LICENSE > dist/LICENSE
	git archive --format=tar.gz --prefix=plugins/linear/ --add-file=dist/LICENSE \
		--prefix= -o dist/linear.tar.gz HEAD plugins/linear

# Both targets use the same archive and offline Hermes environment.
consumer: SCENARIO := --archive
consumer-smoke: SCENARIO := issue-work
consumer: consumer-released
consumer consumer-smoke: package
	$(RUN) --init --user hermes --env PYTHONPATH=/opt/hermes \
		--mount "type=bind,source=$(CURDIR)/dist/linear.tar.gz,target=/work/linear.tar.gz,readonly" \
		$(HERMES) tests/installed.py $(SCENARIO) /work/linear.tar.gz

typecheck:
	image=$$(docker build --quiet --build-arg HERMES=$(HERMES) checks) && \
	$(RUN) $(SOURCE) "$$image" -m mypy --cache-dir=/tmp/mypy --follow-imports=silent --strict plugins tests

.PHONY: released
released:
	$(RUN) $(SOURCE) --init --user hermes --env PYTHONPATH=/opt/hermes $(HERMES) tests/released.py
	$(RUN) $(SOURCE) --init --user hermes --env PYTHONPATH=/opt/hermes $(HERMES) tests/released.py --plain
	$(RUN) $(SOURCE) --init --user hermes --env PYTHONPATH=/opt/hermes $(HERMES) tests/released.py --independent
	$(RUN) $(SOURCE) --init --user hermes --env PYTHONPATH=/opt/hermes $(HERMES) tests/released.py --slack
	for change in scalar plugin native workspace; do \
		$(RUN) $(SOURCE) --init --user hermes --env PYTHONPATH=/opt/hermes $(HERMES) tests/released.py --slack $$change || exit 1; \
	done
	$(RUN) $(SOURCE) --init --user hermes --env PYTHONPATH=/opt/hermes $(HERMES) tests/released.py --delegated
	$(RUN) $(SOURCE) --init --user hermes --env PYTHONPATH=/opt/hermes $(HERMES) tests/released.py --delegation-stop

.PHONY: consumer-released
consumer-released: package
	$(RUN) --init --user hermes --env PYTHONPATH=/opt/hermes \
		--mount "type=bind,source=$(CURDIR)/dist/linear.tar.gz,target=/work/linear.tar.gz,readonly" \
		$(HERMES) tests/released.py /work/linear.tar.gz
	$(RUN) --init --user hermes --env PYTHONPATH=/opt/hermes \
		--mount "type=bind,source=$(CURDIR)/dist/linear.tar.gz,target=/work/linear.tar.gz,readonly" \
		$(HERMES) tests/released.py /work/linear.tar.gz --slack
	$(RUN) --init --user hermes --env PYTHONPATH=/opt/hermes \
		--mount "type=bind,source=$(CURDIR)/dist/linear.tar.gz,target=/work/linear.tar.gz,readonly" \
		$(HERMES) tests/released.py /work/linear.tar.gz --delegated

.PHONY: consumer-pickup
consumer-pickup: package
	for access in allowed no-grant no-tools no-read; do \
		$(RUN) --init --user hermes --env PYTHONPATH=/opt/hermes \
			--mount "type=bind,source=$(CURDIR)/dist/linear.tar.gz,target=/work/linear.tar.gz,readonly" \
			$(HERMES) tests/released.py /work/linear.tar.gz --independent $$access || exit 1; \
	done
