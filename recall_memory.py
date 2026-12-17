import asyncio
import math
import time
from collections import Counter
from contextlib import nullcontext

import jieba
import jieba.posseg as pseg

from astrbot.api import logger

MIN_RECALL_COSINE = 0.38

_TOUHOU_WORDS = [
    "琪露诺", "大妖精", "雾之湖", "符卡", "幻想乡", "博丽灵梦", "雾雨魔理沙",
    "红魔馆", "永远亭", "命莲寺", "神灵庙", "冰之妖精", "冰魔法", "冰弹幕",
    "射命丸文", "八云紫", "八云蓝", "西行妖", "冴月麟", "太阳花妖精",
    "人间之里", "博丽神社", "迷途竹林", "妖怪山", "彼岸", "冥界",
]

def _init_jieba():
    for w in _TOUHOU_WORDS:
        jieba.add_word(w, freq=10000, tag="nz")

_init_jieba()


STOP_WORDS = {
    "的", "了", "在", "是", "我", "有", "和", "就", "不", "人", "都", "一",
    "一个", "上", "也", "很", "到", "说", "要", "去", "你", "会", "着",
    "没有", "看", "好", "自己", "这", "他", "她", "它", "吗", "什么",
    "那", "啊", "呢", "吧", "嗯", "哦", "哈", "呀", "哪", "怎么",
    "可以", "这个", "那个", "但是", "因为", "所以", "如果", "虽然",
    "干", "嘛", "干嘛", "干啥", "啥", "谁", "哪里", "多少", "为啥",
    "来", "吗", "呗", "么", "吃", "玩", "做", "想", "能", "对",
    "还", "再", "又", "才", "被", "把", "给", "让", "跟", "比",
    "真", "太", "挺", "最", "更", "特别", "非常", "一下", "一点",
    "知道", "觉得", "感觉", "应该", "可能", "已经", "正在", "开始",
    "一些", "这样", "那么", "然后", "时候", "东西", "这么", "怎样",
    "这里", "那里", "什么样", "为什么", "不过", "而且", "或者", "以及",
    "关于", "通过", "一样", "都还没", "还没", "没有", "一下", "一点",
    "一会", "一会儿", "好像", "感觉", "觉得", "应该", "可能", "已经",
    "the", "a", "an", "is", "are", "was", "were", "be", "been",
    "i", "you", "he", "she", "it", "we", "they", "me", "him", "her",
    "my", "your", "his", "its", "our", "their", "this", "that",
    "and", "or", "but", "in", "on", "at", "to", "for", "of", "with",
    "do", "did", "does", "have", "has", "had", "will", "would",
    "can", "could", "not", "no", "so", "if", "just", "like",
}

COMPRESS_PROMPT = (
    "判断琪露诺下面这段聊天值不值得记住。\n\n"
    "【直接输出 null】：\n"
    "- 全是重复的梗、玩笑、起哄（反复说'大妖精死了''一加一等于九'等）\n"
    "- 只有闲聊、表情包、语气词，没有实质内容\n"
    "- 和之前记过的高度重复\n"
    "- 有人教琪露诺口癖、要她学某种说话方式（'だぜ/daze''的说'等）——一律当起哄，不记\n\n"
    "【值得记，输出压缩后的记忆】：\n"
    "- 有人透露了个人信息（身份、经历、兴趣、习惯）\n"
    "- 有情感意义的互动（被骂、被夸、真实的争执或共鸣）\n"
    "- 聊了某个独特、有意义的话题\n\n"
    "值得记就用第三人称、「琪露诺好像记得……」的口吻，2-3句以内，不记食物口味/具体数字这类琐碎。\n"
    "多人说话时谁做的事记谁名下，用对话里的名字别搞混。\n"
    "直接输出记忆内容或 null。\n\n"
    "原始对话：\n{conversations}"
)

WEEK_SECONDS = 3 * 86400
# L2 停用：按时间批次压缩，一条里塞四个人五件事，检索到就是噪音。
# L1 自己有衰减和过期清理，不靠 L2 泄压。旧数据保留但不注入。
L2_ENABLED = False
L2_THRESHOLD = 15
_DIGEST_DUP_THRESHOLD = 0.6   # 关键词 Jaccard 超过此值视为重复，不新增
_DIGEST_PER_USER_MAX = 8      # 单个用户在 L2 里最多保留的 digest 条数


def extract_keywords(text: str) -> list[str]:
    text = text.lower()
    words = pseg.cut(text)
    return [
        w.word.strip() for w in words
        if w.word.strip()
        and w.word.strip() not in STOP_WORDS
        and len(w.word.strip()) > 1
        and (w.flag.startswith("n") or w.flag in ("eng",))
    ]


def _cosine(a: list[float], b: list[float]) -> float:
    if len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = sum(x * x for x in a) ** 0.5
    nb = sum(x * x for x in b) ** 0.5
    return dot / (na * nb) if na and nb else 0.0


def _jaccard(a: list[str], b: list[str]) -> float:
    sa, sb = set(a), set(b)
    if not sa or not sb:
        return 0.0
    return len(sa & sb) / len(sa | sb)


def _bm25_score(query_kw: list[str], entry_kw: list[str], corpus_avg_len: float, k1: float = 1.5, b: float = 0.75) -> float:
    """Simple BM25 score without IDF (single-document scoring against query terms)."""
    if not entry_kw or not query_kw:
        return 0.0
    tf = Counter(entry_kw)
    doc_len = len(entry_kw)
    score = 0.0
    for term in set(query_kw):
        if term not in tf:
            continue
        f = tf[term]
        norm = k1 * (1 - b + b * doc_len / max(corpus_avg_len, 1))
        score += (f * (k1 + 1)) / (f + norm)
    return score


class RecallMemory:
    def __init__(self, plugin, buffer_limit: int = 15, top_k: int = 3):
        self._plugin = plugin
        self._usage = getattr(plugin, "usage", None)
        self._buffer_limit = buffer_limit
        self._top_k = top_k
        self._buffer: list[dict] = []
        self._global_count = 0
        self._summaries: list[dict] = []
        self._digests: list[dict] = []
        self._key_event_callback = None
        self._llm_generate = None
        self._compress_lock = asyncio.Lock()
        self._embed_provider = None
        self._vec_source = None

    def set_key_event_callback(self, callback):
        self._key_event_callback = callback

    def set_llm_generate(self, llm_generate):
        self._llm_generate = llm_generate

    def set_embed_provider(self, provider):
        config = provider.provider_config
        self._vec_source = [provider.meta().id, config.get("embedding_model"), provider.get_dim()]
        self._embed_provider = provider
        if self._usage:
            self._usage.attach(provider)

    def _has_vector(self, entry: dict) -> bool:
        return bool(entry.get("vec")) and entry.get("vec_source") == self._vec_source

    async def backfill_vectors(self):
        pending = [e for e in self._summaries if e.get("text") and not self._has_vector(e)]
        for start in range(0, len(pending), 16):
            batch = pending[start:start + 16]
            try:
                with self._usage.track("backfill") if self._usage else nullcontext():
                    vectors = await self._embed_provider.get_embeddings([e["text"] for e in batch])
                    if len(vectors) != len(batch) or not all(vectors):
                        raise ValueError("incomplete embedding batch")
            except Exception as exc:
                logger.warning(f"回忆向量补建失败，保留关键词检索，下次加载重试：{type(exc).__name__}")
                return
            async with self._compress_lock:
                for entry, vector in zip(batch, vectors):
                    entry.update(vec=vector, vec_source=self._vec_source)
                await self._plugin.put_kv_data("recall_summaries", self._summaries)
        if pending:
            logger.info(f"回忆向量已补建 {len(pending)} 条")

    async def load(self):
        raw = await self._plugin.get_kv_data("recall_summaries", None)
        self._summaries = raw if isinstance(raw, list) else []
        raw = await self._plugin.get_kv_data("recall_digests", None)
        self._digests = raw if isinstance(raw, list) else []
        raw = await self._plugin.get_kv_data("recall_global_count", None)
        self._global_count = raw if isinstance(raw, int) else 0

        await self._cleanup_old()
        await self._migrate_old_format()

        logger.info(
            f"回忆记忆已加载，L1={len(self._summaries)}条，"
            f"L2={len(self._digests)}条(已停用)，全局计数={self._global_count}"
        )

    async def _migrate_old_format(self):
        raw_index = await self._plugin.get_kv_data("recall_months", None)
        if not isinstance(raw_index, list) or not raw_index:
            return
        logger.info(f"回忆记忆：检测到旧格式数据 ({len(raw_index)} 个月份)，正在清理...")
        for key in raw_index:
            await self._plugin.delete_kv_data(key)
        await self._plugin.delete_kv_data("recall_months")
        logger.info("回忆记忆：旧格式数据已清理")

    async def save(self):
        await self._plugin.put_kv_data("recall_summaries", self._summaries)
        await self._plugin.put_kv_data("recall_digests", self._digests)
        await self._plugin.put_kv_data("recall_global_count", self._global_count)

    async def forget(self, keywords: list[str]) -> int:
        """删除 L1/L2 里 text 含【全部】指定关键词的记忆条目。返回删除条数。
        profile（核心人设）不在此处理，避免误删。"""
        kws = [k.strip() for k in keywords if k.strip()]
        if not kws:
            return 0

        def _hit(entry):
            t = entry.get("text", "")
            return all(k in t for k in kws)

        before = len(self._summaries) + len(self._digests)
        self._summaries = [e for e in self._summaries if not _hit(e)]
        self._digests = [e for e in self._digests if not _hit(e)]
        removed = before - len(self._summaries) - len(self._digests)
        if removed:
            await self.save()
        return removed

    async def archive(self, user_id: str, user_name: str, user_msg: str, bot_reply: str, group_id: str | None = None):
        self._buffer.append({
            "ts": time.time(),
            "uid": str(user_id),
            "name": user_name,
            "msg": user_msg[:200],
            "reply": bot_reply[:200],
            "gid": group_id or "",
        })
        self._global_count += 1

        if self._global_count % self._buffer_limit == 0 and len(self._buffer) >= self._buffer_limit:
            batch = self._buffer[-self._buffer_limit:]
            if self._key_event_callback:
                users_in_batch: dict[str, str] = {}
                for e in batch:
                    users_in_batch[e["uid"]] = e["name"]
                async def _run_key_events():
                    await asyncio.gather(*[
                        self._key_event_callback(uid, name, [e for e in batch if e["uid"] == uid])
                        for uid, name in users_in_batch.items()
                    ], return_exceptions=True)
                asyncio.create_task(_run_key_events())
            # 按会话(gid)分桶压缩，避免把不同群/私聊的人事糊成一段而张冠李戴
            buckets: dict[tuple[str, str], list[dict]] = {}
            for e in batch:
                gid = e.get("gid", "")
                scope = ("group", gid) if gid else ("private", e["uid"])
                buckets.setdefault(scope, []).append(e)
            self._buffer = self._buffer[:-self._buffer_limit]
            for sub_batch in buckets.values():
                asyncio.create_task(self._compress(sub_batch))

    def _find_related_summaries(self, batch: list[dict]) -> list[str]:
        users = {e["uid"] for e in batch}
        batch_kw = set()
        for e in batch:
            batch_kw.update(extract_keywords(e["msg"] + " " + e["reply"]))
        related = []
        for s in self._summaries:
            user_overlap = users & set(s.get("users", []))
            kw_overlap = batch_kw & set(s.get("kw", []))
            if user_overlap and len(kw_overlap) >= 2:
                related.append(s["text"])
        return related[-3:]

    async def _compress(self, batch: list[dict]):
        if not self._llm_generate:
            logger.warning("回忆记忆：无 LLM 生成函数，跳过压缩")
            return
        # 多个会话的压缩任务并发跑，都要 append self._summaries 再整体 save，
        # 不排队的话后保存的会盖掉前一条。
        async with self._compress_lock:
            await self._compress_locked(batch)

    async def _compress_locked(self, batch: list[dict]):
        decisions = getattr(self._plugin, "decisions", None)
        if decisions and decisions.enabled("memory"):
            batch = await decisions.select_memories(batch)
            if not batch:
                return
        conv_lines = []
        for e in batch:
            if e.get("memory_kind") in ("plan", "open", "joke"):
                hint = {"plan": "约定", "open": "还没结果的事", "joke": "以后能接的梗"}
                conv_lines.append(f"【保留{hint[e['memory_kind']]}的原意，不编造结果】")
            conv_lines.append(f"{e['name']}：{e['msg']}")
            conv_lines.append(f"琪露诺：{e['reply']}")
        conversations = "\n".join(conv_lines)

        # 单人刷屏检测：某人在本批占比过高时提示 LLM 警惕带节奏/投毒
        spam_hint = ""
        if len(batch) >= 4:
            from collections import Counter
            uid_counts = Counter(e["uid"] for e in batch)
            top_uid, top_n = uid_counts.most_common(1)[0]
            if top_n / len(batch) >= 0.7 and len(uid_counts) >= 2:
                top_name = next(e["name"] for e in batch if e["uid"] == top_uid)
                spam_hint = (
                    f"\n\n注意：本批对话里「{top_name}」一个人就占了 {top_n}/{len(batch)} 条，"
                    "可能在反复刷同一件事带节奏。如果是这样，只记真正有价值的部分，"
                    "别被一个人的刷屏内容主导这段记忆。"
                )

        related = self._find_related_summaries(batch)
        if related:
            existing = "\n".join(f"- {r}" for r in related)
            prompt = COMPRESS_PROMPT.format(conversations=conversations) + (
                f"\n\n你之前关于这些人的记忆：\n{existing}\n"
                "如果新对话是旧记忆的延续或补充，把它们融合成一段更完整的记忆。"
                "不要重复旧内容，只补充新的部分。"
                "已经记过的事（包括具体细节、口味、数字等）不要再提。"
            ) + spam_hint
        else:
            prompt = COMPRESS_PROMPT.format(conversations=conversations) + spam_hint

        try:
            resp = await self._llm_generate(prompt)
            if not resp or not resp.completion_text:
                logger.warning("回忆记忆：LLM 压缩返回空结果")
                return
        except Exception as e:
            logger.error(f"回忆记忆压缩失败: {e}")
            return

        all_kw: list[str] = []
        users = set()
        ts_min = batch[0]["ts"]
        ts_max = batch[-1]["ts"]
        for e in batch:
            all_kw.extend(extract_keywords(e["msg"] + " " + e["reply"]))
            users.add(e["uid"])
        kw_unique = list(dict.fromkeys(all_kw))[:30]

        summary_text = resp.completion_text.strip()
        if summary_text.lower() == "null" or not summary_text:
            logger.info("回忆记忆：LLM 判断无价值，跳过存储")
            return

        vec = None
        if self._embed_provider:
            try:
                with self._usage.track("summary") if self._usage else nullcontext():
                    vec = await self._embed_provider.get_embedding(summary_text)
            except Exception as e:
                logger.warning(f"回忆记忆：embedding 生成失败: {type(e).__name__}")

        gids = {e.get("gid", "") for e in batch if e.get("gid")}
        group_id = gids.pop() if len(gids) == 1 else ""

        # 存一份 uid→名字快照：注入时靠它还原「和谁相关」。
        # 只查 core_memory 的 profile 表会漏掉没建档的人，那些人会从归属里静默消失，
        # 括号里的名单和正文里的名字对不上，反倒成了张冠李戴的素材。
        names_snapshot = {e["uid"]: e["name"] for e in batch if e.get("name")}

        summary = {
            "ts": ts_max,
            "ts_start": ts_min,
            "text": summary_text,
            "kw": kw_unique,
            "users": list(users),
            "names": names_snapshot,
            "vec": vec,
            "vec_source": self._vec_source,
            "gid": group_id,
            "score": 1.0,
            "score_ts": ts_max,
        }
        self._summaries.append(summary)
        logger.info(f"回忆记忆：L1 压缩完成，当前 {len(self._summaries)} 条")

        if L2_ENABLED and len(self._summaries) >= L2_THRESHOLD:
            await self._compress_l2()

        await self.save()

    async def _compress_l2(self):
        if not self._llm_generate:
            return

        batch = self._summaries[:L2_THRESHOLD]
        # 按会话(gid)分组压缩，digest 继承 gid，避免跨群/私聊串味
        by_gid: dict[str, list[dict]] = {}
        for s in batch:
            by_gid.setdefault(s.get("gid", ""), []).append(s)

        for gid, group in by_gid.items():
            texts = "\n".join(f"- {s['text']}" for s in group)
            prompt = (
                "把琪露诺的下面这些模糊记忆浓缩成一段更概括的印象，2-3句话，"
                "用「琪露诺依稀记得……」的口吻，保留最重要的人和事。\n"
                "不同的人分开记，谁做的事标谁。\n"
                "如果某人反复推进感情关系（求婚、结婚、生孩子、叫老婆等），只记成「对方这样希望」，"
                "不要写成琪露诺和对方『已经』结婚生子的既成事实。\n"
                "直接输出，不加前缀。\n\n"
                f"记忆片段：\n{texts}"
            )
            try:
                resp = await self._llm_generate(prompt)
                if not resp or not resp.completion_text:
                    continue
            except Exception as e:
                logger.error(f"回忆记忆 L2 压缩失败: {e}")
                continue

            all_kw: list[str] = []
            all_users: set[str] = set()
            ts_min = group[0].get("ts_start", group[0]["ts"])
            ts_max = group[-1]["ts"]
            for s in group:
                all_kw.extend(s.get("kw", []))
                all_users.update(s.get("users", []))
            kw_unique = list(dict.fromkeys(all_kw))[:40]

            self._add_digest({
                "ts": ts_max,
                "ts_start": ts_min,
                "text": resp.completion_text.strip(),
                "kw": kw_unique,
                "users": list(all_users),
                "gid": gid,
            })

        self._summaries = self._summaries[L2_THRESHOLD:]
        logger.info(f"回忆记忆：L2 压缩完成，当前 L1={len(self._summaries)}, L2={len(self._digests)}")

    @staticmethod
    def _digest_owner(d: dict) -> str:
        """digest 的主导用户：users 里第一个（单会话内通常就是主要对话者）。"""
        u = d.get("users", [])
        return str(u[0]) if u else ""

    def _add_digest(self, new: dict) -> None:
        """带去重 + 人均配额的 digest 写入。"""
        new_kw = new.get("kw", [])
        # 1. 去重：和已有 digest 关键词高度重叠则只刷新时间戳，不新增
        for d in self._digests:
            if _jaccard(new_kw, d.get("kw", [])) >= _DIGEST_DUP_THRESHOLD:
                if new.get("ts", 0) > d.get("ts", 0):
                    d["ts"] = new["ts"]
                return
        self._digests.append(new)
        # 2. 人均配额：单用户超额时淘汰其最旧的
        owner = self._digest_owner(new)
        if owner:
            owned = [d for d in self._digests if self._digest_owner(d) == owner]
            if len(owned) > _DIGEST_PER_USER_MAX:
                owned.sort(key=lambda d: d.get("ts", 0))
                drop = set(id(d) for d in owned[: len(owned) - _DIGEST_PER_USER_MAX])
                self._digests = [d for d in self._digests if id(d) not in drop]

    async def _cleanup_old(self):
        now = time.time()
        cutoff = now - WEEK_SECONDS

        # score 衰减：每天衰减 10%，低于 0.2 删除
        decayed = 0
        for s in self._summaries:
            if "score" not in s:
                s["score"] = 1.0
                s["score_ts"] = s.get("ts", now)
            days = (now - s["score_ts"]) / 86400
            if days >= 1:
                s["score"] = max(0.0, s["score"] * (0.9 ** days))
                s["score_ts"] = now
                decayed += 1

        before_s = len(self._summaries)
        before_d = len(self._digests)
        self._summaries = [s for s in self._summaries if s.get("score", 1.0) >= 0.2 and s.get("ts", 0) > cutoff]
        self._digests = [d for d in self._digests if d.get("ts", 0) > cutoff]
        removed = (before_s - len(self._summaries)) + (before_d - len(self._digests))
        if removed or decayed:
            logger.info(f"回忆记忆：衰减 {decayed} 条，清理 {removed} 条")
            await self.save()

    def _group_factor(
        self, entry: dict, current_user_id: str | None, current_group_id: str | None
    ) -> float:
        """跨场景硬隔离。同会话满权重；别的会话只有当事人在场才捞得出来，否则直接屏蔽。
        私聊 gid 为空，以前当"通用记忆"满权重注入，私聊剧情因此漏进了所有群。

        私聊记忆一律不进群：那是两个人之间的事，群里不该知道。单个人的私聊剧情
        能占到 L1 一多半，靠"当事人在场"放进来就是拿私聊内容淹掉群聊检索。"""
        entry_gid = entry.get("gid", "") or ""
        cur_gid = current_group_id or ""
        if entry_gid == cur_gid:
            return 1.0
        if cur_gid and not entry_gid:
            return 0.0
        if current_user_id and current_user_id in entry.get("users", []):
            return 0.5
        return 0.0

    def _score_entry_bm25(
        self, query_kw: list[str], entry: dict, corpus_avg_len: float,
        current_user_id: str | None, current_group_id: str | None, now: float
    ) -> float:
        entry_kw = entry.get("kw", [])
        bm25 = _bm25_score(query_kw, entry_kw, corpus_avg_len)
        if bm25 <= 0:
            return 0.0
        age_hours = (now - entry.get("ts", now)) / 3600
        time_decay = math.exp(-age_hours / (24 * 7))
        user_bonus = 0.2 if current_user_id and current_user_id in entry.get("users", []) else 0.0
        group_factor = self._group_factor(entry, current_user_id, current_group_id)
        return (bm25 * 0.7 + time_decay * 0.1 + user_bonus) * group_factor

    _DIVERSITY_PENALTY = [1.0, 0.5, 0.25]  # 同一用户第1/2/3+条的得分系数

    def _apply_diversity(self, scored: list[tuple[float, dict]]) -> list[tuple[float, dict]]:
        """对已排序的结果按用户降权，避免单一用户垄断结果。per-user 计数。"""
        user_counts: dict[str, int] = {}
        result = []
        for score, entry in scored:
            users = entry.get("users", [])
            max_count = max((user_counts.get(u, 0) for u in users), default=0)
            penalty = self._DIVERSITY_PENALTY[max_count] if max_count < len(self._DIVERSITY_PENALTY) else self._DIVERSITY_PENALTY[-1]
            for u in users:
                user_counts[u] = user_counts.get(u, 0) + 1
            result.append((score * penalty, entry))
        result.sort(key=lambda x: x[0], reverse=True)
        return result

    def _boost_score(self, entries: list[dict]):
        """命中的摘要 score +0.1，上限 2.0。"""
        for e in entries:
            if "score" in e:
                e["score"] = min(2.0, e["score"] + 0.1)
                e["score_ts"] = time.time()

    def _user_first_merge(
        self, scored: list[tuple[float, dict]], current_user_id: str, top_k: int
    ) -> list[dict]:
        """优先返回含当前用户的摘要，不足 top_k 时补其他摘要。"""
        user_entries = [(s, e) for s, e in scored if current_user_id in e.get("users", [])]
        other_entries = [(s, e) for s, e in scored if current_user_id not in e.get("users", [])]
        merged = user_entries[:top_k] + other_entries[:max(0, top_k - len(user_entries[:top_k]))]
        merged.sort(key=lambda x: x[0], reverse=True)
        return [e for _, e in merged[:top_k]]

    def search(self, query: str, current_user_id: str | None = None, top_k: int | None = None, current_group_id: str | None = None) -> list[dict]:
        if top_k is None:
            top_k = self._top_k
        query_kw = extract_keywords(query)
        if not query_kw:
            return []

        all_entries = self._summaries + (self._digests if L2_ENABLED else [])
        corpus_avg_len = sum(len(e.get("kw", [])) for e in all_entries) / max(len(all_entries), 1)
        now = time.time()

        scored: list[tuple[float, dict]] = []
        for entry in all_entries:
            score = self._score_entry_bm25(query_kw, entry, corpus_avg_len, current_user_id, current_group_id, now)
            if score > 0:
                scored.append((score, entry))

        scored.sort(key=lambda x: x[0], reverse=True)
        scored = self._apply_diversity(scored)
        if current_user_id:
            results = self._user_first_merge(scored, current_user_id, top_k)
        else:
            results = [entry for _, entry in scored[:top_k]]
        self._boost_score(results)
        return results

    async def search_async(
        self, query: str, current_user_id: str | None = None, top_k: int | None = None,
        current_group_id: str | None = None
    ) -> list[dict]:
        if top_k is None:
            top_k = self._top_k

        all_entries = self._summaries + (self._digests if L2_ENABLED else [])
        if not all_entries:
            return []

        # BM25 path (always runs)
        query_kw = extract_keywords(query)
        corpus_avg_len = sum(len(e.get("kw", [])) for e in all_entries) / max(len(all_entries), 1)
        now = time.time()
        bm25_scored: list[tuple[float, dict]] = []
        for entry in all_entries:
            score = self._score_entry_bm25(query_kw, entry, corpus_avg_len, current_user_id, current_group_id, now)
            if score > 0:
                bm25_scored.append((score, entry))
        bm25_scored.sort(key=lambda x: x[0], reverse=True)

        candidates = [
            e for e in all_entries
            if self._has_vector(e) and self._group_factor(e, current_user_id, current_group_id) > 0
        ]
        if not self._embed_provider or not candidates:
            bm25_scored = self._apply_diversity(bm25_scored)
            if current_user_id:
                results = self._user_first_merge(bm25_scored, current_user_id, top_k)
            else:
                results = [e for _, e in bm25_scored[:top_k]]
            self._boost_score(results)
            return results

        # Semantic path
        try:
            with self._usage.track("search") if self._usage else nullcontext():
                query_vec = await self._embed_provider.get_embedding(query)
        except Exception as e:
            logger.warning(f"回忆向量查询失败，降级到BM25: {type(e).__name__}")
            return self.search(query, current_user_id, top_k, current_group_id)

        vec_scored: list[tuple[float, dict]] = []
        for entry in candidates:
            cosine = _cosine(query_vec, entry["vec"])
            if not math.isfinite(cosine) or cosine < MIN_RECALL_COSINE:
                continue
            age_hours = (now - entry.get("ts", now)) / 3600
            time_decay = math.exp(-age_hours / (24 * 7))
            user_bonus = 0.2 if current_user_id and current_user_id in entry.get("users", []) else 0.0
            group_factor = self._group_factor(entry, current_user_id, current_group_id)
            score = (cosine * 0.6 + time_decay * 0.2 + user_bonus * 0.2) * group_factor
            vec_scored.append((score, entry))
        vec_scored.sort(key=lambda x: x[0], reverse=True)

        # RRF fusion (k=60, vector_weight=0.7, bm25_weight=0.3)
        RRF_K = 60
        rrf: dict[int, float] = {}
        id_to_entry: dict[int, dict] = {}
        for rank, (_, entry) in enumerate(vec_scored):
            eid = id(entry)
            rrf[eid] = rrf.get(eid, 0.0) + 0.7 / (RRF_K + rank + 1)
            id_to_entry[eid] = entry
        for rank, (_, entry) in enumerate(bm25_scored):
            eid = id(entry)
            rrf[eid] = rrf.get(eid, 0.0) + 0.3 / (RRF_K + rank + 1)
            id_to_entry[eid] = entry

        fused = sorted(rrf.items(), key=lambda x: x[1], reverse=True)
        fused_scored = [(score, id_to_entry[eid]) for eid, score in fused]
        fused_scored = self._apply_diversity(fused_scored)
        if current_user_id:
            results = self._user_first_merge(fused_scored, current_user_id, top_k)
        else:
            results = [entry for _, entry in fused_scored[:top_k]]
        self._boost_score(results)
        return results

    def get_recent_by_user(self, user_id: str, limit: int = 15) -> list[dict]:
        user_id = str(user_id)
        entries = [e for e in self._buffer if e.get("uid") == user_id]
        entries.sort(key=lambda e: e.get("ts", 0), reverse=True)
        return entries[:limit]

    def build_recall_prompt(self, memories: list[dict], uid_to_name: dict | None = None, is_private: bool = False) -> str:
        if not memories:
            return ""
        lines = []
        for m in memories:
            text = m.get("text", "")
            if not text:
                continue
            ts = m.get("ts", 0)
            age_days = (time.time() - ts) / 86400
            if age_days < 1:
                time_hint = "今天"
            elif age_days < 2:
                time_hint = "昨天"
            elif age_days < 4:
                time_hint = "前几天"
            else:
                time_hint = "之前"
            snapshot = m.get("names") or {}
            if uid_to_name or snapshot:
                users = m.get("users", [])
                names = [
                    snapshot.get(u) or uid_to_name.get(u, "")
                    for u in users
                    if snapshot.get(u) or (uid_to_name and u in uid_to_name)
                ]
                if len(names) > 3:
                    who = f"（和{'、'.join(names[:3])}等人相关）"
                elif names:
                    who = f"（与{'、'.join(names)}相关）"
                else:
                    who = ""
            else:
                who = ""
            scene = ""
            if is_private and m.get("gid"):
                scene = "（在群里）"
            lines.append(f"- {time_hint}{scene}{who}：{text}")
        if not lines:
            return ""
        return "【你想起的事】\n" + "\n".join(lines)

    def recent_private_memories(self, uid: str) -> list[str]:
        memories = []
        for entry in reversed(self._summaries):
            if entry.get("gid") != "" or entry.get("users") != [uid]:
                continue
            text = entry.get("text", "").strip()
            if text:
                memories.append(text[:180])
            if len(memories) == 3:
                break
        return memories

    def get_buffer_entries(self) -> list[dict]:
        return list(self._buffer)

    def get_stats(self) -> dict:
        return {
            "buffer": len(self._buffer),
            "summaries": len(self._summaries),
            "digests": len(self._digests),
            "global_count": self._global_count,
        }
