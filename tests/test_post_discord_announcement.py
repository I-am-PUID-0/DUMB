import io
import json
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.error import HTTPError

from scripts.post_discord_announcement import (
    DISCORD_CONTENT_LIMIT,
    _post_webhook,
    post_announcement,
    post_chunk,
    split_message,
)


class DiscordAnnouncementTests(unittest.TestCase):
    def test_short_message_is_not_modified(self):
        self.assertEqual(split_message("release ready"), ["release ready"])

    def test_long_message_splits_without_dropping_text_and_fits_limit(self):
        body = "\n".join(f"- change {index}: detail" for index in range(500))

        chunks = split_message(body)

        self.assertGreater(len(chunks), 1)
        self.assertTrue(all(len(chunk) <= DISCORD_CONTENT_LIMIT for chunk in chunks))
        restored = "".join(chunk.rsplit("\n[", 1)[0] for chunk in chunks)
        self.assertEqual(restored, body)
        self.assertEqual(
            [chunk.rsplit("\n", 1)[-1] for chunk in chunks],
            [f"[{index}/{len(chunks)}]" for index in range(1, len(chunks) + 1)],
        )

    def test_long_unbroken_line_is_split_without_loss(self):
        body = "x" * 5000

        chunks = split_message(body)

        self.assertGreater(len(chunks), 1)
        self.assertTrue(all(len(chunk) <= DISCORD_CONTENT_LIMIT for chunk in chunks))
        self.assertEqual("".join(chunk.rsplit("\n[", 1)[0] for chunk in chunks), body)

    def test_announcement_posts_parts_in_order(self):
        post = Mock()
        body = "line\n" * 1000

        count = post_announcement("https://discord.test/webhook", body, post=post)

        self.assertEqual(count, post.call_count)
        posted = [call.args[1] for call in post.call_args_list]
        self.assertEqual(
            "".join(chunk.rsplit("\n[", 1)[0] for chunk in posted),
            body,
        )
        self.assertTrue(
            all(
                call.args[0] == "https://discord.test/webhook"
                for call in post.call_args_list
            )
        )

    def test_rate_limit_retries_after_server_delay(self):
        limited = HTTPError(
            "https://discord.test/webhook",
            429,
            "rate limited",
            {"Retry-After": "1.25"},
            io.BytesIO(b'{"retry_after":1.25}'),
        )
        post = Mock(side_effect=[limited, None])
        sleep = Mock()

        post_chunk(
            "https://discord.test/webhook", "announcement", post=post, sleep=sleep
        )

        self.assertEqual(post.call_count, 2)
        sleep.assert_called_once_with(1.25)

    def test_non_rate_limit_failure_is_not_retried(self):
        response = HTTPError(
            "https://discord.test/webhook", 503, "unavailable", {}, None
        )
        post = Mock(side_effect=response)

        with self.assertRaises(HTTPError):
            post_chunk("https://discord.test/webhook", "announcement", post=post)

        post.assert_called_once()

    def test_rejects_empty_message(self):
        with self.assertRaises(ValueError):
            split_message("")

    def test_webhook_request_is_json_post_and_uses_a_bounded_timeout(self):
        response = Mock()
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        with patch(
            "scripts.post_discord_announcement.urlopen", return_value=response
        ) as urlopen:
            _post_webhook(
                "https://discord.com/api/webhooks/123/secret", "release ready"
            )

        request = urlopen.call_args.args[0]
        self.assertEqual(request.method, "POST")
        self.assertEqual(
            json.loads(request.data), {"content": "release ready", "flags": 4}
        )
        self.assertEqual(urlopen.call_args.kwargs["timeout"], 20)

    def test_webhook_rejects_non_discord_or_non_https_destinations(self):
        for url in (
            "http://discord.com/api/webhooks/123/secret",
            "https://example.com/api/webhooks/123/secret",
            "https://discord.com/user/123",
        ):
            with self.subTest(url=url):
                with patch("scripts.post_discord_announcement.urlopen") as urlopen:
                    with self.assertRaises(ValueError):
                        _post_webhook(url, "release ready")
                    urlopen.assert_not_called()

    def test_manual_webhook_workflow_uses_the_same_announcement_helper(self):
        workflow = (
            Path(__file__).resolve().parents[1]
            / ".github"
            / "workflows"
            / "test-discord.yml"
        ).read_text(encoding="utf-8")

        self.assertIn(
            'python scripts/post_discord_announcement.py "$BODY_FILE"', workflow
        )
        self.assertNotIn("curl -H", workflow)


if __name__ == "__main__":
    unittest.main()
