FROM python:3.11-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH="/usr/local/bin:/data/home/.local/bin:${PATH}"

RUN apt-get update && apt-get install -y --no-install-recommends \
        bash \
        ca-certificates \
        curl \
        git \
        libsecret-1-0 \
    && rm -rf /var/lib/apt/lists/*

# Attempt official Antigravity CLI (agy) installation for headless personal quota usage.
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

RUN mkdir -p /vault /data /work && chmod 777 /data /work

EXPOSE 3040

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "3040"]
