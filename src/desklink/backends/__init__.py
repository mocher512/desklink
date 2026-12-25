"""Platform backend loader for DeskLink."""
from __future__ import annotations

import sys
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from desklink.backends.base import PlatformBackend


def create_backend(cfg: dict) -> PlatformBackend:
    """Instantiate the appropriate OS backend for the current platform."""
    if sys.platform == "win32":
        from desklink.backends.windows import WindowsBackend

        return WindowsBackend(cfg)
    from desklink.backends.linux import LinuxBackend

    return LinuxBackend(cfg)
