# syntax=docker/dockerfile:1
FROM python:3.12-slim-trixie AS released
COPY --from=ghcr.io/astral-sh/uv:0.9.18 /uv /usr/local/bin/uv
ENV UV_PROJECT_ENVIRONMENT=/opt/released-venv UV_LINK_MODE=copy UV_COMPILE_BYTECODE=0
ARG UPGRADE_BASELINE_COMMIT=95ee5dfe95b1c1bed95ff28c4fcb5fcdc491e485
WORKDIR /opt/released-source
COPY --from=released-source source.tar /opt/released-source.tar
RUN python -c "import os, tarfile; expected=os.environ['UPGRADE_BASELINE_COMMIT']; a=tarfile.open('/opt/released-source.tar'); assert expected in ('95ee5dfe95b1c1bed95ff28c4fcb5fcdc491e485', 'ab1186ba4520d8837d1a8658041e05427b990b4d', 'f22429c0d7eaabc7568de9031b3cc4f80e73fceb', 'd8204c9e368336077396679a3019f7f300211e06', 'e72aaaa3cc7c15074b1f191c6e845a8008369b5d', '7c26cc9e451f16f2407b88c30ef5156b5c37f1b7'); assert a.pax_headers.get('comment') == expected; a.extractall('/opt/released-source', filter='data')"
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-install-project --no-dev --extra postgres \
    && uv build --wheel --out-dir /opt/released-wheels \
    && rm -f /opt/released-wheels/.gitignore

# Compose supplies the existing transaction image as a native build dependency.
# It contains candidate locked dependencies, candidate wheel and PostgreSQL 17.11.
FROM tools
COPY --from=released /opt/released-venv /opt/released-venv
COPY --from=released /opt/released-source /opt/released-source
COPY --from=released /opt/released-source.tar /opt/released-source.tar
COPY --from=released /opt/released-wheels /opt/released-wheels
WORKDIR /workspace
USER 10001:10001
CMD ["python", "-m", "qualification.upgrade.scenario"]
