"""Work-order input and stable identity shared by producers and validators."""
import hashlib
import json
import re
import uuid

KEY = re.compile(r"[A-Za-z][A-Za-z0-9_-]{0,63}")
NAMESPACE = uuid.UUID("7318dea5-1660-40f2-995d-492ab9868696")


def is_key(value):
    return isinstance(value, str) and KEY.fullmatch(value) is not None


def nonempty(value):
    return isinstance(value, str) and bool(value.strip())


def stable_id(order_id, kind, key):
    return f"{kind}-{uuid.uuid5(NAMESPACE, f'{order_id}/{kind}/{key}')}"


def fingerprint(sources):
    encoded = json.dumps(sources, sort_keys=True, ensure_ascii=False,
                         separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def work_order(order_id, goal, supplements=()):
    if not is_key(order_id) or not nonempty(goal):
        raise ValueError("a stable order ID and nonempty goal are required")
    sources = {"goal": {"kind": "goal", "text": goal}}
    for identity, text in supplements:
        if not is_key(identity) or identity in sources or not nonempty(text):
            raise ValueError(f"invalid or duplicate supplement: {identity!r}")
        sources[identity] = {"kind": "supplement", "text": text}
    return {"order_id": order_id, "sources": sources, "source_sha256": fingerprint(sources)}
