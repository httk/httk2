PYTHON ?= python3
DIST_DIR ?= dist

# Module-workspace helpers: check out and operate on the repositories under
# $(MODULES_DIR). The default modules are cloned by "make checkout" when absent
# and are listed in dependency order. Any other repository found there is
# picked up automatically: one carrying the httk-module-template release
# infrastructure (tools/check_release.py) is a release module, released from
# develop by the coordinated targets when that branch exists. The template
# itself ($(HTTK_TEMPLATE_REPOSITORIES)) carries that infrastructure but is never
# installed or released; it is managed as a development repository. Branch selection
# is explicit; pull, fetch, and push use the current branches and remote settings.
MODULES_DIR ?= modules
HTTK_GIT_BASE ?= https://github.com/httk
HTTK_DEFAULT_MODULES ?= httk-core httk-store httk-atomistic httk-analyse httk-serve httk-workflow
HTTK_DOCS_REPOSITORY ?= httk.github.io
HTTK_TEMPLATE_REPOSITORIES ?= httk-module-template
HTTK_CHECKED_OUT := $(notdir $(patsubst %/.git,%,$(wildcard $(MODULES_DIR)/*/.git)))
HTTK_MODULES ?= $(HTTK_DEFAULT_MODULES) $(sort $(foreach r,\
	$(filter-out $(HTTK_DEFAULT_MODULES) $(HTTK_DOCS_REPOSITORY) $(HTTK_TEMPLATE_REPOSITORIES),$(HTTK_CHECKED_OUT)),\
	$(if $(wildcard $(MODULES_DIR)/$(r)/tools/check_release.py),$(r))))
HTTK_DEV_REPOSITORIES ?= $(filter-out $(HTTK_MODULES) $(HTTK_DOCS_REPOSITORY),$(HTTK_CHECKED_OUT))
HTTK_REPOSITORIES ?= $(HTTK_MODULES) $(HTTK_DOCS_REPOSITORY) $(HTTK_DEV_REPOSITORIES)
HTTK_CHECKOUT_BRANCH = develop
HTTK_CHECKOUT_REFS = .:$(HTTK_CHECKOUT_BRANCH) $(foreach r,$(HTTK_REPOSITORIES),\
	$(MODULES_DIR)/$(r):$(if $(filter $(HTTK_DOCS_REPOSITORY),$(r)),main,$(HTTK_CHECKOUT_BRANCH)))
GIT_USER_NAME ?= Rickard Armiento
GIT_USER_EMAIL ?= rickard-gpg@armiento.net
READ_PROJECT_VERSION = $(PYTHON) -c 'import sys, tomllib; print(tomllib.load(sys.stdin.buffer)["project"]["version"])'
# Print those of the extras named as arguments that a pyproject.toml on stdin declares.
READ_PROJECT_EXTRAS = $(PYTHON) -c 'import sys, tomllib; declared = tomllib.load(sys.stdin.buffer)["project"].get("optional-dependencies", {}); print(",".join(e for e in sys.argv[1:] if e in declared))'
RELEASE_STATE ?= .release-batch.json
DOCS_BASE_URL ?= https://docs.httk.org
RELEASE_BATCH = $(PYTHON) -m tools.release --state "$(RELEASE_STATE)"

# Run "git $(1)" in every checked-out repository; report missing checkouts and
# fail at the end if anything failed.
define git_foreach
	@fail=0; for r in $(HTTK_REPOSITORIES); do \
	  if [ -e "$(MODULES_DIR)/$$r/.git" ]; then \
	    echo "== $$r ($$(git -C "$(MODULES_DIR)/$$r" branch --show-current))"; \
	    git -C "$(MODULES_DIR)/$$r" $(1) || fail=1; \
	  else \
	    echo "== $$r: not checked out (run 'make checkout')"; fail=1; \
	  fi; \
	done; exit $$fail
endef

.PHONY: clean dist-clean dist dist-check release-check release-prepare checkout checkout-develop checkout-main update-submodules fetch pull push \
	install install-minimal install-develop install-full ssh-push-remotes ci release-check-all release-docs-build release-aggregate-docs-build release-pypi-ci release-merge-tag-and-push-main release-final-check status

checkout: checkout-develop

checkout-develop: HTTK_CHECKOUT_BRANCH = develop
checkout-main: HTTK_CHECKOUT_BRANCH = main

checkout-develop checkout-main:
	@mkdir -p $(MODULES_DIR)
	@for spec in $(HTTK_CHECKOUT_REFS); do \
	  repo=$${spec%:*}; branch=$${spec#*:}; name=$$(basename "$$repo"); \
	  if [ ! -e "$$repo/.git" ]; then \
	    echo "== $$name: cloning"; \
	    git clone "$(HTTK_GIT_BASE)/$$name.git" "$$repo" || exit 1; \
	  fi; \
	  if git -C "$$repo" show-ref --verify --quiet "refs/heads/$$branch"; then \
	    echo "== $$name: switching to $$branch"; \
	    git -C "$$repo" switch "$$branch" || exit 1; \
	  else \
	    git -C "$$repo" ls-remote --exit-code --heads origin "refs/heads/$$branch" >/dev/null; result=$$?; \
	    if [ "$$result" -eq 2 ]; then \
	      echo "== $$name: no $$branch branch; keeping $$(git -C "$$repo" branch --show-current)"; \
	      continue; \
	    fi; \
	    [ "$$result" -eq 0 ] || exit 1; \
	    echo "== $$name: switching to $$branch"; \
	    git -C "$$repo" fetch origin "refs/heads/$$branch:refs/remotes/origin/$$branch" || exit 1; \
	    git -C "$$repo" switch --no-track -c "$$branch" "origin/$$branch" || exit 1; \
	    git -C "$$repo" config "branch.$$branch.remote" origin || exit 1; \
	    git -C "$$repo" config "branch.$$branch.merge" "refs/heads/$$branch" || exit 1; \
	  fi; \
	done

fetch:
	$(call git_foreach,fetch)

ssh-push-remotes:
	$(PYTHON) -m tools.workspace_remotes . $(foreach r,$(HTTK_REPOSITORIES),"$(MODULES_DIR)/$(r)")

pull:
	@git pull --ff-only --tags --no-recurse-submodules
	$(call git_foreach,pull --ff-only --tags --no-recurse-submodules)

update-submodules:
	@git -C "$(MODULES_DIR)/$(HTTK_DOCS_REPOSITORY)" submodule update --init --recursive

push:
	@git push
	$(call git_foreach,push)

# Editable installs of the release modules, the documentation site and this
# metapackage (not the other development repositories, which are not httk
# distributions), each with those of the selected extras it declares: install
# takes the runtime [default] extras, install-develop adds the [dev] tooling,
# and install-full adds the [ci] integrations plus [docs] and [release], so the
# shared environment can run every module's "make ci", documentation builds and
# release checks. install-minimal takes no extras and skips the metapackage,
# whose own requirements name the [default] extras.
HTTK_INSTALL_EXTRAS = default
HTTK_INSTALL_METAPACKAGE = .
install-minimal: HTTK_INSTALL_EXTRAS =
install-minimal: HTTK_INSTALL_METAPACKAGE =
install-develop: HTTK_INSTALL_EXTRAS = default dev
install-full: HTTK_INSTALL_EXTRAS = default dev ci docs release

install install-minimal install-develop install-full:
	@$(PYTHON) tools/check_install_environment.py
	@set -eu; set --; \
	for repo in $(foreach r,$(HTTK_MODULES) $(HTTK_DOCS_REPOSITORY),$(MODULES_DIR)/$(r)) $(HTTK_INSTALL_METAPACKAGE); do \
	  test -e "$$repo/.git" || { \
	    echo "== $$repo: not checked out (run 'make checkout')"; exit 1; }; \
	  test -f "$$repo/pyproject.toml" || { echo "== $$repo: no pyproject.toml; skipped"; continue; }; \
	  extras="$$($(READ_PROJECT_EXTRAS) $(HTTK_INSTALL_EXTRAS) < "$$repo/pyproject.toml")"; \
	  requirement="$$repo"; \
	  test -z "$$extras" || requirement="$$repo[$$extras]"; \
	  echo "== installing $$repo (editable, extras: $${extras:-none})"; \
	  set -- "$$@" --editable "$$requirement"; \
	done; \
	$(PYTHON) -m pip install "$$@"

# Simulation-code support (httk-workflow-<code>) is opt-in: "make checkout"
# does not clone it. install-<code> clones httk-workflow-<code> when absent,
# selecting the branch the httk-workflow checkout is on where it exists, and
# then runs "make install", which installs every checked-out release module,
# including code support added earlier. install-codes adds all of them;
# install-phonopy also clones vasp, which it depends on.
HTTK_CODES ?= abinit cp2k gromacs lammps orca phonopy qe vasp
HTTK_CODE_INSTALL_TARGETS = $(addprefix install-,$(HTTK_CODES))
HTTK_CODE_BRANCH = $(or $(shell git -C "$(MODULES_DIR)/httk-workflow" branch --show-current 2>/dev/null),develop)
HTTK_CODE_CHECKOUT_REFS = $(foreach c,$(HTTK_INSTALL_CODES),$(if $(wildcard $(MODULES_DIR)/httk-workflow-$(c)/.git),,\
	$(MODULES_DIR)/httk-workflow-$(c):$(HTTK_CODE_BRANCH)))
install-codes: HTTK_INSTALL_CODES = $(HTTK_CODES)
$(HTTK_CODE_INSTALL_TARGETS): HTTK_INSTALL_CODES = $(@:install-%=%)
install-phonopy: HTTK_INSTALL_CODES = phonopy vasp

.PHONY: install-codes $(HTTK_CODE_INSTALL_TARGETS)
install-codes $(HTTK_CODE_INSTALL_TARGETS):
	@$(MAKE) --no-print-directory checkout-develop HTTK_CHECKOUT_REFS="$(strip $(HTTK_CODE_CHECKOUT_REFS))"
	@$(MAKE) --no-print-directory install

dist-clean:
	rm -rf build $(DIST_DIR) *.egg-info

clean: dist-clean
	find . -name "*.pyc" -print0 | xargs -0 rm -f
	find . -name "*~" -print0 | xargs -0 rm -f
	find . -name "__pycache__" -print0 | xargs -0 rm -rf

dist: dist-clean
	$(PYTHON) -m build --outdir $(DIST_DIR)

dist-check: dist
	$(PYTHON) -m twine check --strict $(DIST_DIR)/*

# The metapackage ships no code or docs, so there is nothing to check beyond the
# built distribution metadata.
release-check: dist-check

release-prepare:
	@version="$$($(READ_PROJECT_VERSION) < pyproject.toml)"; \
	  test "$(VERSION)" = "v$$version" || { \
	    echo "error: VERSION=$(VERSION) does not match v$$version"; exit 1; }
	@$(MAKE) release-check

# The batch matrix deliberately excludes documentation. Later commands reuse
# the recorded exact commits and reject changes outside documentation.
ci:
	$(PYTHON) -m unittest discover -s tools -p 'test_*.py'

# PYTHONS="3.15" (or "3.12 3.15", ...) limits release-check-all to those
# code-matrix Python versions; the batch state records the versions checked.
PYTHONS ?=
release-check-all:
	$(RELEASE_BATCH) check --modules-dir "$(MODULES_DIR)" --modules $(HTTK_MODULES) \
	  $(if $(strip $(PYTHONS)),--pythons $(PYTHONS))

release-docs-build:
	$(RELEASE_BATCH) docs --base-url "$(DOCS_BASE_URL)"

release-aggregate-docs-build:
	$(RELEASE_BATCH) aggregate-docs --site "$(MODULES_DIR)/$(HTTK_DOCS_REPOSITORY)" --base-url "$(DOCS_BASE_URL)"

# Run in the development environment (needs uv, make and network): the next
# release group's GitHub CI legs with every dependency from PyPI.
release-pypi-ci:
	$(RELEASE_BATCH) pypi-ci

# Git only (python3 stdlib, git, gpg): runs outside any venv or sandbox.
release-merge-tag-and-push-main:
	$(RELEASE_BATCH) publish --user-name "$(GIT_USER_NAME)" --user-email "$(GIT_USER_EMAIL)"

# After every group is published: test all modules against the PyPI-installed
# metapackage. FINAL_CHECK_MODULES="httk-core httk-store" limits the modules.
FINAL_CHECK_MODULES ?=
release-final-check:
	$(RELEASE_BATCH) final-check --modules-dir "$(MODULES_DIR)" $(if $(strip $(FINAL_CHECK_MODULES)),--modules $(FINAL_CHECK_MODULES))

status:
	ls modules | xargs -i bash -c "echo -e \"\n\n== {}\"; git -C modules/{} status"
