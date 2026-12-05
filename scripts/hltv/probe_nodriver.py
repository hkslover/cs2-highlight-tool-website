#!/usr/bin/env python3
"""Read-only nodriver probe for two Featured match pages; never publishes data."""
import argparse
import asyncio
import importlib.metadata
import json
from pathlib import Path
import re
import shutil
import sys
import time

import nodriver as uc

# On the Pi this probe runs in the existing hltv_test venv beside the collector.
sys.path.insert(0, '/home/snow/hltv_fetch')
import fetch_hltv as collector


async def inspect_page(browser, url, output, match_id=None, timeout=40):
    page = await browser.get(url)
    started = time.monotonic()
    result = {}
    html = ''
    while time.monotonic() - started < timeout:
        await asyncio.sleep(5)
        html = await page.get_content()
        title = re.search(r'<title[^>]*>(.*?)</title>', html, re.I | re.S)
        result = {'url': url, 'title': title.group(1) if title else None,
                  'elapsed_seconds': round(time.monotonic() - started, 1),
                  'html_bytes': len(html.encode()), 'challenge': collector.is_challenge(html)}
        if match_id is None:
            try:
                matches = collector.parse(html)
            except RuntimeError:
                matches = []
            result.update(featured_count=len(matches))
            ready = bool(matches) and not result['challenge']
        else:
            demo, mtime, status = collector.extract_detail(html, match_id)
            result.update(match_id=match_id, demo_link=demo, match_time=mtime, detail_status=status)
            ready = status in ('ok', 'no_demo') and bool(mtime) and not result['challenge']
        print('PAGE', json.dumps(result, ensure_ascii=False), flush=True)
        if ready:
            break
    output.with_suffix('.html').write_text(html, encoding='utf-8')
    output.with_suffix('.json').write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding='utf-8')
    try:
        await asyncio.wait_for(page.save_screenshot(str(output.with_suffix('.png'))), timeout=15)
    except Exception as exc:
        print('screenshot:', type(exc).__name__, flush=True)
    return result


async def main(args):
    output = Path(args.output).resolve()
    output.mkdir(parents=True, exist_ok=True)
    chromium = shutil.which('chromium') or shutil.which('chromium-browser')
    if not chromium:
        raise RuntimeError('Chromium not found')
    print(json.dumps({'nodriver': importlib.metadata.version('nodriver'),
                      'chromium': chromium, 'headless': not args.headed}), flush=True)
    browser = await asyncio.wait_for(uc.start(
        headless=not args.headed, browser_executable_path=chromium,
        sandbox=True, browser_args=['--disable-dev-shm-usage', '--window-size=1280,900'],
    ), timeout=30)
    results = []
    try:
        results.append(await inspect_page(browser, collector.BASE, output / 'results', timeout=args.timeout))
        for mid, slug in (
            (2400778, 'furia-vs-1win-pgl-major-singapore-2026'),
            (2400779, 'aurora-vs-100-thieves-pgl-major-singapore-2026'),
        ):
            result = await inspect_page(browser, f'https://www.hltv.org/matches/{mid}/{slug}',
                                        output / f'match-{mid}', mid, args.timeout)
            results.append(result)
            if result.get('detail_status') not in ('ok', 'no_demo') or not result.get('match_time'):
                break
    finally:
        browser.stop()
    report = {'headless': not args.headed, 'pages': results}
    (output / 'report.json').write_text(json.dumps(report, ensure_ascii=False, indent=2))
    details = [r for r in results if 'match_id' in r]
    print('SUMMARY', json.dumps({'details_tested': len(details),
          'details_ready': sum(r.get('detail_status') in ('ok', 'no_demo') and bool(r.get('match_time')) for r in details),
          'report': str(output / 'report.json')}), flush=True)
    return 0 if len(details) == 2 and all(r.get('detail_status') in ('ok', 'no_demo') and r.get('match_time') for r in details) else 1


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--headed', action='store_true')
    parser.add_argument('--timeout', type=int, default=40)
    parser.add_argument('--output', required=True)
    args = parser.parse_args()
    sys.exit(uc.loop().run_until_complete(main(args)))
