"""CLI entrypoint launching the unified FastAPI + Telegram Sightseeing server."""

from __future__ import annotations

import uvicorn

from sightseeing.config import Settings


def main() -> None:
    """Run Uvicorn serving `sightseeing.web.app:create_app`."""
    settings = Settings()
    uvicorn.run(
        "sightseeing.web.app:create_app",
        factory=True,
        host=settings.host,
        port=settings.port,
        log_level=settings.log_level.lower(),
    )


if __name__ == "__main__":
    main()
