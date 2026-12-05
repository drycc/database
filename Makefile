# Short name: Short name, following [a-zA-Z_], used all over the place.
# Some uses for short name:
# - Container image name
# - Kubernetes service, rc, pod, secret, volume names
SHORT_NAME := database
DRYCC_REGISTRY ?= ${DEV_REGISTRY}
IMAGE_PREFIX ?= drycc
PLATFORM ?= linux/amd64,linux/arm64
E2E_TIMEOUT ?= 45m
E2E_UPGRADE_TIMEOUT ?= 60m
E2E_KILL_AFTER ?= 5m
PG_MAJOR ?= 18
PG_MINOR ?= 6
PRELOAD_STACK_VERSION ?=

include versioning.mk

SHELL_SCRIPTS = $(shell find rootfs -type f -print)

# The following variables describe the containerized development environment
# and other build options
DEV_ENV_IMAGE := ${DEV_REGISTRY}/drycc/go-dev
DEV_ENV_WORK_DIR := /opt/drycc/go/src/${REPO_PATH}
DEV_ENV_CMD := podman run --rm -v ${CURDIR}:${DEV_ENV_WORK_DIR} -w ${DEV_ENV_WORK_DIR} ${DEV_ENV_IMAGE}
DEV_ENV_CMD_INT := podman run -it --rm -v ${CURDIR}:${DEV_ENV_WORK_DIR} -w ${DEV_ENV_WORK_DIR} ${DEV_ENV_IMAGE}

all: podman-build podman-push

# For cases where we're building from local
# We also alter the RC file to set the image name.
podman-build:
	podman build \
		--build-arg CODENAME=${CODENAME} \
		--build-arg PG_MAJOR=${PG_MAJOR} \
		--build-arg PG_MINOR=${PG_MINOR} \
		--build-arg PRELOAD_STACK_VERSION=${PRELOAD_STACK_VERSION} \
		-t ${IMAGE} .
	podman tag ${IMAGE} ${MUTABLE_IMAGE}

test: test-style

test-style:
	${DEV_ENV_CMD} shellcheck $(SHELL_SCRIPTS)

test-unit:
	python3 -m unittest discover -s tests -v

test-e2e:
	@command -v timeout >/dev/null 2>&1 && \
		timeout --version 2>/dev/null | grep -q 'GNU coreutils' || \
		{ echo "GNU timeout (coreutils) is required for test-e2e" >&2; exit 1; }
	PYTHONDONTWRITEBYTECODE=1 timeout --signal=INT --kill-after=$(E2E_KILL_AFTER) $(E2E_TIMEOUT) python3 tests/kind_e2e.py

test-e2e-upgrade:
	@command -v timeout >/dev/null 2>&1 && \
		timeout --version 2>/dev/null | grep -q 'GNU coreutils' || \
		{ echo "GNU timeout (coreutils) is required for test-e2e-upgrade" >&2; exit 1; }
	PYTHONDONTWRITEBYTECODE=1 timeout --signal=INT --kill-after=$(E2E_KILL_AFTER) $(E2E_UPGRADE_TIMEOUT) python3 tests/kind_pg_upgrade_e2e.py

.PHONY: all podman-build podman-push test test-unit test-e2e test-e2e-upgrade
