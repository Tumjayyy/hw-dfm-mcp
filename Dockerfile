# Headless KiCad + Python (uv) runtime for Agent-Native Hardware DFM MCP Server
# Cloud-ready container supporting both `streamable-http` (default in container) and `stdio`.

FROM kicad/kicad:9.0

USER root

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONUNBUFFERED=1 \
    UV_LINK_MODE=copy \
    PATH="/app/.venv/bin:$PATH" \
    HW_DFM_MCP_TRANSPORT=streamable-http \
    HW_DFM_MCP_HOST=0.0.0.0 \
    HW_DFM_MCP_PORT=8000

RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates \
    curl \
    python3 \
    python3-venv \
    && rm -rf /var/lib/apt/lists/*

# Install uv for deterministic Python 3.11+ environment management
COPY --from=ghcr.io/astral-sh/uv:latest /uv /uvx /usr/local/bin/

WORKDIR /app

# Install Python runtime & locked dependencies first for Docker layer caching
COPY pyproject.toml uv.lock README.md LICENSE ./
COPY rules ./rules
COPY src ./src

RUN uv sync --frozen --python 3.12 --no-dev

# Verify headless kicad-cli and Python entrypoints at image build time
RUN kicad-cli --version && hw-dfm-ci --help >/dev/null && python -c "import hw_dfm_mcp.server"

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=10s --start-period=10s --retries=3 \
    CMD curl -fsS http://127.0.0.1:8000/health || exit 1

ENTRYPOINT ["uv", "run", "--no-sync", "hw-dfm-mcp"]
CMD ["--transport", "streamable-http", "--host", "0.0.0.0", "--port", "8000"]
