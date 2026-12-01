"""Where posting logins are kept: the macOS Keychain (through the system ``security`` tool).

Values go to ``security`` on its standard input, never on the command line (where other programs could
read them), and are base64-encoded so no quoting is needed. Other systems and tests use a private file.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import subprocess
import sys
import threading
from pathlib import Path
from typing import Protocol

from ..errors import ClipStudioError

SERVICE = "ClipStudio posting"


class SecretsUnavailable(ClipStudioError):
    status_code = 503


class SecretStore(Protocol):
    def get(self, name: str) -> dict | None: ...
    def set(self, name: str, value: dict) -> None: ...
    def delete(self, name: str) -> None: ...


class KeychainStore:
    def __init__(self, home: Path) -> None:
        # two installs on one Mac (different data folders) keep separate logins
        self.prefix = hashlib.sha256(str(home.resolve()).encode()).hexdigest()[:10]

    def _account(self, name: str) -> str:
        return f"{self.prefix}:{name}"

    @staticmethod
    def _run(args: list[str], stdin: str | None = None) -> subprocess.CompletedProcess:
        try:
            return subprocess.run(["/usr/bin/security", *args], input=stdin, capture_output=True, text=True, timeout=30)
        except (OSError, subprocess.TimeoutExpired) as e:
            raise SecretsUnavailable("The Mac's Keychain didn't answer. Unlock it and try again.") from e

    def get(self, name: str) -> dict | None:
        r = self._run(["find-generic-password", "-a", self._account(name), "-s", SERVICE, "-w"])
        if r.returncode == 44:  # errSecItemNotFound
            return None
        if r.returncode != 0:
            raise SecretsUnavailable("Couldn't read the login from the Mac's Keychain. Unlock it and try again.")
        try:
            return json.loads(base64.b64decode(r.stdout.strip()))
        except ValueError:
            return None

    def set(self, name: str, value: dict) -> None:
        data = base64.b64encode(json.dumps(value).encode()).decode()
        self._run(["-i"], f'add-generic-password -U -a "{self._account(name)}" -s "{SERVICE}" -w "{data}"\n')
        if self.get(name) != value:  # `security -i` doesn't report failures: read it back
            raise SecretsUnavailable("Couldn't save the login in the Mac's Keychain. Unlock it and try again.")

    def delete(self, name: str) -> None:
        self._run(["delete-generic-password", "-a", self._account(name), "-s", SERVICE])


class FileStore:
    """A file only this user can read. Used where there is no Keychain."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.Lock()

    def _load(self) -> dict:
        try:
            return json.loads(self.path.read_text())
        except (OSError, ValueError):
            return {}

    def _save(self, data: dict) -> None:
        tmp = self.path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(data, f)
        os.replace(tmp, self.path)

    def get(self, name: str) -> dict | None:
        with self._lock:
            return self._load().get(name)

    def set(self, name: str, value: dict) -> None:
        with self._lock:
            self._save(self._load() | {name: value})

    def delete(self, name: str) -> None:
        with self._lock:
            data = self._load()
            if data.pop(name, None) is not None:
                self._save(data)


def store_for(env) -> SecretStore:
    if env.secret_store == "file" or sys.platform != "darwin":
        return FileStore(env.home / "posting_logins.json")
    return KeychainStore(env.home)
