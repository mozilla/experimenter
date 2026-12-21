SHELL = /usr/bin/env bash

WAIT_FOR_DB = /experimenter/bin/wait-for-it.sh -t 30 db:5432 &&
WAIT_FOR_RUNSERVER = /experimenter/bin/wait-for-it.sh -t 30 localhost:7001 &&

COMPOSE_CIRRUS = [[ -n $$CIRRUS ]] && echo "-f docker-compose-cirrus.yml"
COMPOSE = docker compose -f docker-compose.yml $$(${COMPOSE_CIRRUS})
COMPOSE_RUN = ${COMPOSE} run --rm
COMPOSE_TEST = docker compose -f docker-compose-test.yml
COMPOSE_TEST_RUN = ${COMPOSE_TEST} run --rm
COMPOSE_PROD = docker compose -f docker-compose-prod.yml $$(${COMPOSE_CIRRUS})
COMPOSE_INTEGRATION = ${COMPOSE_PROD} -f docker-compose-integration-test.yml $$(${COMPOSE_CIRRUS})
COMPOSE_INTEGRATION_RUN = ${COMPOSE_INTEGRATION} run --rm
DOCKER_BUILD = docker buildx build
PYTEST_BASE_URL ?= https://nginx/nimbus/

# Extra flags for docker buildx build, per target. Override to add caching, --load, etc.
MEGAZORD_BUILD_FLAGS ?=
EXPERIMENTER_BUILD_FLAGS ?=
DEV_BUILD_FLAGS ?=
CIRRUS_BUILD_FLAGS ?=
SCHEMAS_BUILD_FLAGS ?=

# Interactive flags for docker run. Set to empty for non-TTY environments (CI).
DOCKER_RUN_INTERACTIVE ?= -ti

JOBS = 4
PARALLEL = parallel --halt now,fail=1 --jobs ${JOBS} {} :::
NOCOLOR= \033[0m
RED = \033[0;31m
GREEN = \033[0;32m
PAD = -------------------------------------------------\n
COLOR_CHECK = && echo "${GREEN}${PAD}All Checks Passed\n${PAD}${NOCOLOR}" || (echo "${RED}${PAD}Some Checks Failed\n${PAD}${NOCOLOR}";exit 1)
PYTHON_TEST = pytest --cov --cov-report term-missing
PYTHON_TYPECHECK = pyright experimenter/
PYTHON_CHECK_MIGRATIONS = python manage.py makemigrations --check --dry-run --noinput
PYTHON_MIGRATE = python manage.py migrate
ESLINT_NIMBUS_UI = npm run lint --workspace=@experimenter/nimbus_ui
ESLINT_FIX_NIMBUS_UI = npm run format --workspace=@experimenter/nimbus_ui
DJLINT_CHECK = djlint --check experimenter/nimbus_ui/ experimenter/glean/
DJLINT_FIX = djlint --reformat experimenter/nimbus_ui/ experimenter/glean/
RUFF_CHECK = ruff check experimenter/ manifesttool/ tests/
RUFF_FIX = ruff check --fix experimenter/ manifesttool/ tests/
RUFF_FORMAT_CHECK = ruff format --check --diff .
RUFF_FORMAT_FIX = ruff format .
CHECK_DOCS = python manage.py generate_docs --check=true
GENERATE_DOCS = python manage.py generate_docs
LOAD_COUNTRIES = python manage.py loaddata ./experimenter/base/fixtures/countries.json
LOAD_LOCALES = python manage.py loaddata ./experimenter/base/fixtures/locales.json
LOAD_LANGUAGES = python manage.py loaddata ./experimenter/base/fixtures/languages.json
LOAD_FEATURES = python manage.py load_feature_configs
GENERATE_TARGETING_CONFIGS = python manage.py generate_targeting_configs
EXPORT_TARGETING_SQL = python manage.py export_targeting_sql
LOAD_DUMMY_EXPERIMENTS = [[ -z $$SKIP_DUMMY ]] && python manage.py load_dummy_experiments || python manage.py load_dummy_tags
ENABLE_NEW_DELIVERY_MENU_FLAG = [[ -z $$ENABLE_NEW_DELIVERY_MENU ]] || python manage.py set_site_flag NEW_DELIVERY_MENU true

JETSTREAM_CONFIG_URL = https://github.com/mozilla/metric-hub/archive/main.zip

CLI_DIR = experimenter/experimenter/features/manifests/application-services
NIMBUS_CLI = $(CLI_DIR)/nimbus-cli

help:
	@echo "Please use 'make <target>' where <target> is one of the following commands."
	@echo
	@grep -E '^[a-zA-Z_-]+:.*?## .*$$' Makefile | sort | awk 'BEGIN {FS = ":.*?## "}; {printf "\033[36m%-30s\033[0m %s\n", $$1, $$2}'
	@echo
	@echo "Check the Makefile to know exactly what each target is doing."

ssl: nginx/key.pem nginx/cert.pem  ## Generate all SSL certificates

nginx/key.pem:
	openssl genrsa -out nginx/key.pem 4096

nginx/cert.pem: nginx/key.pem
	openssl req -new -x509 -nodes -sha256 -key nginx/key.pem \
		-subj "/C=US/ST=California/L=Mountain View/O=Mozilla/CN=experiment_local" \
		> nginx/cert.pem

secretkey:  ## Generate random key
	openssl rand -hex 24

auth_gcloud:  ## Login to GCloud
	gcloud auth login --update-adc

jetstream_config:
	curl -LJ -o experimenter/experimenter/outcomes/metric-hub.zip $(JETSTREAM_CONFIG_URL)
	rm -Rf experimenter/experimenter/outcomes/metric-hub-main
	rm -Rf experimenter/experimenter/segments/metric-hub-main
	rm -Rf experimenter/experimenter/metrics/metric-hub-main
	unzip -o -d experimenter/experimenter/outcomes experimenter/experimenter/outcomes/metric-hub.zip
	rm -Rf experimenter/experimenter/outcomes/metric-hub-main/.script/
	unzip -o -d experimenter/experimenter/segments experimenter/experimenter/outcomes/metric-hub.zip
	rm -Rf experimenter/experimenter/segments/metric-hub-main/.script/
	unzip -o -d experimenter/experimenter/metrics experimenter/experimenter/outcomes/metric-hub.zip
	rm -Rf experimenter/experimenter/metrics/metric-hub-main/.script/

feature_manifests: build_dev
	$(COMPOSE_RUN) --no-deps -e GITHUB_BEARER_TOKEN=$(GITHUB_BEARER_TOKEN) experimenter /experimenter/bin/manifest-tool.py fetch $(FETCH_ARGS)

firefox_versions: build_dev
	$(COMPOSE_RUN) --no-deps experimenter python manage.py update_firefox_versions

install_nimbus_cli:  ## Install Nimbus client
	mkdir -p $(CLI_DIR)
	. ./application-services/application-services.env; \
	ARCH=$$(uname -m); \
	OS=$$(uname | tr '[:upper:]' '[:lower:]'); \
	case "$$ARCH-$$OS" in \
		x86_64-darwin) TARGET=x86_64-apple-darwin ;; \
		arm64-darwin|aarch64-darwin) TARGET=aarch64-apple-darwin ;; \
		x86_64-linux) TARGET=x86_64-unknown-linux-gnu ;; \
		aarch64-linux) TARGET=aarch64-unknown-linux-gnu ;; \
		*) echo "Unsupported platform: $$ARCH-$$OS" >&2; exit 1 ;; \
	esac; \
	curl --proto '=https' --tlsv1.2 -fsSL \
		-o "$(CLI_DIR)/nimbus-cli.zip" \
		"https://firefox-ci-tc.services.mozilla.com/api/index/v1/task/project.application-services.v2.nimbus-cli.$${APPLICATION_SERVICES_BUILD_ID}/artifacts/public/build/nimbus-cli-$${TARGET}.zip"; \
	unzip -qjo "$(CLI_DIR)/nimbus-cli.zip" "$${TARGET}/release/nimbus-cli" -d $(CLI_DIR); \
	chmod +x $(NIMBUS_CLI); \
	rm -f "$(CLI_DIR)/nimbus-cli.zip"

addon_versions: build_dev
	$(COMPOSE_RUN) --no-deps experimenter python manage.py fetch_addon_versions

fetch_external_resources: jetstream_config install_nimbus_cli feature_manifests firefox_versions addon_versions  ## Fetch all external resources
	echo "External Resources Fetched"

update_kinto:  ## Update latest Kinto/Remote Settings container
	docker pull mozilla/kinto-dist:latest

compose_build:  ## Build containers
	$(COMPOSE) build

build_megazords:
	$(DOCKER_BUILD) $(MEGAZORD_BUILD_FLAGS) -f application-services/Dockerfile -t experimenter:megazords application-services/

update_application_services: build_megazords
	docker run \
		-v ./application-services/application-services.env:/application-services/application-services.env \
		experimenter:megazords \
		/application-services/update-application-services.sh

build_dev: ssl build_megazords
	$(DOCKER_BUILD) $(DEV_BUILD_FLAGS) --target dev -f experimenter/Dockerfile -t experimenter:dev experimenter/

build_integration_test: ssl build_megazords
	$(DOCKER_BUILD) -f experimenter/tests/integration/Dockerfile -t experimenter:integration-tests experimenter/

build_test: ssl build_megazords
	$(DOCKER_BUILD) $(EXPERIMENTER_BUILD_FLAGS) --target test -f experimenter/Dockerfile -t experimenter:test experimenter/

build_ui: ssl
	$(DOCKER_BUILD) --target ui -f experimenter/Dockerfile -t experimenter:ui experimenter/

build_prod: ssl build_megazords
	$(DOCKER_BUILD) $(EXPERIMENTER_BUILD_FLAGS) --target deploy -f experimenter/Dockerfile -t experimenter:deploy experimenter/

compose_stop:
	$(CIRRUS_ENABLE) $(COMPOSE) kill || true
	$(COMPOSE_INTEGRATION) kill || true
	$(COMPOSE_PROD) kill || true
	$(COMPOSE_TEST) kill || true

compose_rm:
	$(COMPOSE) rm -f -v || true
	$(COMPOSE_INTEGRATION) rm -f -v || true
	$(COMPOSE_PROD) rm -f -v || true
	$(COMPOSE_TEST) rm -f -v || true

docker_prune:
	docker container prune -f
	docker image prune -f
	docker volume prune -f
	docker volume rm $$(docker volume ls -qf dangling=true) || true

static_rm:  ## Remove statically generated files
	rm -Rf experimenter/node_modules
	rm -Rf experimenter/experimenter/nimbus_ui/static/node_modules/
	rm -Rf experimenter/experimenter/nimbus_ui/static/dist/

kill: compose_stop compose_rm docker_prune  ## Stop, remove, and prune containers
	echo "All containers removed!"

lint: build_test  ## Running linting on source code
	$(COMPOSE_TEST_RUN) experimenter sh -c '$(WAIT_FOR_DB) (${PARALLEL} "$(PYTHON_CHECK_MIGRATIONS)" "$(CHECK_DOCS)" "$(RUFF_FORMAT_CHECK)" "$(RUFF_CHECK)" "$(DJLINT_CHECK)" "$(ESLINT_NIMBUS_UI)" "$(PYTHON_TYPECHECK)" "$(PYTHON_TEST)") ${COLOR_CHECK}'; \
	status=$$?; \
	$(COMPOSE_TEST) down; \
	exit $$status

check: lint

export_targeting_sql: build_test  ## Export targeting SQL for BigQuery dry-run validation
	$(COMPOSE_TEST_RUN) --no-deps experimenter sh -c '$(EXPORT_TARGETING_SQL)' > targeting_sql.json; \
	status=$$?; \
	$(COMPOSE_TEST) down; \
	exit $$status

export_targeting_sql_fenix: build_test  ## Export Fenix targeting SQL for BigQuery dry-run validation
	$(COMPOSE_TEST_RUN) --no-deps experimenter sh -c '$(EXPORT_TARGETING_SQL) --app fenix' > targeting_sql_fenix.json; \
	status=$$?; \
	$(COMPOSE_TEST) down; \
	exit $$status

export_targeting_sql_ios: build_test  ## Export iOS targeting SQL for BigQuery dry-run validation
	$(COMPOSE_TEST_RUN) --no-deps experimenter sh -c '$(EXPORT_TARGETING_SQL) --app ios' > targeting_sql_ios.json; \
	status=$$?; \
	$(COMPOSE_TEST) down; \
	exit $$status

export_targeting_sql_all: build_test  ## Export targeting SQL for all apps (desktop, fenix, iOS) with a single image build
	$(COMPOSE_TEST_RUN) --no-deps experimenter sh -c '$(EXPORT_TARGETING_SQL)' > targeting_sql.json; \
	status1=$$?; \
	$(COMPOSE_TEST_RUN) --no-deps experimenter sh -c '$(EXPORT_TARGETING_SQL) --app fenix' > targeting_sql_fenix.json; \
	status2=$$?; \
	$(COMPOSE_TEST_RUN) --no-deps experimenter sh -c '$(EXPORT_TARGETING_SQL) --app ios' > targeting_sql_ios.json; \
	status3=$$?; \
	$(COMPOSE_TEST) down; \
	exit $$(( status1 | status2 | status3 ))

test: build_test  ## Run tests
	$(COMPOSE_TEST_RUN) experimenter sh -c '$(WAIT_FOR_DB) python manage.py test --parallel'; \
	status=$$?; \
	$(COMPOSE_TEST) down; \
	exit $$status
pytest: test

start: build_dev cirrus_build  ## Start containers
	$(COMPOSE) up

up: start

up_prod: build_prod cirrus_build
	$(COMPOSE_PROD) up

up_prod_detached: build_prod cirrus_build
	$(COMPOSE_PROD) up -d

up_db: build_dev
	$(COMPOSE) up db redis kinto autograph

up_django: build_dev
	$(COMPOSE) up nginx experimenter worker beat db redis kinto autograph

up_detached: build_dev cirrus_build
	$(COMPOSE) up -d

generate_docs: build_dev
	$(COMPOSE_RUN) --no-deps experimenter sh -c "$(GENERATE_DOCS)"

format: build_dev  ## Format source tree
	$(COMPOSE_RUN) --no-deps experimenter sh -c '${PARALLEL} "$(RUFF_FIX);$(DJLINT_FIX);$(RUFF_FORMAT_FIX)" "$(ESLINT_FIX_NIMBUS_UI)"'
code_format: format

makemigrations: build_dev
	$(COMPOSE_RUN) --no-deps experimenter python manage.py makemigrations

migrate: build_dev cirrus_build  ## Run database migrations
	$(COMPOSE_RUN) experimenter sh -c "$(WAIT_FOR_DB) $(PYTHON_MIGRATE)"

bash: build_dev cirrus_build
	$(COMPOSE_RUN) experimenter bash

refresh: kill build_dev cirrus_build compose_build refresh_db  ## Rebuild all containers and the database

refresh_db:  # Rebuild the database
	$(COMPOSE_RUN) -e SKIP_DUMMY=$$SKIP_DUMMY -e ENABLE_NEW_DELIVERY_MENU=$$ENABLE_NEW_DELIVERY_MENU experimenter bash -c '$(WAIT_FOR_DB) $(PYTHON_MIGRATE)&&$(LOAD_LOCALES)&&$(LOAD_COUNTRIES)&&$(LOAD_LANGUAGES)&&$(LOAD_FEATURES)&&$(GENERATE_TARGETING_CONFIGS)&&$(LOAD_DUMMY_EXPERIMENTS)&&$(ENABLE_NEW_DELIVERY_MENU_FLAG)'

dependabot_approve:
	echo "Install and configure the Github CLI https://github.com/cli/cli"
	gh pr list --author "app/dependabot" --json number --jq '.[].number' \
		| xargs -n1 -I{} sh -c 'gh pr review {} -a -b "@dependabot squash and merge" && (gh pr merge {} --auto --squash || gh pr merge {} --squash)'
	gh pr list --author "app/experimenter-github-app" --json number --jq '.[].number' \
		| xargs -n1 -I{} sh -c 'gh pr review {} -a && (gh pr merge {} --auto --squash || gh pr merge {} --squash)'

# integration tests
integration_shell:
	$(COMPOSE_INTEGRATION_RUN) firefox bash

integration_sdk_shell: build_prod build_integration_test
	$(COMPOSE_INTEGRATION_RUN) rust-sdk bash

integration_vnc_shell: build_prod
	$(COMPOSE_INTEGRATION) up -d firefox
	$(COMPOSE_INTEGRATION) exec firefox bash

# Run a specific integration test locally via VNC.
# Usage: make integration_test_vnc TEST="test_archive_experiment[FIREFOX_DESKTOP]"
integration_test_vnc: build_prod
	cp .env.integration-tests .env
	SKIP_DUMMY=1 $(MAKE) refresh up_prod_detached
	@echo ""
	@echo "=========================================="
	@echo "Connect VNC to watch the test:"
	@echo "  VNC:   vnc://localhost:5900 (password: secret)"
	@echo "  noVNC: http://localhost:7902 (password: secret)"
	@echo ""
	@echo "Then run: ./experimenter/tests/nimbus_integration_tests.sh"
	@echo "=========================================="
	@echo ""
	PYTEST_ARGS="-k $(TEST) --reruns 0 --base-url $(PYTEST_BASE_URL)" \
	PYTEST_BASE_URL="$(PYTEST_BASE_URL)" \
	$(COMPOSE_INTEGRATION) up -d firefox
	$(COMPOSE_INTEGRATION) exec firefox bash

integration_test_nimbus_desktop: build_prod
	MOZ_HEADLESS=1 $(COMPOSE_INTEGRATION_RUN) firefox sh -c "FIREFOX_CHANNEL=$(FIREFOX_CHANNEL) PYTEST_SENTRY_DSN=$(PYTEST_SENTRY_DSN) PYTEST_SENTRY_ALWAYS_REPORT=$(PYTEST_SENTRY_ALWAYS_REPORT) ./experimenter/tests/nimbus_integration_tests.sh"

integration_test_nimbus_fenix:
	uv sync --project experimenter/tests --no-install-project
	mkdir -p experimenter/tests/integration/test-reports
	cd experimenter/tests && uv run pytest -m fenix_enrollment -o addopts= -p no:rerunfailures --junitxml=integration/test-reports/fenix_enrollment.xml integration/nimbus/android $(PYTEST_ARGS)

integration_test_nimbus_ios:
	cd experimenter/tests && uv run pytest -m ios_enrollment -o addopts= -p no:rerunfailures integration/nimbus/ios $(PYTEST_ARGS)

# cirrus
CIRRUS_ENABLE = export CIRRUS=1 &&
CIRRUS_RUFF_FORMAT_CHECK = ruff format --check --diff .
CIRRUS_RUFF_FORMAT_FIX = ruff format .
CIRRUS_RUFF_CHECK = ruff check .
CIRRUS_RUFF_FIX = ruff check --fix .
CIRRUS_PYTEST = pytest . --cov-config=.coveragerc --cov=cirrus --cov-branch --cov-report json:cirrus_coverage.json --junitxml=cirrus_pytest.xml -v
CIRRUS_PYTHON_TYPECHECK = pyright -p .
CIRRUS_PYTHON_TYPECHECK_CREATESTUB = pyright -p . --createstub cirrus
CIRRUS_GENERATE_DOCS = python cirrus/generate_docs.py

cirrus_build: build_megazords
	$(CIRRUS_ENABLE) $(DOCKER_BUILD) $(CIRRUS_BUILD_FLAGS) --target deploy -f cirrus/server/Dockerfile -t cirrus:deploy --build-context=fml=experimenter/experimenter/features/manifests/ cirrus/server/

cirrus_build_dev: build_megazords
	$(CIRRUS_ENABLE) $(DOCKER_BUILD) --target dev -f cirrus/server/Dockerfile -t cirrus:dev --build-context=fml=experimenter/experimenter/features/manifests/ cirrus/server/

cirrus_build_test: build_megazords
	$(CIRRUS_ENABLE) $(DOCKER_BUILD) $(CIRRUS_BUILD_FLAGS) --target deploy -f cirrus/server/Dockerfile -t cirrus:deploy --build-context fml=experimenter/experimenter/features/manifests/ cirrus/server/

cirrus_bash: cirrus_build_dev
	docker run --rm -ti -v ./cirrus/server:/cirrus -v /cirrus/cirrus/glean cirrus:dev bash

cirrus_up: cirrus_build
	$(CIRRUS_ENABLE) $(COMPOSE) up cirrus

cirrus_up_detached: cirrus_build
	$(CIRRUS_ENABLE) $(COMPOSE) up -d cirrus

cirrus_down:
	$(CIRRUS_ENABLE) $(COMPOSE) down cirrus

cirrus_test: cirrus_build_test
	$(CIRRUS_ENABLE) $(COMPOSE_TEST_RUN) cirrus sh -c '$(CIRRUS_PYTEST)'

cirrus_check: cirrus_lint

cirrus_lint: cirrus_build_test
	$(CIRRUS_ENABLE) $(COMPOSE_TEST_RUN) cirrus sh -c "$(CIRRUS_RUFF_FORMAT_CHECK) && $(CIRRUS_RUFF_CHECK) && $(CIRRUS_PYTHON_TYPECHECK) && $(CIRRUS_PYTEST) && $(CIRRUS_GENERATE_DOCS) --check"

cirrus_code_format: cirrus_build
	$(CIRRUS_ENABLE) $(COMPOSE_RUN) cirrus sh -c '$(CIRRUS_RUFF_FORMAT_FIX) && $(CIRRUS_RUFF_FIX)'

cirrus_typecheck_createstub: cirrus_build
	$(CIRRUS_ENABLE) $(COMPOSE_RUN) cirrus sh -c '$(CIRRUS_PYTHON_TYPECHECK_CREATESTUB)'

cirrus_generate_docs: cirrus_build
	$(CIRRUS_ENABLE) $(COMPOSE_RUN) cirrus sh -c '$(CIRRUS_GENERATE_DOCS)'

# nimbus schemas package
SCHEMAS_ENV ?=  # This is empty by default
SCHEMAS_VERSION = \$$(cat VERSION)
SCHEMAS_RUN = docker run --rm $(DOCKER_RUN_INTERACTIVE) $(SCHEMAS_ENV) -v ./schemas:/schemas -v /schemas/node_modules schemas:dev sh -c
SCHEMAS_BLACK = black --check --diff .
SCHEMAS_RUFF = ruff check .
SCHEMAS_DIFF_PYDANTIC = \
	mkdir -p /tmp/schemas-diff/ && \
	python generate_json_schema.py \
		--output /tmp/schemas-diff/ && \
	( \
		diff ./index.d.ts /tmp/schemas-diff/index.d.ts && \
		diff -r ./types/ /tmp/schemas-diff/types/ && \
		diff -r ./schemas /tmp/schemas-diff/schemas/ \
	) || ( \
		echo schemas packages are out of out of sync\: run make schemas_build; \
		exit 1 \
	) && \
	echo 'Done. No problems found in schemas.'
SCHEMAS_TEST = pytest
SCHEMAS_FORMAT = ruff check --fix . && black .
SCHEMAS_GENERATE = python generate_json_schema.py
SCHEMAS_DIST_PYPI = uv build
SCHEMAS_DEPLOY_PYPI = twine upload --skip-existing dist/*;
SCHEMAS_VERSION_PYPI = uv version ${SCHEMAS_VERSION};
SCHEMAS_VERSION_NPM = npm version --allow-same-version ${SCHEMAS_VERSION};

schemas_docker_build:  ## Build schemas docker image
	$(DOCKER_BUILD) $(SCHEMAS_BUILD_FLAGS) --target dev -f schemas/Dockerfile -t schemas:dev schemas/

schemas_build: schemas_docker_build  ## Build the mozilla_nimbus_schemas packages.
	$(SCHEMAS_RUN) "$(SCHEMAS_GENERATE) && $(SCHEMAS_DIST_PYPI)"

schemas_bash: schemas_docker_build
	$(SCHEMAS_RUN) "bash"

schemas_format: schemas_docker_build  ## Format schemas source tree
	$(SCHEMAS_RUN) "$(SCHEMAS_FORMAT)"

schemas_lint: schemas_docker_build  ## Lint schemas source tree
	$(SCHEMAS_RUN) "$(SCHEMAS_BLACK) && $(SCHEMAS_RUFF) && $(SCHEMAS_DIFF_PYDANTIC) && $(SCHEMAS_GENERATE) && $(SCHEMAS_TEST)"

schemas_check: schemas_lint

schemas_generate: schemas_docker_build
	$(SCHEMAS_RUN) "$(SCHEMAS_GENERATE)"


schemas_deploy_pypi: schemas_build
	$(SCHEMAS_RUN) "$(SCHEMAS_DEPLOY_PYPI)"

schemas_version_pypi: schemas_docker_build
	$(SCHEMAS_RUN) "$(SCHEMAS_VERSION_PYPI)"

schemas_version_npm: schemas_docker_build
	$(SCHEMAS_RUN) "$(SCHEMAS_VERSION_NPM)"

schemas_version: schemas_version_pypi schemas_version_npm
