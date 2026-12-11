"""
Fetch Facebook Page + Instagram analytics from the Meta Graph API.

Saves JSON files to data/ for dashboard.py to read.

Usage:
    python3 fetch.py
"""

import json
import os
import re
import sys
import time
import warnings
from datetime import datetime, timedelta, timezone

warnings.filterwarnings("ignore", message=".*LibreSSL.*")
warnings.filterwarnings("ignore", message=".*NotOpenSSLWarning.*")

import requests

from config import API_VERSION, DATA_DIR, IG_ACCOUNT_ID, PAGE_ID, TOKEN_FILE
import creds

BASE = f"https://graph.facebook.com/{API_VERSION}"


# ── Helpers ──────────────────────────────────────────────────────────────────

def load_token():
    if not os.path.exists(TOKEN_FILE):
        print(f"ERROR: {TOKEN_FILE} not found. Run setup_token.py first.")
        sys.exit(1)
    with open(TOKEN_FILE) as f:
        return f.read().strip()


TIMEOUT = 30
RETRIES = 3


def _get(url, token, params=None):
    """requests.get with timeout and retries on network errors.

    The token goes in a header, never the URL: network errors print the full URL,
    which would put the token in logs and failure emails.
    """
    headers = {"Authorization": f"Bearer {token}"}
    for attempt in range(RETRIES):
        try:
            return requests.get(url, params=params, headers=headers, timeout=TIMEOUT)
        except (requests.exceptions.Timeout, requests.exceptions.ConnectionError) as e:
            if attempt < RETRIES - 1:
                wait = 5 * (attempt + 1)
                print(f"  Network error, retrying in {wait}s... ({e})")
                time.sleep(wait)
            else:
                raise


def _strip_token(data):
    """Remove the token Meta adds to its next/previous page links."""
    paging = data.get("paging")
    if isinstance(paging, dict):
        for key in ("next", "previous"):
            if isinstance(paging.get(key), str):
                paging[key] = re.sub(r"(?<=[?&])access_token=[^&]*&?", "", paging[key])
    return data


def get(path, params, token):
    # Retry errors Meta flags as temporary ("unexpected error, please retry later").
    for attempt in range(RETRIES):
        data = _get(f"{BASE}/{path}", token, params=params).json()
        if "error" not in data:
            return _strip_token(data)
        err = data["error"]
        msg = err.get("message", "unknown error")
        transient = err.get("is_transient") or err.get("code") in (1, 2)
        if transient and attempt < RETRIES - 1:
            print(f"  Temporary API error [{path}] (attempt {attempt + 1}/{RETRIES}), retrying: {msg}")
            time.sleep(10 * (attempt + 1))
            continue
        print(f"  API error [{path}]: {msg}")
        return None


def get_paged(path, params, token, limit=50):
    results = []
    data = get(path, params, token)
    if not data:
        return None
    results.extend(data.get("data", []))
    while "paging" in data and "next" in data.get("paging", {}) and len(results) < limit:
        r = _get(data["paging"]["next"], token)
        data = _strip_token(r.json())
        if "error" in data:
            break
        results.extend(data.get("data", []))
        time.sleep(0.1)
    return results[:limit]


def save(filename, data):
    if data is None:
        print(f"  Skipped {filename} (keeping previous data)")
        return
    os.makedirs(DATA_DIR, exist_ok=True)
    path = os.path.join(DATA_DIR, filename)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
    count = len(data) if isinstance(data, list) else "dict"
    print(f"  Saved {filename} ({count})")


def append_history(filename, record):
    """Append a snapshot record to an accumulating history file."""
    path = os.path.join(DATA_DIR, filename)
    os.makedirs(DATA_DIR, exist_ok=True)
    history = []
    if os.path.exists(path):
        with open(path) as f:
            history = json.load(f)
    today = record.get("date", datetime.now(timezone.utc).strftime("%Y-%m-%d"))
    history = [h for h in history if h.get("date") != today]
    history.append(record)
    history.sort(key=lambda x: x.get("date", ""))
    with open(path, "w") as f:
        json.dump(history, f, indent=2)
    print(f"  Updated {filename} ({len(history)} snapshots)")


# ── Facebook ─────────────────────────────────────────────────────────────────

def fetch_fb_page(token):
    print("Facebook: page info")
    page = get(PAGE_ID, {
        "fields": "id,name,fan_count,followers_count,link,about",
    }, token)
    if page:
        append_history("fb_fan_history.json", {
            "date": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
            "fan_count": page.get("fan_count", 0),
        })
    return page


def fetch_fb_insights(token):
    """Daily Page insights for the last ~2 years (views, viewers, visits, engagement, new follows).

    Meta allows ~93 days per request, so this pulls 90-day chunks. Two years lets the
    dashboard compare any period (up to 365 days) with the one before it.
    """
    print("Facebook: page insights")
    metrics = ("page_media_view", "page_total_media_view_unique", "page_views_total",
               "page_post_engagements", "page_daily_follows_unique")
    now = datetime.now(timezone.utc)
    # Start from the last saved data so a failed request keeps yesterday's numbers
    # instead of blanking a chart. Fresh values overwrite the old ones below.
    result = {m: {} for m in metrics}
    try:
        with open(os.path.join(DATA_DIR, "fb_insights.json")) as f:
            for m, rows in json.load(f).items():
                if m in result:
                    result[m] = {r["end_time"]: r["value"] for r in rows}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        pass
    oldest = (now - timedelta(days=720)).strftime("%Y-%m-%d")
    for chunk in range(8):                      # 8 x 90 days
        end   = now - timedelta(days=90 * chunk)
        start = end - timedelta(days=90)
        for metric in metrics:
            data = get(f"{PAGE_ID}/insights", {
                "metric": metric, "period": "day",
                "since": int(start.timestamp()), "until": int(end.timestamp()),
            }, token)
            rows = (data or {}).get("data", [])
            for v in (rows[0].get("values", []) if rows else []):
                result[metric][v["end_time"]] = v.get("value", 0) or 0
        time.sleep(0.1)
    if not any(result.values()):
        return None
    return {m: [{"end_time": k, "value": v} for k, v in sorted(vals.items()) if k[:10] >= oldest]
            for m, vals in result.items()}


def fetch_fb_posts(token):
    print("Facebook: posts")
    fields = (
        "id,message,story,created_time,full_picture,permalink_url,"
        "reactions.limit(0).summary(true),"
        "comments.limit(0).summary(true),"
        "shares,"
        "attachments{type,media_type,title}"
    )
    posts = get_paged(f"{PAGE_ID}/posts", {
        "fields": fields,
        "limit": 3,
    }, token, limit=30)

    if posts is None:
        return None

    for post in posts:
        post["reaction_count"] = (
            post.get("reactions", {}).get("summary", {}).get("total_count", 0)
        )
        post["comment_count"] = (
            post.get("comments", {}).get("summary", {}).get("total_count", 0)
        )
        post["share_count"] = post.get("shares", {}).get("count", 0)

    print(f"  Fetched {len(posts)} posts")
    return posts


# ── Instagram ─────────────────────────────────────────────────────────────────

def fetch_ig_account(token):
    print("Instagram: account info")
    account = get(IG_ACCOUNT_ID, {
        "fields": "id,name,username,biography,followers_count,media_count,website",
    }, token)
    if account:
        append_history("ig_follower_history.json", {
            "date": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
            "followers_count": account.get("followers_count", 0),
        })
    return account


def fetch_ig_insights(token):
    print("Instagram: account insights")
    until = datetime.now(timezone.utc)
    since_30 = until - timedelta(days=30)

    result = {"monthly": None}
    followers = get(f"{IG_ACCOUNT_ID}/insights", {
        "metric": "follower_count",
        "period": "day",
        "since": int(since_30.timestamp()),
        "until": int(until.timestamp()),
    }, token)
    result["follower_history"] = followers

    return result


def fetch_ig_daily(token, days=365):
    """Daily Instagram views / reach / engaged accounts / profile visits.

    Meta only reports `views` as a total for a time window (not a daily series), so this
    asks for one day at a time and accumulates the results in ig_daily.json. The first run
    backfills `days` days (a few minutes); later runs only fetch new days plus the last 3
    (recent days can still be adjusted by Meta).
    """
    print("Instagram: daily insights")
    path = os.path.join(DATA_DIR, "ig_daily.json")
    daily = {}
    if os.path.exists(path):
        with open(path) as f:
            daily = json.load(f)

    today = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    wanted = [(today - timedelta(days=i)) for i in range(1, days + 1)]   # skip today (partial)
    recent = {d.strftime("%Y-%m-%d") for d in wanted[:3]}
    todo = [d for d in wanted if d.strftime("%Y-%m-%d") not in daily or d.strftime("%Y-%m-%d") in recent]
    print(f"  Fetching {len(todo)} day(s)...")

    fetched = 0
    for d in todo:
        data = get(f"{IG_ACCOUNT_ID}/insights", {
            "metric": "views,reach,accounts_engaged,profile_views",
            "period": "day", "metric_type": "total_value",
            "since": int(d.timestamp()),
            "until": int((d + timedelta(days=1)).timestamp()),
        }, token)
        if data and data.get("data"):
            daily[d.strftime("%Y-%m-%d")] = {
                row["name"]: row.get("total_value", {}).get("value", 0) or 0
                for row in data["data"]}
            fetched += 1
        time.sleep(0.1)
    if not daily or (todo and fetched == 0):
        return None
    return daily


def fetch_ig_media(token):
    print("Instagram: media")
    media = get_paged(f"{IG_ACCOUNT_ID}/media", {
        "fields": (
            "id,caption,media_type,media_product_type,"
            "media_url,thumbnail_url,timestamp,"
            "like_count,comments_count,permalink"
        ),
        "limit": 25,
    }, token, limit=60)

    print(f"  Fetching insights for {len(media)} posts...")
    for item in media:
        mtype  = item.get("media_type", "")
        mptype = item.get("media_product_type", "")

        if mptype == "REELS":
            metric = "reach,total_interactions,likes,comments,saved,shares,reposts,views"
        elif mtype == "CAROUSEL_ALBUM":
            metric = "reach,total_interactions,likes,comments,saved,shares,reposts"
        elif mtype == "VIDEO":
            metric = "reach,video_views,total_interactions,likes,comments,saved,shares,reposts"
        elif mtype == "IMAGE":
            metric = "reach,total_interactions,likes,comments,saved,shares,reposts"
        else:
            continue

        ins = get(f"{item['id']}/insights", {"metric": metric}, token)
        if ins and "data" in ins:
            for row in ins["data"]:
                if "value" in row:
                    item[row["name"]] = row["value"]
                else:
                    vals = row.get("values", [])
                    item[row["name"]] = vals[0].get("value", 0) if vals else 0
        time.sleep(0.05)

    return media


# ── Mailchimp ────────────────────────────────────────────────────────────────

def fetch_mailchimp(count=10):
    print("Mailchimp: recent campaigns")
    api_key = creds.get_mailchimp_api_key()
    dc = api_key.split("-")[-1]
    base = f"https://{dc}.api.mailchimp.com/3.0"

    r = requests.get(
        f"{base}/campaigns",
        params={
            "status": "sent",
            "count": count,
            "sort_field": "send_time",
            "sort_dir": "DESC",
            "fields": "campaigns.id,campaigns.settings.subject_line,campaigns.settings.title,campaigns.send_time,campaigns.emails_sent,campaigns.report_summary",
        },
        auth=("user", api_key),
    )
    data = r.json()
    if "detail" in data or r.status_code != 200:
        print(f"  API error: {data.get('detail', r.status_code)}")
        return None

    campaigns = []
    for c in data.get("campaigns", []):
        rs = c.get("report_summary") or {}
        campaigns.append({
            "id":            c.get("id", ""),
            "subject":       c.get("settings", {}).get("subject_line", "(no subject)"),
            "title":         c.get("settings", {}).get("title", ""),
            "send_time":     c.get("send_time", ""),
            "emails_sent":   c.get("emails_sent", 0),
            "open_rate":     rs.get("open_rate", 0),
            "unique_opens":  rs.get("unique_opens", 0),
            "click_rate":    rs.get("click_rate", 0),
            "unique_clicks": rs.get("unique_clicks", 0),
        })

    print(f"  Fetched {len(campaigns)} campaigns")
    return campaigns


# ── Main ─────────────────────────────────────────────────────────────────────

def main():
    token = load_token()
    failed = []

    fb_page  = fetch_fb_page(token);  save("fb_page.json",  fb_page)
    fb_posts = fetch_fb_posts(token); save("fb_posts.json", fb_posts)
    if fb_page  is None: failed.append("Facebook page info")
    if fb_posts is None: failed.append("Facebook posts")
    fb_insights = fetch_fb_insights(token); save("fb_insights.json", fb_insights)
    if fb_insights is None: failed.append("Facebook insights")

    ig_account  = fetch_ig_account(token);  save("ig_account.json",  ig_account)
    ig_insights = fetch_ig_insights(token); save("ig_insights.json", ig_insights)
    ig_media    = fetch_ig_media(token);    save("ig_media.json",    ig_media)
    ig_daily    = fetch_ig_daily(token);    save("ig_daily.json",    ig_daily)
    if ig_account  is None: failed.append("Instagram account info")
    if ig_insights is None: failed.append("Instagram insights")
    if ig_media    is None: failed.append("Instagram media")
    if ig_daily    is None: failed.append("Instagram daily insights")

    # Mailchimp
    mc_campaigns = fetch_mailchimp(); save("mailchimp_campaigns.json", mc_campaigns)
    if mc_campaigns is None: failed.append("Mailchimp campaigns")

    print("\nDone. Run: python3 dashboard.py")

    import json as _json
    _script_dir = os.path.dirname(os.path.abspath(__file__))
    _status = {
        "last_run": datetime.now(timezone.utc).isoformat(),
        "success": len(failed) == 0,
        "failed": failed,
        "error": None,
        "details": {},
    }
    with open(os.path.join(_script_dir, "run_status.json"), "w") as _f:
        _json.dump(_status, _f)


if __name__ == "__main__":
    try:
        main()
    except Exception as _e:
        import json as _json, traceback as _tb
        _script_dir = os.path.dirname(os.path.abspath(__file__))
        _status = {
            "last_run": datetime.now(timezone.utc).isoformat(),
            "success": False,
            "error": str(_e),
            "details": {},
        }
        with open(os.path.join(_script_dir, "run_status.json"), "w") as _f:
            _json.dump(_status, _f)
        _tb.print_exc()
        sys.exit(1)
