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
        p._active_targets = set()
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
            key: NS(probability=float(key in ("about_me", "desire")))
            for key in ("about_me", "continuation", "interest", "desire", "intrusion", "closing")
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
        with patch("random.random", side_effect=[0.7, 0.43, 0.7, 0.42, 0]):
            self.assertFalse(await self.group.need_active_reply(self.event))
            self.assertTrue(await self.group.need_active_reply(self.event))
            self.assertEqual(self.event.get_extra("cirno_participation"), "提及")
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
        second = NS(**vars(self.event))
        second.message_str = "再来一局"
        with patch("random.random", return_value=0):
            replies = await asyncio.gather(
                self.group.need_active_reply(self.event), self.group.need_active_reply(second)
            )
        self.assertEqual(replies, [False, True])
        self.ask.assert_awaited_once()
        self.assertEqual(self.ask.await_args.args[1]["当前消息"], "谁敢来比赛？\n再来一局")

    def test_situations(self):
        self.d.weight = 0.4
        scores = dict(about_me=0, continuation=0, desire=1, intrusion=0, interest=0)
        scores["closing"] = 0
        self.assertEqual(self.d.participation(scores, False, False), ("闲聊", 0))
        self.assertEqual(self.d.participation(scores, True, False), ("闲聊", 0.6))
        scores["interest"] = 1
        self.assertAlmostEqual(self.d.participation(scores, False, False)[1], 0.35)
        self.assertEqual(self.d.participation(scores, True, True), ("冷却", 0))
        scores["about_me"] = 1
        self.assertEqual(self.d.participation(scores, False, True), ("冷却", 0))
        self.assertAlmostEqual(self.d.participation(scores, False, False)[1], 0.57)
        self.assertAlmostEqual(self.d.participation(scores, True, False, 0.25)[1], 0.9925)
        scores["closing"] = 0.7
        self.assertAlmostEqual(self.d.participation(scores, False, False)[1], 0.57 * 0.37)
        scores["closing"] = 1
        self.assertAlmostEqual(self.d.participation(scores, False, False)[1], 0.057)
        scores["closing"] = 0
        scores["intrusion"] = 1
        self.assertEqual(self.d.participation(scores, True, False)[1], 0)

    async def test_repeated_interjections(self):
        self.d.cooldown = 15
        other = NS(**vars(self.event))
        other.get_sender_id = lambda: "C"
        with patch("asyncio.sleep", new=AsyncMock()), patch("random.random", return_value=0.30), \
             patch("astrbot_plugin_cirno.decisions.time", monotonic=Mock()) as clock:
            async def attempt(t, event, rolled=False):
                clock.monotonic.return_value = t
                return await self.d.interject(event, rolled, [])

            self.assertTrue(await attempt(100, self.event))
            self.assertFalse(await attempt(110, other, True))
            self.assertTrue(await attempt(120, self.event))
            self.assertTrue(await attempt(135, other))
            self.assertFalse(await attempt(150, self.event))
            self.assertEqual(self.ask.await_count, 4)
            self.assertTrue(await attempt(160, self.event))
            self.assertFalse(await attempt(180, self.event))
            self.assertTrue(await attempt(220, self.event))

    async def test_continuation_uses_only_sent_group_text(self):
        self.event.is_private_chat = lambda: False
        self.event.get_result = lambda: NS(is_llm_result=lambda: True, get_plain_text=lambda: "谁来？")
        await self.plugin.remember_group_line(self.event)
        self.ask.return_value["about_me"].probability = 0
        self.ask.return_value["continuation"].probability = 1
        with patch("random.random", return_value=0.2):
            self.assertTrue(await self.d.interject(self.event, False, []))
        self.assertEqual(self.ask.await_args.args[1]["琪露诺上一句"], "谁来？")
        self.assertEqual(self.event.get_extra("cirno_participation"), "接话")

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
        p._private_last_user_msg = {"private": time.time()}
        p._generate_private_followup = AsyncMock(return_value="等等")
        self.ask.return_value = {"more": NS(probability=0.95)}
        with patch("asyncio.sleep", new_callable=AsyncMock):
            await p._private_followup_flow("A", "甲", "嗯", "private", "走了")
            p.context.send_message.assert_awaited_once()
            p.context.send_message.reset_mock()

            async def interrupted(*args, **kwargs):
                p._private_last_user_msg["private"] = time.time() + 1
                return "等等"

            p._generate_private_followup.side_effect = interrupted
            await p._private_followup_flow("A", "甲", "嗯", "private", "走了")
            p.context.send_message.assert_not_awaited()

    async def test_only_selected_session_can_start_a_new_topic(self):
        p = self.plugin
        self.config["followup"] = True
        session = "demo:FriendMessage:A"
        p._active_targets = {session}
        p._private_last_user_msg = {session: time.time()}
        p._recent_session_text = AsyncMock(return_value="他：差点赢了")
        p._generate_private_followup = AsyncMock(return_value="差多少呀？")
        writer = NS(append_message=AsyncMock())
        p.context.conversation_manager = NS(
            get_curr_conversation_id=AsyncMock(return_value="chat"),
            create_event_writer=AsyncMock(return_value=writer),
        )
        p.context.send_message.return_value = True
        self.ask.return_value = {
            k: NS(probability=v) for k, v in {
                "more": 0.1, "stop": 0.1, "curious": 0.8, "share": 0.1, "play": 0.1
            }.items()
        }
        with patch("asyncio.sleep", new_callable=AsyncMock):
            for other in ("demo:FriendMessage:B", "other:FriendMessage:A"):
                await p._private_followup_flow("A", "甲", "可惜", other)
            p.context.send_message.assert_not_awaited()
            await p._private_followup_flow("A", "甲", "可惜", session)
            self.assertEqual(p._generate_private_followup.await_args.kwargs["reason"], "curious")
            writer.append_message.assert_awaited_once_with({"role": "assistant", "content": "差多少呀？"})
            self.ask.return_value["stop"].probability = 0.98
            await p._private_followup_flow("A", "甲", "晚安", session)
            p.context.send_message.assert_awaited_once()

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

    async def test_independent_schedules(self):
        p = self.plugin
        cron = p.context.cron_manager = NS(
            add_basic_job=AsyncMock(side_effect=lambda **kw: NS(job_id=kw["name"])),
            delete_job=AsyncMock(),
        )
        p._scheduled_jobs = {}
        p._private_targets = {"demo:FriendMessage:A": "A"}
        for private, qzone, expected in (
            (False, False, set()),
            (True, False, {"private"}),
            (False, True, {"qzone"}),
            (True, True, {"private", "qzone"}),
        ):
            p._enable_private_proactive = private
            p._enable_qzone_post = qzone
            await p._register_scheduled_jobs()
            await p._register_scheduled_jobs()
            self.assertEqual(set(p._scheduled_jobs), expected)
            self.assertEqual(cron.add_basic_job.await_count, len(expected))
            await p._remove_scheduled_jobs()
            self.assertEqual(cron.delete_job.await_count, len(expected))
            cron.add_basic_job.reset_mock()
            cron.delete_job.reset_mock()

    async def test_private_once_per_idle_period(self):
        p = self.plugin
        p._private_targets = p._parse_private_targets(
            "demo(aiocqhttp):FriendMessage:A\ndemo:FriendMessage:A\ndemo:GroupMessage:G"
        )
        self.assertEqual(p._private_targets, {"demo:FriendMessage:A": "A"})
        p.state_manager.maybe_transition = lambda: False
        p.state_manager.get_prompt_injection = lambda: ""
        p._private_min_idle = 3600
        p._private_last_user_msg = {}
        p._enable_emotion = False
        p._fetch_weather = AsyncMock()
        p._build_private_motivation = lambda uid: "一起玩"
        p.core_memory.build_sender_prompt = lambda *args: ""
        p.context.get_current_chat_provider_id = AsyncMock(return_value="demo")
        p.context.persona_manager = NS(get_default_persona_v3=AsyncMock(return_value={}))
        p.context.llm_generate = AsyncMock(return_value=NS(completion_text="去玩呀"))
        p.context.send_message.return_value = True
        saved = {}
        p.put_kv_data = AsyncMock(side_effect=saved.__setitem__)
        p.get_kv_data = AsyncMock(side_effect=saved.get)
        records = [{"ts": time.time() - 7200}]
        p.user_msg_store.get_recent = lambda uid, limit: records
        p.quiet.is_muted = lambda *args: True
        await p._proactive_private_check()
        p.context.send_message.assert_not_awaited()
        p.quiet.is_muted = lambda *args: False
        p.context.llm_generate.return_value = NS(completion_text="「沉默」")
        await p._proactive_private_check()
        p.context.send_message.assert_not_awaited()

        async def interrupted(**kwargs):
            p._private_last_user_msg["demo:FriendMessage:A"] = time.time()
            return NS(completion_text="去玩呀")

        p.context.llm_generate.side_effect = interrupted
        await p._proactive_private_check()
        p.context.send_message.assert_not_awaited()
        p.put_kv_data.assert_not_awaited()
        p._private_last_user_msg.clear()
        p.context.llm_generate.side_effect = None
        p.context.llm_generate.return_value = NS(completion_text="去玩呀")
        await p._proactive_private_check()
        await p._proactive_private_check()
        p.context.send_message.assert_awaited_once()
        self.assertEqual(p.context.send_message.await_args.args[0], "demo:FriendMessage:A")
        with patch("time.time", return_value=time.time() + 9000):
            records[0]["ts"] = time.time() - 4000
            await p._proactive_private_check()
        self.assertEqual(p.context.send_message.await_count, 2)

    async def test_contact_uses_only_selected_private_memory(self):
        p = self.plugin
        self.config["followup"] = True
        p._private_targets = {"demo:FriendMessage:A": "A"}
        p._private_min_idle = 3600
        p._private_last_user_msg = {}
        p._enable_recall_memory = True
        p.state_manager.maybe_transition = lambda: False
        p.get_kv_data = AsyncMock(return_value=0)
        p.user_msg_store.get_recent = lambda uid, limit: [{"ts": time.time() - 7200}]
        p._send_proactive_to_private = AsyncMock(return_value=True)
        p.recall_memory = RecallMemory(p)
        p.recall_memory._summaries = [
            {"gid": "", "users": ["A"], "text": "一起堆雪人"},
            {"gid": "", "users": ["A"], "text": "上周下棋"},
            {"gid": "G", "users": ["A"], "text": "群聊"},
            {"gid": "", "users": ["B"], "text": "别人的私聊"},
            {"gid": "", "users": ["A", "B"], "text": "混合记录"},
        ]
        conv = NS(updated_at=time.time() - 7200, history=json.dumps([
            {"role": "tool", "content": "内部数据"},
            {"role": "user", "content": "下雪了"},
        ]))
        p.context.conversation_manager = NS(
            get_curr_conversation_id=AsyncMock(return_value="chat"),
            get_conversation=AsyncMock(return_value=conv),
        )
        self.ask.return_value = {
            k: NS(probability=v)
            for k, v in {"disturb": 0.8, "pending": 0, "miss": 0.2,
                         "share": 0.3, "m0": 0, "m1": 0.9}.items()
        }
        await p._proactive_private_check()
        p._send_proactive_to_private.assert_not_awaited()
        state = self.ask.await_args.args[1]
        self.assertEqual(state["旧事"], {"m0": "上周下棋", "m1": "一起堆雪人"})
        self.assertIn("更新于", state["最近私聊"])
        self.assertNotIn("内部数据", state["最近私聊"])
        self.ask.return_value["disturb"].probability = 0.1
        await p._proactive_private_check()
        p._send_proactive_to_private.assert_awaited_once()
        motivation = p._send_proactive_to_private.await_args.args[2]
        self.assertIn("堆雪人", motivation)
        self.assertNotIn("下棋", motivation)
        self.ask.side_effect = TimeoutError()
        await p._proactive_private_check()
        p._send_proactive_to_private.assert_awaited_once()
        self.ask.side_effect = None
        self.ask.return_value["m1"].probability = 0.66
        p.user_msg_store.get_recent = lambda uid, limit: [{"ts": time.time()}]
        await p._proactive_private_check()
        p._send_proactive_to_private.assert_awaited_once()
        p._active_targets = set(p._private_targets)
        await p._proactive_private_check()
        self.assertEqual(p._send_proactive_to_private.await_count, 2)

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
