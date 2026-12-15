import os
import uuid
import json
import re
import time
import requests  # <--- Added the missing requests library
from datetime import datetime
from pathlib import Path
from dotenv import load_dotenv, find_dotenv

from fastapi import FastAPI, Depends, HTTPException, status
from fastapi.responses import RedirectResponse
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy.orm import Session
from pydantic import BaseModel
from groq import Groq
from google import genai
from google.genai import types
# Internal Imports
import database as models
from database import get_db, Client, User, Report, SystemConfig, ContentCalendar, create_tables, seed_admin, supabase, get_config, set_config
from auth import hash_password, verify_password, create_token, get_current_user, require_admin, AuthIdentity
from services.platform_router import fetch_platform_data
import routes
import routes_v3
import ai_chat

from apscheduler.schedulers.background import BackgroundScheduler
from services.meta_ads import sync_all_campaigns
from services.google_ads import sync_all_google_campaigns

def scheduled_meta_ads_sync():
    db = models.SessionLocal()
    try:
        sync_all_campaigns(db)
    finally:
        db.close()

def scheduled_google_ads_sync():
    db = models.SessionLocal()
    try:
        sync_all_google_campaigns(db)
    finally:
        db.close()

def scheduled_social_reports_sync():
    """Periodically refreshes the active month's report (and previous month if day <= 10)
    for all active clients so reports and posts are constantly up to date automatically.
    """
    db = models.SessionLocal()
    try:
        from datetime import datetime
        now = datetime.utcnow()
        months = [
            "January", "February", "March", "April", "May", "June",
            "July", "August", "September", "October", "November", "December"
        ]
        cur_month_name = months[now.month - 1]
        cur_year = now.year

        months_to_sync = [(cur_month_name, cur_year)]
        if now.day <= 10:
            prev_month_idx = (now.month - 2) % 12
            prev_year = cur_year if now.month > 1 else cur_year - 1
            months_to_sync.append((months[prev_month_idx], prev_year))

        clients = db.query(Client).all()
        for client in clients:
            if getattr(client, "is_deleted", False):
                continue
            if not (client.ig_access_token or client.fb_page_token):
                continue

            for m_name, yr in months_to_sync:
                try:
                    admin_identity = AuthIdentity(
                        id="system", email="system@canitpulse.com", name="System",
                        role="super_admin", client_id=None, is_active=True
                    )
                    refresh_report_for_month(client.id, admin_identity, db, m_name, str(yr))
                except Exception as sync_err:
                    print(f"[SCHEDULED-REPORT-SYNC] Error syncing {client.name} for {m_name} {yr}: {sync_err}")
    except Exception as e:
        print("[SCHEDULED-REPORT-SYNC] Global scheduler failure:", e)
    finally:
        db.close()


# --- 1. SETUP & CONFIGURATION ---
load_dotenv(find_dotenv(), override=True)

# Moved these to the top so Python knows about them before the routes run!
INSTAGRAM_APP_ID = os.getenv("INSTAGRAM_APP_ID")
INSTAGRAM_APP_SECRET = os.getenv("INSTAGRAM_APP_SECRET")
REDIRECT_URI = "http://localhost:8000/api/auth/instagram/callback"

app = FastAPI(title="Canit Pulse v4")

from fastapi.responses import JSONResponse
from fastapi import Request as FastAPIRequest

@app.exception_handler(Exception)
async def global_exception_handler(request: FastAPIRequest, exc: Exception):
    print(f"[UNHANDLED EXCEPTION] {request.method} {request.url}: {exc}")
    return JSONResponse(
        status_code=500,
        content={"detail": "Internal server error.", "error": str(exc)}
    )

@app.get("/api/health")
async def health_check():
    return {"status": "healthy", "service": "canit-pulse-api"}

# Explicitly open CORS to prevent frontend handshake blocks
cors_origins = [
    "http://localhost:5173",
    "http://localhost:3000",
    "http://127.0.0.1:8081",
    "http://127.0.0.1:5173",
    "https://canit-pulse.vercel.app",
    "https://giving-curiosity-production-08c8.up.railway.app",
]
railway_static_url = os.getenv("RAILWAY_STATIC_URL")
if railway_static_url:
    cors_origins.append(f"https://{railway_static_url}")

app.add_middleware(
    CORSMiddleware,
    allow_origins=cors_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(routes.router, prefix="/api")
app.include_router(routes_v3.router_v3, prefix="/api")

client_ai = Groq(api_key=os.getenv("GROQ_API_KEY"))
gemini_client = genai.Client(api_key=os.getenv("GEMINI_API_KEY"))

# Simple object to hold cached health check results
class HealthCache:
    pass
health_cache = HealthCache()

from typing import Optional

# --- 2. SCHEMAS ---
class ClientCreate(BaseModel):
    name: str
    industry: str
    website_url: Optional[str] = None
    handle: Optional[str] = None

class LoginRequest(BaseModel):
    email: str
    password: str

class ChatRequest(BaseModel):
    question: str
    history: list = []

class PersonalityRequest(BaseModel):
    personality: str  # "analytical", "creative", "executive"

class PasswordChangeRequest(BaseModel):
    current_password: str
    new_password: str

# AI Personality prompt directives
PERSONALITY_DIRECTIVES = {
    "analytical": "Be data-driven, precise, and metrics-focused. Use numbers and percentages to back every recommendation.",
    "creative": "Be bold, imaginative, and trend-forward. Suggest unconventional strategies and fresh content ideas.",
    "executive": "Be concise and high-level. Focus on ROI, strategic priorities, and bottom-line impact. Max 80 words total.",
}

# --- 5. CLIENT CRUD (Remaining) ---
@app.put("/api/clients/{client_id}")
def update_client(client_id: str, client_data: ClientCreate, current_user: AuthIdentity = Depends(require_admin), db: Session = Depends(get_db)):
    from services.permissions import can_edit_client
    if not can_edit_client(current_user.role):
        raise HTTPException(status_code=403, detail="Not authorized to edit clients.")
    client = db.query(Client).filter(Client.id == client_id).first()
    if not client:
        raise HTTPException(status_code=404, detail="Client not found")
    client.is_deleted = True
    db.commit()
    return {"status": "soft_deleted", "client_id": client_id, "is_deleted": True}
        
    if client_data.website_url:
        import urllib.parse
        try:
            parsed = urllib.parse.urlparse(client_data.website_url)
            if not all([parsed.scheme in ["http", "https"], parsed.netloc]):
                raise HTTPException(status_code=400, detail="Invalid website URL format. Must start with http:// or https://")
        except Exception:
            raise HTTPException(status_code=400, detail="Invalid website URL format.")
            
    client.name = client_data.name
    client.industry = client_data.industry
    client.website_url = client_data.website_url
    if client_data.handle is not None:
        client.instagram_handle = client_data.handle
    db.commit()
    db.refresh(client)
    return {
        "id": client.id,
        "name": client.name,
        "industry": client.industry,
        "website_url": client.website_url,
        "instagram_handle": client.instagram_handle,
        "platform": client.platform,
        "brand_color": client.brand_color,
    }



@app.delete("/api/clients/{client_id}")
def delete_client(client_id: str, current_user: AuthIdentity = Depends(require_admin), db: Session = Depends(get_db)):
    from services.permissions import can_delete_client
    if not can_delete_client(current_user.role):
        raise HTTPException(status_code=403, detail="Not authorized to delete clients.")
    client = db.query(Client).filter(Client.id == client_id).first()
    if not client:
        raise HTTPException(status_code=404, detail="Client not found")
    client.is_deleted = True
    db.commit()
    return {"status": "soft_deleted", "client_id": client_id, "is_deleted": True}
    try:
        from database import ContentCalendar, Deliverable, Report, ClientAccess, Competitor, ClientBlog, AnalyticsSnapshot, User
        
        # 1. content_calendar (has client_id string)
        db.query(ContentCalendar).filter(ContentCalendar.client_id == client_id).delete(synchronize_session=False)
        
        # 2. deliverables (has FK to clients.id)
        db.query(Deliverable).filter(Deliverable.client_id == client_id).delete(synchronize_session=False)
        
        # 3. reports (has FK to clients.id)
        db.query(Report).filter(Report.client_id == client_id).delete(synchronize_session=False)
        
        # 4. client_access (has FK to clients.id)
        db.query(ClientAccess).filter(ClientAccess.client_id == client_id).delete(synchronize_session=False)
        
        # 5. competitors (has FK to clients.id)
        db.query(Competitor).filter(Competitor.client_id == client_id).delete(synchronize_session=False)
        
        # 6. client_blogs (has FK to clients.id)
        db.query(ClientBlog).filter(ClientBlog.client_id == client_id).delete(synchronize_session=False)
        
        # 7. analytics_snapshots (has client_id string)
        db.query(AnalyticsSnapshot).filter(AnalyticsSnapshot.client_id == client_id).delete(synchronize_session=False)
        
        # 8. users (has FK to clients.id)
        db.query(User).filter(User.client_id == client_id).delete(synchronize_session=False)
        
        # 8.5 monthly_seo_reports (has FK to clients.id)
        from database import MonthlySEOReport
        db.query(MonthlySEOReport).filter(MonthlySEOReport.client_id == client_id).delete(synchronize_session=False)
        
        # 9. finally clients row
        db.delete(client)
        db.commit()
        return {"success": True}
    except Exception as e:
        db.rollback()
        raise HTTPException(status_code=500, detail=str(e))

# --- 6. REPORT GENERATION ---
@app.post("/api/clients/{client_id}/generate")
def generate_full_report(client_id: str, current_user: AuthIdentity = Depends(require_admin), db: Session = Depends(get_db)):
    from services.permissions import can_generate_reports
    if not can_generate_reports(current_user.role):
        raise HTTPException(status_code=403, detail="Not authorized to generate reports.")
    client_rec = db.query(Client).filter(Client.id == client_id).first()
    if not client_rec:
        raise HTTPException(status_code=404, detail="Client not found")


    client_keys = {
        "ig_access_token": client_rec.ig_access_token,
        "ig_account_id": client_rec.ig_user_id,
        "ad_account_id": client_rec.ad_account_id,
        "instagram_handle": client_rec.instagram_handle,
        "fb_page_id": client_rec.fb_page_id,
        "fb_page_token": client_rec.fb_page_token,
        "x_user_id": client_rec.x_user_id,
        "x_token": client_rec.x_token,
    }

    platform = getattr(client_rec, "platform", "instagram") or "instagram"
    platform_data = fetch_platform_data(platform, client_keys)

    # Fetch extra connected platforms so they are not blank in UI tabs
    facebook_data = {}
    if client_rec.fb_page_id and client_rec.fb_page_token:
        if platform == "facebook":
            facebook_data = platform_data
        else:
            from facebook import get_client_facebook_stats
            facebook_data = get_client_facebook_stats(client_keys)

    youtube_data = {}
    if client_rec.youtube_channel_id:
        from youtube import get_client_youtube_stats
        youtube_api_key = get_config("youtube_api_key", "")
        youtube_data = get_client_youtube_stats(
            channel_id=client_rec.youtube_channel_id,
            api_key=youtube_api_key
        )

    instagram_data = {}
    if platform == "instagram":
        instagram_data = platform_data
    elif client_rec.ig_user_id:
        from instagram import get_client_instagram_stats
        instagram_data = get_client_instagram_stats(client_keys)

    full_stats = {
        "platforms": {
            "instagram": instagram_data,
            "facebook": facebook_data,
            "youtube": youtube_data
        },
        "instagram": instagram_data,
        "facebook": facebook_data,
        "youtube": youtube_data
    }

    try:
        data_stats = platform_data if platform_data.get("status") == "success" else {}
        
        # If the platform returns bifurcated data, fall back to 'organic' keys if needed, 
        # but the top-level keys should be populated as well.
        
        # Load AI personality from system config
        ai_personality = get_config("ai_personality", "analytical")
        personality_directive = PERSONALITY_DIRECTIVES.get(ai_personality, PERSONALITY_DIRECTIVES["analytical"])

        # ── Pre-compute patterns in Python (don't rely on AI to find these) ──
        posts        = data_stats.get("posts", [])
        type_counts  = data_stats.get("type_counts", {})
        weekly_posts = data_stats.get("weekly_posts", [])
        top_post     = data_stats.get("top_post", {})
        total_posts  = len(posts)
        followers    = int(data_stats.get("followers") or 0)

        # 1. POSTING CLUSTER DETECTION
        active_days = sorted(set(p.get("day", 0) for p in posts if p.get("day")))
        weeks_active = set()
        for d in active_days:
            if d <= 7:   weeks_active.add(1)
            elif d <= 14: weeks_active.add(2)
            elif d <= 21: weeks_active.add(3)
            elif d <= 28: weeks_active.add(4)
            else:         weeks_active.add(5)
        cluster_flag = len(weeks_active) == 1 and total_posts > 0
        cluster_desc = (
            f"All {total_posts} posts were published in Week {list(weeks_active)[0]} only (days {active_days}). "
            f"Zero activity for the rest of the month."
        ) if cluster_flag else (
            f"Posts spread across {len(weeks_active)} weeks: days {active_days}."
        )

        # 2. CONTENT TYPE WINNER (which type gets highest avg engagement)
        type_eng: dict = {}
        for p in posts:
            mt = p.get("media_type", "UNKNOWN")
            eng = (p.get("likes", 0) or 0) + (p.get("comments", 0) or 0) + (p.get("saves", 0) or 0)
            if mt not in type_eng:
                type_eng[mt] = {"total_eng": 0, "count": 0}
            type_eng[mt]["total_eng"] += eng
            type_eng[mt]["count"] += 1
        type_avg = {k: round(v["total_eng"] / v["count"], 1) for k, v in type_eng.items() if v["count"] > 0}
        best_type = max(type_avg, key=type_avg.get) if type_avg else None
        worst_type = min(type_avg, key=type_avg.get) if len(type_avg) > 1 else None
        content_winner_desc = (
            f"{best_type} posts averaged {type_avg.get(best_type, 0)} engagements/post "
            + (f"vs {worst_type} posts at {type_avg.get(worst_type, 0)}/post." if worst_type else ".")
        ) if best_type else "Single content type used this month."

        # 3. SILENT AUDIENCE DETECTION (high likes, low comments = passive browsing, not intent)
        total_likes    = int(data_stats.get("total_likes") or 0)
        total_comments = int(data_stats.get("total_comments") or 0)
        total_saves    = int(data_stats.get("total_saves") or 0)
        comment_ratio  = round(total_comments / total_likes * 100, 1) if total_likes > 0 else 0
        saves_ratio    = round(total_saves / total_likes * 100, 1) if total_likes > 0 else 0
        if comment_ratio < 5 and total_likes > 0:
            audience_signal = f"Comment-to-like ratio is {comment_ratio}% — audience is passively consuming, not actively engaging. High saves ({saves_ratio}% save rate) suggests purchase consideration behaviour."
        elif saves_ratio > 30:
            audience_signal = f"Save rate is {saves_ratio}% relative to likes — strong intent signal. Audience is bookmarking for future reference, typical for considered-purchase categories."
        else:
            audience_signal = f"Comment-to-like ratio: {comment_ratio}%. Save rate: {saves_ratio}%. Balanced engagement pattern."

        # 4. REACH EFFICIENCY (reach per post vs follower base)
        total_reach = int(data_stats.get("total_reach") or 0)
        reach_per_post = round(total_reach / total_posts, 0) if total_posts > 0 else 0
        reach_pct = round(reach_per_post / followers * 100, 1) if followers > 0 else 0
        reach_efficiency_desc = (
            f"Average reach per post: {int(reach_per_post)} ({reach_pct}% of {followers} followers). "
            + ("Strong organic penetration." if reach_pct > 15 else
               "Moderate penetration — paid boosting would multiply this significantly." if reach_pct > 5 else
               "Low organic reach ratio — algorithm is not distributing content to full follower base.")
        )

        # 5. FACEBOOK vs INSTAGRAM CROSS-PLATFORM GAP
        fb = full_stats.get("facebook", {})
        fb_posts_count = fb.get("total_posts", 0) or 0
        fb_followers   = int(fb.get("followers") or 0)
        fb_eng_rate    = fb.get("engagement_rate", "0%")
        ig_posts_count = total_posts
        cross_platform_desc = ""
        if fb_followers > 0 and ig_posts_count > 0:
            if fb_posts_count < ig_posts_count:
                cross_platform_desc = (
                    f"Facebook has {fb_followers:,} followers but received only {fb_posts_count} posts vs {ig_posts_count} on Instagram. "
                    f"The Facebook audience is being underserved — repurposing Instagram content to FB would double distribution at zero extra effort."
                )
            elif fb_followers > followers * 2:
                cross_platform_desc = (
                    f"Facebook following ({fb_followers:,}) is significantly larger than Instagram ({followers:,}), "
                    f"yet content volume is roughly equal. Facebook should be the primary amplification channel this month."
                )
        # ── Assemble pattern block ────────────────────────────────────────────
        patterns_block = f"""
DETECTED PATTERNS (pre-computed from raw data — use these as the foundation of your insights):

PATTERN 1: CONTENT TYPE PERFORMANCE: {content_winner_desc}
PATTERN 2: AUDIENCE SIGNAL: {audience_signal}
PATTERN 3: REACH EFFICIENCY: {reach_efficiency_desc}
""".strip()

        prompt = f"""You are a Senior Digital Marketing Strategist inside an enterprise brand intelligence platform.
Your goal is to analyze the performance of this brand and generate an executive-level AI Strategy Center report.

{personality_directive}

BRAND: {client_rec.name} | INDUSTRY: {client_rec.industry} | PLATFORM: {platform.capitalize()}
FOLLOWERS: {followers:,} | POSTS THIS MONTH: {total_posts} | ENGAGEMENT RATE: {data_stats.get('engagement_rate', 'N/A')}

{patterns_block}

YOUR TASK:
Act as a Senior Digital Marketing Strategist analyzing the raw data. You must provide a structured JSON response containing:
1. 'pulse_sees': Array of 3-4 objects detailing what happened and why it matters.
2. 'pulse_recommends': Array of 3-4 objects detailing actions, expected impact, and priority badge (e.g., 'High Priority', 'Quick Win').
3. 'growth_opportunity': An object for a major opportunity with title, observation, action, expected impact, and confidence score (0-100).
4. 'watch_closely': Array of 2-3 objects for negative trends/risks with observation, why it matters, action, and risk level ('Low', 'Medium', 'High').

RULES:
- Every recommendation must be derived from the specific data provided above.
- NO generic advice. Reference specific content types, metrics, or strategies.
- Tone: Senior Digital Marketing Strategist. Assertive, professional, natural language.
- AVOID robotic phrases like "engagement indicates" or "image posts have been". Instead, use natural language such as "Your audience clearly prefers image-based content. Double down on this format to maximize engagement."
- You MUST output ONLY valid JSON matching the exact schema provided.
"""

        schema = {
            "type": "object",
            "properties": {
                "pulse_sees": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "observation": { "type": "string" },
                            "why_it_matters": { "type": "string" }
                        },
                        "required": ["observation", "why_it_matters"],
                        "additionalProperties": False
                    }
                },
                "pulse_recommends": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "recommended_action": { "type": "string" },
                            "expected_impact": { "type": "string" },
                            "priority_badge": { "type": "string" }
                        },
                        "required": ["recommended_action", "expected_impact", "priority_badge"],
                        "additionalProperties": False
                    }
                },
                "growth_opportunity": {
                    "type": "object",
                    "properties": {
                        "title": { "type": "string" },
                        "observation": { "type": "string" },
                        "action": { "type": "string" },
                        "expected_impact": { "type": "string" },
                        "confidence_score": { "type": "integer" }
                    },
                    "required": ["title", "observation", "action", "expected_impact", "confidence_score"],
                    "additionalProperties": False
                },
                "watch_closely": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "observation": { "type": "string" },
                            "why_it_matters": { "type": "string" },
                            "recommended_action": { "type": "string" },
                            "risk_level": { "type": "string" }
                        },
                        "required": ["observation", "why_it_matters", "recommended_action", "risk_level"],
                        "additionalProperties": False
                    }
                }
            },
            "required": ["pulse_sees", "pulse_recommends", "growth_opportunity", "watch_closely"],
            "additionalProperties": False
        }

        try:
            print(f"[AI Strategy] Calling Groq with json_object for client {client_id}...")
            
            # Explicitly append the JSON structure requirement to the prompt
            schema_str = json.dumps(schema, indent=2)
            prompt += f"\n\nYou MUST return ONLY a JSON object matching this exact schema structure:\n{schema_str}\nDo not include any text outside the JSON."
            
            ai_response = client_ai.chat.completions.create(
                messages=[{"role": "user", "content": prompt}],
                model="llama-3.3-70b-versatile",
                response_format={"type": "json_object"}
            )
            raw_text = ai_response.choices[0].message.content
            print(f"[AI Strategy] Groq json_object SUCCESS. Length: {len(raw_text)}")
        except Exception as e:
            print(f"[AI Strategy] Groq API call failed: {e}")
            import traceback; traceback.print_exc()
            # We ONLY return the placeholder if the API completely fails
            raw_text = json.dumps({
                "overall_score": {"score": 0, "trend": "0", "label": "API Error", "description": f"Failed to generate insights: {e}"},
                "ai_noticed": ["The AI service is temporarily unavailable.", "Please check the server console for exact error details."],
                "recommended_actions": ["Try regenerating the report in a few minutes.", "Contact support if the issue persists."],
                "risk_detection": ["Unable to run risk analysis."],
                "opportunity_radar": {"title": "Service Error", "impact": "N/A", "reason": "API call failed."},
                "next_month_prediction": {"reach_trend": "N/A", "engagement_trend": "N/A", "confidence": 0, "reasoning": "Data unavailable."}
            })

        # Defensive parse step
        def parse_ai_json(raw: str):
            import re, json
            raw = re.sub(r'<think>.*?</think>', '', raw, flags=re.DOTALL).strip()
            raw = re.sub(r'^```json\s*|\s*```$', '', raw.strip())
            try:
                parsed = json.loads(raw)
                print(f"[AI Strategy] Parsed JSON keys: {list(parsed.keys())}")
                return parsed
            except Exception as parse_err:
                print(f"[AI Strategy] JSON parse failed: {parse_err}")
                print(f"[AI Strategy] Raw text was: {raw[:500]}")
                return {
                    "overall_score": {"score": 0, "trend": "N/A", "label": "Parse Error", "description": "Could not parse AI response."},
                    "ai_noticed": ["Parse error occurred."],
                    "recommended_actions": ["Regenerate the report."],
                    "risk_detection": ["N/A"],
                    "opportunity_radar": {"title": "N/A", "impact": "N/A", "reason": "N/A"},
                    "next_month_prediction": {"reach_trend": "N/A", "engagement_trend": "N/A", "confidence": 0, "reasoning": "N/A"}
                }

        parsed_json = parse_ai_json(raw_text)
        ai_text = json.dumps(parsed_json) # Save structured JSON string to DB
        print(f"[AI Strategy] Final ai_text saved. Has overall_score: {'overall_score' in parsed_json}")
        
    except Exception as e:
        print(f"[AI Strategy] Top level AI fail: {e}")
        import traceback; traceback.print_exc()
        ai_text = json.dumps({
            "overall_score": {"score": 0, "trend": "N/A", "label": "Error", "description": "Top-level error in AI generation."},
            "ai_noticed": ["Error occurred during analysis."],
            "recommended_actions": ["Please try again."],
            "risk_detection": ["N/A"],
            "opportunity_radar": {"title": "N/A", "impact": "N/A", "reason": "N/A"},
            "next_month_prediction": {"reach_trend": "N/A", "engagement_trend": "N/A", "confidence": 0, "reasoning": "N/A"}
        })

    # UPSERT — one report per client per month
    current_month = datetime.now().strftime("%B")
    current_year  = str(datetime.now().year)

    existing = db.query(Report).filter(
        Report.client_id == client_id,
        Report.month == current_month,
        Report.year == current_year,
    ).first()

    if existing:
        existing.ig_data    = full_stats
        existing.ai_insight = ai_text
        db.commit()
        return {"status": "updated", "report_id": existing.id}
    else:
        new_report = Report(
            id=str(uuid.uuid4()),
            client_id=client_id,
            month=current_month,
            year=current_year,
            ig_data=full_stats,
            ai_insight=ai_text,
        )
        db.add(new_report)
        db.commit()
        return {"status": "created", "report_id": new_report.id}


@app.post("/api/clients/{client_id}/refresh-report")
def refresh_report_for_month(client_id: str, current_user: AuthIdentity = Depends(require_admin), db: Session = Depends(get_db), month: str = None, year: str = None):
    """Re-fetch platform data for a specific month/year and update the existing report.
    This allows refreshing past reports when new posts were added after the original generation."""
    from services.permissions import can_generate_reports
    if not can_generate_reports(current_user.role):
        raise HTTPException(status_code=403, detail="Not authorized to refresh reports.")
    client_rec = db.query(Client).filter(Client.id == client_id).first()
    if not client_rec:
        raise HTTPException(status_code=404, detail="Client not found")


    if not month or not year:
        raise HTTPException(status_code=400, detail="month and year query parameters are required (e.g. ?month=May&year=2026)")

    # Convert month name to number for the API
    month_map = {
        "January": 1, "February": 2, "March": 3, "April": 4,
        "May": 5, "June": 6, "July": 7, "August": 8,
        "September": 9, "October": 10, "November": 11, "December": 12
    }
    month_num = month_map.get(month)
    if not month_num:
        raise HTTPException(status_code=400, detail=f"Invalid month name: {month}")

    client_keys = {
        "ig_access_token": client_rec.ig_access_token,
        "ig_account_id": client_rec.ig_user_id,
        "ad_account_id": client_rec.ad_account_id,
        "instagram_handle": client_rec.instagram_handle,
        "fb_page_id": client_rec.fb_page_id,
        "fb_page_token": client_rec.fb_page_token,
        "x_user_id": client_rec.x_user_id,
        "x_token": client_rec.x_token,
    }

    platform = getattr(client_rec, "platform", "instagram") or "instagram"
    platform_data = fetch_platform_data(platform, client_keys, month=month_num, year=int(year))

    # Fetch extra connected platforms for the refreshed month/year
    facebook_data = {}
    if client_rec.fb_page_id and client_rec.fb_page_token:
        if platform == "facebook":
            facebook_data = platform_data
        else:
            from facebook import get_client_facebook_stats
            facebook_data = get_client_facebook_stats(client_keys, month=month_num, year=int(year))

    youtube_data = {}
    if client_rec.youtube_channel_id:
        from youtube import get_client_youtube_stats
        youtube_api_key = get_config("youtube_api_key", "")
        youtube_data = get_client_youtube_stats(
            channel_id=client_rec.youtube_channel_id,
            api_key=youtube_api_key,
            month=month,
            year=year
        )

    instagram_data = {}
    if platform == "instagram":
        instagram_data = platform_data
    elif client_rec.ig_user_id:
        from instagram import get_client_instagram_stats
        instagram_data = get_client_instagram_stats(client_keys, month=month_num, year=int(year))

    # Fetch combined deduplicated metrics if ad account connected
    combined_metrics = {
        "total_reach": 0,
        "paid_reach": 0,
        "organic_reach": 0,
        "total_impressions": 0,
        "paid_impressions": 0,
        "organic_impressions": 0
    }
    if client_rec.ad_account_id and (client_rec.fb_page_token or client_rec.ig_access_token):
        try:
            from facebook import fetch_combined_deduplicated_metrics
            combined_metrics = fetch_combined_deduplicated_metrics(
                client_rec.ad_account_id, client_rec.fb_page_token or client_rec.ig_access_token, month_num, int(year)
            )
        except Exception as e:
            print("[REFRESH-REPORT] Ad metrics warning:", e)

    ig_reach = int(instagram_data.get("total_reach", 0) or 0)
    fb_reach = int(facebook_data.get("total_reach", 0) or 0)
    if combined_metrics["total_reach"] == 0:
        combined_metrics["total_reach"] = ig_reach + fb_reach
        combined_metrics["organic_reach"] = ig_reach + fb_reach

    ig_imp = int(instagram_data.get("total_impressions", 0) or 0)
    fb_imp = int(facebook_data.get("total_impressions", 0) or 0)
    if combined_metrics["total_impressions"] == 0:
        combined_metrics["total_impressions"] = ig_imp + fb_imp
        combined_metrics["organic_impressions"] = ig_imp + fb_imp

    # AI Synopsis
    report_data = {
        "client_name": client_rec.name,
        "month": month,
        "year": str(year),
    }
    from ai_chat import generate_synopsis
    synopsis = generate_synopsis(report_data, instagram_data, facebook_data)

    # HTML Bento
    report_id = str(uuid.uuid4())[:8]
    report_data["report_id"] = report_id
    from report_generator_v3 import generate_report_html
    html = generate_report_html(report_data, instagram_data, synopsis, client_rec.brand_color or "#c8922a")

    ig_posts = instagram_data.get("posts", [])
    fb_posts = facebook_data.get("posts", [])
    full_stats = {
        "platforms": {
            "instagram": instagram_data,
            "facebook": facebook_data,
            "youtube": youtube_data
        },
        "instagram_data": {k: v for k, v in instagram_data.items() if k != "posts"},
        "posts": ig_posts,
        "synopsis": synopsis,
        "combined": {
            "total_reach": combined_metrics["total_reach"],
            "paid_reach": combined_metrics["paid_reach"],
            "organic_reach": combined_metrics["organic_reach"],
            "total_impressions": combined_metrics["total_impressions"],
            "paid_impressions": combined_metrics["paid_impressions"],
            "organic_impressions": combined_metrics["organic_impressions"],
            "total_followers": int(instagram_data.get("followers") or 0) + int(facebook_data.get("followers") or 0)
        }
    }

    # Find the existing report for this month/year
    existing = db.query(Report).filter(
        Report.client_id == client_id,
        Report.month == month,
        Report.year == year,
    ).first()

    if existing:
        # Never overwrite valid cached platform data with an API/token error
        prev_data = existing.ig_data if isinstance(existing.ig_data, dict) else {}
        prev_platforms = prev_data.get("platforms", {})
        prev_ig = prev_platforms.get("instagram") or {}
        prev_fb = prev_platforms.get("facebook") or {}
        prev_yt = prev_platforms.get("youtube") or {}

        ig_failed = instagram_data.get("status") == "error"
        fb_failed = facebook_data.get("status") == "error"

        if ig_failed and (prev_ig.get("status") == "success" or prev_ig.get("posts")):
            instagram_data = prev_ig
            ig_posts = prev_ig.get("posts", [])
        if fb_failed and (prev_fb.get("status") == "success" or prev_fb.get("posts")):
            facebook_data = prev_fb
            fb_posts = prev_fb.get("posts", [])
        if (not youtube_data or youtube_data.get("status") == "error") and prev_yt.get("status") == "success":
            youtube_data = prev_yt

        if ig_failed and fb_failed and (prev_ig.get("posts") or prev_fb.get("posts")):
            return {"status": "preserved_cached", "report_id": existing.id, "month": month, "year": year, "posts_fetched": len(ig_posts) + len(fb_posts)}

        full_stats["platforms"]["instagram"] = instagram_data
        full_stats["platforms"]["facebook"] = facebook_data
        full_stats["platforms"]["youtube"] = youtube_data
        full_stats["instagram_data"] = {k: v for k, v in instagram_data.items() if k != "posts"}
        full_stats["posts"] = ig_posts

        from sqlalchemy.orm.attributes import flag_modified
        existing.ig_data = dict(full_stats)
        flag_modified(existing, "ig_data")
        existing.html_content = html
        existing.ai_insight = synopsis
        existing.created_at = datetime.utcnow()
        db.commit()
        post_count = len(ig_posts) + len(fb_posts)
        return {"status": "refreshed", "report_id": existing.id, "month": month, "year": year, "posts_fetched": post_count}
    else:
        new_report = Report(
            id=report_id,
            client_id=client_id,
            month=month,
            year=year,
            html_content=html,
            ig_data=full_stats,
            ai_insight=synopsis,
            created_at=datetime.utcnow()
        )
        db.add(new_report)
        db.commit()
        post_count = len(ig_posts) + len(fb_posts)
        return {"status": "created", "report_id": new_report.id, "month": month, "year": year, "posts_fetched": post_count}


@app.get("/api/clients/{client_id}/benchmarks")
def get_benchmarks(client_id: str, db: Session = Depends(get_db)):
    client_rec = db.query(Client).filter(Client.id == client_id).first()
    if not client_rec:
        raise HTTPException(status_code=404, detail="Client not found")

    report = db.query(Report).filter(
        Report.client_id == client_id
    ).order_by(Report.created_at.desc()).first()

    ig = {}
    if report and report.ig_data:
        ig = report.ig_data.get("instagram", {})

    try:
        prompt = f"""You are a market research analyst specializing in the Indian market.

Industry: {client_rec.industry}
Brand: {client_rec.name}
Current stats:
- Followers: {ig.get('followers', 0)}
- Engagement rate: {ig.get('engagement_rate', '0%')}
- Monthly posts: {ig.get('total_posts', 0)}

Identify the top 3 real Indian competitors in the "{client_rec.industry}" space.
Estimate realistic figures for each.

Respond ONLY with valid JSON, no markdown:
{{
  "industry": "{client_rec.industry}",
  "competitors": [
    {{"name": "Brand Name", "revenue_lakhs": 500, "followers": 45000, "engagement_rate": 4.2, "monthly_posts": 18}}
  ],
  "your_brand": {{
    "name": "{client_rec.name}",
    "revenue_lakhs": 10,
    "followers": {ig.get('followers', 0)},
    "engagement_rate": {str(ig.get('engagement_rate', '0%')).replace('%','') or 0},
    "monthly_posts": {ig.get('total_posts', 0)},
    "potential_revenue_lakhs": 80,
    "potential_followers": 5000
  }}
}}"""

        res = client_ai.chat.completions.create(
            model="qwen/qwen3.6-27b",
            messages=[{"role": "user", "content": prompt}],
            max_tokens=600,
            temperature=0.3,
        )
        raw = res.choices[0].message.content.strip()
        raw = re.sub(r"```json|```", "", raw).strip()
        return json.loads(raw)

    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/api/reports")
def get_all_reports(current_user: AuthIdentity = Depends(require_admin), db: Session = Depends(get_db)):
    import time
    from services.egress_logger import log_egress
    start_time = time.time()
    
    from database import MonthlySEOReport
    if current_user.role == "employee":
        if not current_user.client_id:
            return {"success": True, "reports": [], "seo_reports": []}
        reports = db.query(Report.id, Report.month, Report.year, Report.client_id).filter(Report.client_id == current_user.client_id).order_by(Report.created_at.desc()).all()
        seo_reports = db.query(MonthlySEOReport).filter(MonthlySEOReport.client_id == current_user.client_id).order_by(MonthlySEOReport.uploaded_at.desc()).all()
    else:
        reports = db.query(Report.id, Report.month, Report.year, Report.client_id).order_by(Report.created_at.desc()).all()
        seo_reports = db.query(MonthlySEOReport).order_by(MonthlySEOReport.uploaded_at.desc()).all()
        
    clients = db.query(Client.id, Client.name).all()
    client_name_map = {c.id: c.name for c in clients}
        
    result = []
    for r in reports:
        result.append({
            "id": r.id,
            "client_name": client_name_map.get(r.client_id, "Unknown"),
            "month": r.month,
            "year": r.year,
            "client_id": r.client_id,
        })
        
    seo_result = []
    for sr in seo_reports:
        seo_result.append({
            "id": sr.id,
            "client_name": client_name_map.get(sr.client_id, "Unknown"),
            "month": sr.month,
            "year": sr.year,
            "client_id": sr.client_id,
            "filename": sr.filename,
            "url": sr.url,
            "uploaded_at": sr.uploaded_at.isoformat() if sr.uploaded_at else None
        })
        
    payload = {"success": True, "reports": result, "seo_reports": seo_result}
    log_egress("GET /api/reports (Dashboard)", start_time, len(result) + len(seo_result), payload)
    return payload

@app.delete("/api/reports/seo/{report_id}")
def delete_seo_report(report_id: str, current_user: AuthIdentity = Depends(require_admin), db: Session = Depends(get_db)):
    from services.permissions import can_delete_report
    if not can_delete_report(current_user.role):
        raise HTTPException(status_code=403, detail="Not authorized to delete reports.")
    from database import MonthlySEOReport
    r = db.query(MonthlySEOReport).filter(MonthlySEOReport.id == report_id).first()
    if not r:
        raise HTTPException(status_code=404, detail="SEO report not found")
    db.delete(r)
    db.commit()
    return {"success": True}

@app.get("/api/reports/{report_id}")
def get_single_report(report_id: str, current_user: AuthIdentity = Depends(get_current_user), db: Session = Depends(get_db)):
    report = db.query(Report).filter(Report.id == report_id).first()
    if not report:
        raise HTTPException(status_code=404, detail="Report not found")
    
    # Check tenant isolation/employee view permissions
    from services.permissions import is_internal
    if not is_internal(current_user.role) and current_user.role != "client":
        raise HTTPException(status_code=401, detail="Unauthorized")
        
    if current_user.role in ("employee", "client") and current_user.client_id != report.client_id:
        raise HTTPException(status_code=403, detail="Forbidden: Access to another tenant's report is denied.")
    client_rec = db.query(Client).filter(Client.id == report.client_id).first()
    return {
        "id": report.id,
        "client_id": report.client_id,
        "brand_name": client_rec.name if client_rec else "Unknown",
        "month": report.month,
        "year": report.year,
        "ig_data": report.ig_data or {},
        "ai_insight": report.ai_insight or "",
        "client_logo_url": client_rec.client_logo_url if client_rec else None,
    }

@app.delete("/api/reports/{report_id}")
def delete_report(report_id: str, current_user: AuthIdentity = Depends(require_admin), db: Session = Depends(get_db)):
    """Delete a specific report from the archive."""
    from services.permissions import can_delete_report
    if not can_delete_report(current_user.role):
        raise HTTPException(status_code=403, detail="Not authorized to delete reports.")
    report = db.query(Report).filter(Report.id == report_id).first()
    if not report:
        raise HTTPException(status_code=404, detail="Report not found")
    try:
        db.delete(report)
        db.commit()
        return {"success": True, "message": "Report deleted successfully."}
    except Exception as e:
        db.rollback()
        raise HTTPException(status_code=500, detail=f"Failed to delete report: {str(e)}")


# --- 8. SETTINGS COMMAND CENTER ---

@app.get("/api/settings/health")
def check_api_health(current_user: AuthIdentity = Depends(require_admin)):
    from services.permissions import can_access_settings
    if not can_access_settings(current_user.role):
        raise HTTPException(status_code=403, detail="Not authorized to access settings.")
    """Ping Meta Graph API, Groq, and Gemini to return live connection status."""

    # --- Meta Graph API Check ---
    meta_status = {"status": "offline", "latency_ms": 0}
    try:
        start = time.time()
        meta_res = requests.get(
            "https://graph.facebook.com/v19.0/me",
            params={"access_token": "ping"},  # Will return an error, but proves reachability
            timeout=5
        )
        latency = round((time.time() - start) * 1000)
        # A response (even an auth error) means the API is reachable
        if meta_res.status_code in (200, 400, 401, 403):
            meta_status = {"status": "connected", "latency_ms": latency}
    except Exception:
        meta_status = {"status": "offline", "latency_ms": 0}

    # --- Groq API Check ---
    groq_status = {"status": "offline", "latency_ms": 0}
    try:
        start = time.time()
        groq_res = client_ai.chat.completions.create(
            messages=[{"role": "user", "content": "ping"}],
            model="openai/gpt-oss-20b",
            max_tokens=1,
        )
        latency = round((time.time() - start) * 1000)
        if groq_res.choices:
            groq_status = {"status": "connected", "latency_ms": latency}
    except Exception:
        groq_status = {"status": "offline", "latency_ms": 0}

    # --- Groq GPT-OSS-120B API Check ---
    groq_gpt_status = {"status": "offline", "latency_ms": 0}
    try:
        start = time.time()
        gpt_res = client_ai.chat.completions.create(
            messages=[{"role": "user", "content": "ping"}],
            model="openai/gpt-oss-120b",
            max_tokens=1,
        )
        latency = round((time.time() - start) * 1000)
        if gpt_res.choices:
            groq_gpt_status = {"status": "connected", "latency_ms": latency}
    except Exception:
        groq_gpt_status = {"status": "offline", "latency_ms": 0}

    # --- Gemini API Check (cached for 60s) ---
    gemini_status = {"status": "offline", "latency_ms": 0}
    now = time.time()
    if hasattr(health_cache, "gemini") and now - health_cache.gemini["time"] < 60:
        gemini_status = health_cache.gemini["status"]
    else:
        try:
            start = time.time()
            gemini_res = gemini_client.models.generate_content(
                model="gemini-2.5-flash",
                contents="Say OK",
                config=types.GenerateContentConfig(max_output_tokens=10),
            )
            latency = round((time.time() - start) * 1000)
            if gemini_res.candidates:
                gemini_status = {"status": "connected", "latency_ms": latency}
            else:
                print(f"[Health] Gemini returned no candidates")
        except Exception as e:
            print(f"[Health] Gemini check failed: {e}")
            gemini_status = {"status": "offline", "latency_ms": 0}
        if not hasattr(health_cache, "gemini"):
            health_cache.gemini = {}
        health_cache.gemini["time"] = now
        health_cache.gemini["status"] = gemini_status

    return {"meta": meta_status, "groq": groq_status, "groq_gpt": groq_gpt_status, "gemini": gemini_status}


@app.get("/api/settings/quota")
def get_monthly_quota(current_user: AuthIdentity = Depends(require_admin), db: Session = Depends(get_db)):
    from services.permissions import can_access_settings
    if not can_access_settings(current_user.role):
        raise HTTPException(status_code=403, detail="Not authorized to access settings.")
    """Return the number of reports generated this month and estimated API usage."""
    current_month = datetime.now().strftime("%B")
    current_year = str(datetime.now().year)

    reports_this_month = db.query(Report).filter(
        Report.month == current_month,
        Report.year == current_year,
    ).count()

    # ~3 API calls per report (platform data + AI insight + benchmark)
    estimated_calls = reports_this_month * 3
    monthly_cap = 100

    return {
        "reports_generated": reports_this_month,
        "estimated_api_calls": estimated_calls,
        "monthly_cap": monthly_cap,
        "month": current_month,
        "year": current_year,
        "gemini_chat_calls": ai_chat.gemini_chat_calls,
        "gemini_model": "gemini-2.5-flash",
        "gemini_rpm_limit": 10,
        "gemini_tpm_limit": 250000,
        "gemini_rpd_limit": 1500,
    }


@app.get("/api/settings/supabase-usage")
def get_supabase_usage(current_user: AuthIdentity = Depends(require_admin)):
    from services.permissions import can_access_settings
    if not can_access_settings(current_user.role):
        raise HTTPException(status_code=403, detail="Not authorized to access settings.")

    mgmt_key = os.getenv("SUPABASE_MGMT_KEY")
    supabase_url = os.getenv("SUPABASE_URL")

    result = {
        "status": "offline",
        "plan": "Unknown",
        "project": "Unknown",
        "region": "Unknown",
        "db_size_mb": None,
        "tables": None,
        "total_rows": None,
        "connections": None,
    }

    if not mgmt_key:
        result["error"] = "SUPABASE_MGMT_KEY not set in .env"
        return result

    match = re.search(r"https?://([^.]+)\.supabase\.co", supabase_url or "")
    if not match:
        result["error"] = "Could not parse project ref from SUPABASE_URL"
        return result
    project_ref = match.group(1)

    headers = {"Authorization": f"Bearer {mgmt_key}"}

    # 1. Project info
    try:
        r = requests.get(
            f"https://api.supabase.com/v1/projects/{project_ref}",
            headers=headers, timeout=10,
        )
        if r.ok:
            data = r.json()
            result["status"] = "connected"
            result["project"] = data.get("name", project_ref)
            result["region"] = data.get("region", "Unknown")
    except Exception as e:
        result["error"] = f"Project info failed: {e}"
        return result

    # 2. Plan — from organization (project doesn't have it)
    org_slug = None
    try:
        r = requests.get(
            f"https://api.supabase.com/v1/projects/{project_ref}",
            headers=headers, timeout=10,
        )
        if r.ok:
            org_slug = r.json().get("organization_slug")
    except Exception:
        pass

    if org_slug:
        try:
            r = requests.get(
                f"https://api.supabase.com/v1/organizations/{org_slug}",
                headers=headers, timeout=10,
            )
            if r.ok:
                result["plan"] = r.json().get("plan", "Free")
        except Exception:
            pass

    # 3. Database size from Postgres directly
    from sqlalchemy import text
    try:
        db = next(get_db())
        r = db.execute(text("SELECT pg_database_size(current_database())"))
        sz = r.scalar()
        if sz:
            result["db_size_mb"] = round(sz / (1024 * 1024), 1)
        db.close()
    except Exception:
        pass

    # 4. Additional Postgres metrics (tables, rows, connections)
    from sqlalchemy import text
    try:
        db = next(get_db())
        r = db.execute(text("""
            SELECT COUNT(*) tables,
                   (SELECT SUM(n_live_tup) FROM pg_stat_user_tables) total_rows,
                   (SELECT COUNT(*) FROM pg_stat_activity) connections
            FROM pg_tables WHERE schemaname = 'public'
        """))
        row = r.fetchone()
        if row:
            result["tables"] = row[0]
            result["total_rows"] = row[1]
            result["connections"] = row[2]
        db.close()
    except Exception:
        pass

    return result


@app.post("/api/settings/ai-personality")
def update_ai_personality(req: PersonalityRequest, current_user: AuthIdentity = Depends(require_admin)):
    from services.permissions import can_access_settings
    if not can_access_settings(current_user.role):
        raise HTTPException(status_code=403, detail="Not authorized to access settings.")
    """Set the global AI report personality."""
    allowed = ["analytical", "creative", "executive"]
    if req.personality not in allowed:
        raise HTTPException(status_code=400, detail=f"Invalid personality. Choose from: {allowed}")
    set_config("ai_personality", req.personality)
    return {"success": True, "personality": req.personality}


@app.get("/api/settings/ai-personality")
def get_ai_personality(current_user: AuthIdentity = Depends(require_admin)):
    from services.permissions import can_access_settings
    if not can_access_settings(current_user.role):
        raise HTTPException(status_code=403, detail="Not authorized to access settings.")
    """Get the current AI report personality."""
    personality = get_config("ai_personality", "analytical")
    return {"personality": personality}


class YoutubeApiKeyRequest(BaseModel):
    youtube_api_key: str

@app.post("/api/settings/youtube-api-key")
def update_youtube_api_key(req: YoutubeApiKeyRequest, current_user: AuthIdentity = Depends(require_admin)):
    from services.permissions import can_access_settings
    if not can_access_settings(current_user.role):
        raise HTTPException(status_code=403, detail="Not authorized to access settings.")
    
    new_key = req.youtube_api_key.strip()
    if new_key == "********":
        return {"success": True, "message": "YouTube API Key unchanged."}
        
    set_config("youtube_api_key", new_key)
    return {"success": True, "message": "YouTube API Key updated."}

@app.get("/api/settings/youtube-api-key")
def get_youtube_api_key(current_user: AuthIdentity = Depends(require_admin)):
    from services.permissions import can_access_settings
    if not can_access_settings(current_user.role):
        raise HTTPException(status_code=403, detail="Not authorized to access settings.")
    key = get_config("youtube_api_key", "")
    # Mask the key for frontend security
    masked_key = "********" if key else ""
    return {"youtube_api_key": masked_key}


@app.post("/api/settings/change-password")
def change_admin_password(req: PasswordChangeRequest, db: Session = Depends(get_db)):
    """Change the admin user's password."""
    from auth import hash_password, verify_password

    admin = db.query(User).filter(User.role == "admin").first()
    if not admin:
        raise HTTPException(status_code=404, detail="Admin user not found.")

    if not verify_password(req.current_password, admin.hashed_pw):
        raise HTTPException(status_code=401, detail="Current password is incorrect.")

    admin.hashed_pw = hash_password(req.new_password)
    db.commit()
    return {"success": True, "message": "Password updated successfully."}




@app.get("/industry-news")
def get_industry_news_direct(industry: str, client_id: Optional[str] = None, db: Session = Depends(get_db)):
    """Direct route for industry news without prefix."""
    from routes import get_industry_news
    return get_industry_news(industry, client_id, db)



# --- 10. STARTUP ---
@app.on_event("startup")
def startup_event():
    from apscheduler.schedulers.background import BackgroundScheduler
    create_tables()
    seed_admin("report@canit.in", "canit#123", "Canit Team")
    
    # Start the background sync scheduler for Ad Performance and Organic Snapshots
    try:
        from services.snapshot_service import scheduled_organic_snapshot_sync
        from datetime import datetime as dt
        # Meta Ads: run immediately on boot + every 6 hours
        scheduler.add_job(scheduled_meta_ads_sync, 'interval', hours=6, next_run_time=dt.now())
        # Google Ads: run immediately on boot + every 6 hours
        scheduler.add_job(scheduled_google_ads_sync, 'interval', hours=6, next_run_time=dt.now())
        # Organic Analytics: once a week (every 7 days)
        scheduler.add_job(scheduled_organic_snapshot_sync, 'interval', days=7)
        # Social Media Monthly Reports: run every 6 hours
        scheduler.add_job(scheduled_social_reports_sync, 'interval', hours=6)
        scheduler.start()
        print("Social Media Reports Auto-Refresh Scheduler started (every 6 hours).")
        print("Meta & Google Ads Sync Schedulers started (running immediately on startup + every 6 hours).")
        print("Organic Analytics Snapshot Scheduler started (every 7 days).")
    except Exception as e:
        print("Failed to start scheduler:", e)
    
    # Auto-seed Client Access credentials for the 'canit' brand portal
    db = models.SessionLocal()
    try:
        # Check if Canit Sol has already been seeded before to avoid recreating it after deletion
        has_seeded = get_config("canit_sol_seeded", "false")
        
        if has_seeded != "true":
            # Find existing Canit client record, or create if not found
            canit_client = db.query(models.Client).filter(models.Client.name.like("%Canit%")).first()
            if not canit_client:
                canit_client = models.Client(
                    id="062b61aa-a2a4-4fad-be3c-40357f3c8cc2",
                    name="Canit Sol",
                    industry="Tech Solutions",
                    status="live"
                )
                db.add(canit_client)
                db.commit()
                db.refresh(canit_client)
                print("Created default Canit Sol client record during startup.")
            
            # Verify/create the ClientAccess login record for 'canit' username
            existing_access = db.query(models.ClientAccess).filter(models.ClientAccess.username == "canit").first()
            if not existing_access:
                new_access = models.ClientAccess(
                    id=str(uuid.uuid4()),
                    client_id=canit_client.id,
                    username="canit",
                    password_hash=hash_password("canit#123"),
                    is_active=True,
                    report_access_scope="client"
                )
                db.add(new_access)
                print(f"Seeded client access credentials: username 'canit', password 'canit#123'")
            else:
                # Sync the hashed password to match 'canit#123'
                existing_access.password_hash = hash_password("canit#123")
                existing_access.client_id = canit_client.id
                print(f"Synchronized client access credentials for 'canit'")
            db.commit()
            set_config("canit_sol_seeded", "true")
            print("Successfully recorded 'canit_sol_seeded' as true.")
        else:
            print("Canit Sol was already seeded; skipping auto-creation to respect deletion.")
    except Exception as e:
        print("Error seeding 'canit' client access:", e)
        db.rollback()
    finally:
        db.close()


if __name__ == "__main__":
    import uvicorn
    port = int(os.getenv("PORT", 8000))
    uvicorn.run("main:app", host="0.0.0.0", port=port, reload=False)