# backend/services/ticket_service.py
# ============================================================================
# Shared helpers for mapping ResumeBlast's own tables (support_tickets,
# support_ticket_replies, users, user_activity, blast_campaigns) onto the
# exact Ticket / Message / User JSON shapes required by the Application
# Nexus spec (section 4), plus the idempotency-key and reply-email helpers
# routes/nexus_support.py needs.
#
# Kept separate from routes/nexus_support.py so the shape-mapping logic has
# one home and isn't duplicated between the list and single-ticket
# endpoints.
# ============================================================================

import os
import requests
from datetime import datetime, timezone

SUPABASE_URL = os.getenv('SUPABASE_URL')
SUPABASE_KEY = os.getenv('SUPABASE_SERVICE_ROLE_KEY')


def _headers():
    return {
        'apikey': SUPABASE_KEY,
        'Authorization': f'Bearer {SUPABASE_KEY}',
        'Content-Type': 'application/json',
        'Prefer': 'return=representation',
    }


def _read_headers():
    return {
        'apikey': SUPABASE_KEY,
        'Authorization': f'Bearer {SUPABASE_KEY}',
        'Accept': 'application/json',
    }


def _iso(dt_str):
    """Pass through a Postgres timestamp as-is — Supabase already returns
    ISO 8601 UTC. Returns None unchanged."""
    return dt_str


# ─────────────────────────────────────────────────────────────────────────
# Ticket / Message shape mapping
# ─────────────────────────────────────────────────────────────────────────

# Spec section 4 requires Ticket.status to be exactly one of:
# open, pending, resolved, closed. This app's admin panel also uses
# 'unread' as a real, distinct internal state (new/unactioned ticket) —
# that's out of spec, so it's translated at the API boundary only. The
# internal value is never changed; this mapping is read-only, applied
# just before the row leaves this app.
_STATUS_TO_SPEC = {
    'unread': 'open',
}

# Spec section 4 requires User.account_status to be exactly one of:
# active, suspended, trial, cancelled. This app's own UserService sets
# 'banned' when an admin bans a user (services/user_service.py) — not in
# the spec's enum, so it's translated the same way, read-only.
_ACCOUNT_STATUS_TO_SPEC = {
    'banned': 'suspended',
}


def ticket_row_to_shape(row: dict, preview: str = None) -> dict:
    """Maps a support_tickets row to the spec's Ticket shape."""
    if preview is None:
        preview = (row.get('message') or '')[:200]
    raw_status = row.get('status') or 'open'
    return {
        'id':                   str(row.get('id')),
        'subject':              row.get('subject'),
        'status':               _STATUS_TO_SPEC.get(raw_status, raw_status),
        'priority':             row.get('priority') or 'normal',
        'channel':              row.get('channel') or 'form',
        'user_id':              row.get('user_id'),
        'user_email':           row.get('user_email'),
        'assignee':             row.get('assignee'),
        'created_at':           _iso(row.get('created_at')),
        'updated_at':           _iso(row.get('updated_at') or row.get('created_at')),
        'last_message_preview': preview[:200] if preview else '',
    }


def reply_row_to_message_shape(row: dict) -> dict:
    """Maps a support_ticket_replies row to the spec's Message shape."""
    return {
        'id':          str(row.get('id')),
        'ticket_id':   str(row.get('ticket_row_id')),
        'type':        row.get('message_type') or 'reply',
        'author':      row.get('admin_name') or 'ResumeBlast Support',
        'body_text':   row.get('message') or '',
        'body_html':   None,
        'attachments': [],
        'created_at':  _iso(row.get('created_at')),
    }


def original_message_shape(ticket_row: dict) -> dict:
    """
    support_tickets itself holds the customer's original inbound message
    (there's no separate row for it in support_ticket_replies) — synthesize
    it as the first Message in the thread, type='user'.
    """
    return {
        'id':          f"{ticket_row.get('id')}-original",
        'ticket_id':   str(ticket_row.get('id')),
        'type':        'user',
        'author':      ticket_row.get('user_name') or ticket_row.get('user_email') or 'User',
        'body_text':   ticket_row.get('message') or '',
        'body_html':   None,
        'attachments': [],
        'created_at':  _iso(ticket_row.get('created_at')),
    }


def fetch_latest_previews(ticket_row_ids: list) -> dict:
    """
    Bulk-fetch the most recent reply per ticket_row_id, for list-view
    last_message_preview without an N+1 query per ticket. Returns
    {ticket_row_id(str): preview_text}.
    """
    if not ticket_row_ids:
        return {}
    ids_csv = ','.join(str(i) for i in ticket_row_ids)
    resp = requests.get(
        f"{SUPABASE_URL}/rest/v1/support_ticket_replies"
        f"?ticket_row_id=in.({ids_csv})"
        f"&select=ticket_row_id,message,created_at"
        f"&order=created_at.desc",
        headers=_read_headers(),
        timeout=10,
    )
    previews = {}
    if resp.status_code in (200, 206):
        for row in resp.json():
            key = str(row['ticket_row_id'])
            if key not in previews:  # first hit per id, already ordered desc
                previews[key] = row.get('message') or ''
    return previews


def fetch_ticket_thread(ticket_row: dict) -> list:
    """Full message thread for one ticket: original inbound message + all replies/notes, oldest first."""
    resp = requests.get(
        f"{SUPABASE_URL}/rest/v1/support_ticket_replies"
        f"?ticket_row_id=eq.{ticket_row['id']}&select=*&order=created_at.asc",
        headers=_read_headers(),
        timeout=10,
    )
    replies = resp.json() if resp.status_code in (200, 206) else []
    return [original_message_shape(ticket_row)] + [reply_row_to_message_shape(r) for r in replies]


def touch_ticket_updated(ticket_id):
    """Explicitly bump updated_at — used when a message is added without
    otherwise changing the support_tickets row (the DB trigger only fires
    on an actual UPDATE to that row)."""
    try:
        requests.patch(
            f"{SUPABASE_URL}/rest/v1/support_tickets?id=eq.{ticket_id}",
            json={'updated_at': datetime.now(timezone.utc).isoformat()},
            headers=_headers(),
            timeout=8,
        )
    except Exception as e:
        print(f"[TicketService] ⚠️ touch_ticket_updated failed (non-blocking): {e}")


# ─────────────────────────────────────────────────────────────────────────
# User shape mapping
# ─────────────────────────────────────────────────────────────────────────

def user_row_to_shape(row: dict, enrich: bool = True) -> dict:
    user_id = row.get('id')
    name = ' '.join(filter(None, [row.get('first_name'), row.get('last_name')])).strip() or None

    plan = None
    last_active_at = None
    email_verified = False

    if enrich and user_id:
        try:
            camp_resp = requests.get(
                f"{SUPABASE_URL}/rest/v1/blast_campaigns"
                f"?user_id=eq.{user_id}&select=plan_name&order=created_at.desc&limit=1",
                headers=_read_headers(),
                timeout=8,
            )
            if camp_resp.status_code in (200, 206) and camp_resp.json():
                plan = camp_resp.json()[0].get('plan_name')
        except Exception:
            pass

        try:
            activity_resp = requests.get(
                f"{SUPABASE_URL}/rest/v1/user_activity"
                f"?user_id=eq.{user_id}&select=event_timestamp&order=event_timestamp.desc&limit=1",
                headers=_read_headers(),
                timeout=8,
            )
            if activity_resp.status_code in (200, 206) and activity_resp.json():
                last_active_at = activity_resp.json()[0].get('event_timestamp')
        except Exception:
            pass

        # ✅ Nexus spec v3, section 4: User.email_verified — "True only if the
        # user has confirmed this address." This app's own `users` table has
        # no such column; real auth (and the real confirmation timestamp)
        # lives in Supabase Auth, which the admin panel already reads via the
        # same /auth/v1/admin/users/{id} endpoint (see admin.py's edit-user
        # route). Deliberately only called here (enrich=True, single-user
        # lookup), never on the list endpoint, to keep list calls fast.
        try:
            auth_resp = requests.get(
                f"{SUPABASE_URL}/auth/v1/admin/users/{user_id}",
                headers=_read_headers(),
                timeout=8,
            )
            if auth_resp.status_code == 200:
                email_verified = bool(auth_resp.json().get('email_confirmed_at'))
        except Exception:
            pass

    frontend_url = os.getenv('FRONTEND_URL', 'https://www.resumeblast.ai').rstrip('/')
    raw_account_status = row.get('account_status') or 'active'

    return {
        'id':             str(user_id) if user_id else None,
        'name':           name,
        'email':          row.get('email'),
        'plan':           plan or 'free',
        'account_status': _ACCOUNT_STATUS_TO_SPEC.get(raw_account_status, raw_account_status),
        'created_at':     _iso(row.get('created_at')),
        'last_active_at': _iso(last_active_at),
        'admin_url':      f"{frontend_url}/admin",
        'email_verified': email_verified,
    }


# ─────────────────────────────────────────────────────────────────────────
# Idempotency support (spec section 6: safe retries for POST/PATCH)
# ─────────────────────────────────────────────────────────────────────────

def get_idempotent_response(api_key_id: str, idempotency_key: str, endpoint: str):
    """Returns (status_code, body) if this exact (key, endpoint) was already
    handled, else None."""
    if not idempotency_key:
        return None
    resp = requests.get(
        f"{SUPABASE_URL}/rest/v1/nexus_idempotency_keys"
        f"?api_key_id=eq.{api_key_id}&idempotency_key=eq.{idempotency_key}&endpoint=eq.{endpoint}&select=*",
        headers=_read_headers(),
        timeout=8,
    )
    if resp.status_code in (200, 206) and resp.json():
        row = resp.json()[0]
        return row['response_status'], row['response_body']
    return None


def store_idempotent_response(api_key_id: str, idempotency_key: str, endpoint: str, status_code: int, body: dict):
    if not idempotency_key:
        return
    try:
        requests.post(
            f"{SUPABASE_URL}/rest/v1/nexus_idempotency_keys",
            json={
                'api_key_id': api_key_id,
                'idempotency_key': idempotency_key,
                'endpoint': endpoint,
                'response_status': status_code,
                'response_body': body,
            },
            headers={**_headers(), 'Prefer': 'resolution=ignore-duplicates,return=minimal'},
            timeout=8,
        )
    except Exception as e:
        print(f"[TicketService] ⚠️ Failed to store idempotency record (non-blocking): {e}")


# ─────────────────────────────────────────────────────────────────────────
# Reply email — used when a Nexus-originated 'reply' message needs to
# actually reach the customer's inbox. Deliberately independent from
# routes/admin.py's own reply_to_contact_submission() so neither code path
# risks regressing the other; both ultimately use the same Brevo account.
# ─────────────────────────────────────────────────────────────────────────

def send_reply_email(ticket_row: dict, message_text: str, author_name: str) -> dict:
    brevo_api_key = os.getenv('BREVO_API_KEY')
    if not brevo_api_key:
        return {'success': False, 'error': 'BREVO_API_KEY is not configured'}

    user_email = ticket_row.get('user_email')
    if not user_email:
        return {'success': False, 'error': 'Ticket has no customer email on file'}

    user_name = ticket_row.get('user_name') or 'there'
    subject = ticket_row.get('subject') or 'your support ticket'
    ref_id = ticket_row.get('ticket_id') or str(ticket_row.get('id'))
    sender_name = os.getenv('BREVO_SENDER_NAME', 'ResumeBlast Support')
    sender_email = os.getenv('BREVO_SENDER_EMAIL', 'info@resumeblast.ai')
    support_email = 'support@shirotechnologies.com'

    email_payload = {
        'sender': {'name': sender_name, 'email': sender_email},
        'replyTo': {'email': support_email, 'name': 'Support Team'},
        'to': [{'email': user_email, 'name': user_name}],
        'subject': f"Re: {subject} [{ref_id}]",
        'htmlContent': f"""
        <html>
        <body style="font-family:Arial, sans-serif; padding:20px;">
            <p>Hi {user_name},</p>
            <p style="white-space: pre-wrap; color:#374151;">{message_text}</p>
            <hr style="border:0;border-top:1px solid #eee;margin:20px 0;">
            <p style="font-size:12px;color:#999;">
                Ticket reference: {ref_id}<br>
                &mdash; {author_name}, ResumeBlast.ai Support
            </p>
        </body>
        </html>
        """,
    }

    try:
        resp = requests.post(
            'https://api.brevo.com/v3/smtp/email',
            headers={'accept': 'application/json', 'api-key': brevo_api_key, 'content-type': 'application/json'},
            json=email_payload,
            timeout=10,
        )
        if resp.status_code in (200, 201):
            return {'success': True}
        return {'success': False, 'error': f'Brevo error {resp.status_code}: {resp.text[:200]}'}
    except Exception as e:
        return {'success': False, 'error': str(e)}