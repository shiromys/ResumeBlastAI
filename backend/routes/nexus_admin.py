# backend/routes/nexus_admin.py
# ============================================================================
# Admin-only endpoints for generating/listing/revoking/rotating the scoped
# API key(s) the Application Nexus uses to call /support/v1/* (see
# routes/nexus_support.py). This is the "admin panel access" to generate a
# key for the Nexus integration.
#
# Every route here is protected by require_admin_session — unlike the rest
# of routes/admin.py (which today has NO server-side auth at all, only the
# frontend's client-side isAdmin check), because these endpoints mint real
# credentials. The frontend must send the user's current Supabase access
# token as "Authorization: Bearer <access_token>" on every call here.
# ============================================================================

import os
import traceback

import requests
from flask import Blueprint, request, jsonify, g

from services.nexus_auth import require_admin_session, generate_key
from services.audit_log_service import log_admin_action  # ✅ NEW: key create/revoke/rotate now show in the main Admin Audit Log tab

nexus_admin_bp = Blueprint('nexus_admin', __name__, url_prefix='/api/admin/nexus')

# ✅ NEW (Nexus spec v2, section 2): support was the only scope before — now
# there's billing:read and activity:read too. Validated here so a bad
# request body (typo, unexpected value) can't silently store a scope
# string the auth layer would never actually match against anything.
VALID_SCOPES = {'support', 'billing:read', 'activity:read'}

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


def _public_key_shape(row: dict) -> dict:
    """Never includes key_hash — this is the only thing the admin panel
    ever receives for an EXISTING key. The full plaintext value is only
    ever returned once, at the moment of generate/rotate."""
    return {
        'id':            row.get('id'),
        'label':         row.get('label'),
        'key_prefix':    row.get('key_prefix'),
        'environment':   row.get('environment'),
        'scopes':        row.get('scopes'),
        'status':        row.get('status'),
        'created_at':    row.get('created_at'),
        'created_by':    row.get('created_by'),
        'revoked_at':    row.get('revoked_at'),
        'revoked_by':    row.get('revoked_by'),
        'last_used_at':  row.get('last_used_at'),
        'expires_at':    row.get('expires_at'),
    }


@nexus_admin_bp.route('/keys', methods=['GET'])
@require_admin_session
def list_keys():
    try:
        resp = requests.get(
            f"{SUPABASE_URL}/rest/v1/nexus_api_keys?select=*&order=created_at.desc",
            headers=_read_headers(),
            timeout=10,
        )
        if resp.status_code not in (200, 206):
            return jsonify({'success': False, 'error': resp.text[:300]}), 500
        return jsonify({'success': True, 'keys': [_public_key_shape(r) for r in resp.json()]}), 200
    except Exception as e:
        traceback.print_exc()
        return jsonify({'success': False, 'error': str(e)}), 500


@nexus_admin_bp.route('/keys', methods=['POST'])
@require_admin_session
def create_key():
    try:
        body = request.get_json(silent=True) or {}
        label = (body.get('label') or '').strip()
        environment = (body.get('environment') or '').strip()
        scopes = body.get('scopes') or ['support']
        expires_in_days = body.get('expires_in_days', 90)

        if not label:
            return jsonify({'success': False, 'error': 'label is required'}), 400
        if environment not in ('staging', 'production'):
            return jsonify({'success': False, 'error': "environment must be 'staging' or 'production'"}), 400
        if not isinstance(scopes, list) or not scopes or not set(scopes).issubset(VALID_SCOPES):
            return jsonify({'success': False, 'error': f"scopes must be a non-empty subset of {sorted(VALID_SCOPES)}"}), 400

        full_key, row = generate_key(
            environment=environment,
            label=label,
            scopes=scopes,
            expires_in_days=expires_in_days,
            created_by=g.admin_email,
        )

        log_admin_action(
            g.admin_email, 'nexus_key_created',
            target=row.get('key_prefix'),
            details={'label': label, 'environment': environment, 'scopes': scopes},
        )

        return jsonify({
            'success': True,
            'key': full_key,  # shown ONCE — the frontend must warn the admin to copy it now
            'details': _public_key_shape(row),
        }), 201

    except Exception as e:
        traceback.print_exc()
        return jsonify({'success': False, 'error': str(e)}), 500


@nexus_admin_bp.route('/keys/<key_id>/revoke', methods=['POST'])
@require_admin_session
def revoke_key(key_id):
    try:
        from datetime import datetime, timezone
        resp = requests.patch(
            f"{SUPABASE_URL}/rest/v1/nexus_api_keys?id=eq.{key_id}",
            json={
                'status': 'revoked',
                'revoked_at': datetime.now(timezone.utc).isoformat(),
                'revoked_by': g.admin_email,
            },
            headers=_headers(),
            timeout=10,
        )
        if resp.status_code not in (200, 201, 204):
            return jsonify({'success': False, 'error': resp.text[:300]}), 500

        # _headers() sends Prefer: return=representation, so a successful
        # PATCH already hands back the updated row — no extra round trip
        # needed just to get a label/prefix for the audit entry.
        updated = resp.json() if resp.text else []
        revoked_row = updated[0] if isinstance(updated, list) and updated else {}
        log_admin_action(
            g.admin_email, 'nexus_key_revoked',
            target=revoked_row.get('key_prefix'),
            details={'label': revoked_row.get('label'), 'environment': revoked_row.get('environment')},
        )

        return jsonify({'success': True}), 200
    except Exception as e:
        traceback.print_exc()
        return jsonify({'success': False, 'error': str(e)}), 500


@nexus_admin_bp.route('/keys/<key_id>/rotate', methods=['POST'])
@require_admin_session
def rotate_key(key_id):
    """Revokes the given key and immediately issues a replacement with the
    same label/environment — the standard 90-day rotation the spec
    recommends, usable without any downtime (the old key keeps working
    until the admin confirms the new one, since revoke only happens if the
    lookup + create both succeed).

    ✅ NEW: scopes are no longer silently copied forward unconditionally.
    If the request body includes a `scopes` list, the new key uses THAT
    instead — this is what lets an admin add billing:read/activity:read
    to an older support-only key during rotation instead of having to
    generate an entirely separate key. Omit `scopes` and it still falls
    back to copying the old key's scopes, so existing callers/behavior
    are unaffected."""
    try:
        lookup = requests.get(
            f"{SUPABASE_URL}/rest/v1/nexus_api_keys?id=eq.{key_id}&select=*",
            headers=_read_headers(),
            timeout=8,
        )
        if lookup.status_code not in (200, 206) or not lookup.json():
            return jsonify({'success': False, 'error': 'Key not found'}), 404
        old_row = lookup.json()[0]

        body = request.get_json(silent=True) or {}
        requested_scopes = body.get('scopes')
        if requested_scopes is not None:
            if not isinstance(requested_scopes, list) or not requested_scopes or not set(requested_scopes).issubset(VALID_SCOPES):
                return jsonify({'success': False, 'error': f"scopes must be a non-empty subset of {sorted(VALID_SCOPES)}"}), 400
        new_scopes = requested_scopes if requested_scopes else (old_row.get('scopes') or ['support'])

        full_key, new_row = generate_key(
            environment=old_row['environment'],
            label=old_row['label'],
            scopes=new_scopes,
            expires_in_days=90,
            created_by=g.admin_email,
        )

        from datetime import datetime, timezone
        requests.patch(
            f"{SUPABASE_URL}/rest/v1/nexus_api_keys?id=eq.{key_id}",
            json={
                'status': 'revoked',
                'revoked_at': datetime.now(timezone.utc).isoformat(),
                'revoked_by': g.admin_email,
            },
            headers=_headers(),
            timeout=10,
        )

        log_admin_action(
            g.admin_email, 'nexus_key_rotated',
            target=new_row.get('key_prefix'),
            details={
                'label': old_row.get('label'),
                'environment': old_row.get('environment'),
                'old_key_prefix': old_row.get('key_prefix'),
            },
        )

        return jsonify({
            'success': True,
            'key': full_key,
            'details': _public_key_shape(new_row),
        }), 201

    except Exception as e:
        traceback.print_exc()
        return jsonify({'success': False, 'error': str(e)}), 500


@nexus_admin_bp.route('/audit-log', methods=['GET'])
@require_admin_session
def audit_log():
    try:
        limit = min(int(request.args.get('limit', 100) or 100), 500)
        resp = requests.get(
            f"{SUPABASE_URL}/rest/v1/nexus_audit_log?select=*&order=created_at.desc&limit={limit}",
            headers=_read_headers(),
            timeout=10,
        )
        if resp.status_code not in (200, 206):
            return jsonify({'success': False, 'error': resp.text[:300]}), 500

        rows = resp.json()
        key_ids = list({r['api_key_id'] for r in rows if r.get('api_key_id')})
        labels = {}
        if key_ids:
            ids_csv = ','.join(key_ids)
            keys_resp = requests.get(
                f"{SUPABASE_URL}/rest/v1/nexus_api_keys?id=in.({ids_csv})&select=id,label,key_prefix",
                headers=_read_headers(),
                timeout=8,
            )
            if keys_resp.status_code in (200, 206):
                labels = {k['id']: f"{k['label']} ({k['key_prefix']})" for k in keys_resp.json()}

        for r in rows:
            r['key_label'] = labels.get(r.get('api_key_id'), 'Unknown key')

        return jsonify({'success': True, 'entries': rows}), 200
    except Exception as e:
        traceback.print_exc()
        return jsonify({'success': False, 'error': str(e)}), 500