#!/usr/bin/env python3
"""Delete duplicate plays from a ListenBrainz account on listenbrainz.org.

This is irreversible and separate from listenbrainz.py, which only changes the
local archive. Nothing is deleted unless you run it with --execute.

  1. Plan (default): read the full listen history of LISTENBRAINZ_USER (public,
     no token), find duplicate copies with the same rule as listenbrainz.py,
     and write every planned deletion to --plan as JSON. The plan keeps the
     full raw listen for each deletion, so it doubles as a backup.
  2. Execute: delete exactly the rows in an existing plan file, using the
     token in LISTENBRAINZ_TOKEN. The plan you reviewed is what runs; the
     history is not fetched again. You must type the count to confirm.

The kept copy of each play is never deleted. Rows without a recording_msid, or
whose (listened_at, recording_msid) matches a kept row, are reported as skipped.

    python scripts/listenbrainz_dedupe_remote.py --plan C:\\path\\outside\\repo\\plan.json
    set LISTENBRAINZ_TOKEN=...   (your token, never stored in this repo)
    python scripts/listenbrainz_dedupe_remote.py --plan C:\\path\\outside\\repo\\plan.json --execute

--limit N deletes only the first N rows of the plan, for a staged run. Results
are written next to the plan as <plan>.results.json.

The token is read from the environment only and is never printed or saved.
The plan holds your listening history, so the script refuses plan paths inside
this repository.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

from jsonio import CODE_ROOT, UA, log, text
from listenbrainz import API, dedupe_listens, fetch_listen_pages

TOKEN_ENV = "LISTENBRAINZ_TOKEN"
MAX_RATE_WAITS = 20


def outside_repo(path: Path) -> bool:
    try:
        path.resolve().relative_to(CODE_ROOT.resolve())
    except ValueError:
        return True
    return False


def summarize(row: dict) -> dict:
    meta = row.get("track_metadata") or {}
    info = meta.get("additional_info") or {}
    return {
        "listened_at": int(row.get("listened_at") or 0),
        "recording_msid": text(row.get("recording_msid")),
        "artist_name": text(meta.get("artist_name")),
        "track_name": text(meta.get("track_name")),
        "submission_client": text(info.get("submission_client")),
    }


def build_plan(user: str, api: str) -> dict:
    listens = fetch_listen_pages(user, 0, api)
    kept, duplicates = dedupe_listens(listens)
    kept_keys = {
        (int(row.get("listened_at") or 0), text(row.get("recording_msid")))
        for row in kept
    }
    delete, skipped = [], []
    for row in duplicates:
        key = (int(row.get("listened_at") or 0), text(row.get("recording_msid")))
        entry = {**summarize(row), "listen": row}
        if not key[1] or key in kept_keys:
            skipped.append(entry)
        else:
            delete.append(entry)
    delete.sort(key=lambda e: (e["listened_at"], e["recording_msid"]))
    return {
        "source": "listenbrainz.dedupe.plan",
        "user": user,
        "api": api,
        "generated": int(time.time()),
        "total_listens": len(listens),
        "kept": len(kept),
        "delete": delete,
        "skipped": skipped,
    }


def delete_listen(api: str, token: str, entry: dict) -> str:
    """Delete one listen. Returns 'deleted' or 'gone' (already absent)."""
    body = json.dumps(
        {
            "listened_at": entry["listened_at"],
            "recording_msid": entry["recording_msid"],
        }
    ).encode("utf-8")
    headers = {
        "Authorization": f"Token {token}",
        "Content-Type": "application/json",
        "User-Agent": UA,
    }
    for _ in range(MAX_RATE_WAITS):
        req = urllib.request.Request(
            f"{api}/delete-listen", data=body, method="POST", headers=headers
        )
        try:
            with urllib.request.urlopen(req, timeout=60):
                return "deleted"
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return "gone"
            if exc.code == 429:
                wait = int(exc.headers.get("X-RateLimit-Reset-In") or 5)
                log(f"rate limited, waiting {wait + 1}s")
                time.sleep(wait + 1)
                continue
            if exc.code in (401, 403):
                raise SystemExit(f"token rejected (HTTP {exc.code}); stopping") from exc
            raise
    raise SystemExit("still rate limited after repeated waits; stopping")


def print_summary(plan: dict) -> None:
    print(f"user: {plan['user']}")
    print(f"listens on server: {plan['total_listens']}")
    print(f"kept (one per play): {plan['kept']}")
    print(f"to delete: {len(plan['delete'])}")
    print(f"skipped (no recording_msid or same as a kept row): {len(plan['skipped'])}")
    print("examples to delete:")
    for entry in plan["delete"][:10]:
        print(
            f"  {entry['listened_at']}  {entry['artist_name']} | "
            f"{entry['track_name']}  [{entry['submission_client']}]"
        )


def execute(plan_path: Path, api: str, limit: int | None) -> None:
    token = os.environ.get(TOKEN_ENV, "").strip()
    if not token:
        raise SystemExit(f"set {TOKEN_ENV} in the environment first")
    plan = json.loads(plan_path.read_text(encoding="utf-8"))
    rows = plan.get("delete") or []
    if limit is not None:
        rows = rows[:limit]
    if not rows:
        print("nothing to delete")
        return
    print_summary({**plan, "delete": rows})
    expected = f"DELETE {len(rows)}"
    answer = input(f"\nType '{expected}' to delete these from {plan['user']}: ")
    if answer.strip() != expected:
        raise SystemExit("confirmation did not match; nothing deleted")

    results_path = plan_path.with_suffix(plan_path.suffix + ".results.json")
    results = {"deleted": 0, "gone": 0, "failed": []}
    target = plan.get("api") or api
    for i, entry in enumerate(rows, 1):
        try:
            outcome = delete_listen(target, token, entry)
            results[outcome] = results.get(outcome, 0) + 1
        except (urllib.error.URLError, OSError, ValueError) as exc:
            results["failed"].append(
                {"listened_at": entry["listened_at"], "error": str(exc)}
            )
        if i % 100 == 0 or i == len(rows):
            log(
                f"progress {i}/{len(rows)}: deleted {results['deleted']}, gone {results['gone']}, failed {len(results['failed'])}"
            )
        time.sleep(0.2)
        results_path.write_text(
            json.dumps(results, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
    print(f"done. results: {results_path}")


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument(
        "--plan", required=True, type=Path, help="plan JSON path, outside this repo"
    )
    parser.add_argument(
        "--execute", action="store_true", help="delete the rows in an existing plan"
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="with --execute, delete only the first N rows",
    )
    parser.add_argument(
        "--api", default=API, help="ListenBrainz API base (for testing)"
    )
    args = parser.parse_args(argv)

    plan_path = args.plan.expanduser()
    if not outside_repo(plan_path):
        raise SystemExit("refusing: plan file must be outside the life-archive repo")

    if args.execute:
        if not plan_path.exists():
            raise SystemExit("plan not found; run without --execute first to create it")
        execute(plan_path, args.api, args.limit)
        return

    user = os.environ.get("LISTENBRAINZ_USER", "").strip()
    if not user:
        raise SystemExit("set LISTENBRAINZ_USER first")
    if plan_path.exists():
        raise SystemExit(
            "plan already exists; choose a new --plan path so a reviewed plan is never overwritten"
        )
    try:
        plan = build_plan(user, args.api)
    except (urllib.error.URLError, ValueError) as exc:
        raise SystemExit(
            f"could not read the listen history: {exc}\n"
            "No plan was written and nothing was deleted. Try again in a few minutes."
        ) from exc
    plan_path.parent.mkdir(parents=True, exist_ok=True)
    plan_path.write_text(
        json.dumps(plan, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print_summary(plan)
    print(
        f"\nplan written: {plan_path}\nnothing deleted. review it, then run with --execute."
    )


if __name__ == "__main__":
    main(sys.argv[1:])
