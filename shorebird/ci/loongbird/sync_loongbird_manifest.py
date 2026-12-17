#!/usr/bin/env python3
"""Merge a published engine manifest snippet into loongbird and verify Release URLs.

Zero dependency on any external Loongbird gateway:
1. `merge`: Merges a snippet JSON into `loongbird/bin/internal/engine_artifacts.json`
   while preserving all existing historical engine revisions.
2. `verify`: Verifies that every artifact in the published engine entry is
   reachable via GitHub Releases (and optionally via a proxy prefix such as
   `https://v6.gh-proxy.org`) using HTTP HEAD requests.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import sys
import urllib.error
import urllib.request
from pathlib import Path


def merge_manifest(target_path: Path, snippet_path: Path) -> dict:
  snippet = json.loads(snippet_path.read_text(encoding='utf-8'))
  if target_path.is_file():
    existing = json.loads(target_path.read_text(encoding='utf-8'))
  else:
    existing = {'schema_version': 1, 'engines': {}}

  engines = existing.setdefault('engines', {})
  for rev, spec in snippet.get('engines', {}).items():
    prev = engines.get(rev, {}) if isinstance(engines.get(rev), dict) else {}
    merged_spec = dict(spec)
    merged_spec['artifacts'] = sorted(set(spec.get('artifacts', [])))
    combined_flutter_revs = sorted(
        {
            r.strip()
            for r in (list(prev.get('flutter_revisions', [])) + list(spec.get('flutter_revisions', [])))
            if isinstance(r, str) and r.strip()
        }
    )
    if combined_flutter_revs:
      merged_spec['flutter_revisions'] = combined_flutter_revs
    engines[rev] = merged_spec

  ordered = {
      'schema_version': existing.get('schema_version', 1),
      'engines': {k: engines[k] for k in sorted(engines.keys())},
  }
  target_path.parent.mkdir(parents=True, exist_ok=True)
  target_path.write_text(
      json.dumps(ordered, indent=2, ensure_ascii=False) + '\n',
      encoding='utf-8',
  )
  return ordered


def flatten_rel_path(rel_path: str) -> str:
  return rel_path.lstrip('/').replace('/', '__')


def _head_check(url: str, timeout: int = 30) -> tuple[bool, int, int, str]:
  """Return (ok, status_code, content_length, error_msg)."""
  req = urllib.request.Request(
      url,
      method='HEAD',
      headers={'User-Agent': 'loongbird-release-verifier'},
  )
  try:
    with urllib.request.urlopen(req, timeout=timeout) as resp:
      status = resp.status
      cl = int(resp.headers.get('Content-Length') or 0)
      return (200 <= status < 400), status, cl, ''
  except urllib.error.HTTPError as e:
    return False, e.code, 0, str(e)
  except Exception as e:  # noqa: BLE001
    return False, 0, 0, str(e)


def verify_release_assets(
    snippet_path: Path,
    proxy_url: str = '',
    web_base_url: str = 'https://github.com',
    max_workers: int = 8,
) -> int:
  doc = json.loads(snippet_path.read_text(encoding='utf-8'))
  web_base = web_base_url.rstrip('/')
  proxy = proxy_url.rstrip('/').strip()
  if proxy.lower() in ('none', 'direct', 'off', 'false'):
    proxy = ''

  checks: list[tuple[str, str, str]] = []  # (label, rel_path, url)
  for rev, spec in doc.get('engines', {}).items():
    repo = spec['github_repo'].strip('/')
    tag = spec.get('release_tag') or f'engine-{rev}'
    base = spec.get('base_url', '').rstrip('/') or f'{web_base}/{repo}/releases/download/{tag}'
    for rel_path in spec.get('artifacts', []):
      raw_url = f'{base}/{flatten_rel_path(rel_path)}'
      checks.append(('direct', rel_path, raw_url))
      if proxy:
        checks.append(('proxy', rel_path, f'{proxy}/{raw_url}'))

  if not checks:
    print('[verify] No artifacts found in manifest snippet.', file=sys.stderr)
    return 1

  print(f'[verify] Checking {len(checks)} URL(s) (proxy={proxy or "disabled"})...', flush=True)
  failures: list[str] = []

  def _run_one(item: tuple[str, str, str]) -> tuple[str, str, str, bool, int, int, str]:
    kind, rel_path, url = item
    ok, status, cl, err = _head_check(url)
    return kind, rel_path, url, ok, status, cl, err

  with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
    for kind, rel_path, url, ok, status, cl, err in pool.map(_run_one, checks):
      if ok:
        print(f'[verify] OK   [{kind:6s}] {status} ({cl} B) {rel_path}', flush=True)
      else:
        msg = f'[{kind}] {rel_path} -> {url} (status={status} err={err})'
        print(f'[verify] FAIL {msg}', file=sys.stderr, flush=True)
        failures.append(msg)

  if failures:
    print(f'[verify] {len(failures)}/{len(checks)} check(s) failed.', file=sys.stderr)
    return 1

  print(f'[verify] All {len(checks)} release artifact check(s) passed!', flush=True)
  return 0


def main() -> int:
  parser = argparse.ArgumentParser(
      description='Merge engine_artifacts.json snippet and verify published GitHub Release URLs.'
  )
  sub = parser.add_subparsers(dest='cmd', required=True)

  p_merge = sub.add_parser('merge', help='Merge snippet into target engine_artifacts.json')
  p_merge.add_argument('--target', type=Path, required=True)
  p_merge.add_argument('--snippet', type=Path, required=True)

  p_verify = sub.add_parser('verify', help='Verify all snippet artifacts via GitHub Release & proxy')
  p_verify.add_argument('--snippet', type=Path, required=True)
  p_verify.add_argument('--proxy-url', default='https://v6.gh-proxy.org')
  p_verify.add_argument('--web-base-url', default='https://github.com')
  p_verify.add_argument('--workers', type=int, default=8)

  args = parser.parse_args()
  if args.cmd == 'merge':
    merged = merge_manifest(args.target, args.snippet)
    print(f'[merge] Updated {args.target} ({len(merged["engines"])} engine rev(s) total)', flush=True)
    return 0
  if args.cmd == 'verify':
    return verify_release_assets(
        args.snippet,
        proxy_url=args.proxy_url,
        web_base_url=args.web_base_url,
        max_workers=args.workers,
    )
  return 1


if __name__ == '__main__':
  sys.exit(main())
