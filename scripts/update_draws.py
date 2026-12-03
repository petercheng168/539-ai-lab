#!/usr/bin/env python3
"""Update Daily 539 draws safely; official API first, public history fallback.

On GitHub Actions, writes data/draws.json, data/sync_status.json.
No invented draws, no HTTP certificate bypass, no dropping of existing records.
"""
from __future__ import annotations

import datetime as dt
from html.parser import HTMLParser
import json
import re
import sys
import urllib.parse
import urllib.request
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / 'data' / 'draws.json'
STATUS = ROOT / 'data' / 'sync_status.json'
API = 'https://api.taiwanlottery.com/TLCAPIWeB/Lottery/Daily539Result'
FALLBACK = 'https://lottery.timetable.tw/draws/jin-cai-539'
RECENT_ARCHIVE = 'https://star539.com/games/daily539'
TZ = ZoneInfo('Asia/Taipei')
HEADERS = {'Accept': 'application/json,text/html;q=0.9,*/*;q=0.5',
           'User-Agent': 'Mozilla/5.0 (compatible; Daily539HistoryUpdate/1.0)'}


def now_tw():
    return dt.datetime.now(TZ)


def normalize(date, nums, period=None):
    if not isinstance(date, str):
        raise ValueError('date not string')
    date = date[:10].replace('/', '-')
    if not re.fullmatch(r'\d{4}-\d{2}-\d{2}', date):
        raise ValueError(f'invalid date {date!r}')
    actual = dt.date.fromisoformat(date)
    if actual > now_tw().date():
        raise ValueError(f'future result is forbidden: {date}')
    if not isinstance(nums, list) or len(nums) != 5 or any(isinstance(n, bool) for n in nums):
        raise ValueError('not 5 numbers')
    values = [int(x) for x in nums]
    if len(set(values)) != 5 or any(n not in range(1, 40) for n in values):
        raise ValueError(f'bad 5 numbers: {nums}')
    item = {'date': date, 'nums': sorted(values)}
    if period is not None and str(period).strip():
        item['period'] = str(period)
    return item


def fetch_url(url, content_type='json'):
    req = urllib.request.Request(url, headers=HEADERS)
    with urllib.request.urlopen(req, timeout=23) as r:
        data = r.read(4_000_001)
    if len(data) > 4_000_000:
        raise ValueError('response larger than 4 MB')
    return json.loads(data) if content_type == 'json' else data.decode('utf-8', 'replace')


def official_month(year, month):
    ym = f'{year:04d}-{month:02d}'
    url = f'{API}?period&month={ym}&pageNum=1&pageSize=50'
    obj = fetch_url(url)
    records = obj.get('content', {}).get('daily539Res')
    if not isinstance(records, list):
        raise ValueError(f'{ym}: official response has no daily539Res')
    output = []
    for row in records:
        vals = row.get('drawNumberAppear') or row.get('drawNumberSize')
        item = normalize(row.get('lotteryDate'), vals, row.get('period'))
        if item['date'].startswith(ym):
            output.append(item)
    return output


class CleanHTML(HTMLParser):
    def __init__(self):
        super().__init__()
        self.text = []
        self.skip = 0
    def handle_starttag(self, tag, attrs):
        if tag in ('script', 'style', 'svg'):
            self.skip += 1
    def handle_endtag(self, tag):
        if tag in ('script', 'style', 'svg') and self.skip:
            self.skip -= 1
    def handle_data(self, data):
        if not self.skip and data.strip():
            self.text.append(data.strip())


def parse_public_html(html, year, month):
    """Parse a public month archive using the visible dated prize records only."""
    parser = CleanHTML()
    parser.feed(html)
    text = ' '.join(parser.text)
    # A historic record appears as:
    # 期別：115000289 • 2026/11/30 開獎號碼 15 29 31 32 36
    reg = re.compile(r'期別\s*[：:]\s*(\d{7,12})\s*[•·]?\s*(\d{4}/\d{1,2}/\d{1,2})\s*開獎號碼\s*((?:\d{1,2}\s+){4}\d{1,2})(?!\d)')
    out = {}
    for m in reg.finditer(text):
        date = m.group(2).replace('/', '-')
        date = '-'.join(f'{int(x):02d}' if i else x for i, x in enumerate(date.split('-')))
        item = normalize(date, list(map(int, m.group(3).split())), m.group(1))
        if date.startswith(f'{year:04d}-{month:02d}'):
            if date in out and out[date]['nums'] != item['nums']:
                raise ValueError(f'Conflicting public records on {date}')
            out[date] = item
    return list(out.values())


def public_month(year, month):
    url = f'{FALLBACK}?{urllib.parse.urlencode({"year":year,"month":month})}'
    items = parse_public_html(fetch_url(url, 'html'), year, month)
    if not items:
        raise ValueError(f'{year}-{month:02d}: no parseable public records')
    return items


def recent_archive():
    parser = CleanHTML()
    parser.feed(fetch_url(RECENT_ARCHIVE, 'html'))
    pattern = re.compile(
        r'(\d{9})\s*·\s*民國\d+年第\d+期\s*'
        r'(\d{4}/\d{2}/\d{2})[（(][^）)]{1,8}[）)]\s*'
        r'((?:\d{1,2}\s+){4}\d{1,2})(?!\d)'
    )
    rows = [
        normalize(date, list(map(int, nums.split())), period)
        for period, date, nums in pattern.findall(' '.join(parser.text))
    ]
    if not rows:
        raise ValueError('no parseable draw records in recent archive')
    return rows


def previous_month(year, month):
    return (year-1, 12) if month == 1 else (year, month-1)


def expected_latest_date(now):
    """Mon-Sat drawing: before 21:00 Asia/Taipei use preceding draw day."""
    date = now.date()
    if now.weekday() == 6 or now.hour < 21:
        date -= dt.timedelta(days=1)
    while date.weekday() == 6:
        date -= dt.timedelta(days=1)
    return date.isoformat()


def collect(now):
    months = [(now.year, now.month), previous_month(now.year, now.month)]
    rows, sources, errors = [], [], []
    for year, month in months:
        try:
            block = official_month(year, month)
            # Empty current month is legitimate before the first draw.
            sources.append(f'Official API {year}-{month:02d}: {len(block)}')
        except Exception as e:
            errors.append(f'Official API {year}-{month:02d}: {type(e).__name__}: {str(e)[:150]}')
            try:
                block = public_month(year, month)
                sources.append(f'Public history fallback {year}-{month:02d}: {len(block)}')
            except Exception as e2:
                errors.append(f'Fallback {year}-{month:02d}: {type(e2).__name__}: {str(e2)[:150]}')
                continue
        rows.extend(block)
    expected = expected_latest_date(now)
    if max((row['date'] for row in rows), default='') < expected:
        try:
            recent = [
                row for row in recent_archive()
                if row['date'][:7] in {f'{year:04d}-{month:02d}' for year, month in months}
            ]
            existing_dates = {row['date'] for row in rows}
            extra = [row for row in recent if row['date'] not in existing_dates]
            rows.extend(extra)
            sources.append(f'Star539 recent archive: {len(extra)} additional dates')
        except Exception as exc:
            errors.append(f'Recent archive: {type(exc).__name__}: {str(exc)[:150]}')
    if not rows:
        raise RuntimeError('all sources failed: ' + ' | '.join(errors))
    return rows, sources, errors


def main():
    timestamp = now_tw().isoformat(timespec='seconds')
    old_status = {}
    if STATUS.exists():
        try:
            old_status = json.loads(STATUS.read_text())
        except Exception:
            pass
    original = json.loads(DATA.read_text(encoding='utf-8'))
    saved = {d['date']: normalize(d['date'], d['nums'], d.get('period')) for d in original.get('draws', [])}
    if len(saved) < 50:
        raise RuntimeError('seed archive has fewer than 50 records: refusing update')
    try:
        result, sources, errors = collect(now_tw())
        added, corrected, disagreements = 0, 0, []
        for row in result:
            old = saved.get(row['date'])
            if old is None:
                added += 1
                saved[row['date']] = row
            elif old['nums'] != row['nums']:
                # The archive is never silently changed, especially by fallback HTML.
                disagreements.append(row['date'])
            elif row.get('period') and not old.get('period'):
                old['period'] = row['period']
        if disagreements:
            raise ValueError('existing result conflict; manual review required: ' + ','.join(disagreements))
        expected = expected_latest_date(now_tw())
        if max(saved) < expected:
            raise RuntimeError(f'Latest draw {max(saved)} is older than expected {expected}; please retry after publication. Sources: {sources}. Warnings: {errors}')
        original.update({'schema': 2, 'source': 'Taiwan Lottery API; public historical archive fallback', 'updatedAt': timestamp,
                         'draws': [saved[d] for d in sorted(saved)]})
        DATA.write_text(json.dumps(original, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
        STATUS.write_text(json.dumps({'ok': True, 'attemptedAt': timestamp, 'lastSuccessAt': timestamp,
                                      'message': f'validated {len(result)} entries; +{added} new, {corrected} corrections; latest {max(saved)}',
                                      'sources': sources, 'warnings': errors, 'latestDate': max(saved), 'count': len(saved)},
                                     ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
        print(f'SUCCESS: {len(saved)} dates, added {added}, latest {max(saved)}, sources={sources}, errors={errors}')
        return 0
    except Exception as e:
        STATUS.write_text(json.dumps({'ok': False, 'attemptedAt': timestamp,
                                      'lastSuccessAt': old_status.get('lastSuccessAt'),
                                      'message': str(e)[:700], 'latestDate': max(saved), 'count': len(saved)},
                                     ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
        print('FAILURE (existing draw archive preserved): ' + str(e), file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
