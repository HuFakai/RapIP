from dataclasses import replace

from rapip.models import GatewayError, IPState, Route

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
