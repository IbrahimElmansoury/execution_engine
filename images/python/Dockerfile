ARG PYTHON_VERSION=3.14
ARG UV_VERSION=0.13.1

FROM ghcr.io/astral-sh/uv:${UV_VERSION} AS uv

FROM python:${PYTHON_VERSION}-slim

ARG POETRY_VERSION=2.5.3
ARG PIPENV_VERSION=2026.12.6
ARG PDM_VERSION=2.29.8

# --------------------------------------------------
# Environment Configuration
# --------------------------------------------------

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONNOUSERSITE=1 \
    UV_TOOL_DIR=/opt/uv/tools \
    UV_TOOL_BIN_DIR=/usr/local/bin \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    HOME=/home/runner \
    UV_CACHE_DIR=/tmp/uv-cache \
    PIP_CACHE_DIR=/tmp/pip-cache

# --------------------------------------------------
# Install uv
# --------------------------------------------------

COPY --from=uv /uv /uvx /usr/local/bin/

# --------------------------------------------------
# System Engineering Utilities
# --------------------------------------------------

RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential \
    ca-certificates \
    curl \
    file \
    git \
    jq \
    libffi-dev \
    libssl-dev \
    passwd \
    pkg-config \
    procps \
    unzip \
    wget \
    zip \
    && rm -rf /var/lib/apt/lists/*

# --------------------------------------------------
# Python Package Managers
# --------------------------------------------------

RUN uv tool install --python /usr/local/bin/python \
        "poetry==${POETRY_VERSION}" \
    && uv tool install --python /usr/local/bin/python \
        "pipenv==${PIPENV_VERSION}" \
    && uv tool install --python /usr/local/bin/python \
        "pdm==${PDM_VERSION}"

# --------------------------------------------------
# Testing Tools
# --------------------------------------------------

# --------------------------------------------------
# Testing Tools
# --------------------------------------------------

RUN uv tool install \
        --python /usr/local/bin/python \
        --with "pytest-cov==7.1.0" \
        --with "coverage==7.18.0" \
        --with "pytest-xdist==3.8.0" \
        --with "pytest-asyncio==1.5.0" \
        --with "pytest-mock==3.17.0" \
        --with "pytest-benchmark==5.3.1" \
        --with "hypothesis==6.170.40" \
        "pytest==9.2.0" \
    && uv tool install \
        --python /usr/local/bin/python \
        "coverage==7.18.0"

# --------------------------------------------------
# Code Quality & Static Analysis
# --------------------------------------------------

RUN uv tool install --python /usr/local/bin/python "ruff==0.17.7" \
    && uv tool install --python /usr/local/bin/python "flake8==7.5.0" \
    && uv tool install --python /usr/local/bin/python "pylint==4.2.0" \
    && uv tool install --python /usr/local/bin/python "mypy==2.4.1" \
    && uv tool install --python /usr/local/bin/python "bandit==1.9.4"

# --------------------------------------------------
# Advanced Testing & Automation
# --------------------------------------------------

RUN uv tool install --python /usr/local/bin/python "mutmut==3.10.0" \
    && uv tool install --python /usr/local/bin/python "tox==4.68.3" \
    && uv tool install --python /usr/local/bin/python "nox==2026.10.20" \
    && uv tool install --python /usr/local/bin/python "locust==2.46.6"
    
# --------------------------------------------------
# Non-root Execution User
# --------------------------------------------------

RUN groupadd --gid 10001 runner \
    && useradd \
        --uid 10001 \
        --gid 10001 \
        --create-home \
        --shell /usr/sbin/nologin \
        runner \
    && mkdir -p /tmp/uv-cache /tmp/pip-cache /workspace \
    && chown -R runner:runner /home/runner \
        /tmp/uv-cache /tmp/pip-cache /workspace


# --------------------------------------------------
# Runtime Defaults
# --------------------------------------------------

WORKDIR /workspace

USER runner

CMD ["python", "--version"]
