from http import HTTPStatus
import os
import re
from uuid import UUID
from decimal import Decimal, ROUND_HALF_UP
from threading import _profile_hook
from fastapi import FastAPI, HTTPException, Depends, Security, BackgroundTasks
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from fastapi.middleware.cors import CORSMiddleware
from supabase import create_client, Client
from dotenv import load_dotenv
from scoring_engine import compute_scores, build_framework_output, score_careers, get_career_semantic_scores, extract_specialisms, enrich_profile, recommend_courses, COUNTRY_CODE_MAP, COUNTRY_NAMES
from pydantic import BaseModel, EmailStr, Field, field_validator
from typing import Any, Literal
import io
from datetime import datetime, timezone, timedelta
from collections import Counter
from fastapi.responses import StreamingResponse, Response
from report_generator import create_report, _execute_with_retry, WRITING_RULES
from db_client import disable_http2
from google.api_core.exceptions import GoogleAPICallError
from requests.exceptions import RequestException
from smtp_service import send_report_email, send_feedback_email, send_results_ready_email, send_beta_feedback_email, invalidate_smtp_cache, send_failure_alert, render_template, send_email, ADMIN_ALERT_EMAIL
import httpx, hmac, hashlib, json, secrets, time
from coaching_methodology import METHODOLOGY_DOC
from coaching_pipeline import chunk_transcript, embed_and_store_chunks, client, embed_country_profile, sync_country_profile_embedding, sync_career_embedding, _gemini_embed
from content_policy import free_snapshot_applies, drop_weak_matches, add_student_track_links, section_order, job_posted_date, is_job_fresh, job_requirements as parse_job_requirements, meets_requirements, MAX_EXPERIENCE_MONTHS_EARLY_CAREER, MAX_EXPERIENCE_MONTHS_INTERNSHIP, EDUCATION_RANK, clean_typed_text, clean_direction_label, direction_key, resolve_route, MAJORS_STAGES, CERTIFICATION_STAGES, NO_LISTINGS_STAGES, NO_COMPANIES_STAGES, is_appropriate, is_region_eligible, is_seniority_appropriate, STILL_ENROLLED_STAGES, ENTERING_MARKET_STAGES, PROFESSIONAL_STAGES, CULTURAL_GUARDRAIL
import coach_chat as coach_chat_mod
import receipt_generator
from ai_provider import get_ai_provider, invalidate_ai_provider_cache, AI_PROVIDER_KEY, VALID_PROVIDERS, is_gemini_enabled, GeminiSwitchedOff, GEMINI_ENABLED_KEY, invalidate_gemini_cache, is_gemini_embedding_enabled, GEMINI_EMBED_KEY

load_dotenv()

# The interactive API docs list every endpoint, so they are off unless ENABLE_API_DOCS=1 (local development).
_docs_on = os.getenv("ENABLE_API_DOCS") == "1"
app = FastAPI(docs_url="/docs" if _docs_on else None, redoc_url="/redoc" if _docs_on else None,
              openapi_url="/openapi.json" if _docs_on else None)

import traceback
from fastapi.responses import JSONResponse
from fastapi import Request
from starlette.middleware.base import BaseHTTPMiddleware


class CatchAllMiddleware(BaseHTTPMiddleware):
    """Catches unhandled exceptions from inside the CORS layer (registered before
    CORSMiddleware below, so it wraps closer to the router). A handler registered
    via @app.exception_handler(Exception) instead gets promoted by Starlette into
    ServerErrorMiddleware, which sits *outside* CORSMiddleware — its 500 responses
    never get an Access-Control-Allow-Origin header, so the browser can't read them
    and reports a generic "Failed to fetch" instead of the actual error."""
    async def dispatch(self, request: Request, call_next):
        try:
            return await call_next(request)
        except Exception as e:
            # A lookup of an id that does not exist (0 rows, PGRST116) or is not a valid UUID (22P02) is the
            # caller's mistake (an old link, a typo, a probe), not a server fault: answer 404 and keep it out of
            # the admin Bugs tab, which is for real faults.
            if getattr(e, "code", None) in ("PGRST116", "22P02"):
                return JSONResponse(status_code=404, content={"detail": "No results found for this response"})
            traceback.print_exc()
            # Best-effort: these are uncaught 500s that bypass send_failure_alert
            # entirely (no @app-level try/except reported them), so without this
            # they'd only ever show up in server logs, never in the admin Bugs tab.
            try:
                supabase.table("bug_reports").insert({
                    "source": "system",
                    "feature": "unhandled_exception",
                    "error_type": type(e).__name__,
                    "error_message": str(e)[:2000],
                    "stack_trace": traceback.format_exc()[:8000],
                    "page": request.url.path,
                    "description": f"{request.method} {request.url.path}",
                }).execute()
            except Exception:
                pass
            return JSONResponse(status_code=500, content={"error": "Internal server error"})


app.add_middleware(CatchAllMiddleware)
import request_guard
from request_guard import RequestGuardMiddleware, client_ip as _client_ip
import ai_usage
app.add_middleware(RequestGuardMiddleware)

app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://localhost:3000",
        "https://myetijahi.com",
        "https://www.myetijahi.com",
    ],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

supabase: Client = disable_http2(create_client(
    os.getenv("SUPABASE_URL"),
    os.getenv("SUPABASE_KEY"),
))

HUB_API_KEY = os.getenv("HUB_API_KEY")
SHOP_BASE_URL = os.getenv("SHOP_BASE_URL", "https://shop.etijahcoaching.com")
ACADEMY_BASE_URL = os.getenv("ACADEMY_BASE_URL", "https://academy.etijahcoaching.com")
BILLING_RETURN_URL = "https://myetijahi.com/account/billing"

META_PIXEL_ID = os.getenv("META_PIXEL_ID")          # "dataset ID" — same as your Pixel ID
META_ACCESS_TOKEN = os.getenv("META_ACCESS_TOKEN")
META_TEST_EVENT_CODE = os.getenv("META_TEST_EVENT_CODE")  # optional, only while testing in Events Manager

INTERNAL_JOBS_KEY = os.getenv("INTERNAL_JOBS_KEY")
DASHBOARD_SHARE_TOKEN = os.getenv("DASHBOARD_SHARE_TOKEN")

PLAN_CATALOG = {
    "pathfinder":        {"name": "Pathfinder",        "amount": 59,  "currency": "SAR", "interval": "lifetime", "extension_days": None, "available": True},
    # One-time payment: Pathfinder plus a 1:1 coaching session (enabled 4 Oct 2026); 365 days of Launchpad status (no renewal). Code kept as launchpad_monthly so the
    # landing page, api.ts PlanCode type and dashboard ?buy= handling keep working.
    "launchpad_monthly": {"name": "Launchpad",          "amount": 330, "currency": "SAR", "interval": "one_time", "extension_days": 365,  "available": True},
    # "launchpad_yearly":  {"name": "Launchpad Yearly",   "amount": 799, "currency": "SAR", "interval": "year",     "extension_days": 365,  "available": False},
}

# Payment testing: set PATHFINDER_TEST_AMOUNT (for example 0.1) and PATHFINDER_TEST_CURRENCY (for example BHD) in the
# server environment to charge that for Pathfinder AND Launchpad instead of the real prices, and remove both when done.
# Nothing in the code changes, so the real prices can never ship by accident. Everyone checking out while these are
# set pays the test price.
_test_amount = os.getenv("PATHFINDER_TEST_AMOUNT")
# With PATHFINDER_TEST_EMAIL also set, the test price is NOT applied to everyone: only a parent purchase made with that
# exact email is charged it (see create_parent_purchase). Every other buyer pays the normal price.
_test_email = (os.getenv("PATHFINDER_TEST_EMAIL") or "").strip().lower()
_parent_test_price = None
if _test_email and _test_amount:
    try:
        _parent_test_price = (float(_test_amount), (os.getenv("PATHFINDER_TEST_CURRENCY") or "BHD").upper())
        print(f"WARNING: parent TEST price {_parent_test_price} active for one email only")
    except ValueError:
        print(f"Ignoring PATHFINDER_TEST_AMOUNT={_test_amount!r}: not a number")
    _test_amount = None
if _test_amount:
    try:
        for _code in ("pathfinder", "launchpad_monthly"):
            PLAN_CATALOG[_code] = {**PLAN_CATALOG[_code], "amount": float(_test_amount),
                                   "currency": (os.getenv("PATHFINDER_TEST_CURRENCY") or "BHD").upper()}
        print(f"WARNING: TEST price active for Pathfinder and Launchpad: {_test_amount} {(os.getenv('PATHFINDER_TEST_CURRENCY') or 'BHD').upper()}")
    except ValueError:
        print(f"Ignoring PATHFINDER_TEST_AMOUNT={_test_amount!r}: not a number")

# Local-currency prices for checkout, used only when the admin 'Multi-currency' switch is on (app_settings.multi_currency_enabled).
# The amount always comes from this table, never from the browser. Keep it in step with PRICES in the frontend's src/lib/pricing.ts.
# SAR is the base price in PLAN_CATALOG; anything not listed here is charged in SAR.
LOCAL_PRICES = {
    # "pathfinder":        {"BHD": 6,  "QAR": 58,  "KWD": 5,  "OMR": 6,  "AED": 58,  "USD": 16},
    "pathfinder":        {"BHD": 5.9,  "QAR": 58,  "KWD": 5,  "OMR": 6,  "AED": 58,  "USD": 16},  # BHD 5.9 to match 59 SAR
    # "launchpad_monthly": {"BHD": 44, "QAR": 428, "KWD": 36, "OMR": 45, "AED": 431, "USD": 117},  # standard 440 SAR
    # launch offer 330 SAR
    "launchpad_monthly": {"BHD": 33, "QAR": 321, "KWD": 27, "OMR": 34, "AED": 323, "USD": 88},
}

# The standard prices, charged once the launch price ends (the Admin end date has passed). Keep in step with the *_standard rows
# of PRICES in the frontend's src/lib/pricing.ts. SAR is the base; anything not listed here is charged in SAR.
STANDARD_PRICES_SAR = {"pathfinder": 99, "launchpad_monthly": 440}
STANDARD_LOCAL_PRICES = {
    "pathfinder":        {"BHD": 10, "QAR": 96,  "KWD": 8,  "OMR": 10, "AED": 97,  "USD": 26},
    "launchpad_monthly": {"BHD": 44, "QAR": 428, "KWD": 36, "OMR": 45, "AED": 431, "USD": 117},
}

# Launchpad for someone who already owns Pathfinder. The 330 SAR launch price is the package price (report + coaching bought
# together), so a Pathfinder owner who adds coaching later pays this instead. Keep in step with launchpad_upgrade in the
# frontend's src/lib/pricing.ts.
LAUNCHPAD_UPGRADE_SAR = 400
LAUNCHPAD_UPGRADE_LOCAL = {"BHD": 40, "QAR": 388, "KWD": 33, "OMR": 41, "AED": 392, "USD": 107}


def _owns_pathfinder(user_id: str) -> bool:
    """True when this user already bought Pathfinder (or Launchpad, which includes it) -- read from user_plans, not from
    get_effective_tier, so the admin test mode can't change what a buyer is charged."""
    try:
        row = supabase.table('user_plans').select('pathfinder_unlocked').eq('user_id', user_id).execute()
        return bool(row.data and row.data[0].get('pathfinder_unlocked'))
    except Exception as e:
        print("Pathfinder ownership check failed:", repr(e))
        return False


_bearer = HTTPBearer()
_bearer_optional = HTTPBearer(auto_error=False)

def _assessment_slots_left(user) -> int | None:
    """One full report per payment: an account that owns Pathfinder (bought or given by a company offer) may hold one
    assessment, plus any the admin added (user_plans.extra_assessments). Returns how many more it may take or attach,
    or None when no limit applies (free accounts, admins). Fails open: a lookup problem never blocks anybody."""
    try:
        if not user or (getattr(user, "app_metadata", None) or {}).get("role") == "admin":
            return None
        row = supabase.table('user_plans').select('*').eq('user_id', user.id).execute().data
        if not row or not row[0].get('pathfinder_unlocked'):
            return None
        allowed = 1 + int(row[0].get('extra_assessments') or 0)
        owned = supabase.table('assessment_responses').select('id', count='exact').eq('user_id', user.id) \
            .or_('completed.is.null,completed.eq.true').execute().count or 0
        return max(0, allowed - owned)
    except Exception as e:
        print("Assessment limit check failed (not blocking):", repr(e))
        return None

def get_current_user(credentials: HTTPAuthorizationCredentials = Security(_bearer)):
    try:
        response = supabase.auth.get_user(credentials.credentials)
        if not response.user:
            raise HTTPException(status_code=401, detail="Invalid token")
        return response.user
    except Exception:
        raise HTTPException(status_code=401, detail="Invalid or Expired token")

def get_optional_user(credentials: HTTPAuthorizationCredentials | None = Security(_bearer_optional)):
    if not credentials:
        return None
    # A present token means the caller believes they're logged in — treating
    # any failure as "anonymous" (the original behavior here) let a transient
    # network blip to Supabase Auth silently drop a real session, e.g. an
    # authenticated /assessment/submit quietly saving with no user_id and no
    # error shown. One retry filters that out; an actually invalid/expired
    # token still fails both times and correctly falls back to anonymous.
    for attempt in range(2):
        try:
            response = supabase.auth.get_user(credentials.credentials)
            return response.user if response.user else None
        except Exception:
            if attempt == 0:
                continue
            return None

def require_admin(user=Depends(get_current_user)):
    role = (user.app_metadata or {}).get("role")
    if role != "admin":
        raise HTTPException(status_code=403, detail="Admin access required")
    return user

def _assert_can_view(owner_user_id: str | None, user):
    if not owner_user_id:
        return
    if not user:
        # No credentials at all — most commonly the frontend firing this call
        # before Supabase has finished hydrating a fresh session (right after
        # a redirect from submit/login). 401 lets the frontend's existing
        # retry-on-401 logic recover once the token is attached, unlike 404
        # which it treats as a genuine "doesn't exist" and never retries.
        raise HTTPException(status_code=401, detail="Sign in to view this response")
    if user.id != owner_user_id and (user.app_metadata or {}).get("role") != "admin":
        raise HTTPException(status_code=404, detail="No results found for this response")

def _assert_can_view_shared(owner_user_id: str | None, user):
    """Read-only report views open for anyone holding the link, so people can share their report.
    Safe because the response id is a random UUID (unguessable) and the owner's email is hidden
    from other viewers (see get_results). Anything that writes, emails or spends the owner's
    quota (feedback, building plans, emailing the report, force refresh) still uses
    _assert_can_view / _assert_can_force_refresh."""
    return

def _is_owner_or_admin(owner_user_id: str | None, user) -> bool:
    return bool(user) and (user.id == owner_user_id or (user.app_metadata or {}).get("role") == "admin")

def _is_admin(user) -> bool:
    return bool(user) and (user.app_metadata or {}).get("role") == "admin"

def _assert_can_force_refresh(owner_user_id: str | None, user):
    """force=true bypasses the cache and pays for a live LLM/API call — unlike a plain view,
    this must require the caller to be authenticated as the assessment's owner (or an admin),
    otherwise anyone who knows a public response_id could loop it to run up API costs. An
    unclaimed response (owner_user_id is None) has no legitimate owner to defer to, so only
    an admin — not just "any logged-in user" — may force-refresh it."""
    is_owner = bool(owner_user_id) and bool(user) and user.id == owner_user_id
    is_admin = bool(user) and (user.app_metadata or {}).get("role") == "admin"
    if not (is_owner or is_admin):
        raise HTTPException(status_code=403, detail="Sign in as the report owner to refresh this data")

def _get_semantic_scores(response_id: str, summary: dict, profile_data: dict) -> dict:
    """get_career_semantic_scores() is a live Gemini embedding call — its input (the
    scored answers) never changes once a response is submitted, but career-suggestions,
    courses, and companies each called it fresh on every single request, so every
    "View report" click paid for 3 separate embedding calls with nothing to show for it
    on repeat views. Cached per response_id; never invalidated since the input is fixed."""
    cached = _execute_with_retry(supabase.table('assessment_responses')
        .select('career_semantic_scores_cache').eq('id', response_id).single())
    if cached.data and cached.data.get('career_semantic_scores_cache') is not None:
        return cached.data['career_semantic_scores_cache']

    # The embedding text includes the user's specific area of study (QO5D answers), which only lives
    # in the answers jsonb — fetch it here (cache miss only) rather than in every caller's select.
    embed_profile = dict(profile_data)
    if 'education_specialisms' not in embed_profile or 'answers' not in embed_profile:
        try:
            ans = _execute_with_retry(supabase.table('assessment_responses')
                .select('answers').eq('id', response_id).single())
            embed_profile['answers'] = (ans.data or {}).get('answers')
            embed_profile['education_specialisms'] = extract_specialisms((ans.data or {}).get('answers'), profile_data.get('education_field'))
        except Exception as e:
            print("Could not load specialisms for embedding (continuing without):", e)
    scores = get_career_semantic_scores(supabase, summary, embed_profile)
    if scores:
        _execute_with_retry(supabase.table('assessment_responses')
            .update({'career_semantic_scores_cache': scores}).eq('id', response_id))
    return scores

TEST_MODE_KEY = "test_mode_all_plans_unlocked"
_test_mode_cache: dict[str, Any] = {"value": False, "checked_at": None}
_TEST_MODE_CACHE_TTL = timedelta(seconds=10)

def _is_test_mode_enabled() -> bool:
    """Admin-togglable flag (app_settings.test_mode_all_plans_unlocked) that
    makes every user's effective tier resolve to 'launchpad', for QA/demo
    walkthroughs without a real purchase. Cached briefly so the per-request
    tier check in get_effective_tier doesn't add a DB round trip to every
    gated endpoint."""
    now = datetime.now(timezone.utc)
    if _test_mode_cache["checked_at"] and now - _test_mode_cache["checked_at"] < _TEST_MODE_CACHE_TTL:
        return _test_mode_cache["value"]
    try:
        row = supabase.table('app_settings').select('value').eq('key', TEST_MODE_KEY).execute()
        enabled = bool(row.data[0]['value']) if row.data else False
    except Exception as e:
        # app_settings may not exist yet (migration not applied) — fail safe to
        # "disabled" rather than taking down every gated endpoint that calls
        # get_effective_tier.
        print("Test mode lookup failed, defaulting to disabled:", e)
        enabled = False
    _test_mode_cache["value"] = enabled
    _test_mode_cache["checked_at"] = now
    return enabled

HOMEPAGE_MODE_KEY = "homepage_mode"
_homepage_mode_cache: dict[str, Any] = {"value": "landing", "checked_at": None}
_HOMEPAGE_MODE_CACHE_TTL = timedelta(seconds=10)

def _get_homepage_mode() -> str:
    """Admin-togglable flag (app_settings.homepage_mode) deciding which page
    serves as the site root: the marketing landing page or the pre-launch
    waitlist page. Cached briefly since it's read on every homepage request."""
    now = datetime.now(timezone.utc)
    if _homepage_mode_cache["checked_at"] and now - _homepage_mode_cache["checked_at"] < _HOMEPAGE_MODE_CACHE_TTL:
        return _homepage_mode_cache["value"]
    try:
        row = supabase.table('app_settings').select('value').eq('key', HOMEPAGE_MODE_KEY).execute()
        mode = row.data[0]['value'] if row.data and row.data[0]['value'] in ('landing', 'waitlist') else 'landing'
    except Exception as e:
        print("Homepage mode lookup failed, defaulting to landing:", e)
        mode = 'landing'
    _homepage_mode_cache["value"] = mode
    _homepage_mode_cache["checked_at"] = now
    return mode

MULTI_CURRENCY_KEY = "multi_currency_enabled"
_multi_currency_cache: dict[str, Any] = {"value": False, "checked_at": None}
_MULTI_CURRENCY_CACHE_TTL = timedelta(seconds=10)

def _is_multi_currency_enabled() -> bool:
    """Admin switch (app_settings.multi_currency_enabled). Off = prices shown and charged in SAR only; on = local
    currencies by visitor country. Defaults to off, including when the setting is missing or unreadable."""
    now = datetime.now(timezone.utc)
    if _multi_currency_cache["checked_at"] and now - _multi_currency_cache["checked_at"] < _MULTI_CURRENCY_CACHE_TTL:
        return _multi_currency_cache["value"]
    try:
        row = supabase.table('app_settings').select('value').eq('key', MULTI_CURRENCY_KEY).execute()
        enabled = row.data[0]['value'] is True if row.data else False
    except Exception as e:
        print("Multi-currency lookup failed, defaulting to off:", e)
        enabled = False
    _multi_currency_cache["value"] = enabled
    _multi_currency_cache["checked_at"] = now
    return enabled

AUTO_ABANDONED_KEY = "auto_abandoned_reminder"

def _is_auto_abandoned_reminder_enabled() -> bool:
    """Admin switch (app_settings.auto_abandoned_reminder). On = the scheduled-emails cron queues the
    'continue where you left off' reminder by itself. Defaults to off, including when unreadable."""
    try:
        row = supabase.table('app_settings').select('value').eq('key', AUTO_ABANDONED_KEY).execute()
        return row.data[0]['value'] is True if row.data else False
    except Exception as e:
        print("Auto abandoned-reminder lookup failed, defaulting to off:", e)
        return False

DASHBOARD_SHARE_TOKEN_KEY = "dashboard_share_token"
_share_token_cache: dict[str, Any] = {"value": None, "checked_at": None}
_SHARE_TOKEN_CACHE_TTL = timedelta(seconds=10)

def _get_share_token() -> str | None:
    """Admin-regeneratable share token (app_settings.dashboard_share_token)
    gating the public read-only /public/dashboard-stats link. Falls back to
    the DASHBOARD_SHARE_TOKEN env var only when no DB value has been
    generated yet, so an already-deployed env-configured link keeps working
    until an admin explicitly regenerates it from the UI (which is also how
    a leaked link gets revoked — regenerating invalidates the old one)."""
    now = datetime.now(timezone.utc)
    if _share_token_cache["checked_at"] and now - _share_token_cache["checked_at"] < _SHARE_TOKEN_CACHE_TTL:
        return _share_token_cache["value"]
    token = DASHBOARD_SHARE_TOKEN
    try:
        row = supabase.table('app_settings').select('value').eq('key', DASHBOARD_SHARE_TOKEN_KEY).execute()
        if row.data and row.data[0]['value']:
            token = row.data[0]['value']
    except Exception as e:
        print("Share token lookup failed, using env fallback:", e)
    _share_token_cache["value"] = token
    _share_token_cache["checked_at"] = now
    return token

BETA_CLOSED_KEY = "beta_closed"
BETA_PREVIEW_SECRET_KEY = "beta_preview_secret"
_beta_cache: dict[str, Any] = {"closed": False, "secret": None, "checked_at": None}
_BETA_CACHE_TTL = timedelta(seconds=10)

def _beta_settings() -> tuple[bool, str | None]:
    """(closed, preview_secret) from app_settings, cached briefly. Fails open
    (not closed) if the lookup errors so a DB hiccup never blocks real users."""
    now = datetime.now(timezone.utc)
    if _beta_cache["checked_at"] and now - _beta_cache["checked_at"] < _BETA_CACHE_TTL:
        return _beta_cache["closed"], _beta_cache["secret"]
    closed, secret = False, None
    try:
        rows = supabase.table('app_settings').select('key,value').in_('key', [BETA_CLOSED_KEY, BETA_PREVIEW_SECRET_KEY]).execute()
        for r in rows.data or []:
            if r['key'] == BETA_CLOSED_KEY:
                closed = bool(r['value'])
            elif r['key'] == BETA_PREVIEW_SECRET_KEY:
                secret = r['value'] or None
    except Exception as e:
        print("Beta closed lookup failed, defaulting to open:", e)
    _beta_cache.update({"closed": closed, "secret": secret, "checked_at": now})
    return closed, secret

def _beta_preview_allowed(provided: str | None) -> bool:
    _, secret = _beta_settings()
    return bool(provided and secret and hmac.compare_digest(provided, secret))

def require_beta_open(request: Request):
    """Dependency for the endpoints that start a new assessment. While the beta is
    closed only requests carrying the tester preview secret get through."""
    closed, _ = _beta_settings()
    if closed and not _beta_preview_allowed(request.headers.get('x-beta-preview')):
        raise HTTPException(status_code=403, detail="beta_closed")

def get_effective_tier(user_id: str | None) -> str:
    """free | pathfinder | launchpad, computed from user_plans (not stored directly)."""
    if _is_test_mode_enabled():
        return "launchpad"
    if not user_id:
        return "free"
    row = supabase.table('user_plans').select('*').eq('user_id', user_id).execute()
    if not row.data:
        return "free"
    plan = row.data[0]
    sub_end = plan.get('subscription_current_period_end')
    subscription_active = bool(sub_end) and datetime.fromisoformat(sub_end) > datetime.now(timezone.utc)
    if subscription_active:
        return "launchpad"
    if plan.get('pathfinder_unlocked'):
        return "pathfinder"
    return "free"


class OnetLinkRequest(BaseModel):
    email: str
    onet_url: str
    label: str | None = None

class CheckExistingRequest(BaseModel):
    email: str
    phone: str = ''   # the form no longer asks for a phone number

# The minimum age is 16 (Nov 2026). Someone who began an assessment BEFORE the limit and is under 16 may finish it: they are
# recognised by a draft, or a saved response, created before AGE_LIMIT_FROM that holds an age under 16. Everyone else is refused.
MIN_ASSESSMENT_AGE = 16
AGE_LIMIT_FROM = "2026-11-10T12:00:00+00:00"   # the age limit went live on 10 Nov 2026

def _grandfathered_underage(email: str | None, user) -> bool:
    try:
        if email:
            safe = email.strip().replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')   # ILIKE wildcards
            for d in supabase.table('assessment_drafts').select('answers').ilike('email', safe).lt('created_at', AGE_LIMIT_FROM).execute().data or []:
                try:
                    if int(float(str((d.get('answers') or {}).get('QO3')))) < MIN_ASSESSMENT_AGE:
                        return True
                except (TypeError, ValueError):
                    continue
        if user is not None:
            for r in supabase.table('assessment_responses').select('age').eq('user_id', user.id).lt('created_at', AGE_LIMIT_FROM).execute().data or []:
                if isinstance(r.get('age'), int) and r['age'] < MIN_ASSESSMENT_AGE:
                    return True
    except Exception as e:
        print("under-16 draft lookup failed, refusing:", repr(e)[:150])
    return False

def _require_minimum_age(age: int | None, email: str | None, user=None) -> None:
    if not isinstance(age, int) or age >= MIN_ASSESSMENT_AGE:   # requests always carry an int; anything else is not this check's job
        return
    if not _grandfathered_underage(email, user):
        raise HTTPException(status_code=422, detail="minimum_age_16")

class PartialSaveRequest(BaseModel):
    """The first part of an assessment, saved to the signed-in account at the pay-to-continue step (the paid report is built
    from a saved assessment, so checkout needs one). Every field is optional because the rest is asked after payment."""
    full_name: str | None = Field(default=None, max_length=200)
    email: EmailStr
    country: str | None = Field(default=None, max_length=100)
    nationality: str | None = Field(default=None, max_length=100)
    age: int | None = Field(default=None, ge=10, le=80)   # under 16 only for drafts begun before the limit: _require_minimum_age
    current_stage: Literal["high_school", "university", "recent_graduate",
        "working_exploring", "career_changer", "returning", "between_roles", "other"] | None = None
    answers: dict[str, Any]
    locale: str | None = Field(default='en', max_length=5)

class PaywallPercentRequest(BaseModel):
    percent: int = Field(ge=0, le=100)

class DraftSaveRequest(BaseModel):
    resume_token: str | None = Field(default=None, max_length=100)
    email: EmailStr
    full_name: str | None = Field(default=None, max_length=200)
    locale: str | None = Field(default='en', max_length=10)
    answers: dict[str, Any]
    current_index: int = Field(ge=0, le=500)
    revealed_frameworks: list[str] = Field(default_factory=list, max_length=20)
    total_questions: int = Field(ge=1, le=500)

class DraftDiscardRequest(BaseModel):
    resume_token: str = Field(max_length=100)

# Values the assessment can send as why_here (QO10 options, the goal-question options, and the fallbacks).
WHY_HERE_VALUES = {"choosing_study", "first_job", "career_change", "curious", "recommended", "other", "not_asked",
    "stay_in_field", "unsure_subject", "change_field", "not_sure", "choosing_major", "explore_careers"}

class SubmitRequest(BaseModel):
    full_name: str = Field(max_length=200)
    email: EmailStr
    phone: str = Field(default='', max_length=40)   # no longer asked on the form
    country: str = Field(max_length=100)
    nationality: str = Field(max_length=100)
    age: int = Field(ge=10, le=80)   # under 16 only for drafts begun before the limit: _require_minimum_age
    experience_level: str = Field(max_length=50)
    # Constrained to QO4's exact option set: content_policy.py's stage-set
    # gating (STILL_ENROLLED_STAGES/ENTERING_MARKET_STAGES/PROFESSIONAL_STAGES)
    # and the AI prompts that interpolate this value both assume one of these
    # 7 known values — an arbitrary string would silently fail every stage
    # check (no track ever generated) rather than erroring loudly.
    current_stage: Literal["high_school", "university", "recent_graduate",
        "working_exploring", "career_changer", "returning", "between_roles", "other"]
    # Matches QO5's exact option set — also interpolated raw into LLM prompts
    # (student-track/certifications/ai-impact/ai-content), so constraining it
    # here closes that off as a prompt-injection surface, not just a length cap.
    education_field: list[Literal["business", "engineering", "computer_science", "medicine",
        "sciences", "humanities", "arts", "education", "law", "other", "not_applicable"]] = Field(max_length=2)
    # Whether the user's field of study (education_field) was their own choice —
    # relevant especially for Saudi users, where university placement is often
    # not a free choice. major_choice_reason is only meaningful when this is 'no'.
    major_was_own_choice: str | None = Field(default=None, max_length=10)
    major_choice_reason: str | None = Field(default=None, max_length=500)
    # Whether the user wants to stay close to education_field/current work, or
    # move into something different — used to weight the field-overlap scoring
    # in scoring_engine.score_careers() (see career_direction there).
    career_direction: Literal["stay_in_field", "change_field", "not_sure", "unsure_subject", "choosing_major", "explore_careers"] | None = None
    sectors_of_interest: list[str] = Field(max_length=50)
    career_structure: str = Field(max_length=200)
    languages: list[str] = Field(max_length=50)
    geographic_openness: str = Field(max_length=200)
    why_here: str = Field(max_length=2000)
    answers: dict[str, Any]
    completed: bool
    locale: str | None = 'en'
    # correlates this submission with any telemetry events sent while the
    # assessment was in progress (see /assessment/telemetry) — never a real
    # column on assessment_responses, so it's excluded before the RPC call.
    telemetry_session_id: str | None = Field(default=None, max_length=100)

APPLICATION_STATUSES = {"saved", "applied", "interview", "offer", "rejected"}

class ApplicationCreate(BaseModel):
    response_id: str | None = None
    job_title: str
    company: str | None = None
    location: str | None = None
    source: str | None = None
    url: str | None = None
    matched_career: str | None = None

class ApplicationUpdate(BaseModel):
    status: str | None = None
    notes: str | None = None

class FeedbackRequest(BaseModel):
    fname: str
    email: EmailStr
    age: str
    country: str | None = None
    source: str | None = None
    accurate: str | None = None
    rating_careers: int | None = None
    rating_personality: int | None = None
    rating_clarity: int | None = None
    rating_length: int | None = None
    rating_overall: int | None = None
    surprised: str | None = None
    careers_relevant: str | None = None
    ai_outlook: str | None = None
    recommend: str | None = None
    other: str | None = None

class BugReportRequest(BaseModel):
    description: str = Field(min_length=1, max_length=3000)
    email: EmailStr | None = None
    full_name: str | None = Field(default=None, max_length=200)
    response_id: str | None = Field(default=None, max_length=100)
    locale: str | None = Field(default=None, max_length=10)
    device_type: str | None = Field(default=None, max_length=20)
    page: str | None = Field(default=None, max_length=100)

class BugReportStatusUpdate(BaseModel):
    status: str

class BetaFeedbackStage1Request(BaseModel):
    response_id: str
    # Launch form (7 Oct 2026): Q1 understood, Q2 intent, Q3 confidence, Q4 length.
    # s1_clarity / s1_feeling were dropped from the form; the columns stay for the beta rows.
    # s1_clarity: int | None = Field(default=None, ge=1, le=5)
    # s1_feeling: int | None = Field(default=None, ge=1, le=5)
    s1_understood: int | None = Field(default=None, ge=1, le=5)
    # What the person wants from their results (confirm path / discover options /
    # choose a major / plan a change / get a job faster / understand AI impact) —
    # analytics-only, not wired into report generation since the report is already
    # being built by the time this loading-screen pulse fires.
    s1_intent: str | None = Field(default=None, max_length=100)
    s1_confidence: int | None = Field(default=None, ge=1, le=5)
    s1_length: str | None = Field(default=None, max_length=100)
    locale: str | None = Field(default=None, max_length=100)
    stage1_form_version: str | None = Field(default=None, max_length=100)

class BetaFeedbackStage2Request(BaseModel):
    """The follow-up form (launch doc stage 3A for free users, 3B for paid users; stored in the
    stage2_* columns the beta used). language_used/device are filled in silently by the frontend.
    Fields the beta form asked and the launch form does not (understood_after, career_explained,
    careers_seriously_considered, would_pay_at_price, pay_blockers, pay_blocker_priority,
    first_action_text, had_issues, issue_detail, worth_paying_for) are no longer accepted; their
    columns stay for the beta rows."""
    response_id: str
    language_used: str | None = Field(default=None, max_length=100)
    device: str | None = Field(default=None, max_length=100)
    felt_like_mentor: str | None = Field(default=None, max_length=100)          # Q9
    most_useful_part: str | None = Field(default=None, max_length=100)          # Q10
    ai_impact_changed_thinking: str | None = Field(default=None, max_length=100)  # Q11
    first_step: list[str] | None = Field(default=None, max_length=12)         # Q12 (free)
    wants_coach_session: str | None = Field(default=None, max_length=100)       # Q13
    would_recommend: str | None = Field(default=None, max_length=100)           # Q14
    arabic_natural: str | None = Field(default=None, max_length=100)            # Q15 (Arabic reports)
    purchase_blocker: str | None = Field(default=None, max_length=100)          # Q16 (free)
    pay_blocker_other_text: str | None = Field(default=None, max_length=2000)  # Q17 (free)
    overall_value: int | None = Field(default=None, ge=1, le=5)   # Q18 (paid)
    jobs_relevant: int | None = Field(default=None, ge=1, le=5)   # Q19 (paid)
    courses_useful: int | None = Field(default=None, ge=1, le=5)  # Q20 (paid)
    plan_would_follow: str | None = Field(default=None, max_length=100)         # Q21 (paid)
    least_useful_part: str | None = Field(default=None, max_length=100)         # Q22 (paid)
    missing_text: str | None = Field(default=None, max_length=2000)  # Q23 (paid)
    stage2_form_version: str | None = Field(default=None, max_length=100)

class BetaFeedbackResultStageRequest(BaseModel):
    response_id: str
    # Launch form: Q5 accuracy, Q6 understood why, Q7 careers they'd consider, Q8 optional note.
    result_accuracy: str | None = Field(default=None, max_length=100)
    career_explained: str | None = Field(default=None, max_length=100)
    careers_seriously_considered: str | None = Field(default=None, max_length=100)
    # Free snapshot form (v5_free_snapshot): replaces the two career questions above, which a free user cannot answer
    self_understanding: str | None = Field(default=None, max_length=100)
    unlock_intent: str | None = Field(default=None, max_length=100)
    # would_recommend: str | None = None   # moved to the follow-up form (Q14)
    # would_pay: str | None = None         # dropped from the launch form
    other_text: str | None = Field(default=None, max_length=2000)
    result_stage_form_version: str | None = Field(default=None, max_length=100)
    locale: str | None = Field(default=None, max_length=100)

class WaitlistRequest(BaseModel):
    email: EmailStr
    name: str | None = None
    country: str | None = None
    nationality: str | None = None
    phone: str | None = None
    status: str | None = None
    age: str | None = None
    locale: str | None = None
    source: str | None = None

class PartnerRequest(BaseModel):
    company_name: str
    contact_name: str
    email: EmailStr
    phone: str | None = None
    message: str | None = None
    locale: str | None = None
    source: str | None = None

WAITLIST_EVENT_TYPES = {"page_view", "click"}

class WaitlistEventRequest(BaseModel):
    event_type: str
    label: str | None = None
    locale: str | None = None
    source: str | None = None

class FeaturedCourseEventRequest(BaseModel):
    event_type: str            # 'view' | 'click'
    course_key: str
    response_id: str | None = None
    tier: str | None = None
    locale: str | None = None

TELEMETRY_EVENT_TYPES = {"session_start", "question_view", "break_open", "break_activity", "gate_reached", "gate_pay_click", "gate_passed", "gate_exit_reason"}
# Generous but bounded — these are always short, code-generated values (a
# question id, an activity name), never free user input. Caps exist purely so
# an unauthenticated caller can't stuff arbitrarily large strings/JSON into
# the table (this endpoint takes no auth, matching /waitlist/events).
TELEMETRY_MAX_FIELD_LEN = 100
GATE_EXIT_REASONS = {"too_expensive", "need_parents", "not_sure_useful", "later"}
TELEMETRY_MAX_PAYLOAD_JSON_LEN = 2000

class TelemetryEventIn(BaseModel):
    event_type: str = Field(max_length=TELEMETRY_MAX_FIELD_LEN)
    question_id: str | None = Field(default=None, max_length=TELEMETRY_MAX_FIELD_LEN)
    activity_kind: str | None = Field(default=None, max_length=TELEMETRY_MAX_FIELD_LEN)
    duration_ms: int | None = Field(default=None, ge=0, le=24 * 60 * 60 * 1000)
    payload: dict[str, Any] | None = None

    @field_validator('payload')
    @classmethod
    def _bound_payload_size(cls, v):
        if v is not None and len(json.dumps(v)) > TELEMETRY_MAX_PAYLOAD_JSON_LEN:
            raise ValueError('payload too large')
        return v

class TelemetryBatchRequest(BaseModel):
    session_id: str = Field(max_length=TELEMETRY_MAX_FIELD_LEN)
    device_type: str | None = Field(default=None, max_length=TELEMETRY_MAX_FIELD_LEN)
    locale: str | None = Field(default=None, max_length=TELEMETRY_MAX_FIELD_LEN)
    events: list[TelemetryEventIn] = Field(max_length=50)

class coachingSessionRequest(BaseModel):
    client_label: str | None = None
    topic: str | None = None
    session_date: str | None = None #YYYY-MM-DD
    raw_transcript: str

class CoachRequest(BaseModel):
    message: str = Field(max_length=4000)
    conversation_history: list[dict] = Field(default_factory=list, max_length=50)

class CheckoutRequest(BaseModel):
    plan_code: str
    # Meta browser identifiers (the _fbp / _fbc cookies), passed through to the
    # server-side Purchase event to improve match quality.
    fbp: str | None = Field(default=None, max_length=200)
    fbc: str | None = Field(default=None, max_length=300)
    locale: str | None = Field(default=None, max_length=5)  # 'en' | 'ar': the page language the buyer paid from
    currency: str | None = Field(default=None, max_length=3)  # display currency the buyer saw; only used while multi-currency is on
    discount_code: str | None = Field(default=None, max_length=40)
    # 'assessment': the buyer paid from inside the assessment, so the shop sends them back there to carry on
    return_to: Literal['assessment'] | None = None

class HubTransactionBody(BaseModel):
    external_user_id: str
    order_ref: str
    plan_code: str
    amount: float
    currency: str
    status: str
    tap_charge_id: str | None = None
    paid_at: str | None = None

@app.get("/")
def root():
    return {"status": "ok"}


@app.get("/admin/submissions")
def get_submissions(_=Depends(require_admin)):
    data = supabase.table('assessment_responses') \
        .select('id, full_name, email, phone, country, nationality, age, age_bracket, experience_level, education_field, major_was_own_choice, major_choice_reason, career_direction, current_stage, completed, created_at, cohort_override, nationality_other:answers->>QO2_other, country_other:answers->>QO1_other') \
        .order('created_at', desc=True) \
        .execute()
    return data.data or []


class ExportDetailsRequest(BaseModel):
    ids: list[str] = Field(default_factory=list, max_length=5000)


@app.post("/admin/export/assessment-details")
def export_assessment_details(body: ExportDetailsRequest, _=Depends(require_admin)):
    """Bulk raw answers + framework scores for the dashboard's Excel export, for exactly the submissions the admin
    has filtered to. Admin-only; read-only. The question labels live on the frontend, so only raw values go back."""
    ids = list(dict.fromkeys(i for i in body.ids if i))
    answers: dict[str, dict] = {}
    scores: dict[str, list[dict]] = {}
    accounts: dict[str, str] = {}  # response id -> account (user) id, to match purchases exactly instead of by email
    CHUNK = 100  # keeps the PostgREST `in` filter URL short
    for start in range(0, len(ids), CHUNK):
        chunk = ids[start:start + CHUNK]
        rows = _select_all(lambda c=chunk: supabase.table('assessment_responses').select('id, answers, locale, user_id').in_('id', c))
        for r in rows:
            answers[r['id']] = {"answers": r.get('answers') or {}, "locale": r.get('locale')}
            if r.get('user_id'):
                accounts[r['id']] = r['user_id']
        res = _select_all(lambda c=chunk: supabase.table('assessment_results')
                          .select('response_id, framework, dimension, raw_score, normalized_score')
                          .in_('response_id', c).order('response_id'))
        for r in res:
            scores.setdefault(r['response_id'], []).append({
                "framework": r.get('framework'), "dimension": r.get('dimension'),
                "raw_score": r.get('raw_score'), "normalized_score": r.get('normalized_score'),
            })
    # The top 3 of RIASEC / values / strengths exactly as the report ranks them (population-adjusted, so it can differ
    # from the three highest raw scores). Lets the Excel show the rank next to each score.
    top: dict[str, dict] = {}
    for rid, rows in scores.items():
        try:
            summary = build_framework_output(rows)
            top[rid] = {
                'riasec': (summary.get('riasec') or {}).get('top_types', []),
                'values': (summary.get('values') or {}).get('top_values', []),
                'strengths': (summary.get('strengths') or {}).get('top_strengths', []),
            }
        except Exception:
            top[rid] = {}
    # Discount codes used on orders by these accounts, keyed by order_ref. Best effort: the export still works without it.
    discounts: dict[str, dict] = {}
    try:
        uids = list(dict.fromkeys(accounts.values()))
        for start in range(0, len(uids), CHUNK):
            chunk = uids[start:start + CHUNK]
            reds = _select_all(lambda c=chunk: supabase.table('discount_redemptions')
                               .select('order_ref, code_id, status, original_amount, discount_amount, final_amount, currency')
                               .in_('user_id', c))
            code_ids = list({r['code_id'] for r in reds if r.get('code_id')})
            codes: dict[str, str] = {}
            for cs in range(0, len(code_ids), CHUNK):
                cc = code_ids[cs:cs + CHUNK]
                for row in _select_all(lambda cc=cc: supabase.table('discount_codes').select('id, code').in_('id', cc)):
                    codes[row['id']] = row.get('code')
            for r in reds:
                if r.get('order_ref'):
                    discounts[r['order_ref']] = {
                        "code": codes.get(r.get('code_id')), "status": r.get('status'), "currency": r.get('currency'),
                        "original_amount": r.get('original_amount'), "discount_amount": r.get('discount_amount'),
                        "final_amount": r.get('final_amount'),
                    }
    except Exception as e:
        print(f"export: discount lookup skipped: {e}")
    return {"answers": answers, "scores": scores, "top": top, "accounts": accounts, "discounts": discounts}


@app.get("/admin/career-recommendations")
def get_all_career_recommendations(_=Depends(require_admin)):
    """One page listing every submission's AI-generated career_recommendations
    (title/match_score/fit_summary/growth_note), so an admin can review everything
    that's been generated without opening each submission individually. Reads
    whatever's already cached (paid or free-tier column) rather than generating on
    demand for rows that haven't been viewed/downloaded yet — bulk-generating for
    every submission here would be slow and costly just to render a list."""
    rows = supabase.table('assessment_responses') \
        .select('id, full_name, email, created_at, ai_content_cache, ai_content_cache_free') \
        .order('created_at', desc=True).execute()
    return [
        {
            "id": r["id"],
            "full_name": r.get("full_name"),
            "email": r.get("email"),
            "created_at": r.get("created_at"),
            "career_recommendations": ((r.get("ai_content_cache") or r.get("ai_content_cache_free")) or {}).get("career_recommendations") or [],
        }
        for r in (rows.data or [])
    ]


@app.get("/assessment/allowance")
def assessment_allowance(user=Depends(get_current_user)):
    """Asked when the assessment page opens for a signed-in person, so a paid account whose one full report is used is told
    at the start (and pointed to that report) instead of after answering every question.
    has_access: the account can already go past the pay step (paid, company seat, admin), so the form hides the note on
    question 1 that says a payment comes later."""
    has_access = _has_paid_access(user)
    if _assessment_slots_left(user) != 0:
        return {"blocked": False, "latest_response_id": None, "has_access": has_access}
    latest = supabase.table('assessment_responses').select('id').eq('user_id', user.id) \
        .order('created_at', desc=True).limit(1).execute().data
    return {"blocked": True, "latest_response_id": latest[0]['id'] if latest else None, "has_access": has_access}

# ── Pay-to-continue inside the assessment ─────────────────────────────────────
# After the Interests & Personality chapter new people create an account and pay before the rest. app_settings.paywall_percent
# (0-100) is how many starters see that step: 0 = nobody (the old free flow), 100 = everybody (and /assessment/submit then
# refuses anyone without paid access). In between, the browser keeps a random bucket and compares it with this number.
PAYWALL_PERCENT_KEY = "paywall_percent"
_paywall_cache: dict[str, Any] = {"value": 0, "checked_at": None}

def _paywall_percent() -> int:
    now = datetime.now(timezone.utc)
    if _paywall_cache["checked_at"] and now - _paywall_cache["checked_at"] < _COACH_SWITCH_CACHE_TTL:
        return _paywall_cache["value"]
    try:
        row = supabase.table('app_settings').select('value').eq('key', PAYWALL_PERCENT_KEY).execute()
        raw = row.data[0]['value'] if row.data else 0
        value = max(0, min(100, int(raw))) if isinstance(raw, (int, float)) and not isinstance(raw, bool) else 0
    except Exception as e:
        print("Paywall percent lookup failed, defaulting to off:", repr(e))
        value = 0
    _paywall_cache.update(value=value, checked_at=now)
    return value

def _has_paid_access(user) -> bool:
    """Admins, and anyone whose effective tier is not free (bought Pathfinder or Launchpad, a company seat, or the admin
    test mode that unlocks everything)."""
    if not user:
        return False
    if (getattr(user, "app_metadata", None) or {}).get("role") == "admin":
        return True
    return get_effective_tier(user.id) != "free"

@app.get("/paywall-config")
def get_paywall_config():
    """Unauthenticated: the assessment page reads this to decide whether this visitor is asked to pay mid-way."""
    # reminder_email: whether the automatic "continue where you left off" email is on, so the coach only promises it when true
    return {"percent": _paywall_percent(), "reminder_email": _is_auto_abandoned_reminder_enabled()}

@app.get("/org-offer-check")
def org_offer_check(email: str = ""):
    """Does this email's domain have an open free-seat offer? Boolean only, so it never reveals the company."""
    return {"offer": _org_offer_for_email(email) is not None}

@app.get("/admin/paywall-percent")
def get_paywall_percent_admin(_=Depends(require_admin)):
    return {"percent": _paywall_percent()}

@app.post("/admin/paywall-percent")
def set_paywall_percent(body: PaywallPercentRequest, _=Depends(require_admin)):
    supabase.table('app_settings').upsert({
        'key': PAYWALL_PERCENT_KEY, 'value': body.percent,
        'updated_at': datetime.now(timezone.utc).isoformat(),
    }, on_conflict='key').execute()
    _paywall_cache.update(value=body.percent, checked_at=datetime.now(timezone.utc))
    return {"percent": body.percent}

# ── Launch price end date (shown on the pay gate) ─────────────────────────────
# app_settings.launch_price_ends_at = ISO date string. Missing/null = no deadline is shown anywhere.
LAUNCH_ENDS_KEY = "launch_price_ends_at"
_launch_cache: dict[str, Any] = {"value": None, "checked_at": None}

def _launch_price_ends_at() -> str | None:
    now = datetime.now(timezone.utc)
    if _launch_cache["checked_at"] and now - _launch_cache["checked_at"] < _COACH_SWITCH_CACHE_TTL:
        return _launch_cache["value"]
    try:
        row = supabase.table('app_settings').select('value').eq('key', LAUNCH_ENDS_KEY).execute()
        raw = row.data[0]['value'] if row.data else None
        value = raw if isinstance(raw, str) and raw.strip() else None
    except Exception as e:
        print("Launch price date lookup failed, defaulting to hidden:", repr(e))
        value = None
    _launch_cache.update(value=value, checked_at=now)
    return value

class LaunchOfferRequest(BaseModel):
    ends_at: str | None = Field(default=None, max_length=40)   # ISO date, or null to hide

def _launch_price_active() -> bool:
    """True while the launch price applies: no end date set (the date is hidden), or the end date is still ahead. Once the date
    passes, everything is charged and shown at the standard price. Moving the date in Admin extends the launch price."""
    ends = _launch_price_ends_at()
    if not ends:
        return True
    try:
        return datetime.fromisoformat(ends.replace('Z', '+00:00')) > datetime.now(timezone.utc)
    except ValueError:
        return True   # an unreadable date never raises a price

@app.get("/launch-offer-config")
def get_launch_offer_config():
    """Unauthenticated: the pay gate reads this. ends_at null = no deadline shown. active = the launch price still applies."""
    return {"ends_at": _launch_price_ends_at(), "active": _launch_price_active()}

@app.get("/admin/launch-offer")
def get_launch_offer_admin(_=Depends(require_admin)):
    return {"ends_at": _launch_price_ends_at()}

@app.post("/admin/launch-offer")
def set_launch_offer(body: LaunchOfferRequest, _=Depends(require_admin)):
    value = None
    if body.ends_at:
        try:
            value = datetime.fromisoformat(body.ends_at.replace('Z', '+00:00')).isoformat()
        except ValueError:
            raise HTTPException(status_code=422, detail="Invalid date")
    supabase.table('app_settings').upsert({
        'key': LAUNCH_ENDS_KEY, 'value': value,
        'updated_at': datetime.now(timezone.utc).isoformat(),
    }, on_conflict='key').execute()
    _launch_cache.update(value=value, checked_at=datetime.now(timezone.utc))
    return {"ends_at": value}


# ── Coach messages editable in Admin ───────────────────────────────────────────
# The frontend keeps the default wording of every coach line (keyed by the brief's message IDs). Whatever is saved here
# replaces a line's English and/or Arabic text, so content can change without a release. Also holds the two work-style
# thresholds the personal hints use. Copy rules from the brief are enforced on save: no "free" / مجاناً, no em dashes.
COACH_SCRIPT_KEY = "coach_script_overrides"
_coach_script_cache: dict[str, Any] = {"value": None, "checked_at": None}
_SCRIPT_ID = re.compile(r'^[A-Za-z0-9._-]{1,48}$')
_SCRIPT_BANNED = re.compile(r'\bfree\b|مجان|\u2014', re.IGNORECASE)
DEFAULT_COACH_SCRIPT = {"messages": {}, "trait_high": 4.5, "trait_low": 2.5}

def _coach_script_settings() -> dict:
    now = datetime.now(timezone.utc)
    if _coach_script_cache["checked_at"] and now - _coach_script_cache["checked_at"] < _COACH_SWITCH_CACHE_TTL:
        return _coach_script_cache["value"]
    try:
        row = supabase.table('app_settings').select('value').eq('key', COACH_SCRIPT_KEY).execute()
        raw = row.data[0]['value'] if row.data else None
        value = {**DEFAULT_COACH_SCRIPT, **raw} if isinstance(raw, dict) else dict(DEFAULT_COACH_SCRIPT)
    except Exception as e:
        print("Coach script lookup failed, using the built-in wording:", repr(e))
        value = dict(DEFAULT_COACH_SCRIPT)
    _coach_script_cache.update(value=value, checked_at=now)
    return value

class CoachScriptRequest(BaseModel):
    messages: dict[str, dict[str, str]] = Field(default_factory=dict)
    trait_high: float = 4.5
    trait_low: float = 2.5

@app.get("/coach-script")
def get_coach_script():
    """Unauthenticated: the assessment and pay gate read this on load. Empty messages = the built-in wording."""
    return _coach_script_settings()

@app.get("/admin/coach-script")
def get_coach_script_admin(_=Depends(require_admin)):
    return _coach_script_settings()

@app.post("/admin/coach-script")
def set_coach_script(body: CoachScriptRequest, _=Depends(require_admin)):
    if len(body.messages) > 400:
        raise HTTPException(status_code=422, detail="Too many messages")
    clean: dict[str, dict[str, str]] = {}
    for mid, langs in body.messages.items():
        if not _SCRIPT_ID.match(mid):
            raise HTTPException(status_code=422, detail=f"Invalid message ID: {mid[:30]}")
        entry: dict[str, str] = {}
        for lang, text in langs.items():
            if lang not in ("en", "ar"):
                raise HTTPException(status_code=422, detail=f"{mid}: language must be en or ar")
            text = text.strip()
            if not text:
                continue   # empty = back to the built-in wording
            if len(text) > 1500:
                raise HTTPException(status_code=422, detail=f"{mid} ({lang}): too long")
            if _SCRIPT_BANNED.search(text):
                raise HTTPException(status_code=422, detail=f"{mid} ({lang}): never use \"free\" / مجاناً, and no em dashes")
            entry[lang] = text
        if entry:
            clean[mid] = entry
    if not (1.0 < body.trait_low < body.trait_high < 6.0):
        raise HTTPException(status_code=422, detail="Thresholds must satisfy 1 < low < high < 6")
    value = {"messages": clean, "trait_high": body.trait_high, "trait_low": body.trait_low}
    supabase.table('app_settings').upsert({
        'key': COACH_SCRIPT_KEY, 'value': value,
        'updated_at': datetime.now(timezone.utc).isoformat(),
    }, on_conflict='key').execute()
    _coach_script_cache.update(value=value, checked_at=datetime.now(timezone.utc))
    return value

def _latest_completed_id(user_id: str) -> str | None:
    rows = supabase.table('assessment_responses').select('id').eq('user_id', user_id).eq('completed', True) \
        .order('created_at', desc=True).limit(1).execute().data
    return rows[0]['id'] if rows else None

@app.post("/assessment/partial")
def save_partial_assessment(body: PartialSaveRequest, user=Depends(get_current_user), _beta=Depends(require_beta_open)):
    """Saves the answers so far to the signed-in account as an unfinished assessment (completed=false), so checkout has an
    assessment to point at and the person can carry on after paying. Calling it again updates the same row. The final
    /assessment/submit replaces it with the finished one."""
    _require_minimum_age(body.age, body.email, user)
    if _assessment_slots_left(user) == 0:
        raise HTTPException(status_code=409, detail="retake_not_included")
    if len(json.dumps(body.answers, default=str)) > DRAFT_MAX_ANSWERS_BYTES:
        raise HTTPException(status_code=413, detail="Too large")
    # An account that already has a finished (free) result unlocks that one by paying. A paid account holds one full report,
    # so paying here and then finishing a second assessment would be refused at the end: do not take the money for it.
    if not _has_paid_access(user) and _latest_completed_id(user.id):
        raise HTTPException(status_code=409, detail="already_has_assessment")
    fields = {
        'full_name': body.full_name, 'email': body.email.strip().lower(), 'country': body.country,
        'nationality': body.nationality, 'age': body.age, 'current_stage': body.current_stage,
        'answers': body.answers, 'locale': body.locale if body.locale in ('en', 'ar') else 'en',
        'completed': False, 'user_id': user.id,
    }
    existing = supabase.table('assessment_responses').select('id').eq('user_id', user.id).eq('completed', False) \
        .order('created_at', desc=True).limit(1).execute().data
    if existing:
        response_id = existing[0]['id']
        supabase.table('assessment_responses').update(fields).eq('id', response_id).execute()
    else:
        inserted = supabase.table('assessment_responses').insert(fields).execute().data
        if not inserted:
            raise HTTPException(status_code=500, detail="Failed to save")
        response_id = inserted[0]['id']
    return {"response_id": response_id, "has_access": _has_paid_access(user)}

@app.get("/assessment/gate")
def assessment_gate(background_tasks: BackgroundTasks, user=Depends(get_current_user)):
    """Asked at the pay-to-continue step and again after returning from the shop: can this person go on without paying
    (already paid, company seat, admin)? Also hands back their saved partial assessment, if any, so the form can pick up
    from it on another device."""
    grant = _apply_org_grant(user, background_tasks)   # a company seat unlocks the report, so no payment is asked
    partial = supabase.table('assessment_responses').select('id, answers, locale').eq('user_id', user.id).eq('completed', False) \
        .order('created_at', desc=True).limit(1).execute().data
    return {
        "has_access": _has_paid_access(user),
        "org_granted": bool(grant.get("org_granted")),
        "org_status": grant.get("status"),
        "response_id": partial[0]['id'] if partial else None,
        "answers": partial[0]['answers'] if partial else None,
        "slots_left": _assessment_slots_left(user),
        # A finished result the account already owns: paying unlocks that one, so the gate points there instead.
        "latest_completed_id": _latest_completed_id(user.id),
    }

@app.post("/assessment/check-existing")
def check_existing(body: CheckExistingRequest, user=Depends(get_optional_user), _beta=Depends(require_beta_open)):
    result = supabase.rpc('check_existing_response', {
        'p_email': body.email,
        # No phone given -> NULL, which never equals a stored phone. An empty string would match every phone-less row.
        'p_phone': (body.phone or '').strip() or None,
    }).execute()

    if not result.data:
        return None

    row = supabase.table('assessment_responses').select('user_id, completed').eq('id', result.data).single().execute()
    # An unfinished assessment saved at the pay-to-continue step has no results to show: it is not "a previous result".
    if row.data and row.data.get('completed') is False:
        return None
    owner_id = row.data.get('user_id') if row.data else None
    # Only tell the caller "this email already has an account, log in" when
    # it's actually someone else's account — otherwise a logged-in user
    # retaking their own assessment (QD2 pre-filled with their own email)
    # gets told to sign in while already signed in as that exact account.
    if owner_id and not (user and user.id == owner_id):
        return {"id": None, "claimed": True}

    # A signed-in paid account that has used its one full report: the form hides "retake" (submit refuses it anyway).
    return {"id": result.data, "retake_blocked": bool(user and owner_id == user.id and _assessment_slots_left(user) == 0)}


DRAFT_MAX_AGE_DAYS = 30
DRAFT_MAX_ANSWERS_BYTES = 100_000   # a full assessment is a few tens of KB


@app.post("/assessment/draft")
def save_assessment_draft(body: DraftSaveRequest, _beta=Depends(require_beta_open)):
    """Autosave of an in-progress assessment. The first call (no resume_token) creates a row and returns its token;
    later calls send that token to update the same row. The token is the only credential for reading it back, and
    there is deliberately no lookup by email (that would let anyone read someone else's answers)."""
    if len(json.dumps(body.answers, default=str)) > DRAFT_MAX_ANSWERS_BYTES:
        raise HTTPException(status_code=413, detail="Draft too large")
    fields = {
        'email': body.email.strip().lower(),
        'full_name': body.full_name,
        'locale': body.locale or 'en',
        'answers': body.answers,
        'current_index': body.current_index,
        'revealed_frameworks': body.revealed_frameworks,
        'total_questions': body.total_questions,
        'last_activity_at': datetime.now(timezone.utc).isoformat(),
    }
    if body.resume_token:
        updated = supabase.table('assessment_drafts').update(fields) \
            .eq('resume_token', body.resume_token).execute()
        if updated.data:
            return {"resume_token": body.resume_token}
        # unknown/expired token (e.g. the row was deleted after an earlier submit): start a new draft instead
    token = secrets.token_urlsafe(32)
    supabase.table('assessment_drafts').insert({**fields, 'resume_token': token}).execute()
    return {"resume_token": token}


@app.get("/assessment/draft/{token}")
def get_assessment_draft(token: str):
    # Expiry is decided in the query (not by parsing the stored timestamp in Python): Postgres trims trailing zeros
    # from fractional seconds, and older Python versions' fromisoformat() rejects some of those forms.
    cutoff = (datetime.now(timezone.utc) - timedelta(days=DRAFT_MAX_AGE_DAYS)).isoformat()
    rows = supabase.table('assessment_drafts') \
        .select('answers, current_index, revealed_frameworks, total_questions') \
        .eq('resume_token', token).gte('last_activity_at', cutoff).limit(1).execute().data
    if not rows:
        raise HTTPException(status_code=404, detail="Draft not found")
    row = rows[0]
    return {
        "answers": row['answers'],
        "current_index": row['current_index'],
        "revealed_frameworks": row['revealed_frameworks'],
        "total_questions": row['total_questions'],
    }


@app.post("/assessment/draft/discard")
def discard_assessment_draft(body: DraftDiscardRequest):
    """'Start fresh' on the resume prompt: forget the draft so no reminder is sent for it."""
    supabase.table('assessment_drafts').delete().eq('resume_token', body.resume_token).execute()
    return {"status": "discarded"}


MAX_RESULT_EMAILS_PER_ADDRESS_PER_DAY = 3

@app.post("/assessment/submit")
def submit_assessment(body: SubmitRequest, background_tasks: BackgroundTasks, user=Depends(get_optional_user), _beta=Depends(require_beta_open)):
    _require_minimum_age(body.age, body.email, user)
    # A paid account has used its one full report: no new assessment (a retake would build another full AI report).
    if user and _assessment_slots_left(user) == 0:
        raise HTTPException(status_code=409, detail="retake_not_included")
    # Pay-to-continue is on for everybody (paywall_percent = 100): only accounts with paid access can finish. Below 100 it
    # is an A/B test decided in the browser, so the old free path stays open for the other group.
    # A typed email whose domain has an open company free-seat offer is let through: the full report still needs a
    # confirmed email and a free seat (claimed on the results page), so this only opens the free snapshot.
    if _paywall_percent() >= 100 and not _has_paid_access(user):
        # Either the account's email or the one typed in the form (the browser skipped the gate on the typed one).
        emails = [getattr(user, "email", None), body.answers.get('QD2')]
        if not any(isinstance(e, str) and _org_offer_for_email(e) for e in emails):
            raise HTTPException(status_code=402, detail="payment_required")
    # Score it first, before writing anything — a payload with no recognizable
    # question answers can't be scored, so reject cleanly instead of leaving
    # an orphaned response row with no results.
    # Optional "field you have in mind" (QOFIELD): keep only a cleaned label, drop it if it fails the checks. It
    # is never scored; it later feeds an AI prompt, so what is stored is the whitelisted, length-limited text.
    field_in_mind = clean_direction_label(body.answers.get('QOFIELD'))
    if field_in_mind:
        body.answers['QOFIELD'] = field_in_mind
    else:
        body.answers.pop('QOFIELD', None)
    # Text typed under any "Other (type your own)" option is cleaned once here, before it is stored, because it later
    # feeds AI prompts: unusable text (empty, profane, off-topic) is dropped rather than kept.
    for key in [k for k in body.answers if isinstance(k, str) and k.endswith('_other')]:
        cleaned = clean_typed_text(body.answers.get(key))
        if cleaned:
            body.answers[key] = cleaned
        else:
            body.answers.pop(key, None)
    # English twins of the typed texts that are in Arabic (QOFIELD_en, QO5_other_en, QO6_other_en): career matching compares
    # English words, so without them an Arabic "الطاقة" can never match "Energy Engineer". Anything the client sent under
    # these names is discarded first; the translation is best-effort and never blocks the submit.
    from report_generator import translate_typed_labels, TYPED_LABEL_KEYS
    for key in TYPED_LABEL_KEYS:
        body.answers.pop(f"{key}_en", None)
    try:
        for key, english in translate_typed_labels({k: body.answers.get(k) for k in TYPED_LABEL_KEYS}).items():
            body.answers[f"{key}_en"] = english
    except Exception as e:
        print("Typed-label translation failed (continuing without):", e)
    # why_here is printed in the report prompt; it only ever holds an option value, so anything else becomes 'other'.
    if body.why_here not in WHY_HERE_VALUES:
        body.why_here = 'other'
    results = compute_scores(body.answers)
    if not results:
        raise HTTPException(status_code=422, detail="No scoreable answers found in payload")
    summary = build_framework_output(results)

    # Save to DB — telemetry_session_id isn't a real column on
    # assessment_responses, it's only used below to link telemetry rows.
    result = supabase.rpc('insert_assessment_response', {
        'payload': body.model_dump(exclude={'telemetry_session_id'})
    }).execute()

    response_id = result.data
    if not response_id:
        raise HTTPException(status_code=500, detail="Failed to insert assessment response")

    if user:
        supabase.table('assessment_responses') \
            .update({'user_id': user.id}) \
            .eq('id', response_id).execute()
        _apply_org_grant(user)   # free-seat offer for the user's email domain (best-effort, never blocks the submit)
        # The unfinished copy saved at the pay-to-continue step is replaced by this finished one.
        try:
            supabase.table('assessment_responses').delete().eq('user_id', user.id).eq('completed', False) \
                .neq('id', response_id).execute()
        except Exception as e:
            print("Failed to remove the partial assessment:", repr(e))

    # Best-effort: link any telemetry events sent during the assessment (device
    # type, break-panel plays, per-question pacing) to this submission. Never
    # allowed to fail the actual submit.
    if body.telemetry_session_id:
        try:
            supabase.table('assessment_telemetry_events') \
                .update({'response_id': response_id}) \
                .eq('session_id', body.telemetry_session_id).execute()
        except Exception as e:
            print("Failed to link telemetry events:", e)

    # The assessment is finished — drop any saved draft, which also cancels its "come back and finish" reminder.
    try:
        supabase.table('assessment_drafts').delete().eq('email', body.email.strip().lower()).execute()
    except Exception as e:
        print("Failed to clear assessment draft:", e)

    rows = [{**r, "response_id": response_id} for r in results]
    # Insert results
    supabase.table('assessment_results').upsert(rows, on_conflict='response_id,framework,dimension').execute()

    # requestWithRetry on the frontend (src/lib/api.ts) resubmits this exact request on a
    # dropped connection or a stray 401 — the RPC above has no idempotency key, so a retry
    # creates a second assessment_responses row. Without this guard that would queue both
    # post-submit emails a second time; skip them if an earlier row for the same email
    # already landed in the last few minutes (a genuine retake days later still gets emailed).
    recent_duplicate = supabase.table('assessment_responses') \
        .select('id') \
        .eq('email', body.email) \
        .neq('id', response_id) \
        .gte('created_at', (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()) \
        .limit(1).execute()

    # Nobody can use this open form to flood one inbox: after a few reports for the same address in a day the
    # results email is skipped (the person still sees their results on screen and can retrieve the link later).
    day_count = supabase.table('assessment_responses') \
        .select('id', count='exact') \
        .eq('email', body.email) \
        .gte('created_at', (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat()) \
        .execute().count or 0

    if not recent_duplicate.data and day_count <= MAX_RESULT_EMAILS_PER_ADDRESS_PER_DAY:
        # locale is free-text from the client (SubmitRequest.locale) — clamp it before it
        # becomes part of a URL embedded in an email, rather than trusting it verbatim.
        locale = body.locale if body.locale in ('en', 'ar') else 'en'
        frontend_base = os.getenv('FRONTEND_URL', '').rstrip('/')

        # ONE email per assessment: the results link plus the feedback form link (the stage-2 form, for everyone,
        # whether or not beta mode is on). The separate feedback emails below are disabled on purpose.
        results_template = supabase.table('email_templates').select('*').eq('key', 'results_ready').limit(1).execute()
        results_tmpl = results_template.data[0] if results_template.data else None
        if results_tmpl and results_tmpl.get('is_active'):
            results_url = f"{frontend_base}/{locale}/results/{response_id}"
            feedback_url = f"{frontend_base}/{locale}/beta-feedback/{response_id}"
            background_tasks.add_task(send_results_ready_email, body.email, body.full_name, results_url, locale, results_tmpl, supabase, feedback_url)

        # --- previous behaviour (two emails), kept for reference ---
        # results_template = supabase.table('email_templates').select('*').eq('key', 'results_ready').limit(1).execute()
        # results_tmpl = results_template.data[0] if results_template.data else None
        # if results_tmpl and results_tmpl.get('is_active'):
        #     results_url = f"{frontend_base}/{locale}/results/{response_id}"
        #     background_tasks.add_task(send_results_ready_email, body.email, body.full_name, results_url, locale, results_tmpl, supabase)

        # # Beta cohort gets the dedicated stage-2 feedback link instead of the
        # # generic feedback form — same email slot, different template/target.
        # if _is_test_mode_enabled():
        #     beta_feedback_template = supabase.table('email_templates').select('*').eq('key', 'beta_feedback_stage2').limit(1).execute()
        #     beta_feedback_tmpl = beta_feedback_template.data[0] if beta_feedback_template.data else None
        #     if beta_feedback_tmpl and beta_feedback_tmpl.get('is_active'):
        #         beta_feedback_url = f"{frontend_base}/{locale}/beta-feedback/{response_id}"
        #         beta_results_url = f"{frontend_base}/{locale}/results/{response_id}"
        #         beta_first_name = (body.full_name or '').strip().split(' ')[0]
        #         background_tasks.add_task(send_beta_feedback_email, body.email, beta_first_name, beta_feedback_url, locale, beta_feedback_tmpl, supabase, beta_results_url)
        # else:
        #     feedback_template = supabase.table('email_templates').select('*').eq('key', 'feedback_request').limit(1).execute()
        #     feedback_tmpl = feedback_template.data[0] if feedback_template.data else None
        #     if feedback_tmpl and feedback_tmpl.get('is_active'):
        #         feedback_url = f"{frontend_base}/{locale}/feedback"
        #         background_tasks.add_task(send_feedback_email, body.email, body.full_name, feedback_url, locale, feedback_tmpl, supabase)


    # Return summary
    return {"response_id": response_id, "summary": summary, "claim_token": _claim_token(str(response_id))}


@app.get("/assessment/{response_id}/answers")
def get_assessment_answers(response_id: str, _=Depends(require_admin)):
    """Raw per-question answers as submitted, keyed by question id (Q1, QO1, ...).
    Admin-only — lets staff compare a submission's actual answers against its
    scored results/AI content, which the question labels/options to render them
    against (src/data/questions.ts) already live on the frontend."""
    row = supabase.table('assessment_responses') \
        .select('answers') \
        .eq('id', response_id) \
        .single() \
        .execute()
    if not row.data:
        raise HTTPException(status_code=404, detail="Response not found")
    return {"answers": row.data.get('answers') or {}}


@app.post("/assessment/{response_id}/score")
def score_assessment(response_id:str, _=Depends(require_admin)):
    row = supabase.table('assessment_responses') \
        .select('answers') \
        .eq('id', response_id) \
        .single() \
        .execute()
    if not row.data:
        raise HTTPException(status_code=404, detail="Response not found")

    answers = row.data['answers']
    results = compute_scores(answers)
    summary = build_framework_output(results)

    rows_to_insert = [
        {**r, 'response_id': response_id}
        for r in results
    ]
    supabase.table('assessment_results').upsert(rows_to_insert, on_conflict='response_id,framework,dimension').execute()

    return {'scored': len(rows_to_insert), 'results': results, 'summary': summary}


@app.delete("/assessment/{response_id}")
def delete_assessment(response_id: str, _=Depends(require_admin)):
    # 1. Get the email first
    row = supabase.table('assessment_responses').select('email').eq('id', response_id).single().execute()
    if not row.data:
        raise HTTPException(status_code=404, detail="Not Found")

    email = row.data['email']

    # 2. Delete results
    supabase.table('assessment_results').delete().eq('response_id',response_id).execute()

    # 3. Delete onet link if exists
    if email:
        supabase.table('onet_links').delete().eq('email', email).execute()

    # Delete the response
    supabase.table('assessment_responses').delete().eq('id', response_id).execute()

    return {"deleted": response_id}
    

@app.get("/onet")
def get_onet_links(_=Depends(require_admin)):
    links = supabase.table('onet_links').select('*').order('created_at', desc=True).execute()
    emails = [l['email'] for l in links.data] if links.data else []
    assessment_emails = []
    name_map = {}
    if emails:
        responses = supabase.table('assessment_responses').select('email, full_name').in_('email', emails).eq('completed', True).execute()
        assessment_emails = [r['email'] for r in responses.data] if responses.data else []
        name_map = {r['email']: r['full_name'] for r in responses.data} if responses.data else {}
    result = [{**l, 'has_assessment': l['email'] in assessment_emails, 'name': name_map.get(l['email'])} for l in (links.data or [])]
    return result


@app.post("/onet")
def add_onet_link(body: OnetLinkRequest, _=Depends(require_admin)):
    data = supabase.table('onet_links').insert({
        'email': body.email.lower().strip(),
        'onet_url': body.onet_url,
        'label': body.label,
    }).execute()
    if not data.data:
        raise HTTPException(status_code=500, detail="Failed to insert onet link")
    return data.data[0]


@app.delete("/onet/{onet_id}")
def delete_onet_link(onet_id: str, _=Depends(require_admin)):
    supabase.table('onet_links').delete().eq('id', onet_id).execute()
    return {"deleted": onet_id}


_ASSESSMENT_TOTAL_TTL = timedelta(hours=1)
_assessment_total_cache: dict = {"value": 0, "checked_at": None}

def _count_people_assessed() -> int:
    """Distinct people (by email) with a finished assessment. Unfinished rows (the pay-to-continue partial copy) are not counted."""
    emails: set[str] = set()
    start, page = 0, 1000
    while start < 50000:   # a hard stop so a runaway table can never loop forever
        rows = supabase.table('assessment_responses').select('email').or_('completed.is.null,completed.eq.true') \
            .order('created_at').range(start, start + page - 1).execute().data or []
        emails.update((r.get('email') or '').strip().lower() for r in rows if r.get('email'))
        if len(rows) < page:
            break
        start += page
    return len(emails)

@app.get("/stats/assessment-total")
def get_assessment_total():
    """Public: how many people have taken the assessment, for the landing page. Cached for an hour; on a lookup failure the
    last known number is served (0 before the first success, and the page shows nothing for 0)."""
    now = datetime.now(timezone.utc)
    checked = _assessment_total_cache["checked_at"]
    if checked is None or now - checked > _ASSESSMENT_TOTAL_TTL:
        try:
            _assessment_total_cache.update(value=_count_people_assessed(), checked_at=now)
        except Exception as e:
            print("assessment total lookup failed:", repr(e))
            _assessment_total_cache["checked_at"] = now - _ASSESSMENT_TOTAL_TTL + timedelta(minutes=2)   # retry in 2 minutes
    return {"count": int(_assessment_total_cache["value"])}


@app.get("/stats/recent-completions")
def get_recent_completions():
    one_hour_ago = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    result = supabase.table('assessment_responses') \
        .select('id', count='exact') \
        .eq('completed', True) \
        .gte('created_at', one_hour_ago) \
        .execute()
    return {"count": result.count or 0}


PAY_GATE_LIVE_AT = '2026-10-28T10:26'   # UTC; the pay-to-continue step went live then

def _stage1_required(user, owner_id, created_at) -> bool:
    """The pre-result questions are compulsory for the person's own report, for assessments started since the pay gate
    went live. Admins previewing a report, other viewers, anonymous reports and earlier reports are not held back."""
    return bool(user and owner_id and user.id == owner_id and not _is_admin(user)
                and (created_at or '') >= PAY_GATE_LIVE_AT)

@app.get("/assessment/{response_id}/results")
def get_results(response_id: str, background_tasks: BackgroundTasks, user=Depends(get_optional_user)):
    profile = _execute_with_retry(supabase.table('assessment_responses')
        .select('email, user_id, locale, current_stage, full_name, created_at, completed')
        .eq('id', response_id).single())
    if not profile.data:
        raise HTTPException(status_code=404, detail="No results found for this response")
    _assert_can_view_shared(profile.data.get('user_id'), user)
    # An unfinished assessment (saved at the pay-to-continue step) has no scores, so it has no results page: the page sends
    # the person back to the assessment to carry on.
    if profile.data.get('completed') is False:
        raise HTTPException(status_code=409, detail="assessment_incomplete")

    rows = _execute_with_retry(supabase.table('assessment_results')
        .select('*')
        .eq('response_id', response_id))
    if not rows.data:
        raise HTTPException(status_code=404, detail="No results found for this response")

    summary = build_framework_output(rows.data)
    tier = get_effective_tier(profile.data.get('user_id'))
    owner_id = profile.data.get('user_id')
    # A free report opened by its own signed-in, verified owner: apply a company-domain free-seat offer now, so the report
    # is full on this very view (covers people who confirmed their email without passing through the dashboard).
    grant_status = None
    if tier == "free" and user and owner_id and user.id == owner_id:
        grant = _apply_org_grant(user, background_tasks)
        grant_status = grant.get("status")
        if grant.get("org_granted"):
            tier = get_effective_tier(owner_id)
    # A free report whose email domain has a free-seat offer: the page tells the reader that signing up unlocks the full
    # report. Same visibility rule as the email below (the owner, or a report nobody has claimed yet), so a shared link
    # never reveals which company the owner works for.
    org_offer = _org_offer_for_email(profile.data.get('email')) \
        if tier == "free" and grant_status not in ("revoked", "duplicate") and (not owner_id or _is_owner_or_admin(owner_id, user)) else None
    # Small extras the results page used to fetch with three separate requests (each one re-checked the login and
    # re-read the report). The old endpoints still exist; the page just no longer calls them.
    try:
        fb = supabase.table('beta_feedback').select('stage1_completed_at, result_stage_completed_at') \
            .eq('response_id', response_id).limit(1).execute()
        fb_row = fb.data[0] if fb.data else None
    except Exception as e:
        print("feedback status read failed:", repr(e))
        fb_row = None
    rec_items: list = []
    if not owner_id or _is_owner_or_admin(owner_id, user):   # same rule as GET /recommendation-feedback
        try:
            rec_items = supabase.table('recommendation_feedback').select('career_title,reason') \
                .eq('response_id', response_id).execute().data or []
        except Exception as e:
            print("recommendation_feedback read failed (table missing?):", e)
    try:
        recent = supabase.table('assessment_responses').select('id', count='exact').eq('completed', True) \
            .gte('created_at', (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()).execute().count or 0
    except Exception:
        recent = 0
    return {
        'feedback_status': {
            'stage1_completed': bool(fb_row and fb_row.get('stage1_completed_at')),
            'result_stage_completed': bool(fb_row and fb_row.get('result_stage_completed_at')),
            # The pre-result questions are compulsory for the person's own report, for assessments finished since the pay
            # gate went live (28 Oct 2026, 10:26 UTC). Admins previewing a report and earlier reports are not held back.
            'stage1_required': _stage1_required(user, owner_id, profile.data.get('created_at')),
        },
        'recommendation_feedback': rec_items,
        'recent_completions': recent,
        'results': rows.data, 'summary': summary,
        'email': profile.data.get('email') if (not profile.data.get('user_id') or _is_owner_or_admin(profile.data.get('user_id'), user)) else None,
        'tier': tier, 'locale': profile.data.get('locale') or 'en',
        'org_offer': org_offer,
        # Free reports made since the snapshot went live get the two-part snapshot; earlier ones keep their layout.
        'free_snapshot': free_snapshot_applies(profile.data.get('created_at')),
        # First name only, and only for the owner (or an anonymous report, like the email above)
        'first_name': ((profile.data.get('full_name') or '').strip().split(' ')[0] or None)
            if (not profile.data.get('user_id') or _is_owner_or_admin(profile.data.get('user_id'), user)) else None,
        'is_still_enrolled': profile.data.get('current_stage') in STILL_ENROLLED_STAGES,
        'route': resolve_route(profile.data.get('current_stage')),
        # Order of the report sections for this person (shared with the PDF; see content_policy.SECTION_ORDER).
        'section_order': section_order(profile.data.get('current_stage')),
        # Drives the beta feedback form on the frontend — only shown during the
        # beta window, distinct from a genuine paying launchpad tier.
        'beta_mode': _is_test_mode_enabled(),
    }

@app.get("/beta-feedback/{response_id}/riasec-summary")
def get_beta_feedback_riasec_summary(response_id: str):
    """Public, no-auth lookup of just the top RIASEC type — used to label the
    stage-2 beta feedback form ('you're an Investigator...'). The full
    /assessment/{id}/results endpoint requires the caller to be signed in as
    the response's owner (protecting the actual report), but the feedback
    link is sent to people who aren't expected to be logged in, so this
    endpoint intentionally skips that ownership check and returns nothing
    beyond the one label the page needs."""
    profile = _execute_with_retry(supabase.table('assessment_responses')
        .select('id')
        .eq('id', response_id).single())
    if not profile.data:
        raise HTTPException(status_code=404, detail="No results found for this response")

    rows = _execute_with_retry(supabase.table('assessment_results')
        .select('*')
        .eq('response_id', response_id))
    if not rows.data:
        raise HTTPException(status_code=404, detail="No results found for this response")

    summary = build_framework_output(rows.data)
    return {'top_type': (summary.get('riasec') or {}).get('top_types', [None])[0]}

@app.post("/feedback")
def submit_feedback(body: FeedbackRequest):
    result = supabase.table('feedback_responses').insert(body.model_dump()).execute()
    if not result.data:
        raise HTTPException(status_code=500, detail="Failed to insert feedback")
    return {"id": result.data[0]["id"]}

@app.get("/admin/feedback")
def get_feedback(_=Depends(require_admin)):
    data = supabase.table('feedback_responses') \
        .select('*') \
        .order('created_at', desc=True) \
        .execute()
    return data.data or []

@app.post("/bug-report")
def submit_bug_report(body: BugReportRequest, request: Request):
    row = body.model_dump()
    row['source'] = 'user'
    row['user_agent'] = request.headers.get('user-agent', '')[:500] or None
    result = supabase.table('bug_reports').insert(row).execute()
    if not result.data:
        raise HTTPException(status_code=500, detail="Failed to insert bug report")
    return {"id": result.data[0]["id"]}

@app.get("/admin/bug-reports")
def get_bug_reports(_=Depends(require_admin)):
    data = supabase.table('bug_reports') \
        .select('*') \
        .order('created_at', desc=True) \
        .execute()
    return data.data or []

@app.patch("/admin/bug-reports/{bug_id}")
def update_bug_report_status(bug_id: str, body: BugReportStatusUpdate, _=Depends(require_admin)):
    if body.status not in ('open', 'resolved'):
        raise HTTPException(status_code=400, detail="status must be 'open' or 'resolved'")
    result = supabase.table('bug_reports').update({'status': body.status}).eq('id', bug_id).execute()
    if not result.data:
        raise HTTPException(status_code=404, detail="Bug report not found")
    return {"ok": True}

@app.post("/beta-feedback/stage1")
def submit_beta_feedback_stage1(body: BetaFeedbackStage1Request, user=Depends(get_optional_user)):
    row = body.model_dump(exclude={'response_id'}, exclude_none=True)
    row['response_id'] = body.response_id
    if user:   # a later anonymous save (link opened signed out) must not unlink the account
        row['user_id'] = user.id
    row['plan_tier'] = _feedback_plan_tier(body.response_id)
    # s1_confidence was removed from F1 (14 Oct 2026), so it no longer counts toward completion.
    if all(row.get(k) is not None for k in ('s1_understood', 's1_intent', 's1_length')):
        row['stage1_completed_at'] = datetime.now(timezone.utc).isoformat()
    result = supabase.table('beta_feedback').upsert(row, on_conflict='response_id').execute()
    if not result.data:
        raise HTTPException(status_code=500, detail="Failed to save feedback")
    return {"ok": True}

@app.post("/beta-feedback/result-stage")
def submit_beta_feedback_result_stage(body: BetaFeedbackResultStageRequest, user=Depends(get_optional_user)):
    """Shown on the results page itself (never gating): accuracy, whether each career's
    reason was understood, how many careers they'd consider, and an optional note —
    asked right after someone has seen their report."""
    row = body.model_dump(exclude={'response_id'}, exclude_none=True)
    row['response_id'] = body.response_id
    if user:   # a later anonymous save (link opened signed out) must not unlink the account
        row['user_id'] = user.id
    row['plan_tier'] = _feedback_plan_tier(body.response_id)
    # The free snapshot form asks accuracy + self_understanding + unlock_intent; every other form asks the career pair.
    _needed = ('result_accuracy', 'self_understanding', 'unlock_intent') if body.result_stage_form_version == 'v5_free_snapshot' \
        else ('result_accuracy', 'career_explained', 'careers_seriously_considered')
    if all(row.get(k) is not None for k in _needed):
        row['result_stage_completed_at'] = datetime.now(timezone.utc).isoformat()
    result = supabase.table('beta_feedback').upsert(row, on_conflict='response_id').execute()
    if not result.data:
        raise HTTPException(status_code=500, detail="Failed to save feedback")
    return {"ok": True}

def _feedback_plan_tier(response_id: str) -> str:
    """'paid' when the person who took this assessment has bought Pathfinder or Launchpad, else
    'free'. Reads user_plans (real purchases) rather than get_effective_tier, which admin test
    mode inflates to launchpad. Stamped on every feedback save; the last save wins, so a free
    user who buys later is tagged paid on their next answer."""
    try:
        row = supabase.table('assessment_responses').select('user_id').eq('id', response_id).limit(1).execute()
        user_id = row.data[0].get('user_id') if row.data else None
        return 'paid' if user_id and _owns_pathfinder(user_id) else 'free'
    except Exception as e:
        print("Feedback plan tier lookup failed:", repr(e))
        return 'free'

@app.get("/beta-feedback/{response_id}/context")
def get_beta_feedback_context(response_id: str):
    """Public (the follow-up link is opened from email, often signed out). Tells the follow-up
    form which variant to show and which conditional questions apply: free vs paid, the language
    of the report (Q15 is Arabic-only), and whether a free user opened the AI Impact preview (Q11)."""
    profile = supabase.table('assessment_responses').select('locale').eq('id', response_id).limit(1).execute()
    if not profile.data:
        raise HTTPException(status_code=404, detail="No results found for this response")
    fb = supabase.table('beta_feedback').select('opened_ai_impact').eq('response_id', response_id).limit(1).execute()
    return {
        'plan_tier': _feedback_plan_tier(response_id),
        'report_locale': 'ar' if profile.data[0].get('locale') == 'ar' else 'en',
        'opened_ai_impact': bool(fb.data and fb.data[0].get('opened_ai_impact')),
    }

@app.post("/beta-feedback/{response_id}/ai-impact-opened")
def mark_ai_impact_opened(response_id: str):
    """The results page calls this the first time a reader expands an AI Impact row; it decides
    whether the free follow-up asks Q11. Only ever sets a flag."""
    known = supabase.table('assessment_responses').select('id').eq('id', response_id).limit(1).execute()
    if not known.data:   # no stray rows for ids that are not real responses
        raise HTTPException(status_code=404, detail="No results found for this response")
    supabase.table('beta_feedback').upsert(
        {'response_id': response_id, 'opened_ai_impact': True}, on_conflict='response_id').execute()
    return {"ok": True}

@app.get("/beta-feedback/{response_id}/status")
def get_beta_feedback_status(response_id: str, user=Depends(get_optional_user)):
    existing = supabase.table('beta_feedback') \
        .select('stage1_completed_at, result_stage_completed_at, stage2_completed_at') \
        .eq('response_id', response_id) \
        .limit(1).execute()
    row = existing.data[0] if existing.data else None
    return {
        "stage1_completed": bool(row and row.get('stage1_completed_at')),
        "result_stage_completed": bool(row and row.get('result_stage_completed_at')),
        "stage2_completed": bool(row and row.get('stage2_completed_at')),
    }

@app.get("/beta-feedback/{response_id}/stage2")
def get_beta_feedback_stage2(response_id: str, user=Depends(get_optional_user)):
    """Existing stage2 answers, if any, so the form can be re-opened pre-filled
    for editing rather than starting blank every time."""
    fields = list(BetaFeedbackStage2Request.model_fields.keys())
    fields.remove('response_id')
    existing = supabase.table('beta_feedback') \
        .select(','.join(fields)) \
        .eq('response_id', response_id) \
        .limit(1).execute()
    if not existing.data:
        return {}
    return {k: v for k, v in existing.data[0].items() if v is not None}

@app.post("/beta-feedback/stage2")
def submit_beta_feedback_stage2(body: BetaFeedbackStage2Request, user=Depends(get_optional_user)):
    row = body.model_dump(exclude={'response_id'}, exclude_none=True)
    row['response_id'] = body.response_id
    if user:   # a later anonymous save (link opened signed out) must not unlink the account
        row['user_id'] = user.id
    row['plan_tier'] = _feedback_plan_tier(body.response_id)
    row['stage2_completed_at'] = datetime.now(timezone.utc).isoformat()
    result = supabase.table('beta_feedback').upsert(row, on_conflict='response_id').execute()
    if not result.data:
        raise HTTPException(status_code=500, detail="Failed to save feedback")
    return {"ok": True}

@app.get("/admin/beta-feedback")
def get_beta_feedback(_=Depends(require_admin)):
    # beta_feedback has no name/email of its own — embed the owning
    # assessment_responses row (FK on response_id) so the admin list doesn't
    # need a second round-trip per row.
    data = _execute_with_retry(supabase.table('beta_feedback')
        .select('*, assessment_responses(full_name, email, locale, country, nationality, age, age_bracket, experience_level, current_stage, cohort_override)')
        .order('created_at', desc=True))
    return data.data or []

@app.post("/waitlist")
def join_waitlist(body: WaitlistRequest):
    try:
        result = supabase.table('waitlist_signups').insert(body.model_dump()).execute()
    except Exception as e:
        if 'duplicate key' in str(e).lower():
            return {"status": "already_joined"}
        raise HTTPException(status_code=500, detail="Failed to join waitlist")
    if not result.data:
        raise HTTPException(status_code=500, detail="Failed to join waitlist")
    return {"status": "joined", "id": result.data[0]["id"]}

@app.get("/admin/waitlist")
def get_waitlist(_=Depends(require_admin)):
    data = supabase.table('waitlist_signups') \
        .select('*') \
        .order('created_at', desc=True) \
        .execute()
    return data.data or []

def _abandoned_profile(answers) -> dict:
    """Who a dropped-off person is, read from their autosaved answers (QD3 phone, QO1 country, QO2 nationality, QO3 age,
    QO3B experience, QO4 stage). Anything they had not reached yet is None. Only these fields leave, never the answers."""
    a = answers if isinstance(answers, dict) else {}

    def text(key):
        v = a.get(key)
        return v.strip() if isinstance(v, str) and v.strip() else None

    age = None
    try:
        n = int(float(str(a.get('QO3')).strip()))
        age = n if 5 <= n <= 100 else None
    except (TypeError, ValueError):
        pass
    return {
        "phone": text('QD3'), "country": text('QO1'), "country_other": text('QO1_other'),
        "nationality": text('QO2'), "nationality_other": text('QO2_other'), "age": age,
        "experience_level": text('QO3B'), "current_stage": text('QO4'),
    }

@app.get("/admin/abandoned-assessments")
def get_abandoned_assessments(_=Depends(require_admin)):
    """Everyone who gave an email and started the assessment but never completed it: autosaved drafts
    (progress known) plus assessment_responses rows left completed=False. One row per email, newest activity
    first. Anyone who has a completed response is excluded."""
    completed = {(r.get('email') or '').strip().lower() for r in _select_all(
        lambda: supabase.table('assessment_responses').select('email').eq('completed', True).order('id'))}
    people: dict[str, dict] = {}

    try:
        drafts = _select_all(lambda: supabase.table('assessment_drafts')
            .select('email, full_name, locale, current_index, total_questions, last_activity_at, reminder_sent_at, answers')
            .order('last_activity_at', desc=True))
    except Exception as e:   # drafts table not migrated yet: still list the incomplete responses below
        print(f"abandoned-assessments: drafts unavailable: {e}")
        drafts = []
    for d in drafts:
        email = (d.get('email') or '').strip().lower()
        if not email or email in completed or email in people:
            continue   # newest draft per email wins
        total = d.get('total_questions') or 0
        people[email] = {
            "email": d['email'], "full_name": d.get('full_name'), "locale": d.get('locale'),
            "source": "draft", "current_index": d.get('current_index'), "total_questions": total or None,
            "progress_pct": round(100 * (d.get('current_index') or 0) / total) if total else None,
            "last_activity_at": d.get('last_activity_at'), "reminder_sent_at": d.get('reminder_sent_at'),
            **_abandoned_profile(d.get('answers')),
        }

    partial = _select_all(lambda: supabase.table('assessment_responses')
        .select('email, full_name, locale, created_at, phone, country, nationality, age, age_bracket, experience_level, current_stage')
        .eq('completed', False).not_.is_('email', 'null').order('id', desc=True))
    for r in partial:
        email = (r.get('email') or '').strip().lower()
        if not email or email in completed or email in people:
            continue
        people[email] = {
            "email": r['email'], "full_name": r.get('full_name'), "locale": r.get('locale'),
            "source": "response", "current_index": None, "total_questions": None, "progress_pct": None,
            "last_activity_at": r.get('created_at'), "reminder_sent_at": None,
            "phone": r.get('phone'), "country": r.get('country'), "country_other": None,
            "nationality": r.get('nationality'), "nationality_other": None, "age": r.get('age'), "age_bracket": r.get('age_bracket'),
            "experience_level": r.get('experience_level'), "current_stage": r.get('current_stage'),
        }

    return sorted(people.values(), key=lambda p: p.get('last_activity_at') or '', reverse=True)

@app.post("/partners")
def submit_partner_inquiry(body: PartnerRequest):
    result = supabase.table('partner_inquiries').insert(body.model_dump()).execute()
    if not result.data:
        raise HTTPException(status_code=500, detail="Failed to submit partner inquiry")
    return {"status": "submitted", "id": result.data[0]["id"]}

@app.get("/admin/partners")
def get_partner_inquiries(_=Depends(require_admin)):
    data = supabase.table('partner_inquiries') \
        .select('*') \
        .order('created_at', desc=True) \
        .execute()
    return data.data or []

@app.post("/waitlist/events")
def track_waitlist_event(body: WaitlistEventRequest):
    """Best-effort page-view/click tracking for the waitlist page — never
    fails the caller, since a dropped analytics event shouldn't break the page."""
    if body.event_type not in WAITLIST_EVENT_TYPES:
        raise HTTPException(status_code=400, detail="Invalid event_type")
    try:
        supabase.table('waitlist_events').insert(body.model_dump()).execute()
    except Exception as e:
        print("Failed to record waitlist event:", e)
    return {"status": "ok"}

@app.post("/featured-course/events")
def track_featured_course_event(body: FeaturedCourseEventRequest):
    """Best-effort view/click tracking for the featured course card on the results page — never fails the caller."""
    if body.event_type not in ("view", "click"):
        raise HTTPException(status_code=400, detail="Invalid event_type")
    try:
        supabase.table('featured_course_events').insert({
            "event_type": body.event_type,
            "course_key": body.course_key[:80],
            "response_id": (body.response_id or None) and body.response_id[:64],
            "tier": (body.tier or None) and body.tier[:20],
            "locale": (body.locale or None) and body.locale[:5],
        }).execute()
    except Exception as e:
        print("Failed to record featured course event:", e)
    return {"status": "ok"}

@app.get("/admin/featured-course-events")
def get_featured_course_events(_=Depends(require_admin)):
    data = supabase.table('featured_course_events') \
        .select('*') \
        .order('created_at', desc=True) \
        .limit(20000) \
        .execute()
    return data.data or []

@app.post("/assessment/telemetry")
def track_assessment_telemetry(body: TelemetryBatchRequest):
    """Best-effort behavioral telemetry for the assessment flow (device type,
    break-panel plays, per-question pacing) — batched client-side, so one call
    can carry several events. A malformed batch still gets a 422 (FastAPI/
    Pydantic validate the request before this body runs), but the frontend
    queue (src/lib/telemetry.ts) swallows any error from this call, so a
    dropped or rejected analytics batch never surfaces to, or interrupts,
    someone mid-assessment. Unknown event_type values are dropped rather than
    rejecting the whole batch, so one bad event can't sink the rest."""
    rows = [
        {
            'session_id': body.session_id,
            'device_type': body.device_type,
            'locale': body.locale,
            'event_type': e.event_type,
            'question_id': e.question_id,
            'activity_kind': e.activity_kind,
            'duration_ms': e.duration_ms,
            'payload': e.payload,
        }
        for e in body.events
        if e.event_type in TELEMETRY_EVENT_TYPES
    ]
    if rows:
        try:
            supabase.table('assessment_telemetry_events').insert(rows).execute()
        except Exception as e:
            print("Failed to record assessment telemetry:", e)
    return {"status": "ok"}

@app.get("/admin/telemetry-events")
def get_telemetry_events(_=Depends(require_admin)):
    data = supabase.table('assessment_telemetry_events') \
        .select('*, assessment_responses(full_name, email)') \
        .order('created_at', desc=True) \
        .limit(20000) \
        .execute()
    return data.data or []

def _count(table: str, **filters) -> int:
    query = supabase.table(table).select('id', count='exact')
    for field, value in filters.items():
        query = query.eq(field, value)
    return query.execute().count or 0

def _count_since(table: str, since: str) -> int:
    return supabase.table(table).select('id', count='exact').gte('created_at', since).execute().count or 0

def _safe_stat(label: str, fn, default):
    try:
        return fn()
    except Exception as e:
        print(f"dashboard stat '{label}' failed: {type(e).__name__}: {e}")
        return default

_dashboard_stats_cache: dict[str, Any] = {"value": None, "computed_at": None}
_DASHBOARD_STATS_CACHE_TTL = timedelta(seconds=60)

def _build_dashboard_stats() -> dict:
    """Cached wrapper — the underlying query runs 10+ sequential Supabase
    round-trips (two of which page through the *entire* waitlist_signups
    table), which can take long enough to blow past the public share page's
    15s fetch timeout on a cold hit. A dashboard of aggregate counts doesn't
    need per-second freshness, so serve a 60s-stale copy instead of
    recomputing on every request."""
    now = datetime.now(timezone.utc)
    if _dashboard_stats_cache["computed_at"] and now - _dashboard_stats_cache["computed_at"] < _DASHBOARD_STATS_CACHE_TTL:
        return _dashboard_stats_cache["value"]
    value = _compute_dashboard_stats()
    _dashboard_stats_cache["value"] = value
    _dashboard_stats_cache["computed_at"] = now
    return value

def _compute_dashboard_stats() -> dict:
    now = datetime.now(timezone.utc)
    today_start = now.replace(hour=0, minute=0, second=0, microsecond=0).isoformat()
    week_start = (now - timedelta(days=7)).isoformat()

    return {
        "waitlist_signups": {
            "total": _safe_stat("waitlist_signups.total", lambda: _count('waitlist_signups'), 0),
            "today": _safe_stat("waitlist_signups.today", lambda: _count_since('waitlist_signups', today_start), 0),
            "this_week": _safe_stat("waitlist_signups.this_week", lambda: _count_since('waitlist_signups', week_start), 0),
        },
        "assessment_responses": {
            "total": _safe_stat("assessment_responses.total", lambda: _count('assessment_responses'), 0),
            "completed": _safe_stat("assessment_responses.completed", lambda: _count('assessment_responses', completed=True), 0),
        },
        "feedback_responses": _safe_stat("feedback_responses", lambda: _count('feedback_responses'), 0),
        "applications": _safe_stat("applications", lambda: _count('applications'), 0),
        "paid_plans": _safe_stat("paid_plans", lambda: supabase.table('user_plans').select('user_id', count='exact').execute().count or 0, 0),
        "courses": _safe_stat("courses", lambda: _count('courses'), 0),
        "country_profiles": _safe_stat("country_profiles", lambda: supabase.table('country_profiles').select('country_code', count='exact').execute().count or 0, 0),
        "waitlist_page": _safe_stat("waitlist_page", _get_waitlist_page_stats, {"page_views": 0, "clicks": 0, "top_clicks": []}),
        "waitlist_age_breakdown": _safe_stat("waitlist_age_breakdown", lambda: _get_waitlist_breakdown('age'), []),
        "waitlist_country_breakdown": _safe_stat("waitlist_country_breakdown", lambda: _get_waitlist_breakdown('country'), []),
    }

def _distinct_sessions(event_type: str, since: str | None = None, until: str | None = None) -> int:
    seen: set[str] = set()
    start = 0
    while True:
        q = supabase.table('assessment_telemetry_events').select('session_id').eq('event_type', event_type)
        if since:
            q = q.gte('created_at', since)
        if until:
            q = q.lt('created_at', until)
        rows = q.range(start, start + 999).execute().data or []
        seen.update(r['session_id'] for r in rows)
        if len(rows) < 1000:
            return len(seen)
        start += 1000

def _gate_exit_reasons(since: str | None = None, until: str | None = None) -> dict[str, int]:
    """The one-tap "why not now?" answers from the gate. One answer per browser session (the latest one counts)."""
    latest: dict[str, str] = {}
    start = 0
    while True:
        q = supabase.table('assessment_telemetry_events').select('session_id, payload, created_at') \
            .eq('event_type', 'gate_exit_reason').order('created_at')
        if since:
            q = q.gte('created_at', since)
        if until:
            q = q.lt('created_at', until)
        rows = q.range(start, start + 999).execute().data or []
        for r in rows:
            reason = (r.get('payload') or {}).get('reason')
            if isinstance(reason, str) and reason in GATE_EXIT_REASONS:
                latest[r['session_id']] = reason
        if len(rows) < 1000:
            break
        start += 1000
    counts: dict[str, int] = {}
    for reason in latest.values():
        counts[reason] = counts.get(reason, 0) + 1
    return counts

@app.get("/admin/paygate-stats")
def get_paygate_stats(since: str | None = None, until: str | None = None, _=Depends(require_admin)):
    return {
        "started": _safe_stat("paygate.started", lambda: _distinct_sessions('session_start', since, until), 0),
        "reached": _safe_stat("paygate.reached", lambda: _distinct_sessions('gate_reached', since, until), 0),
        "pay_clicked": _safe_stat("paygate.pay_clicked", lambda: _distinct_sessions('gate_pay_click', since, until), 0),
        "exit_reasons": _safe_stat("paygate.exit_reasons", lambda: _gate_exit_reasons(since, until), {}),
    }

@app.get("/admin/paygate-events")
def get_paygate_events(since: str | None = None, until: str | None = None, _=Depends(require_admin)):
    """First occurrence of each funnel event per browser session (started, reached the gate, clicked pay, passed the gate),
    so the dashboard can bucket them by local day/hour. Volumes are small: one row per session per event type."""
    types = ['session_start', 'gate_reached', 'gate_pay_click', 'gate_passed']
    seen: dict[tuple[str, str], str] = {}
    start = 0
    try:
        while True:
            q = supabase.table('assessment_telemetry_events').select('event_type, session_id, created_at') \
                .in_('event_type', types).order('created_at')
            if since:
                q = q.gte('created_at', since)
            if until:
                q = q.lt('created_at', until)
            rows = q.range(start, start + 999).execute().data or []
            for r in rows:
                seen.setdefault((r['event_type'], r['session_id']), r['created_at'])
            if len(rows) < 1000:
                break
            start += 1000
    except Exception as e:
        print(f"paygate-events failed: {type(e).__name__}: {e}")
    return {"events": [{"event_type": t, "session_id": s, "created_at": c} for (t, s), c in seen.items()]}

@app.get("/admin/dashboard-stats")
def get_dashboard_stats(_=Depends(require_admin)):
    return _build_dashboard_stats()

@app.get("/admin/dashboard-share-link")
def get_dashboard_share_link(_=Depends(require_admin)):
    token = _get_share_token()
    if not token:
        raise HTTPException(status_code=404, detail="Share link not configured")
    return {"token": token}

@app.post("/admin/dashboard-share-link/regenerate")
def regenerate_dashboard_share_link(_=Depends(require_admin)):
    """Issues a fresh share token and persists it, invalidating every link built
    from the old one — this is how a leaked/no-longer-wanted share link is revoked,
    since there was previously no way to invalidate one short of an env var change
    + redeploy."""
    new_token = secrets.token_urlsafe(32)
    supabase.table('app_settings').upsert({
        'key': DASHBOARD_SHARE_TOKEN_KEY,
        'value': new_token,
        'updated_at': datetime.now(timezone.utc).isoformat(),
    }, on_conflict='key').execute()
    _share_token_cache["checked_at"] = None
    return {"token": new_token}

@app.get("/public/dashboard-stats")
def get_public_dashboard_stats(token: str):
    """Unauthenticated read-only dashboard for sharing via a long, unguessable
    link — no login, gated only by the share token matching the URL token.
    404s (not 401/403) on a bad token so a wrong guess doesn't confirm the
    endpoint exists."""
    share_token = _get_share_token()
    if not share_token or not hmac.compare_digest(token, share_token):
        raise HTTPException(status_code=404, detail="Not found")
    return _build_dashboard_stats()

def _get_waitlist_breakdown(column: str) -> list[dict]:
    rows = _select_all(lambda: supabase.table('waitlist_signups').select(column))
    total = len(rows)
    if total == 0:
        return []
    counts = Counter((r.get(column) or 'Unknown') for r in rows)
    return [
        {"label": label, "count": count, "pct": round(count / total * 100, 1)}
        for label, count in counts.most_common()
    ]

def _get_waitlist_page_stats() -> dict:
    try:
        page_views = _count('waitlist_events', event_type='page_view')
        click_rows = supabase.table('waitlist_events').select('label').eq('event_type', 'click').execute().data or []
    except Exception as e:
        # waitlist_events migration may not be applied yet — don't take down the
        # whole dashboard over one optional widget.
        print("waitlist_events lookup failed:", e)
        return {"page_views": 0, "clicks": 0, "top_clicks": []}
    click_counts = Counter((r.get('label') or 'unknown') for r in click_rows)
    return {
        "page_views": page_views,
        "clicks": len(click_rows),
        "top_clicks": [{"label": label, "count": count} for label, count in click_counts.most_common(10)],
    }

def _report_order(response_id: str, ranked: list, tier: str, generate: bool = True) -> list:
    """Careers in the order the report lists them (the report is the single source of truth for what the user sees).
    generate=False only reads the saved report content (used by the dashboard card); generate=True makes sure it exists.
    Falls back to the raw ranking if the report content is not available."""
    try:
        from report_generator import get_or_generate_ai_content, order_by_report
        if generate:
            content = get_or_generate_ai_content(response_id, supabase, tier=tier, locale='en')
        else:
            row = _execute_with_retry(supabase.table('assessment_responses')
                .select('ai_content_cache,ai_content_cache_free').eq('id', response_id).single()).data or {}
            content = (row.get('ai_content_cache_free') if tier == 'free' else row.get('ai_content_cache')) or {}
        content = {**content, 'career_recommendations': drop_weak_matches(content.get('career_recommendations') or [])}
        return order_by_report(ranked, content)
    except Exception as e:
        print(f"[report order] falling back to ranked careers for {response_id}: {e}")
        return ranked

@app.get("/assessment/{response_id}/career-suggestions")
def get_career_suggestions(response_id: str, user=Depends(get_optional_user)):
    rows = supabase.table('assessment_results') \
        .select('*').eq('response_id', response_id).execute()
    if not rows.data:
        raise HTTPException(status_code=404, detail="No results found for this response")

    profile = supabase.table('assessment_responses') \
        .select('education_field, career_direction, sectors_of_interest, experience_level, user_id, current_stage, answers') \
        .eq('id', response_id).single().execute()
    if not profile.data:
        raise HTTPException(status_code=404, detail="No results found for this response")
    _assert_can_view_shared(profile.data.get('user_id'), user)

    summary = build_framework_output(rows.data)
    user_riasec = summary.get('riasec', {}).get('top_types', [])
    _tier = get_effective_tier(profile.data.get('user_id'))
    if _tier == "free" and not _is_admin(user):
        # Career names are part of the full report: the free report shows none, so this does not hand out the top 3
        # either (the dashboard used to show the first as "top match"). Nothing is scored for them. Admins (their own
        # login travels through the admin page's proxy) still see the list.
        return {"riasec_code": ''.join(t[0].upper() for t in user_riasec), "suggestions": []}

    careers = supabase.table('careers').select('*').eq('is_approved', True).execute().data or []
    semantic_scores = _get_semantic_scores(response_id, summary, profile.data or {})
    top10   = score_careers(summary, profile.data or {}, careers, semantic_scores)
    top10 = _report_order(response_id, top10, _tier, generate=False)
    # if _tier == "free" and not _is_admin(user):   # previous: free users got their top 3 here
    #     top10 = top10[:3]

    return {
        "riasec_code": ''.join(t[0].upper() for t in user_riasec),
        "suggestions": [                                                                                                                                                                                               {
                "title": c['title'],
                "sector": c['sector'],
                "entrepreneurship_friendly": c['entrepreneurship_friendly'],
            }
            for c in top10
        ]
    }

@app.get("/assessment/{response_id}/career-recommendations")
def get_career_recommendations(response_id: str, locale: str | None = None, user=Depends(get_optional_user)):
    owner_row = supabase.table('assessment_responses').select('user_id,career_direction,completed').eq('id', response_id).single().execute()
    if not owner_row.data:
        raise HTTPException(status_code=404, detail="No results found for this response")
    owner_user_id = owner_row.data.get('user_id')
    _assert_can_view_shared(owner_user_id, user)
    if owner_row.data.get('completed') is False:   # unfinished: nothing to generate from, and not worth an admin alert
        raise HTTPException(status_code=409, detail="assessment_incomplete")
    tier = get_effective_tier(owner_user_id)

    from report_generator import get_or_generate_ai_content
    try:
        ai_content = get_or_generate_ai_content(response_id, supabase, tier=tier, locale=locale or 'en')
    except Exception as e:
        send_failure_alert("Career recommendations generation", e, response_id=response_id, supabase=supabase)
        raise HTTPException(status_code=500, detail="Career recommendations generation failed, please try again")

    # action_plan is generated in the same call as career_recommendations (see
    # generate_ai_content). Now rendered on the live results page's Action Plan
    # card, in addition to admin review and the downloaded PDF.
    action_plan = dict(ai_content.get("action_plan") or {})
    recs = drop_weak_matches(ai_content.get("career_recommendations") or [])
    if tier == "free" and not _is_admin(user):
        # Free tier: no plan and no career names (the free report is the snapshot): both are part of the paid report.
        # Older free reports still have a saved career list from before the snapshot, so it is dropped here too.
        action_plan = {}
        recs = []
        # previous: recs = [{k: v for k, v in r.items() if k != "next_steps"} if isinstance(r, dict) else r for r in recs[:3]]
    # Short takeaways for the profile cards, the same words the PDF uses. Paid: the full set. Free: only the short
    # overview line per section (the free snapshot's "what this means"); the per-item notes and tips stay paid.
    profile_details = None
    try:
        from report_generator import profile_notes
        _rows = supabase.table('assessment_results').select('*').eq('response_id', response_id).execute()
        profile_details = profile_notes(ai_content, build_framework_output(_rows.data), locale or 'en') if _rows.data else None
        if profile_details and tier == "free" and not _is_admin(user):
            _ov = profile_details.get('overview') or {}
            profile_details = {'overview': {k: _ov[k] for k in ('riasec', 'values', 'strengths', 'big_five') if _ov.get(k)}}
    except Exception as e:
        print(f"[career-recommendations] profile notes skipped for {response_id}: {e}")
    return {
        "career_recommendations": recs,
        "profile_details": profile_details,
        "action_plan": action_plan,
        # Lets the results page order the "Build on what you have" / "Paths you may not have considered" groups.
        "career_direction": owner_row.data.get('career_direction'),
    }

@app.get("/assessment/{response_id}/full-report-status")
def get_full_report_status(response_id: str, locale: str | None = None, user=Depends(get_optional_user)):
    """Whether the paid report's main parts are saved (used by the dashboard's "building your full report" notice)."""
    row = supabase.table('assessment_responses').select(
        'user_id,ai_content_cache,ai_content_cache_ar,ai_impact_cache,ai_impact_cache_ar').eq('id', response_id).single().execute()
    if not row.data:
        raise HTTPException(status_code=404, detail="No results found for this response")
    _assert_can_view(row.data.get('user_id'), user)
    ar = locale == 'ar'
    content = row.data.get('ai_content_cache_ar' if ar else 'ai_content_cache')
    impact = row.data.get('ai_impact_cache_ar' if ar else 'ai_impact_cache')
    return {"ready": bool(content and impact), "building": response_id in _prewarm_inflight}

def _trim_ai_impact_free(out: dict) -> dict:
    """Free plan shows only the first point of each AI-impact list and the first sentence of the 'what this means for you'
    paragraph (the page blurs a placeholder for the rest), so the full text is not sent to free viewers at all."""
    import re as _re
    careers = []
    for c in out.get("careers") or []:
        c = dict(c)
        for k in ("at_risk_tasks", "protected_skills"):
            if isinstance(c.get(k), list):
                c[k + "_total"] = len(c[k])  # real count, so the page can say "N more" without sending the text
                c[k] = c[k][:1]
        txt = c.get("what_this_means_for_you")
        if isinstance(txt, str) and txt:
            c["what_this_means_for_you"] = _re.split(r'(?<=[.!?؟])\s+', txt.strip(), maxsplit=1)[0]
        careers.append(c)
    return {**out, "careers": careers}

@app.get("/assessment/{response_id}/ai-impact")
def get_ai_impact(response_id: str, force: bool = False, locale: str | None = None, user=Depends(get_optional_user)):
    profile_row = _execute_with_retry(supabase.table('assessment_responses')
        .select('full_name,current_stage,country,experience_level,education_field,career_direction,sectors_of_interest,'
                'ai_impact_cache,ai_impact_cache_free,ai_impact_cache_ar,ai_impact_cache_ar_free,user_id,answers,created_at')
        .eq('id', response_id).single())
    if not profile_row.data:
        raise HTTPException(status_code=404, detail="No results found for this response")
    enrich_profile(profile_row.data)
    owner_user_id = profile_row.data.get('user_id')
    _assert_can_view_shared(owner_user_id, user)
    if force:
        _assert_can_force_refresh(owner_user_id, user)
    tier = get_effective_tier(owner_user_id)
    # Free tier generates (and caches) only the 2 careers it's entitled to see, instead
    # of paying for a 5-career Gemini call and discarding 3 — see create_report()'s
    # matching *_free cache columns for why paid tiers share a single "full" cache.
    is_free = tier == "free"
    # The free snapshot shows no careers and no AI impact, so none is generated for it (an AI call per free user that
    # nobody would see). Free reports made before the snapshot, and admins looking at a report, are unchanged.
    if is_free and not _is_admin(user) and free_snapshot_applies(profile_row.data.get('created_at')):
        return {"careers": []}
    # careers_cap = 2 if is_free else 8  # paid
    careers_cap = 3 if is_free else 8  # free: 3 (matches the 3 career cards); paid: one AI-impact row for every career card shown (8)
    cache_col = 'ai_impact_cache_free' if is_free else 'ai_impact_cache'
    cache_col_ar = 'ai_impact_cache_ar_free' if is_free else 'ai_impact_cache_ar'
    locale = locale or 'en'

    cache_col_active = cache_col_ar if locale == 'ar' else cache_col
    cached = profile_row.data.get(cache_col_active)
    if cached and not force:
        out = {**cached, "careers": (cached.get("careers") or [])[:careers_cap]}
        if is_free:
            out.pop("focus", None)  # skills-to-build / practice exercise are part of the paid plan
            out = _trim_ai_impact_free(out)
        return out

    rows = _execute_with_retry(supabase.table('assessment_results')
        .select('*').eq('response_id', response_id))
    if not rows.data:
        raise HTTPException(status_code=404, detail="No results found for this response")

    summary = build_framework_output(rows.data)
    careers = _execute_with_retry(supabase.table('careers').select('*').eq('is_approved', True)).data or []
    semantic_scores = _get_semantic_scores(response_id, summary, profile_row.data or {})
    ranked_all = score_careers(summary, profile_row.data or {}, careers, semantic_scores)
    top_careers = _report_order(response_id, ranked_all, tier)[:careers_cap]
    # Cover exactly the career cards the report shows, not just the top of the raw ranking
    try:
        from report_generator import impact_targets, get_or_generate_ai_content
        _content = get_or_generate_ai_content(response_id, supabase, tier=tier, locale='en')
        top_careers = impact_targets(ranked_all, _content, careers_cap)
    except Exception as e:
        print(f"[ai-impact] using ranked careers for {response_id}: {e}")

    from report_generator import get_or_generate_ai_impact
    try:
        result = get_or_generate_ai_impact(response_id, summary, profile_row.data or {}, top_careers,
            careers_cap, supabase, cache_col, cache_col_ar, locale=locale, force=force)
    except Exception as e:
        send_failure_alert("AI Impact generation", e, response_id=response_id, supabase=supabase)
        # Converted from a bare `raise` to HTTPException: a re-raised plain exception
        # bypasses FastAPI's HTTPException handling and falls through to
        # CatchAllMiddleware, which would log a second, generically-labeled
        # bug_reports row for the same failure already recorded above.
        raise HTTPException(status_code=500, detail="AI Impact generation failed, please try again")

    out = {**result, "careers": (result.get("careers") or [])[:careers_cap]}
    if is_free:
        out.pop("focus", None)
        out = _trim_ai_impact_free(out)
    return out

def _trim_student_track(track: dict, tier: str) -> dict:
    """High-school majors comparison: free tier keeps just each major's name and one-line reason;
    the careers it leads to and the 'try it' step are part of the paid plan."""
    if track and tier == "free" and track.get("majors"):
        track = {**track, "majors": [{"name": m.get("name"), "why_fit": m.get("why_fit")} for m in track["majors"]]}
    return add_student_track_links(track)

@app.get("/assessment/{response_id}/student-track")
def get_student_track(response_id: str, force: bool = False, locale: str | None = None, user=Depends(get_optional_user)):
    """Majors guidance + exposure ideas for still-enrolled students — the
    doc's replacement for job listings in that track. Returns {} for anyone
    else (mirrors _search_matching_jobs's is_still_enrolled gate) rather than
    404ing, so the frontend can just check for an empty response."""
    profile_row = _execute_with_retry(supabase.table('assessment_responses')
        .select('current_stage,country,experience_level,education_field,career_direction,sectors_of_interest,'
                'student_track_cache,student_track_cache_ar,user_id,answers')
        .eq('id', response_id).single())
    if not profile_row.data:
        raise HTTPException(status_code=404, detail="No results found for this response")
    enrich_profile(profile_row.data)
    owner_user_id = profile_row.data.get('user_id')
    _assert_can_view_shared(owner_user_id, user)
    if force:
        _assert_can_force_refresh(owner_user_id, user)

    if profile_row.data.get('current_stage') not in STILL_ENROLLED_STAGES:
        return {}

    locale = locale or 'en'
    tier = "launchpad" if _is_admin(user) else get_effective_tier(owner_user_id)
    if tier == "free":
        # "Ways to explore" is part of the paid report: free viewers get a marker (the page blurs a placeholder) and
        # no AI call is spent on them.
        return {"locked": True}
    cache_col_active = 'student_track_cache_ar' if locale == 'ar' else 'student_track_cache'
    cached = profile_row.data.get(cache_col_active)
    if cached and not force:
        return _trim_student_track(cached, tier)

    rows = _execute_with_retry(supabase.table('assessment_results').select('*').eq('response_id', response_id))
    if not rows.data:
        raise HTTPException(status_code=404, detail="No results found for this response")

    summary = build_framework_output(rows.data)
    careers = _execute_with_retry(supabase.table('careers').select('*').eq('is_approved', True)).data or []
    semantic_scores = _get_semantic_scores(response_id, summary, profile_row.data or {})
    top_careers = _report_order(response_id, score_careers(summary, profile_row.data or {}, careers, semantic_scores), get_effective_tier(profile_row.data.get('user_id')))[:5]

    from report_generator import get_or_generate_student_track
    try:
        result = get_or_generate_student_track(response_id, summary, profile_row.data or {}, top_careers,
            supabase, locale=locale, force=force)
    except Exception as e:
        send_failure_alert("Student track generation", e, response_id=response_id, supabase=supabase)
        raise HTTPException(status_code=500, detail="Student track generation failed, please try again")
    return _trim_student_track(result, tier)

@app.get("/assessment/{response_id}/certifications")
def get_certifications(response_id: str, force: bool = False, locale: str | None = None, user=Depends(get_optional_user)):
    """Certifications to pursue for recent grads entering the market — entry
    roles/employers are already covered by job-listings/companies, unchanged.
    Returns {} for anyone else, same pattern as /student-track."""
    profile_row = _execute_with_retry(supabase.table('assessment_responses')
        .select('current_stage,country,experience_level,education_field,career_direction,sectors_of_interest,'
                'certifications_cache,certifications_cache_ar,user_id,answers')
        .eq('id', response_id).single())
    if not profile_row.data:
        raise HTTPException(status_code=404, detail="No results found for this response")
    enrich_profile(profile_row.data)
    owner_user_id = profile_row.data.get('user_id')
    _assert_can_view_shared(owner_user_id, user)
    if force:
        _assert_can_force_refresh(owner_user_id, user)

    if profile_row.data.get('current_stage') not in CERTIFICATION_STAGES:
        return {}
    # Certifications are part of the paid plan (Pathfinder or Launchpad). Free users get {} and the
    # results page shows an unlock card, so no AI call is spent on them. Admins always see them.
    if get_effective_tier(owner_user_id) == "free" and not _is_admin(user):
        return {}

    locale = locale or 'en'
    cache_col_active = 'certifications_cache_ar' if locale == 'ar' else 'certifications_cache'
    cached = profile_row.data.get(cache_col_active)
    if cached and not force:
        return cached

    rows = _execute_with_retry(supabase.table('assessment_results').select('*').eq('response_id', response_id))
    if not rows.data:
        raise HTTPException(status_code=404, detail="No results found for this response")

    summary = build_framework_output(rows.data)
    careers = _execute_with_retry(supabase.table('careers').select('*').eq('is_approved', True)).data or []
    semantic_scores = _get_semantic_scores(response_id, summary, profile_row.data or {})
    top_careers = _report_order(response_id, score_careers(summary, profile_row.data or {}, careers, semantic_scores), get_effective_tier(profile_row.data.get('user_id')))[:5]

    from report_generator import get_or_generate_certifications
    try:
        result = get_or_generate_certifications(response_id, summary, profile_row.data or {}, top_careers,
            supabase, locale=locale, force=force)
    except Exception as e:
        send_failure_alert("Certifications generation", e, response_id=response_id, supabase=supabase)
        raise HTTPException(status_code=500, detail="Certifications generation failed, please try again")
    return result

@app.get("/assessment/{response_id}/career-path")
def get_career_path(response_id: str, force: bool = False, locale: str | None = None, user=Depends(get_optional_user)):
    """Progression (stay_in_field) or transition (change_field) write-up for
    working professionals. Returns {} for anyone else, same pattern as
    /student-track."""
    profile_row = _execute_with_retry(supabase.table('assessment_responses')
        .select('current_stage,country,experience_level,education_field,career_direction,sectors_of_interest,'
                'career_path_cache,career_path_cache_ar,user_id,answers')
        .eq('id', response_id).single())
    if not profile_row.data:
        raise HTTPException(status_code=404, detail="No results found for this response")
    enrich_profile(profile_row.data)  # country to work in (QOTC)
    owner_user_id = profile_row.data.get('user_id')
    _assert_can_view_shared(owner_user_id, user)
    if force:
        _assert_can_force_refresh(owner_user_id, user)

    if profile_row.data.get('current_stage') not in PROFESSIONAL_STAGES:
        return {}

    locale = locale or 'en'
    cache_col_active = 'career_path_cache_ar' if locale == 'ar' else 'career_path_cache'
    cached = profile_row.data.get(cache_col_active)
    if cached and not force:
        return cached

    rows = _execute_with_retry(supabase.table('assessment_results').select('*').eq('response_id', response_id))
    if not rows.data:
        raise HTTPException(status_code=404, detail="No results found for this response")

    summary = build_framework_output(rows.data)
    careers = _execute_with_retry(supabase.table('careers').select('*').eq('is_approved', True)).data or []
    semantic_scores = _get_semantic_scores(response_id, summary, profile_row.data or {})
    top_careers = _report_order(response_id, score_careers(summary, profile_row.data or {}, careers, semantic_scores), get_effective_tier(profile_row.data.get('user_id')))[:5]

    from report_generator import get_or_generate_career_path
    try:
        result = get_or_generate_career_path(response_id, summary, profile_row.data or {}, top_careers,
            supabase, locale=locale, force=force)
    except Exception as e:
        send_failure_alert("Career path generation", e, response_id=response_id, supabase=supabase)
        raise HTTPException(status_code=500, detail="Career path generation failed, please try again")
    return result

RECOMMENDATION_FEEDBACK_REASONS = ("uninterested", "unqualified", "unfamiliar", "impractical")
MAX_FEEDBACK_ROWS_PER_RESPONSE = 20

class RecommendationFeedbackRequest(BaseModel):
    career_title: str = Field(min_length=1, max_length=120)
    reason: Literal["uninterested", "unqualified", "unfamiliar", "impractical"]
    locale: Literal["en", "ar"] = "en"

def _clean_feedback_title(title: str) -> str:
    return re.sub(r"\s+", " ", title or "").strip()[:120]

@app.get("/assessment/{response_id}/recommendation-feedback")
def get_recommendation_feedback(response_id: str, user=Depends(get_optional_user)):
    """The careers this user marked 'not for me', with the reason: {"items": [{career_title, reason}]}."""
    owner_row = _execute_with_retry(supabase.table('assessment_responses').select('user_id').eq('id', response_id).single())
    if not owner_row.data:
        raise HTTPException(status_code=404, detail="No results found for this response")
    _assert_can_view(owner_row.data.get('user_id'), user)
    try:
        rows = _execute_with_retry(supabase.table('recommendation_feedback')
            .select('career_title,reason').eq('response_id', response_id)).data or []
    except Exception as e:
        print("recommendation_feedback read failed (table missing?):", e)
        return {"items": []}
    return {"items": rows}

@app.post("/assessment/{response_id}/recommendation-feedback")
def save_recommendation_feedback(response_id: str, body: RecommendationFeedbackRequest, user=Depends(get_optional_user)):
    """Record (or change) why a career was rejected. Feedback only: it never changes a score or a report."""
    owner_row = _execute_with_retry(supabase.table('assessment_responses').select('user_id').eq('id', response_id).single())
    if not owner_row.data:
        raise HTTPException(status_code=404, detail="No results found for this response")
    _assert_can_view(owner_row.data.get('user_id'), user)
    title = _clean_feedback_title(body.career_title)
    if not title:
        raise HTTPException(status_code=422, detail="Missing career")
    try:
        existing = _execute_with_retry(supabase.table('recommendation_feedback')
            .select('career_title').eq('response_id', response_id)).data or []
        if title not in {r['career_title'] for r in existing} and len(existing) >= MAX_FEEDBACK_ROWS_PER_RESPONSE:
            raise HTTPException(status_code=429, detail="Too many careers marked already")
        supabase.table('recommendation_feedback').upsert({
            'response_id': response_id, 'career_title': title, 'locale': body.locale, 'reason': body.reason,
            'updated_at': datetime.now(timezone.utc).isoformat(),
        }, on_conflict='response_id,career_title').execute()
    except HTTPException:
        raise
    except Exception as e:
        print("recommendation_feedback write failed:", e)
        raise HTTPException(status_code=503, detail="This feature is not available yet, please try again later")
    return {"career_title": title, "reason": body.reason}

@app.delete("/assessment/{response_id}/recommendation-feedback")
def delete_recommendation_feedback(response_id: str, career_title: str, user=Depends(get_optional_user)):
    """Undo: the user changed their mind about a career."""
    owner_row = _execute_with_retry(supabase.table('assessment_responses').select('user_id').eq('id', response_id).single())
    if not owner_row.data:
        raise HTTPException(status_code=404, detail="No results found for this response")
    _assert_can_view(owner_row.data.get('user_id'), user)
    try:
        supabase.table('recommendation_feedback').delete() \
            .eq('response_id', response_id).eq('career_title', _clean_feedback_title(career_title)).execute()
    except Exception as e:
        print("recommendation_feedback delete failed:", e)
        raise HTTPException(status_code=503, detail="This feature is not available yet, please try again later")
    return {"deleted": True}

@app.get("/admin/recommendation-feedback")
def admin_recommendation_feedback(_=Depends(require_admin)):
    """Why users rejected careers: counts by reason and by career (top 30), plus the total."""
    try:
        rows = _execute_with_retry(supabase.table('recommendation_feedback').select('career_title,reason,locale')).data or []
    except Exception as e:
        print("recommendation_feedback admin read failed (table missing?):", e)
        return {"total": 0, "by_reason": {}, "by_career": []}
    by_reason: dict[str, int] = {}
    by_career: dict[str, dict] = {}
    for r in rows:
        by_reason[r['reason']] = by_reason.get(r['reason'], 0) + 1
        c = by_career.setdefault(r['career_title'], {"career_title": r['career_title'], "total": 0, "reasons": {}})
        c["total"] += 1
        c["reasons"][r['reason']] = c["reasons"].get(r['reason'], 0) + 1
    top = sorted(by_career.values(), key=lambda c: c["total"], reverse=True)[:30]
    return {"total": len(rows), "by_reason": by_reason, "by_career": top}

class DirectionRequest(BaseModel):
    label: str = Field(max_length=200)
    source: Literal["suggested", "user"]
    locale: Literal["en", "ar"] = "en"

MAX_DIRECTIONS_PER_RESPONSE = 5

def _direction_payload(row: dict, locale: str) -> dict:
    plans = row.get('plans') or {}
    return {
        "label": row.get('label'),
        "source": row.get('source'),
        "plan": plans.get(locale),
        "locales": list(plans.keys()),
    }

# (response_id, locale) -> "running" | "failed": stops the results page's polling from starting a second AI call,
# or retrying a failed one on every poll. In-process only (single uvicorn worker); a restart just allows one more try,
# and the cached plan in direction_plans is checked before any AI call is made.
_direction_autobuild: dict[tuple[str, str], str] = {}

def _autobuild_direction(response_id: str, label: str, source: str, locale: str):
    key = (response_id, locale)
    try:
        row = _execute_with_retry(supabase.table('assessment_responses')
            .select('user_id,current_stage,country,education_field,career_direction,experience_level,sectors_of_interest,answers')
            .eq('id', response_id).single())
        _build_direction_plan(response_id, row.data, label, source, locale)
        _direction_autobuild.pop(key, None)
    except HTTPException as e:
        print(f"direction auto-build refused for {response_id} ({locale}): {e.detail}")
        _direction_autobuild[key] = "failed"
    except Exception as e:
        print(f"direction auto-build failed for {response_id} ({locale}):", e)
        _direction_autobuild[key] = "failed"

@app.get("/assessment/{response_id}/direction")
def get_direction(response_id: str, background_tasks: BackgroundTasks, locale: str | None = None, user=Depends(get_optional_user)):
    """The direction the plan is built around (or null), with its plan for `locale` if one exists.

    The direction is the optional "field you have in mind" answer from the end of the assessment (QOFIELD), or one
    chosen earlier through POST. For a paid report whose plan is not built yet in this language, the build starts here
    in the background and `pending` is true: the results page polls until the plan appears. `failed_label` is set when
    the build was refused or failed, so the page can say so instead of polling forever."""
    loc = locale if locale in ('en', 'ar') else 'en'
    owner_row = _execute_with_retry(supabase.table('assessment_responses').select('user_id,answers').eq('id', response_id).single())
    if not owner_row.data:
        raise HTTPException(status_code=404, detail="No results found for this response")
    owner_user_id = owner_row.data.get('user_id')
    _assert_can_view_shared(owner_user_id, user)
    try:
        rows = _execute_with_retry(supabase.table('direction_plans')
            .select('*').eq('response_id', response_id).eq('is_selected', True)).data or []
    except Exception as e:
        # Table not created yet (migration not applied) or a DB hiccup: behave as "nothing chosen".
        print("direction_plans read failed:", e)
        return {"selected": None}
    selected = rows[0] if rows else None
    if selected and (selected.get('plans') or {}).get(loc):
        return {"selected": _direction_payload(selected, loc)}

    label = selected.get('label') if selected else clean_direction_label((owner_row.data.get('answers') or {}).get('QOFIELD'))
    source = selected.get('source') if selected else 'user'
    out = {"selected": _direction_payload(selected, loc) if selected else None}
    if not label:
        return out
    if get_effective_tier(owner_user_id) == "free":
        # Not built for free users; the page shows an unlock card because they did ask for a plan.
        return {**out, "requested_label": label}
    state = _direction_autobuild.get((response_id, loc))
    if state == "failed":
        return {**out, "failed_label": label}
    if state is None:
        _direction_autobuild[(response_id, loc)] = "running"
        background_tasks.add_task(_autobuild_direction, response_id, label, source, loc)
    return {**out, "pending": True, "pending_label": label}

def _build_direction_plan(response_id: str, profile: dict, label_raw: str, source: str, locale: str) -> dict:
    """Builds (or returns the cached) plan for one direction in one language and marks it as the selected one.
    Callers have already decided the user may have it (owner/admin and paid). Raises HTTPException on refusal."""
    label = clean_direction_label(label_raw)
    if not label:
        raise HTTPException(status_code=422, detail="Please use a short field or career name (letters, numbers and simple punctuation).")
    key = direction_key(label)
    enrich_profile(profile)

    # Identical requests (a double click, two tabs, a retry after a slow response) are serialised: the second one
    # waits for the first to finish, then finds the plan it cached instead of paying for another AI call.
    from report_generator import single_flight
    with single_flight(f"direction:{response_id}:{key}:{locale}"):
        try:
            existing = _execute_with_retry(supabase.table('direction_plans').select('*').eq('response_id', response_id)).data or []
        except Exception as e:
            print("direction_plans read failed:", e)
            raise HTTPException(status_code=503, detail="This feature is not available yet, please try again later")
        row = next((r for r in existing if r.get('direction_key') == key), None)
        if row is None and len(existing) >= MAX_DIRECTIONS_PER_RESPONSE:
            raise HTTPException(status_code=429, detail=f"You have already built plans for {MAX_DIRECTIONS_PER_RESPONSE} different directions")
        plans = dict((row or {}).get('plans') or {})

        if locale not in plans:
            rows = _execute_with_retry(supabase.table('assessment_results').select('*').eq('response_id', response_id))
            if not rows.data:
                raise HTTPException(status_code=404, detail="No results found for this response")
            summary = build_framework_output(rows.data)

            # Grounding: what we already say about this career (suggested), or the closest careers we know of (typed).
            related: list[str] = []
            context = ""
            try:
                from report_generator import get_or_generate_ai_content
                recs = (get_or_generate_ai_content(response_id, supabase, tier="launchpad", locale='en') or {}).get('career_recommendations') or []
                rec = next((r for r in recs if str(r.get('title', '')).casefold() == key), None)
                if rec:
                    context = " ".join(str(rec.get(k, '')) for k in ('fit_summary', 'gap') if rec.get(k))
                    related = [rec.get('title')]
            except Exception as e:
                print("direction: could not load career recommendations for grounding:", e)
            if not related:
                try:
                    emb = _gemini_embed(label)
                    matches = supabase.rpc("match_careers", {"query_embedding": emb, "match_count": 3}).execute().data or []
                    ids = [m['id'] for m in matches]
                    if ids:
                        titles = supabase.table('careers').select('id,title').in_('id', ids).execute().data or []
                        by_id = {t['id']: t['title'] for t in titles}
                        related = [by_id[i] for i in ids if i in by_id]
                except Exception as e:
                    print("direction: could not find related careers (continuing without):", e)

            from report_generator import generate_direction_plan
            try:
                plan = generate_direction_plan(profile, summary,
                    {"label": label, "source": source, "related": related, "context": context}, locale)
            except Exception as e:
                send_failure_alert("Direction plan generation", e, response_id=response_id, supabase=supabase)
                raise HTTPException(status_code=500, detail="We could not build your plan right now, please try again")
            if not plan.get("recognised", True):
                raise HTTPException(status_code=422, detail="We could not tell what field that is. Try a more common name, for example 'Supply chain management'.")
            plan.pop("recognised", None)
            plans[locale] = plan

        now = datetime.now(timezone.utc).isoformat()
        try:
            supabase.table('direction_plans').upsert({
                'response_id': response_id, 'direction_key': key, 'label': label,
                'source': (row or {}).get('source') or source, 'plans': plans, 'updated_at': now,
            }, on_conflict='response_id,direction_key').execute()
            supabase.table('direction_plans').update({'is_selected': False}).eq('response_id', response_id).execute()
            saved = supabase.table('direction_plans').update({'is_selected': True}) \
                .eq('response_id', response_id).eq('direction_key', key).execute().data or []
        except Exception as e:
            print("direction_plans write failed:", e)
            raise HTTPException(status_code=503, detail="This feature is not available yet, please try again later")
        return {"selected": _direction_payload(saved[0] if saved else {"label": label, "source": source, "plans": plans}, locale)}


@app.post("/assessment/{response_id}/direction")
def choose_direction(response_id: str, body: DirectionRequest, user=Depends(get_optional_user)):
    """Build the plan around a chosen direction (one of the suggested careers, or a field the user typed).
    Paid feature and it spends an AI call, so: owner or admin only, one generation per direction per language,
    and at most MAX_DIRECTIONS_PER_RESPONSE different directions per assessment."""
    profile_row = _execute_with_retry(supabase.table('assessment_responses')
        .select('user_id,current_stage,country,education_field,career_direction,experience_level,sectors_of_interest,answers')
        .eq('id', response_id).single())
    if not profile_row.data:
        raise HTTPException(status_code=404, detail="No results found for this response")
    profile = profile_row.data
    owner_user_id = profile.get('user_id')
    _assert_can_view(owner_user_id, user)
    _assert_can_force_refresh(owner_user_id, user)
    tier = "launchpad" if _is_admin(user) else get_effective_tier(owner_user_id)
    if tier == "free":
        raise HTTPException(status_code=403, detail="Building your plan around your own direction is part of the full report")

    return _build_direction_plan(response_id, profile, body.label, body.source, body.locale)

@app.get("/assessment/{response_id}/report")
def get_report(response_id: str, locale: str | None = None, template: str | None = None, user=Depends(get_optional_user)):
    owner_row = supabase.table('assessment_responses').select('user_id').eq('id', response_id).single().execute()
    if not owner_row.data:
        raise HTTPException(status_code=404, detail="No results found for this response")
    owner_user_id = owner_row.data.get('user_id')
    _assert_can_view_shared(owner_user_id, user)
    tier = get_effective_tier(owner_user_id)

    if locale not in (None, 'en', 'ar'):
        raise HTTPException(status_code=400, detail="locale must be 'en' or 'ar'")
    # The free PDF is open to anyone holding the link and can make a small AI call on first use, so cap repeats per report.
    if tier == "free" and not coach_chat_mod.check_rate_limit(f"pdf:{response_id}", (10, 3600)):
        raise HTTPException(status_code=429, detail="Too many downloads of this report. Please try again in a little while.")
    # The PDF follows the live report template (Settings -> Report Templates). ?template= previews another one, as
    # on the results page; anything unknown is ignored.
    template_override = template if template in REPORT_TEMPLATE_IDS else None

    try:
        pdf_bytes = create_report(response_id, supabase, tier=tier, locale_override=locale, template_override=template_override)
    except json.JSONDecodeError as e:
        # json.JSONDecodeError subclasses ValueError — must be caught before it so an
        # occasional malformed Gemini response isn't mistaken for the "not found" case below.
        send_failure_alert("PDF report download", e, response_id=response_id, supabase=supabase)
        raise HTTPException(status_code=502, detail="AI report generation failed, please try again")
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except (GoogleAPICallError, RequestException) as e:
        # Gemini's own request deadline (or the raw embedding call's timeout) was
        # hit — surface this as a retryable "still working on it" instead of the
        # confusing "Report generation failed: 504 The request timed out" that
        # GoogleAPICallError's str() otherwise produces.
        send_failure_alert("PDF report download", e, response_id=response_id, supabase=supabase)
        raise HTTPException(status_code=503, detail="Report generation is taking longer than expected. Please try again in a moment.")
    except Exception as e:
        send_failure_alert("PDF report download", e, response_id=response_id, supabase=supabase)
        raise HTTPException(status_code=500, detail="Report generation failed, please try again")

    filename = f"career-report-{response_id[:8]}{'-' + locale if locale else ''}.pdf"
    return StreamingResponse(
        io.BytesIO(pdf_bytes),
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )

@app.post("/assessment/{response_id}/report/email")
def email_report(response_id: str, background_tasks: BackgroundTasks, locale: str | None = None, user=Depends(get_optional_user)):
    owner_row = supabase.table('assessment_responses').select('user_id, email, full_name').eq('id', response_id).single().execute()
    if not owner_row.data:
        raise HTTPException(status_code=404, detail="No results found for this response")
    owner_user_id = owner_row.data.get('user_id')
    _assert_can_view(owner_user_id, user)
    tier = get_effective_tier(owner_user_id)

    if locale not in (None, 'en', 'ar'):
        raise HTTPException(status_code=400, detail="locale must be 'en' or 'ar'")

    to_email = owner_row.data.get('email')
    if not to_email:
        raise HTTPException(status_code=400, detail="No email address on file for this response")

    try:
        pdf_bytes = create_report(response_id, supabase, tier=tier, locale_override=locale)
    except json.JSONDecodeError as e:
        # json.JSONDecodeError subclasses ValueError — must be caught before it so an
        # occasional malformed Gemini response isn't mistaken for the "not found" case below.
        send_failure_alert("Email report", e, response_id=response_id, supabase=supabase)
        raise HTTPException(status_code=502, detail="AI report generation failed, please try again")
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except (GoogleAPICallError, RequestException) as e:
        send_failure_alert("Email report", e, response_id=response_id, supabase=supabase)
        raise HTTPException(status_code=503, detail="Report generation is taking longer than expected. Please try again in a moment.")
    except Exception as e:
        send_failure_alert("Email report", e, response_id=response_id, supabase=supabase)
        raise HTTPException(status_code=500, detail="Report generation failed, please try again")

    filename = f"career-report-{response_id[:8]}{'-' + locale if locale else ''}.pdf"
    template_row = supabase.table('email_templates').select('*').eq('key', 'report_email').limit(1).execute()
    background_tasks.add_task(
        send_report_email,
        to_email,
        owner_row.data.get('full_name'),
        pdf_bytes,
        filename,
        locale or 'en',
        template_row.data[0] if template_row.data else None,
        supabase,
    )
    return {"status": "queued", "email": to_email}

@app.get("/admin/email-templates")
def get_email_templates(_=Depends(require_admin)):
    data = supabase.table('email_templates').select('*').order('name').execute()
    return data.data or []

@app.put("/admin/email-templates/{key}")
def update_email_template(key: str, body: dict, _=Depends(require_admin)):
    result = supabase.table('email_templates').update(body).eq('key', key).execute()
    if not result.data:
        raise HTTPException(status_code=404, detail="Template not found")
    return result.data[0]


# Beta cohort start used by the "beta_incomplete" segment below — keep in sync
# with BETA_COHORT_START in the admin frontend (src/app/admin/page.tsx).
BETA_COHORT_START_ISO = "2026-09-06T00:00:00Z"


# Named audiences an admin can target from the scheduler. Add a new one here
# (and a matching branch in _resolve_segment_recipients) rather than a migration.
SEGMENT_KEYS = (
    'beta_incomplete',
    'assessment_abandoned',
    'waitlist_all',
    'waitlist_no_assessment',
    'waitlist_assessment_completed',
    'waitlist_assessment_no_feedback',
)


class ScheduledEmailCreate(BaseModel):
    template_key: str
    recipient_type: Literal['single', 'segment']
    recipient_email: str | None = None
    recipient_name: str | None = None
    segment_key: str | None = None
    locale: str = "en"
    variables: dict = {}
    scheduled_for: str  # ISO datetime (UTC)


@app.get("/admin/scheduled-emails")
def get_scheduled_emails(_=Depends(require_admin)):
    data = supabase.table('scheduled_emails').select('*').order('scheduled_for', desc=True).execute()
    return data.data or []


@app.get("/admin/scheduled-emails/segment-preview")
def preview_segment(segment_key: str, _=Depends(require_admin)):
    """Lets the admin UI show 'this will email N people' before a segment send
    is confirmed, plus a few sample addresses to sanity-check the filter."""
    if segment_key not in SEGMENT_KEYS:
        raise HTTPException(status_code=400, detail="Unknown segment_key")
    recipients = _resolve_segment_recipients(segment_key)
    return {"count": len(recipients), "sample": [r['email'] for r in recipients[:5]]}


@app.post("/admin/scheduled-emails")
def create_scheduled_email(body: ScheduledEmailCreate, _=Depends(require_admin)):
    if body.recipient_type == 'single' and not body.recipient_email:
        raise HTTPException(status_code=400, detail="recipient_email is required for a single recipient")
    if body.recipient_type == 'segment' and body.segment_key not in SEGMENT_KEYS:
        raise HTTPException(status_code=400, detail="segment_key must be one of: " + ", ".join(SEGMENT_KEYS))
    result = supabase.table('scheduled_emails').insert(body.model_dump()).execute()
    return result.data[0]


@app.put("/admin/scheduled-emails/{schedule_id}")
def update_scheduled_email(schedule_id: str, body: dict, _=Depends(require_admin)):
    result = supabase.table('scheduled_emails').update(body).eq('id', schedule_id).execute()
    if not result.data:
        raise HTTPException(status_code=404, detail="Schedule not found")
    return result.data[0]


@app.delete("/admin/scheduled-emails/{schedule_id}")
def delete_scheduled_email(schedule_id: str, _=Depends(require_admin)):
    supabase.table('scheduled_emails').delete().eq('id', schedule_id).execute()
    return {"status": "deleted"}


def _resolve_segment_recipients(segment_key: str) -> list[dict]:
    """Returns [{email, first_name, locale}] for a named admin-facing segment. Keep
    the 'beta_incomplete' cohort window in sync with BETA_COHORT_START in the admin
    frontend. waitlist_signups has no FK to assessment_responses/beta_feedback,
    so the waitlist_* segments are joined in Python by lowercased email rather
    than via a PostgREST embed. Each recipient carries their own locale (from
    their assessment if completed, else their waitlist signup) so the sender
    renders each person's actual language rather than one language per batch —
    both email_templates and render_template() already support per-call locale,
    this was just never threaded through from here."""
    if segment_key == 'beta_incomplete':
        rows = supabase.table('assessment_responses') \
            .select('email, full_name, locale') \
            .eq('completed', False) \
            .gte('created_at', BETA_COHORT_START_ISO) \
            .not_.is_('email', 'null') \
            .execute()
        recipients = []
        seen_emails = set()
        for r in (rows.data or []):
            email = (r.get('email') or '').strip().lower()
            if not email or email in seen_emails:
                continue
            seen_emails.add(email)
            recipients.append({
                "email": r['email'], "first_name": (r.get('full_name') or '').split(' ')[0],
                "locale": r.get('locale') or 'en',
            })
        return recipients

    if segment_key == 'assessment_abandoned':
        # People who gave their email, answered past "Your Details", then left. Each carries its personal resume
        # token (see /assessment/draft) and the ids of ALL its draft rows, so the sender can stamp every one and a
        # person with several drafts is never reminded twice.
        now = datetime.now(timezone.utc)
        drafts = _select_all(lambda: supabase.table('assessment_drafts')
            .select('id, email, full_name, locale, resume_token, last_activity_at')
            .lt('last_activity_at', (now - timedelta(hours=24)).isoformat())
            .gte('last_activity_at', (now - timedelta(days=DRAFT_MAX_AGE_DAYS)).isoformat())
            .is_('reminder_sent_at', 'null')
            .order('last_activity_at', desc=True))
        completed = {(r.get('email') or '').strip().lower() for r in _select_all(
            lambda: supabase.table('assessment_responses').select('email').eq('completed', True).order('id'))}
        # One reminder per person: an email that already has a reminded draft (rows are kept for DRAFT_MAX_AGE_DAYS)
        # is skipped even if it started a fresh draft since. This also caps how often a typed-in address can be mailed.
        already_reminded = {(r.get('email') or '').strip().lower() for r in _select_all(
            lambda: supabase.table('assessment_drafts').select('email').not_.is_('reminder_sent_at', 'null').order('id'))}
        by_email: dict[str, dict] = {}
        for d in drafts:   # newest first: the first row per email supplies the link
            email = (d.get('email') or '').strip().lower()
            if not email or email in completed or email in already_reminded:
                continue
            if email not in by_email:
                by_email[email] = {
                    "email": d['email'], "first_name": (d.get('full_name') or '').split(' ')[0],
                    "locale": d.get('locale') or 'en', "resume_token": d['resume_token'], "draft_ids": [],
                }
            by_email[email]["draft_ids"].append(d['id'])
        return list(by_email.values())

    if segment_key in ('waitlist_all', 'waitlist_no_assessment', 'waitlist_assessment_completed', 'waitlist_assessment_no_feedback'):
        waitlist_rows = supabase.table('waitlist_signups').select('email, name, locale').execute().data or []
        assessment_rows = supabase.table('assessment_responses').select('id, email, full_name, completed, locale').execute().data or []
        # A user can retake the assessment, producing multiple rows for the same
        # email — if any of them is completed, that's the row that should decide
        # this email's segment membership (not whichever row Supabase happens to
        # return last).
        assessment_by_email: dict[str, dict] = {}
        for r in assessment_rows:
            email = (r.get('email') or '').strip().lower()
            if not email:
                continue
            existing = assessment_by_email.get(email)
            if existing is None or (r.get('completed') and not existing.get('completed')):
                assessment_by_email[email] = r

        stage2_done_ids = set()
        if segment_key == 'waitlist_assessment_no_feedback':
            fb_rows = supabase.table('beta_feedback').select('response_id').not_.is_('stage2_completed_at', 'null').execute().data or []
            stage2_done_ids = {r['response_id'] for r in fb_rows}

        recipients = []
        seen_emails = set()
        for w in waitlist_rows:
            email = (w.get('email') or '').strip().lower()
            if not email or email in seen_emails:
                continue
            assessment = assessment_by_email.get(email)
            completed = bool(assessment and assessment.get('completed'))

            if segment_key == 'waitlist_no_assessment' and completed:
                continue
            if segment_key == 'waitlist_assessment_completed' and not completed:
                continue
            if segment_key == 'waitlist_assessment_no_feedback' and (not completed or assessment['id'] in stage2_done_ids):
                continue

            seen_emails.add(email)
            first_name = ((assessment or {}).get('full_name') or w.get('name') or '').split(' ')[0]
            # Prefer the locale they actually used to take the assessment (more
            # reliable signal of language ability than the waitlist form, which
            # may default from browser locale) — fall back to their waitlist
            # signup locale, then 'en'.
            locale = ((assessment or {}).get('locale') or w.get('locale') or 'en')
            recipient = {"email": w['email'], "first_name": first_name, "locale": locale}
            if assessment:
                # Lets the sender build a per-recipient beta_feedback_url for
                # templates that need one (e.g. beta_feedback_stage2).
                recipient["response_id"] = assessment['id']
            recipients.append(recipient)
        return recipients

    return []


@app.post("/internal/jobs/send-scheduled-emails")
def send_scheduled_emails(request: Request):
    """Sends whatever admin-scheduled emails (see /admin/scheduled-emails) are
    due. Called by a VPS crontab entry (not a browser), authenticated with a
    shared secret — same pattern as /internal/jobs/refresh-matches."""
    if not INTERNAL_JOBS_KEY or not hmac.compare_digest(request.headers.get("X-Internal-Key", ""), INTERNAL_JOBS_KEY):
        raise HTTPException(status_code=401, detail="Invalid internal key")

    now = datetime.now(timezone.utc)
    # Housekeeping: saved assessment drafts are kept for DRAFT_MAX_AGE_DAYS, then removed (best-effort).
    try:
        supabase.table('assessment_drafts').delete() \
            .lt('last_activity_at', (now - timedelta(days=DRAFT_MAX_AGE_DAYS)).isoformat()).execute()
    except Exception as e:
        print("Failed to purge expired assessment drafts:", e)
    # Auto-reminder: with the admin switch on, queue the "continue where you left off" email as soon as someone
    # is eligible (24h+ idle, not completed, never reminded — all decided by the segment). Skipped while an
    # earlier row is still pending/sending, and when nobody is eligible, so no empty "failed" rows pile up.
    if _is_auto_abandoned_reminder_enabled():
        try:
            open_rows = supabase.table('scheduled_emails').select('id') \
                .eq('segment_key', 'assessment_abandoned').in_('status', ['pending', 'sending']).limit(1).execute().data
            if not open_rows and _resolve_segment_recipients('assessment_abandoned'):
                supabase.table('scheduled_emails').insert({
                    'template_key': 'assessment_continue_reminder', 'recipient_type': 'segment',
                    'segment_key': 'assessment_abandoned', 'locale': 'en',
                    'scheduled_for': now.isoformat(),
                }).execute()
        except Exception as e:
            print("Failed to queue the automatic abandoned-assessment reminder:", e)
    due = _execute_with_retry(supabase.table('scheduled_emails')
        .select('*')
        .eq('status', 'pending')
        .lte('scheduled_for', now.isoformat()))

    processed = 0
    for row in (due.data or []):
        # Claim it first so an overlapping cron tick can't double-send.
        claim = supabase.table('scheduled_emails').update({'status': 'sending'}).eq('id', row['id']).eq('status', 'pending').execute()
        if not claim.data:
            continue
        processed += 1

        # Whatever happens below, this row must leave 'sending' — otherwise it's
        # excluded from the 'pending' query above and silently stuck forever.
        try:
            template_row = supabase.table('email_templates').select('*').eq('key', row['template_key']).limit(1).execute()
            template = template_row.data[0] if template_row.data else None
            if not template:
                supabase.table('scheduled_emails').update({
                    'status': 'failed', 'error': f"template '{row['template_key']}' not found", 'sent_at': datetime.now(timezone.utc).isoformat(),
                }).eq('id', row['id']).execute()
                continue
            if not template.get('is_active'):
                supabase.table('scheduled_emails').update({
                    'status': 'failed', 'error': f"template '{row['template_key']}' is not active", 'sent_at': datetime.now(timezone.utc).isoformat(),
                }).eq('id', row['id']).execute()
                continue

            if row['recipient_type'] == 'single':
                recipients = [{"email": row['recipient_email'], "first_name": row.get('recipient_name') or ''}]
            else:
                recipients = _resolve_segment_recipients(row['segment_key'])

            if not recipients:
                supabase.table('scheduled_emails').update({
                    'status': 'failed', 'error': 'No recipients matched', 'sent_at': datetime.now(timezone.utc).isoformat(),
                }).eq('id', row['id']).execute()
                continue

            sent_count = 0
            failed_count = 0
            last_error = None
            for i, recipient in enumerate(recipients):
                try:
                    # Segment recipients carry their own locale (see
                    # _resolve_segment_recipients); a single-recipient send has
                    # no such signal, so it falls back to the schedule's own
                    # locale field, which is exactly what the admin picked for
                    # that one person.
                    recipient_locale = recipient.get('locale') or row.get('locale') or 'en'
                    variables = {
                        **(row.get('variables') or {}),
                        "first_name": recipient.get('first_name') or (row.get('variables') or {}).get('first_name', ''),
                        # Matches the existing convention in /assessment/submit — the
                        # beta feedback template's {{full_name}} slot is filled with
                        # just the first name, not the full name.
                        "full_name": recipient.get('first_name') or (row.get('variables') or {}).get('full_name', ''),
                    }
                    if recipient.get('response_id'):
                        frontend_base = os.getenv('FRONTEND_URL', '').rstrip('/')
                        variables['beta_feedback_url'] = f"{frontend_base}/{recipient_locale}/beta-feedback/{recipient['response_id']}"
                        variables['results_url'] = f"{frontend_base}/{recipient_locale}/results/{recipient['response_id']}"
                    # {{continue_url}} for the "continue your assessment" template: a personal resume link when the
                    # recipient came from the assessment_abandoned segment, else the plain assessment page.
                    frontend_base = os.getenv('FRONTEND_URL', '').rstrip('/')
                    if recipient.get('resume_token'):
                        variables['continue_url'] = f"{frontend_base}/{recipient_locale}/assessment?resume={recipient['resume_token']}"
                    else:
                        variables.setdefault('continue_url', f"{frontend_base}/{recipient_locale}/assessment")
                    subject, html_body = render_template(template, variables, recipient_locale)
                    send_email(recipient['email'], subject, html_body, supabase=supabase)
                    sent_count += 1
                    if recipient.get('draft_ids'):
                        try:   # a bookkeeping failure must not turn a delivered email into a "failed" one
                            supabase.table('assessment_drafts') \
                                .update({'reminder_sent_at': datetime.now(timezone.utc).isoformat()}) \
                                .in_('id', recipient['draft_ids']).execute()
                        except Exception as e:
                            print("Failed to stamp reminder_sent_at:", e)
                except Exception as e:
                    failed_count += 1
                    last_error = str(e)
                if i < len(recipients) - 1:
                    # send_email opens a fresh SMTP connection + login per call — for a
                    # large segment, a small gap avoids tripping the mail provider's
                    # rate/connection limits partway through the batch.
                    time.sleep(0.3)

            supabase.table('scheduled_emails').update({
                'status': 'failed' if sent_count == 0 else 'sent',
                'sent_count': sent_count,
                'failed_count': failed_count,
                'error': last_error,
                'sent_at': datetime.now(timezone.utc).isoformat(),
            }).eq('id', row['id']).execute()
        except Exception as e:
            supabase.table('scheduled_emails').update({
                'status': 'failed', 'error': f"unexpected error: {e}", 'sent_at': datetime.now(timezone.utc).isoformat(),
            }).eq('id', row['id']).execute()

    return {"processed": processed}


class SmtpSettingsRequest(BaseModel):
    host: str
    port: int
    user: str
    password: str | None = None  # omitted/blank = keep existing password
    from_email: str
    from_name: str

@app.get("/admin/smtp-settings")
def get_smtp_settings(_=Depends(require_admin)):
    row = supabase.table('app_settings').select('value').eq('key', 'smtp_settings').execute()
    value = (row.data[0]['value'] if row.data else None) or {}
    return {**value, "password": "••••••••" if value.get("password") else ""}

@app.put("/admin/smtp-settings")
def update_smtp_settings(body: SmtpSettingsRequest, _=Depends(require_admin)):
    existing = supabase.table('app_settings').select('value').eq('key', 'smtp_settings').execute()
    current = (existing.data[0]['value'] if existing.data else None) or {}
    value = body.model_dump()
    if not value.get("password"):
        value["password"] = current.get("password", "")
    supabase.table('app_settings').upsert({
        'key': 'smtp_settings',
        'value': value,
        'updated_at': datetime.now(timezone.utc).isoformat(),
    }, on_conflict='key').execute()
    invalidate_smtp_cache()
    return {**value, "password": "••••••••" if value.get("password") else ""}

class TestModeRequest(BaseModel):
    enabled: bool

class OrgDomainRequest(BaseModel):
    domain: str = Field(max_length=253)
    org_name: str | None = Field(default=None, max_length=200)
    plan_code: str = "pathfinder"
    seat_limit: int = Field(ge=1, le=10000)
    expires_at: str | None = None       # ISO date/time; null = no end date
    active: bool = True

# Free-mail providers can never be an organization: granting "gmail.com" would hand free reports to everyone.
PUBLIC_EMAIL_DOMAINS = {
    "gmail.com", "googlemail.com", "yahoo.com", "ymail.com", "outlook.com", "hotmail.com", "live.com", "msn.com",
    "icloud.com", "me.com", "mac.com", "aol.com", "proton.me", "protonmail.com", "gmx.com", "mail.com",
    "zoho.com", "yandex.com", "qq.com", "163.com",
}
ORG_PLAN_CODES = ("pathfinder", "launchpad_monthly")

_ORG_DOMAIN_RE = re.compile(r'^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+$')

@app.get("/admin/org-domains")
def list_org_domains(_=Depends(require_admin)):
    domains = supabase.table('org_domain_usage').select('*').order('created_at', desc=True).execute().data or []
    grants = supabase.table('org_domain_grants').select('*').order('granted_at').execute().data or []
    # Which seat holders have finished an assessment (they have used the licence, not only claimed it). Best effort:
    # if this lookup fails the list still loads, with no completion counts.
    done_users: set = set()
    try:
        ids = list({g['user_id'] for g in grants if not g.get('revoked_at')})
        for i in range(0, len(ids), 100):
            rows = supabase.table('assessment_responses').select('user_id').eq('completed', True) \
                .in_('user_id', ids[i:i + 100]).execute().data or []
            done_users.update(r['user_id'] for r in rows if r.get('user_id'))
    except Exception as e:
        print("org-domains completion lookup failed:", repr(e))
    by_domain: dict = {}
    for g in grants:
        by_domain.setdefault(g['domain_id'], []).append({**g, 'completed': g['user_id'] in done_users})
    return [{**d, "grants": by_domain.get(d['id'], []),
             "seats_completed": sum(1 for g in by_domain.get(d['id'], []) if not g.get('revoked_at') and g['completed'])}
            for d in domains]

@app.post("/admin/org-domains")
def save_org_domain(body: OrgDomainRequest, _=Depends(require_admin)):
    domain = body.domain.strip().lower().lstrip("@")
    if not _ORG_DOMAIN_RE.match(domain):
        raise HTTPException(status_code=400, detail="Enter a domain like company.com")
    if domain in PUBLIC_EMAIL_DOMAINS:
        raise HTTPException(status_code=400, detail=f"{domain} is a public email provider and can't be an organization")
    if body.plan_code not in ORG_PLAN_CODES:
        raise HTTPException(status_code=400, detail="plan_code must be pathfinder or launchpad_monthly")
    expires_at = None
    if body.expires_at:
        try:
            expires_at = _parse_ts(body.expires_at).isoformat()
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid end date")
    supabase.table('org_domains').upsert({
        'domain': domain,
        'org_name': (body.org_name or '').strip() or None,
        'plan_code': body.plan_code,
        'seat_limit': body.seat_limit,
        'expires_at': expires_at,
        'active': body.active,
    }, on_conflict='domain').execute()
    _org_domains_cache["at"] = None   # the change applies on the next check, not a minute later
    return {"ok": True, "domain": domain}

@app.delete("/admin/org-domains/{domain_id}/grants/{user_id}")
def revoke_org_grant(domain_id: UUID, user_id: UUID, _=Depends(require_admin)):
    """Takes back one free seat: the seat is free again, and that person cannot claim it a second time. Their paid
    report locks again unless they have a paid purchase of their own, which is never touched."""
    did, uid = str(domain_id), str(user_id)
    done = supabase.table('org_domain_grants').update({'revoked_at': datetime.now(timezone.utc).isoformat()}) \
        .eq('domain_id', did).eq('user_id', uid).is_('revoked_at', 'null').execute()
    if not done.data:
        raise HTTPException(status_code=404, detail="Grant not found")
    paid = supabase.table('transactions').select('order_ref').eq('user_id', uid).eq('status', 'paid').limit(1).execute()
    if paid.data:
        return {"ok": True, "access_kept": True}   # they bought a plan themselves: only the free seat is taken back
    supabase.table('user_plans').update({
        'pathfinder_unlocked': False,
        'subscription_current_period_end': None,
        'subscription_status': None,
    }).eq('user_id', uid).execute()
    _invalidate_free_tier_report_cache(uid)
    return {"ok": True, "access_kept": False}

class DiscountCodeRequest(BaseModel):
    id: UUID | None = None                      # present = edit, absent = create
    code: str = Field(max_length=32)
    description: str | None = Field(default=None, max_length=200)
    discount_type: Literal['percent', 'fixed']
    percent_off: float | None = Field(default=None, gt=0, le=95)
    fixed_off_sar: float | None = Field(default=None, gt=0, le=10000)
    plan_codes: list[str] | None = None         # null/empty = every plan
    max_redemptions: int | None = Field(default=None, ge=1, le=1_000_000)
    max_per_user: int = Field(default=1, ge=1, le=100)
    starts_at: str | None = None
    expires_at: str | None = None
    active: bool = True

@app.get("/admin/discount-codes")
def list_discount_codes(_=Depends(require_admin)):
    return supabase.table('discount_code_usage').select('*').order('created_at', desc=True).execute().data or []

@app.post("/admin/discount-codes")
def save_discount_code(body: DiscountCodeRequest, _=Depends(require_admin)):
    code = body.code.strip().upper()
    if not DISCOUNT_CODE_RE.match(code):
        raise HTTPException(status_code=400, detail="Code must be 3-32 letters, numbers, - or _")
    if body.discount_type == 'percent' and body.percent_off is None:
        raise HTTPException(status_code=400, detail="Enter the percentage off")
    if body.discount_type == 'fixed' and body.fixed_off_sar is None:
        raise HTTPException(status_code=400, detail="Enter the amount off (SAR)")
    plans = list(body.plan_codes or [])
    if any(p not in PLAN_CATALOG for p in plans):
        raise HTTPException(status_code=400, detail="Unknown plan")
    try:
        starts = _parse_ts(body.starts_at).isoformat() if body.starts_at else None
        expires = _parse_ts(body.expires_at).isoformat() if body.expires_at else None
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid date")
    if starts and expires and _parse_ts(starts) >= _parse_ts(expires):
        raise HTTPException(status_code=400, detail="The end date must be after the start date")
    row = {
        'code': code, 'description': (body.description or '').strip() or None, 'discount_type': body.discount_type,
        'percent_off': body.percent_off if body.discount_type == 'percent' else None,
        'fixed_off_sar': body.fixed_off_sar if body.discount_type == 'fixed' else None,
        'plan_codes': plans or None, 'max_redemptions': body.max_redemptions, 'max_per_user': body.max_per_user,
        'starts_at': starts, 'expires_at': expires, 'active': body.active,
        'updated_at': datetime.now(timezone.utc).isoformat(),
    }
    try:
        if body.id:
            used = supabase.table('discount_code_usage').select('redeemed_count').eq('id', str(body.id)).execute().data
            if used and body.max_redemptions is not None and body.max_redemptions < used[0]['redeemed_count']:
                raise HTTPException(status_code=400, detail=f"{used[0]['redeemed_count']} uses are already redeemed: the limit can't be lower")
            supabase.table('discount_codes').update(row).eq('id', str(body.id)).execute()
        else:
            supabase.table('discount_codes').insert(row).execute()
    except HTTPException:
        raise
    except Exception as e:
        if 'duplicate' in str(e).lower() or '23505' in str(e):
            raise HTTPException(status_code=409, detail="That code already exists")
        print("save_discount_code failed:", repr(e))
        raise HTTPException(status_code=500, detail="Could not save the code")
    return {"ok": True, "code": code}

@app.get("/admin/discount-codes/{code_id}/redemptions")
def discount_redemptions(code_id: UUID, _=Depends(require_admin)):
    return supabase.table('discount_redemptions').select('email,plan_code,currency,original_amount,discount_amount,final_amount,status,created_at,redeemed_at') \
        .eq('code_id', str(code_id)).neq('status', 'released').order('created_at', desc=True).limit(200).execute().data or []

@app.delete("/admin/discount-codes/{code_id}")
def delete_discount_code(code_id: UUID, _=Depends(require_admin)):
    """Only a code nobody ever tried to use; otherwise switch it off so the history stays."""
    if supabase.table('discount_redemptions').select('id').eq('code_id', str(code_id)).limit(1).execute().data:
        raise HTTPException(status_code=409, detail="This code has been used. Switch it off instead of deleting it.")
    supabase.table('discount_codes').delete().eq('id', str(code_id)).execute()
    return {"ok": True}

@app.get("/admin/test-mode")
def get_test_mode(_=Depends(require_admin)):
    return {"enabled": _is_test_mode_enabled()}

@app.post("/admin/test-mode")
def set_test_mode(body: TestModeRequest, _=Depends(require_admin)):
    supabase.table('app_settings').upsert({
        'key': TEST_MODE_KEY,
        'value': body.enabled,
        'updated_at': datetime.now(timezone.utc).isoformat(),
    }, on_conflict='key').execute()
    _test_mode_cache["value"] = body.enabled
    _test_mode_cache["checked_at"] = datetime.now(timezone.utc)
    return {"enabled": body.enabled}

class HomepageModeRequest(BaseModel):
    mode: str

    @property
    def is_valid(self) -> bool:
        return self.mode in ("landing", "waitlist")

@app.get("/homepage-mode")
def get_homepage_mode_public():
    """Unauthenticated — read by the frontend root page on every request to decide
    whether to render the marketing landing page or the pre-launch waitlist page."""
    return {"mode": _get_homepage_mode()}

@app.get("/admin/homepage-mode")
def get_homepage_mode_admin(_=Depends(require_admin)):
    return {"mode": _get_homepage_mode()}

@app.post("/admin/homepage-mode")
def set_homepage_mode(body: HomepageModeRequest, _=Depends(require_admin)):
    if not body.is_valid:
        raise HTTPException(status_code=400, detail="mode must be 'landing' or 'waitlist'")
    supabase.table('app_settings').upsert({
        'key': HOMEPAGE_MODE_KEY,
        'value': body.mode,
        'updated_at': datetime.now(timezone.utc).isoformat(),
    }, on_conflict='key').execute()
    _homepage_mode_cache["value"] = body.mode
    _homepage_mode_cache["checked_at"] = datetime.now(timezone.utc)
    return {"mode": body.mode}

REPORT_TEMPLATE_KEY = "report_template"
REPORT_TEMPLATE_IDS = ("default", "clarity", "clarity-map", "constellation")
_report_template_cache: dict[str, Any] = {"value": "default", "checked_at": None}
_REPORT_TEMPLATE_CACHE_TTL = timedelta(seconds=10)

def _get_report_template() -> str:
    """Admin-chosen presentation of the results report (app_settings.report_template). 'default' is the
    original page; the others are the alternative templates built in the frontend. Cached briefly since every
    results page view reads it; an unknown or unreadable value falls back to 'default'."""
    now = datetime.now(timezone.utc)
    if _report_template_cache["checked_at"] and now - _report_template_cache["checked_at"] < _REPORT_TEMPLATE_CACHE_TTL:
        return _report_template_cache["value"]
    try:
        row = supabase.table('app_settings').select('value').eq('key', REPORT_TEMPLATE_KEY).execute()
        value = row.data[0]['value'] if row.data and row.data[0]['value'] in REPORT_TEMPLATE_IDS else 'default'
    except Exception as e:
        print("Report template lookup failed, defaulting to default:", e)
        value = 'default'
    _report_template_cache["value"] = value
    _report_template_cache["checked_at"] = now
    return value

class ReportTemplateRequest(BaseModel):
    template: str

@app.get("/report-template")
def get_report_template_public():
    """Unauthenticated: the results page reads this to decide which report template to render."""
    return {"template": _get_report_template()}

@app.get("/admin/report-template")
def get_report_template_admin(_=Depends(require_admin)):
    return {"template": _get_report_template(), "available": list(REPORT_TEMPLATE_IDS)}

@app.post("/admin/report-template")
def set_report_template(body: ReportTemplateRequest, _=Depends(require_admin)):
    if body.template not in REPORT_TEMPLATE_IDS:
        raise HTTPException(status_code=400, detail=f"template must be one of: {', '.join(REPORT_TEMPLATE_IDS)}")
    supabase.table('app_settings').upsert({
        'key': REPORT_TEMPLATE_KEY,
        'value': body.template,
        'updated_at': datetime.now(timezone.utc).isoformat(),
    }, on_conflict='key').execute()
    _report_template_cache["value"] = body.template
    _report_template_cache["checked_at"] = datetime.now(timezone.utc)
    return {"template": body.template}

@app.get("/multi-currency")
def get_multi_currency_public():
    """Unauthenticated: the site reads this to decide whether to show local currencies or SAR only."""
    return {"enabled": _is_multi_currency_enabled()}

@app.get("/admin/multi-currency")
def get_multi_currency_admin(_=Depends(require_admin)):
    return {"enabled": _is_multi_currency_enabled()}

@app.post("/admin/multi-currency")
def set_multi_currency(body: TestModeRequest, _=Depends(require_admin)):
    supabase.table('app_settings').upsert({
        'key': MULTI_CURRENCY_KEY,
        'value': body.enabled,
        'updated_at': datetime.now(timezone.utc).isoformat(),
    }, on_conflict='key').execute()
    _multi_currency_cache["value"] = body.enabled
    _multi_currency_cache["checked_at"] = datetime.now(timezone.utc)
    return {"enabled": body.enabled}

COACH_ENABLED_KEY = "coach_enabled"
GAMES_ENABLED_KEY = "games_enabled"
_COACH_SWITCH_CACHE_TTL = timedelta(seconds=10)
_coach_switch_cache: dict[str, dict[str, Any]] = {}

def _read_coach_switch(key: str) -> bool:
    """Admin on/off switch kept in app_settings under `key`, cached briefly. Defaults to OFF, including when the
    setting is missing or unreadable."""
    now = datetime.now(timezone.utc)
    cached = _coach_switch_cache.get(key)
    if cached and now - cached["checked_at"] < _COACH_SWITCH_CACHE_TTL:
        return cached["value"]
    try:
        row = supabase.table('app_settings').select('value').eq('key', key).execute()
        enabled = row.data[0]['value'] is True if row.data else False
    except Exception as e:
        print(f"Switch lookup failed for {key}, defaulting to off:", e)
        enabled = False
    _coach_switch_cache[key] = {"value": enabled, "checked_at": now}
    return enabled

def _write_coach_switch(key: str, enabled: bool) -> bool:
    supabase.table('app_settings').upsert({
        'key': key,
        'value': enabled,
        'updated_at': datetime.now(timezone.utc).isoformat(),
    }, on_conflict='key').execute()
    _coach_switch_cache[key] = {"value": enabled, "checked_at": datetime.now(timezone.utc)}
    return enabled

def _is_coach_enabled() -> bool:
    """Sarah, the coach, in the assessment (app_settings.coach_enabled). Off = no coach there and the feedback questions
    are the original form cards."""
    return _read_coach_switch(COACH_ENABLED_KEY)

def _is_games_enabled() -> bool:
    """The riddle / mini-games button (app_settings.games_enabled): the assessment's break button, the results loading
    screen's game and the games Sarah offers. Off = none of them is shown."""
    return _read_coach_switch(GAMES_ENABLED_KEY)

@app.get("/coach-enabled")
def get_coach_enabled_public():
    """Unauthenticated: the assessment and results pages read this to decide whether Sarah and the games are on."""
    return {"enabled": _is_coach_enabled(), "games": _is_games_enabled()}

def _alert_ai_cap_hit(spent: float, cap: float):
    send_failure_alert("AI daily spend cap reached",
                       RuntimeError(f"Estimated AI spend over the last 24h is ~${spent} (cap ${cap}). New AI generation is "
                                    "paused until it drops below the cap. Raise it with POST /admin/ai-daily-cap if this is expected."),
                       supabase=supabase)

ai_usage.set_cap_alert(_alert_ai_cap_hit)

class AiCapRequest(BaseModel):
    usd: float

@app.get("/admin/ai-daily-cap")
def get_ai_daily_cap(_=Depends(require_admin)):
    return ai_usage.budget_status(refresh=True)

@app.post("/admin/ai-daily-cap")
def set_ai_daily_cap(body: AiCapRequest, _=Depends(require_admin)):
    """Daily AI spend cap in USD (rolling 24h, estimated). 0 or less = no cap. Takes effect immediately."""
    supabase.table('app_settings').upsert({
        'key': ai_usage.CAP_SETTING_KEY, 'value': body.usd,
        'updated_at': datetime.now(timezone.utc).isoformat(),
    }, on_conflict='key').execute()
    return ai_usage.budget_status(refresh=True)

@app.get("/admin/ai-usage")
def get_ai_usage(days: int = 3, _=Depends(require_admin)):
    """Estimated Gemini / Claude spend for the last `days` days, with the biggest causes (see ai_usage.py)."""
    return ai_usage.summarize(days=max(1, min(days, 30)))

@app.get("/admin/coach-enabled")
def get_coach_enabled_admin(_=Depends(require_admin)):
    return {"enabled": _is_coach_enabled()}

@app.post("/admin/coach-enabled")
def set_coach_enabled(body: TestModeRequest, _=Depends(require_admin)):
    return {"enabled": _write_coach_switch(COACH_ENABLED_KEY, body.enabled)}

@app.get("/admin/games-enabled")
def get_games_enabled_admin(_=Depends(require_admin)):
    return {"enabled": _is_games_enabled()}

@app.post("/admin/games-enabled")
def set_games_enabled(body: TestModeRequest, _=Depends(require_admin)):
    return {"enabled": _write_coach_switch(GAMES_ENABLED_KEY, body.enabled)}

@app.get("/admin/auto-abandoned-reminder")
def get_auto_abandoned_reminder(_=Depends(require_admin)):
    return {"enabled": _is_auto_abandoned_reminder_enabled()}

@app.post("/admin/auto-abandoned-reminder")
def set_auto_abandoned_reminder(body: TestModeRequest, _=Depends(require_admin)):
    supabase.table('app_settings').upsert({
        'key': AUTO_ABANDONED_KEY,
        'value': body.enabled,
        'updated_at': datetime.now(timezone.utc).isoformat(),
    }, on_conflict='key').execute()
    return {"enabled": body.enabled}

@app.get("/beta-status")
def get_beta_status(request: Request):
    """Unauthenticated — read by the /assessment page to decide between the form and
    the "beta closed" page. `allowed` is true when the caller sent a valid preview secret."""
    closed, _ = _beta_settings()
    return {"closed": closed, "allowed": (not closed) or _beta_preview_allowed(request.headers.get('x-beta-preview'))}

def _beta_admin_payload() -> dict:
    closed, secret = _beta_settings()
    if not secret:
        secret = secrets.token_urlsafe(24)
        _save_beta_setting(BETA_PREVIEW_SECRET_KEY, secret)
    return {"closed": closed, "preview_secret": secret}

def _save_beta_setting(key: str, value) -> None:
    supabase.table('app_settings').upsert({
        'key': key,
        'value': value,
        'updated_at': datetime.now(timezone.utc).isoformat(),
    }, on_conflict='key').execute()
    _beta_cache["checked_at"] = None

class BetaClosedRequest(BaseModel):
    closed: bool

@app.get("/admin/beta-closed")
def get_beta_closed_admin(_=Depends(require_admin)):
    _beta_cache["checked_at"] = None
    return _beta_admin_payload()

@app.post("/admin/beta-closed")
def set_beta_closed(body: BetaClosedRequest, _=Depends(require_admin)):
    _beta_admin_payload()  # makes sure a preview secret exists before closing
    _save_beta_setting(BETA_CLOSED_KEY, body.closed)
    return _beta_admin_payload()

@app.post("/admin/beta-closed/regenerate")
def regenerate_beta_preview_secret(_=Depends(require_admin)):
    _save_beta_setting(BETA_PREVIEW_SECRET_KEY, secrets.token_urlsafe(24))
    return _beta_admin_payload()

class AiProviderRequest(BaseModel):
    provider: str

@app.get("/admin/ai-provider")
def get_ai_provider_admin(_=Depends(require_admin)):
    return {"provider": get_ai_provider()}

@app.post("/admin/ai-provider")
def set_ai_provider(body: AiProviderRequest, _=Depends(require_admin)):
    if body.provider not in VALID_PROVIDERS:
        raise HTTPException(status_code=400, detail="provider must be 'gemini' or 'claude'")
    supabase.table('app_settings').upsert({
        'key': AI_PROVIDER_KEY,
        'value': body.provider,
        'updated_at': datetime.now(timezone.utc).isoformat(),
    }, on_conflict='key').execute()
    invalidate_ai_provider_cache()
    return {"provider": body.provider}

class GeminiEnabledRequest(BaseModel):
    enabled: bool

@app.get("/admin/gemini-enabled")
def get_gemini_enabled_admin(_=Depends(require_admin)):
    """Master switch for every Google Gemini call. Off = Claude does all text generation and translation (no Gemini
    fallback) and the embedding lookups (coaching examples, semantic career matching) are skipped."""
    return {"enabled": is_gemini_enabled()}

@app.post("/admin/gemini-enabled")
def set_gemini_enabled(body: GeminiEnabledRequest, _=Depends(require_admin)):
    supabase.table('app_settings').upsert({
        'key': GEMINI_ENABLED_KEY,
        'value': body.enabled,
        'updated_at': datetime.now(timezone.utc).isoformat(),
    }, on_conflict='key').execute()
    invalidate_gemini_cache()
    invalidate_ai_provider_cache()
    return {"enabled": body.enabled}

@app.get("/admin/gemini-embeddings-enabled")
def get_gemini_embeddings_enabled_admin(_=Depends(require_admin)):
    """Embeddings-only switch: Gemini embeds (career matching, coaching examples) while gemini_enabled can stay off so Claude
    keeps all text generation and translation."""
    return {"enabled": is_gemini_embedding_enabled()}

@app.post("/admin/gemini-embeddings-enabled")
def set_gemini_embeddings_enabled(body: GeminiEnabledRequest, _=Depends(require_admin)):
    supabase.table('app_settings').upsert({
        'key': GEMINI_EMBED_KEY,
        'value': body.enabled,
        'updated_at': datetime.now(timezone.utc).isoformat(),
    }, on_conflict='key').execute()
    invalidate_gemini_cache()
    return {"enabled": body.enabled}

@app.get("/admin/country-profiles")
def get_country_profiles(_=Depends(require_admin)):
    data = supabase.table('country_profiles').select('*').order('country_name').execute()
    return data.data

def _require_gemini_for_embeddings():
    if not is_gemini_embedding_enabled():
        raise HTTPException(status_code=503, detail="Gemini embeddings are switched off (app_settings.gemini_embeddings_enabled), so embeddings cannot be built right now")

def _sync_country_embedding_if_possible(country_code: str, profile: dict):
    """The saved profile matters more than its embedding: with Gemini switched off the profile is kept and its embedding is
    rebuilt later (admin 'embed all')."""
    try:
        sync_country_profile_embedding(country_code, profile)
    except GeminiSwitchedOff as e:
        print(f"country profile {country_code} saved without a fresh embedding: {e}")

@app.post("/admin/country-profiles")
def create_country_profile(body: dict, _=Depends(require_admin)):
    result = supabase.table('country_profiles').insert(body).execute()
    if not result.data:
        raise HTTPException(status_code=500, detail="Failed to create country profile")
    profile = result.data[0]
    _sync_country_embedding_if_possible(profile['country_code'], profile)
    return profile

@app.put("/admin/country-profiles/{country_code}")
def update_country_profile(country_code: str, body: dict, _=Depends(require_admin)):
    result = supabase.table('country_profiles').update(body).eq('country_code', country_code).execute()
    profile = result.data[0] if result.data else {}
    if profile:
        _sync_country_embedding_if_possible(country_code, profile)
    return profile

@app.delete("/admin/country-profiles/{country_code}")
def delete_country_profile(country_code: str, _=Depends(require_admin)):
    supabase.table('country_profiles').delete().eq('country_code', country_code).execute()
    return {"deleted": country_code}

@app.post("/admin/country-profiles/embed-all")
def embed_all_country_profiles(_=Depends(require_admin)):
    _require_gemini_for_embeddings()
    profiles = supabase.table('country_profiles').select('*').execute().data or []
    for p in profiles:
        sync_country_profile_embedding(p['country_code'], p)
    return {"embedded": len(profiles)}

@app.post("/admin/careers/embed-all")
def embed_all_careers(_=Depends(require_admin)):
    _require_gemini_for_embeddings()
    careers = supabase.table('careers').select('*').execute().data or []
    for c in careers:
        sync_career_embedding(c['id'], c)
    return {"embedded": len(careers)}

@app.get("/admin/careers")
def get_careers_catalog(_=Depends(require_admin)):
    """Full career catalog with its current approve/reject state — the pool every
    AI recommendation (career-recommendations, ai-impact, courses, companies,
    job-listings) is filtered to `is_approved=True` from. Ordered by title so a
    rejected/re-approved entry doesn't jump around the list between loads.
    Excludes `embedding` — each row's 768-dim vector serializes to several KB of
    JSON, which was bloating this admin list (~200 rows) for no reason since the
    page never uses it."""
    data = _execute_with_retry(supabase.table('careers')
        .select('id,title,sector,riasec,top_values,top_strengths,work_pace,work_sector,'
                'entrepreneurship_friendly,education_fields,is_approved,created_at')
        .order('title'))
    return data.data or []

class CareerApprovalUpdate(BaseModel):
    is_approved: bool

@app.patch("/admin/careers/{career_id}")
def update_career_approval(career_id: str, body: CareerApprovalUpdate, _=Depends(require_admin)):
    result = _execute_with_retry(supabase.table('careers').update({'is_approved': body.is_approved}).eq('id', career_id))
    if not result.data:
        raise HTTPException(status_code=404, detail="Career not found")
    return {"ok": True}

@app.get("/admin/courses")
def get_courses(_=Depends(require_admin)):
    data = supabase.table('courses').select('*').order('created_at', desc=True).execute()
    return data.data or []

@app.post("/admin/courses")
def create_course(body: dict, _=Depends(require_admin)):
    result = supabase.table('courses').insert(body).execute()
    if not result.data:
        raise HTTPException(status_code=500, detail="Failed to create course")
    return result.data[0]

@app.put("/admin/courses/{course_id}")
def update_course(course_id: str, body: dict, _=Depends(require_admin)):
    result = supabase.table('courses').update(body).eq('id', course_id).execute()
    return result.data[0] if result.data else {}

@app.delete("/admin/courses/{course_id}")
def delete_course(course_id: str, _=Depends(require_admin)):
    supabase.table('courses').delete().eq('id', course_id).execute()
    return {"deleted": course_id}

@app.get("/assessment/{response_id}/courses")
def get_course_recommendations(response_id: str, locale: str | None = None, user=Depends(get_optional_user)):
    rows = _execute_with_retry(supabase.table('assessment_results').select('*').eq('response_id', response_id))
    profile = _execute_with_retry(supabase.table('assessment_responses')
        .select('country, education_field, career_direction, sectors_of_interest, experience_level, user_id, current_stage, answers')
        .eq('id', response_id).single())
    if not rows.data or not profile.data:
        raise HTTPException(status_code=404, detail="No results found for this response")
    owner_user_id = profile.data.get('user_id')
    _assert_can_view_shared(owner_user_id, user)
    if get_effective_tier(owner_user_id) == "free":
        return []
    summary = build_framework_output(rows.data)
    careers = _execute_with_retry(supabase.table('careers').select('*').eq('is_approved', True)).data or []
    semantic_scores = _get_semantic_scores(response_id, summary, profile.data)
    top5    = _report_order(response_id, score_careers(summary, profile.data, careers, semantic_scores), get_effective_tier(owner_user_id))[:5]

    # Each course is tied to one of the top careers, with what it is about and why it is suggested. An AI picks from
    # the real course list (report_generator.build_course_recommendations); nothing is added just to fill the list.
    from report_generator import build_course_recommendations
    return build_course_recommendations(response_id, summary, profile.data, top5, supabase,
                                        locale if locale in ('en', 'ar') else 'en')

JOB_LISTINGS_CACHE_TTL = timedelta(hours=24)

# GCC currencies are pegged to USD — fixed rates, no live FX API needed
CURRENCY_TO_USD = {
    "SAR": 1 / 3.75,
    "BHD": 1 / 0.376,
    "AED": 1 / 3.6725,
    "QAR": 1 / 3.64,
    "KWD": 1 / 0.3075,
    "OMR": 1 / 0.3845,
    "USD": 1.0,
}
COUNTRY_DEFAULT_CURRENCY = {
    "SA": "SAR", "BH": "BHD", "AE": "AED", "QA": "QAR", "KW": "KWD", "OM": "OMR",
}

def _select_all(query_builder, page_size: int = 1000):
    """PostgREST caps unbounded selects at ~1000 rows — page through with .range() to get everything."""
    rows = []
    offset = 0
    while True:
        page = query_builder().range(offset, offset + page_size - 1).execute().data or []
        rows.extend(page)
        if len(page) < page_size:
            break
        offset += page_size
    return rows

MARKET_ROLE_CATEGORIES = [
    "software engineer", "data analyst", "project manager", "accountant",
    "financial analyst", "marketing manager", "HR manager", "civil engineer",
    "mechanical engineer", "nurse", "doctor", "teacher", "sales manager",
    "operations manager", "supply chain", "business analyst", "architect",
    "cybersecurity", "logistics", "procurement", "legal counsel",
    "graphic designer", "banker", "consultant", "pharmacist",
]

MARKET_COUNTRIES = [
    {"code": "SA", "name": "Saudi Arabia", "query_suffix": "Saudi Arabia", "jooble_location": "Saudi Arabia"},
    {"code": "BH", "name": "Bahrain",      "query_suffix": "Bahrain",      "jooble_location": "Bahrain"},
    {"code": "AE", "name": "UAE",          "query_suffix": "United Arab Emirates", "jooble_location": "United Arab Emirates"},
    {"code": "QA", "name": "Qatar",        "query_suffix": "Qatar",        "jooble_location": "Qatar"},
    {"code": "KW", "name": "Kuwait",       "query_suffix": "Kuwait",       "jooble_location": "Kuwait"},
    {"code": "OM", "name": "Oman",         "query_suffix": "Oman",         "jooble_location": "Oman"},
]

def _get_week_start() -> str:
    today = datetime.now(timezone.utc).date()
    monday = today - timedelta(days=today.weekday())
    return monday.isoformat()

@app.post("/admin/market-analysis/fetch")
async def fetch_market_analysis(background_tasks: BackgroundTasks, _=Depends(require_admin)):
    week_start = _get_week_start()
    existing = supabase.table("market_fetch_status").select("status,started_at").eq("week", week_start).execute()
    if existing.data and existing.data[0]["status"] == "running":
        started_at = existing.data[0].get("started_at")
        stale = True
        if started_at:
            started_dt = datetime.fromisoformat(started_at.replace("Z", "+00:00"))
            stale = (datetime.now(timezone.utc) - started_dt) > timedelta(minutes=20)
        if not stale:
            return {"week": week_start, "status": "running"}

    supabase.table("market_fetch_status").upsert({
        "week": week_start, "status": "running", "inserted": 0, "errors": 0,
        "insert_error": None, "started_at": datetime.now(timezone.utc).isoformat(), "finished_at": None,
    }, on_conflict="week").execute()

    background_tasks.add_task(_run_market_fetch, week_start)
    return {"week": week_start, "status": "started"}


async def _run_market_fetch(week_start: str):
    import asyncio
    mega_key = os.getenv("JSEARCH_MEGA_KEY")
    jooble_key = os.getenv("JOOBLE_API_KEY")

    def finish(inserted=0, errors=0, insert_error=None):
        supabase.table("market_fetch_status").update({
            "status": "done", "inserted": inserted, "errors": errors,
            "insert_error": insert_error, "finished_at": datetime.now(timezone.utc).isoformat(),
        }).eq("week", week_start).execute()

    if not mega_key and not jooble_key:
        return finish(insert_error="No job source API keys configured (JSEARCH_MEGA_KEY / JOOBLE_API_KEY)")

    try:
        existing_rows = _select_all(lambda: supabase.table("job_market_snapshots").select("job_id").eq("fetched_week", week_start).order("id"))
    except Exception as e:
        print(f"Market fetch aborted before start: {type(e).__name__}: {e!r}")
        return finish(insert_error=f"{type(e).__name__}: {e}")
    seen_ids = {r["job_id"] for r in existing_rows}

    tasks = [(country, role) for country in MARKET_COUNTRIES for role in MARKET_ROLE_CATEGORIES]
    all_rows: list = []
    errors = 0

    async def fetch_jsearch(client: httpx.AsyncClient, country: dict, role: str):
        if not mega_key:
            return []
        for attempt in range(3):
            try:
                resp = await client.get(
                    "https://jsearch-mega.p.rapidapi.com/search",
                    params={"query": f"{role} {country['query_suffix']}", "num_pages": "1", "page": "1"},
                    headers={
                        "X-RapidAPI-Key": mega_key,
                        "X-RapidAPI-Host": "jsearch-mega.p.rapidapi.com",
                    },
                    timeout=12.0,
                )
                if resp.status_code == 429 and attempt < 2:
                    await asyncio.sleep(3 * (attempt + 1))
                    continue
                resp.raise_for_status()
                return [
                    {
                        "job_id": f"jsearch:{j.get('job_id')}",
                        "job_title": j.get("job_title"),
                        "company": j.get("employer_name"),
                        "location": f"{j.get('job_city', '')} {j.get('job_country', '')}".strip(),
                        "salary_min": j.get("job_min_salary"),
                        "salary_max": j.get("job_max_salary"),
                        "salary_currency": j.get("job_salary_currency"),
                        "url": j.get("job_apply_link"),
                    }
                    for j in (resp.json().get("data") or [])[:8] if j.get("job_id")
                ]
            except Exception as e:
                if attempt < 2 and isinstance(e, httpx.HTTPStatusError) and e.response.status_code == 429:
                    await asyncio.sleep(3 * (attempt + 1))
                    continue
                print(f"JSearch error [{country['code']}][{role}]: {type(e).__name__}: {e!r}")
                return None

    async def fetch_jooble(client: httpx.AsyncClient, country: dict, role: str):
        if not jooble_key:
            return []
        try:
            resp = await client.post(
                f"https://jooble.org/api/{jooble_key}",
                json={"keywords": role, "location": country["jooble_location"]},
                timeout=12.0,
            )
            resp.raise_for_status()
            return [
                {
                    "job_id": f"jooble:{j.get('id')}",
                    "job_title": j.get("title"),
                    "company": j.get("company"),
                    "location": j.get("location"),
                    "salary_min": None,
                    "salary_max": None,
                    "salary_currency": None,
                    "url": j.get("link"),
                }
                for j in (resp.json().get("jobs") or [])[:8] if j.get("id")
            ]
        except Exception as e:
            print(f"Jooble error [{country['code']}][{role}]: {type(e).__name__}: {e!r}")
            return None

    fatal_error = None
    try:
        async with httpx.AsyncClient() as client:
            # Small batches with a pause between them to stay under free-tier rate limits
            for i in range(0, len(tasks), 3):
                batch = tasks[i:i + 3]
                results = await asyncio.gather(*[
                    asyncio.gather(fetch_jsearch(client, c, r), fetch_jooble(client, c, r))
                    for c, r in batch
                ])
                if i + 3 < len(tasks):
                    await asyncio.sleep(1)
                for (country, role), (jsearch_jobs, jooble_jobs) in zip(batch, results):
                    for jobs in (jsearch_jobs, jooble_jobs):
                        if jobs is None:
                            errors += 1
                            continue
                        for job in jobs:
                            if job["job_id"] in seen_ids:
                                continue
                            seen_ids.add(job["job_id"])
                            all_rows.append({
                                "fetched_week": week_start,
                                "country_code": country["code"],
                                "country_name": country["name"],
                                "role_category": role,
                                **job,
                            })
    except Exception as e:
        print(f"Market fetch loop crashed: {type(e).__name__}: {e!r}")
        fatal_error = f"{type(e).__name__}: {e}"

    inserted = 0
    insert_error = fatal_error
    if all_rows:
        try:
            supabase.table("job_market_snapshots").upsert(all_rows, on_conflict="fetched_week,job_id").execute()
            inserted = len(all_rows)
        except Exception as e:
            print(f"Market snapshot insert failed: {e}")
            insert_error = insert_error or str(e)

    finish(inserted=inserted, errors=errors, insert_error=insert_error)


@app.get("/admin/market-analysis/fetch-status")
def get_market_fetch_status(_=Depends(require_admin)):
    week_start = _get_week_start()
    rows = supabase.table("market_fetch_status").select("*").eq("week", week_start).execute().data
    return rows[0] if rows else {"week": week_start, "status": "none"}

@app.get("/admin/market-analysis/trends")
def get_market_trends(_=Depends(require_admin)):
    rows = _select_all(lambda: supabase.table("job_market_snapshots").select("*").order("fetched_week", desc=False).order("id"))

    # Demand per role/week/country
    demand: dict = {}
    salary: dict = {}
    company_count: dict = {}   # company -> {SA: n, BH: n}
    role_titles: dict = {}     # role_category -> [job_title, ...]

    for r in rows:
        week = r["fetched_week"]
        country = r["country_code"]
        role = r["role_category"]
        key = (week, country, role)

        demand[key] = demand.get(key, 0) + 1

        if r.get("salary_min") or r.get("salary_max"):
            currency = r.get("salary_currency") or COUNTRY_DEFAULT_CURRENCY.get(country)
            rate = CURRENCY_TO_USD.get(currency)
            if rate:
                salary.setdefault(key, [])
                salary[key].extend(v * rate for v in [r.get("salary_min"), r.get("salary_max")] if v)

        company = (r.get("company") or "").strip()
        if company:
            if company not in company_count:
                company_count[company] = {"SA": 0, "BH": 0, "total": 0}
            company_count[company][country] = company_count[company].get(country, 0) + 1
            company_count[company]["total"] += 1

        title = (r.get("job_title") or "").strip()
        if title:
            role_titles.setdefault(role, {})
            role_titles[role][title] = role_titles[role].get(title, 0) + 1

    # Top 20 companies
    top_companies = sorted(
        [{"company": k, **v} for k, v in company_count.items()],
        key=lambda x: x["total"], reverse=True
    )[:20]

    # Top job titles per role (top 3)
    top_titles_by_role = {
        role: sorted(titles.items(), key=lambda x: x[1], reverse=True)[:3]
        for role, titles in role_titles.items()
    }

    # Recent 30 jobs (latest week)
    recent = supabase.table("job_market_snapshots") \
        .select("job_title, company, location, country_code, role_category, url, fetched_week, salary_min, salary_max, salary_currency") \
        .order("fetched_at", desc=True) \
        .limit(50) \
        .execute().data or []

    weeks = sorted({r["fetched_week"] for r in rows})
    roles = sorted({r["role_category"] for r in rows})

    return {
        "weeks": weeks,
        "roles": roles,
        "demand": [{"week": k[0], "country": k[1], "role": k[2], "count": v} for k, v in demand.items()],
        "salary": [{"week": k[0], "country": k[1], "role": k[2], "avg_salary_usd": round(sum(v)/len(v), 0)} for k, v in salary.items()],
        "top_companies": top_companies,
        "top_titles_by_role": top_titles_by_role,
        "recent_jobs": recent,
        "total_snapshots": len(rows),
        "total_companies": len(company_count),
    }

def _search_matching_jobs(response_id: str, ensure_report: bool = True) -> list[dict] | None:
    """Runs the JSearch/RapidAPI query for a response's top-3 matched careers.
    Shared by the on-demand /job-listings endpoint and the Launchpad daily
    job-matching refresh job (which passes ensure_report=False so it never generates a report). Returns None (not []) if the response has no
    scored assessment data to match against."""
    profile = supabase.table('assessment_responses') \
        .select('country, education_field, career_direction, sectors_of_interest, experience_level, current_stage, user_id, answers') \
        .eq('id', response_id).single().execute()
    rows = supabase.table('assessment_results') \
        .select('*') \
        .eq('response_id', response_id).execute()
    if not rows.data or not profile.data:
        return None
    # Uses the country they want to work in (QOTC) instead of where they live, and their study year.
    enrich_profile(profile.data)

    summary = build_framework_output(rows.data)
    careers = supabase.table('careers').select('*').eq('is_approved', True).execute().data or []
    semantic_scores = _get_semantic_scores(response_id, summary, profile.data)
    # The jobs are searched for the careers the report lists first, not the raw ranking.
    top3    = _report_order(response_id, score_careers(summary, profile.data, careers, semantic_scores), get_effective_tier(profile.data.get('user_id')), generate=ensure_report)[:3]

    raw_country = profile.data.get('country', '')
    country = COUNTRY_NAMES.get(raw_country, raw_country)
    country_code = COUNTRY_CODE_MAP.get(raw_country)
    # "Early career" is a current_stage (QO4) signal, not experience_level
    # (QO3B) — QO3B only asks actual years of experience for people who have
    # some, so it can't signal "no experience yet" on its own.
    is_early_career = profile.data.get('current_stage') in ENTERING_MARKET_STAGES
    # Still-enrolled users (high school/university) can't act on most "entry
    # level" job postings either — they need internships, not jobs. A fresh
    # grad who has already left school (current_stage == recent_graduate)
    # still gets real entry-level jobs via the is_early_career branch above.
    is_still_enrolled = profile.data.get('current_stage') in STILL_ENROLLED_STAGES
    rapidapi_key = os.getenv("RAPIDAPI_KEY")

    all_jobs = []
    seen_ids = set()

    # Recent graduates get entry-level jobs plus internships (one extra internship search for
    # their top career); still-enrolled users get internships only; everyone else regular jobs.
    # Final-year and postgraduate students are about to enter the market, so they also get entry-level jobs
    # (one extra search for their top career) alongside their internships.
    final_year_student = profile.data.get('current_stage') == 'university' and profile.data.get('study_year') in ('final_year', 'postgraduate', 'extended')
    searches = [(career, is_still_enrolled) for career in top3]
    if is_early_career and top3:
        searches.append((top3[0], True))
    if final_year_student and top3:
        searches.append((top3[0], False))
    per_search = 3 if (is_early_career or final_year_student) else 4
    # Highest education level we know they have: a graduate or a university student (about to have a bachelor's)
    # = bachelor's, a postgraduate student = postgraduate. Working users: unknown, so no education filter.
    stage_now = profile.data.get('current_stage')
    if stage_now == 'recent_graduate':
        user_education_rank = EDUCATION_RANK['bachelors']
    elif stage_now == 'university':
        user_education_rank = EDUCATION_RANK['postgraduate'] if profile.data.get('study_year') == 'postgraduate' else EDUCATION_RANK['bachelors']
    else:
        user_education_rank = None

    for career, internship_mode in searches:
        try:
            if internship_mode:
                query_prefix = "internship "
                job_requirements = None  # "internship" is not a valid job_requirements value (JSearch answers 400); use employment_types instead
            elif is_early_career or final_year_student:
                query_prefix = "entry level graduate "
                job_requirements = "under_3_years_experience,no_experience,no_degree"
            else:
                query_prefix = ""
                job_requirements = None
            def _jsearch(prefix: str, requirements):
                r = httpx.get(
                    "https://jsearch.p.rapidapi.com/search",
                    params={
                        "query": f"{prefix}{career['title']} {country}",
                        "num_pages": "1",
                        "page": "1",
                        **({"country": country_code.lower()} if country_code else {}),
                        # Bias JSearch's own results toward entry-level/internship
                        # postings for students/fresh grads rather than relying
                        # only on the post-fetch title/description filter below.
                        **({"job_requirements": requirements} if requirements else {}),
                        **({"employment_types": "INTERN"} if internship_mode else {}),
                    },
                    headers={
                        "X-RapidAPI-Key": rapidapi_key,
                        "X-RapidAPI-Host": "jsearch.p.rapidapi.com",
                    },
                    timeout=8.0,
                )
                r.raise_for_status()
                return r
            resp = _jsearch(query_prefix, job_requirements)
            # In smaller markets (Bahrain) the entry-level wording plus the JSearch requirements filter can match
            # nothing at all while the plain query finds plenty. The senior-title, freshness and requirements filters
            # below still keep only suitable postings, so retry once without that narrowing.
            if job_requirements and not (resp.json().get("data") or []):
                resp = _jsearch("", None)
            # Take the first `per_search` listings that pass the filters (not the first few raw results, which
            # the freshness / requirement filters below may all reject).
            kept_from_search = 0
            for job in (resp.json().get("data") or []):
                if kept_from_search >= per_search:
                    break
                job_id = job.get("job_id")
                job_title = job.get("job_title")
                employer_name = job.get("employer_name")
                job_country = job.get("job_country")
                if not is_appropriate(job_title, employer_name, job.get("job_description")):
                    continue
                if not is_region_eligible(job_title, job.get("job_description"), job_country, country_code):
                    continue
                # Internship postings are inherently entry-level, so the
                # senior-title filter (built for regular job postings) doesn't
                # apply to them.
                if not internship_mode and not is_seniority_appropriate(job_title, job.get("job_description"), is_early_career or final_year_student):
                    continue
                # Drop stale or expired postings, and ones that ask for more education or experience than they have.
                if not is_job_fresh(job):
                    continue
                req = parse_job_requirements(job)
                if internship_mode:
                    exp_cap = MAX_EXPERIENCE_MONTHS_INTERNSHIP
                elif is_early_career or final_year_student:
                    exp_cap = MAX_EXPERIENCE_MONTHS_EARLY_CAREER
                else:
                    exp_cap = None
                if not meets_requirements(req, user_education_rank, exp_cap):
                    continue
                if job_id and job_id not in seen_ids:
                    seen_ids.add(job_id)
                    kept_from_search += 1
                    all_jobs.append({
                        "job_id": job_id,
                        "title": job_title,
                        "company": employer_name,
                        "location": f"{job.get('job_city', '')} {job.get('job_country', '')}".strip(),
                        "source": job.get("job_publisher"),
                        "url": job.get("job_apply_link"),
                        "matched_career": career['title'],
                        "is_internship": internship_mode,
                        "posted_at": job_posted_date(job),
                        "requires_education": req["education"],
                        "requires_experience_months": req["experience_months"],
                    })
        except Exception as e:
            print("JSearch error:", e)
            continue

    return all_jobs[:12]


@app.get("/assessment/{response_id}/job-listings")
def get_job_listings(response_id: str, force: bool = False, user=Depends(get_optional_user)):
    owner_row = _execute_with_retry(supabase.table('assessment_responses').select('user_id,current_stage').eq('id', response_id).single())
    if not owner_row.data:
        raise HTTPException(status_code=404, detail="No results found for this response")
    _assert_can_view_shared(owner_row.data.get('user_id'), user)
    if force:
        _assert_can_force_refresh(owner_row.data.get('user_id'), user)
    # High-school users see majors and courses instead — no jobs or internships (and no JSearch spend).
    if owner_row.data.get('current_stage') in NO_LISTINGS_STAGES:
        return {"jobs": []}

    # The apply links are part of the paid plan. Free users still get title / company / source (the page shows
    # them as a blurred teaser), but never the link — the UI blur alone is not a paywall.
    is_free_viewer = not _is_admin(user) and get_effective_tier(owner_row.data.get('user_id')) == "free"
    def _visible(jobs: list) -> dict:
        if is_free_viewer:
            jobs = [{k: v for k, v in j.items() if k != 'url'} for j in jobs]
        return {"jobs": jobs}

    cached = _execute_with_retry(supabase.table('job_listings_cache').select('*').eq('response_id', response_id))
    if cached.data and not force:
        fetched_at = datetime.fromisoformat(cached.data[0]['fetched_at'])
        if datetime.now(timezone.utc) - fetched_at < JOB_LISTINGS_CACHE_TTL:
            return _visible(cached.data[0]['jobs'])

    result_jobs = _search_matching_jobs(response_id)
    if result_jobs is None:
        raise HTTPException(status_code=404, detail="No results found for this response")

    _execute_with_retry(supabase.table('job_listings_cache').upsert({
        'response_id': response_id,
        'jobs': result_jobs,
        'fetched_at': datetime.now(timezone.utc).isoformat(),
    }))

    return _visible(result_jobs)


@app.post("/internal/jobs/refresh-matches")
def refresh_job_matches(request: Request):
    """Daily job-matching refresh for Launchpad subscribers. Called by a VPS
    crontab entry (not a browser), authenticated with a shared secret rather
    than a user session — see the manual-deployment note for the cron entry."""
    if not INTERNAL_JOBS_KEY or not hmac.compare_digest(request.headers.get("X-Internal-Key", ""), INTERNAL_JOBS_KEY):
        raise HTTPException(status_code=401, detail="Invalid internal key")

    plans = supabase.table('user_plans') \
        .select('user_id, subscription_current_period_end') \
        .not_.is_('subscription_current_period_end', 'null') \
        .execute()
    now = datetime.now(timezone.utc)
    launchpad_user_ids = [
        p['user_id'] for p in (plans.data or [])
        if datetime.fromisoformat(p['subscription_current_period_end']) > now
    ]

    inserted = 0
    for user_id in launchpad_user_ids:
        latest = supabase.table('assessment_responses') \
            .select('id') \
            .eq('user_id', user_id) \
            .eq('completed', True) \
            .order('created_at', desc=True) \
            .limit(1).execute()
        if not latest.data:
            continue
        response_id = latest.data[0]['id']

        jobs = _search_matching_jobs(response_id, ensure_report=False) or []
        existing_ids = {
            row['job_data'].get('job_id')
            for row in (supabase.table('job_matches').select('job_data').eq('user_id', user_id).execute().data or [])
        }
        new_jobs = [j for j in jobs if j.get('job_id') not in existing_ids]
        for job in new_jobs:
            supabase.table('job_matches').insert({
                'user_id': user_id,
                'response_id': response_id,
                'job_data': job,
            }).execute()
        inserted += len(new_jobs)

    return {"users_checked": len(launchpad_user_ids), "jobs_inserted": inserted}


JOB_MATCHES_RETRY_TTL = timedelta(hours=6)

@app.get("/jobs/my-matches")
def get_my_job_matches(user=Depends(get_current_user)):
    if get_effective_tier(user.id) != "launchpad":
        return []

    data = supabase.table('job_matches') \
        .select('*') \
        .eq('user_id', user.id) \
        .order('matched_at', desc=True) \
        .execute()
    rows = data.data or []
    real_rows = [r for r in rows if not r['job_data'].get('_no_results')]
    if real_rows:
        return real_rows

    # No real matches yet — either the daily cron hasn't run for this user yet
    # (fresh Launchpad subscriber) or tier access came from test mode rather
    # than a real subscription (test mode never appears in the cron's
    # subscriber list). Fetch on demand instead of making them wait.
    #
    # If the last attempt (real or empty) was recent, don't retry — every
    # dashboard reload calls this endpoint, and test-mode walkthroughs in
    # particular reload far more often than a real subscriber would, which
    # would otherwise burn the JSearch/RapidAPI quota on repeat empty results.
    if rows:
        last_attempt = datetime.fromisoformat(rows[0]['matched_at'])
        if datetime.now(timezone.utc) - last_attempt < JOB_MATCHES_RETRY_TTL:
            return []

    latest = supabase.table('assessment_responses') \
        .select('id') \
        .eq('user_id', user.id) \
        .eq('completed', True) \
        .order('created_at', desc=True) \
        .limit(1).execute()
    if not latest.data:
        return []

    jobs = _search_matching_jobs(latest.data[0]['id'], ensure_report=False) or []
    if not jobs:
        supabase.table('job_matches').insert({
            'user_id': user.id,
            'response_id': latest.data[0]['id'],
            'job_data': {'_no_results': True},
        }).execute()
        return []

    inserted = []
    for job in jobs:
        row = supabase.table('job_matches').insert({
            'user_id': user.id,
            'response_id': latest.data[0]['id'],
            'job_data': job,
        }).execute()
        if row.data:
            inserted.append(row.data[0])
    return inserted


@app.get("/assessment/my-assessments")
def get_my_assessments(user=Depends(get_current_user)):
    responses = supabase.table('assessment_responses') \
        .select('id, full_name, country, completed, created_at, locale') \
        .eq('user_id', user.id) \
        .eq('completed', True) \
        .order('created_at', desc=True) \
        .execute()

    items = []
    for r in (responses.data or []):
        top_type = None
        rows = supabase.table('assessment_results').select('*').eq('response_id', r['id']).execute()
        if rows.data:
            summary = build_framework_output(rows.data)
            top_types = summary.get('riasec', {}).get('top_types') or []
            top_type = top_types[0] if top_types else None
        items.append({**r, 'top_type': top_type})
    return items


@app.get("/applications")
def list_applications(user=Depends(get_current_user)):
    data = supabase.table('applications') \
        .select('*') \
        .eq('user_id', user.id) \
        .order('created_at', desc=True) \
        .execute()
    return data.data or []


@app.post("/applications")
def create_application(body: ApplicationCreate, user=Depends(get_current_user)):
    row = {**body.model_dump(), "user_id": user.id, "status": "saved"}
    result = supabase.table('applications').insert(row).execute()
    if not result.data:
        raise HTTPException(status_code=500, detail="Failed to save application")
    return result.data[0]


@app.patch("/applications/{application_id}")
def update_application(application_id: str, body: ApplicationUpdate, user=Depends(get_current_user)):
    updates = {k: v for k, v in body.model_dump().items() if v is not None}
    if not updates:
        raise HTTPException(status_code=400, detail="No fields to update")
    if 'status' in updates:
        if updates['status'] not in APPLICATION_STATUSES:
            raise HTTPException(status_code=400, detail="Invalid status")
        if updates['status'] == 'applied':
            updates['applied_at'] = datetime.now(timezone.utc).isoformat()
    result = supabase.table('applications') \
        .update(updates) \
        .eq('id', application_id) \
        .eq('user_id', user.id) \
        .execute()
    if not result.data:
        raise HTTPException(status_code=404, detail="Application not found")
    return result.data[0]


@app.delete("/applications/{application_id}")
def delete_application(application_id: str, user=Depends(get_current_user)):
    supabase.table('applications').delete().eq('id', application_id).eq('user_id', user.id).execute()
    return {"deleted": application_id}

@app.get("/assessment/{response_id}/companies")
def get_companies_suggestions(response_id: str, user=Depends(get_optional_user)):
    profile = _execute_with_retry(supabase.table('assessment_responses')
        .select('country, education_field, career_direction, sectors_of_interest, experience_level, user_id, current_stage, answers')
        .eq('id', response_id).single())
    rows = _execute_with_retry(supabase.table('assessment_results')
        .select('*')
        .eq('response_id', response_id))
    if not rows.data or not profile.data:
        raise HTTPException(status_code=404, detail="No results found for this response")
    enrich_profile(profile.data)  # country to work in (QOTC)
    owner_user_id = profile.data.get('user_id')
    _assert_can_view_shared(owner_user_id, user)
    tier = get_effective_tier(owner_user_id)
    if tier == "free":
        return []
    # The employer target list is for graduates and working users, not students.
    if profile.data.get('current_stage') in NO_COMPANIES_STAGES:
        return []
    company_limit = 50 if tier == "launchpad" else 20

    summary = build_framework_output(rows.data)
    careers = _execute_with_retry(supabase.table('careers').select('*').eq('is_approved', True)).data or []
    semantic_scores = _get_semantic_scores(response_id, summary, profile.data)
    top5    = score_careers(summary, profile.data, careers, semantic_scores)[:5]

    sectors = list(dict.fromkeys(c['sector'] for c in top5))
    country_code = COUNTRY_CODE_MAP.get(profile.data.get('country', ''))

    query = supabase.table('companies').select(
        'id, name_en, sector, size, is_government, career_page_url, logo_url, country_code'
    )
    if country_code:
        query = query.eq('country_code', country_code)
    if sectors:
        query = query.in_('sector', sectors)

    result = _execute_with_retry(query.order('name_en').limit(company_limit))
    return [c for c in (result.data or []) if is_appropriate(c.get('name_en'), c.get('sector'))]

def _claim_token(response_id: str) -> str:
    """Proof that a browser took this assessment: an HMAC of the response id with a server secret. It is handed back
    only in the submit response (the browser keeps it), so someone who merely holds a shared report link cannot
    compute it. Stateless, so no database column is needed."""
    secret = os.getenv("CLAIM_TOKEN_SECRET") or HUB_API_KEY or os.getenv("SUPABASE_KEY")
    if not secret:   # never sign with an empty key: the token would be guessable
        return ""
    return hmac.new(secret.encode(), f"claim:{response_id}".encode(), hashlib.sha256).hexdigest()[:40]

def _claim_response(user, response_id: str | None, token: str | None) -> int:
    """Attaches an unowned report to this account when the claim token is valid. Returns how many rows changed."""
    expected = _claim_token(str(response_id)) if response_id else ""
    if not expected or not token or not hmac.compare_digest(expected, str(token)):
        return 0
    if _assessment_slots_left(user) == 0:   # paid account already holds its one full report: this one stays unlinked (free view)
        return 0
    result = supabase.table('assessment_responses').update({"user_id": user.id}) \
        .eq('id', str(response_id)).is_('user_id', 'null').execute()
    return len(result.data or [])

class ClaimRequest(BaseModel):
    token: str = Field(max_length=100)

@app.post("/assessment/{response_id}/claim")
def claim_assessment(response_id: str, body: ClaimRequest, user=Depends(get_current_user)):
    """Saves the report this browser just took to the account it signed up or signed in with, even when the account
    email differs from the email typed in the assessment (link-by-email only matches equal emails)."""
    return {"linked": _claim_response(user, response_id, body.token)}

@app.post("/assessment/link-by-email")
def link_by_email(user=Depends(get_current_user)):
    # Escape ILIKE wildcards in the email so a "_" (a valid, common local-part
    # character) or "%" can't widen the match to someone else's response —
    # this must stay case-insensitive (ilike, not eq) since assessment emails
    # aren't consistently lowercased at submit time.
    safe_email = (user.email or '').replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')
    slots = _assessment_slots_left(user)
    if slots is None:
        result = supabase.table('assessment_responses') \
            .update({"user_id": user.id}) \
            .ilike('email', safe_email) \
            .is_('user_id', 'null') \
            .execute()
        linked = len(result.data or [])
    else:
        # Paid account: only as many reports as it still has room for, newest first; the rest stay unlinked (free view).
        linked = 0
        if slots > 0:
            ids = [r['id'] for r in (supabase.table('assessment_responses').select('id').ilike('email', safe_email)
                   .is_('user_id', 'null').order('created_at', desc=True).limit(slots).execute().data or [])]
            if ids:
                linked = len(supabase.table('assessment_responses').update({"user_id": user.id}).in_('id', ids)
                             .is_('user_id', 'null').execute().data or [])
    # A claim made at sign-up travels in the account's metadata, so it still works when the confirmation email is
    # opened in a different browser from the one that took the assessment.
    claim = (user.user_metadata or {}).get("claim") or {}
    if isinstance(claim, dict):
        linked += _claim_response(user, claim.get("response_id"), claim.get("token"))
    return {"linked": linked}

@app.get("/admin/sales")
def list_sales(_=Depends(require_admin)):
    """Payments recorded from the shop webhook (transactions), newest first, with the buyer's name/email from their
    latest assessment. Launchpad orders include a 1:1 coaching session, flagged as coaching_included."""
    rows = _execute_with_retry(supabase.table('transactions').select('*').order('created_at', desc=True)).data or []
    user_ids = list({r['user_id'] for r in rows if r.get('user_id')})
    people: dict[str, dict] = {}
    if user_ids:
        ar = _execute_with_retry(supabase.table('assessment_responses')
                                 .select('user_id, full_name, email, country, created_at')
                                 .in_('user_id', user_ids).order('created_at', desc=True)).data or []
        for a in ar:
            people.setdefault(a['user_id'], a)  # newest first, so the first one seen is the latest
    # Parent purchases are booked under the parent's own (silent) account, which has no assessment: show the parent instead of a blank.
    parent_by_order: dict[str, dict] = {}
    try:
        refs = [r['order_ref'] for r in rows if r.get('order_ref')]
        if refs:
            for pp in (_execute_with_retry(supabase.table('parent_purchases').select('order_ref, parent_email, child_first_name').in_('order_ref', refs)).data or []):
                parent_by_order[pp['order_ref']] = pp
    except Exception as e:
        print("admin sales: parent purchase lookup failed:", repr(e)[:120])
    out = []
    for r in rows:
        p = people.get(r.get('user_id')) or {}
        pp = parent_by_order.get(r.get('order_ref'))
        if pp:
            p = {'full_name': f"Parent of {pp.get('child_first_name') or 'a child'}", 'email': pp['parent_email'], 'country': None}
        out.append({
            **r,
            'full_name': p.get('full_name'),
            'email': p.get('email'),
            'country': p.get('country'),
            'coaching_included': str(r.get('plan_code') or '').startswith('launchpad'),
        })
    return out

@app.get("/admin/coaching-sessions")
def list_coaching_sessions(user=Depends(require_admin)):
    result = supabase.table("coaching_sessions") \
        .select("id, client_label, topic, session_date, created_at") \
        .order("created_at", desc=True) \
        .execute()
    return result.data or []

@app.post("/admin/coaching-sessions")
def create_coaching_session(
    payload: coachingSessionRequest,
    user=Depends(require_admin),
):
    _require_gemini_for_embeddings()   # a transcript is stored as embedded chunks, so it cannot be saved while Gemini is off
    result = supabase.table("coaching_sessions").insert({
        "client_label": payload.client_label,
        "topic": payload.topic,
        "session_date": payload.session_date,
        "raw_transcript": payload.raw_transcript,
    }).execute()
    session = result.data[0]

    chunks = chunk_transcript(payload.raw_transcript)
    embed_and_store_chunks(session["id"], chunks)

    return {"session_id": session["id"], "chunks_created": len(chunks)}

@app.post("/coach")
def coach(payload: CoachRequest, user=Depends(get_current_user)):
    if get_effective_tier(user.id) == "free" and not _is_admin(user):
        raise HTTPException(status_code=403, detail="The AI coach is part of the paid plans")
    # The coaching-library examples and country context come from an embedding of the question. They are an extra: if the
    # embedding is unavailable (Gemini switched off, out of credit, or down) the coach still answers without them.
    try:
        query_embedding = _gemini_embed(payload.message)
        matches = supabase.rpc("match_coaching_chunks", {
            "query_embedding": query_embedding,
            "match_count": 5,
        }).execute().data or []
        country_matches = supabase.rpc("match_country_profiles", {
            "query_embedding": query_embedding,
            "match_count": 2,
        }).execute().data or []
    except Exception as e:
        print(f"coach: answering without library context ({type(e).__name__}): {str(e)[:120]}")
        matches, country_matches = [], []

    examples = "\n\n".join(
        f"Situation: {m['situation']}\nCoach response: {m['coach_response']}"
        for m in matches
    )

    country_context = ""
    if country_matches:
        country_context = "\n\nRelevant country labour market context:\n" + "\n\n".join(
            f"Country: {c['country_name']}\n"
            f"Context tier: {c.get('context_tier', '')}\n"
            f"Labour market authority: {c.get('labour_market_authority', '')}\n"
            f"Nationalisation programme: {c.get('nationalisation_programme', '')}\n"
            f"Strategic priorities: {json.dumps(c.get('strategic_priorities') or {})}"
            for c in country_matches
        )

    try:
        ai_usage.check_budget()
    except ai_usage.DailyCapExceeded:
        raise HTTPException(status_code=503, detail="AI Coach is temporarily unavailable, please try again later.")
    system_prompt = f"{WRITING_RULES}{METHODOLOGY_DOC}\n\n{CULTURAL_GUARDRAIL}\n\nRelevant past examples:\n{examples}{country_context}"

    try:
        response = client.messages.create(
            model="claude-sonnet-4-6",
            max_tokens=1024,
            system=system_prompt,
            messages=payload.conversation_history + [{"role": "user", "content": payload.message}],
            timeout=30.0,
        )
    except Exception as e:
        send_failure_alert("AI Coach chat", e, user_email=user.email, user_name=(user.user_metadata or {}).get("full_name"), supabase=supabase)
        # See the AI Impact generation handler above for why this is an
        # HTTPException rather than a bare `raise`.
        raise HTTPException(status_code=500, detail="AI Coach is temporarily unavailable, please try again.")
    ai_usage.record(provider="claude", model="claude-sonnet-4-6", kind="coach_paid", label="coach_paid",
                    **ai_usage.from_claude(getattr(response, "usage", None)))
    return {"reply": response.content[0].text}


class CoachChatRequest(BaseModel):
    mode: Literal["assessment", "results", "landing", "gate"]
    message: str = Field(min_length=1, max_length=500)
    history: list[dict] = Field(default_factory=list, max_length=12)
    locale: Literal["en", "ar"] = "en"
    # results mode: which report is being viewed. assessment mode: a random per-browser session id (rate limiting only).
    response_id: str | None = Field(default=None, max_length=64)
    session_id: str | None = Field(default=None, max_length=64)
    question_index: int | None = Field(default=None, ge=1, le=500)
    question_total: int | None = Field(default=None, ge=1, le=500)
    # The question currently on screen (assessment mode), so Sarah can explain it. Public assessment wording only.
    question_text: str | None = Field(default=None, max_length=600)
    question_type: str | None = Field(default=None, max_length=30)
    question_options: list[str] | None = Field(default=None, max_length=10)
    # gate mode (hint mode): the top interest types / personality traits the pay screen already shows for free
    profile: dict | None = None
    # assessment mode: the person chose "career changer" as their stage (QO4)
    career_changer: bool = False

@app.post("/coach/chat")
def coach_chat(payload: CoachChatRequest, request: Request, user=Depends(get_optional_user)):
    """Two-way coach bubble (Claude Haiku). See coach_chat.py: assessment mode gets no user data, results mode gets
    only the profile summary every tier already sees. Not the paid /coach (Claude + coaching library)."""
    if not _is_coach_enabled():
        return {"reply": None, "limited": True}   # coach switched off (admin Coach tab)
    # Behind Traefik the LAST X-Forwarded-For entry is the one the proxy appended; earlier ones are client-supplied.
    ip = _client_ip(request)
    if not coach_chat_mod.check_rate_limit(f"ip:{ip}", coach_chat_mod.LIMIT_PER_IP):
        raise HTTPException(status_code=429, detail="Too many messages, please try again later.")

    if not coach_chat_mod.within_daily_budget():
        return {"reply": None, "limited": True}   # the coach rests for now; the page shows its normal "try later" message

    tier, summary = "free", None
    if payload.mode == "results":
        if not payload.response_id:
            raise HTTPException(status_code=400, detail="response_id is required in results mode")
        if not coach_chat_mod.check_rate_limit(f"resp:{payload.response_id}", coach_chat_mod.LIMIT_RESULTS_RESPONSE):
            raise HTTPException(status_code=429, detail="Too many messages, please try again later.")
        profile = _execute_with_retry(supabase.table('assessment_responses')
            .select('user_id').eq('id', payload.response_id).single())
        if not profile.data:
            raise HTTPException(status_code=404, detail="No results found for this response")
        rows = _execute_with_retry(supabase.table('assessment_results')
            .select('framework, dimension, normalized_score').eq('response_id', payload.response_id))
        if not rows.data:
            raise HTTPException(status_code=404, detail="No results found for this response")
        summary = build_framework_output(rows.data)
        tier = "launchpad" if _is_admin(user) else get_effective_tier(profile.data.get('user_id'))
    elif payload.mode in ("landing", "gate"):
        if not payload.session_id:
            raise HTTPException(status_code=400, detail=f"session_id is required in {payload.mode} mode")
        if not coach_chat_mod.check_rate_limit(f"{'land' if payload.mode == 'landing' else 'gate'}:{payload.session_id}", coach_chat_mod.LIMIT_LANDING_SESSION):
            return {"reply": None, "limited": True}
        # Pay-gate hint mode: only LIMIT_GATE_HINTS (3) free questions per session, then a fixed message and no AI call.
        if payload.mode == "gate" and not coach_chat_mod.check_rate_limit(f"gatehint:{payload.session_id}", coach_chat_mod.LIMIT_GATE_HINTS):
            return {"reply": coach_chat_mod.GATE_HINTS_USED[payload.locale], "limited": False, "hints_left": 0}
    else:
        if not payload.session_id:
            raise HTTPException(status_code=400, detail="session_id is required in assessment mode")
        if not coach_chat_mod.check_rate_limit(f"sess:{payload.session_id}", coach_chat_mod.LIMIT_ASSESSMENT_SESSION):
            # Not an error the user needs to see as one: the coach just stops chatting for now.
            return {"reply": None, "limited": True}

    try:
        reply = coach_chat_mod.generate_reply(payload.mode, payload.message, payload.history, payload.locale, tier, summary,
                                              (payload.question_index, payload.question_total) if payload.question_index and payload.question_total else None,
                                              {"text": payload.question_text, "type": payload.question_type, "options": payload.question_options}
                                              if payload.mode == "assessment" and payload.question_text else None,
                                              payload.profile if payload.mode == "gate" else None,
                                              payload.career_changer and payload.mode == "assessment")
    except Exception as e:
        print("Coach chat failed:", repr(e))
        raise HTTPException(status_code=503, detail="The coach is unavailable right now.")
    return {"reply": reply, "limited": False}


# ── Discount codes ─────────────────────────────────────────────────────────────
DISCOUNT_CODE_RE = re.compile(r'^[A-Z0-9_-]{3,32}$')
DISCOUNT_HOLD_MINUTES = 120   # keep in step with the 120 minutes in discount_code_usage (migrations/discount_codes.sql); long enough to finish paying at the gateway
_THREE_DECIMALS = {"BHD", "KWD", "OMR"}

def _base_sar(plan_code: str, plan: dict):
    """The SAR price right now: the launch price while it applies, the standard price after. PATHFINDER_TEST_AMOUNT always wins."""
    if _test_amount or _launch_price_active():
        return plan["amount"]
    return STANDARD_PRICES_SAR.get(plan_code, plan["amount"])

def _is_upgrade(user_id: str, plan_code: str) -> bool:
    """Launchpad bought on top of an existing Pathfinder purchase (charged the upgrade price)."""
    return plan_code == "launchpad_monthly" and not _test_amount and bool(user_id) and _owns_pathfinder(user_id)

def _resolve_price(user_id: str, plan_code: str, plan: dict, wanted_currency: str | None):
    """The amount and currency a buyer is charged before any discount: SAR unless the admin multi-currency switch is on
    and the buyer asked for a currency we have a price for. PATHFINDER_TEST_AMOUNT (payment testing) always wins, so test
    charges never change currency. Adding Launchpad on top of an existing Pathfinder purchase costs the upgrade price."""
    charge_amount, charge_currency = _base_sar(plan_code, plan), plan["currency"]
    upgrade = _is_upgrade(user_id, plan_code)
    if upgrade:
        charge_amount = LAUNCHPAD_UPGRADE_SAR
    wanted = (wanted_currency or "").upper()
    if not _test_amount and wanted != charge_currency and _is_multi_currency_enabled():
        table = LOCAL_PRICES if _launch_price_active() else STANDARD_LOCAL_PRICES
        local = (LAUNCHPAD_UPGRADE_LOCAL if upgrade else table.get(plan_code, {})).get(wanted)
        if local is not None:
            charge_amount, charge_currency = local, wanted
    return charge_amount, charge_currency

def _reserve_discount(user, plan_code: str, code: str, dry_run: bool = False, guard_key: str | None = None) -> dict:
    """Checks the code and takes one use for this buyer (dry_run: check only). Error details are codes the frontend translates."""
    code = (code or "").strip().upper()
    if not DISCOUNT_CODE_RE.match(code):
        raise HTTPException(status_code=400, detail="discount_invalid")
    # Stops scripted guessing of codes. Per signed-in user: 20 an hour. Per IP (the parent page, no login): 120, because a
    # school or office shares one address.
    if not request_guard.allow(f"discount|{guard_key or user.id}", (120, 3600) if guard_key else (20, 3600)):
        raise HTTPException(status_code=429, detail="discount_rate_limited")
    try:
        res = supabase.rpc('reserve_discount_code', {
            'p_code': code, 'p_user_id': user.id, 'p_email': user.email, 'p_plan_code': plan_code,
            'p_dry_run': dry_run, 'p_hold_minutes': DISCOUNT_HOLD_MINUTES,
        }).execute().data
    except Exception as e:
        print("reserve_discount_code failed:", repr(e))
        raise HTTPException(status_code=502, detail="discount_unavailable")   # never silently charge full price
    if not res or not res.get("ok"):
        raise HTTPException(status_code=400, detail=f"discount_{(res or {}).get('error', 'invalid')}")
    return res

def _discounted(res: dict, plan_code: str, amount, currency: str, upgrade: bool = False) -> tuple[float, float]:
    """(final price, discount) for a successful reservation. Fixed discounts are SAR off the plan's SAR price, applied as the
    same proportion in other currencies. For a Launchpad upgrade the proportion is taken against the upgrade price, so "30 SAR off"
    really takes 30 SAR off. Decimal throughout, rounded to the currency's decimals."""
    amt = Decimal(str(amount))
    if res["discount_type"] == "percent":
        fraction = Decimal(str(res["percent_off"])) / 100
    else:
        base = LAUNCHPAD_UPGRADE_SAR if upgrade else _base_sar(plan_code, PLAN_CATALOG[plan_code])
        fraction = min(Decimal(str(res["fixed_off_sar"])) / Decimal(str(base)), Decimal("0.95"))
    places = Decimal("0.001") if currency in _THREE_DECIMALS else Decimal("0.01")
    final = (amt - amt * fraction).quantize(places, ROUND_HALF_UP)
    if final <= 0:
        raise HTTPException(status_code=400, detail="discount_invalid")
    return float(final), float(amt - final)

def _release_discount(res: dict | None):
    if not res or not res.get("redemption_id"):
        return
    try:
        supabase.table('discount_redemptions').update({'status': 'released'}).eq('id', res["redemption_id"]).eq('status', 'reserved').execute()
    except Exception as e:
        print("discount release failed (the hold expires by itself):", repr(e))

def _attach_discount_order(res: dict, order_ref: str | None, original, final, discount, currency: str):
    for attempt in range(2):
        try:
            supabase.table('discount_redemptions').update({
                'order_ref': order_ref, 'currency': currency, 'original_amount': original,
                'final_amount': final, 'discount_amount': discount,
            }).eq('id', res["redemption_id"]).execute()
            return
        except Exception as e:
            print(f"discount attach failed (attempt {attempt + 1}):", repr(e))

def _settle_discount(user_id: str, order_ref: str, plan_code: str, amount: float):
    """Payment confirmed: the use becomes permanent. Matched by order_ref; if that link was never saved, falls back to this
    buyer's latest unlinked hold for the same plan and exact amount. A paid order always counts, even if its hold had lapsed."""
    try:
        now = datetime.now(timezone.utc)
        done = supabase.table('discount_redemptions').update({'status': 'redeemed', 'redeemed_at': now.isoformat()}) \
            .eq('order_ref', order_ref).execute()
        if done.data:
            return
        rows = supabase.table('discount_redemptions').select('id').eq('user_id', user_id).eq('plan_code', plan_code) \
            .eq('status', 'reserved').is_('order_ref', 'null').eq('final_amount', amount) \
            .gte('created_at', (now - timedelta(hours=24)).isoformat()).order('created_at', desc=True).limit(1).execute().data
        if rows:
            supabase.table('discount_redemptions').update({'status': 'redeemed', 'redeemed_at': now.isoformat(), 'order_ref': order_ref}) \
                .eq('id', rows[0]['id']).execute()
    except Exception as e:
        print(f"discount settle failed for order_ref={order_ref}:", repr(e))

class DiscountPreviewRequest(BaseModel):
    plan_code: str
    code: str = Field(max_length=40)
    currency: str | None = Field(default=None, max_length=3)

@app.post("/billing/discount/preview")
def preview_discount(body: DiscountPreviewRequest, user=Depends(get_current_user)):
    """What the buyer would pay with this code. Reserves nothing."""
    plan = PLAN_CATALOG.get(body.plan_code)
    if not plan or not plan.get("available", True):
        raise HTTPException(status_code=400, detail=f"Unknown plan_code: {body.plan_code}")
    amount, currency = _resolve_price(user.id, body.plan_code, plan, body.currency)
    res = _reserve_discount(user, body.plan_code, body.code, dry_run=True)
    final, discount = _discounted(res, body.plan_code, amount, currency, upgrade=_is_upgrade(user.id, body.plan_code))
    return {"original": amount, "discount": discount, "final": final, "currency": currency}


@app.post("/billing/checkout")
def create_checkout(body: CheckoutRequest, request: Request, user=Depends(get_current_user)):
    _save_checkout_context(user.id, request, body.fbp, body.fbc)
    plan = PLAN_CATALOG.get(body.plan_code)
    if not plan:
        raise HTTPException(status_code=400, detail=f"Unknown plan_code: {body.plan_code}")
    if not plan.get("available", True):
        raise HTTPException(status_code=400, detail=f"{plan['name']} isn't available yet")
    # The paid report is built from an assessment, so nobody goes to the gateway before taking one
    # (an assessment taken before signing up counts when it was made with the same email).
    owned = supabase.table('assessment_responses').select('id').eq('user_id', user.id).limit(1).execute()
    if not owned.data and user.email:
        safe_email = user.email.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')  # ILIKE wildcards
        owned = supabase.table('assessment_responses').select('id').ilike('email', safe_email).limit(1).execute()
    if not owned.data:
        raise HTTPException(status_code=400, detail="assessment_required")

    full_name = (user.user_metadata or {}).get("full_name", "") or ""
    first_name, _, last_name = full_name.strip().partition(" ")

    charge_amount, charge_currency = _resolve_price(user.id, body.plan_code, plan, body.currency)
    original_amount = charge_amount

    reservation, discount_amount = None, 0.0
    if body.discount_code and body.discount_code.strip():
        reservation = _reserve_discount(user, body.plan_code, body.discount_code)
        try:
            charge_amount, discount_amount = _discounted(reservation, body.plan_code, charge_amount, charge_currency, upgrade=_is_upgrade(user.id, body.plan_code))
        except Exception:
            _release_discount(reservation)
            raise

    payload = {
        "external_user_id": user.id,
        "first_name": first_name or "Customer",
        "last_name": last_name or "Account",
        "email": user.email,
        "plan_code": body.plan_code,
        "plan_name": plan["name"],
        "amount": charge_amount,
        "currency": charge_currency,
        # Back to the page language the buyer was using (the frontend sends /<locale>/account/billing on to the dashboard)
        "return_url": BILLING_RETURN_URL.replace("/account/billing", f"/{body.locale if body.locale in ('en', 'ar') else 'en'}/account/billing"),
    }
    if body.return_to == 'assessment':
        payload["return_url"] = BILLING_RETURN_URL.replace("/account/billing", f"/{body.locale if body.locale in ('en', 'ar') else 'en'}/assessment?paid=1")

    try:
        resp = httpx.post(
            f"{SHOP_BASE_URL}/api/hub/orders",
            json=payload,
            headers={"Authorization": f"Bearer {HUB_API_KEY}"},
            timeout=15.0,
        )
        resp.raise_for_status()
    except httpx.HTTPStatusError as e:
        _release_discount(reservation)
        print("Shop rejected the order:", e.response.status_code, e.response.text[:500])   # details stay in the logs, not the response
        raise HTTPException(status_code=502, detail="The payment page could not be created. Please try again.")
    except httpx.RequestError as e:
        _release_discount(reservation)
        print("Could not reach Shop:", e)
        raise HTTPException(status_code=502, detail="The payment page could not be created. Please try again.")

    data = resp.json()
    checkout_url = data.get("checkout_url")
    if not checkout_url:
        _release_discount(reservation)
        raise HTTPException(status_code=502, detail="Shop response did not include a checkout_url")
    if reservation:
        _attach_discount_order(reservation, data.get("order_ref"), original_amount, charge_amount, discount_amount, charge_currency)

    return {"checkout_url": checkout_url}


# ── Parent payment links (under-18 buyers) ─────────────────────────────────────
PARENT_LINK_DAYS = 7
PARENT_LINK_BASE = "https://myetijahi.com"

def _child_profile(user_id: str) -> dict | None:
    rows = supabase.table('assessment_responses').select('full_name, email, age') \
        .eq('user_id', user_id).order('created_at', desc=True).limit(1).execute().data
    return rows[0] if rows else None

def _is_under_18(profile: dict | None) -> bool:
    age = (profile or {}).get('age')
    return isinstance(age, int) and age < 18

def _load_parent_link(token: str) -> dict:
    rows = supabase.table('parent_payment_links').select('*').eq('token', token).limit(1).execute().data
    if not rows:
        raise HTTPException(status_code=404, detail="link_invalid")
    row = rows[0]
    if row.get('paid_at'):
        raise HTTPException(status_code=410, detail="link_used")
    # Postgres trims trailing zeros off the fraction (".12345"), which Python 3.10's fromisoformat rejects: pad it to 6 digits
    stamp = re.sub(r'\.(\d+)', lambda m: '.' + (m.group(1) + '000000')[:6], row['expires_at'].replace('Z', '+00:00'))
    if datetime.fromisoformat(stamp) < datetime.now(timezone.utc):
        raise HTTPException(status_code=410, detail="link_expired")
    if row['plan_code'] == 'pathfinder' and _owns_pathfinder(row['user_id']):   # already unlocked: never charge a second time
        raise HTTPException(status_code=410, detail="link_used")
    return row

class ParentLinkRequest(BaseModel):
    plan_code: str
    locale: str | None = Field(default=None, max_length=5)
    currency: str | None = Field(default=None, max_length=3)

@app.get("/billing/parent-link/eligible")
def parent_link_eligible(user=Depends(get_current_user)):
    return {"eligible": _is_under_18(_child_profile(user.id))}

@app.post("/billing/parent-link")
def create_parent_link(body: ParentLinkRequest, user=Depends(get_current_user)):
    plan = PLAN_CATALOG.get(body.plan_code)
    if not plan or not plan.get("available", True):
        raise HTTPException(status_code=400, detail=f"Unknown plan_code: {body.plan_code}")
    if not _is_under_18(_child_profile(user.id)):
        raise HTTPException(status_code=403, detail="parent_link_under_18_only")
    if not request_guard.allow(f"parentlink|{user.id}", (10, 3600)):
        raise HTTPException(status_code=429, detail="rate_limited")
    locale = body.locale if body.locale in ('en', 'ar') else 'en'
    token = secrets.token_urlsafe(24)
    supabase.table('parent_payment_links').insert({
        'token': token, 'user_id': user.id, 'plan_code': body.plan_code, 'locale': locale,
        'currency': (body.currency or '').upper() or None,
        'expires_at': (datetime.now(timezone.utc) + timedelta(days=PARENT_LINK_DAYS)).isoformat(),
    }).execute()
    return {"url": f"{PARENT_LINK_BASE}/{locale}/pay-for/{token}", "expires_in_days": PARENT_LINK_DAYS}

@app.get("/billing/parent-link/{token}")
def get_parent_link(token: str):
    """Public. Shows the parent what they are paying for: the child's first name only, never answers or results."""
    row = _load_parent_link(token)
    plan = PLAN_CATALOG[row['plan_code']]
    amount, currency = _resolve_price(row['user_id'], row['plan_code'], plan, row.get('currency'))
    child = _child_profile(row['user_id']) or {}
    return {"plan_name": plan["name"], "amount": amount, "currency": currency,
            "child_first_name": (child.get('full_name') or '').strip().split(' ')[0],
            "locale": row.get('locale') or 'en'}

@app.post("/billing/parent-link/{token}/checkout")
def parent_link_checkout(token: str):
    row = _load_parent_link(token)
    if not request_guard.allow(f"parentpay|{token}", (10, 3600)):
        raise HTTPException(status_code=429, detail="rate_limited")
    plan = PLAN_CATALOG[row['plan_code']]
    amount, currency = _resolve_price(row['user_id'], row['plan_code'], plan, row.get('currency'))
    child = _child_profile(row['user_id']) or {}
    first, _, last = (child.get('full_name') or '').strip().partition(" ")
    locale = row.get('locale') or 'en'
    payload = {
        "external_user_id": row['user_id'], "first_name": first or "Customer", "last_name": last or "Account",
        "email": child.get('email'), "plan_code": row['plan_code'], "plan_name": plan["name"],
        "amount": amount, "currency": currency,
        "return_url": f"{PARENT_LINK_BASE}/{locale}/pay-for/{token}",
    }
    try:
        resp = httpx.post(f"{SHOP_BASE_URL}/api/hub/orders", json=payload,
                          headers={"Authorization": f"Bearer {HUB_API_KEY}"}, timeout=15.0)
        resp.raise_for_status()
    except (httpx.HTTPStatusError, httpx.RequestError) as e:
        print("Parent link: shop order failed:", repr(e))
        raise HTTPException(status_code=502, detail="The payment page could not be created. Please try again.")
    checkout_url = resp.json().get("checkout_url")
    if not checkout_url:
        raise HTTPException(status_code=502, detail="Shop response did not include a checkout_url")
    return {"checkout_url": checkout_url}

def _close_parent_links(user_id: str, plan_code: str):
    try:
        supabase.table('parent_payment_links').update({'paid_at': datetime.now(timezone.utc).isoformat()}) \
            .eq('user_id', user_id).eq('plan_code', plan_code).is_('paid_at', 'null').execute()
    except Exception as e:
        print("parent link close failed:", repr(e))


# ── Parent pays first (the parent buys on the parents page; the child redeems the link) ─────────────────────────────
# Decisions taken as defaults until the team confirms them (see the tracker doc): the parent reads the report through a
# private read-only link emailed after the child redeems; the parent ticks the terms at purchase and the child ticks that
# the parent will see the report; the price is whatever PLAN_CATALOG / the launch price says at the time.
GIFT_VALID_DAYS = 90
_NO_OWNER = "00000000-0000-0000-0000-000000000000"   # a user id that owns nothing, so the gift is priced as a first purchase

class ParentPurchaseRequest(BaseModel):
    parent_email: EmailStr
    child_first_name: str | None = Field(default=None, max_length=60)
    plan_code: str = "pathfinder"
    locale: str | None = Field(default=None, max_length=5)
    currency: str | None = Field(default=None, max_length=3)
    consent: bool = False
    discount_code: str | None = Field(default=None, max_length=40)
    fbp: str | None = Field(default=None, max_length=200)
    fbc: str | None = Field(default=None, max_length=300)

class GiftRedeemRequest(BaseModel):
    consent: bool = False

def _site_base() -> str:
    return (os.getenv('FRONTEND_URL') or PARENT_LINK_BASE).rstrip('/')

def _parent_holder_user(email: str) -> str:
    """The auth user a parent's shop order is booked under: a new confirmed account for this email, or the existing one.
    The shop and the transactions table need a real user id; the plan itself is never activated on it."""
    try:
        res = supabase.auth.admin.create_user({"email": email, "email_confirm": True, "user_metadata": {"parent_holder": True}})
        return res.user.id
    except Exception as e:
        print("parent holder: create failed, looking the email up:", repr(e)[:200])
    for page in range(1, 21):
        users = supabase.auth.admin.list_users(page=page, per_page=1000)
        users = users if isinstance(users, list) else getattr(users, 'users', []) or []
        for u in users:
            if (getattr(u, 'email', '') or '').lower() == email.lower():
                return u.id
        if len(users) < 1000:
            break
    raise HTTPException(status_code=502, detail="The payment page could not be created. Please try again.")

def _gift_row(token: str, column: str = 'token') -> dict:
    rows = supabase.table('parent_purchases').select('*').eq(column, token).limit(1).execute().data
    if not rows:
        raise HTTPException(status_code=404, detail="link_invalid")
    return rows[0]

def _gift_expired(row: dict) -> bool:
    stamp = re.sub(r'\.(\d+)', lambda m: '.' + (m.group(1) + '000000')[:6], row['created_at'].replace('Z', '+00:00'))
    return datetime.fromisoformat(stamp) + timedelta(days=GIFT_VALID_DAYS) < datetime.now(timezone.utc)

def _gift_status(row: dict) -> str:
    if row.get('redeemed_at'):
        return 'redeemed'
    return 'paid' if row.get('paid_at') else 'pending'

@app.post("/parent/purchase")
def create_parent_purchase(body: ParentPurchaseRequest, request: Request):
    """Public. A parent pays for their child's report before the child has an account. Returns the shop's checkout URL."""
    plan = PLAN_CATALOG.get(body.plan_code)
    if not plan or not plan.get("available", True):
        raise HTTPException(status_code=400, detail=f"Unknown plan_code: {body.plan_code}")
    if not body.consent:
        raise HTTPException(status_code=400, detail="consent_required")
    email = str(body.parent_email).strip().lower()
    if not request_guard.allow(f"parentbuy-ip|{_client_ip(request)}", (10, 3600)) or not request_guard.allow(f"parentbuy|{email}", (5, 3600)):
        raise HTTPException(status_code=429, detail="rate_limited")
    locale = body.locale if body.locale in ('en', 'ar') else 'en'
    amount, currency = _resolve_price(_NO_OWNER, body.plan_code, plan, body.currency)
    if _parent_test_price and email == _test_email:
        amount, currency = _parent_test_price   # payment testing for one email only (PATHFINDER_TEST_EMAIL)
    holder_id = _parent_holder_user(email)
    _save_checkout_context(holder_id, request, body.fbp, body.fbc)
    # A discount code: the parent's holder account stands in for the buyer, so "one use per person" works per parent email.
    original_amount, reservation, discount_amount = amount, None, 0.0
    if body.discount_code and body.discount_code.strip() and not (_parent_test_price and email == _test_email):
        from types import SimpleNamespace
        reservation = _reserve_discount(SimpleNamespace(id=holder_id, email=email), body.plan_code, body.discount_code, guard_key=f"ip|{_client_ip(request)}")
        try:
            amount, discount_amount = _discounted(reservation, body.plan_code, amount, currency)
        except Exception:
            _release_discount(reservation)
            raise
    child_name = (body.child_first_name or '').strip().split(' ')[0] or None
    token, parent_token = secrets.token_urlsafe(24), secrets.token_urlsafe(24)
    payload = {
        "external_user_id": holder_id, "first_name": "Parent", "last_name": child_name or "Account", "email": email,
        "plan_code": body.plan_code, "plan_name": plan["name"], "amount": amount, "currency": currency,
        "return_url": f"{_site_base()}/{locale}/parent/{parent_token}",
    }
    try:
        resp = httpx.post(f"{SHOP_BASE_URL}/api/hub/orders", json=payload,
                          headers={"Authorization": f"Bearer {HUB_API_KEY}"}, timeout=15.0)
        resp.raise_for_status()
    except (httpx.HTTPStatusError, httpx.RequestError) as e:
        _release_discount(reservation)
        print("Parent purchase: shop order failed:", repr(e))
        raise HTTPException(status_code=502, detail="The payment page could not be created. Please try again.")
    data = resp.json()
    checkout_url, order_ref = data.get("checkout_url"), data.get("order_ref")
    if not checkout_url or not order_ref:
        _release_discount(reservation)
        raise HTTPException(status_code=502, detail="Shop response did not include a checkout_url")
    supabase.table('parent_purchases').insert({
        'token': token, 'parent_token': parent_token, 'parent_email': email, 'child_first_name': child_name,
        'plan_code': body.plan_code, 'currency': currency, 'locale': locale, 'holder_user_id': holder_id,
        'order_ref': order_ref, 'parent_consent_at': datetime.now(timezone.utc).isoformat(),
    }).execute()
    if reservation:
        _attach_discount_order(reservation, order_ref, original_amount, amount, discount_amount, currency)
    return {"checkout_url": checkout_url}

class ParentDiscountPreviewRequest(BaseModel):
    plan_code: str = "pathfinder"
    code: str = Field(max_length=40)
    currency: str | None = Field(default=None, max_length=3)

@app.post("/parent/discount/preview")
def parent_discount_preview(body: ParentDiscountPreviewRequest, request: Request):
    """Public. What a parent would pay with this code. Reserves nothing (the one-use-per-parent check happens at purchase)."""
    from types import SimpleNamespace
    plan = PLAN_CATALOG.get(body.plan_code)
    if not plan or not plan.get("available", True):
        raise HTTPException(status_code=400, detail=f"Unknown plan_code: {body.plan_code}")
    amount, currency = _resolve_price(_NO_OWNER, body.plan_code, plan, body.currency)
    res = _reserve_discount(SimpleNamespace(id=_NO_OWNER, email=None), body.plan_code, body.code, dry_run=True, guard_key=f"ip|{_client_ip(request)}")
    final, discount = _discounted(res, body.plan_code, amount, currency)
    return {"original": amount, "discount": discount, "final": final, "currency": currency}

def _parent_paid_email(row: dict) -> tuple[str, str]:
    import html as _h
    from smtp_service import branded_email
    base, loc = _site_base(), row.get('locale') or 'en'
    gift, status_url = f"{base}/{loc}/start/{row['token']}", f"{base}/{loc}/parent/{row['parent_token']}"
    who = _h.escape(row.get('child_first_name') or '')
    if loc == 'ar':
        return "وصلنا دفعك، هذا رابط ابنك أو ابنتك", branded_email(
            'ar', band="تم الدفع", heading="وصلنا دفعك، شكراً لك",
            paragraphs=[f'أرسل هذا الرابط إلى {who or "ابنك أو ابنتك"} ليبدأ التقييم ويُفتح له التقرير الكامل:',
                        f'<a href="{_h.escape(gift)}">{_h.escape(gift)}</a>',
                        'بعد أن ينهي التقييم نرسل لك رابطاً لقراءة التقرير. يمكنك أيضاً متابعة الحالة من صفحتك الخاصة.', 'فريق إتجاهي'],
            cta_label="صفحتي", cta_url=status_url)
    return "Payment received: here is the link for your child", branded_email(
        'en', band="Payment received", heading="Payment received, thank you",
        paragraphs=[f'Send this link to {who or "your child"} so they can take the assessment and have the full report unlocked:',
                    f'<a href="{_h.escape(gift)}">{_h.escape(gift)}</a>',
                    'When they finish, we email you a link to read the report. You can also follow the progress on your own page.', 'The Etijahi team'],
        cta_label="Open my page", cta_url=status_url)

def _fulfil_parent_purchase(order_ref: str, background_tasks: BackgroundTasks) -> bool:
    """Called by the payment webhook when an order is first confirmed paid. True when the order belonged to a parent
    purchase (so the caller must not activate a plan on the parent's account)."""
    try:
        rows = supabase.table('parent_purchases').select('*').eq('order_ref', order_ref).limit(1).execute().data
    except Exception as e:
        # Never let this lookup break ordinary payments (e.g. the table is not created yet): treat it as "not a parent order".
        print(f"parent purchase lookup failed for order_ref={order_ref}:", repr(e)[:200])
        return False
    if not rows:
        return False
    row = rows[0]
    if row.get('paid_at'):
        return True   # a webhook retry: already booked and emailed, and still must not unlock the parent's own account
    supabase.table('parent_purchases').update({'paid_at': datetime.now(timezone.utc).isoformat()}).eq('token', row['token']).execute()
    try:
        subject, html = _parent_paid_email(row)
        background_tasks.add_task(send_email, row['parent_email'], subject, html, None, None, None, supabase, True)
    except Exception as e:
        print("parent purchase: paid email failed:", repr(e))
    return True

@app.get("/parent/status/{parent_token}")
def parent_status(parent_token: str):
    """Public (the token is the secret). What the parent sees: waiting for the child, or the report link."""
    row = _gift_row(parent_token, 'parent_token')
    base, loc = _site_base(), row.get('locale') or 'en'
    out = {"status": _gift_status(row), "child_first_name": row.get('child_first_name'), "locale": loc,
           "plan_name": PLAN_CATALOG.get(row['plan_code'], {}).get('name')}
    if out["status"] in ('paid', 'redeemed'):
        out["gift_url"] = f"{base}/{loc}/start/{row['token']}"
        out["order_ref"] = row.get('order_ref')
        try:   # what was charged, for the purchase event on the parent's page
            t = supabase.table('transactions').select('amount, currency').eq('order_ref', row.get('order_ref')).limit(1).execute().data
            if t:
                out["amount"], out["currency"] = t[0].get('amount'), t[0].get('currency')
        except Exception as e:
            print("parent status: transaction lookup failed:", repr(e)[:120])
    if out["status"] == 'redeemed' and row.get('redeemed_by'):
        rid = _latest_response_id(row['redeemed_by'])
        if rid:
            out["report_url"] = f"{base}/{loc}/results/{rid}"
    return out

def _latest_response_id(user_id: str) -> str | None:
    rows = supabase.table('assessment_responses').select('id').eq('user_id', user_id).order('created_at', desc=True).limit(1).execute().data
    return rows[0]['id'] if rows else None

@app.get("/parent/gift/{token}")
def gift_info(token: str):
    """Public. What the child sees when they open the link their parent sent: whether it is paid, and what it unlocks."""
    row = _gift_row(token)
    if _gift_expired(row) and not row.get('redeemed_at'):
        raise HTTPException(status_code=410, detail="link_expired")
    return {"status": _gift_status(row), "plan_name": PLAN_CATALOG.get(row['plan_code'], {}).get('name'),
            "child_first_name": row.get('child_first_name'), "locale": row.get('locale') or 'en'}

@app.post("/parent/gift/{token}/redeem")
def redeem_gift(token: str, body: GiftRedeemRequest, background_tasks: BackgroundTasks, user=Depends(get_current_user)):
    """Signed-in child: unlocks the plan their parent paid for on THIS account, and emails the parent their report link."""
    row = _gift_row(token)
    if row.get('redeemed_at'):
        if row.get('redeemed_by') == user.id:
            return {"redeemed": True, "already": True}
        raise HTTPException(status_code=410, detail="link_used")
    if not row.get('paid_at'):
        raise HTTPException(status_code=402, detail="not_paid_yet")
    if _gift_expired(row):
        raise HTTPException(status_code=410, detail="link_expired")
    if not body.consent:
        raise HTTPException(status_code=400, detail="consent_required")
    rid = _latest_response_id(user.id)
    if not rid:
        raise HTTPException(status_code=400, detail="assessment_required")
    now = datetime.now(timezone.utc).isoformat()
    # The conditional update is the lock: only one request can move redeemed_at from null, so a double tap or a shared link can't unlock two accounts.
    won = supabase.table('parent_purchases').update({'redeemed_by': user.id, 'redeemed_at': now, 'child_consent_at': now}) \
        .eq('token', token).is_('redeemed_at', 'null').execute().data
    if not won:
        raise HTTPException(status_code=410, detail="link_used")
    plan_code = row['plan_code']
    try:
        _activate_plan(user.id, plan_code)
    except Exception as e:
        # Give the link back so the child can tap again, instead of leaving it used with nothing unlocked.
        print("gift redeem: activation failed, releasing the link:", repr(e)[:200])
        supabase.table('parent_purchases').update({'redeemed_by': None, 'redeemed_at': None, 'child_consent_at': None}).eq('token', token).execute()
        raise HTTPException(status_code=500, detail="Could not unlock the report. Please try again.")
    background_tasks.add_task(_prewarm_full_report, user.id)
    if str(plan_code).startswith('launchpad'):
        plan = PLAN_CATALOG.get(plan_code, {})
        background_tasks.add_task(_notify_coaching_purchase, user.id, plan.get('amount'), row.get('currency') or plan.get('currency'))
        background_tasks.add_task(_create_academy_coaching_purchase, user.id, row.get('order_ref'))
    try:
        import html as _h
        from smtp_service import branded_email
        base, loc = _site_base(), row.get('locale') or 'en'
        report_url, who = f"{base}/{loc}/results/{rid}", _h.escape(row.get('child_first_name') or '')
        if loc == 'ar':
            subject, html = "تقرير ابنك أو ابنتك جاهز للقراءة", branded_email(
                'ar', band="التقرير جاهز", heading="التقرير الكامل جاهز للقراءة",
                paragraphs=[f'{who or "ابنك أو ابنتك"} أنهى التقييم وفُتح له التقرير الكامل. يمكنك قراءته الآن من هذا الرابط الخاص بك، وهو للقراءة فقط.', 'فريق إتجاهي'],
                cta_label="اقرأ التقرير", cta_url=report_url)
        else:
            subject, html = "Your child's report is ready to read", branded_email(
                'en', band="Report ready", heading="The full report is ready to read",
                paragraphs=[f'{who or "Your child"} finished the assessment and the full report is unlocked. You can read it now with this private, read-only link.', 'The Etijahi team'],
                cta_label="Read the report", cta_url=report_url)
        background_tasks.add_task(send_email, row['parent_email'], subject, html, None, None, None, supabase, True)
    except Exception as e:
        print("gift redeem: parent email failed:", repr(e))
    return {"redeemed": True}


# ── Friend comparison (Noora's pay-gate point 15) ──────────────────────────────
# A student at the pay gate invites a friend; the friend takes the free part; both see a "study match" teaser. Only the match
# percentage is shown to the other person, never answers or scores. The percentage stays hidden until FRIEND_MATCH_ENABLED=1,
# because the formula below is a first proposal that still needs Noora's approval.
FRIEND_VALID_DAYS = 30
FRIEND_MATCH_ENABLED = os.getenv("FRIEND_MATCH_ENABLED") == "1"

class FriendInviteRequest(BaseModel):
    consent: bool = False
    locale: str | None = Field(default=None, max_length=5)

class FriendJoinRequest(BaseModel):
    consent: bool = False

# How the study match is worked out (proposal for Noora's approval; the percentage stays hidden until FRIEND_MATCH_ENABLED=1).
# Two things from the free part of the assessment, both compared after taking away what is true of almost everyone:
#   1. Interests (70%): the six interest scores (realistic, investigative, artistic, social, enterprising, conventional).
#   2. Work style (30%): the five personality scores (openness, conscientiousness, extraversion, agreeableness, stability).
# Almost everyone scores high on a few of these (investigative averages 87, conscientiousness 82), so comparing raw scores would
# make nearly every pair look 85%+. Each score is first measured against the average student (score_norms.POPULATION_MEANS),
# so what is compared is what makes each person different. The two "shapes" are compared with cosine similarity
# (1 = the same shape, 0 = unrelated, -1 = opposite) and mapped to 0-100 as (similarity + 1) / 2.
# Reading it: 50 is what two unrelated students get, 75+ means clearly similar shapes, below 25 means opposite ones.
FRIEND_MATCH_WEIGHTS = {"riasec": 0.7, "big_five": 0.3}
_FRIEND_MIN_DIMS = {"riasec": 4, "big_five": 3}

def _shape_similarity(a: dict, b: dict, framework: str) -> float | None:
    """0-1 similarity of two people's shapes in one framework, or None when there is too little to compare."""
    from score_norms import POPULATION_MEANS
    common = [d for d in a if d in b]
    if len(common) < _FRIEND_MIN_DIMS[framework]:
        return None
    va = [a[d] - POPULATION_MEANS.get((framework, d), 50.0) for d in common]
    vb = [b[d] - POPULATION_MEANS.get((framework, d), 50.0) for d in common]
    na, nb = sum(x * x for x in va) ** 0.5, sum(x * x for x in vb) ** 0.5
    if na < 1e-9 or nb < 1e-9:
        return 0.5   # someone exactly at the average has no shape to compare: neutral
    cos = sum(x * y for x, y in zip(va, vb)) / (na * nb)
    return (max(-1.0, min(1.0, cos)) + 1) / 2

def friend_match_pct(scores_a: list[dict], scores_b: list[dict]) -> int | None:
    """0-100 study match between two people's free-part scores (see the explanation above). None when interests cannot be compared.
    The personality part is left out, and its weight given to interests, when either side has too few personality scores."""
    def vec(scores, fw):
        return {s['dimension']: float(s['normalized_score']) for s in scores if s.get('framework') == fw}
    interests = _shape_similarity(vec(scores_a, 'riasec'), vec(scores_b, 'riasec'), 'riasec')
    if interests is None:
        return None
    style = _shape_similarity(vec(scores_a, 'big_five'), vec(scores_b, 'big_five'), 'big_five')
    w = FRIEND_MATCH_WEIGHTS
    total = interests if style is None else (w['riasec'] * interests + w['big_five'] * style) / (w['riasec'] + w['big_five'])
    return max(0, min(100, round(total * 100)))

def _friend_row(token: str) -> dict:
    rows = supabase.table('friend_invites').select('*').eq('token', token).limit(1).execute().data
    if not rows:
        raise HTTPException(status_code=404, detail="link_invalid")
    return rows[0]

def _friend_expired(row: dict) -> bool:
    stamp = re.sub(r'\.(\d+)', lambda m: '.' + (m.group(1) + '000000')[:6], row['created_at'].replace('Z', '+00:00'))
    return datetime.fromisoformat(stamp) + timedelta(days=FRIEND_VALID_DAYS) < datetime.now(timezone.utc)

def _latest_answers(user_id: str) -> tuple[dict, str | None]:
    rows = supabase.table('assessment_responses').select('answers, full_name').eq('user_id', user_id).order('created_at', desc=True).limit(1).execute().data
    if not rows:
        return {}, None
    name = (rows[0].get('full_name') or '').strip().split(' ')[0] or None
    return rows[0].get('answers') or {}, name

@app.post("/friend/invite")
def create_friend_invite(body: FriendInviteRequest, user=Depends(get_current_user)):
    """Signed-in student at the pay gate: makes a link to send to a friend. The student agrees that the friend will see a match percentage with them."""
    if not body.consent:
        raise HTTPException(status_code=400, detail="consent_required")
    if not request_guard.allow(f"friend-invite|{user.id}", (10, 86400)):
        raise HTTPException(status_code=429, detail="rate_limited")
    _, name = _latest_answers(user.id)
    locale = body.locale if body.locale in ('en', 'ar') else 'en'
    token = secrets.token_urlsafe(18)
    supabase.table('friend_invites').insert({
        'token': token, 'inviter_user_id': user.id, 'inviter_name': name, 'locale': locale,
        'inviter_consent_at': datetime.now(timezone.utc).isoformat(),
    }).execute()
    return {"token": token, "url": f"{_site_base()}/{locale}/friend/{token}"}

@app.get("/friend/invite/{token}")
def friend_invite_info(token: str):
    """Public. What the friend sees on opening the link: who invited them, and whether the link can still be used."""
    row = _friend_row(token)
    if _friend_expired(row):
        raise HTTPException(status_code=410, detail="link_expired")
    return {"inviter_first_name": row.get('inviter_name'), "status": "used" if row.get('friend_user_id') else "open",
            "locale": row.get('locale') or 'en'}

@app.post("/friend/invite/{token}/join")
def friend_invite_join(token: str, body: FriendJoinRequest, user=Depends(get_current_user)):
    """The friend, signed in, agrees to be compared. One friend per invite."""
    row = _friend_row(token)
    if row.get('friend_user_id') == user.id:
        return {"joined": True, "already": True}
    if row['inviter_user_id'] == user.id:
        raise HTTPException(status_code=400, detail="own_invite")
    if row.get('friend_user_id'):
        raise HTTPException(status_code=410, detail="link_used")
    if _friend_expired(row):
        raise HTTPException(status_code=410, detail="link_expired")
    if not body.consent:
        raise HTTPException(status_code=400, detail="consent_required")
    won = supabase.table('friend_invites').update({'friend_user_id': user.id, 'friend_consent_at': datetime.now(timezone.utc).isoformat()}) \
        .eq('token', token).is_('friend_user_id', 'null').execute().data
    if not won:
        raise HTTPException(status_code=410, detail="link_used")
    return {"joined": True}

# ── Friend comparison, phase 2: the fuller comparison after payment ─────────────
# Opens only when BOTH people have finished the full assessment on a paid plan AND both have agreed a second time.
# Fixed rules, no AI. What the other person ever sees of you: your first name, the careers you share, who should lead, and
# which strengths one of you has more of. Never scores, values, personality results or answers.
FRIEND_FULL_ENABLED = os.getenv("FRIEND_FULL_ENABLED") == "1"
_FRIEND_STRENGTHS = ('communication', 'execution', 'leadership', 'learning', 'relationships', 'strategic')
_FRIEND_LEAD_DIMS = ('leadership', 'strategic', 'communication')
FRIEND_LEAD_GAP = 8          # points of difference before one person is named the lead
FRIEND_COMPLEMENT_GAP = 15   # points of difference before a strength counts as one person's

def friend_compare(a: dict, b: dict) -> dict:
    """a and b: {'strengths': {dimension: 0-100}, 'riasec_top': [types], 'careers': [titles]}. Returns the comparison with
    'a' meaning the first person. Pure function."""
    shared_careers = [t for t in a.get('careers', []) if t in set(b.get('careers', []))][:5]
    shared_types = [t for t in a.get('riasec_top', []) if t in set(b.get('riasec_top', []))]
    points = len(shared_careers) * 2 + len(shared_types)
    same_major = 'same' if points >= 4 else 'partly' if points >= 2 else 'different'
    sa, sb = a.get('strengths', {}), b.get('strengths', {})
    common = [d for d in _FRIEND_STRENGTHS if d in sa and d in sb]
    lead, complement = None, None
    if len(common) >= 4:
        lead_dims = [d for d in _FRIEND_LEAD_DIMS if d in common]
        if lead_dims:
            gap = sum(sa[d] for d in lead_dims) / len(lead_dims) - sum(sb[d] for d in lead_dims) / len(lead_dims)
            lead = 'a' if gap >= FRIEND_LEAD_GAP else 'b' if gap <= -FRIEND_LEAD_GAP else 'shared'
        diffs = sorted(((d, sa[d] - sb[d]) for d in common if abs(sa[d] - sb[d]) >= FRIEND_COMPLEMENT_GAP), key=lambda x: -abs(x[1]))[:3]
        complement = [{'dimension': d, 'stronger': 'a' if g > 0 else 'b'} for d, g in diffs]
    return {'same_major': same_major, 'shared_careers': shared_careers, 'shared_types': shared_types, 'lead': lead, 'complement': complement}

def _friend_person(user_id: str) -> dict | None:
    """The comparison inputs for someone's latest finished assessment, or None when they have none. Careers come only from the
    cache already made for their report (never a new AI call here); without it the interest types alone are compared."""
    rid = _latest_completed_id(user_id)
    if not rid:
        return None
    rows = supabase.table('assessment_results').select('*').eq('response_id', rid).execute().data or []
    if not rows:
        return None
    summary = build_framework_output(rows)
    careers: list[str] = []
    try:
        prof = supabase.table('assessment_responses').select('career_semantic_scores_cache, education_field, career_direction, sectors_of_interest, experience_level, current_stage, answers') \
            .eq('id', rid).limit(1).execute().data
        cache = (prof[0].get('career_semantic_scores_cache') if prof else None)
        if cache:
            pool = supabase.table('careers').select('*').eq('is_approved', True).execute().data or []
            careers = [c['title'] for c in score_careers(summary, prof[0], pool, cache)[:10]]
    except Exception as e:
        print("friend compare: careers unavailable, comparing interest types only:", repr(e)[:150])
    return {'strengths': {r['dimension']: float(r['normalized_score']) for r in rows if r.get('framework') == 'strengths'},
            'riasec_top': summary.get('riasec', {}).get('top_types', []), 'careers': careers}

def _friend_member(row: dict, user_id: str) -> str | None:
    if row.get('inviter_user_id') == user_id: return 'inviter'
    if row.get('friend_user_id') == user_id: return 'friend'
    return None

@app.post("/friend/invite/{token}/full-consent")
def friend_full_consent(token: str, body: FriendJoinRequest, user=Depends(get_current_user)):
    """The second agreement, from each person: the fuller comparison may show their first name, shared careers, who should lead and strengths."""
    row = _friend_row(token)
    role = _friend_member(row, user.id)
    if not role or not row.get('friend_user_id'):
        raise HTTPException(status_code=403, detail="not_a_member")
    if not body.consent:
        raise HTTPException(status_code=400, detail="consent_required")
    supabase.table('friend_invites').update({f'{role}_full_consent_at': datetime.now(timezone.utc).isoformat()}).eq('token', token).execute()
    return {"agreed": True}

@app.get("/friend/invite/{token}/compare")
def friend_full_compare(token: str, user=Depends(get_current_user)):
    row = _friend_row(token)
    role = _friend_member(row, user.id)
    if not role:
        raise HTTPException(status_code=403, detail="not_a_member")
    if not FRIEND_FULL_ENABLED:
        return {"status": "off"}
    other_id = row.get('friend_user_id') if role == 'inviter' else row['inviter_user_id']
    if not other_id:
        return {"status": "waiting_friend"}
    other_role = 'friend' if role == 'inviter' else 'inviter'
    mine = _friend_person(user.id) if get_effective_tier(user.id) != "free" else None
    if not mine:
        return {"status": "need_my_report"}
    if not row.get(f'{role}_full_consent_at'):
        return {"status": "need_my_consent"}
    if not row.get(f'{other_role}_full_consent_at'):
        return {"status": "waiting_friend_consent"}
    theirs = _friend_person(other_id) if get_effective_tier(other_id) != "free" else None
    if not theirs:
        return {"status": "waiting_friend_report"}
    _, their_name = _latest_answers(other_id)
    return {"status": "ready", "friend_first_name": row.get('inviter_name') if role == 'friend' else their_name,
            "comparison": friend_compare(mine, theirs)}

@app.get("/friend/mine")
def friend_mine(user=Depends(get_current_user)):
    """Signed-in student: the invites they sent or accepted, with the other person's first name and, once switched on, the match."""
    sent = supabase.table('friend_invites').select('*').eq('inviter_user_id', user.id).execute().data or []
    got = supabase.table('friend_invites').select('*').eq('friend_user_id', user.id).execute().data or []
    out = []
    for row, role in [(r, 'inviter') for r in sent] + [(r, 'friend') for r in got]:
        other_id = row.get('friend_user_id') if role == 'inviter' else row['inviter_user_id']
        item = {"token": row['token'], "role": role, "status": "joined" if other_id else "waiting", "other_first_name": None, "match_pct": None}
        if other_id:
            mine, _ = _latest_answers(user.id)
            theirs, their_name = _latest_answers(other_id)
            item["other_first_name"] = row.get('inviter_name') if role == 'friend' else their_name
            if FRIEND_MATCH_ENABLED and mine and theirs:
                item["match_pct"] = friend_match_pct(compute_scores(mine), compute_scores(theirs))
        out.append(item)
    return {"invites": out, "match_enabled": FRIEND_MATCH_ENABLED}


@app.get("/billing/transaction")
def get_my_transaction(user=Depends(get_current_user)):
    data = supabase.table('transactions') \
        .select('*') \
        .eq('user_id', user.id) \
        .order('created_at', desc=True) \
        .execute()
    return data.data or []


@app.post("/billing/org-access")
def check_org_access(background_tasks: BackgroundTasks, user=Depends(get_current_user)):
    """Called by the dashboard after sign-in / email verification: applies a free-seat offer for the user's email domain
    if one exists (covers people who took the assessment before signing up). Safe to call repeatedly."""
    r = _apply_org_grant(user, background_tasks)
    return {"status": r["status"], "org_granted": r["org_granted"], "org_name": r["org_name"]}

@app.get("/billing/plan")
def get_my_plan(user=Depends(get_current_user)):
    row = supabase.table('user_plans').select('*').eq('user_id', user.id).execute()
    plan = row.data[0] if row.data else {}
    tier = get_effective_tier(user.id)
    return {
        "tier": tier,
        "pathfinder_unlocked": bool(plan.get('pathfinder_unlocked')),
        "pathfinder_unlocked_at": plan.get('pathfinder_unlocked_at'),
        "subscription_plan_code": plan.get('subscription_plan_code'),
        "subscription_status": "active" if tier == "launchpad" else ("expired" if plan.get('subscription_current_period_end') else None),
        "subscription_current_period_end": plan.get('subscription_current_period_end'),
        # False when the plan's one full report is used: the dashboard then hides its "retake" link.
        "can_retake": _assessment_slots_left(user) != 0,
        # Replaced by our own scheduling (the /coaching/* endpoints below); no longer a Calendly link.
        # "booking_url": _coaching_booking_url(user) if tier == "launchpad" else None,
    }

def _academy_coaching(method: str, path: str, user, *, params: dict | None = None, json_body: dict | None = None):
    """Calls the academy's coaching API on behalf of a Launchpad user (identified by email). Raises HTTPException."""
    if get_effective_tier(user.id) != "launchpad":
        raise HTTPException(status_code=403, detail="launchpad_required")
    if not HUB_API_KEY:
        raise HTTPException(status_code=500, detail="HUB_API_KEY is not configured")
    try:
        resp = httpx.request(method, f"{ACADEMY_BASE_URL}/api/hub/coaching{path}",
                             params={**(params or {}), **({"email": user.email} if method == "GET" else {})},
                             json=({**json_body, "email": user.email} if json_body is not None else None),
                             headers={"Authorization": f"Bearer {HUB_API_KEY}"}, timeout=20.0)
    except httpx.RequestError as e:
        print("academy coaching request failed:", e)
        raise HTTPException(status_code=502, detail="coaching_unavailable")
    if resp.status_code == 409:
        raise HTTPException(status_code=409, detail=resp.json().get("error", "conflict"))
    if resp.status_code >= 400:
        print("academy coaching error:", resp.status_code, resp.text[:300])
        raise HTTPException(status_code=502, detail="coaching_unavailable")
    return resp.json()

class CoachingBookRequest(BaseModel):
    start: str = Field(max_length=40)

class CoachingCancelRequest(BaseModel):
    booking_id: int

@app.get("/coaching/status")
def coaching_status(user=Depends(get_current_user)):
    """Sessions left and the user's upcoming sessions (with their Meet link)."""
    return _academy_coaching("GET", "", user)

@app.get("/coaching/slots")
def coaching_slots(date_from: str | None = None, date_to: str | None = None, user=Depends(get_current_user)):
    """Free start times (UTC ISO) for the user's next coaching session."""
    params = {k: v for k, v in {"from": date_from, "to": date_to}.items() if v}
    return _academy_coaching("GET", "/slots", user, params=params)

@app.post("/coaching/book")
def coaching_book(body: CoachingBookRequest, user=Depends(get_current_user)):
    return _academy_coaching("POST", "/book", user, json_body={"start": body.start})

@app.post("/coaching/cancel")
def coaching_cancel(body: CoachingCancelRequest, user=Depends(get_current_user)):
    return _academy_coaching("POST", "/cancel", user, json_body={"booking_id": body.booking_id})

def _coaching_booking_url(user) -> str | None:
    """Scheduling link for the Launchpad coaching session (COACHING_BOOKING_URL, e.g. a Calendly event link), with the
    buyer's name and email prefilled and their user id in utm_content so the booking can be matched to them.
    None when no link is configured (the dashboard then shows the contact details instead)."""
    base = (os.getenv("COACHING_BOOKING_URL") or "").strip()
    if not base:
        return None
    from urllib.parse import urlencode
    # The booking is matched to an academy coaching purchase (utm_content=purchase_<id>), so the buyer must have
    # one with sessions left. None otherwise (or if the academy is unreachable): the dashboard shows contact details.
    try:
        r = httpx.get(f"{ACADEMY_BASE_URL}/api/hub/coaching", params={"email": user.email},
                      headers={"Authorization": f"Bearer {HUB_API_KEY}"}, timeout=8.0).json()
    except Exception as e:
        print("academy coaching lookup failed:", e)
        return None
    if not r.get("purchase_id"):
        return None
    name = (user.user_metadata or {}).get("full_name", "") or ""
    params = {"embed_domain": "myetijahi.com", "embed_type": "Inline", "hide_gdpr_banner": "1",
              "utm_source": "etijahi", "utm_content": f"purchase_{r['purchase_id']}"}
    if name:
        params["name"] = name
    if user.email:
        params["email"] = user.email
    return base + ("&" if "?" in base else "?") + urlencode(params)

def _invalidate_free_tier_report_cache(user_id: str):
    """Called whenever a user's tier upgrades off 'free'. Their assessment_responses rows
    may already hold a free-tier-sized AI report cache (fewer careers/AI-impact items than
    a paid report should show) — nulling it out forces report_generator.create_report() and
    GET /assessment/{id}/ai-impact to regenerate at full size on the next request."""
    supabase.table('assessment_responses').update({
        'ai_impact_cache_free': None,
        'ai_content_cache_free': None,
        'ai_impact_cache_ar_free': None,
        'ai_content_cache_ar_free': None,
    }).eq('user_id', user_id).execute()

def _full_report_ready_email(name: str | None, url: str, locale: str) -> tuple[str, str]:
    import html as _h
    from smtp_service import branded_email
    first = _h.escape((name or '').strip().split(' ')[0])
    if locale == 'ar':
        return "تقريرك الكامل من إتجاهي جاهز", branded_email(
            'ar', band="تقريرك الكامل جاهز", heading="تقريرك الكامل جاهز الآن",
            paragraphs=[f'مرحباً {first}،', 'شكراً لك. تقريرك الكامل جاهز الآن، ويشمل الخطة والدورات والشهادات وتحليل تأثير الذكاء الاصطناعي.', 'فريق إتجاهي'],
            cta_label="افتح تقريرك الكامل", cta_url=url)
    return "Your full Etijahi report is ready", branded_email(
        'en', band="Your full report is ready", heading="Your full report is ready",
        paragraphs=[f'Hi {first},', 'Thank you. Your full report is ready, including your plan, courses, certifications and the AI-impact analysis.', 'The Etijahi team'],
        cta_label="Open your full report", cta_url=url)

def _notify_coaching_purchase(user_id: str, amount, currency: str):
    """Tells the team a Launchpad buyer is waiting for their 1:1 coaching session, so nobody falls through the cracks.
    Best-effort: a failure here never affects the payment."""
    try:
        name = email = phone = ''
        try:
            u = supabase.auth.admin.get_user_by_id(user_id).user
            email = getattr(u, 'email', '') or ''
            phone = getattr(u, 'phone', '') or ''
            name = (getattr(u, 'user_metadata', None) or {}).get('full_name', '') or ''
        except Exception:
            pass
        import html as _h
        name, email, phone = _h.escape(name), _h.escape(email), _h.escape(phone)
        html = (f'<p>A customer bought <b>Launchpad</b> and is owed a 1:1 coaching session.</p>'
                f'<p>Name: {name or "—"}<br>Email: {email or "—"}<br>Phone: {phone or "—"}<br>'
                f'Paid: {amount} {currency}<br>User id: {user_id}</p><p>Please contact them to book the session.</p>')
        send_email(to=ADMIN_ALERT_EMAIL, subject="New Launchpad purchase: book the coaching session", html_body=html, supabase=supabase)
    except Exception as e:
        print("coaching purchase notification failed:", e)

def _receipt_party(user_id: str):
    """(name, email, locale) for a receipt: the account first, the buyer's latest assessment for the language and as a fallback."""
    name = email = ''
    try:
        u = supabase.auth.admin.get_user_by_id(user_id).user
        email = getattr(u, 'email', '') or ''
        name = (getattr(u, 'user_metadata', None) or {}).get('full_name', '') or ''
    except Exception:
        pass
    locale = 'en'
    try:
        rows = supabase.table('assessment_responses').select('locale,email,full_name').eq('user_id', user_id) \
            .order('created_at', desc=True).limit(1).execute().data or []
        if rows:
            locale = 'ar' if rows[0].get('locale') == 'ar' else 'en'
            email = email or rows[0].get('email') or ''
            name = name or rows[0].get('full_name') or ''
    except Exception:
        pass
    return name, email, locale

def _send_payment_receipt(user_id: str, order_ref: str):
    """Emails the buyer the PDF tax invoice (prices include 10% VAT) once, when a payment is first confirmed.
    Best-effort: a failure here never affects the payment."""
    try:
        rows = supabase.table('transactions').select('*').eq('order_ref', order_ref).eq('user_id', user_id).limit(1).execute().data
        if not rows:
            return
        tx = rows[0]
        name, email, locale = _receipt_party(user_id)
        if not email:
            return
        pdf = receipt_generator.receipt_pdf(tx, name, email, locale)
        # Paid inside the assessment and not finished yet: the invoice email also says so and links back to it (through the
        # login page, which passes a signed-in person straight on), because no "report ready" email is sent until they finish.
        resume_url = None
        try:
            if not _latest_completed_id(user_id):
                resume_url = f"{(os.getenv('FRONTEND_URL') or 'https://myetijahi.com').rstrip('/')}/{locale}/login?next=/assessment"
        except Exception as e:
            print("receipt resume link check failed (sending without it):", e)
        subject, html_body = receipt_generator.receipt_email(name, tx, locale, resume_url=resume_url)
        send_email(to=email, subject=subject, html_body=html_body,
                   attachments=[(f"{receipt_generator.receipt_number(tx)}.pdf", pdf, "application/pdf")], supabase=supabase,
                   copy_internal=True)
    except Exception as e:
        print("payment receipt failed:", e)

@app.get("/billing/receipt/{order_ref}")
def download_receipt(order_ref: str, locale: str = "en", user=Depends(get_current_user)):
    """The signed-in buyer's PDF invoice for one of their paid orders (path kept as /billing/receipt for the frontend)."""
    rows = supabase.table('transactions').select('*').eq('order_ref', order_ref).eq('user_id', user.id).limit(1).execute().data
    if not rows or rows[0].get('status') != 'paid':
        raise HTTPException(status_code=404, detail="Receipt not found")
    name, email, _ = _receipt_party(user.id)
    pdf = receipt_generator.receipt_pdf(rows[0], name, email or user.email, locale)
    return Response(content=pdf, media_type="application/pdf",
                    headers={"Content-Disposition": f'attachment; filename="{receipt_generator.receipt_number(rows[0])}.pdf"'})

def _create_academy_coaching_purchase(user_id: str, order_ref: str):
    """Gives a Launchpad buyer their 1:1 coaching entitlement in the Etijah academy (idempotent per order_ref).
    Best-effort: a failure here never affects the payment."""
    try:
        u = supabase.auth.admin.get_user_by_id(user_id).user
        httpx.post(f"{ACADEMY_BASE_URL}/api/hub/coaching-purchases",
                   json={"email": u.email, "name": (getattr(u, 'user_metadata', None) or {}).get("full_name", ""),
                         "order_ref": order_ref},
                   headers={"Authorization": f"Bearer {HUB_API_KEY}"}, timeout=15.0).raise_for_status()
    except Exception as e:
        print("academy coaching purchase failed:", e)

_prewarm_inflight: set[str] = set()

def _prewarm_full_report(user_id: str):
    """Runs after a successful payment (background task): builds the buyer's full report right away, in the
    report's language, so it is mostly ready by the time they open it, then emails them the link. Everything it
    saves is the same cache the results page and PDF use, so nothing is generated twice (see single_flight).
    Best-effort: a failure alerts the admin and the report is simply built the first time it is opened."""
    rid = None
    try:
        # Only a finished assessment: someone who pays inside the assessment has just an unfinished one saved so far, and
        # there is nothing to build a report from (or email a link to) until they finish it.
        rows = supabase.table('assessment_responses').select('id,locale,email,full_name') \
            .eq('user_id', user_id).or_('completed.is.null,completed.eq.true').order('created_at', desc=True).limit(1).execute()
        if not rows.data:
            return
        row = rows.data[0]
        rid = row['id']
        locale = row.get('locale') if row.get('locale') in ('en', 'ar') else 'en'
        if rid in _prewarm_inflight:
            return
        _prewarm_inflight.add(rid)
        try:
            create_report(rid, supabase, tier="launchpad", locale_override=locale)
        finally:
            _prewarm_inflight.discard(rid)
        if row.get('email'):
            url = f"{(os.getenv('FRONTEND_URL') or 'https://myetijahi.com').rstrip('/')}/{locale}/results/{rid}"
            subject, html_body = _full_report_ready_email(row.get('full_name'), url, locale)
            send_email(to=row['email'], subject=subject, html_body=html_body, supabase=supabase, copy_internal=True)
    except Exception as e:
        send_failure_alert("Full report build after purchase", e, response_id=rid, supabase=supabase)

def _parse_ts(value: str) -> datetime:
    """Reads an ISO timestamp the way Postgres/PostgREST write it: 'Z' or '+00:00', with any number of fractional digits
    (Python 3.10's fromisoformat only accepts 3 or 6)."""
    v = value.strip().replace("Z", "+00:00")
    v = re.sub(r"\.(\d+)", lambda m: "." + (m.group(1) + "000000")[:6], v)
    dt = datetime.fromisoformat(v)
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)

# Active offer domains, cached for a minute: most users have no offer, and this keeps the extra checks (a plan lookup and a
# seat-claim call) off every dashboard and results view for them. Saving a domain in the admin panel clears it.
_org_domains_cache: dict = {"domains": set(), "at": None}

def _org_offer_domains() -> set:
    now = datetime.now(timezone.utc)
    at = _org_domains_cache["at"]
    if at is None or (now - at).total_seconds() > 60:
        rows = supabase.table('org_domains').select('domain').eq('active', True).execute().data or []
        _org_domains_cache["domains"] = {r['domain'] for r in rows}
        _org_domains_cache["at"] = now
    return _org_domains_cache["domains"]

def _org_offer_for_email(email: str | None) -> dict | None:
    """The free-report offer a person's email domain has right now, or None: only for a switched-on, unexpired domain that
    still has a free seat. Used to tell people on the results page that signing up unlocks their report."""
    try:
        email = (email or "").strip().lower()
        if email.count("@") != 1:
            return None
        domain = email.rsplit("@", 1)[1]
        if domain not in _org_offer_domains():
            return None
        row = supabase.table('org_domain_usage').select('org_name,domain,seat_limit,seats_used,expires_at,active') \
            .eq('domain', domain).limit(1).execute().data
        d = row[0] if row else None
        if not d or not d.get('active') or d['seats_used'] >= d['seat_limit']:
            return None
        if d.get('expires_at') and _parse_ts(d['expires_at']) <= datetime.now(timezone.utc):
            return None
        return {"org_name": d.get('org_name'), "domain": domain}
    except Exception as e:
        print("Org offer lookup failed:", repr(e))
        return None

def _apply_org_grant(user, background_tasks: BackgroundTasks | None = None) -> dict:
    """Unlocks the paid report for a verified user whose email domain has a free-seats offer (org_domains).
    Idempotent and best-effort: it never raises, so it can sit inside submit/login flows. Returns
    {'status': granted|already|revoked|duplicate|full|no_offer|owned|unverified|skipped|error, 'org_granted': bool, 'org_name': str|None}."""
    out = {"status": "skipped", "org_granted": False, "org_name": None}
    try:
        email = (getattr(user, "email", None) or "").strip().lower()
        if not user or email.count("@") != 1:
            return out
        # Only a confirmed address counts: otherwise anyone could type a ceo@bigcorp.com address and take a seat.
        if not getattr(user, "email_confirmed_at", None):
            return {**out, "status": "unverified"}
        domain = email.rsplit("@", 1)[1]
        if domain not in _org_offer_domains():
            # Not an offer domain (or switched off): nothing to grant. An existing grant is still reported as org access below.
            g = supabase.table('org_domain_grants').select('domain_id').eq('user_id', user.id).is_('revoked_at', 'null').limit(1).execute()
            return {**out, "status": "no_offer", "org_granted": bool(g.data)}

        # Someone who already has Pathfinder never uses a seat. Report whether that access came from an org.
        if _owns_pathfinder(user.id):
            g = supabase.table('org_domain_grants').select('domain_id').eq('user_id', user.id).is_('revoked_at', 'null').limit(1).execute()
            return {**out, "status": "owned", "org_granted": bool(g.data)}

        res = supabase.rpc('claim_org_seat', {'p_domain': domain, 'p_user_id': user.id, 'p_email': email}).execute()
        row = (res.data or [None])[0]
        if not row:
            return {**out, "status": "no_offer"}
        status = row.get("status")
        out.update(status=status, org_name=row.get("org_name"))

        if status == "granted":
            try:
                _activate_plan(user.id, row.get("plan_code") or "pathfinder")
            except Exception:
                # The unlock failed after the seat was taken: give the seat back so the next visit can try again,
                # instead of leaving a seat used by someone who got nothing.
                supabase.table('org_domain_grants').delete().eq('user_id', user.id).is_('revoked_at', 'null').execute()
                raise
            out["org_granted"] = True
            if str(row.get("plan_code") or "").startswith("launchpad"):
                # Launchpad includes a 1:1 coaching session, so a seat on it needs the academy entitlement too
                # (idempotent per reference, best-effort).
                org_ref = f"org:{domain}:{user.id}"
                if background_tasks is not None:
                    background_tasks.add_task(_create_academy_coaching_purchase, user.id, org_ref)
                else:
                    _create_academy_coaching_purchase(user.id, org_ref)
            if background_tasks is not None:
                background_tasks.add_task(_prewarm_full_report, user.id)   # builds the full report + sends the "ready" email
            print(f"Org access granted: {email} ({domain})")
        elif status == "already":
            out["org_granted"] = True
        return out
    except Exception as e:
        print("Org grant check failed:", repr(e))
        return {**out, "status": "error"}

def _activate_plan(user_id: str, plan_code: str):
    """Applies a paid plan_code to user_plans. Pathfinder is a permanent, one-time
    unlock; launchpad_* extends a rolling subscription window independently of it."""
    catalog_entry = PLAN_CATALOG.get(plan_code)
    if not catalog_entry:
        return

    _invalidate_free_tier_report_cache(user_id)

    if plan_code == "pathfinder":
        supabase.table('user_plans').upsert({
            'user_id': user_id,
            'pathfinder_unlocked': True,
            'pathfinder_unlocked_at': datetime.now(timezone.utc).isoformat(),
        }, on_conflict='user_id').execute()
        return

    # Launchpad is Pathfinder plus a coaching session, so the full report stays unlocked for life even after the
    # Launchpad window below ends.
    supabase.table('user_plans').upsert({
        'user_id': user_id,
        'pathfinder_unlocked': True,
        'pathfinder_unlocked_at': datetime.now(timezone.utc).isoformat(),
    }, on_conflict='user_id').execute()

    now = datetime.now(timezone.utc)
    existing = supabase.table('user_plans').select('subscription_current_period_end').eq('user_id', user_id).execute()
    base = now
    if existing.data:
        current_end = existing.data[0].get('subscription_current_period_end')
        if current_end:
            current_end_dt = datetime.fromisoformat(current_end)
            if current_end_dt > now:
                base = current_end_dt
    new_end = base + timedelta(days=catalog_entry["extension_days"])
    supabase.table('user_plans').upsert({
        'user_id': user_id,
        'subscription_plan_code': plan_code,
        'subscription_status': 'active',
        'subscription_current_period_end': new_end.isoformat(),
    }, on_conflict='user_id').execute()


def _save_checkout_context(user_id: str, request: Request, fbp: str | None, fbc: str | None):
    """Remembers the buyer's IP / user agent / Meta cookies at checkout time. The
    payment webhook is server-to-server (from the shop), so this is the only moment
    those browser-side values are visible. Best-effort — never blocks checkout."""
    try:
        fwd = request.headers.get("x-forwarded-for", "")
        ip = fwd.split(",")[0].strip() or (request.client.host if request.client else None)
        supabase.table('checkout_context').upsert({
            'user_id': user_id,
            'client_ip': ip,
            'client_user_agent': request.headers.get("user-agent"),
            'fbp': fbp,
            'fbc': fbc,
            'updated_at': datetime.now(timezone.utc).isoformat(),
        }, on_conflict='user_id').execute()
    except Exception as e:
        print("checkout_context save failed:", e)


def _load_checkout_context(user_id: str) -> dict:
    """Latest checkout context for this user, if recent enough to belong to the
    payment being confirmed (a webhook lands within minutes of checkout)."""
    try:
        row = supabase.table('checkout_context').select('*').eq('user_id', user_id).execute()
        if not row.data:
            return {}
        ctx = row.data[0]
        if datetime.now(timezone.utc) - datetime.fromisoformat(ctx['updated_at']) > timedelta(hours=24):
            return {}
        return ctx
    except Exception as e:
        print("checkout_context load failed:", e)
        return {}


def _send_meta_purchase_event(user_id: str, order_ref: str, amount: float, currency: str, tap_charge_id: str | None):
    """Server-side Purchase event to Meta's Conversions API. Best-effort — must
    never fail or delay the webhook response that confirms payment to the user."""
    if not META_PIXEL_ID or not META_ACCESS_TOKEN:
        return
    try:
        email = phone = None
        try:
            user_resp = supabase.auth.admin.get_user_by_id(user_id)
            email = getattr(user_resp.user, "email", None) if user_resp else None
            phone = getattr(user_resp.user, "phone", None) if user_resp else None
        except Exception:
            pass

        user_data = {}
        if email:
            user_data["em"] = [hashlib.sha256(email.strip().lower().encode()).hexdigest()]
        phone_digits = "".join(ch for ch in (phone or "") if ch.isdigit())
        if phone_digits:
            user_data["ph"] = [hashlib.sha256(phone_digits.encode()).hexdigest()]

        # Browser-side identifiers captured at checkout (IP, user agent, _fbp, _fbc).
        ctx = _load_checkout_context(user_id)
        if ctx.get("client_ip"):
            user_data["client_ip_address"] = ctx["client_ip"]
        if ctx.get("client_user_agent"):
            user_data["client_user_agent"] = ctx["client_user_agent"]
        if ctx.get("fbp"):
            user_data["fbp"] = ctx["fbp"]
        if ctx.get("fbc"):
            user_data["fbc"] = ctx["fbc"]

        payload = {
            "data": [{
                "event_name": "Purchase",
                "event_time": int(time.time()),
                "event_id": order_ref,  # dedup key if you ever also fire the browser Pixel
                "action_source": "website",
                "user_data": user_data,
                "custom_data": {
                    "currency": currency,
                    "value": amount,
                    "content_ids": [order_ref],
                    "content_type": "product",
                    **({"tap_charge_id": tap_charge_id} if tap_charge_id else {}),
                },
            }],
            "access_token": META_ACCESS_TOKEN,
        }
        if META_TEST_EVENT_CODE:
            payload["test_event_code"] = META_TEST_EVENT_CODE

        resp = httpx.post(
            f"https://graph.facebook.com/v21.0/{META_PIXEL_ID}/events",
            json=payload, timeout=10.0,
        )
        if resp.status_code >= 400:
            print(f"Meta CAPI rejected purchase event for order_ref={order_ref}: {resp.status_code} {resp.text}")
    except Exception as e:
        print(f"Meta CAPI purchase event failed for order_ref={order_ref}:", e)


_webhook_inflight: set[str] = set()

def _plan_applied(user_id: str, plan_code: str) -> bool:
    """True when this paid plan is already on the account: Pathfinder unlocked, or (Launchpad) a running Launchpad window.
    On a lookup error answers True, so a database hiccup can never apply a plan twice."""
    try:
        row = supabase.table('user_plans').select('pathfinder_unlocked,subscription_plan_code,subscription_current_period_end') \
            .eq('user_id', user_id).execute().data
        if not row:
            return False
        r = row[0]
        if str(plan_code).startswith('launchpad'):
            end = r.get('subscription_current_period_end')
            return bool(r.get('pathfinder_unlocked')) and bool(end) and _parse_ts(end) > datetime.now(timezone.utc)
        return bool(r.get('pathfinder_unlocked'))
    except Exception as e:
        print("plan check failed (assuming applied):", repr(e))
        return True

@app.post("/hub/transactions")
async def receive_hub_transaction(request: Request, background_tasks: BackgroundTasks):
    if not HUB_API_KEY:
        raise HTTPException(status_code=500, detail="HUB_API_KEY is not configured")
    raw_body = await request.body()
    signature = request.headers.get("X-Hub-Signature", "")
    expected = hmac.new(HUB_API_KEY.encode(), raw_body, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, signature):
        raise HTTPException(status_code=401, detail="Invalid Signature")

    body = HubTransactionBody(**json.loads(raw_body))

    # record_hub_transaction (Postgres function) always writes/refreshes the
    # transaction row, and atomically reports whether THIS call is the one
    # that just transitioned it from not-paid to paid — so a duplicate/
    # retried webhook delivery for the same order_ref (payment providers
    # commonly retry) can't double-apply the plan. Done as a single DB-side
    # function rather than a multi-step read-then-write from here, since a
    # multi-step version has a real race window between its steps (see its
    # definition for the exact locking it relies on).
    try:
        result = supabase.rpc('record_hub_transaction', {
            'p_user_id': body.external_user_id,
            'p_order_ref': body.order_ref,
            'p_plan_code': body.plan_code,
            'p_amount': body.amount,
            'p_currency': body.currency,
            'p_status': body.status,
            'p_tap_charge_id': body.tap_charge_id,
            'p_paid_at': body.paid_at,
        }).execute()
    except Exception as e:
        # A genuine failure here (not just "already handled") must not be
        # swallowed as if it were — otherwise a customer can pay and never
        # get their plan with zero trace, since the provider won't retry a
        # 200 response.
        print(f"record_hub_transaction failed for order_ref={body.order_ref}:", e)
        raise HTTPException(status_code=500, detail="Failed to record transaction")

    # A parent paying first: book the sale and tell the parent, but unlock nothing yet (the child's account is unlocked on redeem).
    # Checked on every paid delivery, not only the first, so a retry can finish a purchase whose first attempt failed.
    if str(body.status).lower() == 'paid' and _fulfil_parent_purchase(body.order_ref, background_tasks):
        if result.data:
            _settle_discount(body.external_user_id, body.order_ref, body.plan_code, body.amount)
            _send_meta_purchase_event(body.external_user_id, body.order_ref, body.amount, body.currency, body.tap_charge_id)
        return {"received": True}

    first_paid = bool(result.data)
    if first_paid:
        _settle_discount(body.external_user_id, body.order_ref, body.plan_code, body.amount)
        _close_parent_links(body.external_user_id, body.plan_code)
        # Meta first: it's best-effort and never raises, so a failure in the plan
        # write below can't stop the Purchase event from being sent.
        _send_meta_purchase_event(body.external_user_id, body.order_ref, body.amount, body.currency, body.tap_charge_id)
    elif str(body.status).lower() == 'paid' and body.order_ref not in _webhook_inflight and not _plan_applied(body.external_user_id, body.plan_code):
        # A retry of an order that is already booked as paid, but whose first delivery failed before the plan was applied
        # (the booking is saved first, so without this the buyer would have paid and never been unlocked).
        print(f"hub webhook retry: plan was not applied for order_ref={body.order_ref}, applying it now")
        first_paid = True
    if first_paid:
        _webhook_inflight.add(body.order_ref)   # a duplicate delivery arriving right now must not apply the plan a second time
        try:
            _activate_plan(body.external_user_id, body.plan_code)
        finally:
            _webhook_inflight.discard(body.order_ref)
        # Start building the full report now so it is mostly ready when the buyer comes back.
        background_tasks.add_task(_prewarm_full_report, body.external_user_id)
        background_tasks.add_task(_send_payment_receipt, body.external_user_id, body.order_ref)
        if str(body.plan_code).startswith('launchpad'):
            background_tasks.add_task(_notify_coaching_purchase, body.external_user_id, body.amount, body.currency)
            background_tasks.add_task(_create_academy_coaching_purchase, body.external_user_id, body.order_ref)

    return {"received": True}