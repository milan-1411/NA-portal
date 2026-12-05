"""Push 'something changed' notices to connected screens after a commit.

The database stays the source of truth: screens receive only a topic name and
re-fetch the affected panel from the server.
"""
import logging

from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer
from django.db import transaction

log = logging.getLogger(__name__)


def slot_group(slot_id):
    return f"slot_{slot_id}"


EVENT_GROUP = "event"


def _send(group, topics):
    layer = get_channel_layer()
    if layer is None:
        return
    try:
        async_to_sync(layer.group_send)(group, {"type": "arena.changed", "topics": sorted(set(topics))})
    except Exception:  # a broken Redis must never break an operation
        log.exception("Real-time broadcast failed")


def broadcast(slot_id, *topics):
    """Queue a broadcast to everyone watching a slot, sent once the transaction commits."""
    topics = topics or ("all",)
    transaction.on_commit(lambda: _send(slot_group(slot_id), topics))


def broadcast_event(*topics):
    transaction.on_commit(lambda: _send(EVENT_GROUP, topics or ("all",)))
