"""Writes cloud-init snippets onto the Proxmox node.

PVE's storage upload API (checked on pve-manager 9.2.11: `pvesh usage
/nodes/<node>/storage/local/upload`) only accepts content `import | iso | vztmpl` — snippets
can't be uploaded through the API, so the file goes over SSH instead. The remote side is the
tiny `wy-snippet put|rm <name>` helper (deploy/snippets/wy-snippet), meant to be pinned as a
forced command on a dedicated key: the control plane can then only ever write or delete
`wy-user-<vmid>.yml` files in the snippet directory, nothing else on the node."""

import os
import re
import subprocess

from app.config import get_settings

_NAME_RE = re.compile(r"^wy-user-\d+\.yml$")


class SnippetError(Exception):
    pass


class SnippetStore:
    def __init__(self):
        s = get_settings()
        self.host = s.SNIPPET_SSH_HOST
        self.user = s.SNIPPET_SSH_USER
        self.key = os.path.expanduser(s.SNIPPET_SSH_KEY)

    def _argv(self, *remote: str) -> list[str]:
        return [
            "ssh",
            "-i",
            self.key,
            "-o",
            "BatchMode=yes",
            "-o",
            "ConnectTimeout=10",
            "-o",
            "StrictHostKeyChecking=accept-new",
            f"{self.user}@{self.host}",
            "--",
            *remote,
        ]

    def _run(self, *remote: str, stdin: str | None = None) -> None:
        try:
            # argv list, no shell; every element is a fixed token or a regex-validated name
            r = subprocess.run(  # noqa: S603
                self._argv(*remote), input=stdin, capture_output=True, text=True, timeout=30, check=False
            )
        except (OSError, subprocess.SubprocessError) as e:
            raise SnippetError(f"ssh {self.user}@{self.host}: {e.__class__.__name__}: {e}") from e
        if r.returncode != 0:
            raise SnippetError(f"{' '.join(remote)} on {self.host} -> rc={r.returncode}: {r.stderr.strip()[:300]}")

    @staticmethod
    def _check(name: str) -> str:
        if not _NAME_RE.match(name):
            raise SnippetError(f"refusing snippet name {name!r}")
        return name

    def put(self, name: str, content: str) -> None:
        """Write (or overwrite) the snippet; the helper writes a temp file then renames."""
        self._run("wy-snippet", "put", self._check(name), stdin=content)

    def remove(self, name: str) -> None:
        self._run("wy-snippet", "rm", self._check(name))
