"""
AI Synopsis generator + AI chat interface for report data.
Uses Groq for synopsis, Gemini for chat.
"""
import os
import json
from typing import Optional
from groq import Groq
from google import genai
from google.genai import types
from dotenv import load_dotenv, find_dotenv
load_dotenv(find_dotenv(), override=True)

groq_client = Groq(api_key=os.environ.get("GROQ_API_KEY"))
GROQ_MODEL  = "qwen/qwen3.8-27b"

gemini_client = genai.Client(api_key=os.environ.get("GEMINI_API_KEY"))
GEMINI_MODEL = "gemini-2.5-flash"

# Simple counter for Gemini chat API calls (resets on server restart)
gemini_chat_calls = 0


def generate_synopsis(report_data: dict, instagram_data: dict, facebook_data: Optional[dict] = None) -> str:
    """
    Generate a 3-4 sentence AI written synopsis of the month's performance.
    Honest, insightful, written like a real marketing analyst.
    """
    month  = report_data.get("month", "")
    year   = report_data.get("year", "")
    client_name = report_data.get("client_name", "the client")

    fb = facebook_data or {}
    fb_section = ""
    if fb.get("status") == "success":
        fb_section = f"""
Facebook Data:
- Total posts: {fb.get('total_posts', 0)}
- Total reach: {fb.get('total_reach', 'N/A')}
- Total impressions: {fb.get('total_impressions', 'N/A')}
- Engagement rate: {fb.get('engagement_rate', 'N/A')}
- Total reactions: {fb.get('total_reactions', 0)}
- Total comments: {fb.get('total_comments', 0)}
- Total shares: {fb.get('total_shares', 0)}
- Followers: {fb.get('followers', 0)}
"""

    prompt = f"""You are a senior digital marketing analyst writing a monthly performance synopsis.

Client: {client_name}
Month: {month} {year}

Instagram Data:
- Total posts: {instagram_data.get('total_posts', 0)}
- Active posting days: {len(instagram_data.get('active_days', []))}
- Total reach: {instagram_data.get('total_reach', 'N/A')}
- Total impressions: {instagram_data.get('total_impressions', 'N/A')}
- Engagement rate: {instagram_data.get('engagement_rate', 'N/A')}
- Total likes: {instagram_data.get('total_likes', 0)}
- Total saves: {instagram_data.get('total_saves', 0)}
- Total comments: {instagram_data.get('total_comments', 0)}
- Followers: {instagram_data.get('followers', 0)}
- Content types used: {', '.join(instagram_data.get('content_types', []))}
- Top post: "{instagram_data.get('top_post', {}).get('caption', '')[:100]}"
- Weekly breakdown: {instagram_data.get('weekly_posts', [])}
{fb_section}
Write a 3-4 sentence professional synopsis covering all connected platforms. Be specific with numbers. Mention what worked well, what the posting consistency was like, and one forward-looking insight. 
Do NOT use bullet points. Write in flowing prose. Keep it under 80 words. Sound like a real analyst, not an AI."""

    try:
        res = groq_client.chat.completions.create(
            model=GROQ_MODEL,
            messages=[{"role": "user", "content": prompt}],
            temperature=0.7,
            max_tokens=200,
        )
        return res.choices[0].message.content.strip() if res.choices[0].message.content else ""
    except Exception as e:
        print(f"[WARN] Groq synopsis failed ({e}), falling back to Gemini...")
        try:
            response = gemini_client.models.generate_content(
                model=GEMINI_MODEL,
                contents=prompt
            )
            return response.text.strip() if response.text else ""
        except Exception as e2:
            print(f"[ERROR] Both Groq and Gemini synopsis failed: {e2}")
            return f"Overview for {client_name} covering {month} {year} across active social media channels."


def _format_posts_context(platform_data: dict) -> str:
    """Extract all posts (IG, FB, YouTube) with full metrics and URLs for the chatbot."""
    if not isinstance(platform_data, dict):
        return ""

    platforms = platform_data.get("platforms") or {}
    ig_posts = (platforms.get("instagram") or {}).get("posts") or platform_data.get("posts") or []
    fb_posts = (platforms.get("facebook") or {}).get("posts") or []
    yt_posts = (platforms.get("youtube") or {}).get("videos") or (platforms.get("youtube") or {}).get("posts") or []

    sections = []

    def _fmt_list(items, label):
        if not items:
            return
        lines = [f"### {label} ({len(items)} items):"]
        for idx, p in enumerate(items, 1):
            url = p.get("permalink") or p.get("url") or p.get("link") or "N/A"
            mtype = p.get("media_type") or p.get("type") or "POST"
            ts = str(p.get("timestamp") or p.get("published_at") or "")[:10]
            caption = (p.get("caption") or p.get("title") or "").replace("\n", " ").strip()[:500]
            reach = p.get("reach", 0)
            imp = p.get("impressions", p.get("views", 0))
            likes = p.get("likes", 0)
            comments = p.get("comments", 0)
            shares = p.get("shares", 0)
            saves = p.get("saves", 0)
            boosted = " [BOOSTED]" if p.get("is_boosted") else ""
            lines.append(
                f"{idx}. [{ts}] {mtype}{boosted} | Reach: {reach}, Imp: {imp}, Likes: {likes}, Comments: {comments}, Shares: {shares}, Saves: {saves} | URL: {url} | Caption: {caption}"
            )
        sections.append("\n".join(lines))

    _fmt_list(ig_posts, "Instagram Posts")
    _fmt_list(fb_posts, "Facebook Posts")
    _fmt_list(yt_posts, "YouTube Videos")

    return "\n\n".join(sections)


def _format_all_months_context(all_months_reports: list) -> str:
    """Build a compact post + URL index across all other stored months for this client."""
    if not all_months_reports:
        return ""
    lines = ["### OTHER STORED MONTHS (Posts & URLs):"]
    seen_urls = set()
    for rep in all_months_reports:
        m_label = f"{rep.get('month', '')} {rep.get('year', '')}".strip()
        raw = rep.get("ig_data") or {}
        if not isinstance(raw, dict):
            continue
        plats = raw.get("platforms") or {}
        ig_p = (plats.get("instagram") or {}).get("posts") or raw.get("posts") or []
        fb_p = (plats.get("facebook") or {}).get("posts") or []
        for pname, plist in [("IG", ig_p), ("FB", fb_p)]:
            for p in plist:
                url = p.get("permalink") or p.get("url") or ""
                if url and url in seen_urls:
                    continue
                if url:
                    seen_urls.add(url)
                ts = str(p.get("timestamp") or "")[:10]
                cap = (p.get("caption") or "").replace("\n", " ").strip()[:280]
                reach = p.get("reach", 0)
                likes = p.get("likes", 0)
                lines.append(f"- [{m_label} | {pname} {ts}] Reach:{reach} Likes:{likes} | URL: {url or 'N/A'} | {cap}")
    return "\n".join(lines) if len(lines) > 1 else ""


def chat_with_report(question: str, report_data: dict, platform_data: dict, history: list, context_str: Optional[str] = None, all_months_reports: Optional[list] = None) -> str:
    """
    Answer questions about the report data.
    history = list of {"role": "user"/"assistant", "content": "..."}
    """
    global gemini_chat_calls
    gemini_chat_calls += 1
    client_name = report_data.get("client_name", "the client")
    month = report_data.get("month", "")
    year  = report_data.get("year", "")

    posts_context = _format_posts_context(platform_data)
    other_months_context = _format_all_months_context(all_months_reports or [])

    system = f"""You are a senior social media strategist analyzing {client_name}'s {month} {year} report (with access to all stored months below).

{context_str if context_str else ""}

{posts_context if posts_context else ""}

{other_months_context if other_months_context else ""}

Use the data above to answer questions directly. Keep responses natural and conversational — avoid repeating the same structure every time. Match the tone and depth to what the user asked. If they ask a specific question, give a specific answer. If they ask for a broad analysis, give a structured breakdown. Always cite exact numbers and include the post URLs (permalinks) whenever referencing or listing posts."""

    contents = []
    for h in history[-6:]:
        role = "user" if h["role"] == "user" else "model"
        contents.append(types.Content(role=role, parts=[types.Part.from_text(text=h["content"])]))
    contents.append(types.Content(role="user", parts=[types.Part.from_text(text=question)]))

    answer = ""
    try:
        res = gemini_client.models.generate_content(
            model=GEMINI_MODEL,
            contents=contents,
            config=types.GenerateContentConfig(
                systemInstruction=system,
                temperature=0.6,
            ),
        )
        answer = res.text.strip() if res.text else ""
    except Exception as e:
        print(f"[WARN] Gemini chat failed ({e}), falling back to Groq...")

    if not answer:
        try:
            groq_msgs = [{"role": "system", "content": system}]
            for h in history[-6:]:
                groq_msgs.append({"role": "user" if h["role"] == "user" else "assistant", "content": h["content"]})
            groq_msgs.append({"role": "user", "content": question})
            groq_res = groq_client.chat.completions.create(
                model=GROQ_MODEL,
                messages=groq_msgs,
                temperature=0.6,
                max_tokens=1024,
            )
            answer = groq_res.choices[0].message.content.strip()
        except Exception as e2:
            print(f"[ERROR] Both Gemini and Groq chat failed: {e2}")

    return answer
