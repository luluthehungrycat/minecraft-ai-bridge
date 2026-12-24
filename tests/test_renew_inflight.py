"""Renewing a session must not refuse that session's own in-flight actions.

Each request keeps the lease it was submitted with, while Authz accepts only the
current one, so a renewal between submission and dispatch used to end in
POLICY_REJECTED and pause a running task.
"""

from __future__ import annotations

import pytest

from minecraft_ai_bridge.minecraft.actions import ActionType
from minecraft_ai_bridge.runtime import (
    ActionRequestSchema,
    ActionStatus,
    AuthzService,
    ControllerService,
)
from minecraft_ai_bridge.runtime.world_adapter import McpqWorldAdapter
from tests.conftest import MockMcpqClient

SCOPES = {"steve:control", "steve:world:edit"}


@pytest.fixture
def setup(tmp_path):
    auth = AuthzService(tmp_path / "authz.sqlite3")
    auth.register_steve("AIBot", ownership_mode="persistent", owner_id="owner")
    admin = auth.create_admin_credential("root")
    credential = auth.create_credential("AIBot", "owner", SCOPES, admin_token=admin.token)
    operator = auth.grant_admin_credential(admin.token, "world-op", {"admin:world"})
    world = MockMcpqClient()
    world.set_position(0, 64, 0)
    service = ControllerService(
        McpqWorldAdapter(world), auth, "AIBot", world_admin_token=operator.token
    )
    yield auth, world, admin, credential, service
    auth.close()


def _place(session) -> ActionRequestSchema:
    return ActionRequestSchema(
        steve_id=session.steve_id,
        controller_session_id=session.session_id,
        generation=session.generation,
        request_id="place-1",
        action=ActionType.PLACE_BLOCK,
        params={"x": 1, "y": 64, "z": 0, "block_type": "stone"},
    )


def _before_policy(monkeypatch, service, action, *, call: int) -> None:
    """Run ``action`` just before the nth policy check of the next request.

    Check 1 is the policy hook, check 2 the final one beside the backend call.
    """
    original = service._policy
    calls = 0

    async def policy(request):
        nonlocal calls
        calls += 1
        if calls == call:
            await action()
        return await original(request)

    monkeypatch.setattr(service, "_policy", policy)
    monkeypatch.setattr(service._action_service, "_policy", policy)


async def test_the_action_succeeds_without_a_renewal(setup):
    _, world, _, credential, service = setup
    session = await service.open_session(credential.token)
    result = await service.submit_action(credential.token, _place(session))
    assert result.status is ActionStatus.SUCCEEDED, result
    assert await world.get_block(1, 64, 0) == "stone"


@pytest.mark.parametrize("call", [1, 2])
@pytest.mark.parametrize("published", [True, False])
async def test_a_renewal_does_not_refuse_an_inflight_action(setup, monkeypatch, call, published):
    auth, world, _, credential, service = setup
    session = await service.open_session(credential.token)

    async def renew():
        if published:
            await service.renew_session(credential.token, session.session_id)
        else:  # committed in Authz, but the service has not cached it yet
            auth.renew_session(service._sessions[session.session_id], lease_seconds=900)

    _before_policy(monkeypatch, service, renew, call=call)
    result = await service.submit_action(credential.token, _place(session))

    assert result.status is ActionStatus.SUCCEEDED, result
    assert await world.get_block(1, 64, 0) == "stone"


@pytest.mark.parametrize("call", [1, 2])
@pytest.mark.parametrize("change", ["fenced", "released", "revoked", "reopened"])
async def test_lost_authority_still_refuses_an_inflight_action(setup, monkeypatch, call, change):
    auth, world, admin, credential, service = setup
    session = await service.open_session(credential.token)
    before = await world.get_block(1, 64, 0)
    lost = []

    async def lose():
        await service.renew_session(credential.token, session.session_id)
        if change == "fenced":
            auth.deactivate_steve(admin.token, "AIBot")
            auth.reactivate_steve(admin.token, "AIBot")
        elif change == "revoked":
            auth.revoke_credential(credential.token, authority_token=admin.token)
        else:
            await service.close_session(credential.token, session.session_id)
            if change == "reopened":  # same credential, but a newer session
                await service.open_session(credential.token)
        lost.append(change)  # a raising policy also refuses, so prove this ran

    _before_policy(monkeypatch, service, lose, call=call)
    result = await service.submit_action(credential.token, _place(session))

    assert lost == [change]
    assert result.status is ActionStatus.REJECTED
    assert await world.get_block(1, 64, 0) == before


async def test_a_renewal_does_not_grant_a_missing_delegation(setup, monkeypatch):
    auth, world, admin, _, service = setup
    limited = auth.create_credential("AIBot", "owner", {"steve:control"}, admin_token=admin.token)
    session = await service.open_session(limited.token)
    before = await world.get_block(1, 64, 0)

    async def renew():
        await service.renew_session(limited.token, session.session_id)

    _before_policy(monkeypatch, service, renew, call=1)
    result = await service.submit_action(limited.token, _place(session))

    assert result.reason_code == "POLICY_REJECTED"
    assert await world.get_block(1, 64, 0) == before
