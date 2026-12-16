# backend/routes/recruiter_campaign.py
"""
Public (no-auth) endpoints behind the standalone, email-only recruiter
confirmation page (https://www.resumeblast.ai/recruiter/confirm/<token>).

The admin-only pieces (seeding a batch of emails into tokenized links, and
checking click/submit status per batch) live in routes/admin.py instead of
here, so they automatically go through admin_bp's existing before_request
auth gate (see _require_admin_auth in admin.py) rather than needing their
own separate auth check.

Flow:
  1. Admin calls POST /api/admin/recruiter-campaign/seed (in admin.py) with
     the recruiter email list for a send. One row per email is created in
     `recruiter_campaign_links` with a unique, unguessable token, and the
     resulting confirm links are handed back to paste into whatever email
     platform/tool ends up being used (left out on purpose — sending
     platform + list segregation is a separate, not-yet-decided step).
  2. When a recruiter opens their link, the frontend calls GET on this
     blueprint once on page load — marks `clicked_at` (first time only).
  3. If they submit the form, the frontend calls POST here with their name,
     company, email and skills/requirement. IP address and user agent are
     captured server-side (never trusted from the client) as proof of
     consent, and a row is created in the existing app_registered_recruiters
     table (tagged source='campaign_confirmation') so it flows into the
     admin's existing review/approve screen exactly like a normal
     /employer-network signup does today.

New table required — run claude/recruiter-campaign-confirmation-schema.sql
against Supabase first:
  recruiter_campaign_links (
    id, token, email, batch_label,
    clicked_at, submitted_at,
    consent_ip, consent_user_agent, consent_text_version, confirmed_at,
    app_registered_recruiter_id, created_at
  )
Also assumes one additive column on the existing table:
  ALTER TABLE app_registered_recruiters ADD COLUMN source text;
"""

from flask import Blueprint, request, jsonify
import os
import requests
from datetime import datetime, timezone

recruiter_campaign_bp = Blueprint('recruiter_campaign', __name__)

SUPABASE_URL = os.getenv('SUPABASE_URL')
SUPABASE_KEY = os.getenv('SUPABASE_SERVICE_ROLE_KEY')

CONSENT_TEXT_VERSION = 'resume-usage-disclaimer-v1-2026-12'


def _get_headers():
    return {
        'apikey':        SUPABASE_KEY,
        'Authorization': f'Bearer {SUPABASE_KEY}',
        'Content-Type':  'application/json',
        'Prefer':        'return=representation',
    }


def _read_headers():
    return {
        'apikey':        SUPABASE_KEY,
        'Authorization': f'Bearer {SUPABASE_KEY}',
        'Accept':        'application/json',
    }


def _client_ip():
    forwarded = request.headers.get('X-Forwarded-For', '')
    if forwarded:
        return forwarded.split(',')[0].strip()
    return request.remote_addr or ''


def _split_skills(raw):
    if not raw:
        return []
    return [s.strip() for s in raw.replace(';', ',').split(',') if s.strip()]


@recruiter_campaign_bp.route('/api/recruiter-campaign/confirm/<string:token>', methods=['GET'])
def get_recruiter_campaign_link(token):
    """
    Called once when the confirmation page loads. Marks `clicked_at` the
    first time only, and returns just enough to prefill the page.
    """
    try:
        res = requests.get(
            f"{SUPABASE_URL}/rest/v1/recruiter_campaign_links?token=eq.{token}&select=*",
            headers=_read_headers(),
        )
        if res.status_code not in (200, 206) or not res.json():
            return jsonify({'success': False, 'error': 'Invalid or expired link'}), 404

        row = res.json()[0]

        if not row.get('clicked_at'):
            requests.patch(
                f"{SUPABASE_URL}/rest/v1/recruiter_campaign_links?token=eq.{token}",
                json={'clicked_at': datetime.now(timezone.utc).isoformat()},
                headers=_get_headers(),
            )

        return jsonify({
            'success': True,
            'email': row.get('email'),
            'already_submitted': bool(row.get('submitted_at')),
        }), 200
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


@recruiter_campaign_bp.route('/api/recruiter-campaign/confirm/<string:token>', methods=['POST'])
def submit_recruiter_campaign_link(token):
    """
    Body: { "name": "...", "company": "...", "email": "...", "skills": "...", "agreed": true }
    Idempotent — resubmitting the same token updates rather than duplicates.
    """
    try:
        data = request.json or {}
        name = (data.get('name') or '').strip()
        company = (data.get('company') or '').strip()
        email = (data.get('email') or '').strip()
        skills_raw = (data.get('skills') or '').strip()
        agreed = bool(data.get('agreed'))

        if not name or not email or not agreed:
            return jsonify({'success': False, 'error': 'name, email and agreed are required'}), 400

        res = requests.get(
            f"{SUPABASE_URL}/rest/v1/recruiter_campaign_links?token=eq.{token}&select=*",
            headers=_read_headers(),
        )
        if res.status_code not in (200, 206) or not res.json():
            return jsonify({'success': False, 'error': 'Invalid or expired link'}), 404

        row = res.json()[0]
        now = datetime.now(timezone.utc).isoformat()

        if row.get('submitted_at') and row.get('app_registered_recruiter_id'):
            return jsonify({'success': True, 'already_submitted': True}), 200

        app_recruiter_payload = {
            'recruiter_name': name,
            'company_name': company,
            'email': email,
            'primary_skills': _split_skills(skills_raw),
            'additional_skills': [],
            'source': 'campaign_confirmation',
        }
        insert_res = requests.post(
            f"{SUPABASE_URL}/rest/v1/app_registered_recruiters",
            json=app_recruiter_payload,
            headers=_get_headers(),
        )
        if insert_res.status_code not in (200, 201):
            return jsonify({'success': False, 'error': f'Failed to save registration: {insert_res.text}'}), 500

        new_recruiter = insert_res.json()[0]

        requests.patch(
            f"{SUPABASE_URL}/rest/v1/recruiter_campaign_links?token=eq.{token}",
            json={
                'submitted_at': now,
                'confirmed_at': now,
                'consent_ip': _client_ip(),
                'consent_user_agent': request.headers.get('User-Agent', ''),
                'consent_text_version': CONSENT_TEXT_VERSION,
                'app_registered_recruiter_id': new_recruiter.get('id'),
            },
            headers=_get_headers(),
        )

        return jsonify({'success': True}), 200
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500