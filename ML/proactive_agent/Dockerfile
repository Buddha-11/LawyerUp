# Reuse the exact existing E5 weights so indexed documents remain compatible.
# Only model files are copied; no application code or credentials are inherited.
FROM asia-south1-docker.pkg.dev/tutorial-5151c/lawyerup-repo/proactive-agent@sha256:85f61950b21655927a8bf2b7e0157f986be2b2ed73786eea72468e28a2496c7d AS models
FROM python:3.11-slim

WORKDIR /app
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 \
    OMP_NUM_THREADS=2 TOKENIZERS_PARALLELISM=false
RUN apt-get update && apt-get install -y --no-install-recommends libgomp1 \
    && rm -rf /var/lib/apt/lists/*
COPY requirements.txt ./
RUN pip install --no-cache-dir --upgrade pip \
    && pip install --no-cache-dir --no-deps torch==2.3.1+cpu --index-url https://download.pytorch.org/whl/cpu \
    && pip install --no-cache-dir -r requirements.txt \
    && pip check
COPY --from=models /app/models/e5-large-v2 /app/models/e5-large-v2
COPY app.py ./
COPY services ./services
ENV E5_MODEL_PATH=/app/models/e5-large-v2 \
    TRANSFORMERS_OFFLINE=1 HF_HUB_OFFLINE=1 HF_HOME=/app/models \
    FLASK_ENV=production
# Deploy with an HTTP /health startup probe so traffic waits for model loading.
CMD ["sh", "-c", "exec gunicorn --bind 0.0.0.0:${PORT:-8080} --workers 1 --threads 2 --timeout 300 --access-logfile - --error-logfile - app:app"]
