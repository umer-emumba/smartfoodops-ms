"""Content drafts against a real ai_db (step 5): the worker's attempt
(ready / retry later / failed), and the owner-only API — request (202 and
queued), read, accept (applied through restaurant-service, once), reject."""

from typing import Any

import pytest
from app.api import chat as chat_api
from app.api import content as content_api
from app.config import settings
from app.content import data, service
from app.content.kinds import DescriptionOut
from app.llm import LLMRateLimited
from app.main import app
from app.models import ContentDraft, DraftStatus, Interaction
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from sfo_auth import Role
from sfo_auth.testing import make_test_token
from sqlalchemy import select, update

from tests.assistant_fakes import chat, llm
from tests.test_content import _facts

pytestmark = pytest.mark.db

_real_apply = service._apply

OWNER = "u-owner"


def _as(user_id: str = OWNER, role: Role = Role.RESTAURANT_ADMIN) -> dict[str, str]:
    token = make_test_token(user_id=user_id, role=role, jwks_url=settings.jwt_jwks_url)
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def world(sessions, monkeypatch):
    """r-1 belongs to OWNER; the index holds `_facts()`; restaurant-service
    calls made by accept are recorded, not sent."""
    queued: list[str] = []
    applied: list[tuple[str, str, dict, str]] = []

    async def owner_of(restaurant_id: str) -> str:
        if restaurant_id != "r-1":
            from sfo_common.errors import NotFoundError

            raise NotFoundError("Restaurant not found")
        return OWNER

    async def facts(restaurant_id: str, **_: Any):
        return _facts()

    async def apply(method: str, path: str, body: dict, token: str) -> dict:
        applied.append((method, path, body, token))
        return {"id": "promo-1"}

    monkeypatch.setattr(service, "owner_of", owner_of)
    monkeypatch.setattr(data, "facts", facts)
    monkeypatch.setattr(service, "_apply", apply)
    app.dependency_overrides[chat_api.get_sessions] = lambda: sessions
    app.dependency_overrides[content_api.get_enqueue] = lambda: queued.append
    yield {"queued": queued, "applied": applied}
    app.dependency_overrides.clear()


async def _call(method: str, path: str, headers: dict | None = None, **kw: Any):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        return await c.request(method, path, headers=_as() if headers is None else headers, **kw)


async def _requested(kind: str = "menu_description", **params: Any) -> dict:
    body = {"restaurant_id": "r-1", "kind": kind, **params}
    if kind == "menu_description":
        body.setdefault("menu_item_id", "m-1")
    resp = await _call("POST", "/v1/ai/content", json=body)
    assert resp.status_code == 202, resp.text
    return resp.json()


# --- Requesting: owner only, queued, nothing generated in the request ---


async def test_the_owner_gets_202_and_the_draft_is_queued(world) -> None:
    draft = await _requested()
    assert draft["status"] == "pending" and draft["params"] == {"menu_item_id": "m-1"}
    assert world["queued"] == [draft["id"]]


async def test_only_the_restaurants_owner(world) -> None:
    body = {"restaurant_id": "r-1", "kind": "feedback_summary"}
    assert (await _call("POST", "/v1/ai/content", _as("u-other"), json=body)).status_code == 403
    customer = _as("u-c", Role.CUSTOMER)
    assert (await _call("POST", "/v1/ai/content", customer, json=body)).status_code == 403
    missing = {"restaurant_id": "r-404", "kind": "feedback_summary"}
    assert (await _call("POST", "/v1/ai/content", json=missing)).status_code == 404
    no_item = {"restaurant_id": "r-1", "kind": "menu_description"}
    assert (await _call("POST", "/v1/ai/content", json=no_item)).status_code == 422
    assert world["queued"] == []


# --- The worker's attempt ---


async def test_a_draft_is_generated_and_checked(world, sessions) -> None:
    draft = await _requested()
    fast = chat(DescriptionOut(description="Chicken in a fiery karahi gravy."))
    assert await service.generate(sessions, llm(chat(), fast), draft["id"]) == "ready"
    got = (await _call("GET", f"/v1/ai/content/{draft['id']}")).json()
    assert got["status"] == "ready"
    assert got["output"]["description"] == "Chicken in a fiery karahi gravy."
    async with sessions() as s:
        row = (await s.scalars(select(Interaction))).one()
    assert row.kind == "content" and row.intent == "menu_description"
    assert row.prompt_version == "content_rules@v1,content_description@v1"
    # A second task for the same draft (sweep, redelivery) does nothing.
    assert await service.generate(sessions, llm(chat(), fast), draft["id"]) == "skipped"


async def test_a_rate_limit_leaves_it_pending_for_another_attempt(world, sessions) -> None:
    draft = await _requested()
    busy = chat(("DescriptionOut", LLMRateLimited("429")))
    assert await service.generate(sessions, llm(chat(), busy), draft["id"]) == "pending"
    async with sessions() as s:
        row = await s.get(ContentDraft, draft["id"])
    assert row.attempts == 1 and row.error == "llm_rate_limited"


async def test_no_llm_or_a_missing_dish_fails_with_the_reason(world, sessions) -> None:
    draft = await _requested()
    unconfigured = llm(chat(), chat(), llm_api_key=SecretStr(""))
    unconfigured._factory = None
    assert await service.generate(sessions, unconfigured, draft["id"]) == "failed"
    gone = await _requested(menu_item_id="m-404")
    fast = chat(DescriptionOut(description="x" * 20))
    assert await service.generate(sessions, llm(chat(), fast), gone["id"]) == "failed"
    got = (await _call("GET", f"/v1/ai/content/{gone['id']}")).json()
    assert "isn't on this restaurant's menu" in got["error"]


# --- Deciding ---


async def _ready(sessions, kind: str = "menu_description", **params: Any) -> str:
    draft = await _requested(kind, **params)
    answers = {
        "menu_description": DescriptionOut(description="Chicken in a fiery karahi gravy."),
    }
    if kind == "promotion":
        from tests.test_content import _promo

        smart, fast = chat(_promo()), chat()
    else:
        smart, fast = chat(), chat(answers[kind])
    assert await service.generate(sessions, llm(smart, fast), draft["id"]) == "ready"
    return str(draft["id"])


async def test_accepting_a_description_patches_the_menu_item_as_the_owner(world, sessions):
    draft_id = await _ready(sessions)
    resp = await _call("POST", f"/v1/ai/content/{draft_id}/accept")
    assert resp.status_code == 200 and resp.json()["status"] == "accepted"
    [(method, path, body, token)] = world["applied"]
    assert (method, path) == ("PATCH", "/v1/restaurants/r-1/menu/items/m-1")
    assert body == {"description": "Chicken in a fiery karahi gravy."} and token
    # Once only: a second click is 409, nothing applied twice.
    assert (await _call("POST", f"/v1/ai/content/{draft_id}/accept")).status_code == 409
    assert len(world["applied"]) == 1


async def test_accepting_a_promotion_creates_it(world, sessions) -> None:
    draft_id = await _ready(sessions, "promotion")
    resp = await _call("POST", f"/v1/ai/content/{draft_id}/accept")
    applied = resp.json()["applied"]
    assert applied["promotion_id"] == "promo-1"
    [(method, path, body, _)] = world["applied"]
    # The window sent is fixed at accept time, and recorded with the draft.
    assert (applied["valid_from"], applied["valid_until"]) == (
        body["valid_from"],
        body["valid_until"],
    )
    assert (method, path) == ("POST", "/v1/restaurants/r-1/promotions")
    assert body["code"] == "LUNCH15" and body["discount_value"] == "15.0"
    assert set(body) == {
        "code",
        "discount_type",
        "discount_value",
        "valid_from",
        "valid_until",
        "max_uses",
    }


async def test_rejecting_changes_nothing(world, sessions) -> None:
    draft_id = await _ready(sessions)
    resp = await _call("POST", f"/v1/ai/content/{draft_id}/reject")
    assert resp.json()["status"] == "rejected" and world["applied"] == []
    assert (await _call("POST", f"/v1/ai/content/{draft_id}/accept")).status_code == 409


async def test_a_pending_draft_cant_be_accepted_and_others_cant_see_it(world) -> None:
    draft = await _requested()
    assert (await _call("POST", f"/v1/ai/content/{draft['id']}/accept")).status_code == 409
    other = await _call("GET", f"/v1/ai/content/{draft['id']}", _as("u-other"))
    assert other.status_code == 404
    listed = (await _call("GET", "/v1/ai/content", params={"restaurant_id": "r-1"})).json()
    assert [d["id"] for d in listed["items"]] == [draft["id"]]


async def test_generation_and_decision_are_analytics_events(world, sessions) -> None:
    from app.models import OutboxEvent

    draft_id = await _ready(sessions)
    await _call("POST", f"/v1/ai/content/{draft_id}/reject")
    async with sessions() as s:
        rows = (await s.scalars(select(OutboxEvent).order_by(OutboxEvent.created_at))).all()
    assert [r.event_type for r in rows] == ["AiInteractionRecorded", "ContentDraftDecided"]
    assert rows[0].payload["kind"] == "content" and rows[0].payload["restaurant_id"] == "r-1"
    assert rows[1].payload == {
        "draft_id": draft_id,
        "restaurant_id": "r-1",
        "owner_id": OWNER,
        "kind": "menu_description",
        "decision": "rejected",
    }


# --- Accept vs reject, retries, and a stuck apply (review 2026-11-26 #1, #6) ---


async def _status(sessions, draft_id: str) -> str:
    async with sessions() as s:
        row = await s.get(ContentDraft, draft_id)
    return str(row.status)


async def test_a_reject_during_an_accept_is_refused_not_left_with_a_live_promotion(
    world, sessions, monkeypatch
) -> None:
    """The reject lands while restaurant-service is creating the promotion:
    the accept already holds the draft, so the reject is the one refused."""
    draft_id = await _ready(sessions, "promotion")
    during: list[int] = []

    async def slow_apply(method: str, path: str, body: dict, token: str) -> dict:
        during.append((await _call("POST", f"/v1/ai/content/{draft_id}/reject")).status_code)
        during.append((await _call("POST", f"/v1/ai/content/{draft_id}/accept")).status_code)
        shown = (await _call("GET", f"/v1/ai/content/{draft_id}")).json()["status"]
        assert shown == "ready"  # in-between states aren't shown to the owner
        return {"id": "promo-1"}

    monkeypatch.setattr(service, "_apply", slow_apply)
    resp = await _call("POST", f"/v1/ai/content/{draft_id}/accept")
    assert resp.status_code == 200 and resp.json()["status"] == "accepted"
    assert during == [409, 409]
    assert await _status(sessions, draft_id) == "accepted"


async def test_a_failed_apply_puts_the_draft_back_for_the_owner(
    world, sessions, monkeypatch
) -> None:
    draft_id = await _ready(sessions, "promotion")

    async def down(*_: Any) -> dict:
        from sfo_common.errors import ConflictError

        raise ConflictError("Restaurants are unavailable right now; try again")

    monkeypatch.setattr(service, "_apply", down)
    assert (await _call("POST", f"/v1/ai/content/{draft_id}/accept")).status_code == 409
    assert await _status(sessions, draft_id) == "ready"
    assert (await _call("POST", f"/v1/ai/content/{draft_id}/reject")).status_code == 200


async def test_an_accept_that_died_mid_apply_frees_the_draft_after_its_lease(
    world, sessions
) -> None:
    draft_id = await _ready(sessions)
    async with sessions() as s:
        await s.execute(
            update(ContentDraft)
            .where(ContentDraft.id == draft_id)
            .values(status=DraftStatus.APPLYING)
        )
        await s.commit()
    # Fresh: another accept is in flight.
    assert (await _call("POST", f"/v1/ai/content/{draft_id}/accept")).status_code == 409
    async with sessions() as s:
        stale = service._now().timestamp() - settings.content_apply_lease_seconds - 5
        from datetime import UTC, datetime

        await s.execute(
            update(ContentDraft)
            .where(ContentDraft.id == draft_id)
            .values(updated_at=datetime.fromtimestamp(stale, UTC))
        )
        await s.commit()
    assert (await _call("POST", f"/v1/ai/content/{draft_id}/accept")).status_code == 200


def _restaurant_service(existing: list[dict]) -> Any:
    """restaurant-service as it answers when the promotion was already
    created by an earlier accept that timed out: 409 on create, listed."""
    import httpx

    def handle(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            msg = "A promotion with this code already exists for this restaurant"
            return httpx.Response(409, json={"error": {"code": "conflict", "message": msg}})
        return httpx.Response(200, json=existing)

    return httpx.AsyncClient(base_url="http://r", transport=httpx.MockTransport(handle))


async def test_retrying_an_accept_whose_promotion_was_created_counts_it_as_applied(
    world, sessions, monkeypatch
) -> None:
    draft_id = await _ready(sessions, "promotion")
    mine = {"id": "promo-9", "code": "LUNCH15", "discount_type": "percentage"}
    mine |= {"discount_value": "15.00", "max_uses": 200}
    monkeypatch.setattr(service, "_apply", _real_apply)
    monkeypatch.setattr(service, "restaurants", _restaurant_service([mine]))
    resp = await _call("POST", f"/v1/ai/content/{draft_id}/accept")
    assert resp.status_code == 200, resp.text
    assert resp.json()["applied"]["promotion_id"] == "promo-9"


async def test_a_code_taken_by_a_different_promotion_is_still_refused(
    world, sessions, monkeypatch
) -> None:
    draft_id = await _ready(sessions, "promotion")
    other = {"id": "promo-1", "code": "LUNCH15", "discount_type": "fixed_amount"}
    other |= {"discount_value": "100.00", "max_uses": None}
    monkeypatch.setattr(service, "_apply", _real_apply)
    monkeypatch.setattr(service, "restaurants", _restaurant_service([other]))
    resp = await _call("POST", f"/v1/ai/content/{draft_id}/accept")
    assert resp.status_code == 422 and "already in use" in resp.text
    assert await _status(sessions, draft_id) == "ready"


# --- One worker at a time, a bounded number of attempts (review #2) ---


async def _age(sessions, draft_id: str, seconds: float) -> None:
    from datetime import UTC, datetime

    async with sessions() as s:
        await s.execute(
            update(ContentDraft)
            .where(ContentDraft.id == draft_id)
            .values(updated_at=datetime.fromtimestamp(service._now().timestamp() - seconds, UTC))
        )
        await s.commit()


async def test_a_draft_being_generated_is_not_claimed_or_swept_again(world, sessions) -> None:
    draft = await _requested()
    claimed = await service._claim(sessions, draft["id"])
    assert claimed is not None and await _status(sessions, draft["id"]) == "generating"
    # A slow generation, past the sweep's 120 s but inside the lease.
    await _age(sessions, draft["id"], settings.content_sweep_after_seconds + 60)
    assert draft["id"] not in await service.stale_pending(
        sessions, settings.content_sweep_after_seconds
    )
    assert await service._claim(sessions, draft["id"]) is None
    shown = (await _call("GET", f"/v1/ai/content/{draft['id']}")).json()["status"]
    assert shown == "pending"


async def test_a_dead_workers_draft_is_taken_over_and_its_late_result_dropped(
    world, sessions
) -> None:
    draft = await _requested()
    first = await service._claim(sessions, draft["id"])
    await _age(sessions, draft["id"], settings.content_generation_lease_seconds + 5)
    assert draft["id"] in await service.stale_pending(
        sessions, settings.content_sweep_after_seconds
    )
    second = await service._claim(sessions, draft["id"])
    assert first is not None and second is not None and second.attempts == 2
    fast = chat(DescriptionOut(description="Chicken in a fiery karahi gravy."))
    # The first worker wakes up and saves: its lease is gone, nothing changes.
    await service._save(
        sessions, llm(chat(), fast), first, DraftStatus.READY, {"x": 1}, None, _Usage(), 0.0
    )
    assert await _status(sessions, draft["id"]) == "generating"
    await service._save(
        sessions, llm(chat(), fast), second, DraftStatus.READY, {"y": 2}, None, _Usage(), 0.0
    )
    async with sessions() as s:
        row = await s.get(ContentDraft, draft["id"])
    assert row.status == "ready" and row.output == {"y": 2}


async def test_a_draft_that_keeps_killing_its_worker_fails_after_the_attempt_limit(
    world, sessions
) -> None:
    draft = await _requested()
    for _ in range(settings.content_max_attempts):
        assert await service._claim(sessions, draft["id"]) is not None
        await _age(sessions, draft["id"], settings.content_generation_lease_seconds + 5)
    assert await service._claim(sessions, draft["id"]) is None
    async with sessions() as s:
        row = await s.get(ContentDraft, draft["id"])
    assert (row.status, row.error, row.attempts) == ("failed", "too_many_attempts", 3)


class _Usage:
    calls = 0
    models: list[str] = []
    input_tokens = output_tokens = 0
    cost_usd = 0.0
    steps: list[Any] = []
