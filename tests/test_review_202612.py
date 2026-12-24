"""2026-12 全面檢視的回歸測試：樣式缺漏、交易日倒數、空狀態、產業篩選。"""
import re
import sys
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
import market_calendar as mc
import update_dashboard as u


def stock(code, start, end, **kw):
    return dict({'code': code, 'name': f'股{code}', 'exchange': 'TWSE', 'ann_date': start,
                 'period_start': start, 'period_end': end, 'auction': '2分撮合', 'disp_count': 1}, **kw)


def group(*stocks):
    return {s['period_start']: {'period_start': s['period_start'],
                                'period_end': max(x['period_end'] for x in stocks),
                                'ann_date': s['ann_date'],
                                'stocks': [x for x in stocks if x['period_start'] == s['period_start']]}
            for s in stocks}


class CalendarTests(unittest.TestCase):
    def test_countdown_skips_weekend_and_holiday(self):
        # 12/25 行憲紀念日休市、12/26–27 週末：12/24 的下一交易日是 12/28
        self.assertEqual(mc.next_session(date(2026, 12, 24)), date(2026, 12, 28))
        self.assertEqual(mc.sessions_left(date(2026, 12, 23), date(2026, 12, 28)), 2)
        self.assertEqual(mc.sessions_left(date(2026, 12, 28), date(2026, 12, 28)), 0)

    def test_official_period_is_five_sessions(self):
        # 證交所公告 12/24–12/31 為 5 個交易日的處置期
        self.assertEqual(1 + mc.sessions_left(date(2026, 12, 24), date(2026, 12, 31)), 5)

    def test_warns_before_calendar_runs_out(self):
        self.assertFalse(mc.needs_extension(date(2027, 6, 1)))
        self.assertTrue(mc.needs_extension(date(2027, 12, 1)))


class NextSessionTests(unittest.TestCase):
    today = date(2026, 12, 24)

    def test_lists_resuming_and_newly_disposed(self):
        active = group(stock('1111', date(2026, 12, 18), self.today),
                       stock('2222', date(2026, 12, 18), date(2026, 12, 29)))
        upcoming = group(stock('3333', date(2026, 12, 28), date(2027, 1, 4)),
                         stock('4444', date(2026, 12, 29), date(2027, 1, 5)))
        nxt, resumes, starts = u.next_session_changes(active, upcoming, self.today)
        self.assertEqual(nxt, date(2026, 12, 28))
        self.assertEqual([s['code'] for s in resumes], ['1111'])
        self.assertEqual([s['code'] for s in starts], ['3333'])

    def test_back_to_back_disposition_is_not_reported_as_resuming(self):
        active = group(stock('1111', date(2026, 12, 18), self.today))
        upcoming = group(stock('1111', date(2026, 12, 28), date(2027, 1, 4)))
        _, resumes, starts = u.next_session_changes(active, upcoming, self.today)
        self.assertEqual(resumes, [])
        self.assertEqual([s['code'] for s in starts], ['1111'])

    def test_schedule_shows_sessions_and_resume_date(self):
        html = u.render_release_schedule(
            group(stock('2222', date(2026, 12, 18), date(2026, 12, 29))), self.today)
        self.assertIn('剩 2 日', html)
        self.assertIn('12/30（三） 恢復', html)
        self.assertNotIn('D+', html)


class BatchLabelTests(unittest.TestCase):
    def test_mixed_end_dates_are_both_shown(self):
        ps = date(2026, 12, 21)
        batch = group(stock('1', ps, date(2026, 12, 28)), stock('2', ps, date(2026, 12, 30)))[ps]
        html = u.render_batch_block(batch, {}, date(2026, 12, 23), is_latest=True)
        self.assertIn('12/21 – 12/28／12/30', html)
        self.assertNotIn('最新公告', html)

    def test_last_day_wins_over_latest(self):
        ps = date(2026, 12, 21)
        html = u.render_batch_block(group(stock('1', ps, date(2026, 12, 28)))[ps], {},
                                    date(2026, 12, 28), is_latest=True)
        self.assertIn('最後一天', html)


class AttentionSourceTests(unittest.TestCase):
    KEYS = ('Number', 'Code', 'Name', 'RecentlyMetAttentionSecuritiesCriteria')

    def fetch(self, rows):
        with patch.dict(u.SOURCE_STATUS, {}, clear=True), patch.object(u, 'fetch_json', return_value=rows):
            return u.fetch_twse_notetrans(), dict(u.SOURCE_STATUS['twse_notetrans'])

    def test_single_blank_row_means_no_attention_stocks(self):
        rows, status = self.fetch([dict.fromkeys(self.KEYS, '')])
        self.assertEqual((rows, status['ok'], status['rows']), ([], True, 0))

    def test_blank_row_among_real_rows_or_renamed_fields_still_fails(self):
        real = dict(zip(self.KEYS, ('1', '2330', '台積電', '連續二次')))
        for payload in ([real, dict.fromkeys(self.KEYS, '')], [{'SecurityCode': '', 'Name': ''}]):
            _, status = self.fetch(payload)
            self.assertFalse(status['ok'])


class EmptyStateTests(unittest.TestCase):
    def test_zero_attention_is_stated_and_differs_from_failure(self):
        ok = {'twse_notetrans': {'ok': True}, 'tpex_warning': {'ok': True}}
        with patch.dict(u.SOURCE_STATUS, ok, clear=True):
            self.assertIn('12/23 沒有股票', u.render_tab3([], [], {}, {}, date(2026, 12, 23)))
        with patch.dict(u.SOURCE_STATUS, {**ok, 'tpex_warning': {'ok': False}}, clear=True):
            html = u.render_tab3([], [], {}, {}, date(2026, 12, 23))
            self.assertNotIn('沒有股票', html)
            self.assertIn('來源暫時無法取得', html)

    def test_banner_reports_both_markets_without_dangling_colon(self):
        args = (None, 1, 0, 0, None, [], [], date(2026, 12, 23))
        with patch.dict(u.SOURCE_STATUS, {'twse_notetrans': {'ok': True}, 'tpex_warning': {'ok': True}}, clear=True):
            self.assertIn('注意累計 上市 0 檔・上櫃 0 檔</div>', u.render_context_banner(*args))
        with patch.dict(u.SOURCE_STATUS, {'twse_notetrans': {'ok': False}, 'tpex_warning': {'ok': True}}, clear=True):
            self.assertIn('上市未取得・上櫃 0 檔', u.render_context_banner(*args))


class IndustryChipTests(unittest.TestCase):
    INFO = {'1111': {'industry': '半導體', 'sector': '數位印刷', 'tags': 't50'},
            '2222': {'industry': '半導體', 'sector': '半導體', 'tags': ''}}

    def test_official_industry_is_shown_and_filterable(self):
        meta = u.get_stock_meta('1111', self.INFO)
        self.assertEqual(meta, {'sector': '半導體', 'tags': 'ind:半導體 t50'})

    def test_chips_only_list_what_is_on_the_page(self):
        day = date(2026, 12, 23)
        html = ''.join(u.render_stock_row(stock(c, day, day), self.INFO, day) for c in ('1111', '2222', '1111'))
        chips = re.findall(r'data-label="([^"]+)".*?chip-n">(\d+)', u.render_filter_chips(html))
        self.assertEqual(chips, [('全部', '2'), ('半導體', '2'), ('台股50', '1')])

    def test_missing_industry_is_backfilled_without_touching_manual_fields(self):
        info = {'1111': {'name': '甲', 'exchange': 'TWSE', 'tags': 'pcb', 'sector': '手動'}}
        api = [{'公司代號': '1111', '公司簡稱': '甲', '產業別': '24'}]
        with patch.object(u, 'safe_fetch_json', side_effect=[api, []]), \
                patch.object(type(u.STOCK_INFO_PATH), 'write_text'):
            self.assertEqual(u.autofill_stock_info(info, {'1111'}), 1)
        self.assertEqual(info['1111'], {'name': '甲', 'exchange': 'TWSE', 'tags': 'pcb',
                                        'sector': '手動', 'industry': '半導體'})


class ExternalTextTests(unittest.TestCase):
    def test_markup_cannot_enter_through_name_or_code(self):
        self.assertEqual(u.clean_name('<b>台積電</b>'), '台積電')
        self.assertNotRegex(u.clean_name('甲" onmouseover="x <img src=x'), r'[<>"]')
        self.assertEqual(u.clean_name(r'甲\074img'), '甲074img')
        self.assertTrue(u.is_regular_stock('2330'))
        for bad in ('23"0', '<b>1', '233', '23301', ''):
            self.assertFalse(u.is_regular_stock(bad), bad)


class MarkerTests(unittest.TestCase):
    def test_content_is_inserted_literally(self):
        content = r'甲\074b\1\g<0>'
        self.assertEqual(u.replace_between('<!--A-->old<!--B-->', '<!--A-->', '<!--B-->', content),
                         f'<!--A-->\n{content}\n<!--B-->')


class StylesheetTests(unittest.TestCase):
    """樣式是手寫的 Tailwind 子集：用了沒定義的 class 不會報錯，只會靜默失效
    （例如漲幅沒有綠色、統計列擠成一團）。這裡逐一比對。"""
    HOOKS = {'chev', 'chip-n', 'tab-count', 'tab-label'}  # 由父選擇器或 JS 使用

    @classmethod
    def setUpClass(cls):
        cls.page = (ROOT / 'index.html').read_text(encoding='utf-8')
        css = re.search(r'<style>(.*?)</style>', cls.page, re.S).group(1)
        css = re.sub(r'/\*.*?\*/', '', css, flags=re.S)
        cls.defined = {re.sub(r'\\(.)', r'\1', c)
                       for c in re.findall(r'\.((?:\\.|[\w-])+)', css)}

    def undefined(self, text):
        used = set()
        for value in re.findall(r'class="([^"]*)"', text):
            value = re.sub(r'\{[^{}]*\}', ' ', value)
            used |= {c for c in value.split() if re.fullmatch(r'[a-z][\w:./\[\]-]*', c)}
        return sorted(c for c in used - self.HOOKS
                      if c not in self.defined and re.sub(r'^hover:', '', c) not in self.defined)

    def test_every_class_in_page_is_defined(self):
        self.assertEqual(self.undefined(self.page), [])

    def test_every_class_in_generator_is_defined(self):
        src = (ROOT / 'scripts/update_dashboard.py').read_text(encoding='utf-8')
        self.assertEqual(self.undefined(src), [])
        colours = set(re.findall(r'"((?:text|bg|border)-[a-z]+-\d+(?:/\d+)?)[" ]', src))
        self.assertEqual(sorted(colours - self.defined), [])


if __name__ == '__main__':
    unittest.main()
