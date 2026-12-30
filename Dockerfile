# Othman's read-only MCP server (Streamable HTTP) for a host you approve. NOT deployed anywhere by this repo.
# Secrets are environment variables set on the host, never baked into the image:
#   OTHMAN_MCP_TOKEN  (>= 32 random characters; it is part of the connector URL)   GROQ_API_KEY  (the language model)
FROM python:3.12-slim
WORKDIR /app
# Local OCR for invoice photos and scanned PDFs (commerce.ocr): Tesseract with Arabic + English, and poppler's
# pdftoppm / pdftotext. Offline, no Python package; adds roughly 50 MB. Turn off at run time with OTHMAN_OCR=0.
RUN apt-get update \
 && apt-get install -y --no-install-recommends tesseract-ocr tesseract-ocr-ara tesseract-ocr-eng poppler-utils \
 && rm -rf /var/lib/apt/lists/*
COPY pyproject.toml README.md LICENSE ./
COPY src ./src
RUN pip install --no-cache-dir . && useradd -m othman
USER othman
ENV OTHMAN_MEMORY=/tmp/othman-memory.sqlite3
EXPOSE 8780
CMD ["sh", "-c", "exec calibrated-assistant-mcp --http --host 0.0.0.0 --port ${PORT:-8780} --trust-proxy"]
