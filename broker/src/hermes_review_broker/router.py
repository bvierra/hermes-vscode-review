"""Where a delivery goes once the user has submitted it (§7.3).

A delivery either waits for a Hermes process to pick it up, or it is pushed on
to a kanban card through the CLI. The rule behind the table: the review text
always reaches the card itself — as a send-back reason, a completion summary or
a follow-up card body — because a retried worker reads its card, not the
comments added to it since.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal, Protocol

from .store import Delivery, Store

__all__ = [
    "KanbanError",
    "KanbanRunner",
    "RouteResult",
    "Router",
]

_log = logging.getLogger(__name__)

DeliveryState = Literal["queued", "delivered", "undelivered"]

#: Card states whose next worker will pick the delivery up from the queue.
_QUEUEING_STATUSES = frozenset(
    {"triage", "todo", "scheduled", "ready", "blocked", "running"}
)
#: Card states where the work is over and feedback needs a new card.
_FINISHED_STATUSES = frozenset({"done", "archived"})

_NEXT_RUN = "queued for the card's next run"
_NOT_RUNNING = "session not running"
_IN_PROGRESS = "routing in progress"


class KanbanError(Exception):
    """A kanban CLI call failed. The delivery is marked undelivered."""


class KanbanRunner(Protocol):
    """The slice of the kanban CLI the router drives."""

    def show(self, task_id: str) -> dict[str, Any]:
        """The ``task`` object of ``kanban show --json``."""

    def send_back(self, task_id: str, reason: str) -> None:
        """Return a card in review to its implementer, with the review text."""

    def complete(self, task_id: str, summary: str) -> None: ...

    def create_followup(self, parent: dict[str, Any], body: str) -> str:
        """Create a child card and return its id."""

    def comment(self, task_id: str, text: str) -> None: ...


@dataclass(frozen=True, slots=True)
class RouteResult:
    """What happened to a delivery, in the words the user sees in VS Code."""

    state: DeliveryState
    how: str | None = None
    reason: str | None = None


def _broke(exc: BaseException) -> str:
    """How a failure that is not the board's own reads to the user.

    Routing reads the store as much as it runs the CLI, so a failure here is
    as likely to be the broker's: calling every one of them a kanban error
    would send the user to look at a board that is working.
    """
    return f"route failed: {type(exc).__name__}: {exc}"


#: Another caller holds the right to act and has not recorded an outcome yet.
#: Not an ordinary queue: the delivery is mid-flight and its real outcome is
#: on the delivery once that caller finishes.
_ROUTING = RouteResult("queued", "routing", _IN_PROGRESS)


class Router:
    """Decides, per delivery, who gets it."""

    def __init__(
        self,
        store: Store,
        kanban: KanbanRunner,
        now: Callable[[], float] = time.time,
    ) -> None:
        self._store = store
        self._kanban = kanban
        self._now = now

    # -- entry point -------------------------------------------------------

    def route(self, delivery: Delivery) -> RouteResult:
        """Route one delivery and record the outcome on it and its comments.

        Routing the same delivery twice — a retried HTTP request, a duplicate
        listener, two threads of one server — must not run its kanban side
        effect twice: two follow-up cards for one review, or two send-backs.
        The right to act is claimed in the store before anything runs, so a
        caller that arrives while another is mid-call loses the claim and
        returns the outcome that caller recorded — or, while that outcome is
        still being decided, ``RouteResult("queued", "routing", "routing in
        progress")``. That one is not an ordinary queue and must not be read
        as one: a follow-up card may be in the making. A caller who needs the
        real outcome re-reads the delivery.

        Because the claim is taken first, anything that goes wrong after it
        has to end somewhere an operator can act on: every failure of the
        kanban call, not only the CLI's own error, is recorded as
        ``undelivered`` naming what broke — the board when the CLI said so,
        the route itself otherwise — which leaves the delivery
        retriable through ``Store.requeue_delivery``. Reading the session and
        writing the outcome are inside that guard too, so a store that fails
        mid-recovery ends the same way: what the caller is told is also what
        the delivery is left saying, so the two cannot disagree. An interrupt
        or an exit is not a delivery failure and is left to propagate.
        """
        recorded = self._recorded(delivery)
        if recorded is not None:
            return recorded
        token = self._store.begin_route(delivery.id, self._now())
        if token is None:
            return self._recorded(delivery) or _ROUTING
        try:
            session = self._store.get_session(delivery.session_id)
            if session is None:
                result = RouteResult("undelivered", None, "unknown session")
            else:
                result = self._decide(delivery, session)
        except KanbanError as exc:
            result = RouteResult("undelivered", None, f"kanban failed: {exc}")
        except Exception as exc:  # noqa: BLE001 - recorded, see the docstring
            result = RouteResult("undelivered", None, _broke(exc))
        try:
            return self._apply(delivery, result, token)
        except Exception as exc:  # noqa: BLE001 - see the docstring
            _log.exception("recording the outcome of delivery %s failed", delivery.id)
            return self._failed(delivery, _broke(exc), token)

    # -- the table ---------------------------------------------------------

    def _decide(self, delivery: Delivery, session: dict[str, Any]) -> RouteResult:
        live = self._store._liveness(session, self._now()) == "live"
        task_id = session.get("task_id")
        if session.get("kind") != "kanban" or not task_id:
            if live:
                return self._to_process(session)
            return RouteResult("queued", None, _NOT_RUNNING)

        task = self._kanban.show(task_id)
        status = (task.get("status") or "").strip()

        if status == "running" and live:
            return self._to_process(session)
        if status == "review":
            return self._review_card(delivery, session, task_id)
        if status in _FINISHED_STATUSES:
            new_id = self._kanban.create_followup(task, delivery.content)
            return RouteResult(
                "delivered", f"kanban:followup:{new_id}", f"follow-up card {new_id}"
            )
        if status in _QUEUEING_STATUSES and status != "running":
            self._kanban.comment(task_id, delivery.content)
            return RouteResult("queued", "kanban:comment", _NEXT_RUN)
        # A running card whose worker has gone quiet, or a status this build
        # does not know: leave it queued for whoever picks the card up next.
        return RouteResult("queued", None, _NEXT_RUN)

    def _review_card(
        self, delivery: Delivery, session: dict[str, Any], task_id: str
    ) -> RouteResult:
        """A card waiting on review. Open threads outrank a *looks good*."""
        if self._verdict(delivery) == "looks_good" and not self._open_threads(session):
            self._kanban.complete(task_id, delivery.content)
            return RouteResult("delivered", "kanban:complete", "card completed")
        self._kanban.send_back(task_id, delivery.content)
        # Still queued: the card's next worker session gets the same text on
        # its first tool result, so the steer survives the hand-off.
        return RouteResult("queued", "kanban:send-back", _NEXT_RUN)

    def _to_process(self, session: dict[str, Any]) -> RouteResult:
        return RouteResult("queued", f"process:{session.get('process_id')}", None)

    # -- helpers -----------------------------------------------------------

    def _verdict(self, delivery: Delivery) -> str:
        """A send-now comment has no review; treat it as changes requested."""
        if not delivery.review_id:
            return "changes_requested"
        review = self._store.get_review(delivery.review_id)
        return review.verdict if review else "changes_requested"

    def _open_threads(self, session: dict[str, Any]) -> bool:
        return bool(
            self._store.threads_for_session(session["session_id"], status="open")
        )

    def _recorded(self, delivery: Delivery) -> RouteResult | None:
        """The outcome of an earlier route of this delivery, if there was one.

        A terminal state is its own record. A delivery that stayed queued
        after a kanban call carries the mark that call left.
        """
        current = self._store.get_delivery(delivery.id)
        if current is None:
            return None
        if current.state != "queued":
            return RouteResult(current.state, current.how, current.reason)  # type: ignore[arg-type]
        if current.routed_at is not None:
            if current.route_how is None:
                return _ROUTING
            return RouteResult("queued", current.route_how, _NEXT_RUN)
        return None

    def _apply(
        self, delivery: Delivery, result: RouteResult, token: str
    ) -> RouteResult:
        """Persist the outcome: every comment the delivery carries shows the user
        the same state and reason, then terminal states ack the delivery, a
        queued one whose kanban call has run keeps the claim and names it, and
        a queued one that ran nothing gives the claim back.

        The delivery's own row is written last, and in one call, on purpose:
        until it is written the row still reads as a claim nobody finished,
        which ``Store.requeue_delivery`` accepts. A store error anywhere in
        here therefore leaves the delivery retriable rather than stranded
        holding the right to act — whether or not the caller's own recovery
        then manages to write the failure down.

        Every one of those writes carries this route's claim token, so a
        route whose claim was released as abandoned and taken by another
        reports onto nothing: it cannot name its call against the new claim,
        and — the sharper one — it cannot hand that claim away by releasing
        it.
        """
        for comment_id in self._comment_ids(delivery):
            self._store.set_comment_state(comment_id, result.state, result.reason)
        if result.state != "queued":
            self._store.ack_delivery(
                delivery.id,
                ok=result.state == "delivered",
                reason=result.reason,
                how=result.how,
                route_token=token,
            )
        elif (result.how or "").startswith("kanban:"):
            self._store.record_route_how(delivery.id, result.how or "", token)
        else:
            self._store.clear_route(delivery.id, token)
        return result

    def _failed(self, delivery: Delivery, reason: str, token: str) -> RouteResult:
        """Report that the outcome could not be recorded, and record that.

        What this caller is told and what the delivery says have to be the
        same thing: ``_dispatch`` re-reads the row and publishes it, so an
        ``undelivered`` answer over a row still reading as a route in flight
        would show the user two different fates for one review. Writing the
        failure as the outcome settles it, and costs nothing the half above
        relies on — an ``undelivered`` delivery is retriable too, and it is
        retriable at once rather than after the claim's age floor.

        It is fenced on this route's claim all the same: if the claim has
        already been released as abandoned and taken by another route, that
        route owns the outcome, and what the row says is the answer here too.
        """
        failure = RouteResult("undelivered", None, reason)
        try:
            settled = self._store.ack_delivery(
                delivery.id, ok=False, reason=reason, route_token=token
            )
            if settled is not None:
                return failure
            return self._recorded(delivery) or failure
        except Exception:  # noqa: BLE001 - nothing left to record it with
            _log.exception("recording the failure of delivery %s failed", delivery.id)
            return failure

    def _comment_ids(self, delivery: Delivery) -> list[str]:
        if delivery.comment_id:
            return [delivery.comment_id]
        if not delivery.review_id:
            return []
        review = self._store.get_review(delivery.review_id)
        return list(review.comment_ids) if review else []
