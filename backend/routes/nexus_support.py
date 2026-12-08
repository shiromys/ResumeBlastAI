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
from datetime import datetime, timedelta, timezone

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

# ✅ NEW (Nexus spec v2): section 7 — "return at most the last 12 months"
# for both billing and activity history. Applied as a hard cap even when
# the caller sends no `since` at all, not just an optional filter.
HISTORY_MAX_LOOKBACK_DAYS = 365

# ✅ NEW (Nexus spec v2, section 4): maps this app's real user_activity
# event_type values (confirmed against the live table — see note below)
# to the spec's required `type` enum plus a human-readable summary.
# Unknown/future event_types fall back to ('other', <event_type>) rather
# than erroring, so a new event type this app starts logging later never
# breaks the Nexus call — it just shows up as "other" until this map is
# updated.
VALID_ACTIVITY_TYPES = {
    'signup', 'sign_in', 'sign_in_failed', 'action', 'error',
    'plan_change', 'payment', 'ticket', 'other',
}
_ACTIVITY_TYPE_MAP = {
    'signup':                 ('signup', 'Signed up'),
    'login':                  ('sign_in', 'Logged in'),
    'resume_upload':          ('action', 'Uploaded a resume'),
    'resume_analysis':        ('action', 'Ran resume analysis'),
    'blast_initiated':        ('action', 'Started a blast campaign'),
    'blast_completed':        ('action', 'Blast campaign completed'),
    'blast_failed':           ('error', 'Blast campaign failed'),
    'payment_initiated':      ('payment', 'Started checkout'),
    'payment_completed':      ('payment', 'Payment completed'),
    'payment_failed':         ('payment', 'Payment failed'),
    'payment_success_viewed': ('other', 'Viewed payment success confirmation'),
    'payment_success_ui':     ('other', 'Viewed payment success confirmation'),
}
_ACTIVITY_OUTCOME_SUCCESS = {'signup', 'login', 'resume_upload', 'resume_analysis', 'blast_completed', 'payment_completed'}


def _activity_outcome(event_type):
    if 'failed' in event_type:
        return 'failed'
    if event_type in _ACTIVITY_OUTCOME_SUCCESS:
        return 'success'
    return None


def _activity_area(event_type):
    if event_type.startswith('blast'):
        return 'campaign'
    if event_type.startswith('payment'):
        return 'billing'
    if event_type in ('resume_upload', 'resume_analysis'):
        return 'resume'
    return None


def _activity_row_to_shape(row):
    event_type = row.get('event_type') or ''
    spec_type, summary = _ACTIVITY_TYPE_MAP.get(event_type, ('other', event_type.replace('_', ' ').capitalize() or 'Activity'))
    return {
        'id': str(row.get('id')) if row.get('id') is not None else None,
        'type': spec_type,
        'occurred_at': row.get('event_timestamp'),  # Supabase already returns ISO 8601 UTC
        'summary': summary,
        'area': _activity_area(event_type),
        'outcome': _activity_outcome(event_type),
        # Not tracked in this app's user_activity table today (confirmed by
        # sampling live data) — left null rather than fabricated. Spec marks
        # both fields optional for exactly this case.
        'device': None,
        'country': None,
    }


# ✅ NEW (Nexus spec v2, section 4): this app has no payment-failure-reason
# column anywhere (confirmed — payments only stores status/amount/currency/
# plan_name, no decline_code), so failure_reason is always left null rather
# than guessing at a value Stripe never actually told this app.
_BILLING_STATUS_MAP = {
    'completed': ('payment_succeeded', 'paid'),
    'refunded':  ('refunded', 'refunded'),
    'failed':    ('payment_failed', 'failed'),
    'error':     ('payment_failed', 'failed'),
    'canceled':  ('payment_failed', 'failed'),
    'cancelled': ('payment_failed', 'failed'),
}
VALID_BILLING_EVENT_TYPES = {
    'invoice_created', 'payment_succeeded', 'payment_failed',
    'refunded', 'plan_changed', 'subscription_cancelled',
}

# ✅ NEW (Nexus spec v3, section 9): this app's own, non-universal data
# about a user — described once here and reused by both GET /manifest
# (just the id/title/layout) and GET /users/{id}/sections (the id/title/
# layout plus each section's actual data). Deliberately only surfaces
# account/usage facts, never resume content or uploaded files (spec rule:
# "describe the user's account, not content they created").
NEXUS_SECTIONS = [
    {'id': 'usage', 'title': 'Usage', 'layout': 'summary'},
    {'id': 'campaigns', 'title': 'Blast Campaigns', 'layout': 'table'},
]

# blast_campaigns.status values actually used by this app (confirmed via
# grep across payment_webhook.py, drip_scheduler.py, admin.py) mapped to
# the spec's row-coloring enum. Anything unrecognized falls back to
# 'info' rather than guessing.
_CAMPAIGN_ROW_STATUS = {
    'completed': 'ok',
    'active': 'info',
    'cancelled': 'warning',
    'failed': 'error',
}


def _clamp_since(since: str) -> str:
    """Enforces the 12-month hard cap (spec section 7) by comparing actual
    parsed datetimes, not raw strings — two equally-valid ISO 8601 values
    (trailing 'Z' vs '+00:00', with/without microseconds) don't always sort
    the same way as plain strings, so this parses both sides before
    deciding which is more restrictive."""
    cutoff_dt = datetime.now(timezone.utc) - timedelta(days=HISTORY_MAX_LOOKBACK_DAYS)
    if since:
        try:
            since_dt = datetime.fromisoformat(since.replace('Z', '+00:00'))
            if since_dt > cutoff_dt:
                return since
        except ValueError:
            pass  # malformed `since` — fall through to the cutoff
    return cutoff_dt.isoformat()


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
    return jsonify({
        'status': 'ok',
        'time': datetime.now(timezone.utc).isoformat(),
        # ✅ NEW (Nexus spec v2, section 3): which optional parts this app
        # offers, so the Nexus shows/hides the billing and activity
        # sections per app instead of guessing or hard-coding per-app rules.
        'capabilities': {
            'billing': True,
            'activity': True,
            # send_password_reset works; resend_verification deliberately
            # 501s per-call (see POST /users/{id}/actions below) rather
            # than the whole capability being false — the capability flag
            # just means "this app implements the actions endpoint".
            'actions': True,
            # ✅ NEW (Nexus spec v3, section 3): GET /users/{id}/sections
            # is implemented — see NEXUS_SECTIONS below and GET /manifest.
            'sections': True,
        },
    }), 200


# ─────────────────────────────────────────────────────────────────────────
# GET /status — spec v3 section 9, "Recommended" (not required). Also
# intentionally NOT key-protected, same reasoning as /health: it's a
# monitoring endpoint, not a data endpoint, and the spec's own example
# shape carries no user or app-internal data to protect.
#
# This app has no outage-detection system of its own today, so rather than
# fabricate a state it can't actually measure, this honestly reports
# "operational" always — same as how /health has never done a deep
# dependency check. If that changes (e.g. a real status page gets built),
# `status_page_url` in GET /manifest is the place to point at it instead.
# ─────────────────────────────────────────────────────────────────────────
@nexus_support_bp.route('/status', methods=['GET'])
def status():
    return jsonify({
        'state': 'operational',
        'message': '',
        'updated_at': datetime.now(timezone.utc).isoformat(),
    }), 200


# ─────────────────────────────────────────────────────────────────────────
# GET /manifest — spec v3 section 9 (new, required). Describes the app
# itself so the Nexus can draw its UI generically, with no per-app
# special-casing on the Nexus side.
# ─────────────────────────────────────────────────────────────────────────
@nexus_support_bp.route('/manifest', methods=['GET'])
@require_nexus_key()
def manifest():
    frontend_url = os.getenv('FRONTEND_URL', 'https://www.resumeblast.ai').rstrip('/')
    return jsonify({
        'app_name': 'ResumeBlast.ai',
        # Candidates upload a resume and ResumeBlast sends ("blasts") it to
        # recruiters to help them get hired — closer to "hiring" than a
        # generic "documents" tool.
        'category': 'hiring',
        'user_label': 'candidate',
        'spec_version': '3',
        'capabilities': {
            'billing': True,
            'activity': True,
            'actions': True,
            'sections': True,
        },
        'sections': [
            {'id': s['id'], 'title': s['title'], 'layout': s['layout']}
            for s in NEXUS_SECTIONS
        ],
        'ticket_categories': [],  # this app's ticket form has no category field today
        'admin_url': f"{frontend_url}/admin",
        'status_page_url': None,  # no public status page exists; GET /status covers this instead
    }), 200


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
# GET /users/{id}/activity — REQUIRED as of Nexus spec v2 (was optional).
# Shape rewritten to match spec section 4 exactly (id/type/occurred_at/
# summary/area/outcome/device/country), with since/until/type filters,
# cursor pagination, and the 12-month lookback cap (section 7). Scoped to
# activity:read, not support — an admin can issue a key limited to just
# this + billing without granting ticket access, per section 2.
# ─────────────────────────────────────────────────────────────────────────
@nexus_support_bp.route('/users/<user_id>/activity', methods=['GET'])
@require_nexus_key(scope='activity:read')
def user_activity(user_id):
    try:
        user_resp = requests.get(
            f"{SUPABASE_URL}/rest/v1/users?id=eq.{user_id}&select=id",
            headers=_read_headers(),
            timeout=8,
        )
        if user_resp.status_code not in (200, 206) or not user_resp.json():
            return _error('not_found', f'User {user_id} not found', 404)

        since = request.args.get('since')
        until = request.args.get('until')
        req_type = request.args.get('type')
        limit = min(int(request.args.get('limit', DEFAULT_PAGE_SIZE) or DEFAULT_PAGE_SIZE), MAX_PAGE_SIZE)
        cursor = int(request.args.get('cursor', 0) or 0)

        if req_type and req_type not in VALID_ACTIVITY_TYPES:
            return _error('bad_request', f"type must be one of {sorted(VALID_ACTIVITY_TYPES)}", 400)

        effective_since = _clamp_since(since)

        filters = [f"user_id=eq.{user_id}", f"event_timestamp=gte.{effective_since}"]
        if until:
            filters.append(f"event_timestamp=lte.{until}")
        if req_type:
            # One spec `type` can map from several real event_type values
            # (e.g. type=payment covers payment_initiated/completed/failed) —
            # translate it to the matching event_type set before filtering.
            matching = [k for k, (t, _) in _ACTIVITY_TYPE_MAP.items() if t == req_type]
            if not matching:
                return jsonify({'items': []}), 200
            filters.append(f"event_type=in.({','.join(matching)})")

        resp = requests.get(
            f"{SUPABASE_URL}/rest/v1/user_activity?select=id,event_type,event_timestamp,metadata"
            f"&order=event_timestamp.desc&limit={limit + 1}&offset={cursor}&{'&'.join(filters)}",
            headers=_read_headers(),
            timeout=10,
        )
        if resp.status_code not in (200, 206):
            return _error('server_error', f'Database read failed: {resp.text[:200]}', 500)

        rows = resp.json()
        has_more = len(rows) > limit
        items = [_activity_row_to_shape(r) for r in rows[:limit]]

        body = {'items': items}
        if has_more:
            body['next_cursor'] = str(cursor + limit)
        return jsonify(body), 200

    except Exception as e:
        traceback.print_exc()
        return _error('server_error', str(e), 500)


# ─────────────────────────────────────────────────────────────────────────
# GET /users/{id}/billing — NEW (Nexus spec v2, section 3). Scoped to
# billing:read. ResumeBlast.ai sells one-time campaign purchases, not
# recurring subscriptions, so there is no renewal date or running
# balance — plan_status "none" and billing_period "one_time" are both
# explicitly valid spec values for exactly this case (confirmed with the
# product owner before building this).
# ─────────────────────────────────────────────────────────────────────────
@nexus_support_bp.route('/users/<user_id>/billing', methods=['GET'])
@require_nexus_key(scope='billing:read')
def get_user_billing(user_id):
    try:
        user_resp = requests.get(
            f"{SUPABASE_URL}/rest/v1/users?id=eq.{user_id}&select=id",
            headers=_read_headers(),
            timeout=8,
        )
        if user_resp.status_code not in (200, 206) or not user_resp.json():
            return _error('not_found', f'User {user_id} not found', 404)

        plan = None
        camp_resp = requests.get(
            f"{SUPABASE_URL}/rest/v1/blast_campaigns"
            f"?user_id=eq.{user_id}&select=plan_name&order=created_at.desc&limit=1",
            headers=_read_headers(),
            timeout=8,
        )
        if camp_resp.status_code in (200, 206) and camp_resp.json():
            plan = camp_resp.json()[0].get('plan_name')

        currency = 'usd'
        has_payment = False
        pay_resp = requests.get(
            f"{SUPABASE_URL}/rest/v1/payments"
            f"?user_id=eq.{user_id}&status=eq.completed&select=currency"
            f"&order=completed_at.desc&limit=1",
            headers=_read_headers(),
            timeout=8,
        )
        if pay_resp.status_code in (200, 206) and pay_resp.json():
            has_payment = True
            currency = (pay_resp.json()[0].get('currency') or 'usd').lower()

        frontend_url = os.getenv('FRONTEND_URL', 'https://www.resumeblast.ai').rstrip('/')

        return jsonify({
            'user_id': str(user_id),
            'plan': plan or 'free',
            'plan_status': 'none',
            'billing_period': 'one_time',
            'next_renewal_at': None,
            'current_period_end': None,
            'amount_due': '0.00',
            'currency': currency,
            'payment_method_type': 'card' if has_payment else 'none',
            'billing_admin_url': f"{frontend_url}/admin",
        }), 200

    except Exception as e:
        traceback.print_exc()
        return _error('server_error', str(e), 500)


# ─────────────────────────────────────────────────────────────────────────
# GET /users/{id}/billing/events — NEW (Nexus spec v2, section 3). Scoped
# to billing:read. Sourced from the existing `payments` table — one row
# per campaign purchase attempt. 'initiated' (never-completed checkout)
# rows are intentionally skipped: spec section 4 says "return only events
# that help support answer a question," and an abandoned checkout isn't
# a billing event worth surfacing.
# ─────────────────────────────────────────────────────────────────────────
@nexus_support_bp.route('/users/<user_id>/billing/events', methods=['GET'])
@require_nexus_key(scope='billing:read')
def get_user_billing_events(user_id):
    try:
        user_resp = requests.get(
            f"{SUPABASE_URL}/rest/v1/users?id=eq.{user_id}&select=id",
            headers=_read_headers(),
            timeout=8,
        )
        if user_resp.status_code not in (200, 206) or not user_resp.json():
            return _error('not_found', f'User {user_id} not found', 404)

        since = request.args.get('since')
        until = request.args.get('until')
        req_type = request.args.get('type')
        limit = min(int(request.args.get('limit', DEFAULT_PAGE_SIZE) or DEFAULT_PAGE_SIZE), MAX_PAGE_SIZE)
        cursor = int(request.args.get('cursor', 0) or 0)

        if req_type and req_type not in VALID_BILLING_EVENT_TYPES:
            return _error('bad_request', f"type must be one of {sorted(VALID_BILLING_EVENT_TYPES)}", 400)

        effective_since = _clamp_since(since)

        filters = [f"user_id=eq.{user_id}", f"completed_at=gte.{effective_since}"]
        if until:
            filters.append(f"completed_at=lte.{until}")

        resp = requests.get(
            f"{SUPABASE_URL}/rest/v1/payments?select=*&order=completed_at.desc.nullslast"
            f"&limit={limit + 1}&offset={cursor}&{'&'.join(filters)}",
            headers=_read_headers(),
            timeout=10,
        )
        if resp.status_code not in (200, 206):
            return _error('server_error', f'Database read failed: {resp.text[:200]}', 500)

        rows = resp.json()
        has_more = len(rows) > limit
        items = []
        for r in rows[:limit]:
            mapped = _BILLING_STATUS_MAP.get((r.get('status') or '').lower())
            if not mapped:
                continue  # e.g. 'initiated' — not a real billing event yet
            spec_type, spec_status = mapped
            if req_type and spec_type != req_type:
                continue
            amount_cents = r.get('refund_amount') if spec_type == 'refunded' else r.get('amount')
            plan_name = r.get('plan_name') or 'Campaign'
            items.append({
                'id': str(r.get('id')),
                'type': spec_type,
                'occurred_at': r.get('completed_at') or r.get('initiated_at'),
                'amount': f"{(amount_cents or 0) / 100:.2f}",
                'currency': (r.get('currency') or 'usd').lower(),
                'status': spec_status,
                'invoice_number': None,  # this app doesn't mint invoice numbers
                'description': f"{plan_name} plan, one-time" + (' (refunded)' if spec_type == 'refunded' else ''),
                'failure_reason': None,  # Stripe decline reason isn't captured anywhere in this app today
            })

        body = {'items': items}
        if has_more:
            body['next_cursor'] = str(cursor + limit)
        return jsonify(body), 200

    except Exception as e:
        traceback.print_exc()
        return _error('server_error', str(e), 500)


# ─────────────────────────────────────────────────────────────────────────
# GET /users/{id}/sections — NEW (Nexus spec v3, section 9). This app's own
# data about the user, beyond the universal billing/activity shapes:
# resume/campaign usage. No dedicated scope exists for this in the spec
# (only support/billing:read/activity:read are defined), so this is gated
# like every other basic account-data call — default scope 'support'.
# ─────────────────────────────────────────────────────────────────────────
@nexus_support_bp.route('/users/<user_id>/sections', methods=['GET'])
@require_nexus_key()
def get_user_sections(user_id):
    try:
        user_resp = requests.get(
            f"{SUPABASE_URL}/rest/v1/users?id=eq.{user_id}&select=id",
            headers=_read_headers(),
            timeout=8,
        )
        if user_resp.status_code not in (200, 206) or not user_resp.json():
            return _error('not_found', f'User {user_id} not found', 404)

        resumes_resp = requests.get(
            f"{SUPABASE_URL}/rest/v1/resumes?user_id=eq.{user_id}&select=id",
            headers=_read_headers(),
            timeout=8,
        )
        resumes_count = len(resumes_resp.json()) if resumes_resp.status_code in (200, 206) else 0

        camp_resp = requests.get(
            f"{SUPABASE_URL}/rest/v1/blast_campaigns"
            f"?user_id=eq.{user_id}&select=plan_name,status,created_at"
            f"&order=created_at.desc&limit=50",
            headers=_read_headers(),
            timeout=8,
        )
        campaigns = camp_resp.json() if camp_resp.status_code in (200, 206) else []
        completed_count = sum(1 for c in campaigns if (c.get('status') or '').lower() == 'completed')

        usage_section = {
            'id': 'usage',
            'title': 'Usage',
            'layout': 'summary',
            'data': {
                'items': [
                    {'label': 'Resumes uploaded', 'value': str(resumes_count)},
                    {'label': 'Blast campaigns', 'value': str(len(campaigns))},
                    {'label': 'Campaigns completed', 'value': str(completed_count)},
                ],
            },
        }

        campaigns_section = {
            'id': 'campaigns',
            'title': 'Blast Campaigns',
            'layout': 'table',
            'data': {
                'columns': [
                    {'key': 'plan_name', 'label': 'Plan'},
                    {'key': 'campaign_status', 'label': 'Status'},
                    {'key': 'created_at', 'label': 'Started'},
                ],
                'rows': [
                    {
                        'plan_name': c.get('plan_name') or 'Campaign',
                        'campaign_status': c.get('status') or 'unknown',
                        'created_at': c.get('created_at'),
                        'status': _CAMPAIGN_ROW_STATUS.get((c.get('status') or '').lower(), 'info'),
                    }
                    for c in campaigns
                ],
            },
        }

        return jsonify({'items': [usage_section, campaigns_section]}), 200

    except Exception as e:
        traceback.print_exc()
        return _error('server_error', str(e), 500)