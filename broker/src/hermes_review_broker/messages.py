"""The text a Hermes session receives for a review or a send-now comment.

The header lines and the two closing instruction lines are fixed copy: the
model is told to answer per thread and to re-locate the code by the quoted
anchor, because the tree has usually moved on since the snapshot the comment
was left on.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Literal

__all__ = [
    "ThreadForMessage",
    "format_review",
    "format_send_now",
]

Verdict = Literal["changes_requested", "looks_good"]

#: Wire verdict -> the words that go in the header.
_VERDICT_WORDS: dict[str, str] = {
    "changes_requested": "changes requested",
    "looks_good": "looks good",
}

#: Store authors are lower case; the message names them the way the user sees them.
_AUTHOR_NAMES: dict[str, str] = {"reviewer": "Reviewer", "hermes": "Hermes"}

SEND_NOW_HEADER = "[VS Code comment · send now]"

_REPLY_LINE = (
    "Reply on each thread with review_reply(thread_id, body, resolve). "
    "Resolve only what you changed."
)

#: Every thread line is indented by this much, under its numbered heading.
_INDENT = "   "

#: Continuation lines of a comment body. Distinct from the ``name: body``
#: first line, so a newline inside a comment cannot invent a second speaker.
_CONTINUATION = f"{_INDENT}| "

#: Line openings that carry structure: a header, a numbered thread heading,
#: and the ``name: body`` line that names who is speaking inside a thread.
#: Leading whitespace is part of the match — indenting one of these does not
#: make it free text, it makes it line up with the thread body, where the
#: speaker form is rendered at exactly this indent.
_STRUCTURE_LINE = re.compile(r"^\s*(?:\[VS Code |\d+\. thread |(?:Reviewer|Hermes):)")


def _one_line(value: object) -> str:
    """Flatten a field that the format assumes is a single line.

    ``splitlines`` splits on every break Python recognises — ``\\r``, ``\\x85``,
    ``\\u2028`` and the rest — so none of them can reach the output and start a
    line of their own. Text with no break in it is returned unchanged.
    """
    return " ".join(str(value).splitlines())


def _neutralised(line: str) -> str:
    """Free text that would read as structure, moved out of its way.

    The line is re-indented to exactly one space: that is neither column 0,
    where the renderer writes headers and thread headings, nor the thread
    indent, where it writes speakers — so whatever the text says, its
    position says it is not one of them.
    """
    if _STRUCTURE_LINE.match(line):
        return f" {line.lstrip()}"
    return line


@dataclass(slots=True)
class ThreadForMessage:
    """One thread, flattened into just what the message needs.

    ``comments`` is a list of ``(author, body)`` pairs in posting order.
    ``snapshot_seq`` is the snapshot the thread is anchored on, which may be
    older than the snapshot being reviewed; an outdated thread still carries
    its ``anchor_text``, since that is the only handle Hermes has on code that
    has since moved, been renamed or been deleted.
    """

    thread_id: str
    path: str
    start_line: int
    end_line: int
    snapshot_seq: int
    anchor_text: str
    comments: list[tuple[str, str]] = field(default_factory=list)


def format_review(
    session_id: str,
    snapshot_seq: int,
    verdict: Verdict,
    summary: str | None,
    threads: list[ThreadForMessage],
) -> str:
    """Render a submitted review as one injected user message."""
    header = (
        f"[VS Code review · session {_one_line(session_id)} · "
        f"snapshot #{snapshot_seq} · "
        # A verdict that is not one of the two wire values is a bug upstream,
        # not something to render: KeyError says so where it happened.
        f"verdict: {_one_line(_VERDICT_WORDS[verdict])}]"
    )
    if not threads:
        # No threads: telling the model to reply on each one sends it looking
        # for threads that are not there. Say plainly what is wanted instead.
        return _no_threads(header, summary, verdict, snapshot_seq)
    return _body(header, summary, threads, snapshot_seq)


def _no_threads(
    header: str, summary: str | None, verdict: Verdict, snapshot_seq: int
) -> str:
    lines: list[str] = [header]
    has_summary = bool(summary and summary.strip())
    if has_summary:
        lines.extend(_neutralised(line) for line in summary.strip().splitlines())
    lines.append("")
    if verdict == "looks_good" and not has_summary:
        lines.append(
            f"The reviewer approved snapshot #{snapshot_seq} with no comments. There are "
            "no threads to reply to; this review needs nothing further from you."
        )
    elif verdict == "looks_good":
        lines.append(
            f"The reviewer approved snapshot #{snapshot_seq} with no line comments. There "
            "are no threads to reply to; do what their summary above asks, if anything."
        )
    else:
        lines.append(
            f"The reviewer requested changes on snapshot #{snapshot_seq} with no line "
            "comments. There are no threads to reply to; their summary above says "
            "what to change."
        )
    return "\n".join(lines)


def format_send_now(session_id: str, thread: ThreadForMessage) -> str:
    """Render one Send-now comment, in the same shape as a review.

    ``session_id`` is not part of the fixed header copy; it is taken for
    symmetry with :func:`format_review` and so callers need not special-case
    the two paths.
    """
    return _body(SEND_NOW_HEADER, None, [thread], thread.snapshot_seq)


def _body(
    header: str,
    summary: str | None,
    threads: list[ThreadForMessage],
    snapshot_seq: int,
) -> str:
    lines: list[str] = [header]
    if summary and summary.strip():
        lines.extend(_neutralised(line) for line in summary.strip().splitlines())
    lines.append("")
    for number, thread in enumerate(threads, start=1):
        lines.extend(_thread_lines(number, thread))
    # The separator below the thread list is the one above it when there are
    # no threads: a clean *looks good* gets one blank line, not two.
    if threads:
        lines.append("")
    lines.append(_REPLY_LINE)
    lines.append(
        f"The code may have moved since snapshot #{snapshot_seq}; "
        "locate it by the quoted code."
    )
    return "\n".join(lines)


def _thread_lines(number: int, thread: ThreadForMessage) -> list[str]:
    lines = [
        f"{number}. thread {_one_line(thread.thread_id)} — {_one_line(thread.path)} "
        f"L{thread.start_line}-{thread.end_line} (snapshot #{thread.snapshot_seq})"
    ]
    for line in thread.anchor_text.splitlines():
        lines.append(f"{_INDENT}> {line}" if line else f"{_INDENT}>")
    for author, body in thread.comments:
        name = _one_line(_AUTHOR_NAMES.get(author.lower(), author))
        body_lines = body.splitlines() or [""]
        lines.append(f"{_INDENT}{name}: {body_lines[0]}")
        lines.extend(
            f"{_CONTINUATION}{rest}" if rest else _CONTINUATION.rstrip()
            for rest in body_lines[1:]
        )
    return lines
