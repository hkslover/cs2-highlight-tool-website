import asyncio
import unittest

import fetch_hltv as collector
from nodriver_fetcher import read_page
from test_fetch_hltv import DETAIL, result_html


class FakePage:
    def __init__(self, html):
        self.html = html

    async def get_content(self):
        return self.html


class FakeBrowser:
    def __init__(self, html):
        self.html = html
        self.stopped = False

    async def get(self, url):
        return FakePage(self.html)

    def stop(self):
        self.stopped = True


class BrowserAdapterTests(unittest.IsolatedAsyncioTestCase):
    async def read(self, html, kind='detail', match_id=1):
        return await read_page(FakeBrowser(html), 'https://www.hltv.org/matches/1/a-vs-b', kind,
                               match_id, collector.parse, collector.extract_detail,
                               collector.is_challenge, timeout=0.01, interval=0)

    async def test_challenge_content_cannot_be_returned_as_a_detail(self):
        with self.assertRaisesRegex(RuntimeError, 'challenge'):
            await self.read('<title>Just a moment...</title>')

    async def test_unrelated_previous_match_content_cannot_be_returned(self):
        html = '<link rel="canonical" href="https://www.hltv.org/matches/2/a-vs-b">' + DETAIL
        with self.assertRaisesRegex(RuntimeError, 'invalid_detail'):
            await self.read(html)

    async def test_detail_requires_real_timestamp(self):
        with self.assertRaisesRegex(RuntimeError, 'missing_match_time'):
            await self.read(DETAIL.replace(' data-unix="1796374800000"', ''))

    async def test_general_results_cannot_be_returned_as_featured(self):
        with self.assertRaisesRegex(RuntimeError, 'featured_section_missing'):
            await self.read(result_html(1).replace('class="big-results"', 'class="allres"'), 'results', None)


    async def test_valid_featured_html_is_returned_without_loading_general_results(self):
        html = await self.read(result_html(1), 'results', None)
        self.assertEqual([m['match_id'] for m in collector.parse(html)], [1])


if __name__ == '__main__':
    unittest.main()
