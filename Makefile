# All project commands live here; run `make` to list them.

TFVARS  := cloud/terraform.tfvars
REGION   = $(shell awk -F '"' '/^gcp_region/ {print $$2}' $(TFVARS))
IMAGE    = $(shell awk -F '"' '/^docker_image/ {print $$2}' $(TFVARS))
SERVICE := terminus

.DEFAULT_GOAL := help
.PHONY: help test test-cloud test-pi typecheck format preview init plan apply deploy deploy-pi

help: ## Show available targets
	@awk -F ':.*## ' '/^[a-z-]+:.*## / {printf "  %-12s %s\n", $$1, $$2}' Makefile

test: test-cloud test-pi ## Run all tests

test-cloud: ## Run the cloud Python tests
	cd cloud && uv run pytest tests/

# The crate only compiles for Linux (udev, rppal), so instead of `cargo test`
# (which would need cross + Docker) this compiles the only module with tests.
test-pi: ## Run the Raspberry Pi Rust tests
	cd raspberry_pi && rustc --test src/console_format.rs -o /tmp/console_format_test
	/tmp/console_format_test
	rm /tmp/console_format_test

typecheck: ## Type-check cloud sources with pyright (same as CI)
	cd cloud && uv run pyright src/

format: ## Format cloud sources
	cd cloud && uv format

preview: ## Preview the file listing locally
	cd cloud && uv run scripts/preview_template.py

init: ## Initialize Terraform (first time only)
	cd cloud && terraform init

plan: ## Show pending infrastructure changes
	cd cloud && terraform plan

apply: ## Apply infrastructure changes
	cd cloud && terraform apply

deploy: ## Deploy the current image tag to Cloud Run (new revision, re-resolves the tag)
	gcloud run deploy $(SERVICE) --image $(IMAGE) --region $(REGION)

deploy-pi: ## Deploy the watcher to the Raspberry Pi
	cd raspberry_pi/ansible && ansible-playbook deploy.yml
