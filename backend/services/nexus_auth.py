# backend/services/nexus_auth.py
# ============================================================================
# Authentication for the Application Nexus integration.
#
# Two separate concerns live here:
#
#   1. Nexus API keys — scoped bearer tokens the Nexus uses to call
#      /support/v1/* (see routes/nexus_support.py). Validated by
#      require_nexus_key().
#
#   2. Admin session auth — verifies the calling browser is a logged-in,
#      is_admin Supabase user, for the key-management endpoints in
#      routes/nexus_admin.py (generate/revoke/rotate a Nexus key). NONE of
#      the rest of routes/admin.py has server-side auth today (only the
#      frontend's client-side isAdmin check gates the UI) — these are
#      deliberately held to a higher bar because they mint credentials
#      that grant access to real user data.
# ============================================================================

import os
import hmac
import time
import secrets
import hashlib
import threading
from functools import wraps
from datetime import datetime, timezone

import requests
from flask import request, jsonify, g, after_this_request

SUPABASE_URL = os.getenv('SUPABASE_URL')
SUPABASE_KEY = os.getenv('SUPABASE_SERVICE_ROLE_KEY')

RATE_LIMIT_PER_MINUTE = int(os.getenv('NEXUS_RATE_LIMIT_PER_MINUTE', '60'))


def _service_headers():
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


# ─────────────────────────────────────────────────────────────────────────
# Key generation / hashing
# ─────────────────────────────────────────────────────────────────────────

def _hash_key(raw_key: str) -> str:
    return hashlib.sha256(raw_key.encode('utf-8')).hexdigest()


def generate_key(environment: str, label: str, scopes=None, expires_in_days=90, created_by=None):
    """
    Generates a new Nexus API key. Returns the full plaintext key (shown to
    the admin exactly once — only its hash is ever stored) plus the record
    that was inserted into nexus_api_keys.

    Key format: nxs_<live|test>_<8 hex chars>_<43 url-safe chars of entropy>
      - "live"/"test" and the 8 hex chars make up key_prefix — safe to show
        in a list later so an admin can recognize *which* key is which.
      - Everything after that is the actual secret and is never persisted.
    """
    if environment not in ('staging', 'production'):
        raise ValueError("environment must be 'staging' or 'production'")

    scopes = scopes or ['support']
    env_tag = 'live' if environment == 'production' else 'test'
    key_id = secrets.token_hex(4)
    secret = secrets.token_urlsafe(32)

    full_key = f"nxs_{env_tag}_{key_id}_{secret}"
    key_prefix = f"nxs_{env_tag}_{key_id}"
    key_hash = _hash_key(full_key)

    expires_at = None
    if expires_in_days:
        from datetime import timedelta
        expires_at = (datetime.now(timezone.utc) + timedelta(days=int(expires_in_days))).isoformat()

    record = {
        'label': label,
        'key_prefix': key_prefix,
        'key_hash': key_hash,
        'environment': environment,
        'scopes': scopes,
        'status': 'active',
        'created_by': created_by,
        'expires_at': expires_at,
    }

    resp = requests.post(
        f"{SUPABASE_URL}/rest/v1/nexus_api_keys",
        json=record,
        headers=_service_headers(),
        timeout=10,
    )
    if resp.status_code not in (200, 201):
        raise RuntimeError(f"Failed to store new key: {resp.status_code} {resp.text}")

    created = resp.json()
    row = created[0] if isinstance(created, list) else created

    return full_key, row


def _lookup_key_row(key_hash: str):
    resp = requests.get(
        f"{SUPABASE_URL}/rest/v1/nexus_api_keys?key_hash=eq.{key_hash}&select=*&limit=1",
        headers=_read_headers(),
        timeout=8,
    )
    if resp.status_code == 200 and resp.json():
        return resp.json()[0]
    return None


def _touch_last_used(key_id: str):
    try:
        requests.patch(
            f"{SUPABASE_URL}/rest/v1/nexus_api_keys?id=eq.{key_id}",
            json={'last_used_at': datetime.now(timezone.utc).isoformat()},
            headers=_service_headers(),
            timeout=5,
        )
    except Exception as e:
        print(f"[NexusAuth] ⚠️ Failed to update last_used_at: {e}")


def _log_audit(api_key_id, nexus_agent, method, path, status_code, ip_address, failure_reason=None):
    """failure_reason is left null for a normal, authenticated call that
    reached the route handler. It's set to a short machine-readable code
    (e.g. 'invalid_or_revoked_key', 'rate_limited') for a call that was
    REJECTED before ever reaching the route — previously these left no
    trail at all, which meant a brute-forced or misconfigured Nexus
    integration was invisible in the audit log."""
    try:
        requests.post(
            f"{SUPABASE_URL}/rest/v1/nexus_audit_log",
            json={
                'api_key_id': api_key_id,
                'nexus_agent': nexus_agent,
                'method': method,
                'path': path,
                'status_code': status_code,
                'ip_address': ip_address,
                'failure_reason': failure_reason,
            },
            headers=_service_headers(),
            timeout=5,
        )
    except Exception as e:
        print(f"[NexusAuth] ⚠️ Failed to write audit log: {e}")


def _client_ip():
    forwarded = request.headers.get('X-Forwarded-For', '')
    if forwarded:
        return forwarded.split(',')[0].strip()
    return request.remote_addr


# ─────────────────────────────────────────────────────────────────────────
# In-process rate limiter
#
# Keyed per api_key_id, sliding 60s window. This is in-memory, so with
# multiple Gunicorn workers each worker enforces its own 60 req/min — the
# effective limit across the whole process group is higher than
# RATE_LIMIT_PER_MINUTE. That's acceptable here (the spec's floor is "at
# least 60/min", not an exact ceiling) without introducing a shared store
# (Redis) this app doesn't otherwise use.
# ─────────────────────────────────────────────────────────────────────────
_rate_lock = threading.Lock()
_rate_buckets = {}  # api_key_id -> list[timestamps]


def _check_rate_limit(api_key_id: str):
    now = time.time()
    window_start = now - 60
    with _rate_lock:
        bucket = _rate_buckets.setdefault(api_key_id, [])
        # Drop timestamps outside the sliding window
        while bucket and bucket[0] < window_start:
            bucket.pop(0)
        if len(bucket) >= RATE_LIMIT_PER_MINUTE:
            retry_after = max(1, int(60 - (now - bucket[0])))
            return False, retry_after
        bucket.append(now)
        return True, 0


# ─────────────────────────────────────────────────────────────────────────
# require_nexus_key — protects every /support/v1/* route except /health
# ─────────────────────────────────────────────────────────────────────────

def require_nexus_key(scope='support'):
    def decorator(f):
        @wraps(f)
        def wrapper(*args, **kwargs):
            auth_header = request.headers.get('Authorization', '')
            if not auth_header.startswith('Bearer '):
                _log_audit(None, request.headers.get('X-Nexus-Agent', '').strip() or None,
                            request.method, request.path, 401, _client_ip(),
                            failure_reason='missing_auth_header')
                return _error('unauthorized', 'Missing or malformed Authorization header. Expected: Bearer <key>', 401)

            raw_key = auth_header[len('Bearer '):].strip()
            if not raw_key:
                _log_audit(None, request.headers.get('X-Nexus-Agent', '').strip() or None,
                            request.method, request.path, 401, _client_ip(),
                            failure_reason='empty_bearer_key')
                return _error('unauthorized', 'Empty bearer key', 401)

            nexus_agent = request.headers.get('X-Nexus-Agent', '').strip()
            if not nexus_agent:
                _log_audit(None, None, request.method, request.path, 400, _client_ip(),
                            failure_reason='missing_nexus_agent_header')
                return _error('bad_request', 'X-Nexus-Agent header is required on every request', 400)

            key_row = _lookup_key_row(_hash_key(raw_key))
            if not key_row or key_row.get('status') != 'active':
                _log_audit(key_row['id'] if key_row else None, nexus_agent,
                            request.method, request.path, 401, _client_ip(),
                            failure_reason='invalid_or_revoked_key')
                return _error('unauthorized', 'Invalid or revoked API key', 401)

            expires_at = key_row.get('expires_at')
            if expires_at:
                try:
                    exp = datetime.fromisoformat(expires_at.replace('Z', '+00:00'))
                    if exp < datetime.now(timezone.utc):
                        _log_audit(key_row['id'], nexus_agent, request.method, request.path,
                                    401, _client_ip(), failure_reason='key_expired')
                        return _error('unauthorized', 'API key has expired — please rotate it', 401)
                except Exception:
                    pass  # malformed timestamp shouldn't hard-fail auth

            if scope not in (key_row.get('scopes') or []):
                _log_audit(key_row['id'], nexus_agent, request.method, request.path,
                            403, _client_ip(), failure_reason='invalid_scope')
                return _error('forbidden', f"This key is not scoped for '{scope}'", 403)

            # Optional IP allowlist — only enforced if explicitly configured.
            allowlist = os.getenv('NEXUS_IP_ALLOWLIST', '').strip()
            if allowlist:
                allowed_ips = {ip.strip() for ip in allowlist.split(',') if ip.strip()}
                if _client_ip() not in allowed_ips:
                    _log_audit(key_row['id'], nexus_agent, request.method, request.path,
                                403, _client_ip(), failure_reason='ip_not_allowlisted')
                    return _error('forbidden', 'Caller IP is not on the allowlist', 403)

            ok, retry_after = _check_rate_limit(key_row['id'])
            if not ok:
                _log_audit(key_row['id'], nexus_agent, request.method, request.path,
                            429, _client_ip(), failure_reason='rate_limited')
                resp = _error('rate_limited', 'Too many requests', 429)
                resp[0].headers['Retry-After'] = str(retry_after)
                return resp

            g.nexus_key_id = key_row['id']
            g.nexus_agent = nexus_agent
            g.nexus_environment = key_row.get('environment')

            _touch_last_used(key_row['id'])

            @after_this_request
            def _audit(response):
                _log_audit(
                    api_key_id=key_row['id'],
                    nexus_agent=nexus_agent,
                    method=request.method,
                    path=request.path,
                    status_code=response.status_code,
                    ip_address=_client_ip(),
                )
                return response

            return f(*args, **kwargs)
        return wrapper
    return decorator


# ─────────────────────────────────────────────────────────────────────────
# require_admin_session — protects routes/nexus_admin.py (key management)
#
# Verifies the caller is a logged-in Supabase user AND passes the same
# check_is_admin(email) RPC the frontend already uses client-side
# (App.jsx's checkAdminStatus). The frontend must send the user's current
# Supabase access token as "Authorization: Bearer <access_token>".
# ─────────────────────────────────────────────────────────────────────────

def require_admin_session(f):
    @wraps(f)
    def wrapper(*args, **kwargs):
        auth_header = request.headers.get('Authorization', '')
        if not auth_header.startswith('Bearer '):
            return _error('unauthorized', 'Missing admin session token', 401)

        access_token = auth_header[len('Bearer '):].strip()
        if not access_token:
            return _error('unauthorized', 'Empty session token', 401)

        try:
            user_resp = requests.get(
                f"{SUPABASE_URL}/auth/v1/user",
                headers={
                    'Authorization': f'Bearer {access_token}',
                    'apikey': SUPABASE_KEY,
                },
                timeout=8,
            )
        except Exception as e:
            return _error('server_error', f'Could not verify session: {e}', 500)

        if user_resp.status_code != 200:
            return _error('unauthorized', 'Invalid or expired session', 401)

        email = (user_resp.json() or {}).get('email')
        if not email:
            return _error('unauthorized', 'Session has no associated email', 401)

        try:
            rpc_resp = requests.post(
                f"{SUPABASE_URL}/rest/v1/rpc/check_is_admin",
                json={'check_email': email},
                headers=_service_headers(),
                timeout=8,
            )
        except Exception as e:
            return _error('server_error', f'Could not verify admin status: {e}', 500)

        if rpc_resp.status_code != 200 or not rpc_resp.json():
            return _error('forbidden', 'Admin privileges required', 403)

        g.admin_email = email
        return f(*args, **kwargs)
    return wrapper