"""One normally sandboxed Chromium process per collector run, with JSON IPC."""
import argparse
import asyncio
import json
import os
from pathlib import Path
import select
import shutil
import signal
import subprocess
import sys
import tempfile


class NodriverFetcher:
    def __init__(self, profile=None, headless=False):
        self.headless = headless
        self.counts = {'results': 0, 'detail': 0}
        self.artifacts = tempfile.TemporaryDirectory(prefix='hltv-browser-')
        command = [sys.executable, '-u', str(Path(__file__).resolve()), '--worker',
                   '--artifacts', self.artifacts.name]
        if profile:
            command.extend(['--profile', str(Path(profile).resolve())])
        if headless:
            command.append('--headless')
        env = os.environ.copy()
        if not headless:
            env.setdefault('DISPLAY', ':0')
            env.setdefault('XAUTHORITY', str(Path.home() / '.Xauthority'))
        self.process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        text=True, bufsize=1, env=env)
        try:
            if self._receive(45).get('ready') is not True:
                raise RuntimeError('nodriver did not start')
        except Exception:
            self.close()
            raise

    def _receive(self, timeout=95):
        if not select.select([self.process.stdout], [], [], timeout)[0]:
            raise RuntimeError('nodriver browser request timed out')
        line = self.process.stdout.readline()
        if not line:
            raise RuntimeError('nodriver browser process exited')
        reply = json.loads(line)
        if reply.get('ok') is not True:
            raise RuntimeError(reply.get('error', 'nodriver browser error'))
        return reply

    def get(self, url, kind='results', match_id=None):
        if kind not in self.counts:
            raise ValueError('unknown page kind')
        self.counts[kind] += 1
        self.process.stdin.write(json.dumps({'url': url, 'kind': kind, 'match_id': match_id}) + '\n')
        self.process.stdin.flush()
        path = Path(self._receive()['path']).resolve()
        if not path.is_relative_to(Path(self.artifacts.name).resolve()):
            raise RuntimeError('invalid browser artifact path')
        return path.read_text(encoding='utf-8')

    def close(self):
        try:
            if self.process.poll() is None:
                self.process.stdin.close()
                try:
                    self.process.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    self.process.terminate()
                    try:
                        self.process.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        self.process.kill()
                        self.process.wait(timeout=5)
            self.process.stdout.close()
        finally:
            self.artifacts.cleanup()


async def read_page(browser, url, kind, match_id, parse_results, parse_detail, is_challenge,
                    timeout=40, interval=5):
    page = await asyncio.wait_for(browser.get(url), timeout=30)
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    status = 'page_not_ready'
    while loop.time() < deadline:
        await asyncio.sleep(interval)
        html = await asyncio.wait_for(page.get_content(), timeout=10)
        if is_challenge(html):
            status = 'challenge'
            continue
        if kind == 'results':
            try:
                parse_results(html)
            except RuntimeError:
                status = 'featured_section_missing'
                continue
            return html
        _, mtime, status = parse_detail(html, match_id)
        if status in ('ok', 'no_demo') and mtime:
            return html
    raise RuntimeError(f'nodriver page not available: {status}')


async def worker(args, reply):
    import nodriver as uc
    import fetch_hltv as collector
    loop = asyncio.get_running_loop()
    task = asyncio.current_task()
    loop.add_signal_handler(signal.SIGTERM, task.cancel)
    executable = shutil.which('chromium') or shutil.which('chromium-browser')
    if not executable:
        raise RuntimeError('Chromium not found')
    if args.profile:
        Path(args.profile).mkdir(parents=True, exist_ok=True, mode=0o700)
    browser = await asyncio.wait_for(uc.start(
        headless=args.headless, user_data_dir=args.profile, browser_executable_path=executable,
        sandbox=True, browser_args=['--disable-dev-shm-usage', '--window-size=1280,900'],
    ), timeout=35)
    try:
        reply({'ok': True, 'ready': True})
        serial = 0
        while True:
            line = await asyncio.to_thread(sys.stdin.readline)
            if not line:
                break
            try:
                request = json.loads(line)
                html = await read_page(browser, request['url'], request['kind'], request.get('match_id'),
                                       collector.parse, collector.extract_detail, collector.is_challenge)
                serial += 1
                path = Path(args.artifacts) / f'page-{serial}.html'
                path.write_text(html, encoding='utf-8')
                reply({'ok': True, 'path': str(path)})
            except Exception as exc:
                reply({'ok': False, 'error': f'{type(exc).__name__}: {exc}'})
    finally:
        browser.stop()
        await asyncio.sleep(0.5)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--worker', action='store_true', required=True)
    parser.add_argument('--profile')
    parser.add_argument('--artifacts', required=True)
    parser.add_argument('--headless', action='store_true')
    args = parser.parse_args()
    protocol = sys.stdout
    sys.stdout = sys.stderr

    def reply(value):
        print(json.dumps(value), file=protocol, flush=True)

    try:
        import nodriver as uc
        uc.loop().run_until_complete(worker(args, reply))
    except asyncio.CancelledError:
        pass
    except Exception as exc:
        reply({'ok': False, 'error': f'{type(exc).__name__}: {exc}'})
        sys.exit(1)
