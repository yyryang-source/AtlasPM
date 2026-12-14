FROM ghcr.io/astral-sh/uv:0.13.12@sha256:9a080616fc96583cc7014041433121eec66b0e00d255a25b4d9ba81397716fbb AS uv
FROM python:3.13-slim-bookworm@sha256:f0fa218d5b06f9b9235024fa061cde2cb141f726de52134471053d2d9b5324a3 AS build
COPY --from=uv /uv /usr/local/bin/uv
WORKDIR /opt/app
COPY pyproject.toml uv.lock README.md LICENSE ./
COPY src/atlaspm ./src/atlaspm
ENV UV_NO_CACHE=1 UV_PYTHON_DOWNLOADS=never
RUN uv sync --locked --no-dev --no-editable --extra operations --extra calendar --extra portfolio && uv pip check

FROM python:3.13-slim-bookworm@sha256:f0fa218d5b06f9b9235024fa061cde2cb141f726de52134471053d2d9b5324a3
ARG REVISION
LABEL org.opencontainers.image.revision=$REVISION
ENV PATH="/opt/app/.venv/bin:$PATH" PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 HOME=/tmp OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1
COPY --from=build /opt/app/.venv /opt/app/.venv
COPY deploy/health.py /opt/app/health.py
RUN mkdir -p /state/local_data && chown 10001:10001 /state/local_data && chmod 700 /state/local_data
WORKDIR /state
USER 10001:10001
ENTRYPOINT ["atlaspm","system"]
CMD ["start"]
