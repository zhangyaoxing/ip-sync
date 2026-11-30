FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

COPY --chmod=644 requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY --chmod=644 ip_sync.py healthcheck.py ./

RUN useradd --create-home --uid 10001 appuser
USER appuser

HEALTHCHECK --interval=60s --timeout=10s --start-period=30s --retries=3 \
    CMD ["python", "healthcheck.py"]

ENTRYPOINT ["python", "ip_sync.py"]
