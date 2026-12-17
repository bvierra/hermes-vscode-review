"""Getting the user's review comments into the session that wrote the code.

A background thread long-polls the broker for this process's deliveries. How
one is handed over depends on what the session is doing when it arrives:

* mid-turn, it is boxed and appended to the session's next tool result, which
  steers the turn already running. This is the only route that works in a
  kanban worker, where there is no gateway to inject into;
* idle and injectable, it is injected and starts a turn of its own;
* keyless and idle - a worker between turns - it stays boxed for the next tool
  result rather than being dropped.

Nothing here raises into a Hermes turn: a broker that is down costs a backoff
and a log line.

Stdlib only.
"""

from __future__ import annotations

import logging
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any, Callable

from .client import BrokerError, BrokerUnavailable

log = logging.getLogger(__name__)

DEFAULT_WAIT = 25.0
MAX_BACKOFF = 60.0
# What became of each delivery is remembered so that a redelivery after a lost
# ack is answered rather than re-injected; the broker never has many in flight,
# so this bound is for a process that lives for weeks.
MAX_SEEN = 1000
SEPARATOR = "\n\n"
# A tool result can end in anything, bracketed lines included, so the review
# that rides it says where the tool stopped talking. The review text keeps its
# own header; this only marks the seam.
MID_TURN_MARKER = "\n\n---\n[VS Code review delivered mid-turn]\n"
# Each carried review names itself, so that the request going to the model can
# be searched for it. Appending text to a tool result is not delivery: the turn
# may end, be cancelled or be rebuilt before that result is ever sent. Only
# seeing this line on its way out proves the model got the review.
MARKER_PREFIX = "[vscode-review delivery "
# How deep into a provider payload the marker is looked for. A message's
# content is a string, a list of blocks or a dict depending on the API; six
# levels covers every shape without walking an arbitrary object graph.
MAX_REQUEST_DEPTH = 6
# How long a delivery may wait for a tool result or a turn end before this
# process stops claiming it will ever carry it. Long enough for a slow turn,
# short enough that a session that died mid-turn is not holding a review that
# the broker cannot give to anybody else.
BOX_TTL = 300.0
INJECT_REFUSED = "inject refused"
BOX_EXPIRED = (
    "not delivered: the session did not reach a tool call or turn end within 5 minutes"
)
HOW_STEER = "steer"
HOW_NEXT_TURN = "next-turn"


class PendingBox:
    """Deliveries waiting for something to carry them, by session.

    Each one carries the time it was boxed, so a box that nothing ever drains
    can be found and re-decided instead of holding a delivery unacked for ever.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._boxes: dict[str, list[tuple[str, str, float]]] = {}

    def put(
        self, session_id: str, delivery_id: str, text: str, at: float | None = None
    ) -> None:
        boxed_at = time.time() if at is None else float(at)
        with self._lock:
            self._boxes.setdefault(session_id, []).append((delivery_id, text, boxed_at))

    def take(self, session_id: str) -> list[tuple[str, str, float]]:
        """Everything boxed for the session, removed."""
        with self._lock:
            return self._boxes.pop(session_id, [])

    def put_back(self, session_id: str, items: list[tuple[str, str, float]]) -> None:
        """Return untaken deliveries, ahead of anything that arrived meanwhile.

        They keep the time they were first boxed, so going back in the box is
        not a way to live for ever.
        """
        if not items:
            return
        with self._lock:
            self._boxes[session_id] = list(items) + self._boxes.get(session_id, [])

    def older_than(self, cutoff: float) -> list[tuple[str, str, str]]:
        """Remove and return everything boxed before ``cutoff``, by session."""
        stale: list[tuple[str, str, str]] = []
        with self._lock:
            for session_id, items in list(self._boxes.items()):
                keep = [item for item in items if item[2] > cutoff]
                if len(keep) == len(items):
                    continue
                stale.extend(
                    (session_id, delivery_id, text)
                    for delivery_id, text, boxed_at in items
                    if boxed_at <= cutoff
                )
                if keep:
                    self._boxes[session_id] = keep
                else:
                    del self._boxes[session_id]
        return stale


@dataclass
class Outcome:
    """What this process decided a delivery's fate was, and who knows it."""

    ok: bool
    reason: str | None
    how: str | None
    acked: bool = False
    # One ack at a time per delivery: the carrier that settles it and the loop
    # flushing what an outage left owing can otherwise both send it.
    sending: threading.Lock = field(default_factory=threading.Lock, repr=False, compare=False)


class AckLedger:
    """Every delivery this process has seen, and what it owes the broker.

    The broker only moves a delivery off `queued` when an ack arrives, and it
    hands an unacked delivery out again. So an ack that could not be sent is
    kept here and retried, and a redelivery of a decided id answers with the
    decision instead of delivering the review a second time.
    """

    def __init__(self, client: Any, max_seen: int = MAX_SEEN) -> None:
        self._client = client
        self._max_seen = max_seen
        self._lock = threading.Lock()
        self.seen: "OrderedDict[str, Outcome | None]" = OrderedDict()

    def sight(self, delivery_id: str) -> tuple[bool, Outcome | None]:
        """Record a sighting. Returns (first time?, what was decided before)."""
        with self._lock:
            if delivery_id in self.seen:
                return False, self.seen[delivery_id]
            self.seen[delivery_id] = None
            self._evict()
            return True, None

    def settle(self, delivery_id: str, ok: bool, reason: str | None, how: str | None) -> None:
        """Decide a delivery's fate and tell the broker, now or later."""
        self._send(delivery_id, self.owe(delivery_id, ok, reason, how))

    def owe(
        self, delivery_id: str, ok: bool, reason: str | None, how: str | None
    ) -> Outcome:
        """Decide a delivery's fate without waiting for the broker to hear it.

        For the callers that must not make an HTTP request where they stand -
        a hook on the tool-result path. The ack is owed from this moment on,
        and the delivery loop sends it on its next successful poll.
        """
        outcome = Outcome(ok=ok, reason=reason, how=how)
        with self._lock:
            self.seen[delivery_id] = outcome
            self._evict()
        return outcome

    def retry(self, delivery_id: str) -> None:
        """Send a decided delivery's ack again, if the broker never heard it."""
        with self._lock:
            outcome = self.seen.get(delivery_id)
        if outcome is not None and not outcome.acked:
            self._send(delivery_id, outcome)

    def retry_pending(self) -> None:
        """Flush every ack a broker outage left owing."""
        with self._lock:
            owing = [
                (delivery_id, outcome)
                for delivery_id, outcome in self.seen.items()
                if outcome is not None and not outcome.acked
            ]
        for delivery_id, outcome in owing:
            self._send(delivery_id, outcome)

    def _send(self, delivery_id: str, outcome: Outcome) -> None:
        with outcome.sending:
            if outcome.acked:
                return
            self._ack(delivery_id, outcome)

    def _ack(self, delivery_id: str, outcome: Outcome) -> None:
        try:
            answer = self._client.ack(delivery_id, outcome.ok, outcome.reason, outcome.how)
        except BrokerUnavailable as exc:
            # Owed, not lost: the next successful poll tries again.
            log.warning("review delivery %s could not be acked: %s", delivery_id, exc)
            return
        except BrokerError as exc:
            # The broker heard and refused. A 4xx will not read differently on
            # the hundredth attempt, so the delivery is settled either way.
            log.warning("review delivery %s was refused by the broker: %s", delivery_id, exc)
            outcome.acked = True
            return
        outcome.acked = True
        # `applied: false` is the broker saying the ack was fenced out or the
        # delivery was already settled; there is nothing to retry either way.
        if isinstance(answer, dict) and not answer.get("applied", True):
            log.debug("ack for %s was not applied (state=%s)", delivery_id, answer.get("state"))

    def _evict(self) -> None:
        """Drop the oldest settled deliveries. Called with the lock held.

        Only an acked outcome may go: an id that is still boxed, or still owed
        an ack, is the only thing standing between a redelivery and a second
        injection of the same review.
        """
        if len(self.seen) <= self._max_seen:
            return
        for delivery_id in list(self.seen):
            if len(self.seen) <= self._max_seen:
                return
            outcome = self.seen[delivery_id]
            if outcome is not None and outcome.acked:
                del self.seen[delivery_id]


class DeliveryLoop:
    """Long-polls the broker on a daemon thread and routes what it gets."""

    def __init__(
        self,
        client: Any,
        process_id: str | None,
        sessions: Callable[[], dict[str, Any]],
        box: PendingBox,
        inject_idle: Callable[[Any, str], bool],
        clock: Any = time,
        wait: float = DEFAULT_WAIT,
        on_cycle: Callable[[], None] | None = None,
    ) -> None:
        self._client = client
        # Anything else this process owes the broker on a schedule. This
        # thread is the one already parked on it, so work that would
        # otherwise block a turn's hook rides the poll cycle instead.
        self._on_cycle = on_cycle
        # The broker fences an ack against the process that claimed the
        # delivery, so polling as one identity and acking as another makes
        # every ack a no-op that only a debug line would mention.
        acks_as = getattr(client, "process_id", None)
        if process_id is None:
            process_id = acks_as
        elif acks_as is not None and acks_as != process_id:
            raise ValueError(
                f"the delivery loop polls as {process_id!r} but its client acks"
                f" as {acks_as!r}"
            )
        self.process_id = str(process_id or "")
        self._sessions = sessions
        self._box = box
        self._inject_idle = inject_idle
        self._clock = clock
        self._wait = wait
        self._stopping = threading.Event()
        self._thread: threading.Thread | None = None
        self.acks = AckLedger(client)

    @property
    def seen(self) -> "OrderedDict[str, Outcome | None]":
        return self.acks.seen

    # -- lifecycle ---------------------------------------------------------

    def start(self) -> None:
        """Start polling. Starting an already running loop does nothing.

        A loop that was stopped starts again, because Hermes may reload a
        plugin: each run gets its own stop flag, so a thread still winding
        down from the previous run cannot stop the new one.
        """
        thread = self._thread
        if thread is not None and thread.is_alive() and not self._stopping.is_set():
            return
        self._stopping = threading.Event()
        # A daemon thread, so a poll in flight can never hold up a Hermes
        # process that is shutting down.
        self._thread = threading.Thread(
            target=self._run,
            args=(self._stopping,),
            name="vscode-review-deliveries",
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        """Ask the loop to finish. Returns within two seconds either way."""
        self._stopping.set()
        thread = self._thread
        if thread is None:
            return
        thread.join(timeout=2.0)
        # A thread parked in a long poll outlives the join; keep the handle so
        # the next start() knows it is still there.
        if not thread.is_alive():
            self._thread = None

    # -- the loop ----------------------------------------------------------

    def _run(self, stopping: threading.Event) -> None:
        backoff = 1.0
        while not stopping.is_set():
            if self._on_cycle is not None:
                try:
                    self._on_cycle()
                except Exception:
                    log.exception("the review delivery loop's cycle work failed")
            try:
                self.expire_boxes()
            except Exception:
                log.exception("review deliveries waiting in the box could not be aged")
            try:
                deliveries = self._client.poll(
                    self.process_id, wait=self._poll_wait(stopping)
                )
            except BrokerUnavailable as exc:
                log.debug("review broker unavailable, retrying in %ss: %s", backoff, exc)
                backoff = self._back_off(backoff)
                continue
            except BrokerError as exc:
                # A 4xx on a poll is a bug or a stale token; neither is fixed
                # by hammering the broker.
                log.warning("review broker refused the delivery poll: %s", exc)
                backoff = self._back_off(backoff)
                continue
            except Exception:
                log.exception("review delivery poll failed")
                backoff = self._back_off(backoff)
                continue

            backoff = 1.0
            # The broker is answering again, so anything an outage left owing
            # can be settled before it is handed out a second time.
            self.acks.retry_pending()
            for item in deliveries:
                if stopping.is_set():
                    break
                try:
                    self.handle(item)
                except Exception:
                    log.exception("review delivery could not be handled")

    def _poll_wait(self, stopping: threading.Event) -> float:
        # While stopping, do not park on the broker for another full wait.
        return 0.0 if stopping.is_set() else self._wait

    def _back_off(self, backoff: float) -> float:
        self._clock.sleep(backoff)
        return min(backoff * 2, MAX_BACKOFF)

    # -- routing -----------------------------------------------------------

    def handle(self, item: dict[str, Any]) -> None:
        delivery_id = str(item.get("delivery_id") or "")
        session_id = str(item.get("session_id") or "")
        text = str(item.get("content") or "")
        if not delivery_id:
            log.warning("review delivery without an id, ignored")
            return
        first_time, decided = self.acks.sight(delivery_id)
        if not first_time:
            # The broker hands a delivery out again when an ack went missing.
            # It is never delivered twice: either its fate is already decided,
            # in which case saying so again is all that is owed, or it is still
            # boxed and the carrier that takes it will decide.
            log.debug("review delivery %s already handled", delivery_id)
            if decided is not None:
                self.acks.retry(delivery_id)
            return

        info = self._sessions().get(session_id)
        if info is None or info.running or not info.session_key:
            # Boxed: mid-turn, in a worker, or for a session this process has
            # not registered yet. All three ride the next tool result, and
            # the carrier acks it.
            self._box.put(session_id, delivery_id, text, at=self._clock.time())
            return

        if self._inject(info, text):
            self.acks.settle(delivery_id, True, None, HOW_NEXT_TURN)
        else:
            self.acks.settle(delivery_id, False, INJECT_REFUSED, None)

    def expire_boxes(self) -> None:
        """Re-decide anything that has waited in the box longer than BOX_TTL.

        A boxed delivery is unacked, so the broker keeps handing it back, and
        this process keeps recognising it and doing nothing. Somebody has to
        own it in the end: inject it if the session can take it now, and
        otherwise tell the broker it was not delivered, so the user can see that
        and the row stops being claimed.
        """
        for session_id, delivery_id, text in self._box.older_than(
            self._clock.time() - BOX_TTL
        ):
            info = self._sessions().get(session_id)
            injectable = info is not None and not info.running and bool(info.session_key)
            if injectable and self._inject(info, text):
                log.debug("stale review delivery %s injected instead", delivery_id)
                self.acks.settle(delivery_id, True, None, HOW_NEXT_TURN)
            else:
                log.warning("review delivery %s waited too long to be carried", delivery_id)
                self.acks.settle(delivery_id, False, BOX_EXPIRED, None)

    def _inject(self, info: Any, text: str) -> bool:
        try:
            return bool(self._inject_idle(info, text))
        except Exception:
            log.exception("review delivery could not be injected")
            return False


# --------------------------------------------------------------------------
# Carriers
# --------------------------------------------------------------------------


def delivery_marker(delivery_id: str) -> str:
    """The line that names a carried delivery inside a tool result."""
    return f"{MARKER_PREFIX}{delivery_id}]"


class CarriedDeliveries:
    """Deliveries appended to a tool result, waiting to be seen going out.

    A carried delivery is in no-man's-land: it has left the box, but nothing
    yet proves the model will read it. It is acked when its marker turns up in
    an outgoing request, and goes back in the box if the turn ends first.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._carried: dict[str, list[tuple[str, str, float]]] = {}

    def carry(self, session_id: str, delivery_id: str, text: str, boxed_at: float) -> None:
        """Hold a delivery that has just been appended to a tool result.

        ``boxed_at`` is the time it was first boxed, not now: going round the
        carry loop must not let a delivery outlive the box's TTL.
        """
        with self._lock:
            self._carried.setdefault(session_id, []).append(
                (delivery_id, text, boxed_at)
            )

    def waiting(self) -> bool:
        """Whether anything at all is waiting to be confirmed."""
        with self._lock:
            return any(self._carried.values())

    def confirm(self, seen: Callable[[str], bool]) -> list[tuple[str, str, float]]:
        """Remove and return every carried delivery ``seen`` recognises."""
        confirmed: list[tuple[str, str, float]] = []
        with self._lock:
            for session_id, items in list(self._carried.items()):
                keep = []
                for item in items:
                    if seen(delivery_marker(item[0])):
                        confirmed.append(item)
                    else:
                        keep.append(item)
                if keep:
                    self._carried[session_id] = keep
                else:
                    del self._carried[session_id]
        return confirmed

    def take(self, session_id: str) -> list[tuple[str, str, float]]:
        """Everything still unconfirmed for the session, removed."""
        with self._lock:
            return self._carried.pop(session_id, [])


def carry_mid_turn(
    box: PendingBox, carried: CarriedDeliveries, session_id: str, result: str
) -> str | None:
    """Append what is boxed for this session to a tool result it is returning.

    Returns None when there was nothing to carry, so the middleware can return
    the tool's own result object untouched.

    Nothing is acked here. The deliveries move from the box to ``carried``,
    and the ack waits until their markers are seen in a request to the model.
    """
    pending = box.take(session_id)
    if not pending:
        return None
    appended = SEPARATOR.join(
        f"{delivery_marker(delivery_id)}\n{text}" for delivery_id, text, _ in pending
    )
    for delivery_id, text, boxed_at in pending:
        carried.carry(session_id, delivery_id, text, boxed_at)
    return str(result) + MID_TURN_MARKER + appended


def confirm_carried(
    carried: CarriedDeliveries, acks: AckLedger, text: str
) -> list[str]:
    """Ack every carried delivery whose marker is in ``text``, and say which.

    ``text`` is the request about to go to the model, so a marker in it is
    this process watching the review arrive rather than assuming it did.

    The ack is owed, not sent: this runs on the thread that is about to make
    the provider call, and a sick broker must not add a timeout to it. The
    delivery loop's thread sends it on its next cycle.
    """
    if not text:
        return []
    confirmed = carried.confirm(lambda marker: marker in text)
    for delivery_id, _, _ in confirmed:
        acks.owe(delivery_id, True, None, HOW_STEER)
    return [delivery_id for delivery_id, _, _ in confirmed]


def rebox_unconfirmed(
    box: PendingBox, carried: CarriedDeliveries, session_id: str
) -> list[str]:
    """Put back anything carried on a result the model was never sent.

    Called at the end of a turn: whatever is still unconfirmed by then was
    not delivered, so it goes back in the box for the turn-end flush, the
    next tool result, or the TTL to decide.
    """
    pending = carried.take(session_id)
    box.put_back(session_id, pending)
    return [delivery_id for delivery_id, _, _ in pending]


def request_text(request: Any) -> str:
    """Every string in an outgoing request's messages, joined.

    The payload's shape is the provider's business — a string, a list of
    content blocks, a dict — so this walks what is there rather than knowing
    any one API's layout.
    """
    if not isinstance(request, dict):
        return ""
    return "\n".join(_strings(request.get("messages"), 0))


def _strings(value: Any, depth: int) -> Any:
    if depth > MAX_REQUEST_DEPTH:
        return
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _strings(item, depth + 1)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _strings(item, depth + 1)


def flush_at_turn_end(
    box: PendingBox, acks: AckLedger, info: Any, inject_idle: Callable[[Any, str], bool]
) -> bool:
    """Inject anything still boxed when a turn ends with no tool call left.

    A session with no key cannot be injected into, and a refused inject has
    delivered nothing, so in both cases the deliveries go back in the box and
    wait for the next tool result.

    The acks are owed rather than sent: this runs on the hook that ends a
    turn, and Hermes abandons - then suppresses, for every session in the
    process - a hook that overruns its slice. The delivery loop sends them on
    its next cycle.
    """
    pending = box.take(info.session_id)
    if not pending:
        return False
    if not info.session_key:
        box.put_back(info.session_id, pending)
        return False

    text = SEPARATOR.join(item_text for _, item_text, _ in pending)
    try:
        injected = bool(inject_idle(info, text))
    except Exception:
        log.exception("review delivery could not be injected at turn end")
        injected = False
    if not injected:
        box.put_back(info.session_id, pending)
        return False

    for delivery_id, _, _ in pending:
        acks.owe(delivery_id, True, None, HOW_NEXT_TURN)
    return True


def make_inject_idle(ctx: Any) -> Callable[[Any, str], bool]:
    """Bind the plugin context into the loop's `inject_idle(info, text)`.

    Needs `plugins.entries.vscode-review.allow_gateway_injection: true`;
    without it Hermes refuses the injection and returns False.
    """

    def inject_idle(info: Any, text: str) -> bool:
        try:
            return bool(ctx.inject_message(text, session_key=info.session_key))
        except Exception:
            log.exception("inject_message failed for session %s", info.session_id)
            return False

    return inject_idle
