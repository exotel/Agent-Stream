"""Where call outcomes live so /passthru can answer Exotel.

In memory (default): fine for one instance. Bounded by OUTCOME_TTL_SECONDS and MAX_OUTCOMES_IN_MEMORY.
Redis (OUTCOME_REDIS_URL=redis://host:6379/0): needed when several instances sit behind a load
balancer, because Exotel's Passthru request can land on a different instance than the call.
Every write also goes to memory, and reads fall back to memory if Redis is down, so a Redis
outage degrades to "this instance only" instead of failing calls.
"""
import json
import logging
import time
from collections import OrderedDict

log = logging.getLogger("afv-serializer")


class MemoryOutcomeStore:
    kind = "memory"

    def __init__(self, ttl: int, max_items: int):
        self.ttl = ttl
        self.max_items = max_items
        self.items: OrderedDict[str, tuple[float, dict]] = OrderedDict()

    def _purge(self, now: float) -> None:
        # Insertion order == age order (put() moves keys to the end), so expired items are at the front.
        while self.items:
            sid, (ts, _) = next(iter(self.items.items()))
            if now - ts <= self.ttl and len(self.items) <= self.max_items:
                break
            self.items.popitem(last=False)

    async def put(self, sid: str, outcome: dict) -> None:
        now = time.time()
        self.items[sid] = (now, outcome)
        self.items.move_to_end(sid)
        self._purge(now)

    async def get(self, sid: str):
        item = self.items.get(sid)
        if not item or time.time() - item[0] > self.ttl:
            return None
        return item[1]

    async def close(self) -> None:
        pass


class RedisOutcomeStore(MemoryOutcomeStore):
    kind = "redis"
    PREFIX = "afv:outcome:"
    OP_TIMEOUT = 0.5  # Passthru is on the call path: never wait long for Redis

    def __init__(self, url: str, ttl: int, max_items: int, metrics):
        super().__init__(ttl, max_items)
        import redis.asyncio as redis  # optional dependency, only when OUTCOME_REDIS_URL is set
        self.redis = redis.from_url(url, socket_timeout=self.OP_TIMEOUT, socket_connect_timeout=self.OP_TIMEOUT)
        self.metrics = metrics

    async def put(self, sid: str, outcome: dict) -> None:
        await super().put(sid, outcome)
        try:
            await self.redis.set(self.PREFIX + sid, json.dumps(outcome), ex=self.ttl)
        except Exception as exc:  # redis errors vary by transport; degrade to memory, but count and log
            self.metrics.inc("afv_outcome_store_errors_total", op="put")
            log.warning("[%s] outcome store put failed, kept in memory only: %r", sid, exc)

    async def get(self, sid: str):
        try:
            raw = await self.redis.get(self.PREFIX + sid)
            if raw:
                return json.loads(raw)
        except Exception as exc:
            self.metrics.inc("afv_outcome_store_errors_total", op="get")
            log.warning("[%s] outcome store get failed, using memory: %r", sid, exc)
        return await super().get(sid)

    async def close(self) -> None:
        try:
            await self.redis.aclose()
        except Exception as exc:  # shutdown path: log and continue
            log.debug("redis close failed: %r", exc)


def make_outcome_store(cfg, metrics):
    if cfg.outcome_redis_url:
        return RedisOutcomeStore(cfg.outcome_redis_url, cfg.outcome_ttl, cfg.max_outcomes, metrics)
    return MemoryOutcomeStore(cfg.outcome_ttl, cfg.max_outcomes)
