FROM python:3.14-slim AS builder
WORKDIR /build
COPY requirements.txt .
RUN pip install --no-cache-dir --prefix=/install -r requirements.txt

FROM python:3.14-slim
RUN useradd -u 1000 -m appuser \
    && apt-get update -qq \
    && apt-get install -y --no-install-recommends curl \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY --from=builder /install /usr/local
COPY app ./app
COPY auth.dependencies.yaml .
ARG SOURCE_REVISION
RUN if [ -n "$SOURCE_REVISION" ]; then \
      test "${#SOURCE_REVISION}" -eq 40 || exit 1; \
      case "$SOURCE_REVISION" in *[!0-9a-f]*) exit 1;; esac; \
      printf '%s\n' "$SOURCE_REVISION" > /app/app/source-revision && chmod 0444 /app/app/source-revision; \
    fi
USER appuser
EXPOSE 4000
HEALTHCHECK --interval=30s --timeout=5s --retries=3 \
    CMD curl -fsS http://127.0.0.1:4000/health || exit 1
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "4000"]
