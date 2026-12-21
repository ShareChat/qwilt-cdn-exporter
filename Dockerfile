# Small, non-root image. Configure with QWILT_* environment variables (see README).
FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /app
COPY pyproject.toml uv.lock README.md LICENSE ./
COPY src ./src
RUN pip install . && useradd --uid 10001 --no-create-home exporter
USER 10001
EXPOSE 9725
ENTRYPOINT ["qwilt-cdn-exporter"]
