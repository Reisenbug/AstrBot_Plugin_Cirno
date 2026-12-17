import asyncio
import json
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from astrbot_plugin_cirno.main import Main

from astrbot.core.message.components import Poke


class PokeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        p = self.plugin = Main.__new__(Main)
        p._poke_batches = {}
        p._POKE_WINDOW = 0
        p._POKE_COOLDOWN = 0.02
        p.quiet = NS(is_muted=lambda *args: False)
        p._enable_core_memory = True
        p.core_memory = NS(get_profile=lambda uid: {"name": uid, "relationship": "私人印象"})
        p.decisions = NS(relation=lambda profile: {"信任": 0.9})
        p.mood_manager = NS(get_prompt_injection=lambda: "心情：生气")
        p.state_manager = NS(get_prompt_injection=lambda: "状态：发呆")
        p._chat_provider_id = Mock(return_value="test")
        self.bot = NS(call_action=AsyncMock())
        history = json.dumps([{"role": "user", "content": "刚才比赛输了"}])
        p.context = NS(
            persona_manager=NS(get_default_persona_v3=AsyncMock(return_value={"prompt": "测试人格"})),
            conversation_manager=NS(
                get_curr_conversation_id=AsyncMock(return_value="session"),
                get_conversation=AsyncMock(return_value=NS(history=history)),
            ),
            llm_generate=AsyncMock(return_value=NS(completion_text="你们！\n又来！")),
        )

    async def poke(self, uid="1", group="8", target="9"):
        event = NS(
            get_messages=lambda: [Poke(id=target)],
            get_platform_id=lambda: "demo",
            get_self_id=lambda: "9",
            get_sender_id=lambda: uid,
            get_sender_name=lambda: uid,
            get_group_id=lambda: group,
            unified_msg_origin=f"demo:GroupMessage:{group}" if group else f"demo:FriendMessage:{uid}",
            bot=self.bot,
            plain_result=str,
        )
        return [result async for result in self.plugin.on_poke(event)]

    async def test_burst_and_cooldown(self):
        p = self.plugin
        results = await asyncio.gather(*(self.poke(uid) for uid in ("A", "B", "C") * 3))
        self.assertEqual([x for x in results if x], [["你们！ 又来！"]])
        self.bot.call_action.assert_not_awaited()
        self.assertFalse(await self.poke("4"))
        p.context.llm_generate.assert_awaited_once()
        args = p.context.llm_generate.await_args.kwargs
        for text in ("测试人格", "生气", "发呆"):
            self.assertIn(text, args["system_prompt"])
        for text in ("3个人一共戳了你9下", "信任", "刚才比赛输了"):
            self.assertIn(text, args["prompt"])
        self.assertNotIn("私人印象", args["prompt"])
        p.context.conversation_manager.get_curr_conversation_id.assert_awaited_once_with(
            "demo:GroupMessage:8"
        )
        await asyncio.sleep(0.04)
        self.assertTrue(await self.poke())

    async def test_busy_and_other_sessions(self):
        started = asyncio.Event()
        release = asyncio.Event()

        async def generate(event, batch):
            started.set()
            await release.wait()
            return "嗯？"

        self.plugin._generate_poke_reply = generate
        first = asyncio.create_task(self.poke())
        await started.wait()
        self.assertFalse(await self.poke("2"))
        release.set()
        self.assertTrue(await first)
        self.bot.call_action.assert_not_awaited()
        self.assertTrue(await self.poke(group="7"))
        self.assertTrue(await self.poke(group=""))

    async def test_single_sender_and_ignored_pokes(self):
        self.assertFalse(await self.poke(target="2"))
        self.assertFalse(await self.poke(uid="9"))
        replies = await asyncio.gather(*(self.poke() for _ in range(4)))
        self.assertEqual(sum(map(len, replies)), 1)
        self.bot.call_action.assert_awaited_once_with("group_poke", group_id=8, user_id=1)
        self.plugin.quiet.is_muted = lambda *args: True
        self.assertFalse(await self.poke(group="7"))
