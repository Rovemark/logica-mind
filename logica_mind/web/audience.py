"""Who is reading through the LogicaOS gateway when that person is not an administrator.

The gateway checks the human session, resolves the projects on the server and signs the answer
with the private service key. Here the signature is checked and turned into an `Audience`; the
store then reads only that. The claim is bound to the exact request (method, target and body),
lasts 90 seconds and grants nothing beyond the view it describes.

An older Mind ignores the header and would answer with the whole company. That is why every
answer given under an audience carries `ACK_HEADER`: without the echo the gateway throws the
answer away.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import time
import zlib

from ..stores.audience import AUTHOR_MARK, PROJECT_KEYS, Audience, OutsideAudience, SharedDrawer, is_everybodys_drawer

VERSION = "lma-v1"
HEADER = "X-LogicaOS-Mind-Audience"
ACK_HEADER = "X-LogicaOS-Mind-Audience-Ack"
LIFETIME_MS = 90_000
_MAX_CLAIM = 60_000          # http.server refuses a header line above 65536 bytes
_MAX_INFLATED = 2_000_000
_MAX_PROJECTS = 20_000
_B64 = re.compile(r"^[A-Za-z0-9_-]+$")
_BORN = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d")   # UTC, no zone: every form of `created_at` compares with it

# Only what was proved to read through the audience view, tested one by one in
# tests/test_audience_http.py. An endpoint created tomorrow starts closed.
READS = frozenset("/api/" + name for name in (
    "health", "namespaces", "stats", "timerange", "recall", "search", "context", "library", "memories",
    "sessions", "session", "calendar", "day", "dimensions", "diff", "contradictions", "provenance",
    "connected", "node", "graph", "communities", "entity", "observations", "peers", "peer_card",
))
WRITES = frozenset("/api/" + name for name in ("log", "add", "remember", "observe_user", "observe_peer"))

DENIED = {"ok": False, "code": "MIND_AUDIENCE_DENIED",
          "error": "Esta área do Mind mostra a memória da empresa inteira e é só para administradores."}
INVALID = {"ok": False, "code": "MIND_AUDIENCE_INVALID",
           "error": "O Mind não conseguiu confirmar o que você pode ver. Tente de novo."}
FOREIGN = {"ok": False, "code": "MIND_AUDIENCE_PROJECT",
           "error": "Você não participa deste projeto, então não pode gravar memória nele."}
SHARED = {"ok": False, "code": "MIND_ADMIN_REQUIRED",
          "error": "Esta parte da memória vale para todos os agentes: só administradores podem gravar nela."}


def _sign(secret: str, text: str) -> str:
    return base64.urlsafe_b64encode(hmac.new(secret.encode(), text.encode(), hashlib.sha256).digest()).rstrip(b"=").decode()


def acknowledgement(secret: str, claim: str) -> str:
    """Proof that this Mind read and applied that very claim."""
    return _sign(secret, "logicaos-mind-audience-ack-v1:" + claim.split(".")[1])


def _text(value, limit) -> bool:
    return isinstance(value, str) and bool(value.strip()) and len(value) <= limit and not any(ord(ch) < 32 for ch in value)


def open_claim(claim: str, secret: str, method: str, target: str, body: bytes = None, now_ms=None):
    """The `Audience` of a valid claim, or None. The caller already checked the loopback, the
    private Bearer and the company mark."""
    if not secret or not isinstance(claim, str) or len(claim) > _MAX_CLAIM:
        return None
    parts = claim.split(".")
    if len(parts) != 3 or parts[0] != VERSION or not all(_B64.fullmatch(part) for part in parts[1:]):
        return None
    payload, signature = parts[1:]
    if not hmac.compare_digest(signature, _sign(secret, "logicaos-mind-audience-v1:" + payload)):
        return None
    try:
        inflate = zlib.decompressobj(-zlib.MAX_WBITS)
        raw = inflate.decompress(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)), _MAX_INFLATED)
        if inflate.unconsumed_tail or not inflate.eof:
            return None
        data = json.loads(raw)
    except (ValueError, zlib.error):
        return None
    if not isinstance(data, dict):
        return None
    issued, projects, since = data.get("issuedAt"), data.get("projects"), data.get("since", {})
    now = time.time() * 1000 if now_ms is None else now_ms
    if (not isinstance(issued, int) or isinstance(issued, bool) or not 0 <= now - issued <= LIFETIME_MS
            or not _text(data.get("actorId"), 160) or not _text(data.get("ownerId"), 160)
            or data["actorId"].startswith(("system:", "sistema:"))
            or data.get("method") != method or data.get("target") != target
            or not isinstance(projects, list) or len(projects) > _MAX_PROJECTS
            or not all(_text(project, 400) for project in projects)
            or not isinstance(since, dict) or not set(since) <= set(projects)
            or not all(isinstance(born, str) and _BORN.fullmatch(born) for born in since.values())):
        return None
    if method == "POST" and data.get("bodyHash") != hashlib.sha256(body or b"").hexdigest():
        return None
    return Audience(owner=data["ownerId"], actor=data["actorId"], projects=tuple(projects), since=tuple(since.items()))


def sign_write(audience: Audience, body: dict) -> dict:
    """The request as it will be saved: in a place that is theirs, and written by them. Said before
    anything is computed, because the author is also part of what tells one retry from another."""
    if is_everybodys_drawer(body.get("namespace")):
        raise SharedDrawer("this drawer is read by every agent")
    metadata = body.get("metadata") if isinstance(body.get("metadata"), dict) else {}
    for source in (body, metadata):
        for key in PROJECT_KEYS:
            value = source.get(key)
            if value not in (None, "") and value not in audience.projects:
                raise OutsideAudience("this project is not one of yours")
    return {**body, "metadata": {**metadata, AUTHOR_MARK: audience.actor}}
