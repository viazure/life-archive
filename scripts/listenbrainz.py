#!/usr/bin/env python3
"""Archive ListenBrainz listens, tops, feedback, activity, and loved tracks.

No token is required. Set LISTENBRAINZ_USER to the account name. When it is
missing, the script skips and exits 0. A missing user (HTTP 404) skips too.
Payloads are stored near-raw as returned by ListenBrainz.

listens.json is de-duplicated on every run. One play recorded twice (a live
scrobbler plus the Last.fm importer, a second apart) is kept once, preferring
the live copy. Two different tracks in the same second are both kept. See
dedupe_listens(). Removing duplicates on listenbrainz.org itself is a
separate, explicit step: scripts/listenbrainz_dedupe_remote.py.

By default every section runs. Pass --only to limit the work:

  python scripts/listenbrainz.py --only listens
  python scripts/listenbrainz.py --only top
  python scripts/listenbrainz.py --only feedback
  python scripts/listenbrainz.py --only activity
  python scripts/listenbrainz.py --only compat-top
  python scripts/listenbrainz.py --only loved

The compat-top and loved sections are built from local files (no network), so
they must run after listens.json and feedback.json exist. loved writes
loved.json (ListenBrainz-native) and compat/loved.json. compat-top writes
compat/top.json. Files under compat/ mirror data/lastfm/ (same names, same
shape) so a consumer can switch source by changing only the directory. All
Last.fm periods, including 3month and 6month that ListenBrainz stats lack,
are counted from listens.json. loved is last in the default order. Use
--self-check to verify the builders offline.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse

from jsonio import (
    DATA,
    archive_envelope,
    dump,
    get_json,
    load_list,
    log,
    text,
)

API = "https://api.listenbrainz.org/1"

LB_RANGES = (
    "this_week",
    "this_month",
    "this_year",
    "week",
    "month",
    "year",
    "all_time",
)
TOP_LIMIT = 50
CAA_RELEASE = "https://coverartarchive.org/release/"
# Last.fm periods in days (None = all time). compat/top.json computes every one
# from listens.json so all periods share the same rolling-window meaning.
COMPAT_PERIODS = {
    "7day": 7,
    "1month": 30,
    "3month": 90,
    "6month": 180,
    "12month": 365,
    "overall": None,
}
TOP_KINDS = (
    ("artists", "artists", "artists"),
    ("release_groups", "release-groups", "release_groups"),
    ("recordings", "recordings", "recordings"),
)


def ymd(ts: int) -> str:
    if not ts:
        return "none"
    return time.strftime("%Y-%m-%d", time.gmtime(ts))


def listen_key(row: dict) -> tuple:
    meta = row.get("track_metadata") or {}
    return (
        int(row.get("listened_at") or 0),
        text(meta.get("artist_name")),
        text(meta.get("track_name")),
    )


PAGE_ATTEMPTS = 4
PAGE_WAIT = 30  # seconds between attempts; verification pages can last a while


def get_listen_page(url: str) -> dict:
    """GET one listens page, waiting and retrying when the reply is not JSON.

    HTTP errors such as 404 propagate at once. A reply without a payload is an
    error too: treating it as an empty page would silently cut history short.
    """
    for attempt in range(1, PAGE_ATTEMPTS + 1):
        try:
            payload = get_json(url)
            if isinstance(payload.get("payload"), dict):
                return payload
            problem: Exception = ValueError("reply has no payload")
        except urllib.error.HTTPError:
            raise
        except (urllib.error.URLError, ValueError) as exc:
            problem = exc
        if attempt == PAGE_ATTEMPTS:
            raise urllib.error.URLError(f"listens page failed: {problem}")
        log(f"listenbrainz listens page retry {attempt}/{PAGE_ATTEMPTS - 1}: {problem}")
        time.sleep(PAGE_WAIT)
    raise AssertionError("unreachable")


def fetch_listen_pages(user: str, watermark: int = 0, api: str | None = None) -> list:
    """Return listens after `watermark`, paging backwards through history.

    ListenBrainz treats max_ts as exclusive. Each next page therefore asks for
    max_ts = oldest + 1, so listens sharing the page's oldest second are not
    lost when a page ends in the middle of that second.
    """
    api = api or API
    fresh = []
    seen: set = set()
    max_ts = None
    page = 0
    while True:
        page += 1
        params = {"count": 1000}
        if watermark:
            params["min_ts"] = watermark
        if max_ts:
            params["max_ts"] = max_ts
        url = (
            f"{api}/user/{urllib.parse.quote(user)}/listens?"
            f"{urllib.parse.urlencode(params)}"
        )
        bound = f" through {ymd(max_ts)}" if max_ts else ""
        log(f"listenbrainz listens page {page}{bound}")
        payload = get_listen_page(url)
        batch = payload["payload"].get("listens") or []
        if not batch:
            log(f"listenbrainz listens page {page} empty")
            break
        added = 0
        for row in batch:
            if not isinstance(row, dict):
                continue
            if int(row.get("listened_at") or 0) > watermark:
                # The overlap page repeats rows; identical rows are one listen.
                key = json.dumps(row, sort_keys=True)
                if key in seen:
                    continue
                seen.add(key)
                fresh.append(row)
                added += 1
        oldest = min(int(row.get("listened_at") or 0) for row in batch)
        log(
            f"listenbrainz listens page {page} got {len(batch)}, "
            f"+{added} new, oldest {ymd(oldest)}"
        )
        if len(batch) < 1000 or oldest <= watermark:
            break
        next_max = oldest + 1
        if max_ts is not None and next_max >= max_ts:
            # A whole page sits in one second; paging cannot make progress.
            log(f"listenbrainz listens page {page} stuck at {ymd(oldest)}, stop")
            break
        max_ts = next_max
        time.sleep(1)
    return fresh


def fetch_listens(user: str) -> None:
    path = DATA / "listenbrainz" / "listens.json"
    existing = load_list(path)
    watermark = max((int(row.get("listened_at") or 0) for row in existing), default=0)
    if existing:
        log(
            f"listenbrainz listens incremental, {len(existing)} stored, after {ymd(watermark)}"
        )
    else:
        log("listenbrainz listens full history")
    fresh = fetch_listen_pages(user, watermark)
    by_key = {}
    # Best copy first, so an exact text match keeps the preferred row.
    for row in sorted(existing + fresh, key=keep_rank):
        by_key.setdefault(listen_key(row), row)
    items, removed = dedupe_listens(list(by_key.values()))
    items.sort(key=listen_key)
    log(f"listenbrainz listens removed {len(removed)} duplicate plays")
    log(f"listenbrainz listens writing {len(items)}")
    dump(path, archive_envelope("listenbrainz.listens", items, user=user))
    log(f"listenbrainz listens ok ({len(items)} listens, +{len(fresh)} new)")


def fetch_top_range(user: str, path_kind: str, item_key: str, range_name: str) -> list:
    url = (
        f"{API}/stats/user/{urllib.parse.quote(user)}/{path_kind}?"
        f"{urllib.parse.urlencode({'range': range_name, 'count': 50})}"
    )
    try:
        payload = get_json(url)
    except (urllib.error.HTTPError, urllib.error.URLError, ValueError) as exc:
        log(f"listenbrainz top {item_key} {range_name} skip: {exc}")
        return []
    body = payload.get("payload") or {}
    items = body.get(item_key) or []
    return [item for item in items if isinstance(item, dict)]


def fetch_tops(user: str) -> None:
    payload_out = {
        "source": "listenbrainz.top",
        "user": user,
    }
    for kind, path_kind, item_key in TOP_KINDS:
        periods = {}
        for range_name in LB_RANGES:
            log(f"listenbrainz top {kind} {range_name}")
            periods[range_name] = fetch_top_range(user, path_kind, item_key, range_name)
            time.sleep(0.25)
        payload_out[kind] = periods
    dump(DATA / "listenbrainz" / "top.json", payload_out)
    log("listenbrainz top ok")


def feedback_key(row: dict) -> tuple:
    return (
        int(row.get("created") or 0),
        text(row.get("recording_mbid")),
        text(row.get("recording_msid")),
        int(row.get("score") or 0),
    )


def fetch_feedback(user: str) -> None:
    items = []
    offset = 0
    count = 100
    while True:
        log(f"listenbrainz feedback offset {offset}")
        url = (
            f"{API}/feedback/user/{urllib.parse.quote(user)}/get-feedback?"
            f"{urllib.parse.urlencode({'count': count, 'offset': offset})}"
        )
        payload = get_json(url)
        batch = payload.get("feedback") or []
        for row in batch:
            if isinstance(row, dict):
                items.append(row)
        total = int(payload.get("total_count") or 0)
        if not batch or offset + len(batch) >= total:
            break
        offset += len(batch)
        time.sleep(0.25)
    items.sort(key=feedback_key)
    dump(
        DATA / "listenbrainz" / "feedback.json",
        archive_envelope("listenbrainz.feedback", items, user=user),
    )
    log(f"listenbrainz feedback ok ({len(items)} items)")


def fetch_activity(user: str) -> None:
    log("listenbrainz listening-activity all_time")
    url = (
        f"{API}/stats/user/{urllib.parse.quote(user)}/listening-activity?"
        f"{urllib.parse.urlencode({'range': 'all_time'})}"
    )
    payload = get_json(url)
    body = dict(payload.get("payload") or {})
    body["source"] = "listenbrainz.listening-activity"
    body["user"] = user
    dump(DATA / "listenbrainz" / "listening-activity.json", body)
    rows = body.get("listening_activity") or []
    log(f"listenbrainz listening-activity ok ({len(rows)} buckets)")


def mapping_of(meta: dict) -> dict:
    mapping = meta.get("mbid_mapping")
    return mapping if isinstance(mapping, dict) else {}


def listen_recording_mbid(meta: dict) -> str:
    mapping = meta.get("mbid_mapping") or {}
    info = meta.get("additional_info") or {}
    return text(mapping.get("recording_mbid")) or text(info.get("recording_mbid"))


def listen_release_name(meta: dict) -> str:
    mapping = meta.get("mbid_mapping") or {}
    return text(meta.get("release_name")) or text(mapping.get("release_name"))


def index_listens(listens: list) -> tuple[dict, dict]:
    """Map recording_mbid and recording_msid to track_metadata.

    Listens are scanned in order, so a later listen replaces an earlier one.
    """
    by_mbid: dict = {}
    by_msid: dict = {}
    for row in listens:
        if not isinstance(row, dict):
            continue
        meta = row.get("track_metadata") or {}
        if not isinstance(meta, dict):
            continue
        mbid = listen_recording_mbid(meta)
        if mbid:
            by_mbid[mbid] = meta
        info = meta.get("additional_info") or {}
        msid = text(row.get("recording_msid")) or text(info.get("recording_msid"))
        if msid:
            by_msid[msid] = meta
    return by_mbid, by_msid


def build_loved(feedback: list, listens: list) -> tuple[list, int]:
    """Return (loved items, count of items without a matched track name)."""
    by_mbid, by_msid = index_listens(listens)
    items = []
    unmatched = 0
    for row in feedback:
        if not isinstance(row, dict) or row.get("score") != 1:
            continue
        mbid = text(row.get("recording_mbid"))
        msid = text(row.get("recording_msid"))
        if not mbid and not msid:
            continue
        meta = by_mbid.get(mbid) if mbid else None
        if meta is None and not mbid and msid:
            meta = by_msid.get(msid)
        meta = meta or {}
        name = text(meta.get("track_name"))
        if not name:
            unmatched += 1
        items.append(
            {
                "name": name,
                "artist": {"name": text(meta.get("artist_name"))},
                "album": listen_release_name(meta),
                "caa_release_mbid": text(mapping_of(meta).get("caa_release_mbid")),
                "caa_id": mapping_of(meta).get("caa_id"),
                "mbid": mbid,
                "msid": msid,
                "date": {"uts": str(int(row.get("created") or 0))},
            }
        )
    items.sort(
        key=lambda item: (
            int(item["date"]["uts"]),
            item["artist"]["name"],
            item["name"],
        )
    )
    return items, unmatched


def fetch_loved(user: str) -> None:
    folder = DATA / "listenbrainz"
    feedback_path = folder / "feedback.json"
    listens_path = folder / "listens.json"
    if not feedback_path.exists() or not listens_path.exists():
        log("listenbrainz loved skip: feedback.json or listens.json missing")
        return
    items, unmatched = build_loved(load_list(feedback_path), load_list(listens_path))
    dump(
        folder / "loved.json",
        archive_envelope("listenbrainz.loved", items, user=user),
    )
    dump(
        folder / "compat" / "loved.json",
        archive_envelope(
            "listenbrainz.compat.loved",
            [lastfm_loved(item) for item in items],
            user=user,
        ),
    )
    log(f"listenbrainz loved ok ({len(items)} items, {unmatched} without track name)")


def artist_mbids_of(meta: dict) -> list[str]:
    mbids = mapping_of(meta).get("artist_mbids") or []
    return [text(m) for m in mbids if text(m)] if isinstance(mbids, list) else []


# Live scrobblers and the ListenBrainz Last.fm importer can both record one
# play, a second or so apart, with different spelling. Only pairs that match
# by time and recording are merged. Two importer rows in the same second for
# different tracks are real separate plays and are kept.
DUPLICATE_WINDOW = 2
IMPORTER_CLIENT = "ListenBrainz lastfm importer"


def meta_of(row: dict) -> dict:
    meta = row.get("track_metadata")
    return meta if isinstance(meta, dict) else {}


def client_of(row: dict) -> str:
    info = meta_of(row).get("additional_info")
    return text(info.get("submission_client")) if isinstance(info, dict) else ""


def play_title(meta: dict) -> str:
    """Track name for matching: lowercase, without bracketed suffixes."""
    name = text(meta.get("track_name")).lower()
    name = re.sub(r"[(\[（【][^)\]）】]*[)\]）】]", " ", name)
    return " ".join(name.split())


def same_play(a: dict, b: dict) -> bool:
    """True when two listens are copies of one play.

    Same recording MBID, or the same track name, within DUPLICATE_WINDOW
    seconds. Artist text is not compared: the importer spells artists
    differently across copies (孫燕姿/孙燕姿, Ke$ha/Kesha, Lady A/Lady
    Antebellum), and a same-second same-title pair in practice is one play.
    """
    if abs(int(a.get("listened_at") or 0) - int(b.get("listened_at") or 0)) > (
        DUPLICATE_WINDOW
    ):
        return False
    meta_a, meta_b = meta_of(a), meta_of(b)
    recording = listen_recording_mbid(meta_a)
    if recording and recording == listen_recording_mbid(meta_b):
        return True
    title = play_title(meta_a)
    return bool(title) and title == play_title(meta_b)


def keep_rank(row: dict) -> tuple:
    """Sort key: the copy to keep sorts first.

    Live scrobblers beat importer v2, which beats importer v1, because the
    live copy has the user's own spelling and timing.
    """
    client = client_of(row)
    if client == IMPORTER_CLIENT:
        source = 2
    elif client.startswith(IMPORTER_CLIENT):
        source = 1
    else:
        source = 0
    return (source, text(row.get("recording_msid")))


def dedupe_listens(listens: list) -> tuple[list, list]:
    """Split listens into (kept, duplicates) by same_play().

    Copies are grouped with union-find, so one play copied three times still
    collapses to one row. The row kept is the first by keep_rank.
    """
    rows = sorted(
        (r for r in listens if isinstance(r, dict)),
        key=lambda r: int(r.get("listened_at") or 0),
    )
    parent = list(range(len(rows)))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    for i, row in enumerate(rows):
        start = int(row.get("listened_at") or 0)
        for j in range(i + 1, len(rows)):
            if int(rows[j].get("listened_at") or 0) - start > DUPLICATE_WINDOW:
                break
            if same_play(row, rows[j]):
                parent[find(j)] = find(i)
    clusters: dict = {}
    for i, row in enumerate(rows):
        clusters.setdefault(find(i), []).append(row)
    kept, duplicates = [], []
    for members in clusters.values():
        members.sort(key=keep_rank)
        kept.append(members[0])
        duplicates.extend(members[1:])
    kept.sort(
        key=lambda r: (int(r.get("listened_at") or 0), text(r.get("recording_msid")))
    )
    return kept, duplicates


def top_rows(listens: list, since: int, limit: int = TOP_LIMIT) -> dict:
    """Aggregate listens at or after `since` into LB-shaped top lists.

    Later listens win for display names, so the newest spelling is kept.
    """
    artists: dict = {}
    groups: dict = {}
    recordings: dict = {}
    for row in sorted(
        (r for r in listens if isinstance(r, dict)),
        key=lambda r: int(r.get("listened_at") or 0),
    ):
        if int(row.get("listened_at") or 0) < since:
            continue
        meta = row.get("track_metadata")
        if not isinstance(meta, dict):
            continue
        mapping = mapping_of(meta)
        artist = text(meta.get("artist_name"))
        track = text(meta.get("track_name"))
        release = listen_release_name(meta)
        mbids = artist_mbids_of(meta)
        caa = {
            "caa_id": mapping.get("caa_id"),
            "caa_release_mbid": text(mapping.get("caa_release_mbid")),
        }
        if artist:
            key = mbids[0] if mbids else artist
            entry = artists.setdefault(key, {"listen_count": 0})
            entry.update(artist_name=artist, artist_mbid=mbids[0] if mbids else "")
            entry["listen_count"] += 1
        if release:
            group_mbid = text(mapping.get("release_group_mbid"))
            key = group_mbid or f"{release}\0{artist}"
            entry = groups.setdefault(key, {"listen_count": 0})
            entry.update(
                release_group_name=release,
                release_group_mbid=group_mbid,
                artist_name=artist,
                artist_mbids=mbids,
                **caa,
            )
            entry["listen_count"] += 1
        if track:
            rec_mbid = listen_recording_mbid(meta)
            key = rec_mbid or f"{track}\0{artist}"
            entry = recordings.setdefault(key, {"listen_count": 0})
            entry.update(
                track_name=track,
                recording_mbid=rec_mbid,
                release_name=release,
                release_mbid=text(mapping.get("release_mbid")),
                artist_name=artist,
                artist_mbids=mbids,
                **caa,
            )
            entry["listen_count"] += 1

    def ranked(table: dict, name_key: str) -> list:
        rows = sorted(
            table.values(),
            key=lambda e: (-e["listen_count"], text(e.get("artist_name")), e[name_key]),
        )
        return rows[:limit]

    return {
        "artists": ranked(artists, "artist_name"),
        "release_groups": ranked(groups, "release_group_name"),
        "recordings": ranked(recordings, "track_name"),
    }


def mb_url(kind: str, mbid: str) -> str:
    return f"https://musicbrainz.org/{kind}/{mbid}" if mbid else ""


def cover_image(caa_release_mbid: str) -> list:
    """Last.fm-style image array pointing at Cover Art Archive (front-250)."""
    if not caa_release_mbid:
        return []
    return [
        {
            "#text": f"{CAA_RELEASE}{caa_release_mbid}/front-250",
            "size": "extralarge",
        }
    ]


def lastfm_artist(name: str, mbids: list) -> dict:
    mbid = mbids[0] if mbids else ""
    return {"mbid": mbid, "name": name, "url": mb_url("artist", mbid)}


def lastfm_top(rows: dict) -> dict:
    """Convert top_rows output to the Last.fm user.getTop* item shape."""

    def rank(i: int) -> dict:
        return {"rank": str(i)}

    artists = [
        {
            "@attr": rank(i),
            "image": [],
            "mbid": r["artist_mbid"],
            "name": r["artist_name"],
            "playcount": str(r["listen_count"]),
            "url": mb_url("artist", r["artist_mbid"]),
        }
        for i, r in enumerate(rows["artists"], 1)
    ]
    albums = [
        {
            "@attr": rank(i),
            "artist": lastfm_artist(r["artist_name"], r["artist_mbids"]),
            "image": cover_image(r["caa_release_mbid"]),
            "mbid": r["release_group_mbid"],
            "name": r["release_group_name"],
            "playcount": str(r["listen_count"]),
            "url": mb_url("release-group", r["release_group_mbid"]),
        }
        for i, r in enumerate(rows["release_groups"], 1)
    ]
    tracks = [
        {
            "@attr": rank(i),
            "artist": lastfm_artist(r["artist_name"], r["artist_mbids"]),
            "image": cover_image(r["caa_release_mbid"]),
            "mbid": r["recording_mbid"],
            "name": r["track_name"],
            "playcount": str(r["listen_count"]),
            "url": mb_url("recording", r["recording_mbid"]),
        }
        for i, r in enumerate(rows["recordings"], 1)
    ]
    return {"albums": albums, "artists": artists, "tracks": tracks}


def build_compat_top(listens: list, now: int) -> dict:
    """Last.fm-shaped top lists for every Last.fm period, from listens only."""
    out: dict = {"albums": {}, "artists": {}, "tracks": {}}
    for period, days in COMPAT_PERIODS.items():
        since = 0 if days is None else now - days * 86400
        shaped = lastfm_top(top_rows(listens, since))
        for kind in out:
            out[kind][period] = shaped[kind]
    return out


def lastfm_loved(item: dict) -> dict:
    """Add Last.fm-style `url` and `image` to a loved.json item."""
    return {
        **item,
        "image": cover_image(item["caa_release_mbid"]),
        "url": mb_url("recording", item["mbid"]),
    }


def fetch_compat_top(user: str) -> None:
    path = DATA / "listenbrainz" / "listens.json"
    if not path.exists():
        log("listenbrainz compat top skip: listens.json missing")
        return
    body = build_compat_top(load_list(path), int(time.time()))
    payload = {
        "source": "listenbrainz.compat.top",
        "user": user,
        "windows_days": COMPAT_PERIODS,
        **body,
    }
    dump(DATA / "listenbrainz" / "compat" / "top.json", payload)
    counts = ", ".join(f"{p}:{len(body['tracks'][p])}" for p in COMPAT_PERIODS)
    log(f"listenbrainz compat top ok (tracks per period {counts})")


def self_check() -> None:
    listens = [
        {
            "listened_at": 100,
            "track_metadata": {
                "artist_name": "Old Artist",
                "track_name": "Old Name",
                "release_name": "Old Album",
                "mbid_mapping": {"recording_mbid": "mbid-a"},
            },
        },
        {
            "listened_at": 200,
            "track_metadata": {
                "artist_name": "Artist A",
                "track_name": "Song A",
                "release_name": "Album A",
                "mbid_mapping": {"recording_mbid": "mbid-a"},
            },
        },
        {
            "listened_at": 300,
            "track_metadata": {
                "artist_name": "Artist B",
                "track_name": "Song B",
                "additional_info": {"recording_mbid": "mbid-b"},
                "mbid_mapping": {"release_name": "Album B"},
            },
        },
        {
            "listened_at": 400,
            "recording_msid": "msid-c",
            "track_metadata": {"artist_name": "Artist C", "track_name": "Song C"},
        },
    ]
    feedback = [
        {"recording_mbid": "mbid-b", "recording_msid": "x", "score": 1, "created": 20},
        {"recording_mbid": "mbid-a", "recording_msid": "", "score": 1, "created": 10},
        {"recording_mbid": "mbid-a", "score": -1, "created": 5},
        {"recording_mbid": "mbid-a", "score": 0, "created": 6},
        {"recording_mbid": "", "recording_msid": "", "score": 1, "created": 7},
        {
            "recording_mbid": "mbid-zzz",
            "recording_msid": "m",
            "score": 1,
            "created": 20,
        },
        {"recording_mbid": "", "recording_msid": "msid-c", "score": 1, "created": 30},
        {
            "recording_mbid": "mbid-none",
            "score": 1,
            "created": 15,
            "track_metadata": None,
        },
    ]
    items, unmatched = build_loved(feedback, listens)
    assert len(items) == 5, items
    assert unmatched == 2, unmatched
    assert [item["date"]["uts"] for item in items] == ["10", "15", "20", "20", "30"]
    first = items[0]
    assert first["name"] == "Song A", first
    assert first["artist"] == {"name": "Artist A"}, first
    assert first["album"] == "Album A", first
    assert first["mbid"] == "mbid-a" and first["msid"] == "", first
    assert items[1]["name"] == "" and items[1]["artist"]["name"] == "", items[1]
    assert items[1]["album"] == "" and items[1]["date"]["uts"] == "15", items[1]
    # same timestamp: artist name ascending ("" before "Artist B")
    assert items[2]["mbid"] == "mbid-zzz" and items[2]["name"] == "", items[2]
    second = items[3]
    assert second["name"] == "Song B" and second["artist"]["name"] == "Artist B"
    assert second["album"] == "Album B" and second["msid"] == "x", second
    assert items[4]["name"] == "Song C" and items[4]["mbid"] == "", items[4]
    assert all(isinstance(item["date"]["uts"], str) for item in items)
    assert build_loved([], listens) == ([], 0)
    assert first["caa_release_mbid"] == "" and first["caa_id"] is None, first
    covered = [
        {
            "listened_at": 1,
            "track_metadata": {
                "artist_name": "Z",
                "track_name": "Z",
                "mbid_mapping": {"recording_mbid": "mbid-z", "caa_id": 7},
            },
        }
    ]
    cover_items, _ = build_loved(
        [{"recording_mbid": "mbid-z", "score": 1, "created": 1}], covered
    )
    assert cover_items[0]["caa_id"] == 7, cover_items

    now = 1_000_000_000
    day = 86400

    def play(age_days: float, artist: str, track: str, group: str = "") -> dict:
        mapping = {"release_group_mbid": group, "artist_mbids": []}
        return {
            "listened_at": int(now - age_days * day),
            "track_metadata": {
                "artist_name": artist,
                "track_name": track,
                "release_name": "R-" + track,
                "mbid_mapping": mapping,
            },
        }

    history = [
        play(10, "X", "t1", "g1"),
        play(20, "X", "t1", "g1"),
        play(30, "Y", "t2"),
        play(100, "Y", "t2"),
        play(100, "Y", "t2"),
        play(200, "Z", "t3"),
    ]
    top = build_compat_top(history, now)
    assert list(top) == ["albums", "artists", "tracks"], list(top)
    assert list(top["tracks"]) == list(COMPAT_PERIODS), list(top["tracks"])
    assert top["tracks"]["7day"] == [], top["tracks"]["7day"]

    def names(kind: str, period: str) -> list:
        return [(r["name"], r["playcount"]) for r in top[kind][period]]

    assert names("tracks", "1month") == [("t1", "2"), ("t2", "1")], names(
        "tracks", "1month"
    )
    assert names("tracks", "3month") == names("tracks", "1month")
    assert names("tracks", "6month") == [("t2", "3"), ("t1", "2")], names(
        "tracks", "6month"
    )
    assert names("artists", "6month") == [("Y", "3"), ("X", "2")]
    assert names("tracks", "12month") == names("tracks", "overall")
    assert names("tracks", "overall")[-1] == ("t3", "1")
    first_track = top["tracks"]["1month"][0]
    assert first_track["@attr"] == {"rank": "1"}, first_track
    assert first_track["artist"]["name"] == "X", first_track
    assert first_track["image"] == [] and first_track["url"] == "", first_track
    first_album = top["albums"]["1month"][0]
    assert first_album["mbid"] == "g1" and first_album["playcount"] == "2"
    assert first_album["url"] == "https://musicbrainz.org/release-group/g1"
    assert build_compat_top([], now)["artists"]["overall"] == []

    covered_top = build_compat_top(
        [
            {
                "listened_at": now - 5,
                "track_metadata": {
                    "artist_name": "A",
                    "track_name": "T",
                    "release_name": "R",
                    "mbid_mapping": {
                        "recording_mbid": "rec",
                        "caa_release_mbid": "cover",
                        "artist_mbids": ["art"],
                    },
                },
            }
        ],
        now,
    )
    track = covered_top["tracks"]["7day"][0]
    assert track["image"] == [
        {
            "#text": "https://coverartarchive.org/release/cover/front-250",
            "size": "extralarge",
        }
    ], track
    assert track["artist"]["mbid"] == "art" and track["mbid"] == "rec", track
    assert track["url"] == "https://musicbrainz.org/recording/rec", track

    compat = lastfm_loved(cover_items[0])
    assert compat["name"] == "Z" and compat["artist"] == {"name": "Z"}, compat
    assert compat["image"] == [] and compat["url"].endswith("/recording/mbid-z")

    def row(at: int, msid: str, artist: str, track: str, client: str, mbid: str = ""):
        info = {"submission_client": client} if client else {}
        if mbid:
            info["recording_mbid"] = mbid
        return {
            "listened_at": at,
            "recording_msid": msid,
            "track_metadata": {
                "artist_name": artist,
                "track_name": track,
                "additional_info": info,
            },
        }

    imp = "ListenBrainz lastfm importer"
    imp2 = "ListenBrainz lastfm importer v2"
    copies = [
        row(1000, "m-imp", "Kesha", "TiK ToK", imp, "r1"),
        row(1001, "m-live", "Ke$ha", "Tik Tok", "navidrome", "r1"),
        row(1000, "m-star", "星弟", "释然", imp),
        row(1000, "m-tree", "朴树", "那些花儿", imp),
        row(1200, "m-x", "A", "Somebody That I Used to Know", imp2, "g1"),
        row(1200, "m-y", "A", "Somebody That I Used to Know (feat. Kimbra)", imp2),
        row(5000, "m-rep1", "B", "Repeat", "navidrome", "r2"),
        row(5100, "m-rep2", "B", "Repeat", "navidrome", "r2"),
    ]
    kept, removed = dedupe_listens(copies)
    kept_msids = sorted(r["recording_msid"] for r in kept)
    removed_msids = sorted(r["recording_msid"] for r in removed)
    assert kept_msids == sorted(
        ["m-live", "m-star", "m-tree", "m-x", "m-rep1", "m-rep2"]
    ), kept_msids
    assert removed_msids == ["m-imp", "m-y"], removed_msids
    assert dedupe_listens(kept) == (kept, []), "dedupe must be idempotent"
    assert dedupe_listens([]) == ([], []), "empty input"
    print("self-check ok")


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--self-check",
        action="store_true",
        help="verify the loved and compat builders without calling the API",
    )
    parser.add_argument(
        "--only",
        action="append",
        choices=("listens", "top", "feedback", "activity", "compat-top", "loved"),
        help="run only these sections; may be repeated. default: all",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    args = parse_args(sys.argv[1:] if argv is None else argv)
    if args.self_check:
        self_check()
        return
    user = os.environ.get("LISTENBRAINZ_USER", "").strip()
    if not user:
        log("LISTENBRAINZ_USER unset, skip listenbrainz")
        return
    sections = set(
        args.only or ("listens", "top", "feedback", "activity", "compat-top", "loved")
    )
    try:
        if "listens" in sections:
            fetch_listens(user)
        if "top" in sections:
            fetch_tops(user)
        if "feedback" in sections:
            fetch_feedback(user)
        if "activity" in sections:
            fetch_activity(user)
        if "compat-top" in sections:
            fetch_compat_top(user)
        if "loved" in sections:
            fetch_loved(user)
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            log(f"listenbrainz user {user} not found, skip")
            return
        raise SystemExit(f"listenbrainz: {exc}") from exc
    except (urllib.error.URLError, TimeoutError, ConnectionError, ValueError) as exc:
        raise SystemExit(f"listenbrainz: {exc}") from exc


if __name__ == "__main__":
    main()
