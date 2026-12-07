from __future__ import annotations

import argparse
import ssl

import uvicorn
from pydantic import ValidationError

from .api import create_app
from .config import Settings


def validate_tls(settings: Settings) -> None:
    """Validate PEM files and the key match without binding a socket or prompting."""
    if settings.ssl_certfile is None:
        return
    assert settings.ssl_keyfile is not None
    for name in ("ssl_certfile", "ssl_keyfile"):
        path = getattr(settings, name)
        if not path.is_file():
            raise ValueError(f"{name} must point to an existing PEM file")
    try:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(
            settings.ssl_certfile, settings.ssl_keyfile,
            # An explicit callback prevents OpenSSL from asking for a password on stdin.
            password=lambda: settings.ssl_keyfile_password or "",
        )
    except (OSError, ValueError) as exc:
        raise ValueError(
            "Cannot load TLS certificate/key pair; verify PEM files, matching key and password"
        ) from exc


def main() -> None:
    parser = argparse.ArgumentParser(description="Independent GigaCode / Qwen Code model API")
    parser.add_argument("--host")
    parser.add_argument("--port", type=int)
    parser.add_argument("--command", help="CLI executable path or name, without extra arguments")
    parser.add_argument(
        "--ssl-certfile", help="PEM full chain: server certificate, then intermediates",
    )
    parser.add_argument("--ssl-keyfile", help="PEM private key matching the server certificate")
    args = parser.parse_args()
    try:
        settings = Settings.from_env({
            key: value for key, value in vars(args).items() if value is not None
        })
        validate_tls(settings)
    except ValidationError as exc:
        messages = [
            str(error["msg"]) for error in exc.errors(include_input=False, include_url=False)
        ]
        parser.error("; ".join(messages))
    except ValueError as exc:
        parser.error(str(exc))
    if settings.host not in {"127.0.0.1", "::1", "localhost"} and not settings.api_key:
        parser.error("Set GIGACODE_API_API_KEY before listening on a non-loopback interface")
    uvicorn.run(
        create_app(settings), host=settings.host, port=settings.port,
        ssl_certfile=settings.ssl_certfile, ssl_keyfile=settings.ssl_keyfile,
        ssl_keyfile_password=settings.ssl_keyfile_password,
    )


if __name__ == "__main__":
    main()
