# backend/services/nexus_webhook_service.py
# ============================================================================
# Outbound webhooks to the Application Nexus (spec section 5).
#
# enqueue_webhook() is called inline from the places that create/change
# tickets and messages (contact.py, support_ticket.py, admin.py,
# routes/nexus_support.py). It never raises — a webhook failing to queue
# must never break the ticket action that triggered it.
#
# deliver_pending_webhooks() is run on a schedule by APScheduler (see
# app.py) and does the actual HTTP delivery + HMAC signing + retry/backoff.
# Until NEXUS_WEBHOOK_URL / NEXUS_WEBHOOK_SECRET are provided by the Nexus
# team, every row just sits in nexus_webhook_outbox as 'pending' — the
# GET /tickets?updated_since= fallback (spec section 5) means nothing is
# lost in the meantime, and once the envs are set, the whole backlog
# drains on the next few ticks.
# ============================================================================

import os
import hmac
import json
import hashlib
from datetime import datetime, timezone, timedelta

import requests

SUPABASE_URL = os.getenv('SUPABASE_URL')
SUPABASE_KEY = os.getenv('SUPABASE_SERVICE_ROLE_KEY')

APP_NAME = 'resumeblast'

# Backoff schedule in minutes between retries. Spec: "retry several times
# with increasing delays over at least 24 hours". Cumulative time to the
# last entry is ~34 hours.
BACKOFF_MINUTES = [1, 5, 15, 30, 60, 120, 240, 480, 960, 1440, 1440, 1440]
MAX_ATTEMPTS = len(BACKOFF_MINUTES)


def _headers():
    return {
        'apikey': SUPABASE_KEY,
        'Authorization': f'Bearer {SUPABASE_KEY}',
        'Content-Type': 'application/json',
        'Prefer': 'return=representation',
    }


def enqueue_webhook(event_type: str, object_id: str, extra_payload: dict = None) -> None:
    """
    Queue a webhook for delivery. Never raises — any failure here is logged
    and swallowed so it can't take down the ticket/message action that
    triggered it.
    """
    try:
        now_iso = datetime.now(timezone.utc).isoformat()
        payload = {
            'event': event_type,
            'app': APP_NAME,
            'timestamp': now_iso,
            'id': str(object_id),
            **(extra_payload or {}),
        }
        resp = requests.post(
            f"{SUPABASE_URL}/rest/v1/nexus_webhook_outbox",
            json={
                'event_type': event_type,
                'object_id': str(object_id),
                'payload': payload,
                'status': 'pending',
                'next_attempt_at': now_iso,
            },
            headers=_headers(),
            timeout=8,
        )
        if resp.status_code not in (200, 201):
            print(f"[NexusWebhook] ⚠️ Failed to enqueue {event_type} for {object_id}: "
                  f"{resp.status_code} {resp.text[:200]}")
    except Exception as e:
        print(f"[NexusWebhook] ⚠️ enqueue_webhook exception (non-blocking): {e}")


def _sign(body_bytes: bytes, secret: str) -> str:
    return hmac.new(secret.encode('utf-8'), body_bytes, hashlib.sha256).hexdigest()


def deliver_pending_webhooks(batch_size: int = 50) -> dict:
    """
    Attempt delivery of every due webhook (status=pending or previously
    failed-but-due). Called every 2 minutes by APScheduler. Safe to call
    with no webhook URL configured — just reports 0 attempted and leaves
    rows queued.
    """
    webhook_url = os.getenv('NEXUS_WEBHOOK_URL', '').strip()
    webhook_secret = os.getenv('NEXUS_WEBHOOK_SECRET', '').strip()

    if not webhook_url or not webhook_secret:
        return {'attempted': 0, 'delivered': 0, 'failed': 0, 'reason': 'not_configured'}

    now_iso = datetime.now(timezone.utc).isoformat()
    resp = requests.get(
        f"{SUPABASE_URL}/rest/v1/nexus_webhook_outbox"
        f"?status=in.(pending,failed)"
        f"&next_attempt_at=lte.{now_iso}"
        f"&attempts=lt.{MAX_ATTEMPTS}"
        f"&order=created_at.asc"
        f"&limit={batch_size}",
        headers=_headers(),
        timeout=10,
    )
    if resp.status_code != 200:
        print(f"[NexusWebhook] ⚠️ Failed to fetch outbox: {resp.status_code} {resp.text[:200]}")
        return {'attempted': 0, 'delivered': 0, 'failed': 0, 'reason': 'fetch_error'}

    rows = resp.json()
    delivered, failed = 0, 0

    for row in rows:
        body_bytes = json.dumps(row['payload'], separators=(',', ':')).encode('utf-8')
        signature = _sign(body_bytes, webhook_secret)

        try:
            send_resp = requests.post(
                webhook_url,
                data=body_bytes,
                headers={
                    'Content-Type': 'application/json',
                    'X-Signature': signature,
                },
                timeout=10,
            )
            success = 200 <= send_resp.status_code < 300
            status_code = send_resp.status_code
            error_text = None if success else send_resp.text[:300]
        except Exception as e:
            success = False
            status_code = None
            error_text = str(e)[:300]

        attempts = row.get('attempts', 0) + 1

        if success:
            requests.patch(
                f"{SUPABASE_URL}/rest/v1/nexus_webhook_outbox?id=eq.{row['id']}",
                json={
                    'status': 'delivered',
                    'attempts': attempts,
                    'last_status_code': status_code,
                    'last_error': None,
                    'delivered_at': datetime.now(timezone.utc).isoformat(),
                },
                headers=_headers(),
                timeout=8,
            )
            delivered += 1
        else:
            backoff_idx = min(attempts - 1, len(BACKOFF_MINUTES) - 1)
            next_attempt = datetime.now(timezone.utc) + timedelta(minutes=BACKOFF_MINUTES[backoff_idx])
            requests.patch(
                f"{SUPABASE_URL}/rest/v1/nexus_webhook_outbox?id=eq.{row['id']}",
                json={
                    'status': 'failed',
                    'attempts': attempts,
                    'next_attempt_at': next_attempt.isoformat(),
                    'last_status_code': status_code,
                    'last_error': error_text,
                },
                headers=_headers(),
                timeout=8,
            )
            failed += 1
            print(f"[NexusWebhook] ⚠️ Delivery failed for {row['event_type']} "
                  f"id={row['id']} attempt={attempts}/{MAX_ATTEMPTS} "
                  f"status={status_code} error={error_text}")

    if rows:
        print(f"[NexusWebhook] Tick complete — attempted={len(rows)} delivered={delivered} failed={failed}")

    return {'attempted': len(rows), 'delivered': delivered, 'failed': failed}