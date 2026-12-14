# ESG API image. Set these when you run it:
#   ESG_DATABASE_URL  the Postgres connection string
#   ESG_JWT_SECRET    a long random string, different for every install
# Uploaded evidence is stored in /data, so mount a volume there to keep it.
FROM python:3.12-slim

# "production" hides /docs and the demo sign-ins, and makes the API refuse to
# start without ESG_JWT_SECRET.
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    ESG_ENV=production \
    ESG_DATA_DIR=/data

WORKDIR /srv

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app app
COPY scripts scripts

RUN useradd --system --no-create-home esg \
    && mkdir -p /data/evidence \
    && chown -R esg /data
USER esg

EXPOSE 8021
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8021"]
