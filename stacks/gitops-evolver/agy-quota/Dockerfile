FROM python:3.11-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH="/usr/local/bin:/agy-home/.local/bin:${PATH}"

RUN apt-get update && apt-get install -y --no-install-recommends \
        bash \
        ca-certificates \
        curl \
        libsecret-1-0 \
    && rm -rf /var/lib/apt/lists/*

# Install Antigravity CLI (agy) for quota usage polling.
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

COPY app /app/app

RUN groupadd -g 1000 agyquota && useradd -u 1000 -g 1000 -M -d /agy-home -s /bin/bash agyquota \
    && mkdir -p /agy-home /data /work && chmod 777 /data /work

EXPOSE 8090

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8090"]
