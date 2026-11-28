# syntax=docker/dockerfile:1.7

# ---------- build ---------------------------------------------------------
# --platform pin: the `lambda` stage below is arm64 (public.ecr.aws/lambda/
# python:3.13 is multi-arch but the AppFunction Architectures=[arm64]). The
# build stage must also be arm64 or wheels copied forward will segfault at
# Lambda cold start. Default `runtime`/`local` target unaffected because
# docker build picks --target independently.
FROM --platform=linux/arm64 python:3.13-slim AS build
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /build

# Install build deps only in this stage; runtime layer stays minimal.
RUN apt-get update \
 && apt-get install -y --no-install-recommends build-essential \
 && rm -rf /var/lib/apt/lists/*

COPY requirements.txt ./
RUN pip install --prefix=/install -r requirements.txt

# Copy the source last so pip install caches well.
COPY pyproject.toml ./
COPY praj ./praj
RUN pip install --prefix=/install .

# ---------- runtime -------------------------------------------------------
FROM python:3.13-slim AS runtime
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PRAJ_ENV=prod \
    PRAJ_SERVICE_NAME=praj-document-intelligence \
    PATH="/usr/local/bin:/usr/local/sbin:/usr/bin:/bin:/sbin"

# Create a non-root runtime user.
RUN groupadd --system --gid 1001 praj \
 && useradd --system --uid 1001 --gid 1001 --home /app --shell /sbin/nologin praj

WORKDIR /app

# Copy installed deps + app from build stage.
COPY --from=build /install /usr/local

# Curl for the healthcheck only.
RUN apt-get update \
 && apt-get install -y --no-install-recommends curl \
 && rm -rf /var/lib/apt/lists/* \
 && mkdir -p /app \
 && chown -R praj:praj /app

USER praj

EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD curl --fail --silent --show-error http://127.0.0.1:8080/health || exit 1

# The uvicorn access-log uses the OTel interceptor configured in praj.observability.
CMD ["uvicorn", "praj.access:app", \
     "--host", "0.0.0.0", \
     "--port", "8080", \
     "--proxy-headers", \
     "--forwarded-allow-ips=*", \
     "--access-log", \
     "--no-server-header"]

# ---------- lambda --------------------------------------------------------
# AWS Lambda container-image target. arm64 base image for ~20% faster Python
# starts at lower $/GB-s than x86_64. Built with:
#   docker build --target lambda -f docker/Dockerfile -t praj-api-lambda:<tag> .
# Default target remains `runtime` (uvicorn) so docker compose build is untouched.
FROM --platform=linux/arm64 public.ecr.aws/lambda/python:3.13 AS lambda
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PRAJ_ENV=prod \
    PRAJ_SERVICE_NAME=praj-document-intelligence

# Copy the already-installed deps + source from the build stage. The Lambda
# base image installs site-packages at /var/lang/lib/python3.13/site-packages;
# the build stage used --prefix=/install so its layout is /install/lib/pythonX.Y/
# and /install/bin — copy only site-packages into the Lambda runtime path, and
# the praj package into /var/task so Lambda's default LAMBDA_TASK_ROOT finds it.
COPY --from=build /install/lib/python3.13/site-packages /var/lang/lib/python3.13/site-packages
COPY --from=build /build/praj /var/task/praj
# alembic.ini is read by the `{"action":"migrate"}` sidecar in
# praj.lambda_handler; its `script_location` points at praj/data/migrations
# which is already in /var/task/praj.
COPY alembic.ini /var/task/alembic.ini

# Mangum adapter is the entrypoint; FastAPI app lives at praj.access:app.
CMD ["praj.lambda_handler.handler"]
