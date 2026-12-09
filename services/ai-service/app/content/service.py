"""Content drafts end to end (docs/week5-plan.md step 5).

API side: `create` stores a pending draft and queues it; `accept` applies it
— through restaurant-service with the owner's own token (B5-D26 again: the
catalog's own rules and ownership decide) — and `reject` closes it.

Accepting is claim → apply → record: the draft moves ready → applying
before anything is written to the catalog, so a reject (or a second accept)
racing it gets 409 instead of leaving a live promotion on a rejected draft.
A failed apply puts it back to ready; applying a promotion that a timed-out
earlier attempt already created counts as applied.

Worker side (`generate`, ai-worker): claims a pending draft (→ generating,
a lease), reads the
restaurant's facts from the index, asks the model, checks the answer in
code (one retry with the problems), and stores the result as `ready`, or
`failed` with the reason. Transient LLM errors (rate limit, outage,
timeout) leave it pending for the next attempt, up to
`content_max_attempts`. Every generation is an `ai_interactions` row (kind
`content`)."""

import asyncio
import logging
import time
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import httpx
from sfo_common.errors import ConflictError, ForbiddenError, NotFoundError, ValidationAppError
from sqlalchemy import or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app import events, metrics, spans
from app.config import settings
from app.content import data
from app.content.kinds import KINDS, FeedbackBatchOut, batch_messages, batches, promotion_window
from app.llm import LLM, LLMError, LLMNotConfigured, map_errors, usage_scope
from app.models import ContentDraft, DraftStatus, Interaction, InteractionKind, InteractionStatus
from app.prompts import ACTIVE
from app.restaurant_client import api_client as restaurants

logger = logging.getLogger(__name__)

# Worth another attempt later (app/llm.py's error classes).
TRANSIENT = {"llm_rate_limited", "llm_unavailable"}


def _now() -> datetime:
    return datetime.now(UTC)


# The API shows the internal in-between states as what they are to the
# owner: still being written (pending), or still waiting on their decision.
_SHOWN = {DraftStatus.GENERATING: DraftStatus.PENDING, DraftStatus.APPLYING: DraftStatus.READY}


def view(d: ContentDraft) -> dict[str, Any]:
    return {
        "id": d.id,
        "restaurant_id": d.restaurant_id,
        "kind": d.kind,
        "params": d.params,
        "status": str(_SHOWN.get(DraftStatus(d.status), d.status)),
        "output": d.output,
        "error": d.error,
        "applied": d.applied,
        "created_at": d.created_at,
        "updated_at": d.updated_at,
    }


# --- Who may ---


async def owner_of(restaurant_id: str) -> str:
    """restaurant-service's internal owner lookup (Redis-cached there)."""
    try:
        resp = await restaurants.get(f"/internal/restaurants/{restaurant_id}/owner")
    except httpx.HTTPError as exc:
        raise ConflictError("Restaurants are unavailable right now; try again") from exc
    if resp.status_code == 404:
        raise NotFoundError("Restaurant not found")
    resp.raise_for_status()
    return str(resp.json()["admin_user_id"])


async def ensure_owner(restaurant_id: str, user_id: str) -> None:
    if await owner_of(restaurant_id) != user_id:
        raise ForbiddenError("Not your restaurant")


# --- API side ---


async def create(
    sessions: async_sessionmaker[AsyncSession],
    *,
    restaurant_id: str,
    user_id: str,
    kind: str,
    params: dict[str, Any],
    enqueue: Any,
) -> ContentDraft:
    async with sessions() as session:
        draft = ContentDraft(
            restaurant_id=restaurant_id,
            requested_by=user_id,
            kind=kind,
            params=params,
            status=DraftStatus.PENDING,
            created_at=_now(),
            updated_at=_now(),
        )
        session.add(draft)
        await session.commit()
    metrics.CONTENT_DRAFTS.labels(kind, "requested").inc()
    # After the commit: the sweep re-queues it if this publish is lost.
    try:
        await asyncio.to_thread(enqueue, draft.id)
    except Exception:
        logger.warning("couldn't queue draft %s; the sweep will", draft.id, exc_info=True)
    return draft


async def get_owned(
    sessions: async_sessionmaker[AsyncSession], draft_id: str, user_id: str
) -> ContentDraft:
    async with sessions() as session:
        draft = await session.get(ContentDraft, draft_id)
    if draft is None or draft.requested_by != user_id:
        raise NotFoundError("Draft not found")
    return draft


async def list_owned(
    sessions: async_sessionmaker[AsyncSession], restaurant_id: str, limit: int = 50
) -> list[ContentDraft]:
    async with sessions() as session:
        rows = await session.scalars(
            select(ContentDraft)
            .where(ContentDraft.restaurant_id == restaurant_id)
            .order_by(ContentDraft.created_at.desc())
            .limit(limit)
        )
        return list(rows.all())


async def _move(
    sessions: async_sessionmaker[AsyncSession],
    draft_id: str,
    to: DraftStatus,
    *,
    stale_applying_ok: bool = False,
) -> bool:
    """ready → `to`, only if it's still ready (one winner when two requests
    race). `stale_applying_ok`: also take over an accept that died mid-apply."""
    waiting = ContentDraft.status == DraftStatus.READY
    if stale_applying_ok:
        cutoff = datetime.fromtimestamp(
            _now().timestamp() - settings.content_apply_lease_seconds, UTC
        )
        waiting = or_(
            waiting,
            (ContentDraft.status == DraftStatus.APPLYING) & (ContentDraft.updated_at < cutoff),
        )
    async with sessions() as session:
        result = await session.execute(
            update(ContentDraft)
            .where(ContentDraft.id == draft_id, waiting)
            .values(status=to, updated_at=_now())
            .returning(ContentDraft.id)
        )
        await session.commit()
    return result.first() is not None


async def _decide(
    sessions: async_sessionmaker[AsyncSession],
    draft_id: str,
    status: DraftStatus,
    applied: dict[str, Any] | None = None,
    *,
    from_status: DraftStatus = DraftStatus.READY,
) -> ContentDraft:
    """ready → rejected, or applying → accepted; once: a second click (or
    two at once) gets 409."""
    async with sessions() as session:
        result = await session.execute(
            update(ContentDraft)
            .where(ContentDraft.id == draft_id, ContentDraft.status == from_status)
            .values(status=status, applied=applied, updated_at=_now())
            .returning(ContentDraft.id)
        )
        if result.first() is None:
            raise ConflictError("This draft isn't waiting for a decision")
        draft = await session.get(ContentDraft, draft_id)
        assert draft is not None
        session.add(
            events.content_decided(
                draft_id=draft.id,
                restaurant_id=draft.restaurant_id,
                owner_id=draft.requested_by,
                kind=draft.kind,
                decision=str(status),
            )
        )
        await session.commit()
    assert draft is not None
    metrics.CONTENT_DRAFTS.labels(draft.kind, str(status)).inc()
    return draft


async def reject(sessions: async_sessionmaker[AsyncSession], draft: ContentDraft) -> ContentDraft:
    return await _decide(sessions, draft.id, DraftStatus.REJECTED)


async def accept(
    sessions: async_sessionmaker[AsyncSession], draft: ContentDraft, token: str
) -> ContentDraft:
    """Applies what applies (description, promotion) through
    restaurant-service as the owner; the rest are accepted to be used as the
    owner likes (copied into a message, a banner…)."""
    if draft.output is None or not await _move(
        sessions, draft.id, DraftStatus.APPLYING, stale_applying_ok=True
    ):
        raise ConflictError("This draft isn't waiting for a decision")
    # Ours now: a reject or another accept racing this one gets 409.
    try:
        applied = await _apply_draft(draft, token)
    except Exception:
        await _release(sessions, draft.id)
        raise
    return await _decide(
        sessions, draft.id, DraftStatus.ACCEPTED, applied, from_status=DraftStatus.APPLYING
    )


async def _release(sessions: async_sessionmaker[AsyncSession], draft_id: str) -> None:
    """The apply failed: the draft waits for the owner's decision again."""
    async with sessions() as session:
        await session.execute(
            update(ContentDraft)
            .where(ContentDraft.id == draft_id, ContentDraft.status == DraftStatus.APPLYING)
            .values(status=DraftStatus.READY, updated_at=_now())
        )
        await session.commit()


async def _apply_draft(draft: ContentDraft, token: str) -> dict[str, Any] | None:
    out, rid = draft.output or {}, draft.restaurant_id
    if draft.kind == "menu_description":
        path = f"/v1/restaurants/{rid}/menu/items/{out['menu_item_id']}"
        await _apply("PATCH", path, {"description": out["description"]}, token)
        return {"menu_item_id": out["menu_item_id"]}
    if draft.kind == "promotion":
        body = promotion_body(out)
        path = f"/v1/restaurants/{rid}/promotions"
        try:
            created = await _apply("POST", path, body, token)
        except CodeInUse:
            # An earlier accept may have created it and then timed out.
            created = await _same_promotion(path, body, token)
        return {
            "promotion_id": created.get("id"),
            "valid_from": body["valid_from"],
            "valid_until": body["valid_until"],
        }
    return None


def promotion_body(out: dict[str, Any], now: datetime | None = None) -> dict[str, Any]:
    """What restaurant-service is sent. The window is fixed now, at accept,
    from the draft's relative days; drafts from before those were stored
    keep their dates, and are refused once those have passed."""
    if "starts_in_days" in out and "lasts_days" in out:
        valid_from, valid_until = promotion_window(out["starts_in_days"], out["lasts_days"], now)
    else:
        valid_from, valid_until = out["valid_from"], out["valid_until"]
        if datetime.fromisoformat(valid_until) <= (now or _now()):
            raise ValidationAppError("This promotion's dates have passed; generate a new one")
    return {
        "code": out["code"],
        "discount_type": out["discount_type"],
        "discount_value": str(out["discount_value"]),
        "valid_from": valid_from,
        "valid_until": valid_until,
        "max_uses": out["max_uses"],
    }


class CodeInUse(ValidationAppError):
    pass


async def _same_promotion(path: str, body: dict[str, Any], token: str) -> dict[str, Any]:
    """The restaurant's promotion with this code, if it's this offer (same
    discount and uses); otherwise the code is someone else's and we say so."""
    try:
        resp = await restaurants.get(path, headers={"Authorization": f"Bearer {token}"})
        resp.raise_for_status()
    except httpx.HTTPError as exc:
        raise ConflictError("Restaurants are unavailable right now; try again") from exc
    for promo in resp.json():
        if (
            promo.get("code") == body["code"]
            and promo.get("discount_type") == body["discount_type"]
            and Decimal(str(promo.get("discount_value"))) == Decimal(body["discount_value"])
            and promo.get("max_uses") == body["max_uses"]
        ):
            return dict(promo)
    raise ValidationAppError(
        f"The restaurant service refused it: the code {body['code']} is already in use"
    )


async def _apply(method: str, path: str, body: dict[str, Any], token: str) -> dict[str, Any]:
    try:
        resp = await restaurants.request(
            method, path, json=body, headers={"Authorization": f"Bearer {token}"}
        )
    except httpx.HTTPError as exc:
        raise ConflictError("Restaurants are unavailable right now; try again") from exc
    if resp.status_code == 409 and "already exists" in resp.text:
        raise CodeInUse("The restaurant service refused it: the code is already in use")
    if resp.status_code in (400, 409, 422):
        # restaurant-service's own rules said no (a promo code already in use…).
        detail = resp.json().get("error", {}).get("message", resp.text[:200])
        raise ValidationAppError(f"The restaurant service refused it: {detail}")
    if resp.status_code == 403:
        raise ForbiddenError("Not your restaurant")
    resp.raise_for_status()
    return dict(resp.json()) if resp.content else {}


# --- Worker side ---


def _claimable() -> Any:
    """Pending, or generating by a worker whose lease ran out (presumed dead)."""
    lease_start = datetime.fromtimestamp(
        _now().timestamp() - settings.content_generation_lease_seconds, UTC
    )
    return or_(
        ContentDraft.status == DraftStatus.PENDING,
        (ContentDraft.status == DraftStatus.GENERATING) & (ContentDraft.updated_at < lease_start),
    )


async def _claim(sessions: async_sessionmaker[AsyncSession], draft_id: str) -> ContentDraft | None:
    """Pending → generating, one more attempt counted before the model is
    called; the status is the lease, so a duplicate task (sweep, redelivery)
    for a draft being generated does nothing. Out of attempts (a worker
    that keeps dying on it) → failed."""
    async with sessions() as session:
        draft = (
            await session.scalars(
                select(ContentDraft)
                .where(ContentDraft.id == draft_id, _claimable())
                .with_for_update(skip_locked=True)
            )
        ).first()
        if draft is None:
            return None
        if draft.attempts >= settings.content_max_attempts:
            draft.status = DraftStatus.FAILED
            draft.error = draft.error or "too_many_attempts"
            draft.updated_at = _now()
            await session.commit()
            metrics.CONTENT_DRAFTS.labels(draft.kind, str(DraftStatus.FAILED)).inc()
            logger.warning("content draft %s: out of attempts", draft_id)
            return None
        draft.attempts += 1
        draft.status = DraftStatus.GENERATING
        draft.updated_at = _now()
        await session.commit()
        return draft


async def _ask(llm: LLM, kind: str, facts: data.Facts, params: dict[str, Any]) -> dict[str, Any]:
    spec = KINDS[kind]
    if kind == "feedback_summary":
        if not facts.reviews:
            return {
                "reviews_read": 0,
                "average_rating": None,
                "summary": "No reviews yet.",
                "strengths": [],
                "complaints": [],
                "actions": [],
            }
        notes = []
        with map_errors():
            for batch in batches(facts):
                notes.append(
                    await llm.structured("fast", FeedbackBatchOut).ainvoke(
                        batch_messages(batch, facts)
                    )
                )
        params = {**params, "_batches": notes}
    feedback: list[str] = []
    for _ in range(2):
        with map_errors():
            answer = await llm.structured(spec.role, spec.schema).ainvoke(
                spec.messages(facts, params, feedback)
            )
        output, feedback = spec.check(answer, facts, params)
        if output is not None:
            return output
        logger.info("content draft (%s) rejected by its check: %s", kind, "; ".join(feedback))
        metrics.CONTENT_CHECK_REJECTIONS.labels(kind).inc()
    raise ValueError("the answer didn't pass the checks twice: " + "; ".join(feedback))


async def generate(sessions: async_sessionmaker[AsyncSession], llm: LLM, draft_id: str) -> str:
    """One attempt at a draft. Returns its status afterwards (or "skipped")."""
    draft = await _claim(sessions, draft_id)
    if draft is None:
        return "skipped"
    spec = KINDS[draft.kind]
    started = time.perf_counter()
    status, output, error = DraftStatus.FAILED, None, None
    with (
        spans.tracer.start_as_current_span(
            "content.generate", attributes={"ai.kind": draft.kind, "ai.attempt": draft.attempts}
        ) as span,
        usage_scope() as usage,
    ):
        try:
            if not llm.configured:
                raise LLMNotConfigured("No LLM is configured")
            facts = await data.facts(
                draft.restaurant_id,
                with_reviews=spec.needs_reviews or draft.kind == "feedback_summary",
                with_orders=spec.needs_orders,
            )
            output = await _ask(llm, draft.kind, facts, dict(draft.params))
            status = DraftStatus.READY
        except LLMError as exc:
            error = exc.code
            if exc.code in TRANSIENT and draft.attempts < settings.content_max_attempts:
                status = DraftStatus.PENDING  # the sweep or a retry tries again
        except (LookupError, ValueError) as exc:
            error = str(exc)[:300]
        except Exception:
            logger.exception("content draft %s failed", draft_id)
            error = "internal"
        span.set_attribute("ai.status", str(status))
        if status != DraftStatus.READY:
            # A code, not the message (which can quote the model's text).
            safe = error == "internal" or (error or "").startswith("llm_")
            spans.fail(span, error if safe and error else "not_usable")
    await _save(sessions, llm, draft, status, output, error, usage, started)
    metrics.CONTENT_DRAFTS.labels(draft.kind, str(status)).inc()
    logger.info("content draft %s (%s): %s %s", draft_id, draft.kind, status, error or "")
    return str(status)


async def _save(
    sessions: async_sessionmaker[AsyncSession],
    llm: LLM,
    draft: ContentDraft,
    status: DraftStatus,
    output: dict[str, Any] | None,
    error: str | None,
    usage: Any,
    started: float,
) -> str | None:
    spec = KINDS[draft.kind]
    names = ["content_rules", spec.prompt]
    if draft.kind == "feedback_summary":
        names.insert(1, "content_feedback_batch")
    async with sessions() as session:
        # Every attempt is an interaction: ready, failed, or retried later.
        row = Interaction(
            user_id=draft.requested_by,
            kind=InteractionKind.CONTENT,
            intent=draft.kind,
            status=InteractionStatus.ANSWERED
            if status == DraftStatus.READY
            else InteractionStatus.ERROR,
            prompt_version=",".join(f"{n}@v{ACTIVE[n]}" for n in names),
            provider=llm.provider if usage.calls else "",
            model=",".join(usage.models),
            input_tokens=usage.input_tokens,
            output_tokens=usage.output_tokens,
            cost_usd=Decimal(str(round(usage.cost_usd, 6))),
            latency_ms=int((time.perf_counter() - started) * 1000),
            error_code=error[:60] if error else None,
            steps=usage.steps or None,
        )
        session.add(row)
        await session.flush()
        session.add(events.interaction_recorded(row, restaurant_id=draft.restaurant_id))
        interaction_id = row.id
        # Only this attempt's own lease: if it ran past the lease and another
        # worker took the draft over, that attempt's result stands.
        await session.execute(
            update(ContentDraft)
            .where(
                ContentDraft.id == draft.id,
                ContentDraft.status == DraftStatus.GENERATING,
                ContentDraft.attempts == draft.attempts,
            )
            .values(
                status=status,
                output=output,
                error=error,
                updated_at=_now(),
                interaction_id=interaction_id,
            )
        )
        await session.commit()
    return interaction_id


async def stale_pending(sessions: async_sessionmaker[AsyncSession], older_than_s: int) -> list[str]:
    cutoff = _now().timestamp() - older_than_s
    async with sessions() as session:
        stale = (ContentDraft.status == DraftStatus.PENDING) & (
            ContentDraft.updated_at < datetime.fromtimestamp(cutoff, UTC)
        )
        rows = await session.scalars(
            select(ContentDraft.id)
            .where(or_(stale, _claimable() & (ContentDraft.status == DraftStatus.GENERATING)))
            .limit(100)
        )
        return list(rows.all())
