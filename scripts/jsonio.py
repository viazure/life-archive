#!/usr/bin/env python3
"""Shared pretty JSON and HTTP helpers for life-archive fetchers."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

CODE_ROOT = Path(__file__).resolve().parents[1]
CANONICAL_PUBLIC = "viazure/life-archive"
UA = "life-archive/1.0"


def _normalize_remote(url: str) -> str:
    text = url.strip()
    if text.endswith(".git"):
        text = text[:-4]
    if text.startswith("git@"):
        host_path = text.split("@", 1)[1]
        host, path = host_path.split(":", 1)
        text = f"https://{host}/{path}"
    text = text.removeprefix("https://").removeprefix("http://")
    if text.startswith("github.com/"):
        text = text[len("github.com/") :]
    return text.lower()


def _git_remote_url(repo: Path) -> str | None:
    if not (repo / ".git").exists() and not (repo / ".git").is_file():
        return None
    proc = subprocess.run(
        ["git", "remote", "get-url", "origin"],
        cwd=repo,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        return None
    return proc.stdout.strip()


def _is_within(path: Path, parent: Path) -> bool:
    try:
        path.resolve().relative_to(parent.resolve())
        return True
    except ValueError:
        return False


def resolve_data_root() -> Path:
    """Data and .cache live under LIFE_DATA_ROOT when set, else the code repo."""
    env = os.environ.get("LIFE_DATA_ROOT", "").strip()
    return Path(env).expanduser().resolve() if env else CODE_ROOT.resolve()


def archives_blocked(root: Path | None = None) -> bool:
    """True when writing would land inside the canonical public checkout."""
    target = (root or resolve_data_root()).resolve()
    origin = _git_remote_url(CODE_ROOT)
    return bool(
        origin
        and _normalize_remote(origin) == CANONICAL_PUBLIC
        and _is_within(target, CODE_ROOT)
    )


def assert_can_write_archives() -> None:
    if archives_blocked():
        raise SystemExit(
            "refusing to write archives into viazure/life-archive; "
            "set LIFE_DATA_ROOT to a private data checkout, or fork this repo"
        )


ROOT = resolve_data_root()
DATA = ROOT / "data"
CACHE = ROOT / ".cache"


def dump(path: Path, obj) -> None:
    assert_can_write_archives()
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(obj, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    path.write_text(text, encoding="utf-8")


def load_list(path: Path) -> list:
    """Load items from a JSON array or an object with an items field."""
    if not path.exists():
        return []
    data = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(data, dict):
        return list(data.get("items") or [])
    return list(data)


def archive_envelope(source: str, items: list, **extra) -> dict:
    return {"source": source, "items": items, **extra}


def log(message: str) -> None:
    print(message, flush=True)


def request_target(url: str) -> str:
    """Host and path only, so progress lines never include query secrets."""
    parts = urllib.parse.urlsplit(url)
    return f"{parts.netloc}{parts.path}"


def _request_headers(headers: dict | None) -> dict:
    return {"User-Agent": UA, **(headers or {})}


def _curl_json(url: str, headers: dict) -> dict:
    command = ["curl", "-sS", "--max-time", "60", "-w", "\n%{http_code}"]
    if sys.platform == "win32":
        command.append("--ssl-no-revoke")
    for key, value in headers.items():
        command.extend(["-H", f"{key}: {value}"])
    command.append(url)
    proc = subprocess.run(command, capture_output=True, check=False)
    if proc.returncode != 0:
        detail = proc.stderr.decode("utf-8", "replace").strip()
        raise urllib.error.URLError(detail or f"curl exit {proc.returncode}")
    body, _, status_raw = proc.stdout.rpartition(b"\n")
    status = int(status_raw or "0")
    if status >= 400:
        raise http_error(url, status, body)
    return parse_json(body, url)


def parse_json(raw: bytes, url: str) -> dict:
    """Decode a JSON response body.

    An empty body (HTTP 204, e.g. statistics not computed yet) is {}. Anything
    else that is not JSON, such as a browser-verification page, raises
    ValueError with the start of the body so the log shows what came back.
    """
    if not raw.strip():
        return {}
    try:
        return json.loads(raw.decode("utf-8"))
    except ValueError:
        head = " ".join(raw[:120].decode("utf-8", "replace").split())
        raise ValueError(f"{request_target(url)} returned non-JSON: {head!r}") from None


def http_error(url: str, status: int, body: bytes) -> urllib.error.HTTPError:
    """HTTPError whose response body stays readable via .read()."""
    return urllib.error.HTTPError(
        url, status, f"HTTP {status}", hdrs=None, fp=io.BytesIO(body or b"")
    )


def is_retryable(status: int) -> bool:
    """Client errors will not change on retry, except timeouts and rate limits."""
    return status >= 500 or status in (408, 425, 429)


def error_body_json(exc: urllib.error.HTTPError):
    """Parsed JSON body of an HTTPError, or None when it is empty or not JSON."""
    try:
        return json.loads(exc.read().decode("utf-8"))
    except (OSError, ValueError):
        return None


def get_json(url: str, headers: dict | None = None) -> dict:
    """GET JSON with retries. Non-retryable HTTP errors raise HTTPError at once.

    The response body stays readable (see error_body_json) because some APIs,
    such as Last.fm, report the real reason there and always answer 403.
    """
    headers = _request_headers(headers)
    req = urllib.request.Request(url, headers=headers)
    target = request_target(url)
    last_error = None
    for attempt in range(4):
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                return parse_json(resp.read(), url)
        except urllib.error.HTTPError as exc:
            error = http_error(url, exc.code, exc.read())
            if not is_retryable(exc.code):
                raise error from None
            last_error = error
        except (
            urllib.error.URLError,
            TimeoutError,
            ConnectionError,
            ValueError,
        ) as exc:
            last_error = exc
        try:
            return _curl_json(url, headers)
        except urllib.error.HTTPError as exc:
            if not is_retryable(exc.code):
                raise
            last_error = exc
        except (
            urllib.error.URLError,
            TimeoutError,
            ConnectionError,
            OSError,
            ValueError,
        ) as exc:
            last_error = exc
        if attempt + 1 < 4:
            log(f"http retry {attempt + 1}/3 {target}: {last_error}")
            time.sleep(1 + attempt)
    raise urllib.error.URLError(f"{target}: {last_error}")


def text(value) -> str:
    if value is None:
        return ""
    if isinstance(value, dict):
        return text(value.get("#text") or value.get("name") or "")
    return str(value).strip()


def tags_of(raw) -> list[str]:
    if not raw:
        return []
    names = []
    for tag in raw:
        if isinstance(tag, str):
            names.append(tag)
        elif isinstance(tag, dict):
            names.append(text(tag.get("name") or tag.get("title")))
    return sorted({name for name in names if name})


def self_check() -> None:
    messy = {"b": 1, "a": [{"z": 2, "y": 1}]}
    first = json.dumps(messy, ensure_ascii=False, indent=2, sort_keys=True)
    second = json.dumps(
        {"a": [{"y": 1, "z": 2}], "b": 1}, ensure_ascii=False, indent=2, sort_keys=True
    )
    if first != second:
        raise SystemExit("canonical json mismatch")
    env = archive_envelope("test", [{"id": 1}], user="u")
    if env["source"] != "test" or env["user"] != "u" or env["items"] != [{"id": 1}]:
        raise SystemExit("archive envelope mismatch")
    leaked = request_target(
        "https://ws.audioscrobbler.com/2.0/?api_key=secret&method=x"
    )
    if leaked != "ws.audioscrobbler.com/2.0/":
        raise SystemExit(f"request target leaked query: {leaked}")
    refused = http_error("https://x/?api_key=secret", 403, b'{"error": 33}')
    if error_body_json(refused) != {"error": 33}:
        raise SystemExit("http error body should stay readable")
    if error_body_json(http_error("https://x/", 403, b"not json")) is not None:
        raise SystemExit("non-json error body should parse to None")
    if "secret" in str(refused):
        raise SystemExit("http error text leaked the url")
    if is_retryable(403) or is_retryable(404) or not is_retryable(429):
        raise SystemExit("retry policy: 4xx stop, 429 retries")
    if not is_retryable(503) or not is_retryable(408):
        raise SystemExit("retry policy: 5xx and 408 retry")
    if parse_json(b'{"a": 1}', "https://x/") != {"a": 1}:
        raise SystemExit("parse_json should decode JSON")
    if parse_json(b"  \n", "https://x/") != {}:
        raise SystemExit("an empty body should parse to {}")
    try:
        parse_json(b"<html>Verifying your browser</html>", "https://x/p?api_key=secret")
    except ValueError as exc:
        if "Verifying your browser" not in str(exc) or "secret" in str(exc):
            raise SystemExit(
                f"non-json error should show the body, not the query: {exc}"
            )
    else:
        raise SystemExit("non-JSON body should raise ValueError")
    print(f"data root: {ROOT}")
    print("self-check ok")


def main() -> None:
    if "--self-check" in sys.argv:
        self_check()
        return
    raise SystemExit(
        "jsonio.py is a library; pass --self-check to verify JSON formatting"
    )


if __name__ == "__main__":
    main()
