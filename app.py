# ─────────────────────────────────────────────────────────────────────────────
# SIGNALWATCH — app.py
# This is the backend brain of Signalwatch.
# It receives search queries, fetches data from multiple sources,
# scores and ranks the results, and uses AI to generate an intelligence briefing.
#
# How it all connects:
# 1. Browser (index.html) sends a search query to this file
# 2. This file fetches data from 11 sources simultaneously
# 3. Results are scored and ranked
# 4. Top results are sent to AI to generate a briefing + strategic questions
# 5. Everything is sent back to the browser as JSON
# ─────────────────────────────────────────────────────────────────────────────

# These lines import tools we need
# "from X import Y" means: from library X, get tool Y
# "import X" means: get the entire library X
from fastapi.responses import StreamingResponse # Tool for sending streaming responses (used for SSE)
from fastapi import FastAPI, Request # tool for creating the web server and handling requests
import asyncio  # NEW — needed for async SSE generator
from fastapi.middleware.cors import CORSMiddleware  # CORS allows browser to talk to server
from datetime import date, datetime, timedelta  # Tools for working with dates and times
import requests   # Tool for making HTTP requests to other websites
from curl_cffi import requests as curl_requests  # Same job as requests, but copies a real Chrome browser's connection behaviour, needed only for Bluesky since Cloudflare blocks Python's normal requests library specifically
import re         # Tool for finding patterns in text (regex)
import xml.etree.ElementTree as ET  # Tool for reading XML files (used for RSS feeds)
import os         # Tool for reading environment variables (our API keys)
import sys
sys.stdout.reconfigure(line_buffering=True)  # forces print() to flush immediately, so Render's logs actually show every line, not just what happens to flush naturally
from dotenv import load_dotenv
load_dotenv()  # Reads .env file into environment variables — local dev only. Render sets real env vars directly, so this line does nothing on Render, but is required for your laptop to see DATABASE_URL.

# Suppresses a cosmetic warning from the mcp library's internal Settings
# class (pydantic_settings), not from any of our own code. It fires
# because FastMCP's Settings model has a 'lifespan' field typed with a
# forward reference that never gets resolved. Harmless, does not affect
# behavior, just noisy in the Render logs.
import warnings
warnings.filterwarnings(
    "ignore",
    message=".*Field 'lifespan' has an incomplete definition.*"
)
import json       # Tool for reading and writing JSON data
# Import all payment functions from payments.py (same folder)
from payments import (
    setup_payment_tables,
    is_pro,
    mark_token_as_pro,
    get_pro_search_count,
    increment_pro_search_count,
    get_pro_lead_count,
    increment_pro_lead_count,
    create_razorpay_order,
    verify_webhook_signature,
    create_paypal_order,
    capture_paypal_order,
    verify_paypal_webhook,
    generate_promo_code,
    redeem_promo_code,
    create_razorpay_support_order,
    create_paypal_support_order,
    record_support_payment,
    ADMIN_SECRET
)

from analytics import (
    setup_analytics_table,
    cleanup_old_events,
    log_event,
    get_events,
    get_summary,
    delete_user_analytics,
    delete_all_analytics
)

# ── MCP SERVER WIRING ──────────────────────────────────────────────────────
# Import the MCP server object we defined in mcp_server.py
from mcp_server import mcp
import mcp_keys_db
import rate_limits_db
from semantic_search import rescue_dropped_results  # semantic retrieval — recovers relevant results keyword filtering drops
from insight_parser import parse_insight, parse_agent_angle, parse_competitor_list  # LangChain schema-validated parsing — first attempt before regex fallback
from boolean_search import parse_boolean_query, matches as boolean_matches, score as boolean_score, explain as boolean_explain  # real AND/OR/NOT/phrase parsing
import contextlib

# streamable_http_app() turns our FastMCP object into a mountable ASGI app.
# It has its OWN lifespan (startup/shutdown) that manages an internal
# "session manager" — this is what tracks in-progress tool calls.
# If we don't run this lifespan, tool calls break with a confusing error.
# Build the mountable ASGI app. This call has a side effect: it lazily
# creates mcp's internal session manager, which is why it must happen
# BEFORE the lifespan function below references mcp.session_manager.
mcp_app = mcp.streamable_http_app()

@contextlib.asynccontextmanager
async def lifespan(app: FastAPI):
    # mcp.session_manager.run() is the actual resource that needs to be
    # "on" for the whole life of the server. It is an attribute of the
    # FastMCP object (mcp), NOT of the mounted sub-app (mcp_app) — that
    # was the bug. Entering it here means: start it when FastAPI boots,
    # and cleanly stop it when FastAPI shuts down.
    async with mcp.session_manager.run():
        yield

# Create the FastAPI application object
# Think of this as turning on the server engine
# lifespan=lifespan wires in the MCP startup/shutdown we just defined
app = FastAPI(lifespan=lifespan)

# Mount the MCP app at /mcp. Every MCP protocol message will now be
# reachable at https://your-render-url.onrender.com/mcp
app.mount("/mcp", mcp_app)

# Allow browsers to talk to this server from different domains
# Without this, the browser would block requests from Vercel to Railway
# This is called CORS — Cross-Origin Resource Sharing
app.add_middleware(
    CORSMiddleware,

    # allow_origins lists every domain that is allowed to talk to this backend.
    # The browser checks this automatically before sending your search request.
    # If a domain is not on this list, the browser blocks the request entirely.
    # "*" means everyone — we are replacing that with only our actual domains.
    allow_origins=[
        "https://signalwatch.vercel.app",   # Vercel deployment (keep as fallback)
        "https://www.signalwatch.in",       # Your live domain WITH www
        "https://signalwatch.in",           # Your live domain WITHOUT www
        "http://localhost:5500",            # VS Code Live Server
        "http://127.0.0.1:5500",            # Same, different notation
    ],

    allow_methods=["GET", "POST", "DELETE", "OPTIONS"],  # DELETE added for the admin analytics erasure endpoints
    allow_headers=["*"],                        # Headers are fine to leave open
    allow_credentials=False,
    expose_headers=["*"],
)

# ─── API KEYS ────────────────────────────────────────────────────────────────
# os.getenv() reads environment variables — these are stored securely on Railway/render
# The second argument "" is the default value if the variable is not found
# Never hardcode real API keys in code — always use environment variables
OPENROUTER_API_KEY = os.getenv("OPENROUTER_API_KEY", "")
NEWS_API_KEY       = os.getenv("NEWS_API_KEY", "")
NEWSDATA_API_KEY   = os.getenv("NEWSDATA_API_KEY", "")
YOUTUBE_API_KEY    = os.getenv("YOUTUBE_API_KEY", "")
DATABASE_URL       = os.getenv("DATABASE_URL", "")
# Backup AI provider, only used when every OpenRouter free model has
# failed. Groq's free tier is generous (thousands of requests per day,
# per model) and stable, unlike Gemini's free tier which was so tight
# that even one or two calls could exhaust it. Get a free key from
# https://console.groq.com (no credit card needed) and add it to
# Render as GROQ_API_KEY.
GROQ_API_KEY       = os.getenv("GROQ_API_KEY", "")
# Firecrawl — used only inside signal_agent for editorial-quality
# mentions (proper news outlets, not just forums). Free tier is 1,000
# credits a month, resetting monthly, no card needed. A 5-result search
# costs about 1 credit, so this is genuinely usable at Signalwatch's
# current volume, but it is not unlimited. Deliberately NOT wired into
# the main 14-source pipeline, only into the background agent, which
# runs once per search now, to keep monthly usage well under the cap.
FIRECRAWL_API_KEY  = os.getenv("FIRECRAWL_API_KEY", "")

# Cerebras — second AI fallback, behind Groq. Free tier is 1 million
# tokens a day, resets daily, no card needed, OpenAI-compatible API.
# If OpenRouter's free models AND Groq both fail in the same request,
# this is the last line of defence before the briefing goes empty.
CEREBRAS_API_KEY   = os.getenv("CEREBRAS_API_KEY", "")

# Fourth AI provider, only tried if OpenRouter, Groq, AND Cerebras all
# fail for the same request. Mistral's free "Experiment" tier allows
# roughly 1 billion tokens a month, no credit card needed, on a
# completely separate quota from the other three providers. Get a free
# key from https://console.mistral.ai (sign up, then "API Keys" in the
# left menu) and add it to Render as MISTRAL_API_KEY.
MISTRAL_API_KEY    = os.getenv("MISTRAL_API_KEY", "")

# How many searches each person gets per day
DAILY_LIMIT = 3


# Google OAuth client ID — get this from console.cloud.google.com
# Create a project → Credentials → OAuth 2.0 Client ID → Web application
# Add your Vercel domain to "Authorised JavaScript origins"
GOOGLE_CLIENT_ID = os.getenv("GOOGLE_CLIENT_ID", "")

def verify_google_token(access_token_str):
    # The frontend switched from One Tap (ID tokens, JWTs) to the OAuth2
    # popup flow (access tokens) — this fixes incognito mode reliability.
    # Access tokens cannot be verified via tokeninfo?id_token=; instead we
    # call Google's userinfo endpoint directly with the access token.
    # Google validates the token for us when it returns profile data.
    try:
        res = requests.get(
            "https://www.googleapis.com/oauth2/v3/userinfo",
            headers={"Authorization": f"Bearer {access_token_str}"},
            timeout=8
        )
        if res.status_code != 200:
            print(f"Google userinfo failed: {res.status_code}")
            return None
        data = res.json()

        sub = data.get("sub")  # permanent unique Google user ID
        if not sub:
            return None

        email = data.get("email", "unknown")
        print(f"Google login: {email} (sub: {sub[:8]}...)")

        # Store this login in the database
        try:
            conn = get_db()
            if conn:
                cur = conn.cursor()
                cur.execute(
                    "INSERT INTO logins (email, google_sub) VALUES (%s, %s)",
                    (email, sub)
                )
                conn.commit()
                cur.close()
                conn.close()
        except Exception as db_err:
            print(f"Login log error: {db_err}")

        return f"g_{sub}"
    except Exception as e:
        print(f"Google token verify error: {e}")
        return None


# ─── DATABASE ────────────────────────────────────────────────────────────────
# We use PostgreSQL (a database) to track how many searches each browser has done today
# A database is like a spreadsheet that persists even when the server restarts
# Our table has 3 columns: token (who), search_date (when), count (how many)

def get_db():
    # Opens a connection to the database
    # A connection is like picking up a phone to call the database
    try:
        import psycopg2  # psycopg2 is the Python library for PostgreSQL
        conn = psycopg2.connect(DATABASE_URL, connect_timeout=5)
        return conn  # Return the open connection
    except Exception as e:
        print("DB connection error:", e)
        return None  # Return None if connection failed

def setup_db():
    # Creates the searches table if it does not already exist
    # Runs once when the server starts
    conn = get_db()
    if not conn:
        print("No DB — rate limiting will not work")
        return
    try:
        cur = conn.cursor()  # A cursor lets us run SQL commands
        # SQL command: CREATE TABLE IF NOT EXISTS
        # This creates a table but only if it does not already exist
        # PRIMARY KEY (token, search_date) means no two rows can have the same token+date
        cur.execute("""
            CREATE TABLE IF NOT EXISTS searches (
                token TEXT NOT NULL,
                search_date DATE NOT NULL,
                count INTEGER DEFAULT 0,
                PRIMARY KEY (token, search_date)
            )
        """)

        # Tracks which tokens have used their one free lead scan
        # Once a token appears here, they cannot use /find-leads again
        cur.execute("""
            CREATE TABLE IF NOT EXISTS lead_scans (
                token      TEXT PRIMARY KEY,
                used_at    TIMESTAMPTZ DEFAULT NOW()
            )
        """)
        # Stores every Google login so you can see who used your product
        # Query anytime from Render PostgreSQL console:
        # SELECT * FROM logins ORDER BY logged_in_at DESC;
        cur.execute("""
            CREATE TABLE IF NOT EXISTS logins (
                id          SERIAL PRIMARY KEY,
                email       TEXT NOT NULL,
                google_sub  TEXT NOT NULL,
                logged_in_at TIMESTAMPTZ DEFAULT NOW()
            )
        """)
        conn.commit()  # Save the changes
        cur.close()    # Close the cursor
        conn.close()   # Close the connection
        print("Database ready")
    except Exception as e:
        print("DB setup error:", e)

def get_count(token):
    # Asks the database: how many searches has this token done today?
    # Returns 0 if no record found (first search today)
    conn = get_db()
    if not conn:
        return 0
    try:
        cur = conn.cursor()
        # %s is a placeholder — psycopg2 fills it in safely to prevent injection attacks
        # CURRENT_DATE is today's date in the database's timezone
        cur.execute(
            "SELECT count FROM searches WHERE token = %s AND search_date = CURRENT_DATE",
            (token,)  # The comma makes this a tuple — required by psycopg2
        )
        row = cur.fetchone()  # Get one row from results
        cur.close()
        conn.close()
        return row[0] if row else 0  # Return the count, or 0 if no row found
    except Exception as e:
        print("DB get error:", e)
        return 0

def increment_count(token):
    # Adds 1 to the search count for this token today
    # If no record exists yet, creates one
    conn = get_db()
    if not conn:
        return 1
    try:
        cur = conn.cursor()
        # INSERT ... ON CONFLICT ... DO UPDATE is one smart SQL command
        # It means: try to insert a new row
        # If a row already exists for this token+date, just add 1 to the count instead
        # RETURNING count gives us back the new count value
        cur.execute("""
            INSERT INTO searches (token, search_date, count)
            VALUES (%s, CURRENT_DATE, 1)
            ON CONFLICT (token, search_date)
            DO UPDATE SET count = searches.count + 1
            RETURNING count
        """, (token,))
        count = cur.fetchone()[0]  # Get the returned count value
        conn.commit()
        cur.close()
        conn.close()
        return count
    except Exception as e:
        print("DB increment error:", e)
        return 1

# Run setup_db() once when the server starts
# This creates the table if it does not exist
setup_db()

# Creates pro_users, pro_searches, and promo_codes tables if they do not exist
setup_payment_tables()

# Creates the analytics_events table, and clears out anything already
# past the 90 day retention window in case the server was down for a while
setup_analytics_table()
cleanup_old_events()
mcp_keys_db.setup_mcp_tables()
rate_limits_db.setup_rate_limit_tables()

def try_consume_lead_allowance(token: str) -> bool:
    """
    Atomically checks and consumes the lead allowance in one DB round-trip.
    Returns True if the token was allowed (first use).
    Returns False if already used.
    """
    conn = get_db()
    if not conn:
        return True  # Fail open if DB is down
    try:
        cur = conn.cursor()
        cur.execute(
            """INSERT INTO lead_scans (token)
               VALUES (%s)
               ON CONFLICT (token) DO NOTHING""",
            (token,)
        )
        # rowcount == 1 means the row was inserted (first use)
        # rowcount == 0 means it already existed (already used)
        allowed = cur.rowcount == 1
        conn.commit()
        cur.close()
        conn.close()
        return allowed
    except Exception as e:
        print(f"try_consume_lead_allowance error: {e}")
        return True

def consume_lead_allowance(token: str):
    """
    Records that this token has used their lead scan.
    Uses INSERT ... ON CONFLICT DO NOTHING so calling twice is safe.
    """
    conn = get_db()
    if not conn:
        return
    try:
        cur = conn.cursor()
        cur.execute(
            """INSERT INTO lead_scans (token)
               VALUES (%s)
               ON CONFLICT (token) DO NOTHING""",
            (token,)
        )
        conn.commit()
        cur.close()
        conn.close()
    except Exception as e:
        print(f"consume_lead_allowance error: {e}")


# ─── DATA SOURCES ─────────────────────────────────────────────────────────────
# Each fetch_ function goes to one data source and returns a list of results
# Every result is a dictionary with these keys:
#   title:   the headline or text of the post/article/review
#   source:  which platform it came from (e.g. "reddit", "youtube")
#   url:     link to the original content
#   created: when it was published, as a Unix timestamp (seconds since 1970)
#            0 means we do not know the date


import time as _time
_reddit_cache = {}   # query -> (timestamp, results)

def fetch_reddit(query):
    """10-minute cache so one search can't hit Reddit four times."""
    hit = _reddit_cache.get(query)
    if hit and _time.time() - hit[0] < 600:
        return hit[1]
    results = _fetch_reddit_uncached(query)
    if results:                       # never cache failures
        _reddit_cache[query] = (_time.time(), results)
    return results

def _fetch_reddit_uncached(query):
    """
    Reddit via RSS — replaced JSON API (which 403s from Render datacenter IPs).
    Reddit's search.rss endpoint is served via CDN and not IP-blocked.
    Returns same dict format as before so nothing else needs changing.
    """
    results = []
    try:
        # Atom namespace — Reddit RSS uses the Atom feed standard
        # Every tag in the XML is prefixed with this namespace
        ATOM = "http://www.w3.org/2005/Atom"

        url = (
            f"https://www.reddit.com/search.rss"
            f"?q={requests.utils.quote(query)}"
            f"&sort=relevance&t=month&limit=100"
        )

        res = None
        for host in ("https://www.reddit.com", "https://old.reddit.com"):
            res = requests.get(
                url.replace("https://www.reddit.com", host),
                timeout=15,
                headers={"User-Agent": "signalwatch/1.0 (brand intelligence; contact wajidfarooqtemp@gmail.com)"}
            )
            if res.status_code == 200 and res.content:
                break
            print(f"Reddit RSS ({host}): status {res.status_code} {res.text[:80]!r}")

        if res.status_code == 429:
            print("Reddit RSS: rate limited")
            return []
        if res.status_code != 200:
            print(f"Reddit RSS: status {res.status_code}")
            return []
        if not res.content:
            print("Reddit RSS: empty response")
            return []

        root = ET.fromstring(res.content)
        cutoff = datetime.now() - timedelta(days=90)
        seen = set()

        # Atom feeds use <entry> not <item>
        for entry in root.iter(f"{{{ATOM}}}entry"):

            # Title is in <title> with Atom namespace
            title_el = entry.find(f"{{{ATOM}}}title")
            if title_el is None or not title_el.text:
                continue
            title = title_el.text.strip()
            if not title or title in seen:
                continue
            seen.add(title)

            # URL is in <link href="..."> — it's an attribute, not text
            link_el = entry.find(f"{{{ATOM}}}link")
            post_url = link_el.get("href", "") if link_el is not None else ""

            # Published date is in <updated> or <published>
            date_el = (
                entry.find(f"{{{ATOM}}}updated") or
                entry.find(f"{{{ATOM}}}published")
            )
            ts = 0
            if date_el is not None and date_el.text:
                try:
                    # Atom dates are ISO 8601: 2024-01-15T12:00:00+00:00
                    dt_str = date_el.text.strip()
                    # Remove timezone offset for naive comparison
                    dt_str = dt_str[:19]
                    dt = datetime.strptime(dt_str, "%Y-%m-%dT%H:%M:%S")
                    if dt < cutoff:
                        continue
                    ts = int(dt.timestamp())
                except Exception:
                    pass  # Keep post even if date parse fails

            results.append({
                "title":   title,
                "source":  "reddit",
                "url":     post_url,
                "created": ts
            })

        print(f"Reddit RSS: {len(results)} posts")
        return results

    except ET.ParseError as e:
        print(f"Reddit RSS: XML parse error: {e}")
        return []
    except Exception as e:
        print(f"Reddit RSS error: {e}")
        return []


def fetch_hackernews(query):
    # Searches HackerNews using their Algolia search API
    # HackerNews is where tech people discuss things early
    # No API key needed
    url = f"https://hn.algolia.com/api/v1/search?query={requests.utils.quote(query)}&tags=story&hitsPerPage=100"
    try:
        res = requests.get(url, timeout=10)
        data = res.json()
        cutoff = datetime.now() - timedelta(days=90)
        results = []

        for hit in data.get("hits", []):
            if not hit.get("title"):
                continue

            created = hit.get("created_at_i", 0)  # Unix timestamp

            if created and datetime.fromtimestamp(created) < cutoff:
                continue

            results.append({
                "title":   hit["title"],
                "source":  "hackernews",
                # If no URL provided, link to the HN discussion page instead
                "url":     hit.get("url") or f"https://news.ycombinator.com/item?id={hit.get('objectID', '')}",
                "created": created
            })

        return results
    except Exception as e:
        print("HackerNews error:", e)
        return []


def fetch_newsapi(query):
    # Fetches news articles from thousands of publications via NewsAPI
    # Requires a free API key from newsapi.org
    # We limit to the last 30 days and sort by publication date (newest first)
    from_date = (datetime.now() - timedelta(days=30)).strftime("%Y-%m-%d")
    url = f"https://newsapi.org/v2/everything?q={requests.utils.quote(query)}&pageSize=100&language=en&sortBy=publishedAt&from={from_date}&apiKey={NEWS_API_KEY}"
    try:
        res = requests.get(url, timeout=10)
        data = res.json()
        results = []

        for a in data.get("articles", []):
            if not a.get("title") or a["title"] == "[Removed]":
                continue

            # Convert the ISO date string to a Unix timestamp
            published = a.get("publishedAt", "")
            ts = 0
            if published:
                try:
                    dt = datetime.strptime(published, "%Y-%m-%dT%H:%M:%SZ")
                    ts = int(dt.timestamp())
                except:
                    pass  # If date parsing fails, keep ts as 0

            results.append({
                "title":   a["title"],
                "source":  "newsapi",
                "url":     a.get("url", ""),
                "created": ts
            })

        return results
    except Exception as e:
        print("NewsAPI error:", e)
        return []


def fetch_newsdata(query):
    # Fetches news from NewsData.io — a different news aggregator
    # Gives us broader international coverage
    # Requires a free API key from newsdata.io
    url = f"https://newsdata.io/api/1/news?apikey={NEWSDATA_API_KEY}&q={requests.utils.quote(query)}&language=en"
    try:
        res = requests.get(url, timeout=10)
        data = res.json()
        results = []

        for a in data.get("results", []):
            if not a.get("title"):
                continue
            results.append({
                "title":   a["title"],
                "source":  "newsdata",
                "url":     a.get("link", ""),
                "created": 0  # NewsData free tier does not always include dates
            })

        return results
    except Exception as e:
        print("NewsData error:", e)
        return []


def fetch_rss(query):
    """
    Reads RSS feeds from major news and industry outlets.
    
    Why RSS is your most reliable source:
    RSS is structured XML — it never blocks, never rate limits,
    needs no API key, and almost every news site offers it free.
    Expanding from 5 to 25 feeds significantly increases your signal count.
    
    How it works:
    We fetch each RSS feed, then check every article title for
    your search keywords. Only articles containing your keywords are kept.
    This keeps results relevant even from general news feeds.
    """
    feeds = [
        # ── UK news ──────────────────────────────────────────────────────────
        "https://feeds.bbci.co.uk/news/rss.xml",
        "https://feeds.bbci.co.uk/news/business/rss.xml",
        "https://feeds.bbci.co.uk/news/technology/rss.xml",
        "https://feeds.theguardian.com/theguardian/business/rss",
        "https://feeds.theguardian.com/theguardian/technology/rss",
        "https://feeds.theguardian.com/theguardian/money/rss",
        "https://feeds.skynews.com/feeds/rss/business.xml",
        "https://feeds.skynews.com/feeds/rss/technology.xml",
        "https://www.independent.co.uk/rss",

        # ── US news ───────────────────────────────────────────────────────────
        "https://rss.nytimes.com/services/xml/rss/nyt/Business.xml",
        "https://rss.nytimes.com/services/xml/rss/nyt/Technology.xml",
        "https://feeds.washingtonpost.com/rss/business",
        "https://feeds.washingtonpost.com/rss/technology",

        # ── International news ────────────────────────────────────────────────
        "https://www.aljazeera.com/xml/rss/all.xml",
        "https://news.google.com/rss/search?q=site:reuters.com+business",

        # ── Tech and industry ─────────────────────────────────────────────────
        # TechCrunch covers startup and tech brand news extensively
        "https://techcrunch.com/feed/",
        # The Verge covers consumer tech products and brands
        "https://www.theverge.com/rss/index.xml",
        # Wired covers tech culture and brand stories
        "https://www.wired.com/feed/rss",
        # Forbes covers business and brand stories
        "https://www.forbes.com/feeds/forbesrss/",

        # ── Business and consumer ─────────────────────────────────────────────
        "https://www.ft.com/?format=rss",
        "https://feeds.skynews.com/feeds/rss/world.xml",

        # ── Global coverage ───────────────────────────────────────────────────
        "https://rss.nytimes.com/services/xml/rss/nyt/HomePage.xml",
        "https://feeds.theguardian.com/theguardian/world/rss",
        "https://www.aljazeera.com/xml/rss/all.xml",
    ]

    # Remove any duplicate feeds that snuck in
    # dict.fromkeys preserves order while removing duplicates
    feeds = list(dict.fromkeys(feeds))

    results = []
    # Split query into individual keywords for matching
    # e.g. "nike complaints" → ["nike", "complaints"]
    keywords = query.lower().split()

    for feed_url in feeds:
        try:
            res = requests.get(
                feed_url,
                timeout=8,
                headers={"User-Agent": "signalwatch/1.0"}
            )
            if res.status_code != 200:
                continue

            # ET.fromstring() parses the XML — RSS is just structured XML
            root = ET.fromstring(res.content)

            for item in root.iter("item"):
                title_el = item.find("title")
                link_el  = item.find("link")

                if title_el is not None and title_el.text:
                    title = title_el.text.strip()
                    # Only include if at least one search keyword appears
                    if any(k in title.lower() for k in keywords):
                        link = link_el.text.strip() if link_el and link_el.text else ""
                        results.append({
                            "title":   title,
                            "source":  "rss",
                            "url":     link,
                            "created": 0
                        })

        except Exception as e:
            # One feed failing does not stop the others
            print(f"RSS error {feed_url[:40]}: {e}")
            continue

    print(f"RSS: {len(results)} articles across {len(feeds)} feeds")
    return results


def fetch_youtube(query):
    # Searches YouTube for recent videos matching the query
    # Requires a free YouTube Data API v3 key from Google Cloud Console
    # We fetch up to 4 pages of 50 results each = up to 200 videos
    published_after = (datetime.now() - timedelta(days=90)).strftime("%Y-%m-%dT%H:%M:%SZ")
    results = []
    seen = set()
    page_token = None

    for _ in range(4):  # Try up to 4 pages
        try:
            url = f"https://www.googleapis.com/youtube/v3/search?part=snippet&q={requests.utils.quote(query)}&type=video&maxResults=50&order=date&publishedAfter={published_after}&key={YOUTUBE_API_KEY}"
            if page_token:
                url += f"&pageToken={page_token}"  # Add page token for subsequent pages

            res = requests.get(url, timeout=10)
            data = res.json()

            for item in data.get("items", []):
                snippet = item.get("snippet", {})
                title = snippet.get("title", "")

                if not title or title in seen:
                    continue
                seen.add(title)

                # Convert YouTube's date format to Unix timestamp
                published = snippet.get("publishedAt", "")
                ts = 0
                if published:
                    try:
                        dt = datetime.strptime(published, "%Y-%m-%dT%H:%M:%SZ")
                        ts = int(dt.timestamp())
                    except:
                        pass

                results.append({
                    "title":   title,
                    "source":  "youtube",
                    "url":     f"https://youtube.com/watch?v={item['id']['videoId']}",
                    "created": ts
                })

            # Get the next page token — if None, there are no more pages
            page_token = data.get("nextPageToken")
            if not page_token:
                break

        except Exception as e:
            print("YouTube error:", e)
            break

    return results


def fetch_mastodon(query):
    # Searches Mastodon — an open-source social network
    # mastodon.social is the largest public instance
    # No API key needed for public search
    try:
        url = f"https://mastodon.social/api/v2/search?q={requests.utils.quote(query)}&type=statuses&limit=40&resolve=false"
        res = requests.get(url, timeout=8, headers={"User-Agent": "signalwatch/1.0"})
        data = res.json()
        results = []
        cutoff = datetime.now() - timedelta(days=90)

        for status in data.get("statuses", []):
            content = status.get("content", "")
            # Strip HTML tags — Mastodon content comes with HTML formatting
            # re.sub() replaces the pattern <...> with empty string ""
            content = re.sub(r'<[^>]+>', '', content).strip()

            if not content or len(content) < 20:
                continue

            created_at = status.get("created_at", "")
            ts = 0
            try:
                # Parse the timestamp — take first 19 characters to remove timezone info
                dt = datetime.strptime(created_at[:19], "%Y-%m-%dT%H:%M:%S")
                ts = int(dt.timestamp())
                if dt < cutoff:
                    continue
            except:
                pass

            results.append({
                "title":   content[:200],  # Limit to 200 characters
                "source":  "mastodon",
                "url":     status.get("url", ""),
                "created": ts
            })

        return results
    except Exception as e:
        print("Mastodon error:", e)
        return []

def fetch_bluesky(query):
    # Searches Bluesky (the AT Protocol network) for recent posts matching the query
    # Bluesky's public search API needs no login and no API key — it's free
    # Same pattern as fetch_mastodon: public social search, no auth required
    results = []
    try:
        url = (
            f"https://public.api.bsky.app/xrpc/app.bsky.feed.searchPosts"
            f"?q={requests.utils.quote(query)}&limit=100"
        )
        # curl_requests.get works almost identically to normal requests.get,
        # the one extra piece is impersonate="chrome120", which makes the
        # actual network handshake look like a real Chrome 120 browser,
        # not just the headers. This is what gets past Cloudflare's check.
        res = curl_requests.get(
            url,
            timeout=10,
            impersonate="chrome120",
            headers={
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
                "Accept": "application/json"
            }
        )

        if res.status_code == 403:
            print("Bluesky: still blocked (403) even with browser TLS fingerprint, skipping")
            return []

        if res.status_code != 200:
            print(f"Bluesky: status {res.status_code}")
            return []

        data = res.json()
        cutoff = datetime.now() - timedelta(days=90)

        for post in data.get("posts", []):
            record = post.get("record", {})
            text = record.get("text", "")

            if not text or len(text) < 10:
                continue

            # Build the public web link from the author's handle and post ID
            # A Bluesky post URI looks like: at://did:plc:xxxx/app.bsky.feed.post/xxxxxx
            # The last part after the final "/" is the post ID we need
            author  = post.get("author", {})
            handle  = author.get("handle", "")
            uri     = post.get("uri", "")
            post_id = uri.split("/")[-1] if uri else ""
            post_url = (
                f"https://bsky.app/profile/{handle}/post/{post_id}"
                if handle and post_id else ""
            )

            created_at = record.get("createdAt", "")
            ts = 0
            if created_at:
                try:
                    # Bluesky timestamps look like 2024-01-15T12:00:00.000Z
                    # First 19 characters strip milliseconds and timezone
                    dt = datetime.strptime(created_at[:19], "%Y-%m-%dT%H:%M:%S")
                    if dt < cutoff:
                        continue
                    ts = int(dt.timestamp())
                except Exception:
                    pass  # Keep the post even if the date fails to parse

            results.append({
                "title":   text[:200],  # Same 200 character cap as Mastodon
                "source":  "bluesky",
                "url":     post_url,
                "created": ts
            })

        print(f"Bluesky: {len(results)} posts")
        return results

    except Exception as e:
        print(f"Bluesky error: {e}")
        return []

def fetch_firecrawl(query):
    """
    Searches the live web via Firecrawl for editorial-quality mentions,
    proper news coverage from outlets like BBC, Reuters, or trade press,
    rather than just forums and social posts.

    COST NOTE — this now runs on every main search, not just inside
    Signal Agent, since editorial-quality mentions are one of
    Signalwatch's selling points. Free tier is 1,000 credits/month,
    resetting monthly, no card needed. A 5-result search costs roughly
    1 credit, so at limit=5 below, 1,000 searches uses the full monthly
    allowance. Check real usage anytime at https://firecrawl.dev/app —
    if you're getting close to the cap, lower "limit" below.
    """
    if not FIRECRAWL_API_KEY:
        print("Firecrawl: skipped, no FIRECRAWL_API_KEY set")
        return []

    results = []
    try:
        res = requests.post(
            "https://api.firecrawl.dev/v2/search",
            headers={
                "Authorization": f"Bearer {FIRECRAWL_API_KEY}",
                "Content-Type":  "application/json"
            },
            json={
                "query": query,
                "limit": 5  # Kept small on purpose — every result costs credits
            },
            timeout=20
        )

        if res.status_code != 200:
            print(f"Firecrawl: status {res.status_code}")
            return []

        data = res.json()
        search_data = data.get("data", [])
        if isinstance(search_data, dict):
            search_data = search_data.get("web", [])

        for item in search_data[:5]:
            title = item.get("title", "")
            url   = item.get("url", "")
            if not title:
                continue
            results.append({
                "title":   title,
                "source":  "firecrawl",
                "url":     url,
                "created": 0  # Firecrawl search results don't reliably include a date
            })

        print(f"Firecrawl: {len(results)} results")
        return results

    except Exception as e:
        print(f"Firecrawl error: {e}")
        return []

def fetch_trustpilot(query):
    # Fetches customer reviews from Trustpilot
    # Trustpilot is a major review platform — reviews are high-quality signal
    # because real customers write them after using a product or service
    # No API key needed — we read the public web page
    results = []

    try:
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
            "Accept-Language": "en-US,en;q=0.9"
        }

        # Step 1: Search for the business on Trustpilot
        search_url = f"https://www.trustpilot.com/api/categoriespages/search/businessunits?query={requests.utils.quote(query)}&language=en&perPage=5"
        search_res = requests.get(search_url, headers=headers, timeout=10)

        if search_res.status_code != 200:
            # Try scraping search page directly as fallback
            alt_url = f"https://www.trustpilot.com/search?query={requests.utils.quote(query)}"
            alt_res = requests.get(alt_url, headers=headers, timeout=10)
            profiles = re.findall(r'href="(/review/[a-zA-Z0-9._-]+)"', alt_res.text)
            if not profiles:
                print(f"Trustpilot: no results for '{query}'")
                return []
            profile_path = profiles[0]
        else:
            search_data = search_res.json()
            businesses = search_data.get("businessUnits", [])
            if not businesses:
                print(f"Trustpilot: no businesses found for '{query}'")
                return []
            profile_path = f"/review/{businesses[0].get('identifyingName', '')}"

        # Step 2: Fetch reviews from the company's Trustpilot page
        review_page_url = f"https://www.trustpilot.com{profile_path}?sort=recency"
        review_res = requests.get(review_page_url, headers=headers, timeout=10)

        # Trustpilot is built with Next.js which embeds all data in a JSON script tag
        # re.search() finds the first match of the pattern in the page HTML
        # re.DOTALL makes . match newline characters too
        match = re.search(
            r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>',
            review_res.text,
            re.DOTALL
        )

        if not match:
            print("Trustpilot: could not find review data")
            return []

        page_data = json.loads(match.group(1))
        page_props = page_data.get("props", {}).get("pageProps", {})
        reviews_list = page_props.get("reviews", []) or page_props.get("businessUnit", {}).get("reviews", []) or []

        if not reviews_list:
            # Fallback: find reviews using regex pattern matching
            review_matches = re.findall(r'"text":"([^"]{20,300})".*?"rating":(\d)', review_res.text)
            for text, rating in review_matches[:15]:
                results.append({
                    "title":   f"[{rating}★ Trustpilot] {text}",
                    "source":  "trustpilot",
                    "url":     f"https://www.trustpilot.com{profile_path}",
                    "created": 0
                })
            print(f"Trustpilot: {len(results)} reviews (fallback method)")
            return results

        cutoff = datetime.now() - timedelta(days=90)
        for review in reviews_list[:20]:
            title    = review.get("title", "")
            text     = review.get("text", "")
            rating   = review.get("rating", 0)
            date_str = review.get("dates", {}).get("publishedDate", "")

            full_text = f"{title}: {text[:150]}" if title and text else (title or text[:150])
            if not full_text or len(full_text) < 10:
                continue

            ts = 0
            if date_str:
                try:
                    dt = datetime.strptime(date_str[:10], "%Y-%m-%d")
                    if dt < cutoff:
                        continue
                    ts = int(dt.timestamp())
                except:
                    pass

            star_label = f"[{rating}★ Trustpilot] " if rating else "[Trustpilot] "
            results.append({
                "title":   f"{star_label}{full_text}",
                "source":  "trustpilot",
                "url":     f"https://www.trustpilot.com{profile_path}",
                "created": ts
            })

        print(f"Trustpilot: {len(results)} reviews found")
        return results

    except Exception as e:
        print(f"Trustpilot error: {e}")
        return []


def fetch_appstore(query):
    # Fetches customer reviews from Apple App Store
    # Uses Apple's iTunes search API to find the app
    # Then uses their customer review RSS feed for the actual reviews
    results = []

    try:
        # Search for the app — entity=software means apps only
        search_url = f"https://itunes.apple.com/search?term={requests.utils.quote(query)}&entity=software&limit=5&country=us"
        search_res = requests.get(search_url, timeout=10)
        search_data = search_res.json()

        if search_data.get("resultCount", 0) == 0:
            print(f"App Store: no apps found for '{query}'")
            return []

        app      = search_data["results"][0]
        app_id   = app.get("trackId")
        app_name = app.get("trackName", query)

        if not app_id:
            return []

        print(f"App Store: found '{app_name}' (ID: {app_id})")

        # Apple's review feed — try both JSON and XML formats
        # Format changed in 2024 — we try JSON first, fall back to XML
        review_url = f"https://itunes.apple.com/rss/customerreviews/page=1/id={app_id}/sortby=mostrecent/json"
        review_res = requests.get(review_url, timeout=10, headers={"User-Agent": "signalwatch/1.0"})

        if review_res.status_code != 200:
            print(f"App Store: review feed returned {review_res.status_code}")
            return []

        # Check what format we got back
        content_type = review_res.headers.get("content-type", "")

        if "json" in content_type or review_res.text.strip().startswith("{"):
            # JSON format
            try:
                review_data = review_res.json()
                entries = review_data.get("feed", {}).get("entry", [])

                # First entry is app info not a review — skip it
                for entry in entries[1:25]:
                    title   = entry.get("title", {}).get("label", "")
                    content = entry.get("content", {}).get("label", "")
                    rating  = entry.get("im:rating", {}).get("label", "")

                    full_text = f"{title}: {content[:150]}" if title else content[:150]
                    if not full_text or len(full_text) < 10:
                        continue

                    star_label = f"[{rating}★ App Store] " if rating else "[App Store] "
                    results.append({
                        "title":   f"{star_label}{full_text}",
                        "source":  "appstore",
                        "url":     f"https://apps.apple.com/app/id{app_id}",
                        "created": 0
                    })
            except Exception as e:
                print(f"App Store JSON parse error: {e}")

        else:
            # XML format — parse differently
            try:
                root = ET.fromstring(review_res.content)
                # Apple RSS namespace
                ns = {
                    "atom":  "http://www.w3.org/2005/Atom",
                    "im":    "http://itunes.apple.com/rss"
                }
                entries = root.findall("atom:entry", ns)

                for entry in entries[1:25]:  # Skip first — it is app info
                    title_el   = entry.find("atom:title", ns)
                    content_el = entry.find("atom:content", ns)
                    rating_el  = entry.find("im:rating", ns)

                    title   = title_el.text   if title_el   and title_el.text   else ""
                    content = content_el.text if content_el and content_el.text else ""
                    rating  = rating_el.text  if rating_el  and rating_el.text  else ""

                    full_text = f"{title}: {content[:150]}" if title else content[:150]
                    if not full_text or len(full_text) < 10:
                        continue

                    star_label = f"[{rating}★ App Store] " if rating else "[App Store] "
                    results.append({
                        "title":   f"{star_label}{full_text}",
                        "source":  "appstore",
                        "url":     f"https://apps.apple.com/app/id{app_id}",
                        "created": 0
                    })
            except Exception as e:
                print(f"App Store XML parse error: {e}")

        print(f"App Store: {len(results)} reviews for {app_name}")
        return results

    except Exception as e:
        print(f"App Store error: {e}")
        return []


def fetch_playstore(query):
    # Searches Google Play Store for apps matching the query
    # Then fetches recent customer reviews
    # Uses the google-play-scraper library (added to requirements.txt)
    results = []

    try:
        # Import inside function — if library is missing, only this function fails
        from google_play_scraper import search, reviews, Sort

        # Step 1: Search Play Store
        # n_hits=3 means return top 3 matching apps
        search_results = search(query, n_hits=3, lang="en", country="us")

        if not search_results:
            print(f"Play Store: no apps found for '{query}'")
            return []

        app    = search_results[0]
        app_id   = app.get("appId")   # Like "com.nike.snkrs"
        app_name = app.get("title", query)

        if not app_id:
            return []

        print(f"Play Store: found '{app_name}' (ID: {app_id})")

        # Step 2: Fetch recent reviews
        # Sort.NEWEST gets the most recent reviews first
        # The function returns a tuple: (list of reviews, continuation token)
        # We only need the list, so we use _ for the token we do not need
        review_list, _ = reviews(app_id, count=20, sort=Sort.NEWEST, lang="en", country="us")

        cutoff = datetime.now() - timedelta(days=90)

        for review in review_list:
            content     = review.get("content", "")
            score       = review.get("score", 0)    # 1 to 5 stars
            review_date = review.get("at")           # datetime object

            if not content or len(content) < 10:
                continue

            if review_date and review_date < cutoff:
                continue

            ts = int(review_date.timestamp()) if review_date else 0
            star_label = f"[{score}★ Play Store] " if score else "[Play Store] "

            results.append({
                "title":   f"{star_label}{content[:200]}",
                "source":  "playstore",
                "url":     f"https://play.google.com/store/apps/details?id={app_id}",
                "created": ts
            })

        print(f"Play Store: {len(results)} reviews for {app_name}")
        return results

    except ImportError:
        print("Play Store: google-play-scraper not installed")
        return []
    except Exception as e:
        print(f"Play Store error: {e}")
        return []

def fetch_google_news(query):
    # Google News provides a free RSS feed for any search query
    # This is different from the paid Google News API
    # No API key needed — it is a public RSS feed
    # Very reliable — Google indexes news from thousands of sources

    results = []
    try:
        # Google News RSS URL format
        # q= is the search query
        # hl=en means English language results
        # gl=US means United States edition
        # ceid=US:en is required by Google News RSS
        url = f"https://news.google.com/rss/search?q={requests.utils.quote(query)}&hl=en&gl=US&ceid=US:en"

        res = requests.get(
            url,
            timeout=10,
            headers={"User-Agent": "Mozilla/5.0 (compatible; signalwatch/1.0)"}
        )

        if res.status_code != 200:
            print(f"Google News: status {res.status_code}")
            return []

        # Parse the RSS XML
        root = ET.fromstring(res.content)

        # Google News RSS: channel > item > title + pubDate
        # Google News RSS already only contains recent articles.
        # We do not apply a hard cutoff — if date parsing fails for any reason,
        # we still include the article rather than silently dropping it.
        # The ts=0 default is safe — it just won't show on the timeline chart.

        for item in root.iter("item"):
            title_el = item.find("title")
            date_el  = item.find("pubDate")
            link_el  = item.find("link")

            if not title_el or not title_el.text:
                continue

            title = title_el.text.strip()
            ts = 0

            if date_el and date_el.text:
                try:
                    from email.utils import parsedate_to_datetime
                    dt = parsedate_to_datetime(date_el.text)
                    ts = int(dt.timestamp())
                    # Only filter if we're confident the article is genuinely old
                    # Use 90 days to match other sources, not 30
                    cutoff = datetime.now() - timedelta(days=90)
                    if dt.replace(tzinfo=None) < cutoff:
                        continue
                except Exception:
                    pass  # Date unclear — include the article anyway

            url_text = link_el.text if link_el and link_el.text else ""

            results.append({
                "title":   title,
                "source":  "googlenews",
                "url":     url_text,
                "created": ts
            })

        print(f"Google News: {len(results)} articles")
        return results

    except Exception as e:
        print(f"Google News error: {e}")
        return []
    
def fetch_bing_news(query):
    # Bing News RSS feed — free, no API key needed.
    # Different index than Google News so catches different articles.
    # Format: news.bing.com/news/search?q=query&format=rss
    results = []

    try:
        url = f"https://www.bing.com/news/search?q={requests.utils.quote(query)}&format=rss"

        res = requests.get(
            url,
            timeout=10,
            headers={
                "User-Agent": "Mozilla/5.0 (compatible; signalwatch/1.0)"
            }
        )

        if res.status_code != 200:
            print(f"Bing News raw: {res.text[:200]!r}")
            print(f"Bing News: status {res.status_code}")
            return []

        root = ET.fromstring(res.content)
        cutoff = datetime.now() - timedelta(days=30)

        for item in root.iter("item"):
            title_el = item.find("title")
            link_el  = item.find("link")
            date_el  = item.find("pubDate")

            if not title_el or not title_el.text:
                continue

            title = title_el.text.strip()

            ts = 0
            if date_el and date_el.text:
                try:
                    from email.utils import parsedate_to_datetime
                    dt = parsedate_to_datetime(date_el.text)
                    dt_naive = dt.replace(tzinfo=None)
                    if dt_naive < cutoff:
                        continue
                    ts = int(dt.timestamp())
                except:
                    pass

            link = link_el.text.strip() if link_el and link_el.text else ""

            results.append({
                "title":   title,
                "source":  "bingnews",
                "url":     link,
                "created": ts
            })

        print(f"Bing News: {len(results)} articles")
        return results

    except Exception as e:
        print(f"Bing News error: {e}")
        return []
    
def fetch_wikipedia(query):
    # Uses Wikipedia's search API to find context about the query topic
    # This gives background knowledge that helps the AI understand the topic
    # No API key needed
    results = []
    clean = re.sub(r'".*?"', '', query).lower()  # Remove quoted phrases from query
    stop = {"not", "or", "and", "the", "a", "is", "in", "of", "to", "complaints"}
    keywords = [w for w in clean.split() if w not in stop]
    search_term = " ".join(keywords[:3])  # Use first 3 keywords

    # If every word in the query was a stop word like "the" or "not",
    # search_term ends up empty. Sending an empty search to Wikipedia is
    # what sometimes causes the broken response, so we skip it entirely
    if not search_term.strip():
        return results

    url = f"https://en.wikipedia.org/w/api.php?action=opensearch&search={requests.utils.quote(search_term)}&limit=3&format=json"
    try:
        res = requests.get(
            url,
            timeout=8,
            # Wikipedia's API asks every caller to identify itself with a
            # User-Agent. Without one, they occasionally send back an
            # empty or non-JSON response, which is exactly what caused
            # the "Expecting value" error in your logs
            headers={"User-Agent": "signalwatch/1.0 (contact wajidfarooqtemp@gmail.com)"}
        )
        if not res.content or not res.content.strip():
            return results
        try:
            data = res.json()
        except ValueError:
            # Response wasn't valid JSON, fail quietly like any other
            # source having a bad day, instead of throwing an error
            return results
        # Wikipedia returns: [query, [titles], [descriptions], [urls]]
        for title, desc in zip(data[1], data[2]):
            if desc:
                results.append({
                    "title":   f"Wikipedia: {title} — {desc[:120]}",
                    "source":  "wikipedia",
                    "url":     f"https://en.wikipedia.org/wiki/{requests.utils.quote(title)}",
                    "created": 0
                })
    except Exception as e:
        print("Wikipedia error:", e)

    return results


# ─── AI ───────────────────────────────────────────────────────────────────────

def get_free_models():
    # Fetches free models but prioritises ones that are less likely to be rate-limited.
    # We shuffle the list so all models get used, not just the first few.
    import random
    try:
        res = requests.get(
            "https://openrouter.ai/api/v1/models",
            headers={"Authorization": f"Bearer {OPENROUTER_API_KEY}"},
            timeout=10
        )
        data = res.json()
        free_models = []

        for model in data.get("data", []):
            model_id    = model.get("id", "")
            pricing     = model.get("pricing", {})
            prompt_cost = float(pricing.get("prompt", "1") or "1")
            if ":free" in model_id or prompt_cost == 0:
                # Skip models that are consistently unreliable
                skip = ["owl-alpha", "laguna", "nemotron"]
                if any(s in model_id for s in skip):
                    continue
                # Skip models that aren't actually text chat models.
                # Your logs showed "google/lyria-3-pro-preview" and
                # "google/lyria-3-clip-preview" in the free list, both
                # returning 402 Payment Required every time. Lyria is a
                # music generation model, it was never able to answer a
                # text prompt, it just happened to get tagged as $0 cost.
                # Trying it wastes one of our limited retry attempts on
                # something guaranteed to fail
                non_chat = ["lyria", "whisper", "tts", "embed", "dall-e", "stable-diffusion", "clip"]
                if any(s in model_id for s in non_chat):
                    continue
                free_models.append(model_id)

        # Shuffle so we spread load across models rather than hammering
        # the same ones. We tried keeping a "preferred" list of known
        # reliable model names here, but OpenRouter's free catalog
        # renames and rotates its models within weeks, your own logs
        # showed a completely different set of models between two
        # searches seconds apart, so a hardcoded list goes stale almost
        # immediately and stops helping
        random.shuffle(free_models)

        print(f"Found {len(free_models)} free models")
        # CORRECTED: trying more models does NOT help, and actively
        # hurts. OpenRouter's free tier caps you at 50 requests per day
        # total (1,000/day if you've ever bought $10 credit), and every
        # 429 still counts against that same daily number. Trying 8+
        # models per call, multiplied by several calls per search, can
        # exhaust your entire day's allowance in one or two searches.
        # Once that happens, EVERY model 429s for the rest of the day,
        # regardless of how many you try. Fewer attempts per call
        # preserves more of the daily budget for the calls that matter
        # most (the main briefing), and lets the Groq/Cerebras/Mistral
        # fallback chain, each on its own separate quota, take over sooner.
        return free_models[:5]  # Try up to 5, then move to the fallback chain

    except Exception as e:
        print("Could not fetch model list:", e)
        return [
            "meta-llama/llama-3.1-8b-instruct:free",
            "meta-llama/llama-3.2-3b-instruct:free",
            "google/gemma-2-9b-it:free",
            "mistralai/mistral-7b-instruct:free",
            "qwen/qwen-2-7b-instruct:free",
        ]


def strip_markdown(text):
    text = re.sub(r'\*\*([^*]+)\*\*', r'\1', text)   # Remove **bold**
    text = re.sub(r'\*([^*]+)\*',     r'\1', text)   # Remove *italic*
    text = re.sub(r'#{1,6}\s',        '',    text)   # Remove ## headers
    text = re.sub(r'`([^`]+)`',       r'\1', text)   # Remove `code`
    text = re.sub(r'\n{3,}',         '\n\n', text)   # Collapse blank lines

    # Remove dashes used as list starters — these look AI-generated
    # The pattern ^\s*[-–—]\s* means: start of line, optional space,
    # a dash (hyphen, en dash, or em dash), optional space
    # We replace with empty string — removing the dash entirely
    text = re.sub(r'^\s*[-–—]\s+', '', text, flags=re.MULTILINE)

    # Remove standalone em dashes used as separators mid-sentence
    # Replace " — " with ": " which reads more naturally
    text = re.sub(r'\s+[–—]\s+', ': ', text)
        # Also catch em/en dashes with NO surrounding spaces, e.g. "risks—they're"
    # This is the closed-up dash style AI models default to, and it was
    # slipping straight through the spaced-dash rule above untouched.
    # Semicolon reads more naturally here than a colon for this tighter join.
    text = re.sub(r'(?<=\w)[–—](?=\w)', '; ', text)

    return text.strip()

def strip_agent_language(text: str) -> str:
    """
    Removes technical internal words from any text shown to the user.
    
    Why this exists:
    The AI sometimes uses words like "loop", "cycle", "investigation"
    even when told not to. Instead of fighting the AI with longer prompts,
    we clean the output after the fact. This is more reliable.
    
    We replace each banned word with a natural alternative.
    re.sub with re.IGNORECASE catches Loop, LOOP, loop — all variants.
    The \b markers mean "word boundary" — so "loop" matches but
    "loophole" does not. We only replace the whole word.
    """
    if not text:
        return text
    
    # Each tuple is (pattern_to_find, replacement)
    # \b = word boundary — prevents replacing parts of other words
    replacements = [
        (r'\bloop\s+\d+\b',       'Agent'),        # "loop 3" → "Agent"
        (r'\bLoop\s+\d+\b',       'Agent'),        # "Loop 3" → "Agent"  
        (r'\bcycle\s+\d+\b',      'Agent'),        # "cycle 2" → "Agent"
        (r'\biteration\s+\d+\b',  'Agent'),        # "iteration 1" → "Agent"
        (r'\bloop\b',             'phase'),         # standalone "loop" → "phase"
        (r'\binvestigation\b',    'analysis'),      # "investigation" → "analysis"
        (r'\bInvestigate\b',      'Analyse'),       # "Investigate" → "Analyse"
        (r'\bInvestigating\b',    'Analysing'),     # "Investigating" → "Analysing"
    ]
    
    for pattern, replacement in replacements:
        text = re.sub(pattern, replacement, text, flags=re.IGNORECASE)
    
    return text.strip()


# Tracks the last time Groq told us its quota was exhausted. Once that
# happens, there is no point asking again immediately, the quota
# resets on Groq's own clock, not ours. This avoids wasted time and
# repeated identical error logs.

GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "")
# Model names change often. Check aistudio.google.com for the current
# Flash model and set GEMINI_MODEL on Render rather than editing code.
GEMINI_MODEL   = os.getenv("GEMINI_MODEL", "gemini-2.5-flash")

def ai_call_gemini(prompt, max_tokens=600, label="ai_call"):
    """
    Primary AI provider: Google AI Studio free tier.
    Same contract as the other ai_call_* functions: returns text or None.
    """
    if not GEMINI_API_KEY:
        print(f"[{label}] Gemini skipped, no GEMINI_API_KEY set")
        return None

    if rate_limits_db.is_provider_blocked("gemini"):
        print(f"[{label}] Gemini skipped, still in cooldown")
        return None

    try:
        def _send(include_thinking):
            gen_config = {
                "maxOutputTokens": max(max_tokens, 800),
                "temperature": 0.4,
            }
            if include_thinking:
                gen_config["thinkingConfig"] = {"thinkingBudget": 0}
            return requests.post(
                f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent",
                headers={"x-goog-api-key": GEMINI_API_KEY, "Content-Type": "application/json"},
                json={
                    "contents": [{"parts": [{"text": prompt}]}],
                    "generationConfig": gen_config
                },
                timeout=30
            )

        res = _send(True)
        if res.status_code == 400:
            # Some models reject thinkingConfig. Retry once without it.
            print(f"[{label}] Gemini 400 with thinkingConfig, retrying without it")
            res = _send(False)

        if res.status_code == 429:
            # A per-day quota message means waiting 60s is pointless
            daily = "per day" in res.text.lower() or "perday" in res.text.lower()
            rate_limits_db.set_provider_blocked("gemini", 3600 if daily else 60)
            print(f"[{label}] Gemini rate limited ({'daily' if daily else 'per-minute'})")
            return None

        if res.status_code != 200:
            print(f"[{label}] Gemini status {res.status_code}: {res.text[:200]}")
            return None

        data = res.json()
        candidates = data.get("candidates", [])
        if not candidates:
            print(f"[{label}] Gemini returned no candidates: {str(data)[:200]}")
            return None

        parts = candidates[0].get("content", {}).get("parts", [])
        text = strip_markdown("".join(p.get("text", "") for p in parts).strip())

        if len(text) > 15:
            print(f"[{label}] Got a response from Gemini")
            return text
        print(f"[{label}] Gemini rejected, too short ({len(text)} chars), finishReason={candidates[0].get('finishReason')}")
        return None

    except Exception as e:
        print(f"[{label}] Gemini error: {e}")
        return None
def ai_call_groq(prompt, max_tokens=600, label="ai_call"):
    """
    Backup AI provider — only used when every single OpenRouter free
    model has already failed for this request.

    label is purely for the Render logs, so you can tell which part of
    Signalwatch (the briefing, Signal Agent, Competitor Intelligence)
    is the one actually reaching Groq on any given search.
    """
    if not GROQ_API_KEY:
        print(f"[{label}] Groq skipped — no GROQ_API_KEY set")
        return None

    if rate_limits_db.is_provider_blocked("groq"):
        print(f"[{label}] Groq skipped — still in cooldown from a recent rate limit")
        return None

    try:
        res = requests.post(
            "https://api.groq.com/openai/v1/chat/completions",
            headers={
                "Authorization": f"Bearer {GROQ_API_KEY}",
                "Content-Type": "application/json"
            },
            json={
                "model": "openai/gpt-oss-20b",
                "messages": [{"role": "user", "content": prompt}],
                # gpt-oss is a reasoning model. Low effort plus more room
                # stops it using all its tokens before writing an answer.
                "max_tokens": max(max_tokens, 1500),
                "reasoning_effort": "low"
            },
            timeout=30
        )

        if res.status_code == 429:
            rate_limits_db.set_provider_blocked("groq", 60)
            print(f"[{label}] Groq rate limited, pausing Groq for 60 seconds")
            return None

        if res.status_code != 200:
            print(f"[{label}] Groq returned status {res.status_code}")
            return None

        data = res.json()
        text = data["choices"][0]["message"]["content"] or ""
        text = strip_markdown(text.strip())

        if len(text) > 15:
            print(f"[{label}] Got a response from Groq")
            return text
        print(f"[{label}] Groq rejected — response too short ({len(text)} chars): {repr(text)}")
        return None

    except Exception as e:
        print(f"[{label}] Groq error: {e}")
        return None


def ai_call_cerebras(prompt, max_tokens=600, label="ai_call"):
    """
    Third AI provider — only reached if OpenRouter's free models AND
    Groq have both already failed for this request. Same OpenAI-style
    API shape as Groq, so this function stays deliberately similar to
    ai_call_groq. label works the same way, purely for Render logs.
    """
    if not CEREBRAS_API_KEY:
        print(f"[{label}] Cerebras skipped — no CEREBRAS_API_KEY set")
        return None

    if rate_limits_db.is_provider_blocked("cerebras"):
        print(f"[{label}] Cerebras skipped — still in cooldown from a recent rate limit")
        return None

    try:
        res = requests.post(
            "https://api.cerebras.ai/v1/chat/completions",
            headers={
                "Authorization": f"Bearer {CEREBRAS_API_KEY}",
                "Content-Type": "application/json"
            },
            json={
                # Cerebras's free model catalog changes without notice —
                # llama-3.3-70b had been quietly retired, which is why
                # you were seeing a 404. gpt-oss-120b is currently active
                # on both Cerebras and OpenRouter's free tiers. If this
                # ever 404s again, check console.cerebras.ai for the
                # current free model list and swap the name here.
                "model": "gpt-oss-120b",
                "messages": [{"role": "user", "content": prompt}],
                "max_tokens": max_tokens
            },
            timeout=30
        )

        if res.status_code == 429:
            rate_limits_db.set_provider_blocked("cerebras", 60)
            print(f"[{label}] Cerebras rate limited, pausing Cerebras for 60 seconds")
            return None

        if res.status_code == 404:
            print(f"[{label}] Cerebras: model not found (catalog likely changed) — check console.cerebras.ai for current model names")
            return None

        if res.status_code != 200:
            print(f"[{label}] Cerebras returned status {res.status_code}")
            return None

        data = res.json()
        text = data["choices"][0]["message"]["content"] or ""
        text = strip_markdown(text.strip())

        if len(text) > 15:
            print(f"[{label}] Got a response from Cerebras")
            return text
        print(f"[{label}] Cerebras rejected — response too short ({len(text)} chars): {repr(text)}")
        return None

    except Exception as e:
        print(f"[{label}] Cerebras error: {e}")
        return None


def ai_call_mistral(prompt, max_tokens=600, label="ai_call"):
    """
    Fourth AI provider — only reached if OpenRouter, Groq, AND Cerebras
    have all already failed for this request. Same shape as the other
    two backup functions on purpose.
    """
    if not MISTRAL_API_KEY:
        print(f"[{label}] Mistral skipped — no MISTRAL_API_KEY set")
        return None

    if rate_limits_db.is_provider_blocked("mistral"):
        print(f"[{label}] Mistral skipped — still in cooldown from a recent rate limit")
        return None

    try:
        res = requests.post(
            "https://api.mistral.ai/v1/chat/completions",
            headers={
                "Authorization": f"Bearer {MISTRAL_API_KEY}",
                "Content-Type": "application/json"
            },
            json={
                "model": "mistral-small-latest",
                "messages": [{"role": "user", "content": prompt}],
                "max_tokens": max_tokens
            },
            timeout=30
        )

        if res.status_code == 429:
            rate_limits_db.set_provider_blocked("mistral", 60)
            print(f"[{label}] Mistral rate limited, pausing Mistral for 60 seconds")
            return None

        if res.status_code != 200:
            print(f"[{label}] Mistral returned status {res.status_code}")
            return None

        data = res.json()
        text = data["choices"][0]["message"]["content"] or ""
        text = strip_markdown(text.strip())

        if len(text) > 15:
            print(f"[{label}] Got a response from Mistral")
            return text
        print(f"[{label}] Mistral rejected — response too short ({len(text)} chars): {repr(text)}")
        return None

    except Exception as e:
        print(f"[{label}] Mistral error: {e}")
        return None


def ai_call_openrouter(prompt, max_tokens=600, label="ai_call"):
    # label is purely for the Render logs. Every AI call in Signalwatch
    # used to print identical, unlabelled lines, which made it
    # impossible to tell whether a "429" you were looking at came from
    # the briefing, Signal Agent, or Competitor Intelligence. Now every
    # line is tagged, e.g. "[signal_agent_angle] Trying 8 models".
    models = get_free_models()
    print(f"[{label}] Trying {len(models)} OpenRouter models")

    for model in models:
        try:
            print(f"[{label}] Trying: {model}")
            res = requests.post(
                "https://openrouter.ai/api/v1/chat/completions",
                headers={
                    "Authorization":  f"Bearer {OPENROUTER_API_KEY}",
                    "Content-Type":   "application/json",
                    "HTTP-Referer":   "https://signalwatch-r6s8.onrender.com",
                    "X-Title":        "Signalwatch"
                },
                json={
                    "model":    model,
                    "messages": [{"role": "user", "content": prompt}],
                    "max_tokens": max_tokens
                },
                timeout=40
            )

            print(f"[{label}] Status {res.status_code} from {model}")

            # 429 = rate limited. OpenRouter sometimes sends a
            # Retry-After header telling us how long to wait. A short
            # value usually means a brief per-model traffic spike, worth
            # trying the next model. A long value almost always means
            # the day's 50 (or 1,000) request allowance is used up,
            # in which case trying more models just burns more of
            # tomorrow's quota for nothing — we stop immediately and
            # let the Groq/Cerebras/Mistral fallback chain take over.
            if res.status_code == 429:
                import time
                retry_after = res.headers.get("Retry-After")
                if retry_after:
                    try:
                        wait_secs = float(retry_after)
                    except ValueError:
                        wait_secs = 1
                    if wait_secs > 5:
                        print(f"[{label}] OpenRouter Retry-After={wait_secs}s — likely daily quota used up, skipping remaining models")
                        break
                    time.sleep(wait_secs)
                else:
                    time.sleep(1)
                continue

            if res.status_code in [502, 503]:
                continue

            if res.status_code == 400:
                continue

            if res.status_code == 401:
                print(f"[{label}] Bad OpenRouter API key — stopping")
                return None

            data = res.json()

            if "choices" not in data:
                continue

            content = data["choices"][0]["message"]["content"]
            if isinstance(content, list):
                text = " ".join(c.get("text", "") for c in content if c.get("type") == "text")
            else:
                text = content or ""

            text = strip_markdown(text.strip())

            if len(text) > 15:
                print(f"[{label}] Got response from {model}")
                return text
            else:
                print(f"[{label}] Rejected — response too short ({len(text)} chars): {repr(text)}")

        except Exception as e:
            print(f"[{label}] Error with {model}: {e}")
            continue

    print(f"[{label}] All OpenRouter models failed")

    return None

def ai_call(prompt, max_tokens=600, allow_backup_fallback=False, label="ai_call"):
    """
    Free providers in order of reliability. OpenRouter is last because its
    free pool is capped at roughly 50 requests a day and fails most of the time.
    allow_backup_fallback is kept so existing callers don't break.
    """
    for name, fn in (
        ("Gemini",   ai_call_gemini),
        ("Groq",     ai_call_groq),
        ("Mistral",  ai_call_mistral),
        ("Cerebras", ai_call_cerebras),
    ):
        result = fn(prompt, max_tokens, label=label)
        if result:
            return result
        print(f"[{label}] {name} gave nothing, trying next provider")

    return ai_call_openrouter(prompt, max_tokens, label=label)


# ─── SCORING AND RANKING ──────────────────────────────────────────────────────

def explain_score(title, keywords, phrases, score):
    # Generates a plain English explanation of why a result scored the way it did
    # This makes the ranking transparent and trustworthy
    reasons = []
    t = title.lower()

    for w in keywords:
        count = t.count(w.lower())
        if count == 1:
            reasons.append(f"contains '{w}'")
        elif count > 1:
            reasons.append(f"mentions '{w}' {count} times")

    # Check for the all-keywords-together bonus
    if len(keywords) > 1:
        if all(w.lower() in t for w in keywords):
            reasons.append("all search terms appear together")

    for p in phrases:
        if p.lower() in t:
            reasons.append(f"exact phrase: '{p}'")

    if not reasons:
        return ""

    return "Ranked high: " + ", ".join(reasons)


def score_post(text, keywords):
    # Calculates a relevance score for one result
    # +2 for each time a keyword appears in the title
    # +3 bonus if ALL keywords appear together in the same title
    t = text.lower()
    score = 0
    for w in keywords:
        count = t.count(w.lower())
        score += count * 2  # Each mention of a keyword adds 2 points
    if len(keywords) > 1:
        if sum(1 for w in keywords if w.lower() in t) == len(keywords):
            score += 3  # Bonus for having all keywords
    return score


def extract_keywords(query):
    # Splits the query into: keywords, excluded words, and exact phrases
    # Exact phrases are surrounded by "quotes"
    stop = {"not", "or", "and", "the", "a", "is", "in", "of", "to"}
    phrases = re.findall(r'"(.*?)"', query)        # Find "quoted phrases"
    clean   = re.sub(r'".*?"', '', query).lower()  # Remove phrases from query
    words   = [w for w in clean.split() if w not in stop]
    return words, phrases

def is_relevant_to_query(text: str, query: str) -> bool:
    """
    Checks whether a piece of AI generated text actually relates to
    what was searched for, by requiring at least one real keyword or
    exact phrase from the query to appear in it.

    Why this exists:
    OutputFixingParser's repair step (see insight_parser.py) only ever
    sees a model's broken JSON and the required schema, never the
    actual signal data. It fixes STRUCTURE, not TRUTH. Confirmed in
    production: a search for "NATO AND trump" produced a perfectly
    schema-valid briefing about Friday evening product launch
    engagement, something no NATO or Trump data could have produced.
    This catches that class of failure after the fact, since nothing
    upstream currently checks that a well-formed briefing is actually
    about the right thing.
    """
    if not text:
        return False
    keywords, phrases = extract_keywords(query)
    text_lower = text.lower()
    for kw in keywords:
        if kw in text_lower:
            return True
    for p in phrases:
        if p.lower() in text_lower:
            return True
    # No real keywords at all (e.g. query was only stop words) — can't
    # meaningfully check, so don't punish the briefing for it
    return not keywords and not phrases


def filter_and_rank(posts, query):
    # Filters and ranks all results using real boolean query logic:
    # AND, OR, NOT, parentheses for grouping, and quoted exact phrases.
    # This replaced an older approach that silently stripped the words
    # AND and OR out of the query as stop words, meaning parentheses
    # and OR groupings were never actually being enforced.
    tree = parse_boolean_query(query)
    results = []
    seen_titles = set()

    for post in posts:
        title = post["title"]
        if title in seen_titles:
            continue
        seen_titles.add(title)

        if not boolean_matches(tree, title):
            continue

        s = boolean_score(tree, title)
        if s == 0:
            continue

        results.append({
            "title":        title,
            "score":        s,
            "score_reason": boolean_explain(tree, title),
            "source":       post["source"],
            "url":          post.get("url", ""),
            "created":      post.get("created", 0)
        })

    results.sort(key=lambda x: x["score"], reverse=True)
    return results

def add_semantic_rescue(all_posts, ranked, query):
    """
    Runs after filter_and_rank() has already done its keyword-only pass.
    Looks at what got dropped, checks it for semantic relevance via
    Mistral embeddings, and appends anything genuinely close in meaning
    onto the ranked list, so generate_insight() and the results shown
    to the user both see it, not just what happened to share a word
    with the query.
    """
    ranked_titles = set(r["title"] for r in ranked)
    rescued = rescue_dropped_results(all_posts, ranked_titles, query)

    if rescued:
        print(f"Semantic rescue: recovered {len(rescued)} results keyword matching had dropped")

    return ranked + rescued

def _looks_non_english(text: str) -> bool:
    """
    A cheap heuristic that catches titles very unlikely to be English,
    without needing a full language detection library. Counts accented
    or extended Latin characters, common in Portuguese, Spanish,
    French, German titles, the exact languages CrossRef and Semantic
    Scholar have been returning for queries that have nothing to do
    with them. A couple of accented characters is normal even in
    English text, a name, a loanword. A title full of them is not.
    """
    if not text:
        return False
    accented = re.findall(r'[àáâãäåèéêëìíîïòóôõöùúûüçñÀÁÂÃÄÅÈÉÊËÌÍÎÏÒÓÔÕÖÙÚÛÜÇÑ]', text)
    return len(accented) >= 3


def filter_agent_findings(findings: list, search_query: str) -> list:
    """
    A stricter relevance pass for background agent findings, run on top
    of whatever scoring each specialist already did.

    Why this exists:
    Signal Agent already runs its results through filter_and_rank.
    Context Agent never did, it took whatever Semantic Scholar and
    CrossRef returned and showed all of it. CrossRef's full-text search
    is loose enough that a query like "does Nas.com run an affiliate
    program" matched an unrelated online casino paper on the word
    "affiliate" alone. A single generic keyword hit is weak evidence
    for an academic paper in a way it usually isn't for a Reddit post
    or a news headline naming the actual brand, so scholar sourced
    findings need a higher bar to be shown at all.
    """
    keywords, phrases = extract_keywords(search_query)
    kept = []

    for f in findings:
        title = f.get("title", "")
        if not title:
            continue

        # Drop titles that are very unlikely to be English, regardless
        # of source, a Portuguese academic abstract has zero value to
        # someone reading an English brand intelligence briefing
        if _looks_non_english(title):
            continue

        score = score_post(title, keywords)
        if phrases:
            for p in phrases:
                if p.lower() in title.lower():
                    score += 5

        if score == 0:
            continue

        # Academic sources need more than one weak keyword hit.
        # A single generic word like "affiliate" or "program" matching
        # somewhere in a paper's title is not real relevance
        if f.get("source") == "scholar" and score < 4:
            continue

        kept.append(f)

    return kept


# ─── WORD FREQUENCIES ─────────────────────────────────────────────────────────

def get_word_frequencies(results):
    # Counts how often each word appears across all result titles
    # Used to build the word cloud showing dominant themes
    stop_words = {
        "the","a","an","and","or","but","in","on","at","to","for","of","with",
        "is","it","its","this","that","was","are","be","been","have","has","had",
        "not","from","by","as","i","my","we","you","he","she","they","their",
        "our","your","his","her","which","who","what","how","when","where","why",
        "will","would","could","should","may","might","can","do","did","does",
        "about","after","before","more","also","just","than","then","so","if",
        "up","out","all","new","one","two","time","get","got","us","me","him",
        "them","been","into","over","after","under","re","via","per","vs"
    }
    freq = {}
    for r in results:
        # \b[a-zA-Z]{4,}\b matches whole words of 4+ letters
        words = re.findall(r'\b[a-zA-Z]{4,}\b', r["title"].lower())
        for w in words:
            if w not in stop_words:
                freq[w] = freq.get(w, 0) + 1

        # Sort by frequency, most common first
    sorted_freq = sorted(freq.items(), key=lambda x: x[1], reverse=True)
    return [{"word": w, "count": c} for w, c in sorted_freq[:40]]

def build_mentions_timeline(results):
    """
    Aggregates every ranked result, not just the top 20 sent to the
    browser for the results list, into mention counts per calendar
    week per source. This is what the frontend chart actually reads
    for its weekly line chart, so it reflects the true spread of the
    search window instead of whatever happened to land in the top 20
    by keyword score.

    Only results with a real created timestamp are counted. Several
    sources never provide one at all, and a few are capped by their
    own API to a shorter window than 90 days, those results are
    simply not part of the chart, nothing is guessed or invented to
    fill the gap.
    """
    week_seconds = 7 * 24 * 60 * 60
    buckets = {}
    for r in results:
        ts = r.get("created", 0)
        if not ts:
            continue
        week_start = (ts // week_seconds) * week_seconds
        if week_start not in buckets:
            buckets[week_start] = {}
        source = r.get("source", "unknown")
        buckets[week_start][source] = buckets[week_start].get(source, 0) + 1

    weeks = sorted(buckets.keys())
    return [{"week_start": w, "counts": buckets[w]} for w in weeks]

def extract_briefing_and_questions(raw_text):
    # ── What this does ───────────────────────────────────────────────────────
    # Extracts briefing and questions from whatever the AI returned.
    # The AI sometimes returns clean JSON, sometimes JSON with code fences,
    # sometimes broken JSON. This function handles every case.
    # Returns (briefing_string, questions_list) in all cases.
    # ─────────────────────────────────────────────────────────────────────────
    print(f"AI raw response (first 200 chars): {repr(raw_text[:200])}")

    briefing  = ""
    action    = ""
    questions = []

    if not raw_text:
        return briefing, action, questions

    # Step 1: Aggressively remove all markdown formatting
    clean = raw_text.strip()
    # If the model reasoned before returning JSON, discard everything before the first {
    brace = clean.find('{')
    if brace > 0:
        clean = clean[brace:]
    clean = re.sub(r'```[a-zA-Z]*\n?', '', clean)  # Remove opening ```json or ```
    clean = re.sub(r'```',             '', clean)   # Remove any remaining ```
    clean = re.sub(r'^\s*`+\s*',      '', clean)   # Remove leading backticks
    clean = re.sub(r'\s*`+\s*$',      '', clean)   # Remove trailing backticks
    clean = clean.strip()

    # Step 2: Try to find and parse a JSON object anywhere in the text
    # Sometimes the AI puts text before or after the JSON
    json_match = re.search(r'\{[\s\S]*\}', clean)

    if json_match:
        try:
            parsed    = json.loads(json_match.group())
            briefing  = parsed.get("briefing",  "")
            # If the model snuck reasoning into the briefing value, take only the last 2 sentences
            # Reasoning always appears first — the actual briefing is at the end
            if len(briefing) > 400:
                sentences = [s.strip() for s in re.split(r'(?<=[.!?])\s+', briefing) if s.strip()]
                briefing = ' '.join(sentences[:2]) if len(sentences) >= 2 else sentences[0] if sentences else briefing
            action    = parsed.get("action",    "")
            # Same guard — take last sentence if model padded the action
            if len(action) > 300:
                sentences = [s.strip() for s in re.split(r'(?<=[.!?])\s+', action) if s.strip()]
                action = sentences[-1] if sentences else action
            questions = parsed.get("questions", [])

            # Clean internal algorithm labels from question reasons
            # Users should see strategic language, not technical labels
            cleaned_questions = []
            for q in questions:
                if isinstance(q, dict):
                    reason = q.get("reason", "")
                    # Remove co-occurrence labels like "[price, switching]"
                    reason = re.sub(r'Co-occurrence of \[[^\]]+\]', '', reason)
                    reason = re.sub(r'\[[^\]]+\]', '', reason)
                    reason = re.sub(r'co-occur\w*', '', reason, flags=re.IGNORECASE)
                    reason = re.sub(r'\s+', ' ', reason).strip()
                    cleaned_questions.append({
                        "question": q.get("question", ""),
                        "reason": reason
                    })
                else:
                    cleaned_questions.append(q)
            questions = cleaned_questions

            # Clean the briefing of any remaining markdown
            briefing = re.sub(r'\*\*([^*]+)\*\*', r'\1', briefing)
            briefing = re.sub(r'\*([^*]+)\*',     r'\1', briefing)
            briefing = re.sub(r'`([^`]+)`',       r'\1', briefing)
            briefing = briefing.strip()

            return briefing, action, questions
        except json.JSONDecodeError:
            pass

    # Step 3: JSON parsing failed — extract briefing text directly
    # Look for text after "briefing": or just use the whole cleaned text
    briefing_match = re.search(r'"briefing"\s*:\s*"(.*?)"(?:\s*,|\s*\})', clean, re.DOTALL)
    if briefing_match:
        briefing = briefing_match.group(1)
        # Unescape JSON string escapes
        briefing = briefing.replace('\\"', '"').replace('\\n', ' ').replace('\\\\', '\\')
    else:
        # Last resort — but strip any question/action sections first
        # The AI sometimes returns a flat text with "Briefing:", "Action:", "Questions:"
        if not clean.startswith('{') and not clean.startswith('"briefing"'):
            # Try to extract just the briefing section if the AI used labels
            labelled = re.search(
                r'(?:briefing|summary)[:\s]+(.+?)(?:action|questions|$)',
                clean, re.IGNORECASE | re.DOTALL
            )
            if labelled:
                briefing = labelled.group(1).strip()
            else:
                # Take only the first 2 sentences — questions always come after
                sentences = [s.strip() for s in re.split(r'(?<=[.!?])\s+', clean) if s.strip()]
                briefing = ' '.join(sentences[:2]) if sentences else clean
        else:
            # Strip the JSON structure and take just the text content
            briefing = re.sub(r'[{}":\[\]]', ' ', clean)
            briefing = re.sub(r'briefing|questions|question|reason', '', briefing)
            briefing = re.sub(r'\s+', ' ', briefing).strip()

    # Clean any remaining markdown from briefing
    briefing = re.sub(r'\*\*([^*]+)\*\*', r'\1', briefing)
    briefing = re.sub(r'\*([^*]+)\*',     r'\1', briefing)
    briefing = briefing.strip()

    return briefing, action, questions

def sanitise_briefing_output(text: str) -> str:
    """
    Final safety net against leaked AI reasoning text.

    Some models "think out loud" before producing JSON — phrases like
    "The user wants a JSON with..." or "Let's parse the signals..."
    sometimes survive extraction if the model's reasoning itself looks
    similar enough to valid prose. This catches and strips that pattern
    so it can never reach the user, regardless of which code path
    produced the briefing.
    """
    if not text:
        return text

    # Reasoning almost always starts with these — first-person or
    # meta-commentary about the task itself, never a real briefing
    leak_starts = [
        r'^the user wants',
        r'^first,?\s*let\'?s',
        r'^i need to',
        r'^i\'?ll\s',
        r'^let me\s',
        r'^okay,?\s',
        r'^so,?\s+let\'?s',
        r'^looking at (the|this)',
        r'^to (answer|analyse|analyze)',
        # Added after a real leak slipped through — the model started
        # its reasoning with a phrase none of the patterns above caught
        r'^we need to',
        r'^we must',
        r'^we have to',
        r'^let\'?s (craft|write|draft|produce)',
        r'^\d+\s*to\s*\d+\s*sentences',  # catches "2 to 3 sentences..." — the model echoing its own instructions back instead of following them
    ]
    for pattern in leak_starts:
        if re.match(pattern, text.strip(), re.IGNORECASE):
            return ""  # Discard entirely — caller must fall back

    # Extra safety net: a real briefing, action, or 2-sentence summary is
    # always short. If a model's reasoning leaks through, it tends to be a
    # long paragraph working through the problem out loud, even if it
    # doesn't happen to start with one of the phrases above. Anything
    # this long is almost certainly leaked thinking, not a real answer
    if len(text) > 500:
        return ""

    return text

# ─── PATTERN LIBRARY ─────────────────────────────────────────────────────────
# 15 documented patterns from real brand intelligence cases.
# Each pattern uses THEME-BASED detection — looking for groups of related
# concepts rather than exact words. This makes detection much more robust.
#
# How scoring works:
# Each pattern has multiple signal GROUPS.
# A group fires if ANY word in that group appears in the results.
# Pattern fires if at least 2 groups fire.
# This catches "consuming content" and "watching" and "streaming" as the same theme.

# ─── INSIGHT GENERATION ───────────────────────────────────────────────────────
#
# Architecture:
# Step 1 — Co-occurrence detection (algorithm, no AI)
#           Finds results where multiple significant concepts appear together.
#           This is what a human analyst actually does: spots the result that
#           mentions BOTH "price" AND "switching" in the same sentence.
#           Co-occurrence is real signal. Word frequency across all results is noise.
#
# Step 2 — Blind spot detection (algorithm, no AI)
#           Finds what customers are asking that the brand has not answered.
#           Finds complaint clusters with no visible brand response.
#           This is the USP: not what everyone knows, but what was ignored.
#
# Step 3 — AI briefing (uses OpenRouter)
#           Reads the co-occurrence clusters and blind spots.
#           Writes a specific, non-generic briefing.
#           Generates questions based on what the algorithm actually found.
#           AI is given the algorithm output as context — not raw titles.
#           This makes AI output specific rather than generic.

# ── CONCEPT GROUPS ──────────────────────────────────────────────────────────
# These are the building blocks of co-occurrence detection.
# Each group is a cluster of semantically related words.
# When a single result contains words from TWO different groups,
# that is a meaningful signal worth surfacing.

# ─── QUERY SANITISATION ───────────────────────────────────────────────────────
# This function runs on every search query before it touches any fetcher.
# It removes characters that could be used to attack your scrapers or
# inject content into responses.
#
# Think of it like a security guard at the door —
# it checks what comes in before letting it through.

def sanitise_query(query: str) -> str:
    """
    Cleans a search query by removing dangerous characters.

    What we remove and why:
    - Null bytes (\x00): used to confuse parsers, never in real searches
    - HTML tags (<script>, <img> etc): prevent XSS if query appears in a response
    - Shell characters (`, $, |, ;): prevent command injection if query reaches a shell
    - Excess length: no real brand query needs more than 200 characters

    What we keep:
    - Letters, numbers, spaces — obviously
    - Hyphens and apostrophes — brand names like "L'Oreal", "Coca-Cola"
    - Quotes — your users use "exact phrase" syntax which is legitimate
    - Question marks, exclamation marks — legitimate in queries
    """

    if not query:
        return ""

    # Step 1: Remove null bytes — these are never in legitimate queries
    # A null byte is a special character (value zero) used to trick parsers
    query = query.replace('\x00', '')

    # Step 2: Remove HTML tags using regex
    # re.sub replaces anything matching the pattern with ""
    # The pattern <[^>]*> means: a < followed by anything, followed by >
    query = re.sub(r'<[^>]*>', '', query)

    # Step 3: Remove shell injection characters
    # These characters have special meaning in command lines
    # If your query ever reaches a shell command (it shouldn't but defence in depth),
    # these prevent it being used maliciously
    for char in ['`', '$', '|', ';', '\\']:
        query = query.replace(char, '')

    # Step 4: Limit length to 200 characters
    # Slicing a string in Python: string[:200] means "first 200 characters"
    query = query[:200]

    # Step 5: Remove leading and trailing spaces
    return query.strip()

CONCEPT_GROUPS = {
    "switching":    ["switched", "switching", "left", "moved", "replaced",
                     "cancelled", "quit", "abandoned", "dropped", "chose instead"],
    "price":        ["price", "expensive", "cheap", "cost", "afford", "overpriced",
                     "value", "worth", "budget", "pricing", "pay", "hike"],
    "quality":      ["quality", "broken", "defective", "poor", "excellent",
                     "durable", "lasts", "falls apart", "best", "worst"],
    "emotion":      ["love", "hate", "frustrated", "disappointed", "angry",
                     "happy", "satisfied", "obsessed", "annoyed", "disgusted"],
    "comparison":   ["vs", "versus", "compared", "better than", "worse than",
                     "beats", "unlike", "over", "instead of", "rather than"],
    "service":      ["customer service", "support", "helpline", "waiting",
                     "ignored", "no response", "useless", "helpful", "agent"],
    "trust":        ["trust", "honest", "misleading", "fake", "lied",
                     "transparent", "hiding", "greenwashing", "authentic"],
    "innovation":   ["new", "feature", "update", "wish", "want", "need",
                     "missing", "would be better", "should add", "idea"],
    "crisis":       ["boycott", "cancel", "scandal", "outrageous", "unacceptable",
                     "disgusting", "exposed", "shame", "never again"],
    "context":      ["while", "during", "with", "alongside", "watching",
                     "eating", "commute", "morning", "evening", "gym", "travel"],
    "recommend":    ["recommend", "told", "shared", "showed", "convinced",
                     "suggested", "mentioned to", "forwarded"],
    "question":     ["which", "should i", "help me", "thinking of", "advice",
                     "anyone used", "thoughts on", "is it worth", "deciding"],
}


def find_cooccurrences(results):
    # ── What this does ───────────────────────────────────────────────────────
    # Scans each individual result title for words from multiple concept groups.
    # When a single title contains words from 2+ different groups,
    # that title is a meaningful co-occurrence signal.
    #
    # Example:
    # "Switched from Nokia to Samsung after price hike"
    # → hits "switching" group AND "price" group in the SAME title
    # → this is real signal: price drove a switching decision
    #
    # Compare to old approach:
    # "switching" appears in title 4, "price" appears in title 12
    # → old system would call this a pattern
    # → this system would NOT because they are different results
    # ─────────────────────────────────────────────────────────────────────────

    cooccurrences = []  # List of meaningful individual results with their concept labels

    for r in results:
        text = r["title"].lower()
        hit_groups = []

        for group_name, words in CONCEPT_GROUPS.items():
            # Check if any word from this concept group appears in this title
            if any(w in text for w in words):
                hit_groups.append(group_name)

        # Only flag results that hit 2 or more concept groups
        # Single-concept results are not interesting
        if len(hit_groups) >= 2:
            cooccurrences.append({
                "title":    r["title"],
                "url":      r.get("url", ""),
                "source":   r["source"],
                "concepts": hit_groups,  # Which concept groups appeared together
                "richness": len(hit_groups)  # More concepts = richer signal
            })

    # Sort by richness — results with most concept groups first
    cooccurrences.sort(key=lambda x: x["richness"], reverse=True)
    return cooccurrences[:10]  # Top 10 richest results


def find_question_clusters(results):
    # ── What this does ───────────────────────────────────────────────────────
    # Finds results where customers are explicitly asking questions.
    # These are the highest-value signals: real people, real confusion,
    # real unmet needs — often unanswered by the brand.
    #
    # A brand that knows what questions its customers are asking
    # and can answer them has an enormous advantage.
    # ─────────────────────────────────────────────────────────────────────────

    question_signals = [
        "which", "should i", "help me", "anyone know", "is it worth",
        "thinking of", "advice", "recommend", "vs", "or", "difference between",
        "why does", "how do i", "what is", "anyone used", "thoughts on",
        "deciding between", "can't decide", "opinions on"
    ]

    questions_found = []
    for r in results:
        text = r["title"].lower()
        if any(q in text for q in question_signals):
            questions_found.append(r["title"])

    return questions_found[:8]  # Top 8 question-type results


def generate_insight(results, query):
    # ── What this does ───────────────────────────────────────────────────────
    # Combines algorithm output with AI to produce specific, non-generic output.
    #
    # Step 1: Algorithm finds co-occurrences and question clusters.
    #         This gives AI something specific to work with.
    #
    # Step 2: AI receives the algorithm output as structured context.
    #         Instead of reading 200 titles, AI reads:
    #         - the 10 richest co-occurrence results
    #         - the 8 question-type results
    #         - what concept groups co-occurred
    #         This forces specific output rather than generic summaries.
    #
    # Step 3: AI writes briefing + generates questions from actual patterns found.
    # ─────────────────────────────────────────────────────────────────────────

    if not results:
        return {
            "briefing":  "Nothing meaningful came up. Try a broader search.",
            "questions": [],
            "patterns":  [],
            "cooccurrences_found": 0,
            "questions_found": 0,
            "source_examples": []
        }

    # Step 1 — Run algorithms
    cooccurrences  = find_cooccurrences(results)
    question_results = find_question_clusters(results)

     # Widened citation set. Previously this only ever showed the top 3
    # cooccurrence hits, or the top 3 plain-ranked results if no
    # cooccurrences existed. That meant a genuinely important mention
    # that did not happen to trigger 2+ concept groups could be used
    # to write the briefing but never actually shown to the person as
    # a source. This builds the citation list from BOTH cooccurrences
    # AND top-ranked results, deduplicated by URL, up to 12 entries, so
    # the briefing's evidence trail is not artificially narrow.
    source_examples = []
    seen_urls = set()

    def add_example(item):
        url = item.get("url", "")
        key = url if url else item.get("title", "")
        if key in seen_urls:
            return
        seen_urls.add(key)
        source_examples.append({
            "title": item.get("title", ""),
            "url": url,
            "source": item.get("source", "")
        })

    for c in cooccurrences:
        add_example(c)
        if len(source_examples) >= 12:
            break

    if len(source_examples) < 12:
        for r in results:
            add_example(r)
            if len(source_examples) >= 12:
                break

    today = datetime.now().strftime("%d %B %Y")
    sources_used = list(set(r["source"] for r in results))

    timed = [r for r in results if r.get("created", 0) > 0]
    date_range = ""
    if timed:
        newest = datetime.fromtimestamp(max(r["created"] for r in timed)).strftime("%d %b %Y")
        oldest = datetime.fromtimestamp(min(r["created"] for r in timed)).strftime("%d %b %Y")
        date_range = f"Data covers {oldest} to {newest}."

    # Step 2 — Build AI context from algorithm output
    # Previously the AI only saw cooccurrence hits (max 10) or, if none
    # existed, the top 15 plain-ranked results. That is a narrow slice
    # to write a briefing from, and it meant a strong signal that did
    # not happen to hit 2+ concept groups could be missed entirely.
    # This always includes the cooccurrence hits (they are the richest
    # evidence available) AND fills the remaining space with top-ranked
    # results the AI has not already seen, up to 30 total, so the
    # briefing is written from a genuinely representative sample rather
    # than whatever a fixed heuristic happened to flag.
    context_lines = []
    seen_context_titles = set()

    for c in cooccurrences:
        context_lines.append(f'- [{", ".join(c["concepts"])}] {c["title"]}')
        seen_context_titles.add(c["title"])

    for r in results:
        if len(context_lines) >= 30:
            break
        if r["title"] in seen_context_titles:
            continue
        context_lines.append(f"- {r['title']}")
        seen_context_titles.add(r["title"])

    rich_results_text = "\n".join(context_lines)

    question_text = ""
    if question_results:
        question_text = "\nCustomers asking questions:\n" + "\n".join(
            f"- {q}" for q in question_results
        )

    # Step 3 — AI prompt that uses algorithm output as input
    prompt = f"""Today is {today}. You are analysing signal data about: {query}

Sources: {', '.join(sources_used)}. {date_range}

Signal data (concept labels show what themes appear together in the same result):
{rich_results_text}
{question_text}

Return a JSON object with exactly THREE keys: "briefing", "action", and "questions".

"briefing": 2 to 3 sentences. Plain British English. Conversational. No labels, no asterisks, no dashes, no brand name in quotes. No hedging words like suggests, indicates, appears, seems. Start with a specific observation from the data. Second sentence says why it matters commercially.

"action": One sentence. The single most important thing a brand manager should do in the next 48 hours. Start with a verb. Be specific. Not "monitor" or "consider" — an actual action like "Contact the App Store reviewers complaining about refunds and offer direct resolution" or "Publish a clear comparison page addressing the three most common competitor questions in the data."

"questions": Array of exactly 3 objects with "question" and "reason" keys. Each question must come directly from a specific pattern you see in the data. Strategic language only. No technical terms like co-occurrence or algorithm. The reason should explain the business implication, not the technical method.

Return only raw JSON. No markdown. No backticks. No code fences."""

    # This is the single most important AI call in the whole app, it's
    # the one that writes the actual briefing. This was raised to 1000
    # in an earlier fix so it wouldn't cut off mid-sentence, but asking
    # for more output per call adds pressure on OpenRouter's shared free
    # quota, and every search already makes several AI calls in total,
    # this one, the agents, sometimes lead scoring, all pulling from the
    # same allowance. 800 is a middle ground, still more breathing room
    # than the original 600, but less pressure than 1000
    ai_result = ai_call(prompt, max_tokens=800, allow_backup_fallback=True, label="briefing")

    # Parse AI response
    briefing   = ""
    action     = ""
    questions  = []

    if ai_result:
        # FIRST ATTEMPT: schema-validated parsing via LangChain. This
        # replaces the old regex-hunt-for-JSON approach whenever it
        # succeeds — it either returns a dict matching InsightBriefing
        # exactly (briefing, action, questions all present and correctly
        # shaped) or returns None. It never returns a half-parsed result,
        # so there is nothing partial to accidentally trust here.
        parsed = parse_insight(ai_result)

        if parsed:
            briefing  = parsed.get("briefing", "")
            action    = parsed.get("action", "")
            questions = parsed.get("questions", [])
            print("generate_insight: parsed via LangChain schema parser")
        else:
            # FALLBACK: exactly what generate_insight() already did
            # before this change. Untouched, still the safety net.
            briefing, action, questions = extract_briefing_and_questions(ai_result)
            print("generate_insight: LangChain parser failed, used regex fallback")

        briefing = sanitise_briefing_output(briefing)
        # Run the same leak check on the action — nothing was catching
        # a leak here before, so a stray "I need to..." could have shown
        # up as the actual "Do this" instruction shown to the customer
        action = sanitise_briefing_output(action)

        # Catch a well-formed but off-topic briefing before it ever
        # reaches the retry decision below. A briefing this disconnected
        # from the query is treated the same as a missing one — honest
        # retry, not a silent pass-through of irrelevant content.
        if briefing and not is_relevant_to_query(briefing, query):
            print(f"generate_insight: briefing failed relevance check for query '{query}', discarding: {briefing[:100]}")
            briefing = ""

    # We now also check questions here, not just action and briefing.
    # Before this change, a response missing its questions was silently
    # accepted as good enough, which is exactly why the "questions your
    # team should be asking" section sometimes never showed up.
    # We do not retry infinitely, once is enough.
    # If the retry also comes up short, we accept what we have and move on.
    # Empty is honest. A fake action destroys trust.
    if not action or not briefing or len(questions) < 3:
        print("generate_insight: retrying with simpler prompt")

        # Build a minimal context — just the top 5 titles
        top_titles = "\n".join(f"- {r['title']}" for r in results[:5])

        simple_prompt = f"""Analyse these mentions about "{query}":
{top_titles}

Return JSON with exactly three keys:
"briefing": one sentence stating the most important thing happening right now.
"action": one sentence starting with a verb — the single most important thing to do in 48 hours.
"questions": an array of exactly 3 objects, each with a "question" key and a "reason" key. Base each question on something in the mentions above. Strategic language only, no technical terms.

Raw JSON only. No markdown. No backticks. Example:
{{"briefing": "Complaints about delivery speed are rising.", "action": "Publish a delivery update on your main channels within 24 hours.", "questions": [{{"question": "Why are delivery times slipping this month?", "reason": "Repeated delays are the fastest way to lose repeat customers."}}]}}"""

        # Brought back down closer to the original 600, same reasoning
        # as the main call above. This is also a shorter, simpler prompt
        # than the main one, so it needs less room to begin with
        retry_result = ai_call(simple_prompt, max_tokens=600, allow_backup_fallback=True, label="briefing_retry")

        if retry_result:
            retry_briefing, retry_action, retry_questions = extract_briefing_and_questions(retry_result)
            retry_briefing = sanitise_briefing_output(retry_briefing)
            retry_action   = sanitise_briefing_output(retry_action)
            # Same relevance guard applies to the retry's briefing too —
            # a second off-topic answer is just as unusable as the first
            if retry_briefing and not is_relevant_to_query(retry_briefing, query):
                print(f"generate_insight: retry briefing also failed relevance check for query '{query}', discarding")
                retry_briefing = ""
            # Only use retry values if the original was missing
            if not briefing and retry_briefing:
                briefing = retry_briefing
            if not action and retry_action:
                action = retry_action
            # Only replace questions if we don't already have a full set
            # of 3. Before, this only checked "if there are zero
            # questions", so a partial set of 1 or 2 was never topped
            # up, which is why the questions section sometimes appeared
            # incomplete
            if len(questions) < 3 and retry_questions:
                questions = retry_questions

    # Final fallback for briefing only — never force a fake action
    if not briefing:
        briefing = (
            f"Found {len(results)} mentions about {query} across "
            f"{len(sources_used)} sources. Raw signals below tell the story."
        )
    # action stays empty if both calls failed — that is correct behaviour

    if cooccurrences:
        concept_pairs = []
        for c in cooccurrences[:5]:
            if len(c["concepts"]) >= 2:
                concept_pairs.append(f"{c['concepts'][0]} + {c['concepts'][1]}")
        patterns_display = list(set(concept_pairs))[:3]
    else:
        patterns_display = []

    return {
        "briefing":  briefing,
        "action":    action if 'action' in dir() else "",
        "questions": questions,
        "patterns":  patterns_display,
        "cooccurrences_found": len(cooccurrences),
        "questions_found":     len(question_results),
        "source_examples": source_examples
    }

# ─────────────────────────────────────────────────────────────────────────────
# SIGNALWATCH CHIEF OF STAFF AGENT SYSTEM
#
# What this is:
# A multi-agent system that runs CONTINUOUSLY while the user is on the page.
# It does not stop after one result. It thinks, evaluates, decides to go
# deeper, and keeps streaming new findings until the user leaves.
#
# Why this is genuinely an agent and not a scraper:
# A scraper fetches once and returns. This system:
# 1. Reads what the existing sources found
# 2. Decides what angles have not been covered
# 3. Dispatches specialist agents to investigate those angles
# 4. Evaluates what came back
# 5. Decides whether to go deeper or conclude
# 6. Loops up to 3 times, each time building on what it learned
#
# How it connects to existing code:
# - Imports your existing fetch functions — zero duplication
# - Yields through the same SSE connection as existing sources
# - Adds one new message type: "agent_update"
# - Does not touch any existing endpoint or function
#
# Cost:
# - 3 LLM calls maximum per search (Chief of Staff only)
# - Specialist agents use your existing fetch functions — free
# - Total extra cost per search: effectively zero on free models
# ─────────────────────────────────────────────────────────────────────────────

import asyncio  # already imported above — this comment is just a reminder


# ── SPECIALIST AGENT 1: SIGNAL AGENT ─────────────────────────────────────────
# Uses your existing fetch functions to dig deeper on a specific angle
# that the Chief of Staff identifies as underexplored.
# It does NOT duplicate your existing sources — it runs them on a
# MORE SPECIFIC query derived from what was already found.

async def signal_agent(specific_query: str, original_query: str) -> dict:
    """
    Runs a deeper signal search on a specific angle.

    Why a specific_query separate from original_query:
    If user searched "Nike" and the Chief of Staff noticed complaints
    about a specific product, specific_query might be "Nike Air Max defect".
    This finds signals the original broad search missed.

    Returns a dict with title, source, url for the most relevant findings.
    """
    try:
        # Import only the fastest, most reliable sources for the agent loop
        # We skip slow ones (YouTube, Play Store) to keep the loop responsive
        results = []

        reddit_results = await asyncio.to_thread(fetch_reddit, specific_query)
        results += reddit_results[:5]  # Top 5 only — quality over quantity

        hn_results = await asyncio.to_thread(fetch_hackernews, specific_query)
        results += hn_results[:5]

        news_results = await asyncio.to_thread(fetch_google_news, specific_query)
        results += news_results[:5]

        # Bing News runs a different index to Google News, and unlike
        # Reddit it has no rate limit to trip on. This is what actually
        # closes the gap seen in production: a round where Reddit got
        # rate limited and Google News returned nothing still had a
        # real independent shot at editorial coverage here, instead of
        # the round's whole pool resting on Firecrawl alone.
        bing_results = await asyncio.to_thread(fetch_bing_news, specific_query)
        results += bing_results[:5]

        # Firecrawl adds proper editorial coverage on top of Google News,
        # this is what earlier rounds occasionally caught by chance
        # through Google's aggregation, this makes it deliberate instead
        firecrawl_results = await asyncio.to_thread(fetch_firecrawl, specific_query)
        results += firecrawl_results[:5]

        # Signal Agent's specific_query is an AI-invented multi-word phrase,
        # not a deliberate boolean query a person typed, so requiring every
        # word to match (what filter_and_rank does for the main search) was
        # killing entire rounds. Confirmed in production: 10 raw results in,
        # 0 survived. This uses the same OR-style scoring score_post already
        # provides, any one shared keyword is enough to score above zero,
        # instead of demanding every word in the invented phrase match.
        keywords, phrases = extract_keywords(specific_query)
        seen_titles = set()
        scored = []
        for post in results:
            title = post["title"]
            if title in seen_titles:
                continue
            seen_titles.add(title)

            s = score_post(title, keywords)
            for p in phrases:
                if p.lower() in title.lower():
                    s += 5
            if s == 0:
                continue

            scored.append({
                "title":        title,
                "score":        s,
                "score_reason": explain_score(title, keywords, phrases, s),
                "source":       post["source"],
                "url":          post.get("url", ""),
                "created":      post.get("created", 0)
            })

        scored.sort(key=lambda x: x["score"], reverse=True)
        ranked = scored
        print(f"[signal_agent] fetched {len(results)} raw results for '{specific_query}', {len(ranked)} survived lenient scoring")

        return {
            "agent":    "signal",
            "query":    specific_query,
            "findings": ranked[:5],  # Return top 5 most relevant
            "count":    len(ranked)
        }

    except Exception as e:
        print(f"Signal agent error: {e}")
        return {"agent": "signal", "query": specific_query, "findings": [], "count": 0}


# ── SPECIALIST AGENT 2: CONTEXT AGENT ────────────────────────────────────────
# Finds academic and encyclopaedic context for the query.
# This is the agent that searches what Claude cannot — papers published
# this week, Wikipedia sections that are newly updated.

async def context_agent(query: str) -> dict:
    """
    Finds academic context and background knowledge for the query.

    Sources used:
    - Semantic Scholar: free academic search API, no key needed
    - Wikipedia: your existing fetch_wikipedia function
    - CrossRef: free academic metadata API, no key needed

    Why these:
    Semantic Scholar and CrossRef index millions of papers and return
    structured JSON. No scraping. No blocks. Completely free.
    """
    findings = []

    # ── Semantic Scholar ──────────────────────────────────────────────────────
    # Free academic search API. No API key needed.
    # Returns paper titles, abstracts, authors, citation counts, year.
    # This is genuinely what Claude cannot do — find papers from this week.
    try:
        semantic_url = (
            f"https://api.semanticscholar.org/graph/v1/paper/search"
            f"?query={requests.utils.quote(query)}"
            f"&limit=5"
            f"&fields=title,abstract,year,citationCount,externalIds"
        )
        res = await asyncio.to_thread(
            lambda: requests.get(
                semantic_url,
                timeout=10,
                headers={"User-Agent": "signalwatch/1.0"}
            )
        )
        if res.status_code == 200:
            data = res.json()
            for paper in data.get("data", [])[:5]:
                title = paper.get("title", "")
                year  = paper.get("year", "")
                cites = paper.get("citationCount", 0)
                if title:
                    findings.append({
                        "title":   f"[Research {year}] {title} — {cites} citations",
                        "source":  "scholar",
                        "url":     f"https://www.semanticscholar.org/paper/{paper.get('paperId', '')}",
                        "created": 0
                    })
    except Exception as e:
        print(f"Context agent — Semantic Scholar error: {e}")

    # ── Wikipedia (your existing function) ───────────────────────────────────
    try:
        wiki_results = await asyncio.to_thread(fetch_wikipedia, query)
        findings += wiki_results[:2]
    except Exception as e:
        print(f"Context agent — Wikipedia error: {e}")

    # ── CrossRef — academic paper metadata ───────────────────────────────────
    # Another free academic API. Different index from Semantic Scholar.
    # Specialises in journal articles and conference papers.
    try:
        crossref_url = (
            f"https://api.crossref.org/works"
            f"?query={requests.utils.quote(query)}"
            f"&rows=3"
            f"&sort=relevance"
        )
        res = await asyncio.to_thread(
            lambda: requests.get(
                crossref_url,
                timeout=10,
                headers={"User-Agent": "signalwatch/1.0 (mailto:wajidfarooqtemp@gmail.com)"}
            )
        )
        if res.status_code == 200:
            data = res.json()
            for item in data.get("message", {}).get("items", [])[:3]:
                titles = item.get("title", [])
                title  = titles[0] if titles else ""
                year   = item.get("published", {}).get("date-parts", [[""]])[0][0]
                doi    = item.get("DOI", "")
                if title:
                    findings.append({
                        "title":   f"[Journal {year}] {title}",
                        "source":  "scholar",
                        "url":     f"https://doi.org/{doi}" if doi else "",
                        "created": 0
                    })
    except Exception as e:
        print(f"Context agent — CrossRef error: {e}")

    return {
        "agent":    "context",
        "query":    query,
        "findings": findings,
        "count":    len(findings)
    }


# ── SPECIALIST AGENT 3: RISK AGENT ───────────────────────────────────────────
# Looks for regulatory, legal, and financial risk signals.
# Uses public APIs that nobody is reading systematically.

async def risk_agent(query: str) -> dict:
    """
    Finds regulatory and risk signals from public sources.

    Sources used:
    - Companies House UK API: free, no key needed for basic search
    - SEC EDGAR full-text search: free, no key needed
    - FDA warning letters: public RSS feed, no key needed

    Why these matter:
    A regulatory warning against a brand appears here days before
    any journalist covers it. This is the earliest possible signal.
    """
    findings = []

    # ── Companies House UK ────────────────────────────────────────────────────
    # Free public API. Returns company filings, insolvency notices,
    # director changes. No API key for basic search.
    try:
        ch_url = (
            f"https://api.company-information.service.gov.uk/search/companies"
            f"?q={requests.utils.quote(query)}&items_per_page=3"
        )
        res = await asyncio.to_thread(
            lambda: requests.get(
                ch_url,
                timeout=10,
                headers={"User-Agent": "signalwatch/1.0"}
            )
        )
        if res.status_code == 200:
            data = res.json()
            for company in data.get("items", [])[:3]:
                name   = company.get("title", "")
                status = company.get("company_status", "")
                ctype  = company.get("company_type", "")
                number = company.get("company_number", "")
                if name:
                    # Flag dissolved or liquidated companies — risk signal
                    flag = "⚠ " if status in ["dissolved", "liquidation"] else ""
                    findings.append({
                        "title":   f"{flag}[Companies House] {name} — {status} ({ctype})",
                        "source":  "regulatory",
                        "url":     f"https://find-and-update.company-information.service.gov.uk/company/{number}",
                        "created": 0
                    })
    except Exception as e:
        print(f"Risk agent — Companies House error: {e}")

    # ── SEC EDGAR full-text search ────────────────────────────────────────────
    # The SEC is the US financial regulator. All public company filings
    # are searchable for free via EDGAR. No key needed.
    # This catches: earnings warnings, lawsuits, regulatory actions.
    try:
        edgar_url = (
            f"https://efts.sec.gov/LATEST/search-index"
            f"?q={requests.utils.quote(query)}"
            f"&dateRange=custom"
            f"&startdt={(datetime.now()-timedelta(days=90)).strftime('%Y-%m-%d')}"
            f"&enddt={datetime.now().strftime('%Y-%m-%d')}"
            f"&hits.hits._source=period_of_report,display_names,file_date,form_type"
            f"&hits.hits.total=true"
        )
        res = await asyncio.to_thread(
            lambda: requests.get(
                edgar_url,
                timeout=10,
                headers={"User-Agent": "signalwatch/1.0 wajidfarooqtemp@gmail.com"}
            )
        )
        if res.status_code == 200:
            data = res.json()
            hits = data.get("hits", {}).get("hits", [])
            for hit in hits[:3]:
                source = hit.get("_source", {})
                names  = source.get("display_names", [])
                ftype  = source.get("form_type", "")
                fdate  = source.get("file_date", "")
                # names[0] is sometimes a string, sometimes a dict depending on EDGAR's response
                # We handle both cases defensively
                if names:
                    first = names[0]
                    name = first.get("name", "") if isinstance(first, dict) else str(first)
                else:
                    name = query
                if name:
                    findings.append({
                        "title":   f"[SEC Filing {fdate}] {name} — Form {ftype}",
                        "source":  "regulatory",
                        "url":     "https://efts.sec.gov/LATEST/search-index?q=" + requests.utils.quote(query),
                        "created": 0
                    })
    except Exception as e:
        print(f"Risk agent — SEC EDGAR error: {e}")

    # ── FDA Warning Letters RSS ───────────────────────────────────────────────
    # FDA publishes warning letters as a public RSS feed.
    # If a brand received an FDA warning, it appears here first.
    try:
        fda_url = "https://www.fda.gov/inspections-compliance-enforcement-and-criminal-investigations/compliance-actions-and-activities/warning-letters-rss-feed"
        res = await asyncio.to_thread(
            lambda: requests.get(
                fda_url,
                timeout=8,
                headers={"User-Agent": "signalwatch/1.0"}
            )
        )
        if res.status_code == 200:
            root = ET.fromstring(res.content)
            keywords = query.lower().split()[:3]  # Use first 3 words
            for item in root.iter("item"):
                title_el = item.find("title")
                link_el  = item.find("link")
                if title_el and title_el.text:
                    title = title_el.text.strip()
                    # Only include if query keywords appear in the warning
                    if any(k in title.lower() for k in keywords):
                        findings.append({
                            "title":   f"⚠ [FDA Warning] {title}",
                            "source":  "regulatory",
                            "url":     link_el.text if link_el else "",
                            "created": 0
                        })
    except Exception as e:
        print(f"Risk agent — FDA error: {e}")

    return {
        "agent":    "risk",
        "query":    query,
        "findings": findings,
        "count":    len(findings)
    }


# ── CHIEF OF STAFF AGENT ──────────────────────────────────────────────────────
# The orchestrator. Takes all existing results, decides what angles
# have not been covered, dispatches specialist agents, evaluates
# what came back, and loops if needed.
# This is what makes it an agent — the loop with evaluation.
async def competitive_agent(query: str, existing_results: list) -> dict:
    """
    Competitive Movement Agent — Agent 4.

    What it does that the other three do not:
    The first three agents investigate the queried brand itself.
    This agent looks at what competitors are doing RIGHT NOW.

    Why this matters for ROI and EBITDA:
    A brand manager seeing complaints about their delivery speed
    needs to know if a competitor just launched same-day delivery.
    That context changes the urgency and the response entirely.

    How it works:
    Step 1 — Use AI to identify 2-3 competitors from the query
    Step 2 — Search Google News and HackerNews for those competitors
    Step 3 — Return the most significant competitor moves found

    Cost: one AI call (free model) + two existing fetch functions
    """
    findings = []

    try:
        # Step 1: Ask AI who the competitors are
        # We use the top result titles as context so the AI
        # identifies relevant competitors not generic ones
        top_titles = "\n".join(
            f"- {r['title']}" for r in existing_results[:8]
        )

        competitor_prompt = f"""The brand or topic being researched is: "{query}"

Context from recent mentions:
{top_titles}

Name exactly 2 competitors. Return JSON only:
{{"competitors": ["Competitor One", "Competitor Two"]}}

No markdown. No explanation. Raw JSON only."""

        # Without a backup here, when OpenRouter is saturated this call
        # returns nothing, no competitors get identified, and the panel
        # shows "no significant competitor activity found" even though
        # nothing was actually searched for
        competitor_result = await asyncio.to_thread(ai_call, competitor_prompt, allow_backup_fallback=True, label="competitor_identify")

        competitors = []
        if competitor_result:
            # FIRST ATTEMPT: schema-validated parsing via LangChain.
            parsed_competitors = parse_competitor_list(competitor_result)

            if parsed_competitors:
                competitors = parsed_competitors
                print("competitive_agent: parsed competitors via LangChain schema parser")
            else:
                # FALLBACK: exactly what competitive_agent() already did
                # before this change — untouched, still the safety net.
                try:
                    clean = re.sub(r'```[a-z]*\n?', '', competitor_result)
                    clean = re.sub(r'```', '', clean).strip()
                    parsed = json.loads(clean)
                    competitors = parsed.get("competitors", [])[:2]
                except Exception:
                    # If JSON fails, extract any capitalised words as a fallback
                    # This is imperfect but better than nothing
                    words = re.findall(r'\b[A-Z][a-z]+\b', competitor_result)
                    competitors = words[:2]
                print("competitive_agent: LangChain competitor parser failed, used regex fallback")

        if not competitors:
            print("Competitive agent: could not identify competitors")
            # Return a structured response so frontend shows a clear message
            # rather than silently hiding the container
            return {
                "agent":     "competitive",
                "findings":  [],
                "count":     0,
                "synthesis": "",
                "no_competitors_found": True
            }

        print(f"Competitive agent: tracking {competitors}")

        # Step 2: Search for competitor activity using existing functions
        # We reuse fetch_google_news, fetch_hackernews, and fetch_reddit — no new code
        for competitor in competitors:
            try:
                # Google News for press and announcements
                news = await asyncio.to_thread(
                    fetch_google_news, competitor
                )
                # Take only the 3 most recent news items per competitor
                for item in news[:3]:
                    item["source"] = "competitive"  # relabel source
                    findings.append(item)

                # HackerNews for tech moves — important for B2B brands
                hn = await asyncio.to_thread(
                    fetch_hackernews, competitor
                )
                for item in hn[:2]:
                    item["source"] = "competitive"
                    findings.append(item)

                # Reddit for real customer sentiment about the competitor —
                # complaints, "switched to X" posts, feature requests. This
                # was missing entirely before, so Competitive Intelligence
                # could see a competitor's PRESS COVERAGE but never what
                # actual users were saying about them
                reddit = await asyncio.to_thread(
                    fetch_reddit, competitor
                )
                for item in reddit[:3]:
                    item["source"] = "competitive"
                    findings.append(item)

                # Firecrawl for proper editorial coverage of the competitor —
                # launches, funding news, product announcements from real
                # outlets, not just whatever Google News happens to index.
                # COST NOTE: this spends Firecrawl credits from the same
                # shared 1,000/month allowance the main search pipeline and
                # Signal Agent already draw from — 2 competitors per search
                # means 2 extra Firecrawl calls per search here. Worth
                # watching at https://firecrawl.dev/app if search volume grows.
                firecrawl = await asyncio.to_thread(
                    fetch_firecrawl, competitor
                )
                for item in firecrawl[:3]:
                    item["source"] = "competitive"
                    findings.append(item)

            except Exception as e:
                print(f"Competitive agent: fetch failed for {competitor}: {e}")
                continue

        # Step 3: Synthesise what we found into one commercial insight
        if findings:
            findings_text = "\n".join(
                f"- {f['title']}" for f in findings[:6]
            )

            synthesise_prompt = f"""You are a competitive intelligence analyst.

Brand being researched: "{query}"
Competitor activity found this month:
{findings_text}

Write exactly one sentence.
State the most commercially significant thing a competitor is doing
that the brand being researched needs to know about.
Be specific. Name the competitor. State what they did.
No hedging. No dashes. Plain English."""

            synthesis = await asyncio.to_thread(ai_call, synthesise_prompt, allow_backup_fallback=True, label="competitor_synthesis")
            # Same leak check as everywhere else the AI's words reach the user
            synthesis = sanitise_briefing_output(synthesis) if synthesis else synthesis
        else:
            synthesis = None

        # If we found competitors but no news about them, still return a useful message
        # "No news" is itself signal — it means competitors are quiet right now
        if not findings and competitors:
            return {
                "agent":       "competitive",
                "findings":    [],
                "count":       0,
                "synthesis":   f"No significant public activity found for {' or '.join(competitors)} in the last 90 days.",
                "competitors": competitors
            }

        return {
            "agent":       "competitive",
            "findings":    findings[:5],
            "synthesis":   synthesis or "",
            "count":       len(findings),
            "competitors": competitors
        }

    except Exception as e:
        print(f"Competitive agent error: {e}")
        return {"agent": "competitive", "findings": [], "count": 0}

async def chief_of_staff(query: str, existing_results: list, max_loops: int = 3):
    """
    The Chief of Staff agent. Runs continuously, yielding updates.
    This is an async generator — it yields SSE events as it works.

    Why an async generator:
    It lets us stream updates to the browser while the agent is still
    working. The user sees "Agent investigating pricing angle..." while
    the agent is actually doing it.

    max_loops: how many investigation cycles to run (default 3)
    Each loop takes ~30-60 seconds. At 3 loops, the agent runs
    for up to 3 minutes while the user reads the results.
    """

    # ── Loop state ────────────────────────────────────────────────────────────
    # The agent keeps track of what it has investigated so far
    # so it does not repeat itself across loops
    investigated_angles = set()
    all_agent_findings  = []
    loop_count          = 0

    while loop_count < max_loops:
        loop_count += 1
        print(f"Chief of Staff: Loop {loop_count}/{max_loops}")

        # ── Step 1: Chief of Staff thinks about what to investigate ──────────
        # It reads the existing results and decides what angles are missing.
        # This is one LLM call — the thinking step.

        # Build a summary of what we already know
        existing_titles = [r["title"] for r in existing_results[:10]]
        already_found   = [f["title"] for f in all_agent_findings[:5]]

        think_prompt = f"""You are a chief of staff at a brand intelligence firm.

Query: "{query}"

What we already know from {len(existing_results)} signals:
{chr(10).join(f"- {t}" for t in existing_titles[:8])}

{"What has already been investigated: " + chr(10).join(f"- {t}" for t in already_found[:5]) if already_found else ""}

Identify ONE specific angle that has NOT been covered yet.
It must be something a brand intelligence team would genuinely want to know.
It must be investigable by searching for a specific phrase or company name.

CRITICAL RULES:
- Never use the words loop, cycle, iteration, agent, or investigation in your response
- The angle must be a plain English description of what to find out
- The search_query must be a real search phrase, not a description of a task

Return JSON only:
{{
  "angle": "one plain English sentence describing what to find out",
  "search_query": "3-5 word search phrase",
  "why": "one sentence on why this matters commercially"
}}

No markdown. No backticks. Raw JSON only."""

        # This step decides what Signal Agent should investigate. Without
        # a backup, when OpenRouter is fully saturated (as your logs
        # show, every model returning 429), this call returns nothing,
        # and Signal Agent silently skips its entire round, which is
        # exactly why it was showing "0 additional signals found"
        think_result = await asyncio.to_thread(ai_call, think_prompt, allow_backup_fallback=True, label="signal_agent_angle")

        if not think_result:
            # AI failed — skip this loop
            yield f"data: {json.dumps({'type': 'agent_update', 'phase': 'thinking', 'message': 'Evaluating signal patterns...', 'loop': loop_count})}\n\n"
            # Send keepalive pings every 10 seconds during the wait
            # Render closes SSE connections idle for more than 55 seconds
            # Without pings, Agent 4 never arrives because the connection dies
            for _ in range(3):
                await asyncio.sleep(10)
                yield f"data: {json.dumps({'type': 'ping'})}\n\n"
            continue

        # Parse the investigation angle.
        # FIRST ATTEMPT: schema-validated parsing via LangChain, same
        # pattern already used for the main briefing in generate_insight().
        investigation = parse_agent_angle(think_result)

        if investigation:
            print("chief_of_staff: parsed angle via LangChain schema parser")
        else:
            # FALLBACK: exactly what chief_of_staff() already did before
            # this change — untouched, still the safety net.
            try:
                clean = re.sub(r'```[a-z]*\n?', '', think_result)
                clean = re.sub(r'```', '', clean).strip()
                investigation = json.loads(clean)
            except Exception:
                # If JSON parse fails, extract manually
                # When AI returns malformed JSON, we fall back to a generic angle.
                # We never use the word "loop" — the user sees "Agent N" not "Loop N".
                investigation = {
                    "angle":        "broader sentiment and reputation patterns",
                    "search_query": query,
                    "why":          "Surfacing signals the initial scan may have missed"
                }
            print("chief_of_staff: LangChain angle parser failed, used regex fallback")

        angle        = investigation.get("angle", "")
        search_query = investigation.get("search_query", query)
        why          = investigation.get("why", "")

        # Skip if we already investigated this angle
        if search_query in investigated_angles:
            yield f"data: {json.dumps({'type': 'agent_update', 'phase': 'thinking', 'message': 'Scanning for new angles...'})}\n\n"
            for _ in range(2):
                await asyncio.sleep(10)
                yield f"data: {json.dumps({'type': 'ping'})}\n\n"
            continue

        investigated_angles.add(search_query)

        # Tell the frontend what the agent is doing right now
        # "Agent N" not "Loop N" — strategic language, not technical
        # Clean angle and why before sending to frontend
        # strip_agent_language removes any technical words the AI snuck in
        clean_angle = strip_agent_language(angle)
        clean_why   = strip_agent_language(why)
        # No longer labelled "Agent N". With only one round running now,
        # a number here is confusing rather than informative. "Signal
        # Agent" matches the naming style already used for Competitor
        # Intelligence, without implying there are agents 1 and 2 that
        # ran before it.
        yield f"data: {json.dumps({'type': 'agent_update', 'phase': 'investigating', 'message': f'Signal Agent — {clean_angle}', 'why': clean_why, 'loop': loop_count})}\n\n"

        # ── Step 2: Run Signal Agent ──────────────────────────────────────────
        # Context Agent and Risk Agent used to run here too. Removed —
        # for a typical brand-intelligence query, Semantic Scholar and
        # CrossRef (Context Agent) almost never return anything relevant,
        # and Companies House / SEC EDGAR / FDA (Risk Agent) only match
        # UK-registered, US-public, or pharma/food companies respectively.
        # Both were mostly returning nothing, or noise filter_agent_findings()
        # had to fight to remove. Signal Agent is the one that reliably works.
        signal_result = await signal_agent(search_query, query)

        loop_findings = []
        if isinstance(signal_result, dict):
            loop_findings += signal_result.get("findings", [])

        # This is what actually catches the irrelevant academic papers
        # Context Agent occasionally pulls in. A single loose keyword
        # match used to be enough to reach the panel, now it isn't.
        # If everything gets filtered out, loop_findings ends up empty
        # and the existing "no new signals found, trying another angle"
        # path below handles it correctly, exactly what should happen
        # when nothing genuinely relevant was found
        loop_findings = filter_agent_findings(loop_findings, search_query)

        all_agent_findings += loop_findings
        # Agent 4 — Competitive Movement Agent
        # We send a "investigating" event first so the frontend
        # knows Agent 4 is working, then "complete" with findings.
        # This also ensures the agent panel is visible before results arrive.
    
        if not loop_findings:
            yield f"data: {json.dumps({'type': 'agent_update', 'phase': 'thinking', 'message': 'No new signals found on this angle. Trying another...'})}\n\n"
            await asyncio.sleep(10)
            yield f"data: {json.dumps({'type': 'ping'})}\n\n"
            await asyncio.sleep(5)
            continue

        # ── Step 3: Chief of Staff synthesises what the agents found ─────────
        # One more LLM call to turn raw findings into a conclusion.

        findings_text = "\n".join(
            f"- [{f.get('source','')}] {f.get('title','')}"
            for f in loop_findings[:8]
        )

        synthesise_prompt = f"""You are a chief of staff writing a one-paragraph intelligence update.

Original query: "{query}"
Investigation angle: "{angle}"
Why it matters: "{why}"

What the agents found:
{findings_text}

Write exactly 2 sentences.
Sentence 1: What this specific investigation found. Be specific, not generic.
Sentence 2: What it means commercially for the brand or their competitors.

Plain British English. No hedging. No asterisks. No labels. Just 2 sentences."""

        synthesis = await asyncio.to_thread(ai_call, synthesise_prompt, allow_backup_fallback=True, label="signal_agent_synthesis")

        # Catch leaked reasoning before it ever reaches the screen — this
        # was the one spot where your Groupon leak actually came from
        synthesis = sanitise_briefing_output(synthesis) if synthesis else synthesis

        if not synthesis:
            # Every AI provider failed for this specific summary call.
            # The old fallback text ("Agents found X signals on {angle}")
            # exposed internal debug-style phrasing to paying customers.
            # This says the same honest thing, no AI summary was possible
            # this round, in plain English instead.
            synthesis = f"Found {len(loop_findings)} new mentions on this angle. An AI summary wasn't available this round, but the sources below are still worth a look."

        # Stream the complete loop result to the frontend
        # Clean synthesis and angle before sending to frontend
        clean_synthesis = strip_agent_language(strip_markdown(synthesis))
        clean_angle     = strip_agent_language(angle)
        yield f"data: {json.dumps({'type': 'agent_update', 'phase': 'complete', 'message': clean_synthesis, 'angle': clean_angle, 'findings': loop_findings[:5], 'loop': loop_count, 'total_found': len(loop_findings)})}\n\n"

        # ── Step 4: Wait before next loop ────────────────────────────────────
        # We wait 45 seconds between loops.
        # This gives the user time to read the finding before the next one arrives.
        # It also means the agent runs for ~3 minutes total — enough to be
        # genuinely useful without being annoying.
        if loop_count < max_loops:
            next_num = loop_count + 1
            # Send the exact wait seconds so the frontend can show a live countdown
            # Send a ping every 10 seconds during the 30 second wait (I have changed the timings)
            # This keeps the SSE connection alive on Render's free tier
            yield f"data: {json.dumps({'type': 'agent_update', 'phase': 'waiting', 'message': f'Signal Agent round {loop_count} complete. Next round starting shortly...', 'loop': loop_count, 'wait_seconds': 30})}\n\n"
            for _ in range(3):
                await asyncio.sleep(10)
                yield f"data: {json.dumps({'type': 'ping'})}\n\n"
            await asyncio.sleep(5)

    # Agent has completed all loops
    # ── AGENT 4 runs here — after all three loop agents complete ─────────────
    # Running it here means:
    # 1. It never gets overwritten by loop iterations
    # 2. The user has had 3-4 minutes to read main results before it arrives
    # 3. It has the full existing_results context from all three loops
    # 4. Its own SSE type "agent_4" means the frontend handles it separately

    yield f"data: {json.dumps({'type': 'agent_4', 'phase': 'investigating', 'message': 'Competitor Intelligence — tracking what competitors are doing right now'})}\n\n"

    try:
        # Run Agent 4 and a keepalive ping loop simultaneously
        # asyncio.gather runs both at the same time
        # The ping loop sends a ping every 15 seconds while Agent 4 works
        # Without this, Render closes the SSE connection before Agent 4 finishes

        async def ping_while_working():
            # Agent 4 takes roughly 60-90 seconds
            # We ping every 15 seconds = up to 6 pings = keeps connection alive
            for _ in range(6):
                await asyncio.sleep(15)
                yield f"data: {json.dumps({'type': 'ping'})}\n\n"

        # Run competitive_agent in a thread (it is a regular async function)
        comp_task = asyncio.create_task(
            competitive_agent(query, existing_results + all_agent_findings)
        )

        # Send pings while waiting for Agent 4 to complete
        # We check every 15 seconds if Agent 4 is done
        # Wait up to 120 seconds total, pinging every 10s
        # Previously 6 x 15s = 90s which was not enough
        for _ in range(12):
            if comp_task.done():
                break
            await asyncio.sleep(10)
            yield f"data: {json.dumps({'type': 'ping'})}\n\n"

        # If still not done, wait for it — do not abandon
        if not comp_task.done():
            competitive_result = await asyncio.wait_for(comp_task, timeout=90)
        else:
            competitive_result = comp_task.result()

        if isinstance(competitive_result, dict):
            synthesis = competitive_result.get("synthesis", "")
            findings  = competitive_result.get("findings", [])
            count     = competitive_result.get("count", 0)
            
            # Clean any technical language from the synthesis
            clean_synthesis = strip_agent_language(strip_markdown(synthesis)) if synthesis else ""

            if clean_synthesis:
                yield f"data: {json.dumps({'type': 'agent_4', 'phase': 'complete', 'message': clean_synthesis, 'findings': findings[:5], 'total_found': count})}\n\n"
            elif count > 0:
                yield f"data: {json.dumps({'type': 'agent_4', 'phase': 'complete', 'message': f'Found {count} competitor signals.', 'findings': findings[:5], 'total_found': count})}\n\n"
            else:
                yield f"data: {json.dumps({'type': 'agent_4', 'phase': 'none', 'message': 'No significant competitor signals found.'})}\n\n"

    except Exception as e:
        print(f"Agent 4 error: {e}")
        yield f"data: {json.dumps({'type': 'agent_4', 'phase': 'none', 'message': 'Competitor scan unavailable.'})}\n\n"

    # Now send the finished event
    yield f"data: {json.dumps({'type': 'agent_update', 'phase': 'finished', 'message': f'Signal Agent complete. {len(all_agent_findings)} additional signals found.', 'total_findings': len(all_agent_findings)})}\n\n"

# ─── LEAD GENERATION AGENT ───────────────────────────────────────────────────
# Triggered when user clicks "Find Leads" button on the frontend.
# Takes the already-crawled results and scores each one for buying intent.
# Returns only high-intent leads (score 3, 4, or 5 out of 5).
#
# Why this earns money:
# A plumber searches "plumbers London complaints". They get a briefing.
# They click "Find Leads" and see 5 people who said this week they need
# a plumber in London, with a ready-to-send cold outreach message.
# That is worth paying for immediately.
#
# Cost: one AI call per result scored. We limit to top 8 results maximum.
# Free models handle this fine.

async def score_lead(mention_title: str, mention_source: str, mention_url: str, query: str, call_number: int = 0) -> dict:
    """
    Scores one mention for buying intent using your lead generation prompt.
    Returns a dict with intent_score, pain, pitch, and the original mention.
    Returns None if intent score is below 3 (not worth showing).
    """
    prompt = f"""You are a Lead Generation Sniper. Analyze this social media mention and turn it into a lead.

Platform: {mention_source}
Mention: "{mention_title}"
Context (what was searched): {query}

Perform these 3 tasks:

1. BUYING INTENT (Score 1-5): Rate how close this person is to spending money.
   1 = just complaining, 5 = actively asking for a vendor/tool right now.

2. THE CORE PAIN: Summarize exactly what problem they are trying to solve in 1 sentence.

3. THE PERFECT PITCH: Write a 3-4 line cold outreach message.
   British English. Conversational. Like a colleague who spotted something useful.
   No buzzwords. No "I hope this finds you well." No AI filler.
   Get to the point in the first sentence. Offer something specific.
   Sound like a person, not a tool.

Return JSON only:
{{
  "intent_score": <number 1-5>,
  "pain": "<one sentence>",
  "pitch": "<three sentences as one string>"
}}

No markdown. No backticks. Raw JSON only."""

    # Lead scoring can fire up to 8 of these at once when someone clicks
    # Find Leads. Without a backup fallback, an OpenRouter outage meant
    # every single one silently returned nothing, which is exactly what
    # your logs showed: "1 mentions scored, 0 leads found". Since a
    # working Find Leads button is core to what Pro customers are
    # paying for, this now gets the same Groq/Cerebras safety net as
    # everything else.
    result = await asyncio.to_thread(ai_call, prompt, allow_backup_fallback=True, label=f"lead_scoring_{call_number}")
    if not result:
        return None

    try:
        clean = re.sub(r'```[a-z]*\n?', '', result)
        clean = re.sub(r'```', '', clean).strip()
        # strict=False allows literal control characters (like a raw
        # newline) inside JSON string values. Some models return a
        # multi-line pitch with an actual newline character instead of
        # an escaped \n, which json.loads rejects by default with
        # "Unterminated string" — strict=False is the correct fix for
        # exactly this case, no regex repair needed.
        parsed = json.loads(clean, strict=False)

        score = int(parsed.get("intent_score", 0))

        # Only return leads with intent score 3 or above
        # Score 1-2 are complaints with no buying intent — useless to a business
        if score < 3:
            return None

        return {
            "intent_score": score,
            "pain":         parsed.get("pain", ""),
            "pitch":        parsed.get("pitch", ""),
            "mention":      mention_title,
            "source":       mention_source,
            "url":          mention_url,
            "score_label":  ["", "", "", "Considering", "Ready to buy", "Actively seeking"][min(score, 5)]
        }

    except Exception as e:
        print(f"Lead scoring error: {e}")
        return None


@app.get("/find-leads")
async def find_leads(query: str, request: Request, token: str = ""):
    """
    Lead generation endpoint — triggered when user clicks Find Leads.

    Takes the same query the user already searched.
    Fetches fresh results from the fastest sources (Reddit + HN + Google News).
    Scores top 8 for buying intent.
    Returns only those scoring 3 or above.

    Why we fetch fresh instead of reusing results:
    The main search results are not stored anywhere (no database cost).
    A fresh fetch takes 15-20 seconds and costs nothing.
    """
    # Sanitise and validate
    query = sanitise_query(query)
    if not query:
        return {"error": "invalid query", "leads": []}

    # Resolve token — same as search endpoint
    resolved_token = None
    if token and token.startswith("sw_"):
        resolved_token = token
    elif token and token.startswith("google_"):
        id_token_str = token[len("google_"):]
        google_uid = verify_google_token(id_token_str)
        if google_uid:
            resolved_token = google_uid
    if not resolved_token:
        return {"error": "invalid token", "leads": []}

    # Free users get exactly one lead scan, ever.
    # Pro users get up to 250 lead scans per calendar month — not unlimited.
    if is_pro(resolved_token):
        lead_count = get_pro_lead_count(resolved_token)
        if lead_count >= 250:
            return {
                "error": "lead_limit",
                "leads": [],
                "message": "You have used your 250 lead scans this month. Resets on the 1st."
            }
        increment_pro_lead_count(resolved_token)
    else:
        if not try_consume_lead_allowance(resolved_token):
            return {"error": "used", "leads": [], "message": "You have used your one free lead scan."}

    try:
        # Fetch from the three fastest sources in parallel
        reddit_results, hn_results, news_results = await asyncio.gather(
            asyncio.to_thread(fetch_reddit, query),
            asyncio.to_thread(fetch_hackernews, query),
            asyncio.to_thread(fetch_google_news, query),
            return_exceptions=True
        )

        all_results = []
        for r in [reddit_results, hn_results, news_results]:
            if isinstance(r, list):
                all_results += r

        # Rank and take top 8 only
        # More than 8 AI calls would be slow and wasteful
        ranked = filter_and_rank(all_results, query)[:8]

        if not ranked:
            return {"leads": [], "message": "No mentions found to score."}

        # Score each mention for buying intent concurrently
        # asyncio.gather runs all scoring calls at the same time
        # Total time = slowest single AI call, not sum of all calls
        # Each of these runs concurrently, and until now they all shared
        # the identical log label "[lead_scoring]", making it impossible
        # to tell which concurrent call did what in the logs. Giving each
        # one a number (lead_scoring_1, lead_scoring_2, etc.) means you
        # can now follow one specific call's full story from start to
        # finish, including whether it reached Groq, Cerebras, or Mistral.
        score_tasks = [
            score_lead(r["title"], r["source"], r.get("url", ""), query, call_number=i+1)
            for i, r in enumerate(ranked)
        ]
        scored = await asyncio.gather(*score_tasks, return_exceptions=True)

        # Filter out None (low intent) and exceptions
        leads = [
            s for s in scored
            if s and isinstance(s, dict)
        ]

        # Sort by intent score — highest first
        leads.sort(key=lambda x: x["intent_score"], reverse=True)

        print(f"Lead generation: {len(ranked)} mentions scored, {len(leads)} leads found")

        return {
            "leads":   leads,
            "total":   len(leads),
            "scanned": len(ranked),
            "query":   query
        }

    except Exception as e:
        print(f"Find leads error: {e}")
        return {"error": "Lead generation failed", "leads": []}


# ─── SECURITY HEADERS ────────────────────────────────────────────────────────
# Runs on every single response automatically.
# Each header closes a specific attack vector.

# Rate limiting now lives in Postgres (rate_limits_db.py), shared
# across every server process instead of a private dictionary each
# process kept to itself. _EVOLUTION_HOURLY_LIMIT stays here since
# it's just a number, not state that needs to be shared.
_EVOLUTION_HOURLY_LIMIT = 5

@app.middleware("http")
async def add_security_headers(request: Request, call_next):
    """
    Adds security headers to every response and rate-limits by IP.

    Content-Security-Policy: browser whitelist — blocks injected scripts
    X-Frame-Options: prevents clickjacking via iframes
    X-Content-Type-Options: prevents MIME sniffing attacks
    Referrer-Policy: stops search queries leaking to third parties
    Strict-Transport-Security: forces HTTPS, prevents SSL stripping
    """
    # Allow Vercel frontend to stream data from this Render backend
    # OPTIONS = CORS preflight check the browser sends before the real request.
    # The browser asks: "is this origin allowed?"
    # We must respond with the EXACT origin that made the request, not a hardcoded one.
    # If we return "signalwatch.vercel.app" when the request came from "signalwatch.in",
    # the browser blocks it. So we read the incoming Origin header and echo it back,
    # but only if it is on our approved list.
    ALLOWED_ORIGINS = {
        "https://signalwatch.vercel.app",
        "https://www.signalwatch.in",
        "https://signalwatch.in",
        "http://localhost:5500",
        "http://127.0.0.1:5500",
    }
    if request.method == "OPTIONS":
        incoming_origin = request.headers.get("origin", "")
        allowed = incoming_origin if incoming_origin in ALLOWED_ORIGINS else "https://signalwatch.vercel.app"
        response = await call_next(request)
        response.headers["Access-Control-Allow-Origin"] = allowed
        response.headers["Access-Control-Allow-Methods"] = "GET, POST, DELETE, OPTIONS"
        response.headers["Access-Control-Allow-Headers"] = "*"
        return response

    # IP rate limit — 60 requests per hour per IP
    # IP rate limit — 60 requests per hour per IP
    # Gets the real client IP from Render's proxy headers
    client_ip = request.headers.get("X-Forwarded-For", "").split(",")[0].strip()
    if not client_ip:
        client_ip = request.client.host if request.client else "unknown"

    # Skip rate limiting for OPTIONS requests — these are CORS preflight checks
    # Blocking them breaks all cross-origin requests from the browser
    # Also skip rate limiting for the two payment webhook URLs. These are
    # called by Razorpay's and PayPal's own servers, not by a customer's
    # browser, and those servers may share an outgoing IP address across
    # many different businesses. If that shared IP ever crossed 60 calls
    # in an hour, this limiter would start rejecting real payment
    # confirmations, meaning a customer pays but never actually gets
    # marked as Pro. The webhooks already check a cryptographic signature
    # above, so rate limiting them adds no real protection, only risk.
    is_webhook_path = request.url.path in ("/razorpay-webhook", "/paypal-webhook", "/report/run", "/report/result")
    if request.url.path != "/" and request.method != "OPTIONS" and not is_webhook_path:
        allowed = rate_limits_db.check_and_increment_rate_limit(client_ip, "general", 60)
        if not allowed:
            from fastapi.responses import JSONResponse
            return JSONResponse(
                status_code=429,
                content={"error": "Too many requests. Try again later."},
                headers={"Retry-After": "3600"}
            )

    response = await call_next(request)

    # Content Security Policy
    # default-src 'self': only load from our own domain by default
    # script-src: only these exact script sources are allowed to run
    # frame-ancestors 'none': nobody can embed us in an iframe (clickjacking)
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; "
        "script-src 'self' 'unsafe-inline' "
        "https://cdnjs.cloudflare.com "
        "https://cdn.jsdelivr.net "
        "https://cloud.umami.is "
        "https://accounts.google.com "
        "https://www.paypal.com "
        "https://checkout.razorpay.com; "
        "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
        "font-src https://fonts.gstatic.com; "
        "connect-src 'self' "
        "https://signalwatch-r6s8.onrender.com "
        "https://signalwatch-production.up.railway.app "
        "https://accounts.google.com "
        "https://oauth2.googleapis.com "
        "https://api-gateway.umami.dev "
        "https://www.paypal.com "
        "https://api-m.paypal.com "
        "https://lrb.razorpay.com "
        "https://checkout.razorpay.com; "
        "frame-src https://accounts.google.com; "
        "img-src 'self' data: https:; "
        "frame-ancestors 'none'"
    )

    # Prevents your page being embedded in iframes — blocks clickjacking
    response.headers["X-Frame-Options"] = "DENY"

    # Stops browsers guessing content types — prevents MIME confusion attacks
    response.headers["X-Content-Type-Options"] = "nosniff"

    # Only sends your domain name in Referer header — not the full URL
    # Prevents search queries leaking to third-party scripts
    response.headers["Referrer-Policy"] = "strict-origin"

    # Forces HTTPS for 1 year — prevents SSL stripping attacks
    # Only effective when you have a custom domain with HTTPS
    response.headers["Strict-Transport-Security"] = (
        "max-age=31536000; includeSubDomains"
    )

    # Remove headers that reveal server information to attackers safely
    # MutableHeaders does not have .delete() — use dict-style deletion
    # Wrapped in try/except because some headers are read-only in certain contexts
    for header in ["Server", "X-Powered-By"]:
        try:
            del response.headers[header]
        except Exception:
            pass

    return response
    
# ─── ENDPOINTS ────────────────────────────────────────────────────────────────
# Endpoints are the URLs your frontend can call
# @app.get("/") means: when someone visits / run this function
# ── PAYMENT ROUTES ────────────────────────────────────────────────────────────

@app.get("/pro-status")
async def pro_status(token: str = ""):
    """
    Called on every page load to check if the token has Pro access.
    Returns is_pro: true or false.
    Frontend uses this to show or hide the upgrade button and Pro badge.
    """
    if not token:
        return {"is_pro": False}

    # Same resolution as /create-order — a Google user's Pro row is keyed
    # by their stable "g_<sub>" identity, not their raw access token.
    resolved_token = token
    if token.startswith("google_"):
        id_token_str = token[len("google_"):]
        google_uid = verify_google_token(id_token_str)
        if not google_uid:
            return {"is_pro": False}
        resolved_token = google_uid

    from payments import is_pro
    return {"is_pro": is_pro(resolved_token)}

@app.post("/track")
async def track_event(request: Request):
    """
    Generic analytics tracking endpoint, called by the frontend for page
    views and payment modal opens. Searches and conversions are logged
    directly from their own backend routes instead, since those already
    know the full confirmed story server side.

    Body: {"token": "...", "event_type": "page_view", "event_data": {"page": "pricing"}}
    We read the User Agent header ourselves rather than trusting one sent
    by the client, so the browser and OS category cannot be spoofed.
    """
    try:
        body = await request.json()
        token = body.get("token", "")
        event_type = body.get("event_type", "")
        event_data = body.get("event_data", {})

        # Only allow the event types the frontend actually needs to send.
        # This stops the endpoint being used to write arbitrary rows.
        allowed_types = ["page_view", "payment_modal_open", "support_modal_open"]
        if event_type not in allowed_types or not token:
            return {"status": "ignored"}

        user_agent = request.headers.get("user-agent", "")
        await asyncio.to_thread(log_event, token, event_type, event_data, user_agent)
        return {"status": "ok"}
    except Exception as e:
        print(f"track_event error: {e}")
        return {"status": "error"}


@app.get("/admin/analytics")
async def admin_analytics(secret: str = "", event_type: str = "", token: str = "", days: int = 30):
    """
    Returns filtered analytics events for the admin dashboard.
    Protected by the same ADMIN_SECRET used for promo code generation.
    """
    if not secret or secret != ADMIN_SECRET:
        from fastapi import HTTPException
        raise HTTPException(status_code=404, detail="Not found")

    events = await asyncio.to_thread(get_events, event_type, token, days, 500)
    return {"events": events, "count": len(events)}


@app.get("/admin/analytics/summary")
async def admin_analytics_summary(secret: str = "", days: int = 30):
    """
    Returns the aggregate analytics numbers for the admin dashboard.
    """
    if not secret or secret != ADMIN_SECRET:
        from fastapi import HTTPException
        raise HTTPException(status_code=404, detail="Not found")

    summary = await asyncio.to_thread(get_summary, days)
    return summary


@app.delete("/admin/analytics/user")
async def admin_delete_user_analytics(secret: str = "", token: str = ""):
    """
    Permanently deletes all analytics events for one user token.
    This is the right to erasure action for a single person.
    """
    if not secret or secret != ADMIN_SECRET:
        from fastapi import HTTPException
        raise HTTPException(status_code=404, detail="Not found")
    if not token:
        return {"error": "token required"}

    deleted = await asyncio.to_thread(delete_user_analytics, token)
    return {"deleted": deleted}


@app.delete("/admin/analytics/all")
async def admin_delete_all_analytics(secret: str = ""):
    """
    Permanently deletes every analytics event for every user.
    Irreversible, protected the same way as everything else.
    """
    if not secret or secret != ADMIN_SECRET:
        from fastapi import HTTPException
        raise HTTPException(status_code=404, detail="Not found")

    deleted = await asyncio.to_thread(delete_all_analytics)
    return {"deleted": deleted}

@app.get("/create-order")
async def create_order(token: str = ""):
    """
    Razorpay flow step 1.
    Creates a server-side order so the price cannot be tampered with.
    Returns order details the frontend needs to open the checkout popup.
    """
    if not token:
        return {"error": "invalid token"}

    # Resolve the token the same way /search-stream already does. Without
    # this, a Google-signed-in customer's raw "google_<access_token>" gets
    # stored as their Pro identity instead of their stable "g_<sub>"
    # identity, and every other part of the app checks Pro against the
    # resolved one — so their paid access is never recognised again.
    resolved_token = token
    if token.startswith("google_"):
        id_token_str = token[len("google_"):]
        google_uid = verify_google_token(id_token_str)
        if not google_uid:
            return {"error": "google_auth_failed"}
        resolved_token = google_uid

    return create_razorpay_order(resolved_token)

@app.get("/create-support-order")
async def create_support_order(amount: int = 0, name: str = "", message: str = "", token: str = ""):
    """
    Creates a Razorpay order for a one-off support payment.
    amount comes from the frontend already converted to rupees, so we
    multiply by 100 to get paise, which is what Razorpay expects.
    token is optional, someone can still support without one, it's
    only used so this tip shows up correctly in analytics afterwards.
    """
    if amount <= 0:
        return {"error": "Please enter an amount"}
    amount_paise = int(amount) * 100
    return create_razorpay_support_order(amount_paise, name=name, message=message, token=token)

@app.get("/create-paypal-support-order")
async def create_paypal_support_order_route(amount: float = 0, token: str = ""):
    """
    PayPal step one for a support payment. Unlike the Razorpay support
    order above, amount here is taken straight in USD, no conversion,
    since PayPal is already the international option. token is
    optional, someone can still support without one, it's only used
    so this tip shows up correctly in analytics afterwards.
    """
    if amount <= 0:
        return {"error": "Please enter an amount"}
    return create_paypal_support_order(amount, token=token)


@app.post("/razorpay-webhook")
async def razorpay_webhook(request: Request):
    """
    Razorpay calls this automatically when a payment succeeds in the
    Checkout.js popup. We verify it's genuine, find the token attached
    in the order notes, and grant 30 days of Pro access.

    This is the ONLY source of truth for activation — the frontend
    never grants Pro on its own.
    """
    raw_body  = await request.body()
    signature = request.headers.get("X-Razorpay-Signature", "")

    if not verify_webhook_signature(raw_body, signature):
        print("Webhook signature invalid — rejecting")
        return {"status": "invalid signature"}

    try:
        data  = json.loads(raw_body)
        event = data.get("event", "")

        if event == "payment.captured":
            payment_entity = data.get("payload", {}).get("payment", {}).get("entity", {})
            payment_id = payment_entity.get("id", "")
            notes      = payment_entity.get("notes", {})

            # Support payments are tagged type="support" when the order is created.
            # These are tips, not subscriptions. We record them and stop here,
            # we never grant Pro access for a support payment.
            if notes.get("type") == "support":
                amount_paise = payment_entity.get("amount", 0)
                record_support_payment(
                    payment_ref=payment_id,
                    amount_paise=amount_paise,
                    name=notes.get("name", ""),
                    message=notes.get("message", "")
                )
                print(f"Webhook: support payment recorded, {payment_id}")

                # Also log this as a conversion in the same analytics
                # system used for everything else, so support tips show
                # up in the admin dashboard's conversion count, not just
                # in the separate support_payments table
                support_token = notes.get("token", "")
                if support_token:
                    await asyncio.to_thread(
                        log_event, support_token, "conversion",
                        {"method": "razorpay_support", "amount_paise": amount_paise}, ""
                    )
                return {"status": "ok"}

            token = notes.get("token", "")

            if token:
                expires = datetime.now() + timedelta(days=30)
                mark_token_as_pro(token, payment_ref=payment_id, expires_at=expires)
                print(f"Webhook: activated 30-day Pro for {token[:12]}... payment {payment_id}")
                # Log this as a conversion. Webhook calls come from Razorpay's
                # own servers, not the customer's browser, so there is no real
                # browser to record here, it will show as Unknown, which is
                # accurate rather than guessed.
                await asyncio.to_thread(log_event, token, "conversion", {"method": "razorpay"}, "")
            else:
                print("Webhook: payment captured but no token found in notes")

        return {"status": "ok"}

    except Exception as e:
        print(f"Webhook processing error: {e}")
        return {"status": "error"}


@app.get("/create-paypal-order")
async def create_paypal_order_route(token: str = ""):
    """
    Step one of PayPal checkout. Creates an order server-side so the
    price cannot be tampered with from the browser. Returns the order_id
    the frontend needs to open the PayPal popup.
    """
    if not token:
        return {"error": "invalid token"}

    # Same resolution as /create-order above — see that comment for why.
    resolved_token = token
    if token.startswith("google_"):
        id_token_str = token[len("google_"):]
        google_uid = verify_google_token(id_token_str)
        if not google_uid:
            return {"error": "google_auth_failed"}
        resolved_token = google_uid

    return create_paypal_order(resolved_token)


@app.post("/capture-paypal-order")
async def capture_paypal_order_route(request: Request):
    """
    Step two of PayPal checkout. Called after the buyer approves in the
    popup. This is the moment the actual charge happens. We do NOT grant
    Pro access here — the webhook below is the real source of truth,
    same pattern as Razorpay. This endpoint just tells PayPal to take
    the money; activation happens independently via webhook.
    """
    try:
        body     = await request.json()
        order_id = body.get("order_id", "")

        if not order_id:
            return {"success": False, "error": "missing order_id"}

        captured = capture_paypal_order(order_id)
        return {"success": captured}

    except Exception as e:
        print(f"capture_paypal_order_route error: {e}")
        return {"success": False, "error": "server error"}


@app.post("/paypal-webhook")
async def paypal_webhook(request: Request):
    """
    PayPal calls this automatically once a capture genuinely completes.
    We verify it's really PayPal (not a fake request), then read the
    token we stored in custom_id, and grant 30 days of Pro access.
    """
    raw_body = await request.body()
    headers  = dict(request.headers)

    if not verify_paypal_webhook(headers, raw_body):
        print("PayPal webhook signature invalid — rejecting")
        return {"status": "invalid signature"}

    try:
        data       = json.loads(raw_body)
        event_type = data.get("event_type", "")

        if event_type == "PAYMENT.CAPTURE.COMPLETED":
            resource = data.get("resource", {})
            payment_id = resource.get("id", "")
            token      = resource.get("custom_id", "")

            # Support payments carry custom_id="support" or
            # "support:<their token>", set that way in
            # create_paypal_support_order. These are tips, not
            # subscriptions, record and stop here, never grant Pro
            # access for a support payment, same guard already used
            # for the Razorpay support flow.
            if token == "support" or token.startswith("support:"):
                real_token = token.split("support:", 1)[1] if token.startswith("support:") else ""

                amount_value = resource.get("amount", {}).get("value", "0")
                try:
                    amount_usd_cents = int(float(amount_value) * 100)
                except ValueError:
                    amount_usd_cents = 0
                record_support_payment(
                    payment_ref=payment_id,
                    amount_paise=amount_usd_cents,  # USD cents here, not INR paise, the column just holds the smallest currency unit either way
                    name="",
                    message="PayPal support payment"
                )
                print(f"PayPal webhook: support payment recorded, {payment_id}")

                # Same analytics logging as the Razorpay support path above
                if real_token:
                    await asyncio.to_thread(
                        log_event, real_token, "conversion",
                        {"method": "paypal_support", "amount_usd_cents": amount_usd_cents}, ""
                    )
                return {"status": "ok"}

            if token:
                expires = datetime.now() + timedelta(days=30)
                mark_token_as_pro(token, payment_ref=payment_id, expires_at=expires)
                print(f"PayPal webhook: activated 30-day Pro for {token[:12]}... payment {payment_id}")
                await asyncio.to_thread(log_event, token, "conversion", {"method": "paypal"}, "")
            else:
                print("PayPal webhook: capture completed but no token in custom_id")

        return {"status": "ok"}

    except Exception as e:
        print(f"PayPal webhook processing error: {e}")
        return {"status": "error"}


@app.post("/redeem-code")
async def redeem_code_route(request: Request):
    """
    Promo code redemption.
    Validates and marks the code as used atomically.
    Grants 30 days of Pro access on success.
    """
    try:
        body  = await request.json()
        code  = body.get("code", "")
        token = body.get("token", "")

        if not code or not token:
            return {"success": False, "error": "missing fields"}

        # Same resolution as /create-order — otherwise a Google user's
        # redeemed Pro access is granted to a token that's never checked again.
        resolved_token = token
        if token.startswith("google_"):
            id_token_str = token[len("google_"):]
            google_uid = verify_google_token(id_token_str)
            if not google_uid:
                return {"success": False, "error": "google_auth_failed"}
            resolved_token = google_uid

        result = redeem_promo_code(code, resolved_token)

        # Only counts as a conversion if the code actually worked
        if result.get("success"):
            await asyncio.to_thread(log_event, resolved_token, "conversion", {"method": "promo"}, request.headers.get("user-agent", ""))

        return result

    except Exception as e:
        print(f"redeem_code error: {e}")
        return {"success": False, "error": "server error"}


@app.get("/admin/generate-code")
async def admin_generate_code(secret: str = "", note: str = ""):
    """
    Private endpoint — only you use this.
    Generates a promo code and returns it.
    Protected by ADMIN_SECRET environment variable.

    Usage: https://signalwatch-r6s8.onrender.com/admin/generate-code?secret=YOUR_SECRET&note=customer+john
    Returns the code to paste into your email.
    """
    if not secret or secret != ADMIN_SECRET:
        # Return 404 not 403 — do not reveal the endpoint exists
        from fastapi import HTTPException
        raise HTTPException(status_code=404, detail="Not found")

    code = generate_promo_code(note=note)
    if not code:
        return {"error": "Could not generate code — check DB connection"}

    return {
        "code":    code,
        "note":    note,
        "message": f"Share this code with the customer. It gives 30 days of Pro access and can only be used once."
    }
async def run_report_job(job_id: int, query: str):
    """
    Runs the full pipeline for one report job: search, rank, insight,
    Signal Agent, Competitor Agent — then writes the result into
    report_jobs. No SSE, no pacing sleeps, no pings — this runs
    as a background task with nothing waiting on a live connection.
    """
    conn = get_db()
    if conn:
        cur = conn.cursor()
        cur.execute(
            "UPDATE report_jobs SET status = 'running', started_at = NOW() WHERE id = %s",
            (job_id,)
        )
        conn.commit()
        cur.close()
        conn.close()

    try:
        clean_query = sanitise_query(query)
        if not clean_query:
            raise ValueError("Empty or invalid query after sanitisation")

        # Same 15-source fetch as /search-stream, run concurrently
        source_jobs = [
            fetch_reddit, fetch_hackernews, fetch_newsapi, fetch_newsdata,
            fetch_rss, fetch_youtube, fetch_trustpilot, fetch_appstore,
            fetch_playstore, fetch_mastodon, fetch_wikipedia,
            fetch_google_news, fetch_bing_news, fetch_bluesky, fetch_firecrawl
        ]
        results_lists = await asyncio.gather(
            *[asyncio.to_thread(fn, clean_query) for fn in source_jobs],
            return_exceptions=True
        )
        all_posts = []
        for r in results_lists:
            if isinstance(r, list):
                all_posts += r

        ranked = await asyncio.to_thread(filter_and_rank, all_posts, clean_query)
        ranked = await asyncio.to_thread(add_semantic_rescue, all_posts, ranked, clean_query)
        insight = await asyncio.to_thread(generate_insight, ranked, clean_query)

        # Signal Agent — one round, same logic as chief_of_staff's loop
        # but with no sleeps and no SSE yields
        think_prompt = f"""You are a chief of staff at a brand intelligence firm.

Query: "{clean_query}"

What we already know from {len(ranked)} signals:
{chr(10).join(f"- {t}" for t in [r["title"] for r in ranked[:8]])}

Identify ONE specific angle that has NOT been covered yet.
It must be something a brand intelligence team would genuinely want to know.
It must be investigable by searching for a specific phrase or company name.

CRITICAL RULES:
- Never use the words loop, cycle, iteration, agent, or investigation in your response
- The angle must be a plain English description of what to find out
- The search_query must be a real search phrase, not a description of a task

Return JSON only:
{{
  "angle": "one plain English sentence describing what to find out",
  "search_query": "3-5 word search phrase",
  "why": "one sentence on why this matters commercially"
}}

No markdown. No backticks. Raw JSON only."""

        think_result = await asyncio.to_thread(
            ai_call, think_prompt, 600, True, "report_signal_angle"
        )
        signal_findings = []
        signal_synthesis = ""
        if think_result:
            investigation = parse_agent_angle(think_result)
            if not investigation:
                try:
                    clean = re.sub(r'```[a-z]*\n?', '', think_result)
                    clean = re.sub(r'```', '', clean).strip()
                    investigation = json.loads(clean)
                except Exception:
                    investigation = {"angle": "broader sentiment patterns", "search_query": clean_query, "why": ""}

            search_query = investigation.get("search_query", clean_query)
            angle = investigation.get("angle", "")
            why = investigation.get("why", "")

            signal_result = await signal_agent(search_query, clean_query)
            signal_findings = filter_agent_findings(signal_result.get("findings", []), search_query)

            if signal_findings:
                findings_text = "\n".join(f"- [{f.get('source','')}] {f.get('title','')}" for f in signal_findings[:8])
                synth_prompt = f"""You are a chief of staff writing a one-paragraph intelligence update.

Original query: "{clean_query}"
Investigation angle: "{angle}"
Why it matters: "{why}"

What the agents found:
{findings_text}

Write exactly 2 sentences.
Sentence 1: What this specific investigation found. Be specific, not generic.
Sentence 2: What it means commercially for the brand or their competitors.

Plain British English. No hedging. No asterisks. No labels. Just 2 sentences."""
                raw_synth = await asyncio.to_thread(ai_call, synth_prompt, 600, True, "report_signal_synthesis")
                signal_synthesis = sanitise_briefing_output(strip_agent_language(strip_markdown(raw_synth))) if raw_synth else ""

        # Competitor Agent — reuses your existing function as-is
        competitive_result = await competitive_agent(clean_query, ranked)

        final_payload = {
            "query": clean_query,
            "total": len(ranked),
            "insight": insight.get("briefing", ""),
            "action": insight.get("action", ""),
            "questions": insight.get("questions", []),
            "results": ranked[:20],
            "signal_agent": {
                "findings": signal_findings[:5],
                "synthesis": signal_synthesis
            },
            "competitor_agent": competitive_result
        }

        conn = get_db()
        if conn:
            cur = conn.cursor()
            cur.execute(
                "UPDATE report_jobs SET status = 'done', result = %s, finished_at = NOW() WHERE id = %s",
                (json.dumps(final_payload), job_id)
            )
            conn.commit()
            cur.close()
            conn.close()

    except Exception as e:
        print(f"run_report_job error (job {job_id}): {e}")
        conn = get_db()
        if conn:
            cur = conn.cursor()
            cur.execute(
                "UPDATE report_jobs SET status = 'failed', error_message = %s, finished_at = NOW() WHERE id = %s",
                (str(e), job_id)
            )
            conn.commit()
            cur.close()
            conn.close()    
@app.get("/")
def home():
    # Simple health check — tells us the server is running
    return {"status": "Signalwatch running — beta"}

@app.post("/report/run")
async def report_run(request: Request):
    """
    Starts a report job in the background and returns immediately with
    a job_id. Authenticated via Authorization: Bearer <mcp api key>,
    same verification as mcp_server.py's tools.
    Body: {"query": "..."}
    """
    auth_header = request.headers.get("authorization", "")
    raw_key = auth_header[7:] if auth_header.lower().startswith("bearer ") else auth_header
    verification = mcp_keys_db.verify_api_key(raw_key.strip())
    if not verification.get("valid"):
        return {"error": f"Authentication failed: {verification.get('reason', 'invalid key')}"}

    key_id = verification["key_id"]
    usage = mcp_keys_db.check_and_increment_usage(key_id, "ai", 15)
    if not usage.get("allowed"):
        return {"error": usage.get("reason", "Rate limit exceeded")}

    body = await request.json()
    query = body.get("query", "")
    clean_query = sanitise_query(query)
    if not clean_query:
        return {"error": "invalid query"}

    conn = get_db()
    if not conn:
        return {"error": "database unavailable"}
    cur = conn.cursor()
    cur.execute(
        "INSERT INTO report_jobs (query, status) VALUES (%s, 'queued') RETURNING id",
        (clean_query,)
    )
    job_id = cur.fetchone()[0]
    conn.commit()
    cur.close()
    conn.close()

    asyncio.create_task(run_report_job(job_id, clean_query))

    return {"job_id": job_id, "status": "queued"}


@app.get("/report/result")
async def report_result(job_id: int):
    """
    Polled by n8n. Returns the current status, and the full result
    once status is 'done'.
    """
    conn = get_db()
    if not conn:
        return {"error": "database unavailable"}
    cur = conn.cursor()
    cur.execute(
        "SELECT status, result, error_message FROM report_jobs WHERE id = %s",
        (job_id,)
    )
    row = cur.fetchone()
    cur.close()
    conn.close()

    if not row:
        return {"error": "job not found"}

    status, result, error_message = row
    response = {"job_id": job_id, "status": status}
    if status == "done":
        response["result"] = result
    if status == "failed":
        response["error"] = error_message
    return response

@app.get("/search-stream")
async def search_stream(query: str, request: Request, token: str = ""):
    # ── What this endpoint does ──────────────────────────────────────────────
    # This is the SSE (Server-Sent Events) version of search.
    # Instead of waiting for all sources to finish before responding,
    # it sends progress updates as each source completes.
    #
    # SSE format: each message must start with "data: " and end with "\n\n"
    # The browser's EventSource API reads these messages automatically.
    #
    # Example of what gets sent:
    # data: {"type": "progress", "source": "youtube", "count": 192}
    # data: {"type": "progress", "source": "newsapi", "count": 26}
    # data: {"type": "complete", "results": [...], "insight": "..."}
    # ─────────────────────────────────────────────────────────────────────────

    # Validate token first — same as regular search
    # Accept either legacy sw_ browser tokens OR new Google g_ tokens
    # Google tokens are verified against Google's servers first
    resolved_token = None

# Sanitise the query first — before rate limiting, before token checks,
    # before anything else. If the query is empty after sanitisation, reject it.
    query = sanitise_query(query)
    if not query:
        async def bad_query():
            yield f"data: {json.dumps({'type': 'error', 'message': 'invalid query'})}\n\n"
        return StreamingResponse(bad_query(), media_type="text/event-stream")
    
    if token and token.startswith("sw_"):
        # Legacy browser token — still works for backwards compat
        resolved_token = token

    elif token and token.startswith("google_"):
        # Frontend sends "google_{id_token}" — we strip the prefix and verify
        id_token_str = token[len("google_"):]
        google_uid = verify_google_token(id_token_str)
        if google_uid:
            resolved_token = google_uid
        else:
            async def invalid_google():
                yield f"data: {json.dumps({'type': 'error', 'message': 'google_auth_failed'})}\n\n"
            return StreamingResponse(invalid_google(), media_type="text/event-stream")

    if not resolved_token:
        async def invalid():
            yield f"data: {json.dumps({'type': 'error', 'message': 'invalid'})}\n\n"
        return StreamingResponse(invalid(), media_type="text/event-stream")

    token = resolved_token  # Use the resolved token for rate limiting below

    # Pro users bypass the daily limit entirely
    # Check Pro status first — Pro users skip the daily free limit
    _user_is_pro = is_pro(token)

    if _user_is_pro:
        # Pro user — check monthly limit of 1000 searches
        pro_count = increment_pro_search_count(token)
        remaining = max(0, 1000 - pro_count)

        if pro_count > 1000:
            # Over monthly limit — soft message, not a hard block
            # Paying customers must never hit a wall with no explanation
            async def pro_limited():
                yield f"data: {json.dumps({'type': 'pro_limit', 'count': pro_count})}\n\n"
            return StreamingResponse(pro_limited(), media_type="text/event-stream")

        # Warning at 900 — sent as a normal SSE event so the frontend can show it
        # The search still proceeds — warning only
        _pro_warning = pro_count >= 900
    else:
        # Free user — apply daily limit as before
        current_count = get_count(token)
        if current_count >= DAILY_LIMIT:
            async def limited():
                yield f"data: {json.dumps({'type': 'limit', 'limit_reached': True})}\n\n"
            return StreamingResponse(limited(), media_type="text/event-stream")
        new_count = increment_count(token)
        remaining = max(0, DAILY_LIMIT - new_count)
        _pro_warning = False

    async def generate():
        # async generator — each source runs in a thread via asyncio.to_thread()
        # asyncio.to_thread() takes a blocking function and runs it in a
        # background thread, then gives control back to the event loop so
        # FastAPI can actually flush the yield to the browser immediately.
        # Without this, the sync requests calls block the event loop and
        # Railway's proxy buffers everything until the function returns.

        all_posts = []
        sources_counts = {}

        yield f"data: {json.dumps({'type': 'start', 'query': query})}\n\n"

        # Log this search for analytics. Runs in a background thread so the
        # database write never delays the actual search results.
        await asyncio.to_thread(log_event, token, "search", {"query": query}, request.headers.get("user-agent", ""))

        # All fifteen sources used to run one after another, each one
        # waited on fully before the next started. RSS alone loops
        # through 25 feeds inside one function call, so a handful of
        # slow feeds could stall everything behind it, even sources that
        # would have come back in under a second. This runs all fifteen
        # at the same time instead, so total wait time is roughly the
        # single slowest source, not the sum of all fifteen.
        #
        # Nothing about WHAT is fetched, scored, or ranked changes here.
        # This only changes the order and timing of the network calls
        # that feed into the same all_posts list as before.
        async def fetch_one_source(source_id, fetch_fn, label):
            try:
                results = await asyncio.to_thread(fetch_fn, query)
            except Exception as e:
                print(f"{source_id} fetch failed: {e}")
                results = []
            return source_id, label, results

        source_jobs = [
            ("reddit",     fetch_reddit,      "Reddit"),
            ("hackernews", fetch_hackernews,  "Tech Forums"),
            ("newsapi",    fetch_newsapi,     "News"),
            ("newsdata",   fetch_newsdata,    "Global News"),
            ("rss",        fetch_rss,         "RSS"),
            ("youtube",    fetch_youtube,     "YouTube"),
            ("trustpilot", fetch_trustpilot,  "Trustpilot"),
            ("appstore",   fetch_appstore,    "App Store"),
            ("playstore",  fetch_playstore,   "Play Store"),
            ("mastodon",   fetch_mastodon,    "Mastodon"),
            ("wikipedia",  fetch_wikipedia,   "Wikipedia"),
            ("googlenews", fetch_google_news, "Google News"),
            ("bingnews",   fetch_bing_news,   "Bing News"),
            ("bluesky",    fetch_bluesky,     "Bluesky"),
            ("firecrawl",  fetch_firecrawl,   "Editorial Coverage"),
        ]

        # Every fetch starts immediately, all at once. asyncio.as_completed
        # then yields each one's result the moment THAT source finishes,
        # in whichever order they actually come back, not the fixed order
        # in the list above. This is what keeps the progress bar updating
        # live as sources land, instead of going silent while everything
        # runs, and it's what stops slow sources blocking fast ones.
        tasks = [
            asyncio.create_task(fetch_one_source(source_id, fetch_fn, label))
            for source_id, fetch_fn, label in source_jobs
        ]

        for finished in asyncio.as_completed(tasks):
            source_id, label, results = await finished
            all_posts += results
            sources_counts[source_id] = len(results)
            yield f"data: {json.dumps({'type': 'progress', 'source': source_id, 'count': len(results), 'label': label})}\n\n"

        yield f"data: {json.dumps({'type': 'analysing', 'message': 'Ranking and filtering signals'})}\n\n"

        ranked  = await asyncio.to_thread(filter_and_rank, all_posts, query)
        ranked  = await asyncio.to_thread(add_semantic_rescue, all_posts, ranked, query)

        # This is genuinely where the slow part starts — the AI briefing
        # call, sometimes with a retry and several model attempts behind
        # it. Announcing it here, before generate_insight runs, means the
        # frontend can show SYNTHESIZING for as long as this actually
        # takes, instead of faking it for two seconds after the fact.
        yield f"data: {json.dumps({'type': 'synthesizing', 'message': 'Writing intelligence briefing'})}\n\n"

        insight = await asyncio.to_thread(generate_insight, ranked, query)

        final = {
            "type":                "complete",
            "pro_warning":         _pro_warning,   # True if Pro user is near monthly limit
            "is_pro":              _user_is_pro,   # Lets frontend show "this month" vs "today"
            "query":               query,
            "total":               len(ranked),
            "searches_remaining":  remaining,
            "sources":             sources_counts,
            "insight":             insight.get("briefing", "") if isinstance(insight, dict) else insight,
            "action":              insight.get("action", "")   if isinstance(insight, dict) else "",
            "questions":           insight.get("questions", []) if isinstance(insight, dict) else [],
            "patterns":            insight.get("patterns", [])  if isinstance(insight, dict) else [],
            "cooccurrences_found": insight.get("cooccurrences_found", 0) if isinstance(insight, dict) else 0,
            "source_examples":     insight.get("source_examples", []) if isinstance(insight, dict) else [],
            "results":             ranked[:20],
            "word_frequencies":    get_word_frequencies(ranked[:50]),
            "mentions_timeline":   build_mentions_timeline(ranked)
        }
        yield f"data: {json.dumps(final)}\n\n"

        # ── CHIEF OF STAFF AGENT ──────────────────────────────────────────────
        # Starts after the main results are delivered to the user.
        # Runs continuously while the SSE connection stays open.
        # The connection stays open as long as the user is on the page.
        # When they leave, the browser closes the connection and this stops.
        # max_loops=3 means up to 3 investigation cycles (~3 minutes total)
        # Back to 3 rounds. All 3 agents matter for the product, and
        # missing one looks broken to the person using it, worse than
        # the search simply taking a bit longer to fully finish
        # Reduced from 3 loops to 1. Loops 2 and 3 ran 3-4 minutes after
        # the customer already had their briefing, in the background,
        # and were consuming roughly half of all the AI calls in a
        # single search for the least essential part of the product.
        # Loop 1 still runs and still gives one useful extra finding.
        async for agent_event in chief_of_staff(query, ranked, max_loops=1):
            yield agent_event

    return StreamingResponse(
        generate(),
        media_type="text/event-stream",
        headers={
            # These headers are required for SSE to work properly
            # Cache-Control: no-cache means do not store these events
            # Connection: keep-alive keeps the connection open while streaming
            "Cache-Control": "no-cache",
            "Connection":    "keep-alive",
            "X-Accel-Buffering": "no"  # Tells nginx not to buffer — send immediately
        }
    )

@app.get("/search")
def search(query: str, request: Request, token: str = ""):
    # Main search endpoint — called by the frontend when user searches
    # query: what the user typed
    # request: contains information about who is making the request
    # token: the browser's unique identifier (for rate limiting)

    # Validate the token — must start with "sw_"
    # Same sanitisation as the streaming endpoint — clean the query first
    query = sanitise_query(query)
    if not query:
        return {"error": "invalid query"}
    resolved_token = None
    if token and token.startswith("sw_"):
        resolved_token = token
    elif token and token.startswith("google_"):
        id_token_str = token[len("google_"):]
        google_uid = verify_google_token(id_token_str)
        if google_uid:
            resolved_token = google_uid
        else:
            return {"error": "google_auth_failed", "limit_reached": False}
    if not resolved_token:
        return {"error": "invalid", "limit_reached": True}
    token = resolved_token

    # Check how many searches this token has done today
    current_count = get_count(token)

    if current_count >= DAILY_LIMIT:
        return {"error": "limit", "limit_reached": True}

    # Add 1 to their count and get the new total
    new_count = increment_count(token)
    remaining = max(0, DAILY_LIMIT - new_count)
    print(f"Token search {new_count}/{DAILY_LIMIT}")

    # Log this search for analytics
    log_event(token, "search", {"query": query}, request.headers.get("user-agent", ""))

    # Fetch from all sources simultaneously (Python runs them in sequence
    # but each has a timeout so slow sources do not block fast ones)
    reddit     = fetch_reddit(query)
    hn         = fetch_hackernews(query)
    newsapi    = fetch_newsapi(query)
    newsdata   = fetch_newsdata(query)
    rss        = fetch_rss(query)
    youtube    = fetch_youtube(query)
    mastodon   = fetch_mastodon(query)
    bluesky    = fetch_bluesky(query)
    wikipedia  = fetch_wikipedia(query)
    trustpilot = fetch_trustpilot(query)
    appstore   = fetch_appstore(query)
    playstore  = fetch_playstore(query)
    googlenews = fetch_google_news(query)
    bingnews   = fetch_bing_news(query)

    # Combine all results into one big list
    # The + operator joins lists together
    all_posts = (reddit + hn + newsapi + newsdata + rss +
                 youtube + mastodon + wikipedia + trustpilot +
                 appstore + playstore + googlenews + bingnews + bluesky)

    print(f"Total: {len(all_posts)} — Reddit:{len(reddit)} HN:{len(hn)} "
      f"News:{len(newsapi)} NewsData:{len(newsdata)} RSS:{len(rss)} "
      f"YT:{len(youtube)} Mastodon:{len(mastodon)} Wiki:{len(wikipedia)} "
      f"Trustpilot:{len(trustpilot)} AppStore:{len(appstore)} "
      f"PlayStore:{len(playstore)} GNews:{len(googlenews)} BNews:{len(bingnews)} Bluesky:{len(bluesky)}")

    ranked  = filter_and_rank(all_posts, query)
    ranked  = add_semantic_rescue(all_posts, ranked, query)
    insight = generate_insight(ranked, query)

    # Return everything as JSON — the frontend reads this
    return {
        "query":             query,
        "total":             len(ranked),
        "searches_remaining": remaining,
        "sources": {
            "reddit":     len(reddit),
            "hackernews": len(hn),
            "newsapi":    len(newsapi),
            "newsdata":   len(newsdata),
            "rss":        len(rss),
            "youtube":    len(youtube),
            "mastodon":   len(mastodon),
            "wikipedia":  len(wikipedia),
            "trustpilot": len(trustpilot),
            "appstore":   len(appstore),
            "playstore":  len(playstore),
            "googlenews": len(googlenews),
            "bingnews":   len(bingnews),
            "bluesky":    len(bluesky)
        },
        # insight is a dict — we extract briefing and questions separately
                "insight":           insight.get("briefing", "") if isinstance(insight, dict) else insight,
        "action":   insight.get("action", "") if isinstance(insight, dict) else "",
        "questions":         insight.get("questions", []) if isinstance(insight, dict) else [],
        "patterns_detected": insight.get("patterns", []) if isinstance(insight, dict) else [],
        "source_examples":   insight.get("source_examples", []) if isinstance(insight, dict) else [],
        "results":           ranked[:20],
        "word_frequencies":  get_word_frequencies(ranked[:50]),
        "mentions_timeline": build_mentions_timeline(ranked)
    }

# ─── WEBSITE EVOLUTION (isolated feature, does not touch mention search) ──────
# Everything here is additive. No existing function, route, or variable
# above this point is read or modified. website_evolution.py has zero
# import-time dependency on this file — it only imports app.py's
# ai_call/strip_markdown/sanitise_briefing_output LOCALLY, inside its
# own summarize_evolution() function, at call time.

@app.get("/website-evolution")
async def website_evolution_endpoint(domain: str, request: Request):
    import website_evolution as we

    domain = domain.strip().lower()

    async def generate():
        # ── Rate limit check ──────────────────────────────────────────────
        client_ip = request.headers.get("X-Forwarded-For", "").split(",")[0].strip()
        if not client_ip:
            client_ip = request.client.host if request.client else "unknown"

        allowed = rate_limits_db.check_and_increment_rate_limit(client_ip, "evolution", _EVOLUTION_HOURLY_LIMIT)
        if not allowed:
            yield f"data: {json.dumps({'type': 'error', 'message': f'Rate limit reached: {_EVOLUTION_HOURLY_LIMIT} domain checks per hour. Try again later.'})}\n\n"
            return

        # ── Input validation — reject garbage before any network call ────
        if not we.is_valid_domain(domain):
            yield f"data: {json.dumps({'type': 'error', 'message': 'Please enter a valid domain, e.g. stripe.com'})}\n\n"
            return

        yield f"data: {json.dumps({'type': 'progress', 'stage': 'sampling', 'message': 'Sampling historical snapshots...'})}\n\n"
        # ... rest unchanged

        if not domain:
            yield f"data: {json.dumps({'type': 'error', 'message': 'Domain required'})}\n\n"
            return

        yield f"data: {json.dumps({'type': 'progress', 'stage': 'sampling', 'message': 'Sampling historical snapshots...'})}\n\n"
        records = await asyncio.to_thread(we.query_cdx_sampled, domain)
        # ... rest of generate() stays exactly as it was

        if not records:
            yield f"data: {json.dumps({'type': 'complete', 'domain': domain, 'timeline': [], 'briefing': 'No historical data found for this domain.', 'pages_found': 0, 'changes_detected': 0})}\n\n"
            return 

        yield f"data: {json.dumps({'type': 'progress', 'stage': 'dedup', 'message': f'Found {len(records)} snapshots, removing duplicates...'})}\n\n"
        deduped = we.dedup_snapshots(records)

        yield f"data: {json.dumps({'type': 'progress', 'stage': 'fetching', 'message': f'Fetching content for {min(len(deduped), 30)} pages...'})}\n\n"
        fetched = await asyncio.to_thread(we.bounded_fetch_all, deduped, 30)

        yield f"data: {json.dumps({'type': 'progress', 'stage': 'grouping', 'message': 'Grouping snapshots by page...'})}\n\n"
        groups = we.group_and_sort_by_url(fetched)
        changes = we.detect_changes(groups)

        yield f"data: {json.dumps({'type': 'progress', 'stage': 'summarising', 'message': 'Generating summary...'})}\n\n"
        summary = await asyncio.to_thread(we.summarize_evolution, changes, domain)

        yield f"data: {json.dumps({'type': 'complete', 'domain': domain, 'pages_found': len(groups), 'changes_detected': len(changes), 'timeline': summary.get('timeline', []), 'briefing': summary.get('briefing', '')})}\n\n"

    return StreamingResponse(
        generate(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no"
        }
    )