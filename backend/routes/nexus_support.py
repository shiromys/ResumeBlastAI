# backend/routes/nexus_support.py
# ============================================================================
# The Application Nexus "Support API" (spec section 3), versioned under
# /support/v1. Every route except /health requires a scoped bearer key
# (see services/nexus_auth.py: require_nexus_key).
#
# Data comes from the same tables the existing admin panel already uses
# (support_tickets, support_ticket_replies, users, user_activity,
# blast_campaigns) — this blueprint is a read/write façade over them in the
# exact shapes the Nexus spec requires, not a new data store.
# ============================================================================

import os
import traceback
from datetime import datetime, timezone

import requests
from flask import Blueprint, request, jsonify, g

from services.nexus_auth import require_nexus_key
from services.nexus_webhook_service import enqueue_webhook
from services import ticket_service as ts

nexus_support_bp = Blueprint('nexus_support', __name__, url_prefix='/support/v1')

SUPABASE_URL = os.getenv('SUPABASE_URL')
SUPABASE_KEY = os.getenv('SUPABASE_SERVICE_ROLE_KEY')

VALID_STATUSES = {'open', 'pending', 'resolved', 'closed'}
VALID_PRIORITIES = {'low', 'normal', 'high', 'urgent'}
VALID_MESSAGE_TYPES = {'reply', 'note'}

MAX_PAGE_SIZE = 100
DEFAULT_PAGE_SIZE = 50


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


def _error(code, message, status):
    return jsonify({'error': {'code': code, 'message': message}}), status


def _get_ticket_row(ticket_id):
    resp = requests.get(
        f"{SUPABASE_URL}/rest/v1/support_tickets?id=eq.{ticket_id}&select=*",
        headers=_read_headers(),
        timeout=8,
    )
    if resp.status_code in (200, 206) and resp.json():
        return resp.json()[0]
    return None


# ─────────────────────────────────────────────────────────────────────────
# GET /health — intentionally NOT key-protected, so uptime monitors can
# hit it without provisioning a key. Mirrors app.py's own /api/health.
# ─────────────────────────────────────────────────────────────────────────
@nexus_support_bp.route('/health', methods=['GET'])
def health():
    return jsonify({'status': 'ok', 'time': datetime.now(timezone.utc).isoformat()}), 200


# ─────────────────────────────────────────────────────────────────────────
# GET /tickets
# ─────────────────────────────────────────────────────────────────────────
@nexus_support_bp.route('/tickets', methods=['GET'])
@require_nexus_key()
def list_tickets():
    try:
        status = request.args.get('status')
        assignee = request.args.get('assignee')
        updated_since = request.args.get('updated_since')
        q = request.args.get('q')
        limit = min(int(request.args.get('limit', DEFAULT_PAGE_SIZE) or DEFAULT_PAGE_SIZE), MAX_PAGE_SIZE)
        cursor = int(request.args.get('cursor', 0) or 0)

        if status and status not in VALID_STATUSES:
            return _error('bad_request', f"status must be one of {sorted(VALID_STATUSES)}", 400)

        filters = []
        if status:
            filters.append(f"status=eq.{status}")
        if assignee:
            if assignee.lower() == 'unassigned':
                filters.append("assignee=is.null")
            else:
                filters.append(f"assignee=eq.{assignee}")
        if updated_since:
            filters.append(f"updated_at=gte.{updated_since}")
        if q:
            # PostgREST OR syntax across a few searchable text columns
            safe_q = q.replace(',', ' ').replace(')', ' ')
            filters.append(f"or=(subject.ilike.*{safe_q}*,user_email.ilike.*{safe_q}*,user_name.ilike.*{safe_q}*)")

        query = '&'.join(filters)
        url = (
            f"{SUPABASE_URL}/rest/v1/support_tickets?select=*&order=updated_at.desc"
            f"&limit={limit + 1}&offset={cursor}"
        )
        if query:
            url += f"&{query}"

        resp = requests.get(url, headers=_read_headers(), timeout=10)
        if resp.status_code not in (200, 206):
            return _error('server_error', f'Database read failed: {resp.text[:200]}', 500)

        rows = resp.json()
        has_more = len(rows) > limit
        rows = rows[:limit]

        previews = ts.fetch_latest_previews([r['id'] for r in rows])
        items = [
            ts.ticket_row_to_shape(r, preview=previews.get(str(r['id']), r.get('message', '')))
            for r in rows
        ]

        body = {'items': items}
        if has_more:
            body['next_cursor'] = str(cursor + limit)
        return jsonify(body), 200

    except Exception as e:
        traceback.print_exc()
        return _error('server_error', str(e), 500)


# ─────────────────────────────────────────────────────────────────────────
# GET /tickets/{id}
# ─────────────────────────────────────────────────────────────────────────
@nexus_support_bp.route('/tickets/<ticket_id>', methods=['GET'])
@require_nexus_key()
def get_ticket(ticket_id):
    try:
        ticket_row = _get_ticket_row(ticket_id)
        if not ticket_row:
            return _error('not_found', f'Ticket {ticket_id} not found', 404)

        shape = ts.ticket_row_to_shape(ticket_row)
        shape['messages'] = ts.fetch_ticket_thread(ticket_row)
        return jsonify(shape), 200

    except Exception as e:
        traceback.print_exc()
        return _error('server_error', str(e), 500)


# ─────────────────────────────────────────────────────────────────────────
# POST /tickets/{id}/messages
# ─────────────────────────────────────────────────────────────────────────
@nexus_support_bp.route('/tickets/<ticket_id>/messages', methods=['POST'])
@require_nexus_key()
def post_ticket_message(ticket_id):
    endpoint = f"POST /tickets/{ticket_id}/messages"
    idem_key = request.headers.get('Idempotency-Key')

    cached = ts.get_idempotent_response(g.nexus_key_id, idem_key, endpoint) if idem_key else None
    if cached:
        status_code, body = cached
        return jsonify(body), status_code

    try:
        body = request.get_json(silent=True) or {}
        message_type = (body.get('type') or 'reply').strip()
        body_text = (body.get('body_text') or '').strip()

        if message_type not in VALID_MESSAGE_TYPES:
            return _error('bad_request', f"type must be one of {sorted(VALID_MESSAGE_TYPES)}", 400)
        if not body_text:
            return _error('bad_request', 'body_text is required', 400)

        ticket_row = _get_ticket_row(ticket_id)
        if not ticket_row:
            return _error('not_found', f'Ticket {ticket_id} not found', 404)

        author = body.get('author') or f"Nexus ({g.nexus_agent})"

        if message_type == 'reply':
            email_result = ts.send_reply_email(ticket_row, body_text, author)
            if not email_result['success']:
                resp, status = _error('server_error', f"Failed to send reply email: {email_result['error']}", 502)
                return resp, status

        insert_resp = requests.post(
            f"{SUPABASE_URL}/rest/v1/support_ticket_replies",
            json={
                'ticket_row_id': str(ticket_id),
                'ticket_id': ticket_row.get('ticket_id') or str(ticket_id),
                'admin_name': author,
                'message': body_text,
                'message_type': message_type,
                'created_at': datetime.now(timezone.utc).isoformat(),
            },
            headers=_headers(),
            timeout=10,
        )
        if insert_resp.status_code not in (200, 201):
            return _error('server_error', f'Failed to store message: {insert_resp.text[:200]}', 500)

        created = insert_resp.json()
        new_row = created[0] if isinstance(created, list) else created

        ts.touch_ticket_updated(ticket_id)

        message_shape = ts.reply_row_to_message_shape(new_row)

        enqueue_webhook('message.created', new_row['id'], {'ticket_id': str(ticket_id)})

        if idem_key:
            ts.store_idempotent_response(g.nexus_key_id, idem_key, endpoint, 201, message_shape)

        return jsonify(message_shape), 201

    except Exception as e:
        traceback.print_exc()
        return _error('server_error', str(e), 500)


# ─────────────────────────────────────────────────────────────────────────
# PATCH /tickets/{id}
# ─────────────────────────────────────────────────────────────────────────
@nexus_support_bp.route('/tickets/<ticket_id>', methods=['PATCH'])
@require_nexus_key()
def patch_ticket(ticket_id):
    endpoint = f"PATCH /tickets/{ticket_id}"
    idem_key = request.headers.get('Idempotency-Key')

    cached = ts.get_idempotent_response(g.nexus_key_id, idem_key, endpoint) if idem_key else None
    if cached:
        status_code, body = cached
        return jsonify(body), status_code

    try:
        body = request.get_json(silent=True) or {}
        update = {}

        if 'status' in body:
            if body['status'] not in VALID_STATUSES:
                return _error('bad_request', f"status must be one of {sorted(VALID_STATUSES)}", 400)
            update['status'] = body['status']
        if 'priority' in body:
            if body['priority'] not in VALID_PRIORITIES:
                return _error('bad_request', f"priority must be one of {sorted(VALID_PRIORITIES)}", 400)
            update['priority'] = body['priority']
        if 'assignee' in body:
            update['assignee'] = body['assignee']  # may be None to unassign

        if not update:
            return _error('bad_request', 'At least one of status, priority, assignee is required', 400)

        ticket_row = _get_ticket_row(ticket_id)
        if not ticket_row:
            return _error('not_found', f'Ticket {ticket_id} not found', 404)

        patch_resp = requests.patch(
            f"{SUPABASE_URL}/rest/v1/support_tickets?id=eq.{ticket_id}",
            json=update,
            headers=_headers(),
            timeout=10,
        )
        if patch_resp.status_code not in (200, 204):
            return _error('server_error', f'Failed to update ticket: {patch_resp.text[:200]}', 500)

        updated_row = _get_ticket_row(ticket_id) or {**ticket_row, **update}
        shape = ts.ticket_row_to_shape(updated_row)

        enqueue_webhook('ticket.updated', ticket_id, {'changed': list(update.keys())})

        if idem_key:
            ts.store_idempotent_response(g.nexus_key_id, idem_key, endpoint, 200, shape)

        return jsonify(shape), 200

    except Exception as e:
        traceback.print_exc()
        return _error('server_error', str(e), 500)


# ─────────────────────────────────────────────────────────────────────────
# GET /users/{id}
# ─────────────────────────────────────────────────────────────────────────
@nexus_support_bp.route('/users/<user_id>', methods=['GET'])
@require_nexus_key()
def get_user(user_id):
    try:
        resp = requests.get(
            f"{SUPABASE_URL}/rest/v1/users?id=eq.{user_id}&select=*",
            headers=_read_headers(),
            timeout=8,
        )
        if resp.status_code not in (200, 206) or not resp.json():
            return _error('not_found', f'User {user_id} not found', 404)

        return jsonify(ts.user_row_to_shape(resp.json()[0], enrich=True)), 200

    except Exception as e:
        traceback.print_exc()
        return _error('server_error', str(e), 500)


# ─────────────────────────────────────────────────────────────────────────
# GET /users?email=...  or  ?q=...
# ─────────────────────────────────────────────────────────────────────────
@nexus_support_bp.route('/users', methods=['GET'])
@require_nexus_key()
def find_users():
    try:
        email = request.args.get('email', '').strip()
        q = request.args.get('q', '').strip()
        limit = min(int(request.args.get('limit', DEFAULT_PAGE_SIZE) or DEFAULT_PAGE_SIZE), MAX_PAGE_SIZE)

        if not email and not q:
            return _error('bad_request', 'email or q is required', 400)

        if email:
            url = f"{SUPABASE_URL}/rest/v1/users?email=ilike.{email}&select=*&limit={limit}"
        else:
            safe_q = q.replace(',', ' ').replace(')', ' ')
            url = (
                f"{SUPABASE_URL}/rest/v1/users"
                f"?or=(email.ilike.*{safe_q}*,first_name.ilike.*{safe_q}*,last_name.ilike.*{safe_q}*)"
                f"&select=*&limit={limit}"
            )

        resp = requests.get(url, headers=_read_headers(), timeout=10)
        if resp.status_code not in (200, 206):
            return _error('server_error', f'Database read failed: {resp.text[:200]}', 500)

        # Skip the extra plan/last_active_at lookups on the list endpoint —
        # keeps "answer in under 2 seconds" (spec section 6) even for a
        # broad q= search; GET /users/{id} returns the fully enriched shape.
        items = [ts.user_row_to_shape(r, enrich=False) for r in resp.json()]
        return jsonify({'items': items}), 200

    except Exception as e:
        traceback.print_exc()
        return _error('server_error', str(e), 500)


# ─────────────────────────────────────────────────────────────────────────
# GET /users/{id}/tickets
# ─────────────────────────────────────────────────────────────────────────
@nexus_support_bp.route('/users/<user_id>/tickets', methods=['GET'])
@require_nexus_key()
def get_user_tickets(user_id):
    try:
        user_resp = requests.get(
            f"{SUPABASE_URL}/rest/v1/users?id=eq.{user_id}&select=id,email",
            headers=_read_headers(),
            timeout=8,
        )
        if user_resp.status_code not in (200, 206) or not user_resp.json():
            return _error('not_found', f'User {user_id} not found', 404)

        user_email = user_resp.json()[0].get('email', '')

        # Tickets created before this migration never had user_id set, so
        # match on BOTH user_id (new tickets) and user_email (legacy +
        # guest-raised tickets) and de-duplicate by id.
        filters = f"user_id.eq.{user_id}"
        if user_email:
            filters += f",user_email.eq.{user_email}"

        resp = requests.get(
            f"{SUPABASE_URL}/rest/v1/support_tickets?or=({filters})&select=*&order=updated_at.desc",
            headers=_read_headers(),
            timeout=10,
        )
        if resp.status_code not in (200, 206):
            return _error('server_error', f'Database read failed: {resp.text[:200]}', 500)

        rows = resp.json()
        previews = ts.fetch_latest_previews([r['id'] for r in rows])
        items = [ts.ticket_row_to_shape(r, preview=previews.get(str(r['id']), r.get('message', ''))) for r in rows]
        return jsonify({'items': items}), 200

    except Exception as e:
        traceback.print_exc()
        return _error('server_error', str(e), 500)


# ─────────────────────────────────────────────────────────────────────────
# OPTIONAL: POST /users/{id}/actions
# ─────────────────────────────────────────────────────────────────────────
@nexus_support_bp.route('/users/<user_id>/actions', methods=['POST'])
@require_nexus_key()
def user_actions(user_id):
    try:
        body = request.get_json(silent=True) or {}
        action = body.get('action')

        user_resp = requests.get(
            f"{SUPABASE_URL}/rest/v1/users?id=eq.{user_id}&select=id,email",
            headers=_read_headers(),
            timeout=8,
        )
        if user_resp.status_code not in (200, 206) or not user_resp.json():
            return _error('not_found', f'User {user_id} not found', 404)
        email = user_resp.json()[0].get('email')

        if action == 'send_password_reset':
            from routes.auth import _send_reset_code_email
            ok, err = _send_reset_code_email(email)
            if not ok:
                return _error('server_error', err or 'Failed to send reset email', 500)
            return jsonify({'success': True, 'action': action}), 200

        if action == 'resend_verification':
            # Not implemented: this app's signup flow doesn't currently expose
            # a safe server-side "resend confirmation" call distinct from
            # Supabase's own auth email templates. Reporting this honestly
            # rather than guessing at an unverified endpoint.
            return _error('not_implemented', "'resend_verification' is not available on this app yet", 501)

        return _error('bad_request', f"Unknown action '{action}'", 400)

    except Exception as e:
        traceback.print_exc()
        return _error('server_error', str(e), 500)


# ─────────────────────────────────────────────────────────────────────────
# OPTIONAL: GET /users/{id}/activity
# ─────────────────────────────────────────────────────────────────────────
@nexus_support_bp.route('/users/<user_id>/activity', methods=['GET'])
@require_nexus_key()
def user_activity(user_id):
    try:
        limit = min(int(request.args.get('limit', 50) or 50), 200)
        resp = requests.get(
            f"{SUPABASE_URL}/rest/v1/user_activity"
            f"?user_id=eq.{user_id}&select=event_type,event_timestamp,metadata"
            f"&order=event_timestamp.desc&limit={limit}",
            headers=_read_headers(),
            timeout=10,
        )
        if resp.status_code not in (200, 206):
            return _error('server_error', f'Database read failed: {resp.text[:200]}', 500)

        items = [
            {
                'event_type': r.get('event_type'),
                'timestamp': r.get('event_timestamp'),
                'metadata': r.get('metadata') or {},
            }
            for r in resp.json()
        ]
        return jsonify({'items': items}), 200

    except Exception as e:
        traceback.print_exc()
        return _error('server_error', str(e), 500)