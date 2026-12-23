# ClinicCare application image (web, worker and test runner share it).
FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PYTHONPATH=/app/src

WORKDIR /app

COPY requirements.txt .
COPY deployment/constraints.txt deployment/constraints.txt
RUN pip install -r requirements.txt -c deployment/constraints.txt

COPY pytest.ini .
COPY src ./src
COPY deployment ./deployment
COPY tests ./tests

# never run as root
RUN useradd --create-home --uid 10001 clinic && chown -R clinic /app
USER clinic

EXPOSE 8000
HEALTHCHECK --interval=15s --timeout=3s --start-period=20s --retries=5 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/api/v1/health', timeout=2).status == 200 else 1)"

CMD ["gunicorn", "-c", "deployment/gunicorn.conf.py", "backend.app:create_app()"]
