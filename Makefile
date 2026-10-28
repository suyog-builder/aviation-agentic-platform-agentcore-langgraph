.PHONY: install lint test demo build
install:
	python -m pip install -e ".[services,dev]"
lint:
	ruff check . && ruff format --check .
test:
	pytest -q
demo:
	python -m examples.local_demo
build:
	docker buildx build --platform linux/arm64 -t flightops-copilot:local .
