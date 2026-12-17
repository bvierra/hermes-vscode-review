"""Map Windows UNC workspace paths onto the WSL paths the broker works in."""

from __future__ import annotations

import re

__all__ = ["unc_to_wsl"]

# \\wsl.localhost\<distro>\... or \\wsl$\<distro>\..., either slash style, any case.
_UNC_RE = re.compile(r"^//(?:wsl\.localhost|wsl\$)/([^/]+)(/.*)?$", re.IGNORECASE)


def unc_to_wsl(uri_path: str) -> str | None:
    """Return the WSL path behind a UNC workspace path, or None if it is not one.

    ``\\\\wsl.localhost\\Arch\\home\\b\\x`` and ``//wsl$/arch/home/b/x`` both map to
    ``/home/b/x``. Anything else -- a drive path, a plain POSIX path, another
    share -- returns None.
    """
    if not uri_path:
        return None
    match = _UNC_RE.match(uri_path.replace("\\", "/"))
    if match is None:
        return None
    rest = match.group(2) or "/"
    if "//" in rest:
        # An empty path segment is not a path we can trust; refuse it.
        return None
    rest = rest.rstrip("/")
    return rest or "/"
