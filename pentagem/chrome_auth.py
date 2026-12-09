"""Clean non-CDP Chrome authentication launcher."""

from __future__ import annotations

import subprocess
from collections.abc import Sequence
from pathlib import Path

from pentagem.ports import BrowserLauncherPort

_FORBIDDEN_CDP_PREFIXES = ("--remote-debugging-",)


class _SubprocessBrowserLauncher:
    """Production browser launcher using subprocess.Popen."""

    def launch(self, executable: str | Path, args: Sequence[str]) -> int:
        proc = subprocess.Popen([str(executable), *args])
        return int(proc.pid)


class ChromeCleanAuthBootstrap:
    """Launches Chrome with an isolated profile and zero --remote-debugging-* flags."""

    def __init__(
        self,
        launcher: BrowserLauncherPort | None = None,
        chrome_executable: str | Path = "chrome",
    ) -> None:
        self._launcher: BrowserLauncherPort = launcher or _SubprocessBrowserLauncher()
        self._chrome_executable = chrome_executable

    def launch_clean_profile(self, profile_dir: Path) -> int:
        """Create an isolated profile directory and launch Chrome without CDP flags."""
        profile_dir.mkdir(parents=True, exist_ok=True)
        args = [
            f"--user-data-dir={profile_dir}",
            "--no-first-run",
            "--no-default-browser-check",
            "https://accounts.google.com/",
        ]
        if any(arg.startswith(_FORBIDDEN_CDP_PREFIXES) for arg in args):
            raise ValueError("CDP debugging flags are forbidden in clean auth bootstrap")
        return self._launcher.launch(self._chrome_executable, args)
