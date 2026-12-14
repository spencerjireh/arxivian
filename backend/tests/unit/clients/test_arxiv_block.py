"""Tests for the shared arXiv 403 record and its probe schedule."""

import json

import pytest
from redis.exceptions import ConnectionError as RedisConnectionError

from src.clients import arxiv_block
from src.clients.arxiv_block import (
    BLOCK_KEY,
    COOLDOWN_KEY,
    DAY_SECONDS,
    INCONCLUSIVE_RETRY_SECONDS,
    PROBE_LOCK_KEY,
    ArxivBlockGate,
    probe_gap_seconds,
)
from src.exceptions import ArxivAPIError, ArxivBlockedError


class _FakeRedis:
    """The four commands the gate uses, over a dict. `broken` makes every call fail."""

    def __init__(self):
        self.data: dict[str, str] = {}
        self.ttls: dict[str, int] = {}
        self.broken = False

    def _guard(self):
        if self.broken:
            raise RedisConnectionError("redis is down")

    async def get(self, key):
        self._guard()
        return self.data.get(key)

    async def set(self, key, value, nx=False, ex=None):
        self._guard()
        if nx and key in self.data:
            return None
        self.data[key] = value
        if ex is not None:
            self.ttls[key] = ex
        return True

    async def ttl(self, key):
        self._guard()
        if key not in self.data:
            return -2
        return self.ttls.get(key, -1)

    async def delete(self, *keys):
        self._guard()
        for key in keys:
            self.data.pop(key, None)


@pytest.fixture
def clock(monkeypatch):
    """A settable `time.time()` for the gate module."""
    now = {"t": 1_000_000.0}
    monkeypatch.setattr(arxiv_block.time, "time", lambda: now["t"])
    return now


@pytest.fixture
def gate():
    gate = ArxivBlockGate("redis://unused")
    gate._redis = _FakeRedis()
    return gate


def _record(gate) -> dict:
    return json.loads(gate._redis.data[BLOCK_KEY])


class TestProbeSchedule:
    def test_gaps_are_one_two_four_then_seven_days(self):
        days = [probe_gap_seconds(n) // DAY_SECONDS for n in range(6)]
        assert days == [1, 2, 4, 7, 7, 7]

    async def test_refused_probes_walk_the_schedule(self, gate, clock):
        await gate.record_403()
        gaps = []
        for _ in range(4):
            clock["t"] = _record(gate)["next_probe_at"]
            assert await gate.claim_probe() is not None
            await gate.probe_refused()
            gaps.append((_record(gate)["next_probe_at"] - clock["t"]) / DAY_SECONDS)

        assert (await gate.get()).probes_refused == 4
        assert gaps == [2, 4, 7, 7]


class TestCheck:
    async def test_passes_when_nothing_is_on_record(self, gate):
        await gate.check()

    async def test_raises_while_a_block_is_on_record(self, gate, clock):
        await gate.record_403()

        with pytest.raises(ArxivBlockedError) as excinfo:
            await gate.check()

        # The on-demand lookup turns any ArxivAPIError into a 503, so this must be one.
        assert isinstance(excinfo.value, ArxivAPIError)
        assert excinfo.value.details["next_probe_at"] == clock["t"] + DAY_SECONDS

    async def test_an_unreachable_redis_reads_as_blocked(self, gate):
        """Not knowing whether arXiv blocked us is not permission to send."""
        gate._redis.broken = True

        with pytest.raises(ArxivBlockedError) as excinfo:
            await gate.check()

        assert excinfo.value.details["reason"] == "block_state_unavailable"


class TestRecord:
    async def test_first_403_schedules_a_probe_a_day_out(self, gate, clock):
        await gate.record_403()

        block = await gate.get()
        assert block.blocked_at == clock["t"]
        assert block.next_probe_at == clock["t"] + DAY_SECONDS
        assert block.probes_refused == 0
        assert block.pending_week is None

    async def test_a_second_403_does_not_move_the_probe(self, gate, clock):
        """Two requests refused together must not push the first probe out."""
        await gate.record_403()
        first = _record(gate)
        clock["t"] += 3600

        await gate.record_403(pending_week="2026-11-30")

        second = _record(gate)
        assert second["next_probe_at"] == first["next_probe_at"]
        assert second["blocked_at"] == first["blocked_at"]
        assert second["pending_week"] == "2026-11-30"

    async def test_pending_week_is_only_noted_on_an_existing_block(self, gate):
        await gate.set_pending_week("2026-11-30")
        assert BLOCK_KEY not in gate._redis.data

        await gate.record_403()
        await gate.set_pending_week("2026-11-30")
        await gate.set_pending_week("2026-12-07")
        assert (await gate.get()).pending_week == "2026-12-07"

    async def test_a_failed_write_is_swallowed(self, gate):
        gate._redis.broken = True
        await gate.record_403()
        await gate.set_pending_week("2026-11-30")


class TestClaimProbe:
    async def test_nothing_to_claim_without_a_block(self, gate):
        assert await gate.claim_probe() is None

    async def test_not_claimable_before_it_is_due(self, gate, clock):
        await gate.record_403()
        clock["t"] += DAY_SECONDS - 1

        assert await gate.claim_probe() is None

    async def test_only_one_caller_wins_a_due_probe(self, gate, clock):
        await gate.record_403(pending_week="2026-11-30")
        clock["t"] += DAY_SECONDS

        first = await gate.claim_probe()
        second = await gate.claim_probe()

        assert first is not None and first.pending_week == "2026-11-30"
        assert second is None

    async def test_an_unreachable_redis_claims_nothing(self, gate):
        gate._redis.broken = True
        assert await gate.claim_probe() is None


class TestProbeOutcomes:
    async def test_an_answer_clears_the_record_and_the_claim(self, gate, clock):
        await gate.record_403()
        clock["t"] += DAY_SECONDS
        await gate.claim_probe()

        await gate.clear()

        assert gate._redis.data == {}
        await gate.check()

    async def test_a_refusal_releases_the_claim(self, gate, clock):
        await gate.record_403()
        clock["t"] += DAY_SECONDS
        await gate.claim_probe()

        await gate.probe_refused()

        assert PROBE_LOCK_KEY not in gate._redis.data
        # Still blocked, and not due again until the next gap has passed.
        assert await gate.claim_probe() is None
        with pytest.raises(ArxivBlockedError):
            await gate.check()

    async def test_an_inconclusive_probe_comes_back_sooner_without_advancing(self, gate, clock):
        await gate.record_403()
        clock["t"] += DAY_SECONDS
        await gate.claim_probe()

        await gate.probe_inconclusive()

        block = await gate.get()
        assert block.probes_refused == 0
        assert block.next_probe_at == clock["t"] + INCONCLUSIVE_RETRY_SECONDS
        assert PROBE_LOCK_KEY not in gate._redis.data


class TestCooldown:
    async def test_none_running_reads_as_zero(self, gate):
        assert await gate.cooldown_remaining() == 0.0

    async def test_a_429_starts_one_for_the_given_seconds(self, gate):
        await gate.start_cooldown(300)

        assert COOLDOWN_KEY in gate._redis.data
        assert await gate.cooldown_remaining() == 300.0

    async def test_it_is_independent_of_the_block(self, gate):
        await gate.start_cooldown(300)

        await gate.check()  # a cooldown is not a block

    async def test_an_unreachable_redis_is_swallowed_both_ways(self, gate):
        gate._redis.broken = True

        await gate.start_cooldown(300)
        assert await gate.cooldown_remaining() == 0.0
