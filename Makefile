.PHONY: generate shape-coverage test clean

generate: ## Assemble sample evidence files (static fixtures + dynamic) into .test-output/samples/
	@mkdir -p .test-output
	@bash scripts/generate-samples.sh

shape-coverage: ## Generate the Gemara shape/size coverage corpus into .test-output/
	@python3 scripts/generate-shape-coverage.py

test: ## Run sample generator unit tests (pip install -r test-requirements.txt; no AWS)
	@bash test/sample-generator.test.sh
	@python3 -m unittest discover -s test -p 'test_*.py' -v

clean: ## Remove generated test output
	@rm -rf .test-output
