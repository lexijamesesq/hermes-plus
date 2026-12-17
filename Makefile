HERMES := nousresearch/hermes-agent:v1.0.2@sha256:08cb9e4a747055943ab6e7d9c3940c1a622cd032e7bf2f0c63cf9afcb080158a
# Hosted runners can exhaust Docker Hub authentication limits.
ifeq ($(GITHUB_ACTIONS),true)
HERMES := mirror.gcr.io/$(HERMES)
endif

RUN := docker run --rm --network none --cap-drop ALL --security-opt no-new-privileges \
	--mount "type=bind,source=$(CURDIR)/tests,target=/work/tests,readonly" \
	--workdir /work --env PYTHONDONTWRITEBYTECODE=1 --entrypoint python

SOURCE := --mount "type=bind,source=$(CURDIR)/plugins,target=/work/plugins,readonly"

.PHONY: verify unit installed package consumer typecheck validate
verify: unit validate installed typecheck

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

consumer: package
	set -e; for scenario in issue-work issue-question issue-direction issue-resume issue-origin-stop issue-origin-control issue-effect issue-source issue-retry issue-plan-input issue-progress-input issue-notice-input issue-gateway-restart issue-approval issue-recover issue-read-receipt issue-lost-result issue-access-renewed issue-dismissed issue-limited-create issue-receipt-outage; do \
		echo "Testing packaged plugin: $$scenario"; \
		$(RUN) --init --user hermes --env PYTHONPATH=/opt/hermes \
			--mount "type=bind,source=$(CURDIR)/dist/linear.tar.gz,target=/work/linear.tar.gz,readonly" \
			$(HERMES) tests/installed.py "$$scenario" /work/linear.tar.gz; \
	done

typecheck:
	image=$$(docker build --quiet --build-arg HERMES=$(HERMES) checks) && \
	$(RUN) $(SOURCE) "$$image" -m mypy --cache-dir=/tmp/mypy --follow-imports=silent --strict plugins tests
