"""Create the local client token shared by the extension and the backend.

    python -m scripts.generate_client_token            # set it in .env if it is empty
    python -m scripts.generate_client_token --rotate   # replace an existing token
    python -m scripts.generate_client_token --show     # print the current token

The token only protects the local `/ws` endpoint. It is not a Gnani or Groq credential and is
the one secret that is meant to be pasted into the extension's settings.
"""
from __future__ import annotations

import argparse
import re
import secrets
import sys

from backend.config import PROJECT_ROOT

ENV_PATH = PROJECT_ROOT / ".env"
NAME = "VOICETRACE_CLIENT_TOKEN"
_LINE = re.compile(rf"^{NAME}=(.*)$", flags=re.MULTILINE)


def current_token(text: str) -> str | None:
    match = _LINE.search(text)
    value = match.group(1).strip() if match else ""
    return value or None


def set_token(text: str, token: str) -> str:
    if _LINE.search(text):
        return _LINE.sub(f"{NAME}={token}", text, count=1)
    separator = "" if text.endswith("\n") or not text else "\n"
    return f"{text}{separator}{NAME}={token}\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--rotate", action="store_true", help="replace an existing token")
    parser.add_argument("--show", action="store_true", help="print the current token and exit")
    args = parser.parse_args(argv)

    text = ENV_PATH.read_text(encoding="utf-8") if ENV_PATH.exists() else ""
    existing = current_token(text)
    if args.show:
        if existing is None:
            print(f"{NAME} is not set in {ENV_PATH}", file=sys.stderr)
            return 1
        print(existing)
        return 0
    if existing is not None and not args.rotate:
        print(f"{NAME} is already set in {ENV_PATH} (use --rotate to replace it, --show to print it).")
        return 0

    ENV_PATH.write_text(set_token(text, secrets.token_urlsafe(32)), encoding="utf-8", newline="\n")
    print(f"{NAME} written to {ENV_PATH}. Restart the backend, then paste the token into the "
          "extension settings (print it with --show).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
