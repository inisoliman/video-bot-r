"""Offline Chromium checks on production series HTML, routes and detail model.

Only SQL/data and Telegram transport are faked. All browser requests are restricted
to this local Flask server or an intercepted SDK stub. No environment credentials.
Run: python tests/miniapp_series_browser_check.py
"""

import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from tests import support  # noqa: E402: network blocked before production imports

import contextlib
import json
from pathlib import Path
import threading
from types import SimpleNamespace
from unittest import mock

from flask import Flask
from playwright.sync_api import sync_playwright, expect
from werkzeug.serving import make_server

import db_manager as db
from handlers import helpers
import miniapp
import miniapp_series as catalog
from tests.test_miniapp_series import video
from tests.test_miniapp_share import BOT_TOKEN, NOW, signed_init_data

SDK_URL = 'https://telegram.org/js/telegram-web-app.js'
TITLE = 'حكايات المدينة — A long series title للاختبار على شاشة صغيرة'
ROWS = [video(i, i) for i in range(1, 26)] + [
    video(26, quality='1080p'), video(27, 2, quality='1080p'), video(28, season=2),
    video(29, season=None, quality=''), video(41)]
for row in ROWS:
    row['metadata']['series_name'] = TITLE
CARDS = [dict(ROWS[-1], episode_count=27, season_count=3, quality_count=3)] + [
    dict(video(200+i, metadata=dict(series_name=f'مسلسل {i}', status='مدبلج')),
         episode_count=1, season_count=1, quality_count=1) for i in range(11)]
ARTIFACTS = Path(ROOT) / 'output' / 'playwright' / 'series-cards'


def list_fixture(query='', page=0, category_id=None):
    cards = [card for card in CARDS if query in card['metadata']['series_name']
             and (category_id is None or card['category_id'] == category_id)]
    return cards[page * 10:page * 10 + 10], len(cards)


def install_fakes(stack):
    stack.enter_context(mock.patch.dict(os.environ, {
        'BOT_TOKEN': '', 'DATABASE_URL': '', 'MINIAPP_BOT_TOKEN': BOT_TOKEN,
        'APP_URL': 'https://example.invalid', 'MINIAPP_BOT_USERNAME': 'ExampleBot',
    }))
    stack.enter_context(mock.patch.object(miniapp, '_now', return_value=NOW))
    stack.enter_context(mock.patch.object(catalog, 'list_series', side_effect=list_fixture))
    stack.enter_context(mock.patch.object(db, 'get_series_videos', return_value=ROWS))
    stack.enter_context(mock.patch.object(db, 'get_video_by_id',
                                         side_effect=lambda vid: next((r for r in ROWS if r['id'] == vid), None)))
    stack.enter_context(mock.patch.object(db, 'search_videos', return_value=([video(1)], 1)))
    stack.enter_context(mock.patch.object(db, 'get_miniapp_categories',
                                         return_value=[dict(id=1, name='مسلسلات', count=12)]))
    stack.enter_context(mock.patch.object(db, 'increment_video_view_count', return_value=True))
    stack.enter_context(mock.patch.object(db, 'add_to_history', return_value=True))
    stack.enter_context(mock.patch.object(helpers, 'check_subscription', return_value=(True, [])))


def browser_context(browser, base, signature=None):
    context = browser.new_context(viewport=dict(width=390, height=844), color_scheme='dark')
    sdk = 'window.Telegram={WebApp:{initData:' + json.dumps(signature or '') + \
          ',ready:function(){},expand:function(){},close:function(){window.__closed=true;}}};'

    def route(request_route):
        url = request_route.request.url
        if url == SDK_URL:
            if signature is None:
                request_route.abort()
            else:
                request_route.fulfill(content_type='application/javascript', body=sdk)
        elif '/app/thumb/' in url:
            request_route.fulfill(status=204)
        elif url.startswith(base + '/'):
            request_route.continue_()
        else:
            request_route.abort()

    context.route('**/*', route)
    return context


def loaded(page):
    expect(page.locator('#grid')).to_have_attribute('aria-busy', 'false')


def no_overflow(page):
    assert page.evaluate('document.documentElement.scrollWidth <= window.innerWidth'), 'horizontal page overflow'


def run_checks(browser, base, bot):
    context = browser_context(browser, base, signed_init_data())
    page = context.new_page()
    errors, requests = [], []
    page.on('pageerror', lambda error: errors.append(str(error)))
    page.on('request', lambda request: requests.append(request))
    page.goto(base + '/app')
    loaded(page)
    page.locator('#seriesView').click()
    loaded(page)
    expect(page.locator('[data-series-id]')).to_have_count(10)
    expect(page.locator('[data-video-id]')).to_have_count(0)
    expect(page.locator('.card').first).to_contain_text('27 حلقة')
    page.locator('#q').fill('no matching series')
    expect(page.locator('#status')).to_contain_text('لا توجد نتائج')
    expect(page.locator('#grid')).to_be_hidden()
    page.locator('#q').fill('')
    expect(page.locator('[data-series-id]')).to_have_count(10)
    with mock.patch.object(catalog, 'list_series', side_effect=RuntimeError('private list failure')):
        page.locator('#seriesView').click()
        expect(page.locator('#retry')).to_be_visible()
    page.locator('#retry').click()
    loaded(page)
    expect(page.locator('[data-series-id]')).to_have_count(10)
    ARTIFACTS.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=str(ARTIFACTS / 'series-mobile.png'), full_page=True)
    no_overflow(page)

    page.locator('#next').click()
    loaded(page)
    expect(page.locator('[data-series-id]')).to_have_count(2)
    expect(page.locator('#next')).to_be_disabled()
    page.locator('#prev').click()
    loaded(page)
    page.locator('#q').fill('حكايات')
    expect(page.locator('[data-series-id]')).to_have_count(1)
    page.locator('[data-series-id="41"]').click()
    loaded(page)
    expect(page.locator('#seriesTitle')).to_have_text(TITLE)
    expect(page.locator('#q')).to_be_hidden()
    expect(page.locator('#seasonSelect option')).to_have_count(3)
    expect(page.locator('#qualitySelect')).to_have_value('')
    expect(page.locator('[data-video-id]')).to_have_count(1)
    page.locator('#seasonSelect').select_option('1')
    loaded(page)
    expect(page.locator('#qualitySelect')).to_have_value('1080p')
    expect(page.locator('#qualitySummary')).to_contain_text('23 ناقصة')
    page.locator('#qualitySelect').select_option('720p')
    loaded(page)
    expect(page.locator('[data-video-id]')).to_have_count(10)
    assert page.locator('[data-video-id]').evaluate_all('(nodes) => nodes.map(n=>n.dataset.videoId)') == \
        ['41'] + [str(i) for i in range(2, 11)]
    assert not bot.copy_message.called, 'read-only browsing sent a video'
    assert all('initData' not in request.url for request in requests), 'signature leaked into URL'
    detail_request = next(r for r in requests if '/api/series/41?' in r.url)
    assert detail_request.headers.get('x-telegram-init-data') == signed_init_data()

    for width, theme in ((320, 'dark'), (768, 'light'), (1280, 'dark')):
        page.set_viewport_size(dict(width=width, height=900))
        page.emulate_media(color_scheme=theme)
        no_overflow(page)
        page.screenshot(path=str(ARTIFACTS / f'episodes-{width}-{theme}.png'), full_page=True)
    page.locator('#next').click()
    loaded(page)
    assert page.locator('[data-video-id]').first.get_attribute('data-video-id') == '11'

    # The real Flask detail route and real detail logic fail, then recover on retry.
    with mock.patch.object(db, 'get_series_videos', side_effect=RuntimeError('private database detail')):
        page.locator('#next').click()
        expect(page.locator('#retry')).to_be_visible()
        expect(page.locator('#status')).to_contain_text('تعذر')
        assert 'private database detail' not in page.locator('body').inner_text()
        page.screenshot(path=str(ARTIFACTS / 'episodes-error.png'), full_page=True)
    page.locator('#retry').click()
    loaded(page)
    expect(page.locator('[data-video-id]')).to_have_count(5)
    page.locator('#seriesBack').focus()
    page.keyboard.press('Enter')
    loaded(page)
    expect(page.locator('[data-series-id]')).to_have_count(1)
    expect(page.locator('[data-series-id="41"]')).to_be_focused()
    expect(page.locator('#q')).to_have_value('حكايات')

    # A late detail response cannot overwrite the video view selected meanwhile.
    entered, release = threading.Event(), threading.Event()
    original = catalog.series_detail

    def delayed_detail(video_id, selection):
        entered.set()
        assert release.wait(5), 'stale-response barrier timeout'
        return original(video_id, selection)

    with mock.patch.object(catalog, 'series_detail', side_effect=delayed_detail):
        with page.expect_response(lambda response: '/api/series/41?' in response.url) as late:
            page.locator('[data-series-id="41"]').click()
            assert entered.wait(3)
            expect(page.locator('#grid')).to_have_attribute('aria-busy', 'true')
            page.locator('#videosView').click()
            loaded(page)
            release.set()
        assert late.value.status == 200
        # A stale fetch deliberately ignores its body, so requestfinished may not fire.
        # Drain the response microtask before inspecting the still-selected view.
        page.evaluate('() => new Promise(resolve => setTimeout(resolve, 0))')
        expect(page.locator('#seriesDetail')).to_be_hidden()
        expect(page.locator('[data-video-id]')).to_have_count(1)

    # Real existing delivery route: correct deduplicated episode, signed owner only.
    page.locator('#seriesView').click()
    loaded(page)
    page.locator('[data-series-id="41"]').click()
    loaded(page)
    page.locator('#seasonSelect').select_option('1')
    loaded(page)
    page.locator('#qualitySelect').select_option('720p')
    loaded(page)
    page.locator('[data-video-id="41"]').click()
    expect(page.locator('#toast')).to_contain_text('تم إرسال')
    bot.copy_message.assert_called_once_with(500, -100555, 141)
    assert not errors, errors
    context.close()
    print('OK: grouping, pages, search, selections, numeric order, signed private send, retry, back, stale replies, RTL/screenshots')

    # Older SDK without new methods works; absence of signed data has a truthful fallback.
    for signature in (None, '', signed_init_data()):
        context = browser_context(browser, base, signature)
        page = context.new_page()
        page.goto(base + '/app')
        loaded(page)
        page.locator('#seriesView').click()
        loaded(page)
        page.locator('[data-series-id="41"]').click()
        if not signature:
            expect(page.locator('#toast')).to_contain_text('داخل تيليجرام')
            expect(page.locator('#seriesDetail')).to_be_hidden()
            page.locator('#videosView').click()
            loaded(page)
            expect(page.locator('[data-video-id]')).to_have_count(1)
        else:
            loaded(page)
            expect(page.locator('#seasonSelect')).to_be_visible()
        context.close()
    print('OK: unsigned browsing fallback and legacy SDK detail flow')


def main():
    with contextlib.ExitStack() as stack:
        install_fakes(stack)
        bot = mock.Mock()
        bot.copy_message.return_value = SimpleNamespace(message_id=999)
        app = Flask('series-browser-check')
        miniapp.register_miniapp(app, bot=bot)
        server = make_server('127.0.0.1', 0, app, threaded=True)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch()
                try:
                    run_checks(browser, f'http://127.0.0.1:{server.server_port}', bot)
                finally:
                    browser.close()
        finally:
            server.shutdown()
    return 0


if __name__ == '__main__':
    sys.exit(main())
