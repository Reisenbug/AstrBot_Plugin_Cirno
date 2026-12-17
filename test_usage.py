import asyncio
import sys
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from astrbot_plugin_cirno.usage import Usage


class UsageTest(unittest.IsolatedAsyncioTestCase):
    async def test_shared_client(self):
        async def handle(request):
            await asyncio.sleep(0)
            return httpx.Response(200, json={"usage": {"total_tokens": int(request.url.params["n"])}})

        stats = Usage(SimpleNamespace(mark_dirty=Mock()))
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            stats.attach(SimpleNamespace(client=client))
            stats.attach(SimpleNamespace(client=SimpleNamespace(_client=client)))

            async def invoke(feature, n):
                with stats.track(feature):
                    await client.post(f"https://example.invalid/decisions?n={n}", content="private")

            await asyncio.gather(
                invoke("contact", 3), invoke("memory", 5),
                client.post("https://example.invalid/decisions?n=7"),
            )
            stats.detach()
            self.assertFalse(client.event_hooks["response"])
        rows = stats.days[time.strftime("%Y-%m-%d")]
        self.assertEqual(rows["contact"]["tokens"], 3)
        self.assertEqual(rows["memory"]["tokens"], 5)
        self.assertNotIn("private", str(rows))

    async def test_missing_and_timeout(self):
        stats = Usage(SimpleNamespace(mark_dirty=Mock()))
        with self.assertRaises(TimeoutError), stats.track("contact"):
            raise TimeoutError
        with stats.track("contact"):
            pass
        report = stats.report(time.strftime("%Y-%m-%d"))
        for part in ("成功1/2", "超时1", "缺用量2次"):
            self.assertIn(part, report)
