FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app

COPY Backend/requirement.txt Backend/requirement.txt
RUN pip install --no-cache-dir -r Backend/requirement.txt

COPY Backend Backend
COPY frontend frontend

# Several workers handle concurrent users. Scale further by running more containers.
CMD ["sh", "-c", "uvicorn backend.app:app --host 0.0.0.0 --port ${PORT:-8000} --workers ${WEB_CONCURRENCY:-2}"]
