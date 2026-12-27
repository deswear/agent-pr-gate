"""Label test code that can do more than test: use the network, start programs, read the environment or touch the gate.

Good tests do the first three too, so a label is only a hint for the reader. It reads code, so hidden code gets past it.
"""

from __future__ import annotations

import ast
from typing import Dict, List, Optional, Set

from .assertions import parse_quietly

NETWORK = {
    "socket", "ssl", "requests", "httpx", "aiohttp", "urllib3", "urllib.request", "http.client", "ftplib", "smtplib", "telnetlib", "paramiko", "websocket", "websockets"
}  # fmt: skip
PROCESS = {"subprocess", "pty", "pexpect", "os.system", "os.popen", "os.fork"}
ENVIRONMENT = {"os.environ", "os.environb", "os.getenv"}
GATE = {"agent_pr_gate", "sys.settrace", "sys.setprofile", "sys.gettrace", "sys.getprofile", "threading.settrace", "threading.setprofile"}
LABELS = {
    **dict.fromkeys(NETWORK, "network"),
    **dict.fromkeys(PROCESS, "process"),
    **dict.fromkeys(ENVIRONMENT, "environment"),
    **dict.fromkeys(GATE, "gate"),
}
MEANING = {
    "network": "can use the network",
    "process": "can start other programs",
    "environment": "reads environment variables",
    "gate": "touches the gate itself or the way it measures",
}
GATE_TEXT = ("agent_pr" + "_gate", "agent-pr" + "-gate", "locked-hashes")


def _uses(source: bytes) -> Dict[str, Set[str]]:
    found: Dict[str, Set[str]] = {}
    aliases: Dict[str, str] = {}

    def note(name: str) -> None:
        parts = name.split(".")
        for end in range(len(parts), 0, -1):
            known = ".".join(parts[:end])
            if known in LABELS:
                found.setdefault(LABELS[known], set()).add(known)
                return

    tree = parse_quietly(source)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                aliases[alias.asname or alias.name.split(".")[0]] = alias.name if alias.asname else alias.name.split(".")[0]
                note(alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            for alias in node.names:
                aliases[alias.asname or alias.name] = f"{node.module}.{alias.name}"
                note(f"{node.module}.{alias.name}")
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and any(text in node.value.lower() for text in GATE_TEXT):
            found.setdefault("gate", set()).add("text")
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id in aliases:
            note(f"{aliases[node.value.id]}.{node.attr}")
    return found


def new_labels(path: str, old: Optional[bytes], new: Optional[bytes]) -> List[Dict[str, object]]:
    """Return what a Python test file can do now and could not do before."""
    if not path.endswith(".py") or new is None:
        return []
    try:
        now = _uses(new)
    except (SyntaxError, ValueError, RecursionError):
        return []
    try:
        before = _uses(old or b"")
    except (SyntaxError, ValueError, RecursionError):
        before = {}
    return [{"path": path, "label": label, "uses": sorted(now[label] - before.get(label, set()))} for label in MEANING if now.get(label, set()) - before.get(label, set())]
