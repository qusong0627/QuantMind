"""uvicorn entry: python -m uvicorn backend.services.mcp.main:app."""

from .server import app  # noqa: F401

if __name__ == "__main__":
    import uvicorn

    from .config import config

    uvicorn.run(app, host=config.host, port=config.port)
