import asyncio
import sys
import time
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from astrbot_plugin_cirno.decisions import CirnoDecisions
from astrbot_plugin_cirno.usage import Usage


def answer(kind, playful=0, pride=0, counter=0):
    return dict(feeling=NS(choice=kind), strength=NS(score=3),
                playful=NS(probability=playful), pride=NS(probability=pride),
                counter=NS(probability=counter), engage=NS(probability=.5))


class PersonalEmotionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.ask = AsyncMock()
        p = NS(_enable_core_memory=False, _enable_emotion=True,
               state_manager=NS(current_state="play"),
               mood_manager=NS(get_debug_info=lambda: {"mood_label": "惬意"}),
               emotion=NS(update_emotion=Mock()), mark_dirty=Mock(),
               context=NS(decision=NS(ask=self.ask)))
        p.usage = Usage(p)
        self.d = CirnoDecisions(p, {"enable": True, "emotion": True})
        self.e = self.d.emotions

    async def test_return_and_decay(self):
        self.ask.side_effect = [answer("anger"), answer("joy"), answer("neutral")]
        now = time.time()
        with patch("time.time", return_value=now):
            await self.e.assess("A", "甲", [], "")
            self.assertNotIn("生气", await self.e.assess("B", "乙", [], ""))
            self.assertIn("生气", await self.e.assess("A", "嗯", [], ""))
            saved = self.e.snapshot()
        restored = type(self.e)(self.d)
        restored.records = saved
        with patch("time.time", return_value=now + 3600):
            self.assertAlmostEqual(restored.current("A")["anger"], .435)
        with patch("time.time", return_value=now + 14400):
            self.assertEqual(restored.snapshot(), {})

    async def test_mixture_and_failure(self):
        self.ask.side_effect = [answer("anger", playful=1, counter=1),
                                answer("sadness", pride=1), TimeoutError(), answer("unknown")]
        self.assertIn("佯怒", await self.e.assess("A", "甲", [], ""))
        text = await self.e.assess("A", "乙", [], "")
        self.assertIn("委屈", text)
        self.assertIn("佯怒", text)
        for _ in range(2):
            self.assertEqual(await self.e.assess("A", "丙", [], ""), text)

    async def test_late_answer(self):
        started, release = asyncio.Event(), asyncio.Event()

        async def respond(heads, state, **kwargs):
            if state["对方刚说"] == "先":
                started.set()
                await release.wait()
                return answer("anger")
            return answer("joy")

        self.ask.side_effect = respond
        old = asyncio.create_task(self.e.assess("A", "先", [], ""))
        await asyncio.wait_for(started.wait(), 1)
        await self.e.assess("A", "后", [], "")
        release.set()
        await old
        self.assertEqual(list(self.e.current("A")), ["joy"])
        self.assertFalse(self.e.pending)
