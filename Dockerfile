FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY pyproject.toml ./
COPY geo_engine ./geo_engine
COPY migrations ./migrations
COPY web ./web
COPY scripts ./scripts
RUN pip install --no-cache-dir . && useradd --system --uid 10001 app && mkdir -p /data && chown app /data
USER app
ENV GEO_ENGINE_DATA=/data
EXPOSE 8000
CMD ["uvicorn", "geo_engine.api:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers"]
