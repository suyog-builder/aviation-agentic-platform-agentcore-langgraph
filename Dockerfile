# AgentCore Runtime container. AgentCore Runtime requires linux/arm64 images.
#   docker buildx build --platform linux/arm64 -t <acct>.dkr.ecr.us-east-1.amazonaws.com/flightops-copilot:<git-sha> --push .
FROM public.ecr.aws/docker/library/python:3.12-slim AS build
ENV PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /build
COPY pyproject.toml README.md ./
COPY src ./src
RUN pip wheel --wheel-dir /wheels . "aws-opentelemetry-distro>=0.10"

FROM public.ecr.aws/docker/library/python:3.12-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 \
    POWERTOOLS_SERVICE_NAME=flightops-copilot \
    OTEL_PYTHON_DISTRO=aws_distro OTEL_PYTHON_CONFIGURATOR=aws_configurator
RUN useradd --uid 10001 --create-home agent
COPY --from=build /wheels /wheels
RUN pip install --no-cache-dir /wheels/* && rm -rf /wheels
USER agent
EXPOSE 8080
# opentelemetry-instrument ships traces/metrics to CloudWatch GenAI observability via ADOT.
CMD ["opentelemetry-instrument", "python", "-m", "flightops_agent.runtime_app"]
