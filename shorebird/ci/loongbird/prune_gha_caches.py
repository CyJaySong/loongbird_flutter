#!/usr/bin/env python3
"""Prune older duplicate GitHub Actions caches per build scope.

Prevents stale SHA-keyed sccache / ccache / rust-cache entries from piling up
and hitting GitHub's 10 GiB repository cache eviction ceiling.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request


_SHA_SUFFIX_RE = re.compile(r"-[0-9a-f]{40}$")
_CCACHE_TS_RE = re.compile(r"-[0-9a-f]{40}$|-\d{10,}$|-\d{4}-\d{2}-\d{2}.*$")
_RUST_HASH_RE = re.compile(r"-[0-9a-f]{8}(?:-[0-9a-f]{8})?$")


def _api(method: str, path: str, token: str) -> tuple[int, dict | None]:
    req = urllib.request.Request(
        f"https://api.github.com{path}",
        method=method,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "loongbird-ci-cache-prune",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, json.loads(raw) if raw else None
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        return exc.code, {"error": body}


def _scope_group(key: str) -> str | None:
    """Group cache keys into logical per-target scopes for deduplication."""
    if key.startswith("sccache-v1-"):
        return _SHA_SUFFIX_RE.sub("", key)
    if key.startswith("ccache-v1-"):
        # hendrikmuhs/ccache-action appends a timestamp/hash suffix to `key`
        # e.g. ccache-v1-windows-arm64-release-loongbird/google/3.44.9-<ts>
        return _CCACHE_TS_RE.sub("", key)
    if key.startswith("v1-rust-"):
        return _RUST_HASH_RE.sub("", key)
    return None


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="Prune older duplicate GHA caches per scope.")
    parser.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY", ""))
    parser.add_argument("--ref", default=os.environ.get("GITHUB_REF", ""))
    parser.add_argument("--prefix", action="append", default=[], help="Exact key prefix(es) to prune")
    parser.add_argument("--all-scopes", action="store_true", help="Prune all sccache/ccache/rust scopes on --ref")
    parser.add_argument("--keep-latest", type=int, default=1, help="Number of newest entries to keep per group")
    args = parser.parse_args(argv)

    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or ""
    if not token or not args.repo:
        print("[cache-prune] Missing GITHUB_TOKEN or GITHUB_REPOSITORY; skipping.", flush=True)
        return 0

    all_caches: list[dict] = []
    page = 1
    while page <= 5:
        q = f"per_page=100&page={page}"
        if args.ref:
            q += f"&ref={urllib.parse.quote(args.ref, safe='')}"
        status, data = _api("GET", f"/repos/{args.repo}/actions/caches?{q}", token)
        if status != 200 or not isinstance(data, dict):
            print(f"[cache-prune] Unable to list caches (HTTP {status}); skipping.", flush=True)
            return 0
        batch = data.get("actions_caches", [])
        if not batch:
            break
        all_caches.extend(batch)
        if len(batch) < 100:
            break
        page += 1

    groups: dict[str, list[dict]] = {}
    if args.prefix:
        for c in all_caches:
            key = c.get("key", "")
            for pfx in args.prefix:
                if key.startswith(pfx):
                    groups.setdefault(pfx, []).append(c)
                    break
    elif args.all_scopes:
        for c in all_caches:
            grp = _scope_group(c.get("key", ""))
            if grp:
                groups.setdefault(grp, []).append(c)
    else:
        print("[cache-prune] Specify --prefix or --all-scopes; nothing to do.", flush=True)
        return 0

    keep = max(1, args.keep_latest)
    deleted = 0
    freed_bytes = 0
    for grp, items in sorted(groups.items()):
        items.sort(key=lambda x: x.get("created_at", ""), reverse=True)
        for stale in items[keep:]:
            cid = stale["id"]
            st, _ = _api("DELETE", f"/repos/{args.repo}/actions/caches/{cid}", token)
            if st in (200, 204):
                deleted += 1
                freed_bytes += int(stale.get("size_in_bytes", 0))
                print(
                    f"[cache-prune] Deleted stale cache id={cid} "
                    f"({stale.get('size_in_bytes', 0) / (1024 * 1024):.1f} MiB) key={stale.get('key')}",
                    flush=True,
                )
            elif st in (403, 404):
                print(f"[cache-prune] Skipped id={cid} (HTTP {st}); stopping prune.", flush=True)
                return 0

    print(
        f"[cache-prune] Done: deleted {deleted} stale cache(s), "
        f"freed {freed_bytes / (1024 * 1024):.1f} MiB (kept latest {keep} per scope).",
        flush=True,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
