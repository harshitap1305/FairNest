"""Application entry point: forwarding is validated by our middleware, once."""

import uvicorn

from app.core.config import get_settings


def main():
    get_settings()  # Validate configuration before binding a socket.
    uvicorn.run("app.main:app", host="0.0.0.0", port=8000, proxy_headers=False)


if __name__ == "__main__":
    main()
