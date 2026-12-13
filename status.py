#!/usr/bin/env python3
"""Current state of the notifier: what is queued, what is done.

Run from the bot directory with the env file sourced:

    set -a; source .env; set +a
    .venv/bin/python status.py
"""
import datetime
import json
import os
import sys

from googleapiclient.discovery import build

CHANNEL_ID = os.environ.get('YOUTUBE_CHANNEL_ID', '').strip()
if not CHANNEL_ID.startswith('UC'):
    raise SystemExit("YOUTUBE_CHANNEL_ID must be set and start with 'UC'.")
UPLOADS = 'UU' + CHANNEL_ID[2:]
LOOKBACK = 150
PAGE_SIZE = 50
RECENT = 10

API_KEY = os.environ.get('YOUTUBE_API_KEY', '').strip()
if not API_KEY:
    raise SystemExit("YOUTUBE_API_KEY unset. Source the env file first.")

yt = build('youtube', 'v3', developerKey=API_KEY, static_discovery=False)


def walk_playlist():
    items, token = [], None
    while len(items) < LOOKBACK:
        r = yt.playlistItems().list(
            part='snippet', playlistId=UPLOADS,
            maxResults=min(PAGE_SIZE, LOOKBACK - len(items)),
            pageToken=token,
        ).execute()
        items.extend(r.get('items', []))
        token = r.get('nextPageToken')
        if not token:
            break
    return items


def main():
    try:
        store = json.load(open('vid_store.json'))
    except Exception as e:
        print(f"Cannot read vid_store.json: {e}", file=sys.stderr)
        store = []

    seen = {v['id'] for v in store}
    items = walk_playlist()

    ids = [i['snippet']['resourceId']['videoId'] for i in items]
    meta = {}
    for j in range(0, len(ids), PAGE_SIZE):
        r = yt.videos().list(part='snippet,liveStreamingDetails',
                             id=','.join(ids[j:j + PAGE_SIZE])).execute()
        meta.update({i['id']: i for i in r['items']})

    now = datetime.datetime.now(datetime.timezone.utc)
    queued, live, poisoned = [], [], []

    for pos, item in enumerate(items):
        vid = item['snippet']['resourceId']['videoId']
        m = meta.get(vid)
        if not m:
            continue
        bc = m['snippet'].get('liveBroadcastContent', 'none')
        title = m['snippet']['title']
        start = m.get('liveStreamingDetails', {}).get('scheduledStartTime', '')

        if bc == 'upcoming':
            (poisoned if vid in seen else queued).append((start, pos, title))
        elif bc == 'live':
            live.append((pos, title))

    if live:
        print("LIVE NOW")
        for pos, title in live:
            print(f"  [pos {pos:3}] {title[:70]}")
        print()

    print(f"QUEUED PREMIERES ({len(queued)})")
    for start, pos, title in sorted(queued):
        try:
            when = datetime.datetime.fromisoformat(start.replace('Z', '+00:00'))
            days = (when - now).days
            stamp = f"{when.astimezone():%a %b %d %I:%M %p}  (in {days}d)"
        except ValueError:
            stamp = start or 'unknown'
        print(f"  [pos {pos:3}] {stamp:34} {title[:60]}")

    if poisoned:
        print()
        print(f"!! STORED BUT UNAIRED ({len(poisoned)}) -- these will NOT post:")
        for start, pos, title in sorted(poisoned):
            print(f"  [pos {pos:3}] {start}  {title[:60]}")

    deepest = max([p for _, p, _ in queued], default=0)
    print()
    print(f"deepest queued premiere: position {deepest} of {LOOKBACK} "
          f"(canary at {int(LOOKBACK * 0.8)})")

    yt_count = sum(1 for v in store if not v['id'].startswith('sub:'))
    sub_count = len(store) - yt_count
    print(f"store: {len(store)} entries ({yt_count} videos, {sub_count} blog posts)")
    print()
    print(f"LAST {RECENT} RECORDED")
    for v in store[-RECENT:]:
        kind = 'blog ' if v['id'].startswith('sub:') else 'video'
        print(f"  {kind}  {v.get('title', '?')[:70]}")


if __name__ == '__main__':
    main()
