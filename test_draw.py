import asyncio
import json
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
from openai import AsyncOpenAI

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from astrbot_plugin_cirno.main import Main


class DrawTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.requests = []
        self.status = 200

        async def handle(request):
            self.requests.append(request)
            return httpx.Response(self.status, json={"created": 1, "data": [{"b64_json": "YWJj"}]})

        client = AsyncOpenAI(
            api_key="dummy", base_url="https://example.invalid/v1",
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(handle)),
        )
        self.addAsyncCleanup(client.close)
        p = self.plugin = Main.__new__(Main)
        p.context = SimpleNamespace(get_provider_by_id=Mock(return_value=SimpleNamespace(client=client)))
        p._draw_lock = asyncio.Lock()
        p.config = {"image_settings": {"enable": True, "daily_limit": 1}}
        self.store = {}
        p.get_kv_data = AsyncMock(side_effect=self.store.get)
        p.put_kv_data = AsyncMock(side_effect=self.store.__setitem__)

    async def draw(self, prompt="snow at dawn"):
        event = SimpleNamespace(plain_result=str, chain_result=list)
        return [v async for v in self.plugin.draw_image(event, prompt)][0]

    async def test_image_and_daily_quota(self):
        self.plugin.config["image_settings"]["character_style"] = False
        self.store["draw_quota"] = {"day": "2000-01-01", "used": 1}
        image, = await self.draw()
        self.assertEqual(await image.convert_to_base64(), "YWJj")
        self.assertIn("用完", await self.draw())
        request, = self.requests
        self.assertEqual(request.url.path, "/v1/images/generations")
        self.assertEqual(json.loads(request.content), {
            "model": "gpt-image-2", "prompt": "snow at dawn", "quality": "low",
            "size": "1024x1024", "n": 1,
        })

    async def test_default_style(self):
        await self.draw("用水彩画一位撑伞的旅人")
        prompt = json.loads(self.requests[0].content)["prompt"]
        self.assertIn("同人幻想游戏", prompt)
        self.assertTrue(prompt.endswith("用水彩画一位撑伞的旅人"))

    async def test_unlimited(self):
        self.plugin.config["image_settings"]["daily_limit"] = -1
        for _ in range(5):
            self.assertIsInstance(await self.draw(), list)
        self.assertEqual(len(self.requests), 5)
        self.plugin.config["image_settings"]["daily_limit"] = 0
        self.assertIn("用完", await self.draw())

    async def test_no_retry(self):
        self.status = 503
        self.assertIn("失败", await self.draw())
        self.assertIn("用完", await self.draw())
        self.assertEqual(len(self.requests), 1)

    async def test_skip(self):
        self.assertIn("用法", await self.draw(" "))
        async with self.plugin._draw_lock:
            self.assertIn("稍后", await self.draw())
        self.plugin.config.clear()
        self.assertIn("未开启", await self.draw())
        self.assertFalse(self.requests)
        self.assertFalse(self.store)
