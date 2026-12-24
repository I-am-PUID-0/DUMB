"""Post a long plain-text announcement as ordered Discord webhook messages."""

import argparse
import json
import os
import sys
import time
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

DISCORD_CONTENT_LIMIT = 2000
PART_SUFFIX_RESERVE = 24
MAX_RATE_LIMIT_RETRIES = 4
REQUEST_TIMEOUT_SECONDS = 20


def split_message(message: str, limit: int = DISCORD_CONTENT_LIMIT) -> list[str]:
    """Split text without dropping characters and leave room for part markers."""
    if not isinstance(message, str) or not message:
        raise ValueError("Announcement body must not be empty")
    if limit <= PART_SUFFIX_RESERVE:
        raise ValueError("Message limit is too small")
    if len(message) <= limit:
        return [message]

    chunk_limit = limit - PART_SUFFIX_RESERVE
    chunks = []
    remaining = message
    while remaining:
        if len(remaining) <= chunk_limit:
            chunks.append(remaining)
            break

        boundary = remaining.rfind("\n", 0, chunk_limit + 1)
        if boundary >= 0:
            boundary += 1
        else:
            boundary = remaining.rfind(" ", 0, chunk_limit + 1)
            if boundary >= 0:
                boundary += 1
        if boundary <= 0:
            boundary = chunk_limit

        chunks.append(remaining[:boundary])
        remaining = remaining[boundary:]

    total = len(chunks)
    marked = [f"{chunk}\n[{index}/{total}]" for index, chunk in enumerate(chunks, 1)]
    if any(len(chunk) > limit for chunk in marked):
        raise ValueError("Announcement could not be split within Discord limits")
    return marked


def _post_webhook(webhook_url: str, content: str) -> None:
    parsed = urlsplit(webhook_url)
    if (
        parsed.scheme != "https"
        or parsed.hostname not in {"discord.com", "discordapp.com"}
        or not parsed.path.startswith("/api/webhooks/")
    ):
        raise ValueError("Webhook must use an HTTPS Discord webhook URL")
    payload = json.dumps({"content": content, "flags": 4}).encode("utf-8")
    request = (
        Request(  # noqa: S310 - URL scheme, host, and webhook path were checked above.
            webhook_url,
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
    )
    # S310 is suppressed because scheme, host, and webhook path were checked above.
    with urlopen(request, timeout=REQUEST_TIMEOUT_SECONDS):  # noqa: S310
        return


def _retry_after_seconds(error: HTTPError) -> float:
    try:
        payload = json.loads(error.read().decode("utf-8"))
    except (AttributeError, UnicodeDecodeError, ValueError):
        payload = {}
    try:
        retry_after = float(
            error.headers.get("Retry-After", payload.get("retry_after", 1))
        )
    except (AttributeError, TypeError, ValueError):
        retry_after = 1.0
    return max(0.0, retry_after)


def post_chunk(
    webhook_url: str, content: str, post=_post_webhook, sleep=time.sleep
) -> None:
    """Post one message, retrying only explicit Discord rate-limit responses."""
    for attempt in range(MAX_RATE_LIMIT_RETRIES + 1):
        try:
            post(webhook_url, content)
            return
        except HTTPError as error:
            if error.code != 429:
                error.close()
                raise
            if attempt == MAX_RATE_LIMIT_RETRIES:
                error.close()
                raise
            delay = _retry_after_seconds(error)
            error.close()
            sleep(delay)


def post_announcement(
    webhook_url: str, message: str, post=_post_webhook, sleep=time.sleep
) -> int:
    """Post all parts sequentially and return the number accepted by Discord."""
    if not webhook_url:
        raise ValueError("DISCORD_WEBHOOK_URL is not configured")
    chunks = split_message(message)
    for chunk in chunks:
        post_chunk(webhook_url, chunk, post=post, sleep=sleep)
    return len(chunks)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "body_file", type=Path, help="UTF-8 file containing the announcement"
    )
    args = parser.parse_args(argv)

    try:
        body = args.body_file.read_text(encoding="utf-8")
        count = post_announcement(os.environ.get("DISCORD_WEBHOOK_URL", ""), body)
    except (OSError, URLError, ValueError) as error:
        # Never print exception text: network errors can include the secret URL.
        status = getattr(error, "code", None)
        detail = f"HTTP {status}" if status is not None else type(error).__name__
        print(f"Discord announcement failed ({detail})", file=sys.stderr)
        return 1

    print(f"Discord accepted {count} announcement part(s)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
