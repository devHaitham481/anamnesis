"""Entry point: `python -m anamnesis.web` or `anam-web` (binds to localhost by default)."""

from __future__ import annotations

import argparse
import logging
import os

import uvicorn
from dotenv import load_dotenv


def main(argv: list[str] | None = None) -> None:
    load_dotenv(override=False)
    ap = argparse.ArgumentParser(
        prog="anam-web", description="The memory browser in your web browser."
    )
    ap.add_argument(
        "--host",
        default=os.environ.get("ANAMNESIS_HOST", "127.0.0.1"),
        help="address to listen on (default 127.0.0.1: this computer only)",
    )
    ap.add_argument(
        "--port",
        type=int,
        default=int(os.environ.get("ANAMNESIS_PORT", "8000")),
        help="port (default 8000)",
    )
    a = ap.parse_args(argv)
    from anamnesis.config import load_settings
    from anamnesis.web.auth import browser_url, web_token

    url = browser_url(a.host, a.port, web_token(load_settings()))
    print(f"Open {url}", flush=True)
    print("(the link carries this computer's access key; keep it to yourself)", flush=True)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    uvicorn.run("anamnesis.web.main:app", host=a.host, port=a.port)


if __name__ == "__main__":
    main()
