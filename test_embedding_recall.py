import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from astrbot_plugin_cirno.recall_memory import RecallMemory


class EmbeddingRecallTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.plugin = SimpleNamespace(put_kv_data=AsyncMock())
        self.memory = RecallMemory(self.plugin)
        self.provider = SimpleNamespace(
            provider_config={"embedding_model": "alpha"},
            meta=lambda: SimpleNamespace(id="test"),
            get_dim=lambda: 2,
            get_embedding=AsyncMock(return_value=[1.0, 0.0]),
            get_embeddings=AsyncMock(return_value=[[1.0, 0.0]]),
        )
        self.memory.set_embed_provider(self.provider)
        self.entry = dict(text="松鼠藏了栗子", users=["A"], gid="forest", kw=["栗子"])
        self.memory._summaries = [self.entry]

    async def test_rebuild_missing_and_switched_model_only(self):
        await self.memory.backfill_vectors()
        await self.memory.backfill_vectors()
        self.provider.get_embeddings.assert_awaited_once_with(["松鼠藏了栗子"])
        self.plugin.put_kv_data.assert_awaited_once_with("recall_summaries", [self.entry])
        self.provider.provider_config["embedding_model"] = "beta"
        self.memory.set_embed_provider(self.provider)
        self.assertFalse(await self.memory.search_async("坚果", "A", current_group_id="forest"))
        self.provider.get_embedding.assert_not_awaited()
        await self.memory.backfill_vectors()
        self.assertEqual(self.provider.get_embeddings.await_count, 2)
        self.assertEqual(await self.memory.search_async("坚果", "A", current_group_id="forest"), [self.entry])

    async def test_weak_and_mismatched_vectors_do_not_fill_slots(self):
        await self.memory.backfill_vectors()
        for vector in ([0.2, 0.98], [1.0], [0.0, 0.0]):
            self.provider.get_embedding.return_value = vector
            self.assertFalse(await self.memory.search_async("嘿嘿", "A", current_group_id="forest"))
            self.assertEqual(await self.memory.search_async("栗子", "A", current_group_id="forest"), [self.entry])

    async def test_failed_batch_preserves_keyword_search_and_retries(self):
        self.provider.get_embeddings.return_value = []
        await self.memory.backfill_vectors()
        self.plugin.put_kv_data.assert_not_awaited()
        self.assertEqual(await self.memory.search_async("栗子", "A", current_group_id="forest"), [self.entry])
        self.provider.get_embeddings.return_value = [[1.0, 0.0]]
        await self.memory.backfill_vectors()
        self.provider.get_embedding.side_effect = TimeoutError()
        self.assertEqual(await self.memory.search_async("栗子", "A", current_group_id="forest"), [self.entry])
