from flask import Flask, jsonify, request, redirect, make_response
from flask_cors import CORS
import os
import re
from pathlib import Path
from dotenv import load_dotenv
from routes.contact import contact_bp
from routes.blog import blog_bp

BASE_DIR = Path(__file__).resolve().parent
manual_env_path = BASE_DIR / '.env'

if manual_env_path.exists():
    load_dotenv(dotenv_path=manual_env_path, override=False)
    print(f"✅ Success: Environment loaded from {manual_env_path}")
else:
    print(f"❌ CRITICAL ERROR: .env not found at: {manual_env_path}")

print("\n" + "="*70)
print("🔒 ENVIRONMENT VARIABLES CHECK")
print("="*70)

supabase_url    = os.getenv('SUPABASE_URL')
supabase_key    = os.getenv('SUPABASE_SERVICE_ROLE_KEY')
stripe_key      = os.getenv('STRIPE_SECRET_KEY')
anthropic_key   = os.getenv('ANTHROPIC_API_KEY')
stripe_webhook  = os.getenv('STRIPE_WEBHOOK_SECRET')
brevo_key       = os.getenv('BREVO_API_KEY')

print(f"SUPABASE_URL:          {supabase_url if supabase_url else '❌ NOT SET'}")
print(f"SUPABASE_KEY:          {'✅ SET' if supabase_key else '❌ NOT SET'}")
print(f"STRIPE_KEY:            {'✅ SET' if stripe_key else '❌ NOT SET'}")
print(f"ANTHROPIC_KEY:         {'✅ SET' if anthropic_key else '❌ NOT SET'}")
print(f"STRIPE_WEBHOOK_SECRET: {'✅ SET' if stripe_webhook else '⚠️ NOT SET'}")
print(f"BREVO_API_KEY:         {'✅ SET' if brevo_key else '⚠️ NOT SET (Drip emails disabled)'}")
print("="*70 + "\n")

if not supabase_url:
    print("🚨 CRITICAL ERROR: SUPABASE_URL is not set!")
    import sys
    sys.exit(1)

# Import routes AFTER environment is loaded
from routes.payment import payment_bp
from routes.blast import blast_bp
from routes.auth import auth_bp
from routes.analyze import analyze_bp
from routes.admin import admin_bp
from routes.recruiter_activity import recruiter_activity_bp
from routes.support_ticket import support_ticket_bp
from routes.user_management import user_management_bp
from routes.payment_webhook import payment_webhook_bp
from routes.user_activity import user_activity_bp
from routes.webhooks import webhooks_bp
from routes.guest_routes import guest_bp
from routes.drip_campaign import drip_campaign_bp  # ✅ NEW
from routes.employer_lead import employer_lead_bp  # ✅ NEW: Employer Network lead capture
from routes.profile import profile_bp  # ✅ NEW: user profile (first/last/phone/skills)
from routes.nexus_admin import nexus_admin_bp      # ✅ NEW: Application Nexus key management (admin-session protected)
from routes.nexus_support import nexus_support_bp  # ✅ NEW: Application Nexus Support API (/support/v1/*, key protected)

app = Flask(__name__)

# ─────────────────────────────────────────────────────────────────────────────
# CORS
# ─────────────────────────────────────────────────────────────────────────────
_EXACT_ORIGINS = {
    "http://localhost:5173",
    "http://localhost:3000",
    "http://localhost:5000",
    "http://127.0.0.1:5173",
    "http://127.0.0.1:3000",
    "http://127.0.0.1:5000",
    "https://resumeblast.ai",
    "https://www.resumeblast.ai",
}

_ORIGIN_PATTERNS = [
    re.compile(r'^https://[a-zA-Z0-9-]+\.railway\.app$'),
    re.compile(r'^https://[a-zA-Z0-9-]+\.up\.railway\.app$'),
    re.compile(r'^https://[a-zA-Z0-9-]+\.netlify\.app$'),
]

def _is_allowed(origin: str) -> bool:
    if not origin:
        return False
    if origin in _EXACT_ORIGINS:
        return True
    frontend_url = os.getenv('FRONTEND_URL', '').rstrip('/')
    if frontend_url and origin == frontend_url:
        return True
    return any(p.match(origin) for p in _ORIGIN_PATTERNS)


@app.before_request
def cors_preflight():
    if request.method != 'OPTIONS':
        return
    origin = request.headers.get('Origin', '')
    if not _is_allowed(origin):
        print(f"[CORS] ❌ Preflight blocked: {origin}")
        return make_response('Forbidden', 403)
    resp = make_response('', 204)
    resp.headers['Access-Control-Allow-Origin']      = origin
    resp.headers['Access-Control-Allow-Methods']     = 'GET, POST, PUT, PATCH, DELETE, OPTIONS'
    resp.headers['Access-Control-Allow-Headers']     = 'Content-Type, Authorization, Accept'
    resp.headers['Access-Control-Allow-Credentials'] = 'true'
    resp.headers['Access-Control-Max-Age']           = '3600'
    return resp


@app.after_request
def cors_headers(response):
    origin = request.headers.get('Origin', '')
    if origin and _is_allowed(origin):
        response.headers['Access-Control-Allow-Origin']      = origin
        response.headers['Access-Control-Allow-Credentials'] = 'true'
        response.headers['Access-Control-Expose-Headers']    = 'Content-Type'
    return response


@app.before_request
def ensure_www():
    if request.method == 'OPTIONS':
        return
    if request.host.split(':')[0] == 'resumeblast.ai':
        return redirect(request.url.replace('resumeblast.ai', 'www.resumeblast.ai', 1), 301)


# ─────────────────────────────────────────────────────────────────────────────
# Blueprints
# ─────────────────────────────────────────────────────────────────────────────
app.register_blueprint(payment_bp)
app.register_blueprint(blast_bp)
app.register_blueprint(auth_bp)
app.register_blueprint(analyze_bp)
app.register_blueprint(admin_bp)
app.register_blueprint(recruiter_activity_bp)
app.register_blueprint(contact_bp)
app.register_blueprint(support_ticket_bp)
app.register_blueprint(user_management_bp)
app.register_blueprint(payment_webhook_bp)
app.register_blueprint(user_activity_bp)
app.register_blueprint(webhooks_bp)
app.register_blueprint(guest_bp)
app.register_blueprint(drip_campaign_bp)   # ✅ existing
app.register_blueprint(employer_lead_bp)   # ✅ NEW: /api/employer-lead
app.register_blueprint(profile_bp)         # ✅ NEW: /api/user/profile
app.register_blueprint(blog_bp)            # ✅ NEW: /api/blog/*
app.register_blueprint(nexus_admin_bp)     # ✅ NEW: /api/admin/nexus/keys, /revoke, /rotate, /audit-log
app.register_blueprint(nexus_support_bp)   # ✅ NEW: /support/v1/* (Application Nexus)


# ─────────────────────────────────────────────────────────────────────────────
# ✅ APScheduler — Drip Email Scheduler
# Runs every 30 minutes to process Day 4 & Day 8 emails
# Also runs the Blogger blog sync every 6 hours (same scheduler instance,
# so it stays covered by the Gunicorn file-lock guard below).
# ─────────────────────────────────────────────────────────────────────────────
def _start_drip_scheduler():
    """Start APScheduler for drip email processing + Blogger sync."""
    try:
        from apscheduler.schedulers.background import BackgroundScheduler
        from services.drip_scheduler import run_scheduler_tick
        from services.blogger_sync_service import sync_blogger_posts
        from services.nexus_webhook_service import deliver_pending_webhooks

        scheduler = BackgroundScheduler(timezone="UTC")
        scheduler.add_job(
            func=run_scheduler_tick,
            trigger="interval",
            minutes=30,
            id="drip_email_scheduler",
            name="Drip Email Scheduler",
            replace_existing=True
        )
        scheduler.add_job(
            func=sync_blogger_posts,
            trigger="interval",
            hours=1,
            id="blogger_sync_scheduler",
            name="Blogger Blog Sync",
            replace_existing=True
        )
        # ✅ NEW: delivers queued ticket.created / ticket.updated /
        # message.created webhooks to the Application Nexus (spec section 5).
        # Safe to run even before NEXUS_WEBHOOK_URL/SECRET are configured —
        # it just finds nothing due and returns immediately.
        scheduler.add_job(
            func=deliver_pending_webhooks,
            trigger="interval",
            minutes=2,
            id="nexus_webhook_delivery",
            name="Application Nexus Webhook Delivery",
            replace_existing=True
        )
        scheduler.start()
        print("✅ Drip email scheduler started (runs every 30 minutes)")
        print("✅ Blogger sync scheduler started (runs every 6 hours)")
        print("✅ Nexus webhook delivery scheduler started (runs every 2 minutes)")
        return scheduler
    except ImportError:
        print("⚠️ APScheduler not installed — drip scheduler disabled")
        print("   Run: pip install apscheduler")
        return None
    except Exception as e:
        print(f"⚠️ Could not start drip scheduler: {e}")
        return None


# Start scheduler when the app starts (not during import/test)
# ✅ FIXED: Cross-platform fix for Gunicorn double-scheduler issue
#
# ✅ NEW: Railway environment guard — the file-lock above only stops two
# Gunicorn WORKERS inside the same container from double-starting the
# scheduler. It does nothing across two separate Railway services (e.g. a
# "staging" environment deployed alongside "production"), which share the
# same database. Without this guard, a staging deploy would run its own
# independent drip scheduler against the same blast_campaigns rows and could
# send duplicate Day 4/Day 8 emails to real recruiters at the same time
# production does. RAILWAY_ENVIRONMENT_NAME is auto-provided by Railway on
# every service, no configuration needed — it's unset when running locally,
# so local development is unaffected.
_railway_env = os.getenv('RAILWAY_ENVIRONMENT_NAME')
_scheduler_allowed_here = (_railway_env is None) or (_railway_env == 'production')

_drip_scheduler = None
if os.getenv('FLASK_ENV') != 'testing' and _scheduler_allowed_here:
    try:
        import fcntl
        # Linux / Railway behavior: Apply file lock to prevent double Gunicorn workers
        scheduler_lock_file = open("drip_scheduler.lock", "w")
        fcntl.flock(scheduler_lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)

        _drip_scheduler = _start_drip_scheduler()
    except ImportError:
        # Windows / Local behavior: fcntl doesn't exist, safely bypass the lock
        print("ℹ️ Windows environment detected. Starting scheduler without fcntl lock.")
        _drip_scheduler = _start_drip_scheduler()
    except BlockingIOError:
        # Railway behavior: The lock is already held by Worker #1, do nothing here
        print("ℹ️ Scheduler already running in another Gunicorn worker. Skipping duplicate start.")
elif not _scheduler_allowed_here:
    print(f"ℹ️ Drip scheduler disabled — RAILWAY_ENVIRONMENT_NAME='{_railway_env}' is not 'production'.")


# ─────────────────────────────────────────────────────────────────────────────
# Routes
# ─────────────────────────────────────────────────────────────────────────────
@app.route('/')
def home():
    return jsonify({'status': 'success', 'message': 'ResumeBlast API is running', 'version': '1.0.0'})


@app.route('/api/health')
def health():
    return jsonify({
        'status':                    'healthy',
        'stripe_configured':         bool(os.getenv('STRIPE_SECRET_KEY')),
        'supabase_configured':       bool(os.getenv('SUPABASE_SERVICE_ROLE_KEY')),
        'anthropic_configured':      bool(os.getenv('ANTHROPIC_API_KEY')),
        'stripe_webhook_configured': bool(os.getenv('STRIPE_WEBHOOK_SECRET')),
        'brevo_configured':          bool(os.getenv('BREVO_API_KEY')),
        'drip_scheduler_running':    _drip_scheduler is not None and _drip_scheduler.running if _drip_scheduler else False,
    })


@app.route('/api/test-cors', methods=['GET', 'POST', 'PATCH', 'OPTIONS'])
def test_cors():
    origin = request.headers.get('Origin', 'no-origin')
    return jsonify({'success': True, 'origin': origin, 'allowed': _is_allowed(origin)})


# ─────────────────────────────────────────────────────────────────────────────
# SEO — robots.txt and sitemap.xml
# Served directly from Flask so they work regardless of frontend config.
# ─────────────────────────────────────────────────────────────────────────────
@app.route('/robots.txt')
def robots():
    content = """User-agent: *

Allow: /
Allow: /employer-network
Allow: /recruiter
Allow: /contact
Allow: /privacy
Allow: /terms
Allow: /refund

Disallow: /dashboard
Disallow: /workbench
Disallow: /admin
Disallow: /api

Sitemap: https://www.resumeblast.ai/sitemap.xml"""
    response = make_response(content)
    response.headers['Content-Type'] = 'text/plain'
    return response


@app.route('/sitemap.xml')
def sitemap():
    content = """<?xml version="1.0" encoding="UTF-8"?>
<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
  <url>
    <loc>https://www.resumeblast.ai/</loc>
    <changefreq>weekly</changefreq>
    <priority>1.0</priority>
  </url>
  <url>
    <loc>https://www.resumeblast.ai/employer-network</loc>
    <changefreq>monthly</changefreq>
    <priority>0.9</priority>
  </url>
  <url>
    <loc>https://www.resumeblast.ai/recruiter</loc>
    <changefreq>monthly</changefreq>
    <priority>0.9</priority>
  </url>
  <url>
    <loc>https://www.resumeblast.ai/contact</loc>
    <changefreq>monthly</changefreq>
    <priority>0.7</priority>
  </url>
  <url>
    <loc>https://www.resumeblast.ai/privacy</loc>
    <changefreq>yearly</changefreq>
    <priority>0.3</priority>
  </url>
  <url>
    <loc>https://www.resumeblast.ai/terms</loc>
    <changefreq>yearly</changefreq>
    <priority>0.3</priority>
  </url>
  <url>
    <loc>https://www.resumeblast.ai/refund</loc>
    <changefreq>yearly</changefreq>
    <priority>0.3</priority>
  </url>
</urlset>"""
    response = make_response(content)
    response.headers['Content-Type'] = 'application/xml'
    return response


if __name__ == '__main__':
    port  = int(os.getenv('PORT', 5000))
    debug = os.getenv('FLASK_ENV') == 'development'
    print('\n' + '='*70)
    print('🚀 RESUMEBLAST API SERVER STARTING')
    print('='*70)
    print(f'🌐 Port:            {port}')
    print(f'🔧 Debug Mode:      {debug}')
    print(f'💳 Stripe Webhook:  /api/webhooks/stripe')
    print(f'🔍 Analyze:         /api/analyze')
    print(f'📊 User Activity:   /api/user-activity/log')
    print(f'👤 Guest Tracking:  /api/guest/*')
    print(f'📧 Drip Campaigns:  /api/drip/*')
    print(f'🏢 Employer Leads:  /api/employer-lead')
    print(f'🔌 Nexus Support:   /support/v1/* (key-protected)')
    print(f'🔑 Nexus Admin:     /api/admin/nexus/keys')
    print(f'⏰ Scheduler:       Every 30 min (Business hours only)')
    print('='*70 + "\n")
    app.run(host='0.0.0.0', port=port, debug=debug)