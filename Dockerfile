# Nuirex PDF Studio – eigener Dienst (D-066). Nur im internen Docker-Netz erreichbar.
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 \
    PDF_STUDIO_STORAGE=/data

# Freie, metrisch gleiche Schriften (statt Windows-Schriften) und Laufzeit-Bibliotheken für OCR
RUN apt-get update && apt-get install -y --no-install-recommends \
        fonts-liberation fonts-crosextra-carlito fonts-crosextra-caladea fonts-dejavu-core \
        libglib2.0-0 libgomp1 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt

# OCR-Modelle beim Bauen laden, damit der Dienst zur Laufzeit nichts aus dem Internet holt
RUN python -c "from rapidocr import RapidOCR; RapidOCR(params={'Rec.lang_type': 'de', 'Global.log_level': 'warning'})"

COPY backend ./backend
COPY frontend ./frontend
COPY LICENSE NOTICE.md README.md ./

RUN useradd --create-home --uid 10001 studio && mkdir -p /data && chown studio /data
USER studio

EXPOSE 8010
HEALTHCHECK --interval=30s --timeout=5s --retries=5 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8010/health').status==200 else 1)"
CMD ["uvicorn", "backend.app:app", "--host", "0.0.0.0", "--port", "8010", "--workers", "1"]
