FROM python:3.12-slim
WORKDIR /app
COPY pyproject.toml README.md ./
COPY src ./src
RUN pip install --no-cache-dir . && python -m scagent.data
# MCP server over streamable HTTP on port 8765 (use stdio for local desktop clients)
EXPOSE 8765
CMD ["python", "-m", "scagent.server", "--http", "--host", "0.0.0.0", "--port", "8765"]
