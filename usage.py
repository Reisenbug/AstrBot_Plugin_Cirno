import asyncio
import time
from collections import Counter
from contextlib import contextmanager
from contextvars import ContextVar
from weakref import WeakSet

import httpx


LABELS = {
    "emotion": "对话情绪",
    "interject": "群聊插嘴", "relationship": "关系变化", "memory": "记忆筛选",
    "followup": "补一句", "continue_chat": "私聊续话", "contact": "主动私聊",
    "search": "向量查询", "summary": "向量归档", "backfill": "向量补录",
}
_current = ContextVar("cirno_usage", default=None)


async def _read_usage(response):
    sample = _current.get()
    if sample is None or not response.is_success:
        return
    if not response.url.path.rstrip("/").endswith(("/decisions", "/embeddings")):
        return
    await response.aread()
    try:
        usage = response.json()["usage"]
        total = usage["total_tokens"]
        if type(total) is int and total >= 0:
            sample["tokens"] += total
    except (ValueError, KeyError, TypeError):
        pass


class Usage:
    def __init__(self, plugin):
        self.plugin = plugin
        self.days = {}
        self.clients = WeakSet()

    def attach(self, provider):
        client = getattr(provider, "client", None)
        client = getattr(client, "_client", client)
        if isinstance(client, httpx.AsyncClient) and client not in self.clients:
            self.clients.add(client)
            client.event_hooks["response"].append(_read_usage)

    def detach(self):
        for client in self.clients:
            hooks = client.event_hooks["response"]
            if _read_usage in hooks:
                hooks.remove(_read_usage)
        self.clients.clear()

    def add(self, feature, **counts):
        day = time.strftime("%Y-%m-%d")
        row = self.days.setdefault(day, {}).setdefault(feature, {})
        for key, value in counts.items():
            row[key] = row.get(key, 0) + value
        self.plugin.mark_dirty("usage")

    @contextmanager
    def track(self, feature):
        sample = Counter()
        token = _current.set(sample)
        start = time.monotonic()
        try:
            yield sample
        except (TimeoutError, httpx.TimeoutException):
            sample["timeout"] = 1
            raise
        except asyncio.CancelledError:
            sample["cancel"] = 1
            raise
        except Exception:
            sample["error"] = 1
            raise
        else:
            sample["ok"] = 1
        finally:
            _current.reset(token)
            sample["ms"] = round((time.monotonic() - start) * 1000)
            sample["calls"] = 1
            sample["missing"] = int("tokens" not in sample)
            self.add(feature, **sample)

    def report(self, day):
        rows = self.days.get(day, {})
        lines = [f"{day} 琪露诺 Decision / Embedding"]
        if not rows:
            return "当天没有用量记录"
        total = Counter()
        for feature, row in rows.items():
            c = Counter(row)
            total.update(c)
            n = c["calls"]
            names = {"error": "失败", "timeout": "超时", "cancel": "取消", "missing": "缺用量"}
            results = " ".join(
                f"{names.get(k, k)}{v}" for k, v in row.items()
                if k not in {"calls", "ms", "tokens", "ok"} and (v or k == "尝试")
            )
            lines.append(
                f"{LABELS[feature]} 成功{c['ok']}/{n} 均耗{c['ms']/max(1,n):.0f}ms "
                f"已报{c['tokens']} tokens {results}".rstrip()
            )
        lines.append(f"共{total['calls']}次，已报{total['tokens']} tokens，缺用量{total['missing']}次")
        return "\n".join(lines)
