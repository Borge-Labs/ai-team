ARG APP_VERSION=0.1.0
ARG VCS_REF=""

# Keep application contents identical across the OS-specific runtime targets.
FROM scratch AS application
COPY requirements.lock /requirements.lock
COPY requirements-browser.lock /requirements-browser.lock
COPY src/ /src/
COPY migrations/ /migrations/
COPY scripts/ /scripts/
COPY config/ /config/
COPY LICENSE /LICENSE

# Opt-in browser target. Playwright's bundled Chromium requires glibc and its
# Debian dependency installer. Chromium runs with --no-sandbox in this project;
# isolate this target as described in docs/privacy-threat-model.md.
FROM python:3.12-slim@sha256:423ed6ab25b1921a477529254bfeeabf5855151dc2c3141699a1bfc852199fbf AS browser

ARG APP_VERSION
ARG VCS_REF
ARG APP_UID=10001
ARG APP_GID=10001

LABEL org.opencontainers.image.source="https://github.com/Borge-Labs/ai-team" \
      org.opencontainers.image.description="Slack-first configurable multi-agent team coordinator" \
      org.opencontainers.image.licenses="MIT" \
      org.opencontainers.image.version="${APP_VERSION}" \
      org.opencontainers.image.revision="${VCS_REF}"

WORKDIR /app
ENV PYTHONPATH=/app/src \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HOME=/tmp \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright \
    PORT=8080

COPY --from=application /requirements.lock .
COPY --from=application /requirements-browser.lock .
RUN python -m pip install --no-cache-dir pip==26.1.2 \
    && python -m pip install --no-cache-dir --require-hashes -r requirements.lock \
    && python -m pip install --no-cache-dir --require-hashes -r requirements-browser.lock \
    && python -m playwright install --with-deps chromium \
    && chmod -R a+rX /ms-playwright

COPY --from=application /src/ ./src/
COPY --from=application /migrations/ ./migrations/
COPY --from=application /scripts/ ./scripts/
COPY --from=application /config/ ./config/
COPY --from=application /LICENSE /usr/share/licenses/ai-team/LICENSE

RUN groupadd --gid "${APP_GID}" app \
    && useradd --uid "${APP_UID}" --gid "${APP_GID}" --home-dir /tmp --shell /usr/sbin/nologin --no-create-home app \
    && install -d -o "${APP_UID}" -g "${APP_GID}" -m 0750 /data/artifacts

EXPOSE 8080
USER ${APP_UID}:${APP_GID}
CMD ["python", "-m", "ai_team.entrypoint"]

# Published/default runtime: musl-native, Chromium-free, and intentionally last
# so a plain `docker build` resolves to this target too.
FROM python:3.12-alpine@sha256:6d43704baacd1bfbe7c295d7f13079d5d8104ed33568873133f8fc69980419df AS runtime

ARG APP_VERSION
ARG VCS_REF
ARG APP_UID=10001
ARG APP_GID=10001

LABEL org.opencontainers.image.source="https://github.com/Borge-Labs/ai-team" \
      org.opencontainers.image.description="Slack-first configurable multi-agent team coordinator" \
      org.opencontainers.image.licenses="MIT" \
      org.opencontainers.image.version="${APP_VERSION}" \
      org.opencontainers.image.revision="${VCS_REF}"

WORKDIR /app
ENV PYTHONPATH=/app/src \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HOME=/tmp \
    PORT=8080

COPY --from=application /requirements.lock .
RUN apk add --no-cache crc32c=1.1.2-r3 \
    && apk add --no-cache --virtual .build-deps build-base=0.5-r4 crc32c-dev=1.1.2-r3 \
    && python -m pip install --no-cache-dir pip==26.1.2 \
    && python -m pip install --no-cache-dir --require-hashes -r requirements.lock \
    && python -c "import google_crc32c; assert google_crc32c.implementation == 'c'" \
    && python -c "import importlib.util; assert importlib.util.find_spec('playwright') is None" \
    && apk del .build-deps

COPY --from=application /src/ ./src/
COPY --from=application /migrations/ ./migrations/
COPY --from=application /scripts/ ./scripts/
COPY --from=application /config/ ./config/
COPY --from=application /LICENSE /usr/share/licenses/ai-team/LICENSE

RUN addgroup -S -g "${APP_GID}" app \
    && adduser -S -D -H -u "${APP_UID}" -G app -s /sbin/nologin app \
    && install -d -o "${APP_UID}" -g "${APP_GID}" -m 0750 /data/artifacts

EXPOSE 8080
USER ${APP_UID}:${APP_GID}
CMD ["python", "-m", "ai_team.entrypoint"]
