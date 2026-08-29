# Backend container image for Deal Finder API.
# Build with backend/deal-finder-mvp-api as the Docker build context.
# Listens on 0.0.0.0 and the platform-provided $PORT (Northflank/Render/etc).
FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PORT=8000

WORKDIR /app

# System deps kept minimal; psycopg2-binary ships wheels so no build tools needed.
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

# The platform sets $PORT at runtime; default to 8000 for local `docker run`.
EXPOSE 8000

# Bind to 0.0.0.0 so the container accepts external traffic, and honor $PORT.
CMD ["sh", "-c", "uvicorn main:app --host 0.0.0.0 --port ${PORT:-8000}"]
