FROM python:3.13-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY afv_serializer.py codec.py observability.py outcome_store.py ./
RUN useradd --uid 10001 --no-create-home afv && mkdir -p /app/logs /app/keys && chown afv /app/logs
USER afv
EXPOSE 8080
HEALTHCHECK --interval=15s --timeout=3s CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8080/health', timeout=2).status == 200 else 1)"
# Config via --env-file .env; mount the private key read-only at /app/keys
CMD ["python", "afv_serializer.py"]
