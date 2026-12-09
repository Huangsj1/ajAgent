FROM python:3.12-slim

RUN apt-get update && apt-get install -y --no-install-recommends ripgrep \
    && rm -rf /var/lib/apt/lists/* \
    && pip install --no-cache-dir 'pytest>=8,<9'
ENV PYTHONDONTWRITEBYTECODE=1 HOME=/tmp PYTEST_ADDOPTS="-p no:cacheprovider"
WORKDIR /workspace
USER 10001:10001
