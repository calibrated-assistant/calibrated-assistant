# Othman's read-only MCP server (Streamable HTTP) for a host you approve. NOT deployed anywhere by this repo.
# Secrets are environment variables set on the host, never baked into the image:
#   OTHMAN_MCP_TOKEN  (>= 32 random characters; it is part of the connector URL)   GROQ_API_KEY  (the language model)
FROM python:3.12-slim
WORKDIR /app
COPY pyproject.toml README.md LICENSE ./
COPY src ./src
# ".[semantic]": local embeddings for the hybrid library search (fastembed + sqlite-vec, CPU only, no cloud call).
# The multilingual model (~0.22 GB) downloads on first use into the data folder; set OTHMAN_SEMANTIC=0 to turn it off.
RUN pip install --no-cache-dir ".[semantic]" && useradd -m othman
USER othman
ENV OTHMAN_MEMORY=/tmp/othman-memory.sqlite3 \
    OTHMAN_SEMANTIC=1
EXPOSE 8780
CMD ["sh", "-c", "exec calibrated-assistant-mcp --http --host 0.0.0.0 --port ${PORT:-8780} --trust-proxy"]
