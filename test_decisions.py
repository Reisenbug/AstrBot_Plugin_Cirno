import asyncio
import json
import sys
import time
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from astrbot_plugin_cirno.decisions import CirnoDecisions
from astrbot_plugin_cirno.main import Main
from astrbot_plugin_cirno.recall_memory import RecallMemory

from astrbot.api.platform import MessageType
from astrbot.builtin_stars.astrbot.group_chat_context import GroupChatContext


class DecisionsTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.active = {
            "enable": True,
            "method": "possibility_reply",
            "possibility_reply": 0.02,
        }
        self.config = {"enable": True, "interject": True, "provider_id": "test"}
        self.profile = {"relationship": "认识很久，但总欺负我"}
        p = self.plugin = Main.__new__(Main)
        p.context = NS(
            decision=NS(ask=AsyncMock()),
            send_message=AsyncMock(),
            get_config=lambda umo: {
                "provider_ltm_settings": {
                    "active_reply": self.active,
                    "image_caption": False,
                },
                "provider_settings": {"image_caption_prompt": ""},
            },
        )
        self.group = GroupChatContext(None, p.context)
        p.context.get_registered_star = lambda name: NS(
            star_cls=NS(group_chat_context=self.group)
        )
        p._enable_core_memory = True
        p.core_memory = NS(get_profile=lambda uid: self.profile)
        p.user_msg_store = NS(get_recent=lambda uid, limit: [{"ts": time.time()}])
        p.quiet = NS(is_muted=lambda *args: False)
        p.state_manager = NS(current_state="play")
        p.mood_manager = NS(
            get_debug_info=lambda: {"mood_label": "开心", "feeling": "none"}
        )
        p.mark_dirty = Mock()
        p.put_kv_data = AsyncMock()
        p.decisions = self.d = CirnoDecisions(p, self.config)
        self.ask = p.context.decision.ask
        self.ask.return_value = {
            key: NS(probability=1) for key in ("direct", "open", "want")
        }
        extras = {}
        self.event = NS(
            unified_msg_origin="test:GroupMessage:G",
            get_group_id=lambda: "G",
            get_message_type=lambda: MessageType.GROUP_MESSAGE,
            is_at_or_wake_command=False,
            get_extra=extras.get,
            set_extra=extras.__setitem__,
            get_sender_id=lambda: "A",
            get_self_id=lambda: "B",
            get_sender_name=lambda: "甲",
            message_str="谁敢来比赛？",
        )

    async def test_weighted_single_roll_and_restore(self):
        original = self.group.need_active_reply
        await self.plugin._prepare_interjection(self.event)
        await self.plugin._prepare_interjection(self.event)
        with patch("random.random", side_effect=[0.7, 0.31, 0.7, 0.29, 0]):
            self.assertFalse(await self.group.need_active_reply(self.event))
            self.assertTrue(await self.group.need_active_reply(self.event))
            self.assertFalse(await self.group.need_active_reply(self.event))
        self.assertEqual(self.ask.await_count, 2)
        self.assertEqual(self.ask.await_args.kwargs["provider_id"], "test")
        self.d.detach()
        self.assertEqual(self.group.need_active_reply, original)

    async def test_wake_whitelist_and_failure_fallback(self):
        await self.plugin._prepare_interjection(self.event)
        self.event.is_at_or_wake_command = True
        self.assertFalse(await self.group.need_active_reply(self.event))
        self.event.is_at_or_wake_command = False
        self.active["whitelist"] = ["elsewhere"]
        self.assertFalse(await self.group.need_active_reply(self.event))
        self.ask.assert_not_awaited()
        self.active["whitelist"] = []
        self.ask.side_effect = TimeoutError()
        with patch("random.random", return_value=0):
            self.assertTrue(await self.group.need_active_reply(self.event))
        self.ask.assert_awaited_once()

    async def test_simultaneous_messages_do_not_both_trigger(self):
        await self.plugin._prepare_interjection(self.event)
        with patch("random.random", return_value=0):
            replies = await asyncio.gather(
                *(self.group.need_active_reply(self.event) for _ in range(2))
            )
        self.assertEqual(sum(replies), 1)
        self.ask.assert_awaited_once()

    async def test_disabled_by_default(self):
        schema = json.loads(Path(__file__).with_name("_conf_schema.json").read_text())
        defaults = {
            k: v["default"] for k, v in schema["decision_settings"]["items"].items()
        }
        self.config.update(defaults)
        for key in ("interject", "followup", "relationship", "memory"):
            self.assertFalse(self.d.enabled(key))
        await self.plugin._prepare_interjection(self.event)
        self.assertIsNone(self.d.group_context)

    async def test_private_followup_respects_new_message(self):
        self.config["followup"] = True
        p = self.plugin
        p._private_last_user_msg = {"A": time.time()}
        p._generate_private_followup = AsyncMock(return_value="等等")
        self.ask.return_value = {"more": NS(probability=0.95)}
        with patch("asyncio.sleep", new_callable=AsyncMock):
            await p._private_followup_flow("A", "甲", "嗯", "private", "走了")
            p.context.send_message.assert_awaited_once()
            p.context.send_message.reset_mock()

            async def interrupted(*args, **kwargs):
                p._private_last_user_msg["A"] = time.time() + 1
                return "等等"

            p._generate_private_followup.side_effect = interrupted
            await p._private_followup_flow("A", "甲", "嗯", "private", "走了")
            p.context.send_message.assert_not_awaited()

    async def test_relationship_accumulates_without_resetting(self):
        self.config["relationship"] = True
        self.plugin.user_msg_store.get_recent = lambda uid, limit: [
            {"ts": i * 86400} for i in range(30)
        ]
        original = {"熟悉": 0.17, "喜欢": 0.2, "信任": 0.1, "戒备": 0.96, "打趣": 0}
        self.profile["social_scores"] = original
        self.ask.return_value = {k: NS(choice="same") for k in original}
        await self.d.assess_relationship("A", "晚安", "晚安")
        self.assertEqual(self.profile["social_scores"], {**original, "熟悉": 0.8})
        self.ask.return_value["戒备"].choice = "gain"
        self.ask.return_value["信任"].choice = "loss"
        self.ask.return_value["喜欢"].choice = "down"
        await self.d.assess_relationship("A", "又来了", "别烦我")
        expected = {"熟悉": 0.8, "喜欢": 0.18, "信任": 0.02, "戒备": 1, "打趣": 0}
        self.assertEqual(self.profile["social_scores"], expected)
        self.assertFalse(self.plugin._feels_close("A"))
        self.ask.side_effect = TimeoutError()
        await self.d.assess_relationship("A", "嗯", "嗯")
        self.assertEqual(self.profile["social_scores"], expected)
        self.config["relationship"] = False
        self.assertTrue(self.plugin._feels_close("A"))

    async def test_same_day_chatter_does_not_compound(self):
        self.config["relationship"] = True
        self.plugin.user_msg_store.get_recent = lambda uid, limit: [{"ts": 0}] * 200
        self.ask.return_value = {
            k: NS(choice="same") for k in ("熟悉", "喜欢", "信任", "戒备", "打趣")
        }
        for _ in range(3):
            await self.d.assess_relationship("A", "嗯", "嗯")
        self.assertEqual(self.profile["social_scores"]["熟悉"], 0.05)
        self.plugin.mark_dirty.assert_called_once_with("core")

    async def test_memory_filter_and_fallback(self):
        self.config["memory"] = True
        memory = RecallMemory(self.plugin)
        memory.set_llm_generate(AsyncMock(return_value=NS(completion_text="null")))
        batch = [
            {
                "uid": "A",
                "name": "甲",
                "msg": msg,
                "reply": "嗯",
                "ts": time.time(),
                "gid": "G",
            }
            for msg in ("嘿嘿", "明天一起种树")
        ]
        self.ask.return_value = {"m0": NS(choice="skip"), "m1": NS(choice="plan")}
        await memory._compress(batch)
        prompt = memory._llm_generate.await_args.args[0]
        self.assertNotIn("嘿嘿", prompt)
        self.assertIn("明天一起种树", prompt)
        self.ask.side_effect = TimeoutError()
        await memory._compress(batch)
        self.assertIn("嘿嘿", memory._llm_generate.await_args.args[0])
