import datetime
import html
import json
import os
import sys
import time
import urllib.request
import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser

import discord
from googleapiclient.discovery import build

# --- CONFIGURATION ---
POLL_NORMAL = 15 * 60   # idle polling interval
POLL_FAST = 30          # polling interval when a premiere is imminent
FAST_WINDOW = 20 * 60   # switch to fast polling this long before a start time

CHANNEL_ID = os.environ.get('YOUTUBE_CHANNEL_ID', '').strip()
YOUTUBE_NAME = os.environ.get('YOUTUBE_NAME', 'YouTube Notifier')

API_KEY = os.environ.get('YOUTUBE_API_KEY', '').strip()
WEBHOOK_URL = os.environ.get('DISCORD_WEBHOOK_URL', '').strip()

# Uploads playlist ID: swap leading 'UC' for 'UU'.
if not CHANNEL_ID.startswith('UC'):
    raise ValueError(f"Channel ID must start with 'UC', got: {CHANNEL_ID}")
UPLOADS_PLAYLIST_ID = 'UU' + CHANNEL_ID[2:]

DISCORD_LIMIT = 2000

# Playlist items to inspect per poll. Max 50, same 1-unit quota cost as 5.
# Scheduled premieres sit at the top of the uploads playlist until they air,
# so a small window gets crowded out and misses real uploads.
LOOKBACK = 150
PAGE_SIZE = 50          # YouTube's hard per-request cap

# Only post videos that went public within this window. Anything older
# found in the lookback is recorded silently instead of posted, so widening
# LOOKBACK never floods the channel with back catalogue.
MAX_AGE_HOURS = 48

# Canary. Scheduled premieres sit deep in the uploads playlist and sink
# further as more are queued. Once one nears the edge of LOOKBACK it is
# about to fall out of view and be missed silently, which is the failure
# this warns about. Raise LOOKBACK when it fires.
CANARY_AT = int(LOOKBACK * 0.8)

# Substack. Empty SUBSTACK_FEED disables this half entirely.
SUBSTACK_FEED = os.environ.get(
    'SUBSTACK_FEED_URL', '').strip()
SUBSTACK_NAME = os.environ.get('SUBSTACK_NAME', 'Blog')  # webhook display name for blog posts
SUBSTACK_INTERVAL = 10 * 60      # do not hammer the feed during fast YouTube polling
USER_AGENT = 'yt-discord-bot/1.0 (+personal Discord notifier)'

# Characters of the YouTube description to keep. The embed shows the rest.
DESCRIPTION_LIMIT = 200

if not API_KEY:
    raise SystemExit("YOUTUBE_API_KEY unset or empty. Did you export it?")
if not WEBHOOK_URL:
    raise SystemExit("DISCORD_WEBHOOK_URL unset or empty.")

youtube = build('youtube', 'v3', developerKey=API_KEY, static_discovery=False)


def utcnow():
    return datetime.datetime.now(datetime.timezone.utc)


def parse_ts(value):
    """Parse a YouTube RFC3339 timestamp. Returns None on anything unexpected."""
    if not value:
        return None
    try:
        return datetime.datetime.fromisoformat(value.replace('Z', '+00:00'))
    except ValueError:
        return None


def summarize(description: str, limit: int = DESCRIPTION_LIMIT) -> str:
    """Collapse the description to a single short blockquote line.

    YouTube descriptions carry the full show notes, links, and credits.
    Posting all of it buries the link and swamps the channel, so keep only
    the opening and let the YouTube embed supply the rest.
    """
    text = " ".join(description.split())
    if not text:
        return ""

    if len(text) > limit:
        cut = text[:limit]
        # Break on a word boundary if there is a reasonable one.
        space = cut.rfind(" ")
        if space > limit * 0.6:
            cut = cut[:space]
        text = cut.rstrip(" ,;:-") + " ..."

    return f"> {text}"


def build_message(vid: dict) -> str:
    """Same format for uploads, premieres, and live streams."""
    title = f"**{vid['title']}**"
    link = vid.get('url') or f"https://www.youtube.com/watch?v={vid['id']}"
    description = summarize(vid['description'])

    parts = [title]
    if description:
        parts.append(description)
    message = "\n".join(parts) + f"\n{link}"

    # Backstop. Should never trigger with the summary above.
    if len(message) > DISCORD_LIMIT:
        message = f"{title}\n{link}"

    return message


def sync_webhook(vid: dict, username: str = YOUTUBE_NAME) -> bool:
    """Returns True only if Discord accepted the message."""
    try:
        webhook = discord.SyncWebhook.from_url(WEBHOOK_URL)
        webhook.send(build_message(vid), username=username)
        return True
    except Exception as e:
        print(f"Webhook Error: {e}")
        return False


def get_recent_uploads(playlist_id, count=LOOKBACK):
    """Walk the uploads playlist, following nextPageToken up to `count`.

    Costs 1 quota unit per page regardless of page size, so the page count
    is the only thing that matters: 150 items is 3 units.
    """
    items = []
    page_token = None
    more_available = False

    while len(items) < count:
        response = youtube.playlistItems().list(
            part='snippet',
            playlistId=playlist_id,
            maxResults=min(PAGE_SIZE, count - len(items)),
            pageToken=page_token,
        ).execute()

        items.extend(response.get('items', []))
        page_token = response.get('nextPageToken')
        if not page_token:
            break
    else:
        # Loop hit the limit rather than running out of pages.
        more_available = bool(page_token)

    vids = []
    for position, item in enumerate(items):
        snippet = item['snippet']
        rid = snippet.get('resourceId', {})
        if rid.get('kind') != 'youtube#video':
            continue
        vids.append({
            'id': rid['videoId'],
            'title': html.unescape(snippet['title']),
            'description': html.unescape(snippet['description']),
            'date': snippet['publishedAt'],
            # Depth in the uploads playlist. Drives the canary.
            'position': position,
        })

    # Oldest first, so a backlog posts in chronological order.
    vids.sort(key=lambda v: v['date'])

    # truncated: pages remained when we stopped, so there is more we
    # cannot see without raising LOOKBACK.
    return vids, more_available


def _pending(vid, start):
    return {'title': vid['title'], 'start': start, 'position': vid.get('position', 0)}


def classify(vids):
    """Split candidates into ready-to-post and still-pending.

    Returns (ready, pending). Each ready video gains a 'state' key:
    'upload', 'live_premiere', or 'live_stream'. Pending entries are
    (title, scheduled_start_datetime_or_None) for premieres that have not
    begun; they are deliberately NOT stored, so they post once they start.

    Costs 1 extra quota unit per cycle.
    """
    if not vids:
        return [], []

    # videos.list accepts at most 50 ids per call.
    meta = {}
    for start in range(0, len(vids), PAGE_SIZE):
        batch = vids[start:start + PAGE_SIZE]
        response = youtube.videos().list(
            part='snippet,status,liveStreamingDetails',
            id=','.join(v['id'] for v in batch)
        ).execute()
        meta.update({item['id']: item for item in response.get('items', [])})
    ready, pending = [], []

    for vid in vids:
        item = meta.get(vid['id'])
        if item is None:
            pending.append(_pending(vid, None))
            continue

        if item['status'].get('privacyStatus') != 'public':
            pending.append(_pending(vid, None))
            continue

        broadcast = item['snippet'].get('liveBroadcastContent', 'none')
        details = item.get('liveStreamingDetails', {})

        if broadcast == 'upcoming':
            pending.append(_pending(vid, parse_ts(details.get('scheduledStartTime'))))
            continue

        if broadcast == 'live':
            # Distinguishes a premiere from an impromptu stream. Used only
            # in the log line; the Discord post is identical either way.
            vid['state'] = 'live_premiere' if details.get('scheduledStartTime') else 'live_stream'
        else:
            vid['state'] = 'upload'

        # When the video actually became watchable. For premieres and
        # streams that is the broadcast start; the snippet publishedAt can
        # reflect scheduling time instead, weeks earlier.
        # Stored as an ISO string: the dict is JSON-dumped into the store.
        went_public = (
            parse_ts(details.get('actualStartTime'))
            or parse_ts(item['snippet'].get('publishedAt'))
        )
        vid['went_public'] = went_public.isoformat() if went_public else None

        ready.append(vid)

    return ready, pending


def check_canary(pending, truncated, already_warned):
    """Warn once per run when a pending premiere nears the lookback edge.

    Returns the updated already_warned flag. Nothing to warn about when the
    playlist was not truncated, since then the whole channel is in view.
    """
    if not truncated or not pending:
        return already_warned

    deepest = max(pending, key=lambda e: e['position'])
    if deepest['position'] < CANARY_AT:
        return already_warned

    if not already_warned:
        print(
            f"WARNING: pending premiere at playlist position {deepest['position']} "
            f"of {LOOKBACK} (threshold {CANARY_AT}): {deepest['title']}. "
            f"Raise LOOKBACK before it falls out of view.",
            file=sys.stderr, flush=True,
        )
    return True


def is_fresh(vid) -> bool:
    """Live content is always fresh. Otherwise check the go-public time."""
    if vid.get('state', '').startswith('live'):
        return True
    ts = parse_ts(vid.get('went_public'))
    if ts is None:
        return True  # unknown age: prefer posting over silently missing
    age = (utcnow() - ts).total_seconds()
    return age <= MAX_AGE_HOURS * 3600


def next_interval(pending):
    """Sleep long when idle, short when a premiere is about to start."""
    if not pending:
        return POLL_NORMAL

    now = utcnow()
    soonest = None
    for entry in pending:
        start = entry['start']
        if start is None:
            continue
        delta = (start - now).total_seconds()
        if soonest is None or delta < soonest:
            soonest = delta

    if soonest is None:
        # Pending, but no usable start time. Check moderately often.
        return min(POLL_NORMAL, 5 * 60)

    if soonest <= FAST_WINDOW:
        # Inside the window, or the start time has passed and YouTube has not
        # flipped the flag yet. Either way, poll hard.
        return POLL_FAST

    # Sleep until the fast window opens, capped at the normal interval.
    return min(POLL_NORMAL, soonest - FAST_WINDOW)


class _Stripper(HTMLParser):
    """Flatten Substack's HTML description into plain text."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []

    def handle_data(self, data):
        self.parts.append(data)

    def text(self):
        # Join with a space, not empty string: adjacent block elements would
        # otherwise run together as "end of one.Start of next".
        return " ".join(" ".join(self.parts).split())


def strip_html(value: str) -> str:
    parser = _Stripper()
    try:
        parser.feed(value or "")
        parser.close()
    except Exception:
        return " ".join((value or "").split())
    return parser.text()


def _tag(item, name):
    node = item.find(name)
    return node.text if node is not None and node.text else ""


def get_substack_posts(feed_url=SUBSTACK_FEED):
    """Fetch the RSS feed. Returns posts oldest first.

    IDs are prefixed 'sub:' so they cannot collide with YouTube video IDs
    in the shared store.
    """
    request = urllib.request.Request(feed_url, headers={'User-Agent': USER_AGENT})
    with urllib.request.urlopen(request, timeout=30) as response:
        raw = response.read()

    root = ET.fromstring(raw)
    posts = []

    for item in root.iter('item'):
        link = _tag(item, 'link').strip()
        guid = _tag(item, 'guid').strip() or link
        if not link:
            continue

        published = None
        stamp = _tag(item, 'pubDate').strip()
        if stamp:
            try:
                published = parsedate_to_datetime(stamp)
                if published.tzinfo is None:
                    published = published.replace(tzinfo=datetime.timezone.utc)
            except (TypeError, ValueError):
                published = None

        # <description> is the subtitle/preview. Fall back to the body.
        body = _tag(item, 'description') or _tag(
            item, '{http://purl.org/rss/1.0/modules/content/}encoded')

        posts.append({
            'id': f"sub:{guid}",
            'title': html.unescape(_tag(item, 'title')).strip(),
            'description': strip_html(body),
            'url': link,
            'state': 'substack',
            'went_public': published.isoformat() if published else None,
        })

    posts.sort(key=lambda p: p['went_public'] or '')
    return posts


class Storage:
    def __init__(self, file_name):
        self.file_name = file_name
        try:
            with open(file_name, 'r') as f:
                self.storage = json.load(f)
        except Exception:
            self.storage = []
            self._sync()
        self.ids = {v['id'] for v in self.storage}

    def _sync(self):
        tmp = self.file_name + '.tmp'
        with open(tmp, 'w') as f:
            json.dump(self.storage, f, indent=2)
        os.replace(tmp, self.file_name)

    def is_empty(self) -> bool:
        return not self.storage

    def has_id(self, vid_id: str) -> bool:
        return vid_id in self.ids

    def add(self, vid: dict):
        if vid['id'] in self.ids:
            return
        self.storage.append(vid)
        self.ids.add(vid['id'])
        self._sync()


def poll_substack(store, first_pass):
    """Check the blog feed and post anything new. Never raises."""
    if not SUBSTACK_FEED:
        return

    try:
        posts = get_substack_posts()
    except Exception as e:
        print(f"Substack Error: {e}")
        return

    fresh = [p for p in posts if not store.has_id(p['id'])]
    if not fresh:
        print("No new blog posts.")
        return

    for post in fresh:
        if first_pass:
            store.add(post)  # seed only
            continue
        if not is_fresh(post):
            print(f"Backfilled blog (older than {MAX_AGE_HOURS}h, not posted): {post['title']}")
            store.add(post)
            continue
        print(f"New blog post: {post['title']}")
        if sync_webhook(post, username=SUBSTACK_NAME):
            store.add(post)
        else:
            print("Blog post failed. Will retry next cycle.")


def main():
    store = Storage('vid_store.json')
    print(f"Monitoring Channel: {CHANNEL_ID}")
    print(f"Uploads Playlist: {UPLOADS_PLAYLIST_ID}")
    print(f"Substack Feed: {SUBSTACK_FEED or '(disabled)'}")

    first_pass = store.is_empty()
    if first_pass:
        print("Empty store. Seeding with current uploads, no posts this pass.")

    interval = POLL_NORMAL
    warned = False
    last_substack = 0.0

    while True:
        try:
            print(f"[{utcnow().isoformat()}] Checking for updates...")

            uploads, truncated = get_recent_uploads(UPLOADS_PLAYLIST_ID)
            candidates = [v for v in uploads if not store.has_id(v['id'])]

            ready, pending = classify(candidates)

            for entry in pending:
                when = entry['start'].isoformat() if entry['start'] else 'unknown time'
                print(f"Pending premiere [pos {entry['position']}]: {entry['title']} (starts {when})")

            warned = check_canary(pending, truncated, warned)

            if not ready:
                print("No new videos.")
            for vid in ready:
                if first_pass:
                    store.add(vid)  # seed only
                    continue
                if not is_fresh(vid):
                    print(f"Backfilled (older than {MAX_AGE_HOURS}h, not posted): {vid['title']}")
                    store.add(vid)
                    continue
                print(f"New video found [{vid['state']}]: {vid['title']}")
                if sync_webhook(vid):
                    store.add(vid)
                else:
                    print("Post failed. Will retry next cycle.")

            if SUBSTACK_FEED and (time.monotonic() - last_substack) >= SUBSTACK_INTERVAL:
                poll_substack(store, first_pass)
                last_substack = time.monotonic()

            first_pass = False
            interval = next_interval(pending)

        except Exception as e:
            print(f"API Error: {e}")
            interval = POLL_NORMAL

        print(f"Next check in {int(interval)}s.")
        time.sleep(interval)


if __name__ == "__main__":
    main()
