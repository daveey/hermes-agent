"""Settled webhook admissions remain closeable without repeating their turn."""
import asyncio
import hashlib
import hmac
import json
from contextlib import asynccontextmanager, suppress

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from gateway.config import PlatformConfig
from gateway.platforms.webhook import WebhookAdapter
from persistence.conversation.lineage import CompressionChild
from persistence.conversation.messages import NewMessage
from tests.fixtures.storage_holder import raw_holder
from tests.fixtures.storage_read import session_row
from tests.fixtures.storage_seed import seed_session
from tests.gateway.fixtures.webhook_route_authority import mount_authority


@asynccontextmanager
async def settled_before_finalizer(*, compress=False):
    config = PlatformConfig(enabled=True, extra={
        "secret": "owned-secret",
        "routes": {"fixture": {"prompt": "{text}", "deliver": "log"}},
    })
    adapter = WebhookAdapter(config)
    app = web.Application()
    mount_authority(app, adapter)
    app.router.add_post("/webhooks/{route_name}", adapter._handle_webhook)
    async with TestClient(TestServer(app)) as client:
        body = json.dumps({"text": "one turn only"}).encode()
        headers = {
            "X-GitHub-Delivery": "settled-before-finalizer",
            "X-Hub-Signature-256": "sha256=" + hmac.new(
                b"owned-secret", body, hashlib.sha256
            ).hexdigest(),
        }
        response = await client.post("/webhooks/fixture", data=body, headers=headers)
        assert response.status == 202, await response.text()
        runner = adapter._message_handler.__self__
        authority = runner.session_authority
        row = dict(raw_holder(authority.persistence)._read_one("SELECT * FROM session_admissions"))
        claimed = authority.persistence.admissions.claim(
            epoch=authority.epoch, session_id=row["target_session_id"]
        )
        if compress:
            logical = row["target_session_id"]
            entry = runner.session_store.lookup_by_session_id(logical)
            physical = logical + "-compressed"
            authority.persistence.lineage.publish_compression_child(
                logical,
                CompressionChild(session_id=physical, source="webhook"),
                [NewMessage.from_live({"role": "user", "content": "retained summary"})],
                require_compression_lease=False,
            )
            assert runner.session_store.advance_compression_session(
                entry.session_key, logical, physical
            ) is not None
            # The logical webhook still owns terminal settlement/finalization
            # after its physical transcript rotates.
            raw_holder(authority.persistence)._execute_write(lambda conn: conn.execute(
                "UPDATE sessions SET ended_at=NULL WHERE id=?", (logical,)
            ))
            row["physical_session_id"] = physical
        authority.persistence.admissions.settle(
            epoch=authority.epoch,
            admission_id=row["admission_id"],
            generation=claimed.generation,
            outcome="completed",
        )
        # Crash after the durable settlement but before the process-local finalizer.
        for task in list(adapter._background_tasks):
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
        assert authority.persistence.sessions.get(row["target_session_id"]).ended_at is None
        yield client, body, headers, runner, authority, row


@pytest.mark.asyncio
async def test_restart_finalizes_settled_webhook_without_provider_retry(monkeypatch):
    async with settled_before_finalizer() as (_client, _body, _headers, runner, authority, row):
        from gateway import run_runtime
        from gateway.session_authority import initialize_session_authority

        async def skip_unrelated_hosted_service(_runner):
            return None

        monkeypatch.setattr(
            "gateway.session_hosted_service.ensure_hosted_service",
            skip_unrelated_hosted_service,
        )
        restarted = await initialize_session_authority(
            runner,
            profile_id=authority.profile_id,
            instance_id="replacement-owner",
            persistence=authority.persistence,
        )
        scheduled = []
        restarted._schedule = scheduled.append

        await run_runtime.recover_gateway_native_sessions(runner)

        saved = session_row(authority.persistence, row["target_session_id"])
        assert saved["end_reason"] == "webhook_complete"
        assert scheduled == []
        assert len(raw_holder(authority.persistence)._read_all("SELECT * FROM session_admissions")) == 1


@pytest.mark.asyncio
async def test_restart_reauthorizes_compressed_route_but_finalizes_logical_webhook():
    async with settled_before_finalizer(compress=True) as (
        _client, _body, _headers, runner, authority, row
    ):
        from gateway.platforms.webhook_ingress import recover_webhook_finalizations
        from gateway.session_authority import initialize_session_authority

        logical = row["target_session_id"]
        physical = row["physical_session_id"]
        entry = runner.session_store.lookup_by_session_id(physical)
        unrelated = physical + "-branch"
        seed_session(
            authority.persistence,
            unrelated,
            "webhook",
            parent_session_id=physical,
            model_config={"_branched_from": physical},
        )
        unrelated_before = session_row(authority.persistence, unrelated)

        restarted = await initialize_session_authority(
            runner,
            profile_id=authority.profile_id,
            instance_id="replacement-owner",
            persistence=authority.persistence,
        )
        scheduled = []
        restarted._schedule = scheduled.append
        sent = []

        async def forbid_send(*args, **kwargs):
            sent.append((args, kwargs))

        adapter = runner._adapter_for_source(entry.origin)
        adapter.send = forbid_send

        results = await recover_webhook_finalizations(restarted)

        assert results == {logical: "finalized"}
        assert authority.persistence.sessions.get(logical).end_reason == "webhook_complete"
        assert authority.persistence.sessions.get(physical).ended_at is None
        assert session_row(authority.persistence, unrelated) == unrelated_before
        assert scheduled == []
        assert sent == []
        admissions = raw_holder(authority.persistence)._read_all("SELECT * FROM session_admissions")
        assert len(admissions) == 1
        assert admissions[0]["target_session_id"] == logical
        assert admissions[0]["status"] == "terminal"


@pytest.mark.asyncio
async def test_duplicate_request_finalizes_settled_webhook_without_reexecution():
    async with settled_before_finalizer() as (client, body, headers, _runner, authority, row):
        scheduled = []
        authority._schedule = scheduled.append
        response = await client.post("/webhooks/fixture", data=body, headers=headers)

        assert response.status == 200, await response.text()
        assert (await response.json())["status"] == "duplicate"
        assert authority.persistence.sessions.get(row["target_session_id"]).end_reason == "webhook_complete"
        assert scheduled == []
        assert len(raw_holder(authority.persistence)._read_all("SELECT * FROM session_admissions")) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "stage",
    ["unfinalized_webhook_admissions", "get", "logical_owner", "physical_target", "finalize_webhook"],
)
async def test_recover_webhook_finalizations_keeps_event_loop_responsive(monkeypatch, stage):
    import threading
    from gateway.platforms import webhook_ingress
    from gateway.session_authority import initialize_session_authority

    async with settled_before_finalizer() as (_client, _body, _headers, runner, authority, row):
        restarted = await initialize_session_authority(
            runner,
            profile_id=authority.profile_id,
            instance_id="replacement-owner",
            persistence=authority.persistence,
        )
        owner_thread = threading.get_ident()
        entered, release, control = threading.Event(), threading.Event(), threading.Event()
        observed = []

        if stage == "finalize_webhook":
            target, attr = webhook_ingress, "finalize_webhook"
        elif stage in {"logical_owner", "physical_target"}:
            target, attr = restarted, stage
        else:
            target, attr = restarted.persistence.admissions, stage
        original = getattr(target, attr)

        def stalled(*args, **kwargs):
            observed.append(threading.get_ident())
            if not entered.is_set():
                entered.set()
                release.wait(3)
            return original(*args, **kwargs)

        async def control_task():
            await asyncio.to_thread(entered.wait, 5)
            control.set()
            release.set()

        monkeypatch.setattr(target, attr, stalled)
        heartbeat = asyncio.create_task(control_task())
        try:
            results = await webhook_ingress.recover_webhook_finalizations(restarted)
            assert results == {row["target_session_id"]: "finalized"}
            assert control.is_set(), f"{stage} blocked the event loop"
            assert observed and all(tid != owner_thread for tid in observed)
        finally:
            release.set()
            await heartbeat


@pytest.mark.asyncio
async def test_cancelled_recovery_retains_inflight_finalizer_for_retirement(monkeypatch):
    import threading

    from gateway.platforms import webhook_ingress as recovery
    from gateway.session_runtime_workers import mutation_tasks

    async with settled_before_finalizer() as (_client, _body, _headers, _runner, authority, row):
        entered, release = threading.Event(), threading.Event()
        original = recovery.finalize_webhook
        calls = []

        def held_finalizer(owner, receipt):
            calls.append(receipt.admission_id)
            entered.set()
            assert release.wait(10)
            return original(owner, receipt)

        monkeypatch.setattr(recovery, 'finalize_webhook', held_finalizer)
        task = asyncio.create_task(recovery.recover_webhook_finalizations(authority))
        try:
            assert await asyncio.to_thread(entered.wait, 5)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            retained = mutation_tasks(authority)
            assert len(retained) == 1, 'retirement must still see the active finalization writer'
            assert not retained[0].done()
            assert authority.persistence.sessions.get(row['target_session_id']).ended_at is None
            release.set()
            await asyncio.wait_for(asyncio.shield(retained[0]), 5)
            assert authority.persistence.sessions.get(row['target_session_id']).end_reason == 'webhook_complete'
            assert calls == [row['admission_id']]
            assert mutation_tasks(authority) == []
            assert await recovery.recover_webhook_finalizations(authority) == {}
        finally:
            release.set()
            if not task.done():
                await task
            for retained_task in mutation_tasks(authority):
                await asyncio.shield(retained_task)


