FROM python:3.11-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_CACHE_DIR=/work/uv-cache \
    PATH="/usr/local/bin:/agy-home/.local/bin:${PATH}"

RUN apt-get update && apt-get install -y --no-install-recommends \
        bash \
        build-essential \
        ca-certificates \
        cmake \
        curl \
        git \
        libsecret-1-0 \
        openssh-client \
        pkg-config \
    && rm -rf /var/lib/apt/lists/*

COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv

# Install Antigravity CLI (agy) for evolver-worker sandbox runs.
RUN set -eux; \
    HOME=/tmp/agy-install bash -c 'curl -fsSL https://antigravity.google/cli/install.sh | bash' || true; \
    if [ -x /tmp/agy-install/.local/bin/agy ]; then \
        cp /tmp/agy-install/.local/bin/agy /usr/local/bin/agy; \
        chmod 755 /usr/local/bin/agy; \
    fi; \
    rm -rf /tmp/agy-install

WORKDIR /app

COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

COPY evolver /app/evolver

RUN groupadd -g 1000 evolver && useradd -u 1000 -g 1000 -M -d /agy-home -s /bin/bash evolver \
    && mkdir -p /data /work /vault /agy-home /stacks-src && chmod 777 /data /work

EXPOSE 3050

CMD ["uvicorn", "evolver.web:app", "--host", "0.0.0.0", "--port", "3050"]
