import base64
import io
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from astrbot_plugin_cirno import group_image
from astrbot.core.platform.message_type import MessageType


class GroupImageTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        def picture(group, sender, ts, name):
            return dict(group_id=group, user_id=sender, time=ts, message_id=name,
                        sender={"nickname": sender},
                        message=[{"type": "image", "data": {"url": name}}])

        self.messages = [
            picture(1, "A", 1, "old"), picture(1, "A", 980, "first"),
            picture(1, "A", 981, "second"), picture(1, "B", 990, "other"),
            picture(2, "A", 991, "wrong-group"), picture(1, "A", 1000, "question"),
            picture(1, "A", 1000, "later"),
        ]
        self.action = AsyncMock(return_value={"messages": self.messages})
        self.event = NS(
            get_message_type=lambda: MessageType.GROUP_MESSAGE,
            get_group_id=lambda: "1", get_sender_id=lambda: "A",
            get_platform_name=lambda: "aiocqhttp", unified_msg_origin="demo",
            message_obj=NS(timestamp=1000, message_id="question"), bot=NS(call_action=self.action),
        )
        self.cfg = {"provider_ltm_settings": {"group_message_history_enable": True}}
        self.ctx = NS(context=NS(event=self.event, context=NS(get_config=lambda umo: self.cfg)))
        self.tool = group_image.ViewGroupImage()

    async def test_scope_and_order(self):
        with patch.object(group_image, "_download", return_value="YWJj") as get:
            for kwargs, name in [({}, "second"), ({"index": 2}, "first"),
                                 ({"sender": "B"}, "other"), ({"sender": "any"}, "other")]:
                res = await self.tool.call(self.ctx, **kwargs)
                get.assert_awaited_with(name)
                self.assertEqual(res.content[0].type, "image")
            self.assertIn("没在", await self.tool.call(self.ctx, index=3))
            self.assertEqual(get.await_count, 4)
        self.assertEqual(self.action.await_args.kwargs["group_id"], "1")

    async def test_disabled_or_private(self):
        self.event.get_message_type = lambda: MessageType.FRIEND_MESSAGE
        self.assertIn("仅能", await self.tool.call(self.ctx))
        self.event.get_message_type = lambda: MessageType.GROUP_MESSAGE
        self.cfg.clear()
        self.assertIn("未开启", await self.tool.call(self.ctx))
        self.action.assert_not_awaited()

    async def test_invalid_url(self):
        for url in ("file:///foo", "https://example.invalid/a", "https://gchat.qpic.cn@localhost/"):
            with self.assertRaises(ValueError):
                await group_image._download(url)

    def test_preview(self):
        buf = io.BytesIO()
        Image.new("RGB", (2000, 1000)).save(buf, "PNG")
        with Image.open(io.BytesIO(base64.b64decode(group_image._preview(buf.getvalue())))) as img:
            self.assertEqual(img.format, "JPEG")
            self.assertEqual(img.size, (1600, 800))
