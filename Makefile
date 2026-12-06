# Bitcoin Tax Tracker — personal pipeline

YEAR ?= $(shell date +%Y)

.PHONY: all install build dashboard gains hooks test help

all: help

install:        ## Install project and dependencies in editable mode
	python3 -m pip install -e .

build:          ## Create or update the ledger from unsold import rows
	python3 scripts/build_ledger.py

dashboard:      ## Launch Streamlit dashboard
	streamlit run app.py

gains:          ## Form 8949 for YEAR (default this year)
	python3 scripts/report_8949.py --year $(YEAR)

hooks:          ## Install git hooks into .git/hooks
	install -m 755 .githooks/pre-commit .githooks/pre-push .githooks/check-restricted.sh .git/hooks/
	git config --unset-all core.hooksPath || true

test:           ## Run unit tests
	python3 -m unittest discover -s tests -v

help:           ## Show this help
	@echo "Targets:"
	@grep -E '^\w+.*##' $(MAKEFILE_LIST) | sed 's/:.*##/\t/' | sed 's/^/  /'
