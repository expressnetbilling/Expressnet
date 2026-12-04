"""WebSocket events connecting RouterOS work to the Expressnet UI.

RouterOS' native API remains a server-to-router binary TCP connection.  This
module deliberately has a separate responsibility: it publishes the outcome
of that work to dashboard and captive-portal browsers through Django Channels.
"""

import logging
import queue
import re
import threading

from asgiref.sync import async_to_sync
from channels.db import database_sync_to_async
from channels.generic.websocket import AsyncJsonWebsocketConsumer
from channels.layers import get_channel_layer

from billing_api.models import Payment, Tenant
from billing_api.services import decode_tenant_token, verify_payment_access_token


logger = logging.getLogger(__name__)
_GROUP_VALUE = re.compile(r"[^A-Za-z0-9.-]")
# Realtime updates are useful edge notifications, but neither an unavailable
# Redis instance nor a saturated websocket layer may hold a payment callback
# open.  Durable state is written to PostgreSQL before this module is called.
_EVENT_QUEUE = queue.Queue(maxsize=500)
_WORKER_COUNT = 4
_WORKERS_STARTED = False
_WORKERS_LOCK = threading.Lock()


def _group_value(value):
    """Channel layer group names only permit letters, digits, dots and dashes."""
    return _GROUP_VALUE.sub("-", str(value or ""))[:80] or "unknown"


def tenant_group_name(tenant_id):
    return f"tenant.{_group_value(tenant_id)}"


def payment_group_name(tenant_id, payment_id):
    return f"payment.{_group_value(tenant_id)}.{_group_value(payment_id)}"


def _publish_realtime_event(layer, groups, payload):
    """Deliver one best-effort event from a daemon worker."""
    try:
        for group in groups:
            async_to_sync(layer.group_send)(group, {"type": "realtime.event", "payload": payload})
    except Exception:
        logger.warning(
            "Realtime event publish failed tenant=%s type=%s",
            payload["tenant_id"],
            payload["type"],
            exc_info=True,
        )


def _realtime_worker():
    while True:
        layer, groups, payload = _EVENT_QUEUE.get()
        try:
            _publish_realtime_event(layer, groups, payload)
        finally:
            _EVENT_QUEUE.task_done()


def _ensure_realtime_workers():
    global _WORKERS_STARTED
    if _WORKERS_STARTED:
        return
    with _WORKERS_LOCK:
        if _WORKERS_STARTED:
            return
        for number in range(_WORKER_COUNT):
            worker = threading.Thread(
                target=_realtime_worker,
                name=f"expressnet-realtime-{number + 1}",
                daemon=True,
            )
            worker.start()
        _WORKERS_STARTED = True


def publish_realtime_event(tenant_id, event_type, data=None, payment_id=None):
    """Queue a small, non-secret state event after a committed operation.

    Delivery is bounded and asynchronous: consumers can refresh the ordinary
    REST resource if Redis is unavailable or the queue is full.  This keeps
    M-Pesa callbacks and RouterOS provisioning independent of websocket I/O.
    """
    payload = {
        "type": str(event_type),
        "tenant_id": str(tenant_id),
        "data": data or {},
    }
    layer = get_channel_layer()
    if layer is None:
        return
    groups = [tenant_group_name(tenant_id)]
    if payment_id:
        groups.append(payment_group_name(tenant_id, payment_id))
    _ensure_realtime_workers()
    try:
        _EVENT_QUEUE.put_nowait((layer, groups, payload))
    except queue.Full:
        logger.warning(
            "Realtime event dropped because the queue is full tenant=%s type=%s",
            tenant_id,
            event_type,
        )


def _offered_bearer_token(scope):
    """Read credentials from the WebSocket subprotocol, never its URL."""
    protocols = scope.get("subprotocols") or []
    if len(protocols) >= 2 and protocols[0] == "bearer":
        return protocols[1]
    return ""


@database_sync_to_async
def _active_tenant(tenant_id):
    return Tenant.objects.filter(pk=tenant_id, status="active").exists()


@database_sync_to_async
def _payment_belongs_to_tenant(tenant_id, payment_id):
    return Payment.objects.filter(pk=payment_id, tenant_id=tenant_id).exists()


class TenantRealtimeConsumer(AsyncJsonWebsocketConsumer):
    """Authenticated tenant dashboard event stream."""

    async def connect(self):
        token = _offered_bearer_token(self.scope)
        try:
            decoded = decode_tenant_token(token)
            tenant_id = str(decoded.get("id") or "")
        except Exception:
            tenant_id = ""
        if not tenant_id or not await _active_tenant(tenant_id):
            await self.close(code=4401)
            return
        self.tenant_id = tenant_id
        self.group_name = tenant_group_name(tenant_id)
        await self.channel_layer.group_add(self.group_name, self.channel_name)
        await self.accept("bearer")
        await self.send_json({"type": "realtime.connected", "tenant_id": tenant_id})

    async def disconnect(self, close_code):
        if getattr(self, "group_name", None):
            await self.channel_layer.group_discard(self.group_name, self.channel_name)

    async def realtime_event(self, event):
        await self.send_json(event["payload"])


class PaymentRealtimeConsumer(AsyncJsonWebsocketConsumer):
    """A scoped stream for one captive-portal payment verification token."""

    async def connect(self):
        tenant_id = str(self.scope["url_route"]["kwargs"].get("tenant_id") or "")
        payment_id = str(self.scope["url_route"]["kwargs"].get("payment_id") or "")
        token = _offered_bearer_token(self.scope)
        if (
            not tenant_id
            or not payment_id
            or not verify_payment_access_token(tenant_id, payment_id, token)
            or not await _payment_belongs_to_tenant(tenant_id, payment_id)
        ):
            await self.close(code=4401)
            return
        self.group_name = payment_group_name(tenant_id, payment_id)
        await self.channel_layer.group_add(self.group_name, self.channel_name)
        await self.accept("bearer")
        await self.send_json({"type": "realtime.connected", "payment_id": payment_id})

    async def disconnect(self, close_code):
        if getattr(self, "group_name", None):
            await self.channel_layer.group_discard(self.group_name, self.channel_name)

    async def realtime_event(self, event):
        await self.send_json(event["payload"])
