#!/usr/bin/env python3
"""HLTV Featured results collector with D1 sync and missing-demo retries (v7).

Every run reads only the big-results (Featured) section on the results homepage,
checks IDs against /matches/exists, and fetches details only for missing IDs.
The actual match time must come from the match detail page. Failed details remain in a local
SQLite queue; successfully parsed details survive failed uploads. Synced matches
with empty demo links are revisited until their links can be filled. Other
synced fields and existing links are preserved. matches.json is a local
snapshot only, never the upload body. API requests use IPv4 and read the token
from .env.matches.local without exposing it in process arguments.
"""
import argparse
import datetime
import fcntl
import gzip
from html import unescape
from html.parser import HTMLParser
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
DB = os.path.join(HERE, "hltv.db")
SNAPSHOT = os.path.join(HERE, "matches.json")
ENV_FILE = os.path.join(HERE, ".env.matches.local")
HTML_DIR = os.path.join(HERE, "html")
BASE = "https://www.hltv.org/results"
PUSH_URL = "https://cs2.snowblog.xyz/matches"
UA = ("Mozilla/5.0 (X11; Linux aarch64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/155.0.0.0 Safari/537.36")
EXISTS_BATCH_SIZE = 100
PUSH_BATCH_SIZE = 100
MAX_BODY_BYTES = 1024 * 1024
SOURCE = "hltv_featured"
BROWSER_FETCHER = None

def now_iso():
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")

# ---------- storage ----------

def db():
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    conn.execute("""CREATE TABLE IF NOT EXISTS matches (
        match_id INTEGER PRIMARY KEY, url TEXT, team1 TEXT, team2 TEXT,
        score TEXT, winner TEXT, event TEXT, match_date TEXT, match_time TEXT,
        demo_link TEXT, no_demo INTEGER DEFAULT 0,
        fetched_at TEXT, updated_at TEXT, source TEXT)""")
    if "source" not in {row[1] for row in conn.execute("PRAGMA table_info(matches)")}:
        conn.execute("ALTER TABLE matches ADD COLUMN source TEXT")
    conn.execute("""CREATE TABLE IF NOT EXISTS pages (
        id INTEGER PRIMARY KEY, url TEXT, kind TEXT, match_id INTEGER,
        fetched_at TEXT, path TEXT, nbytes INTEGER)""")
    # Existing v3 rows start unconfirmed: D1, rather than local presence,
    # decides whether their details may be fetched or their payload uploaded.
    conn.execute("""CREATE TABLE IF NOT EXISTS sync_state (
        match_id INTEGER PRIMARY KEY, detail_ready INTEGER NOT NULL DEFAULT 0,
        synced_at TEXT, demo_synced INTEGER NOT NULL DEFAULT 0)""")
    if "demo_synced" not in {row[1] for row in conn.execute("PRAGMA table_info(sync_state)")}:
        conn.execute("ALTER TABLE sync_state ADD COLUMN demo_synced INTEGER NOT NULL DEFAULT 0")
    conn.commit()
    return conn

def save_page(conn, url, kind, match_id, html):
    ts = now_iso().replace(":", "").replace("+0000", "Z")
    if kind == "detail":
        rel = f"html/matches/{match_id}.html.gz"
    else:
        rel = f"html/results/{ts}_{abs(hash(url)) % 99999}.html.gz"
    path = os.path.join(HERE, rel)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with gzip.open(path, "wt", encoding="utf-8") as f:
        f.write(html)
    conn.execute("INSERT INTO pages (url, kind, match_id, fetched_at, path, nbytes) VALUES (?,?,?,?,?,?)",
                 (url, kind, match_id, now_iso(), rel, len(html)))
    conn.commit()
    return rel

def load_archived_detail(conn, match_id):
    row = conn.execute("SELECT path FROM pages WHERE kind='detail' AND match_id=? ORDER BY id DESC LIMIT 1",
                       (match_id,)).fetchone()
    if not row:
        return None
    try:
        with gzip.open(os.path.join(HERE, row["path"]), "rt", encoding="utf-8") as f:
            return f.read()
    except Exception:
        return None

def upsert_match(conn, m):
    if m.get("source") != SOURCE:
        raise ValueError("only Featured results may enter the sync queue")
    conn.execute("""INSERT INTO matches
        (match_id, url, team1, team2, score, winner, event, match_date,
         match_time, demo_link, no_demo, fetched_at, updated_at, source)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(match_id) DO UPDATE SET
         url=excluded.url, team1=excluded.team1, team2=excluded.team2,
         score=excluded.score, winner=excluded.winner, event=excluded.event,
         match_date=excluded.match_date,
         match_time=excluded.match_time,
         demo_link=excluded.demo_link,
         no_demo=excluded.no_demo,
         updated_at=excluded.updated_at, source=excluded.source""",
        (m["match_id"], m.get("url"), m.get("team1"), m.get("team2"),
         m.get("score"), m.get("winner"), m.get("event"), m.get("match_date"),
         m.get("match_time"), m.get("demo_link"), 1 if m.get("no_demo") else 0,
         m.get("fetched_at"), now_iso(), SOURCE))
    conn.commit()

def all_matches(conn):
    rows = conn.execute("SELECT * FROM matches WHERE source=? ORDER BY match_time DESC, match_id DESC", (SOURCE,)).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d.pop("no_demo", None)
        out.append(d)
    return out

# ---------- fetching ----------

def fetch_curl_cffi(url, tries=3):
    from curl_cffi import requests as creq
    last = None
    for i in range(tries):
        try:
            r = creq.get(url, impersonate="chrome", timeout=30, headers={"User-Agent": UA})
            r.raise_for_status()
            return r.text
        except Exception as e:
            last = e
            time.sleep(3 * (i + 1))
    # The caller logs the match ID; preserve the failure reason rather than
    # filling the whole log line with a long URL and truncating the HTTP code.
    raise RuntimeError(f"curl_cffi failed: {str(last)[:180]}")

def fetch_curl_cli(url):
    out = subprocess.run(["curl", "-4", "-sS", "--fail", "--max-time", "30", "-A", UA, url],
                         capture_output=True, text=True)
    if out.returncode != 0:
        raise RuntimeError(f"curl failed: {out.stderr.strip()[:160]}")
    return out.stdout

def fetch_results_page(url):
    if BROWSER_FETCHER is not None:
        return BROWSER_FETCHER.get(url), "nodriver-headed" if not BROWSER_FETCHER.headless else "nodriver-headless"
    try:
        return fetch_curl_cffi(url), "curl_cffi"
    except Exception:
        return fetch_curl_cli(url), "curl-cli"

# ---------- parsing ----------

MONTHS = {m: i + 1 for i, m in enumerate(
    ["January", "February", "March", "April", "May", "June", "July",
     "August", "September", "October", "November", "December"])}

def headline_date(text):
    """'Results for December 4th 2026' -> '2026-12-04' (or None)."""
    m = re.search(r"(\w+) (\d{1,2})(?:st|nd|rd|th) (\d{4})", text or "")
    if m and m.group(1) in MONTHS:
        parts = (int(m.group(3)), MONTHS[m.group(1)], int(m.group(2)))
    else:
        m = re.search(r"(\d{1,2})(?:st|nd|rd|th) of (\w+) (\d{4})", text or "")
        if not m or m.group(2) not in MONTHS:
            return None
        parts = (int(m.group(3)), MONTHS[m.group(2)], int(m.group(1)))
    try:
        return datetime.date(*parts).isoformat()
    except ValueError:
        return None

class FeaturedRegion(HTMLParser):
    """Keep only .big-results, including its event tabs, using DOM boundaries."""
    def __init__(self):
        super().__init__(convert_charrefs=False)
        self.depth = 0
        self.found = False
        self.parts = []

    def handle_starttag(self, tag, attrs):
        if tag == "div":
            if self.depth:
                self.depth += 1
            elif "big-results" in dict(attrs).get("class", "").split():
                self.depth = 1
                self.found = True
        if self.depth:
            self.parts.append(self.get_starttag_text())

    def handle_endtag(self, tag):
        if self.depth:
            self.parts.append(f"</{tag}>")
            if tag == "div":
                self.depth -= 1

    def handle_data(self, data):
        if self.depth:
            self.parts.append(data)

    def handle_entityref(self, name):
        if self.depth:
            self.parts.append(f"&{name};")

    def handle_charref(self, name):
        if self.depth:
            self.parts.append(f"&#{name};")

def parse(html):
    featured = FeaturedRegion()
    featured.feed(html)
    if not featured.found or featured.depth:
        raise RuntimeError("Featured results section missing or incomplete; refusing general results")
    html = "".join(featured.parts)
    matches = []
    chunks = html.split('class="results-sublist"')
    if len(chunks) == 1:
        chunks = [html]
    for chunk in chunks:
        head = re.search(r'standard-headline">([^<]+)<', chunk)
        mdate = headline_date(head.group(1)) if head else None
        for b in chunk.split('class="result-con')[1:]:
            m = re.search(r'href="/matches/(\d+)/([^"]+)"', b)
            if not m:
                continue
            teams = re.findall(r'<div class="team([^"]*)">([^<]+)</div>', b)
            if len(teams) < 2:
                continue
            score = re.search(r'class="result-score"[^>]*>(.*?)</td>', b, re.S)
            nums = re.findall(r'>(\d+)<', score.group(1)) if score else []
            ev = re.search(r'class="event-name">([^<]+)<', b)
            winner = None
            if "team-won" in teams[0][0]:
                winner = teams[0][1].strip()
            elif "team-won" in teams[1][0]:
                winner = teams[1][1].strip()
            matches.append({
                "match_id": int(m.group(1)),
                "url": f"https://www.hltv.org/matches/{m.group(1)}/{m.group(2)}",
                "team1": unescape(teams[0][1].strip()),
                "team2": unescape(teams[1][1].strip()),
                "score": f"{nums[0]} - {nums[1]}" if len(nums) >= 2 else None,
                "winner": unescape(winner) if winner else None,
                "event": unescape(ev.group(1).strip()) if ev else None,
                "match_date": mdate,
                "source": SOURCE,
            })
    uniq = {}
    for m in matches:
        uniq.setdefault(m["match_id"], m)
    return list(uniq.values())

def extract_match_time(html):
    # A match page also contains timestamps for unrelated matches/comments.
    section = re.search(r'class="timeAndEvent"[^>]*>(.*?)(?:class="event\b|$)', html, re.S)
    m = re.search(r'data-unix="(\d{13})"', section.group(1)) if section else None
    if m:
        ts = int(m.group(1)) / 1000
        return datetime.datetime.fromtimestamp(
            ts, datetime.timezone.utc).isoformat(timespec="seconds")
    # A displayed wall-clock time has no guaranteed timezone. Never invent Z.
    return None

def is_challenge(html):
    return bool(re.search(r"just a moment|attention required|challenges\.cloudflare\.com", html, re.I))

def extract_detail(html, expected_match_id=None):
    """(demo_link, match_time, status) from a detail page's HTML."""
    if is_challenge(html):
        return None, None, "challenge"
    if not all(marker in html for marker in ('class="timeAndEvent"', 'class="team1-gradient"', 'class="team2-gradient"')):
        return None, None, "invalid_detail"
    canonical = re.search(r'<link\b[^>]*rel="canonical"[^>]*href="[^"]*/matches/(\d+)/', html)
    if expected_match_id and canonical and int(canonical.group(1)) != expected_match_id:
        return None, None, "invalid_detail"
    links = sorted(set(re.findall(r'data-demo-link="([^"]+)"', html)))
    mtime = extract_match_time(html)
    if not mtime:
        return None, None, "missing_match_time"
    if not links:
        return None, mtime, "no_demo"
    link = unescape(links[0])
    if not re.fullmatch(r'(?:https://www\.hltv\.org)?/download/demo/\d+', link):
        return None, None, "invalid_detail"
    return (link if link.startswith("http")
            else "https://www.hltv.org" + link), mtime, "ok"

def fetch_detail(conn, match):
    """Fetch + archive a detail page, extract fields.
    Returns (demo_link, match_time, status): ok | no_demo | fetch_failed."""
    if BROWSER_FETCHER is not None:
        try:
            html = BROWSER_FETCHER.get(match["url"], kind="detail", match_id=match["match_id"])
            link, mtime, status = extract_detail(html, match["match_id"])
            if status in ("ok", "no_demo") and mtime:
                save_page(conn, match["url"], "detail", match["match_id"], html)
                return link, mtime, status
            return None, None, f"fetch_failed ({status})"
        except Exception as exc:
            return None, None, f"fetch_failed ({exc})"
    last_err = None
    for attempt in range(2):
        try:
            html = fetch_curl_cffi(match["url"], tries=1)
            link, mtime, status = extract_detail(html, match["match_id"])
            if status not in ("ok", "no_demo"):
                last_err = status
            else:
                save_page(conn, match["url"], "detail", match["match_id"], html)
                return link, mtime, status
        except Exception as e:
            last_err = repr(e)[:120]
        if attempt == 0:
            time.sleep(3)
    return None, None, f"fetch_failed ({last_err})"

# ---------- push ----------

def read_token():
    if not os.path.exists(ENV_FILE):
        return None
    for line in open(ENV_FILE, encoding="utf-8"):
        line = line.strip()
        if line.startswith("MATCHES_WRITE_TOKEN="):
            return line.split("=", 1)[1].strip().strip('"').strip("'")
    return None

def api_post(path, payload):
    token = read_token()
    if not token or re.search(r'[\s"\\]', token):
        raise RuntimeError("missing or invalid MATCHES_WRITE_TOKEN in .env.matches.local")
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    if len(body) > MAX_BODY_BYTES:
        raise RuntimeError("API request exceeds 1 MiB; leaving records queued")
    # Token goes through stdin config; neither credentials nor payload in argv.
    cfg = (f'header = "Authorization: Bearer {token}"\n'
           f'header = "Content-Type: application/json"\n')
    with tempfile.NamedTemporaryFile() as request_file:
        request_file.write(body)
        request_file.flush()
        out = subprocess.run(
            ["curl", "-4", "-sS", "--fail-with-body", "--max-time", "30",
             "-K", "-", PUSH_URL + path, "--data-binary", f"@{request_file.name}"],
            input=cfg, capture_output=True, text=True)
    if out.returncode:
        raise RuntimeError(f"API POST {path or '/matches'} failed (curl exit {out.returncode})")
    try:
        result = json.loads(out.stdout)
    except ValueError:
        raise RuntimeError("API returned invalid JSON") from None
    if not isinstance(result, dict):
        raise RuntimeError("API returned an invalid response")
    return result

def sync_status(ids, include_demo_status=True):
    ids = list(dict.fromkeys(ids))
    existing, missing_demo = set(), set()
    for start in range(0, len(ids), EXISTS_BATCH_SIZE):
        batch = ids[start:start + EXISTS_BATCH_SIZE]
        body = {"match_ids": batch}
        if include_demo_status:
            body["include_demo_status"] = True
        result = api_post("/exists", body)
        found, missing = result.get("existing"), result.get("missing")
        if (not isinstance(found, list) or not isinstance(missing, list)
                or any(type(x) is not int for x in found + missing)
                or len(set(found + missing)) != len(found + missing)
                or set(found + missing) != set(batch)):
            raise RuntimeError("invalid /matches/exists response; refusing to guess sync state")
        existing.update(found)
        if include_demo_status:
            pending = result.get("missing_demo")
            if (not isinstance(pending, list) or any(type(x) is not int for x in pending)
                    or len(set(pending)) != len(pending) or not set(pending).issubset(found)):
                raise RuntimeError("invalid missing_demo response; leaving demo retry queue unchanged")
            missing_demo.update(pending)
    return existing, missing_demo

def existing_ids(ids):
    return sync_status(ids, include_demo_status=False)[0]

def mark_synced(conn, ids, complete_ids=None):
    if complete_ids is None:
        conn.executemany("""INSERT INTO sync_state (match_id, synced_at) VALUES (?, ?)
            ON CONFLICT(match_id) DO UPDATE SET synced_at=excluded.synced_at""",
            [(match_id, now_iso()) for match_id in ids])
    else:
        conn.executemany("""INSERT INTO sync_state (match_id, synced_at, demo_synced) VALUES (?, ?, ?)
            ON CONFLICT(match_id) DO UPDATE SET synced_at=excluded.synced_at, demo_synced=excluded.demo_synced""",
            [(match_id, now_iso(), int(match_id in complete_ids)) for match_id in ids])
    conn.commit()

def push_matches(conn, matches):
    for start in range(0, len(matches), PUSH_BATCH_SIZE):
        batch = matches[start:start + PUSH_BATCH_SIZE]
        # no_demo is local bookkeeping, matching the previous public format.
        payload = [{k: v for k, v in m.items() if k != "no_demo"} for m in batch]
        result = api_post("", payload)
        inserted, skipped = result.get("inserted"), result.get("skipped")
        if (result.get("ok") is not True or type(inserted) is not int
                or type(skipped) is not int or min(inserted, skipped) < 0
                or inserted + skipped != len(batch)):
            raise RuntimeError("invalid append acknowledgement; leaving records queued")
        mark_synced(conn, [m["match_id"] for m in batch])
        print(f"push: inserted={inserted}, skipped={skipped}, total={result.get('total')}")

def push_demo_links(conn, matches):
    for start in range(0, len(matches), PUSH_BATCH_SIZE):
        batch = matches[start:start + PUSH_BATCH_SIZE]
        patches = [{"match_id": m["match_id"], "demo_link": m["demo_link"]} for m in batch]
        result = api_post("/demo-links", {"matches": patches})
        filled, skipped, complete = result.get("filled"), result.get("skipped"), result.get("complete")
        ids = {m["match_id"] for m in patches}
        if (result.get("ok") is not True or type(filled) is not int or type(skipped) is not int
                or min(filled, skipped) < 0 or filled + skipped != len(batch)
                or not isinstance(complete, list) or any(type(x) is not int for x in complete)
                or len(set(complete)) != len(complete) or set(complete) != ids):
            raise RuntimeError("invalid demo-fill acknowledgement; leaving records queued")
        mark_synced(conn, ids, complete_ids=ids)
        print(f"demo fill: filled={filled}, skipped={skipped}, total={result.get('total')}")

def has_demo(value):
    return isinstance(value, str) and bool(value.strip())

def write_snapshot(conn):
    # This includes pending local rows, and is never sent to the API.
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=HERE,
                                     prefix=".matches-", delete=False) as f:
        try:
            json.dump(all_matches(conn), f, ensure_ascii=False)
            f.close()
            os.replace(f.name, SNAPSHOT)
        finally:
            if os.path.exists(f.name):
                os.unlink(f.name)

# ---------- pipeline ----------

def collect(conn, no_push=False):
    html, via = fetch_results_page(BASE)
    if is_challenge(html):
        raise RuntimeError(f"Featured results: challenge via {via}; no details fetched or uploaded")
    parsed_all = parse(html)
    save_page(conn, BASE, "results", None, html)
    print(f"[{now_iso()}] Featured results via {via}: {len(parsed_all)} matches")
    # Missing-demo rows stay eligible even after they leave Featured results.
    candidates = {r["match_id"]: dict(r) for r in conn.execute("""SELECT m.*
        FROM matches m LEFT JOIN sync_state s USING (match_id)
        WHERE (s.synced_at IS NULL OR COALESCE(s.demo_synced, 0)=0) AND m.source=?""", (SOURCE,))}
    for m in parsed_all:
        local = conn.execute('SELECT * FROM matches WHERE match_id=? AND source=?', (m['match_id'], SOURCE)).fetchone()
        old = candidates.get(m["match_id"], dict(local) if local else {})
        candidates[m["match_id"]] = {**old, **{k: v for k, v in m.items() if v is not None}}
    existing, missing_demo = sync_status(candidates)
    mark_synced(conn, existing, complete_ids=existing - missing_demo)
    missing = sorted(set(candidates) - existing, reverse=True)
    print(f"sync: checked={len(candidates)}, existing={len(existing)}, missing={len(missing)}, missing_demo={len(missing_demo)}")
    ready, demo_updates, failed = [], [], 0
    for match_id in sorted(set(missing) | missing_demo, reverse=True):
        m = candidates[match_id]
        already_exists = match_id in existing
        local = conn.execute('SELECT * FROM matches WHERE match_id=?', (match_id,)).fetchone()
        if already_exists and local:
            m = dict(local)
        m.setdefault("fetched_at", now_iso())
        if not already_exists or not local:
            upsert_match(conn, m)
        state = conn.execute("SELECT detail_ready FROM sync_state WHERE match_id=?", (match_id,)).fetchone()
        if has_demo(m.get('demo_link')) and (already_exists or (state and state['detail_ready'] and m.get('match_time'))):
            (demo_updates if already_exists else ready).append(m)
            continue
        archived = load_archived_detail(conn, match_id)
        link, mtime, status = extract_detail(archived, match_id) if archived else (None, None, "not_archived")
        # A no-demo archive is stale for this purpose: request the live detail
        # again instead of treating yesterday's absent link as a final result.
        if status != "ok" or not has_demo(link) or not mtime:
            link, mtime, status = fetch_detail(conn, m)
            time.sleep(1)
        if status not in ("ok", "no_demo") or not mtime:
            failed += 1
            print(f"  match {match_id}: {status}; queued, not uploaded")
            continue
        if already_exists:
            conn.execute('UPDATE matches SET demo_link=?, no_demo=?, updated_at=? WHERE match_id=?',
                         (link, int(status == 'no_demo'), now_iso(), match_id))
        else:
            m.update(demo_link=link, match_time=mtime, no_demo=status == 'no_demo', match_date=mtime[:10])
            upsert_match(conn, m)
        conn.execute("""INSERT INTO sync_state (match_id, detail_ready, demo_synced) VALUES (?, 1, 0)
            ON CONFLICT(match_id) DO UPDATE SET detail_ready=1, demo_synced=0""", (match_id,))
        conn.commit()
        saved = dict(conn.execute('SELECT * FROM matches WHERE match_id=?', (match_id,)).fetchone())
        if already_exists:
            if has_demo(link):
                demo_updates.append(saved)
            else:
                print(f"  match {match_id}: demo still unavailable; queued for next run")
        else:
            ready.append(saved)
        print(f"  match {match_id}: detail ready [{status}]")
    if ready and not no_push:
        push_matches(conn, ready)
    elif not ready:
        print("push skipped: no ready new matches")
    else:
        print(f"push disabled: {len(ready)} ready matches remain queued")
    if demo_updates and not no_push:
        push_demo_links(conn, demo_updates)
    elif demo_updates:
        print(f"demo fill disabled: {len(demo_updates)} links remain queued")
    write_snapshot(conn)
    total = conn.execute("SELECT COUNT(*) FROM matches WHERE source=?", (SOURCE,)).fetchone()[0]
    print(f"[{now_iso()}] done: ready={len(ready)}, demo_updates={len(demo_updates)}, failed={failed}, local_total={total}")
    return 1 if failed else 0

def main():
    global BROWSER_FETCHER
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--no-push", action="store_true", help="check D1 and collect locally without appending")
    parser.add_argument("--backend", choices=("nodriver", "curl"), default="nodriver")
    parser.add_argument("--headless", action="store_true", help="diagnostic option; headed mode is the tested default")
    args = parser.parse_args()
    with open(os.path.join(HERE, ".fetch.lock"), "a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("another fetch is running; skipped")
            return 0
        conn = db()
        try:
            if args.backend == "nodriver":
                from nodriver_fetcher import NodriverFetcher
                BROWSER_FETCHER = NodriverFetcher(headless=args.headless)
            return collect(conn, args.no_push)
        except Exception as exc:
            print(f"[{now_iso()}] FAILED: {exc}", file=sys.stderr)
            return 1
        finally:
            conn.close()
            if BROWSER_FETCHER is not None:
                print(f"browser pages: {BROWSER_FETCHER.counts}")
                BROWSER_FETCHER.close()
                BROWSER_FETCHER = None

if __name__ == "__main__":
    sys.stdout.reconfigure(line_buffering=True)
    sys.exit(main())
