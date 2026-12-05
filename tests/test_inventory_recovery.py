import asyncio
from dataclasses import replace

import pytest

from rapip.models import GatewayError, IPState, Route
from rapip.provider import ProviderError, Webshare

HEADERS = {"Authorization": "Bearer test-api-token"}


async def test_inspection_recovers_without_restarting(gateway, client):
    ticks = []

    async def failed():
        raise GatewayError("MEMBER_BUSY", "资源状态已变化")

    async def success():
        ticks.append(True)

    await gateway._inspect("supplier_sync", failed)
    assert (await client.get("/api/v1/health/ready", headers=HEADERS)).status_code == 503
    await gateway._inspect("maintenance", success)
    assert ticks and not gateway.is_ready()
    await gateway._inspect("supplier_sync", success)
    assert (await client.get("/api/v1/health/ready", headers=HEADERS)).status_code == 200


async def test_stale_quality_batch_does_not_abort_basic_probes(gateway, monkeypatch):
    extra = replace(
        next(iter(gateway.nodes.values())), id="extra", group_id="example", state=IPState.QUARANTINED
    )
    gateway.nodes[extra.id] = extra
    gateway.quality.groups["example"] = {"enabled": True}
    gateway.ready = True

    async def busy(*args):
        raise GatewayError("MEMBER_BUSY", "资源已进入另一任务")

    monkeypatch.setattr(gateway.quality, "run", busy)
    basic = next(n for n in gateway.nodes.values() if n.group_id == "default")
    basic.state = IPState.QUARANTINED
    try:
        # Drop the minimal group stub before the successful probe persists the snapshot.
        async def probe(*args):
            gateway.quality.groups.pop("example", None)
            return True

        monkeypatch.setattr(gateway, "probe", probe)
        await gateway._probe_candidates([extra.id, basic.id])
        assert basic.state == IPState.FRESH and gateway.is_ready()
    finally:
        gateway.quality.groups.pop("example", None)


async def test_duplicate_accounts_expose_one_capacity_per_ip(gateway, client):
    original = next(iter(gateway.nodes.values()))
    gateway.accounts["second"] = replace(gateway.accounts["test"], account_id="second")
    async with gateway.changed:
        ids = gateway._ingest("second", [gateway.test_provider.rows[0]])
    await gateway._probe_candidates(ids)
    duplicate = gateway.nodes[ids[0]]
    assert duplicate.state == IPState.QUARANTINED
    assert "跨账号重复" in duplicate.reason
    stats = gateway.stats()
    assert (stats["total_ips"], stats["unique_ips"], stats["binding_limit"]) == (7, 6, 6)
    rows = (await client.get("/api/v1/nodes?account_id=second", headers=HEADERS)).json()["items"]
    assert rows[0]["ip"] == original.ip and rows[0]["duplicate_account_ids"] == ["test"]


async def test_explicit_rotate_from_removed_exit_spends_no_quota(gateway):
    binding, original, _ = await gateway.acquire(Route("admin", "same", "01"))
    gateway.test_provider.rows = [
        row for row in gateway.test_provider.rows if row["proxy_address"] != original.ip
    ]
    await gateway.sync_account("test")
    assert original.state == IPState.ARCHIVED
    gateway.accounts["test"].replacement_budget = 0
    await gateway.rotate(binding.id, expected=binding.generation)
    assert binding.node_id != original.id and binding.session == "same"
    assert not binding.unavailable and not gateway.replacements and not gateway.rotation.pending()
    assert gateway.test_provider.calls == 0


async def test_empty_inventory_requires_matching_confirmation(gateway):
    binding, old, _ = await gateway.acquire(Route("admin", "keep", "01"))
    original = gateway.test_provider.rows[:]
    gateway.test_provider.rows = []
    await gateway.sync_account("test")
    review = gateway.inventory_reviews["test"]
    assert old.state == IPState.IN_USE and len(review["missing_ips"]) == 6
    gateway.test_provider.rows = original[:1]
    with pytest.raises(GatewayError, match="清单已变化"):
        await gateway.sync_account("test", confirmation=review)
    assert old.state == IPState.IN_USE
    gateway.test_provider.rows = []
    await gateway.sync_account("test", confirmation=review)
    assert old.state == IPState.ARCHIVED and binding.session == "keep"
    assert not gateway.inventory_reviews and gateway.test_provider.calls == 0


async def test_recovery_preview_rejects_candidate_claimed_by_another_worker(gateway, client):
    binding, old, _ = await gateway.acquire(Route("admin", "keep", "01"))
    gateway.test_provider.rows = [r for r in gateway.test_provider.rows if r["proxy_address"] != old.ip]
    await gateway.sync_account("test")
    path = f"/api/v1/bindings/{binding.id}/recovery"
    preview = (await client.get(path, headers=HEADERS)).json()
    assert preview["old_ip"] == old.ip
    _, taken, _ = await gateway.acquire(Route("admin", "second", "02"))
    with pytest.raises(GatewayError, match="候选出口已变化"):
        await gateway.recover_exit(binding.id, binding.generation, taken.id)
    candidate = next(n for n in preview["candidates"] if n["id"] != taken.id)
    response = await client.post(
        path,
        headers={**HEADERS, "Idempotency-Key": "recover-test-1"},
        json={"expected_generation": 1, "node_id": candidate["id"]},
    )
    assert response.status_code == 202
    for _ in range(30):
        if binding.generation == 2:
            break
        await asyncio.sleep(0.01)
    assert binding.node_id == candidate["id"] and binding.session == "keep"
    assert not gateway.replacements and gateway.test_provider.calls == 0


@pytest.mark.parametrize("overlap", [0, 3, 6])
async def test_inventory_views_count_distinct_exits(gateway, client, overlap):
    gateway.accounts["second"] = replace(gateway.accounts["test"], account_id="second")
    rows = [
        dict(row, proxy_address=row["proxy_address"] if i < overlap else f"127.1.0.{i + 1}")
        for i, row in enumerate(gateway.test_provider.rows)
    ]
    async with gateway.changed:
        gateway._ingest("second", rows)
    response = (await client.get("/api/v1/nodes?view=exits", headers=HEADERS)).json()
    assert response["total"] == 12 - overlap
    assert gateway.stats()["inventory_overlap_count"] == overlap
    peers = gateway._inventory_overlaps()
    assert len(peers) == bool(overlap)
    if peers:
        assert peers[0]["ratio"] == overlap / (12 - overlap)
        assert peers[0]["identical"] == (overlap == 6)
        assert peers[0]["first_seen"] == gateway.overlap_since["second:test"]


async def test_expired_plan_is_never_used_to_read_replacement_inventory(gateway, monkeypatch):
    provider = Webshare(gateway.accounts["test"], "fake", gateway.client)

    async def request(method, path, **kwargs):
        assert path == "/api/v2/subscription/"
        return {"plan": 17, "end_date": "2000-01-01T00:00:00Z"}

    monkeypatch.setattr(provider, "request", request)
    with pytest.raises(ProviderError) as error:
        await provider.verify_inventory_plan()
    assert error.value.status == 410 and provider.verified_plan_id is None


async def test_failed_recovery_transfer_never_enters_paid_replacement(gateway, monkeypatch):
    node = next(iter(gateway.nodes.values()))
    await gateway.quality.save_group(
        "recover",
        {
            "name": "恢复测试",
            "auto_replace": True,
            "policy": {"samples": 1, "min_success": 1, "max_latency_ms": 500},
        },
        [node.id],
        create=True,
    )

    async def evidence(node, policy):
        return {"complete": True, "successes": 1, "max_latency_ms": 100, "exit_match": True}

    monkeypatch.setattr(gateway.quality, "network_check", evidence)
    await gateway.quality.run("recover")
    binding, old, _ = await gateway.acquire(Route("admin", "keep", "01", group="recover"))
    gateway.test_provider.rows = [r for r in gateway.test_provider.rows if r["proxy_address"] != old.ip]
    await gateway.sync_account("test")
    preview = gateway.recovery_preview(binding.id)
    candidate = preview["transfer_candidates"][0]

    async def slow(node, policy):
        return {"complete": True, "successes": 1, "max_latency_ms": 1000, "exit_match": True}

    monkeypatch.setattr(gateway.quality, "network_check", slow)
    result = await gateway.recover_exit(binding.id, binding.generation, candidate["id"], transfer=True)
    assert result["state"] == IPState.QUARANTINED
    await gateway.quality.run("recover", [candidate["id"]])
    assert binding.session == "keep" and binding.node_id == old.id
    assert not gateway.replacements and gateway.test_provider.calls == 0
