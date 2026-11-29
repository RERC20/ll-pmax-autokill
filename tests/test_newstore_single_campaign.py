# Everly SINGLE-TESTING mode (NS_SINGLE_CAMPAIGN=1, owner 2026-11-30 + 2026-12-01 01:23 Dubai): winners stay in Testing
# (Winners campaign ignored), the SAME winner rules apply only to products with >= 1 eligible sale, test rules only to
# products without one; Last Chance stays a separate campaign (NS_LC_MODE=campaign): weak_seller / zombie move the
# product there via the lc_campaign tag + label. Metrics: test + winner from Testing, Last Chance from the LC campaign.
# The w_campaign label is never written while the Testing filter excludes it. LolaLooks (flag off) checked unchanged.
# No network.   python -m pytest tests/test_newstore_single_campaign.py -q
import datetime
import importlib
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

EVERLY = {
    'NS_SHOPIFY_STORE': 'z6hjj1-ae.myshopify.com', 'NS_GOOGLE_CUSTOMER_ID': '1230989417',
    'NS_TESTING_CAMPAIGN_ID': '24512817508', 'NS_TESTING_AG_ID': '6775215610',
    # set on Railway today - single-campaign mode must ignore them
    'NS_WINNERS_CAMPAIGN_ID': '24553157915', 'NS_WINNERS_AG_ID': '6778132876',
    'NS_LC_CAMPAIGN_ID': '24553162277', 'NS_LC_AG_ID': '6778234044',
    'NS_STORE_TIMEZONE': 'America/New_York', 'NS_STORE_CURRENCY': 'USD',
    'NS_NEVER_SOLD_CAP': '6.5', 'NS_LC_CAP': '26', 'NS_CUTOVER': '2026-11-19T09:45:00+00:00',
    'NS_WINNERS_LAUNCH_DATE': '2026-12-01', 'NS_ORDERS_SINCE': '2026-11-18', 'NS_ACCOUNT_SPEND_FROM': '2026-11-19',
    'NS_LABEL': 'Everly', 'NS_SINGLE_CAMPAIGN': '1', 'NS_CREDIT_ORDER_TAGS': 'store_credit', 'NS_LC_MODE': '',
}
KEYS = set(EVERLY) | {'NS_LC_MODE'}
M = {}


def load(env):
    """Set exactly these NS_ vars (others in KEYS removed) and reload the engine modules."""
    for k in KEYS:
        os.environ.pop(k, None)
    for k, v in env.items():
        if v != '':
            os.environ[k] = v
    from newstore import config, rules, data, actions, notify, engine
    for name, mod in (('C', config), ('rules', rules), ('data', data), ('actions', actions), ('notify', notify),
                      ('engine', engine)):
        M[name] = importlib.reload(mod)
    return M


_saved = {}


def setUpModule():
    for k in KEYS:
        _saved[k] = os.environ.get(k)


def tearDownModule():
    for k, v in _saved.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v
    from newstore import config, rules, data, actions, notify, engine
    for mod in (config, rules, data, actions, notify, engine):
        importlib.reload(mod)


D = datetime.date
RUN = D(2026, 12, 20)


def ago(n):
    return RUN - datetime.timedelta(days=n)


def flat(total, start, end):
    n = (end - start).days + 1
    return {start + datetime.timedelta(days=i): total / n for i in range(n)}


class Base(unittest.TestCase):
    ENV = EVERLY

    def setUp(self):
        m = load(self.ENV)
        self.C, self.rules, self.data, self.actions = m['C'], m['rules'], m['data'], m['actions']
        self.notify, self.engine = m['notify'], m['engine']

    def P(self, tags=(), price=55.0, pid='1', status='ACTIVE'):
        return self.rules.Product(pid=pid, handle=f'h{pid}', title='t', price=price, tags=set(tags), status=status)

    def ev(self, p, sales=(), spend=None, clicks=None, run=RUN):
        out = self.rules.evaluate([p], {p.pid: list(sales)}, {p.pid: spend or {}}, {p.pid: clicks or {}}, run)
        return out[0] if out else None


# =============================================================== settings / single-campaign reads
class Settings(Base):
    def test_testing_and_lc_read_winners_ignored(self):
        self.assertTrue(self.C.SINGLE_CAMPAIGN)
        self.assertEqual(self.C.campaign_ids(), ['24512817508', '24553162277'])

    def test_class_campaigns(self):
        self.assertEqual(self.C.class_campaigns('testing'), ['24512817508'])
        self.assertEqual(self.C.class_campaigns('winner'), ['24512817508'])
        self.assertEqual(self.C.class_campaigns('last_chance'), ['24553162277'])

    def test_lc_mode_defaults_to_campaign(self):
        self.assertEqual(self.C.LC_MODE, 'campaign')
        self.assertEqual(self.rules.ACTION['weak_seller'], 'to_last_chance')
        self.assertEqual(self.rules.ACTION['zombie'], 'to_last_chance')

    def test_campaign_lc_mode_needs_lc_id(self):
        with self.assertRaises(ValueError):
            load({**EVERLY, 'NS_LC_CAMPAIGN_ID': ''})

    def test_unknown_lc_mode_refused(self):
        with self.assertRaises(ValueError):
            load({**EVERLY, 'NS_LC_MODE': 'banana'})

    def test_credit_tags(self):
        self.assertEqual(self.C.CREDIT_ORDER_TAGS, {'store_credit'})

    def test_spend_query_reads_testing_only(self):
        qs = []

        class FakeAds:
            def stream(self, q):
                qs.append(q)
                return []
        self.data.fetch_spend(FakeAds(), RUN, fx_raw={D(2026, 11, 19): 1.0})
        self.assertEqual(len(qs), 2)
        for q in qs:
            self.assertIn('campaign.id IN (24512817508, 24553162277)', q)
            self.assertNotIn('24553157915', q)                         # Winners never read

    def test_spend_rows_from_other_campaigns_never_requested_testing_spend_counted(self):
        class FakeAds:
            def stream(self, q):
                if 'shopping_performance_view' in q:
                    return [{'campaign': {'id': '24512817508'}, 'segments': {'date': '2026-12-19', 'productItemId': 'shopify_US_42_7'},
                             'metrics': {'costMicros': '3000000', 'clicks': '2'}}]
                return []
        sp, ck, info = self.data.fetch_spend(FakeAds(), RUN, fx_raw={D(2026, 11, 19): 1.0})
        self.assertAlmostEqual(sum(sp['42'].values()), 3.0)
        self.assertEqual(info['fx_latest'], 1.0)
        self.assertIn('24512817508', info['by_campaign'])
        self.assertEqual(info['usd_by_campaign'], {'24512817508': 3.0, '24553162277': 0})


class MetricsByClass(Base):
    """Test products + winners judged on Testing spend only; Last Chance products on LC-campaign spend only."""
    T, L, W = '24512817508', '24553162277', '24553157915'

    def by_campaign(self, rows):
        return self.data.align_by_campaign(rows, {}, {D(2026, 12, d): 1.0 for d in range(1, 22)})

    def test_compose(self):
        day = D(2026, 12, 19)
        rows = [('1', self.T, day, 5.0, 3), ('1', self.L, day, 7.0, 1),       # winner (sold) - Testing only
                ('2', self.T, day, 4.0, 2), ('2', self.L, day, 9.0, 4),       # Last Chance product - LC only
                ('3', self.T, day, 2.0, 1), ('3', self.W, day, 50.0, 9)]      # test product; a Winners row is ignored
        ps = [self.P({'w_campaign'}, pid='1'), self.P({'lc_campaign', 'lc:2026-12-10'}, pid='2'), self.P(pid='3')]
        sp, ck = self.data.compose_by_class(ps, {'1': [ago(3)], '2': [D(2026, 11, 20)]}, self.by_campaign(rows), RUN,
                                            self.rules.role)
        self.assertAlmostEqual(sum(sp['1'].values()), 5.0)
        self.assertAlmostEqual(sum(sp['2'].values()), 9.0)
        self.assertAlmostEqual(sum(sp['3'].values()), 2.0)
        self.assertAlmostEqual(sum(ck['2'].values()), 4.0)

    def test_lc_draft_counts_lc_campaign_spend_only(self):
        day = D(2026, 12, 15)
        p = self.P({'lc_campaign', 'lc:2026-12-10'}, price=60, pid='2')
        sales = {'2': [D(2026, 11, 20)]}
        rows = [('2', self.T, day, 30.0, 0), ('2', self.L, day, 20.0, 0)]     # 20 <= cap 26 -> kept
        sp, ck = self.data.compose_by_class([p], sales, self.by_campaign(rows), RUN, self.rules.role)
        self.assertEqual(self.rules.evaluate([p], sales, sp, ck, RUN), [])
        rows = [('2', self.L, day, 26.5, 0)]
        sp, ck = self.data.compose_by_class([p], sales, self.by_campaign(rows), RUN, self.rules.role)
        self.assertEqual(self.rules.evaluate([p], sales, sp, ck, RUN)[0].rule, 'lc_draft')

    def test_winner_weak_seller_on_testing_spend(self):
        p = self.P({'w_campaign'}, price=55, pid='1')
        sales = {'1': [ago(8)]}
        rows = [('1', self.L, ago(2), 40.0, 0)]                                # LC spend never counts for a winner
        sp, ck = self.data.compose_by_class([p], sales, self.by_campaign(rows), RUN, self.rules.role)
        self.assertEqual(self.rules.evaluate([p], sales, sp, ck, RUN), [])
        rows = [('1', self.T, ago(2), 27.5, 0)]
        sp, ck = self.data.compose_by_class([p], sales, self.by_campaign(rows), RUN, self.rules.role)
        self.assertEqual(self.rules.evaluate([p], sales, sp, ck, RUN)[0].rule, 'weak_seller')


class Warnings(Base):
    def w(self, served, lc_status, products=None, decisions=()):
        return self.engine.single_mode_warnings(products or [], served, lc_status, list(decisions))

    def test_winners_not_served(self):
        out = self.w({'w_campaign': False, 'lc_campaign': False}, 'ENABLED', [self.P({'w_campaign'})])
        self.assertTrue(any('NO impressions until Testing includes w_campaign' in x for x in out))

    def test_all_good(self):
        self.assertEqual(self.w({'w_campaign': True, 'lc_campaign': False}, 'ENABLED', [self.P({'w_campaign'})]), [])

    def test_lc_paused_with_demotion(self):
        d = self.rules.Decision('weak_seller', '1', 'h1', 'x', {})
        out = self.w({'w_campaign': True, 'lc_campaign': False}, 'PAUSED', [self.P({'w_campaign'})], [d])
        self.assertTrue(any('PAUSED' in x and 'enable the Last Chance campaign' in x for x in out))

    def test_lc_paused_no_lc_products_no_warning(self):
        self.assertEqual(self.w({'w_campaign': True, 'lc_campaign': False}, 'PAUSED', [self.P({'w_campaign'})]), [])

    def test_testing_serving_lc_is_flagged(self):
        out = self.w({'w_campaign': True, 'lc_campaign': True}, 'ENABLED')
        self.assertTrue(any('Testing AND Last Chance' in x for x in out))


class LolaUnchanged(Base):
    ENV = {}            # no NS_ vars = LolaLooks defaults

    def test_lc_tag_without_sale_still_last_chance(self):
        self.assertEqual(self.rules.role(self.P({'lc_campaign'}), []), 'last_chance')

    def test_no_hold_on_lola(self):
        d = self.rules.Decision('weak_seller', '1', 'h', 'x', {})
        self.assertEqual(self.rules.hold_demotions([d], None), ([d], []))

    def test_flag_off_campaign_mode(self):
        self.assertFalse(self.C.SINGLE_CAMPAIGN)
        self.assertEqual(self.C.LC_MODE, 'campaign')
        self.assertEqual(self.C.CREDIT_ORDER_TAGS, set())

    def test_role_still_by_tag(self):
        self.assertEqual(self.rules.role(self.P({'w_campaign'})), 'winner')
        self.assertEqual(self.rules.role(self.P({'w_campaign'}), []), 'winner')
        self.assertEqual(self.rules.role(self.P(), [D(2026, 11, 20)]), 'testing')

    def test_label_always_written(self):
        shop = FakeShop()
        d = self.rules.Decision('first_sale', '9', 'h9', 'x', {'last_sale': '2026-12-01'})
        self.actions.apply(shop, d, self.P(pid='9'), RUN, served={'w_campaign': False})
        self.assertEqual(shop.labels(), ['w_campaign'])

    def test_credit_tag_ignored_on_lola(self):
        o = order(tags=['store_credit'], subtotal=20, list_total=40)
        self.assertIsNone(self.data.credit_reason(o))

    def test_action_names_unchanged(self):
        self.assertEqual(self.rules.ACTION['weak_seller'], 'to_last_chance')
        self.assertEqual(self.rules.ACTION['first_sale'], 'tag_winner')


# =============================================================== class = sales (winner vs non-winner rules)
class WinnerByRealSale(Base):
    def test_tag_without_sale_is_a_test_product(self):
        p = self.P({'w_campaign', 'w_since:2026-11-20'})
        self.assertEqual(self.rules.role(p, []), 'testing')

    def test_tag_without_sale_gets_test_kill_not_winner_leash(self):
        # $7 spend > min(55/7, 6.5) = 6.5 -> test rule drafts it; a winner would be allowed price/2 = 27.50
        d = self.ev(self.P({'w_campaign', 'w_since:2026-11-20'}), spend=flat(7, ago(5), RUN))
        self.assertEqual(d.rule, 'never_sold')

    def test_tag_without_sale_25_clicks(self):
        d = self.ev(self.P({'w_campaign'}), clicks={ago(1): 25})
        self.assertEqual(d.rule, 'never_sold')

    def test_untagged_test_product_under_cap_kept(self):
        self.assertIsNone(self.ev(self.P(), spend=flat(6.4, ago(5), RUN), clicks={ago(1): 24}))

    def test_exact_cap_not_killed_float_safe(self):
        self.assertIsNone(self.ev(self.P(), spend=flat(6.5, ago(9), RUN)))

    def test_sale_without_tag_is_winner_and_gets_tagged(self):
        p = self.P()
        self.assertEqual(self.rules.role(p, [ago(2)]), 'winner')
        d = self.ev(p, sales=[ago(2)], spend=flat(40, ago(10), RUN))
        self.assertEqual(d.rule, 'first_sale')
        self.assertEqual(d.action, 'tag_winner_stay_in_testing')

    def test_winner_never_killed_by_test_thresholds(self):
        # sold yesterday; $20 spend and 100 clicks would kill a test product many times over
        p = self.P({'w_campaign', 'w_since:' + ago(1).isoformat()})
        self.assertIsNone(self.ev(p, sales=[ago(1)], spend=flat(20, ago(6), RUN), clicks={ago(1): 100}))

    def test_winner_rule_weak_seller_7d(self):
        p = self.P({'w_campaign'}, price=55)
        d = self.ev(p, sales=[ago(8)], spend=flat(27.5, ago(6), RUN))
        self.assertEqual(d.rule, 'weak_seller')
        self.assertEqual(d.action, 'to_last_chance')

    def test_winner_under_half_price_kept(self):
        p = self.P({'w_campaign'}, price=55)
        self.assertIsNone(self.ev(p, sales=[ago(8)], spend=flat(27.4, ago(6), RUN)))

    def test_winner_zombie_from_launch(self):
        # sold 2026-11-20, no spend; launch (filter change) 2026-12-01 -> zombie on 2026-12-31, not before
        p = self.P({'w_campaign'}, price=55)
        self.assertIsNone(self.ev(p, sales=[D(2026, 11, 20)], run=D(2026, 12, 30)))
        self.assertEqual(self.ev(p, sales=[D(2026, 11, 20)], run=D(2026, 12, 31)).rule, 'zombie')

    def test_sales_after_run_day_ignored(self):
        p = self.P({'w_campaign'})
        self.assertEqual(self.rules.role(p, []), 'testing')
        d = self.ev(p, sales=[RUN + datetime.timedelta(days=1)], spend=flat(7, ago(5), RUN))
        self.assertEqual(d.rule, 'never_sold')

    def test_inactive_never_judged(self):
        self.assertIsNone(self.ev(self.P({'w_campaign'}, status='DRAFT'), spend=flat(99, ago(5), RUN)))

    def test_mismatch_report(self):
        ps = [self.P({'w_campaign'}, pid='1'), self.P(pid='2'), self.P({'w_campaign'}, pid='3'),
              self.P({'lc_campaign'}, pid='4'), self.P(pid='5', status='DRAFT')]
        mm = self.rules.label_mismatches(ps, {'2': [ago(1)], '3': [ago(1)], '5': [ago(1)]}, RUN)
        self.assertEqual(mm, {'tag_without_sale': ['1'], 'sale_without_tag': ['2'], 'lc_tag_without_sale': ['4']})


class LastChanceCampaign(Base):
    L = {'lc_campaign', 'lc:2026-12-10'}

    def test_lc_rescue(self):
        d = self.ev(self.P(self.L), sales=[D(2026, 11, 20), D(2026, 12, 12)])
        self.assertEqual((d.rule, d.action), ('lc_return', 'back_to_winner_in_testing'))

    def test_lc_role_by_tag(self):
        self.assertEqual(self.rules.role(self.P(self.L), [D(2026, 11, 20)]), 'last_chance')

    def test_lc_tag_without_sale_is_test_product(self):
        p = self.P(self.L, price=60)
        self.assertEqual(self.rules.role(p, []), 'testing')
        self.assertEqual(self.rules.role(p, None), 'testing')
        # LC rule would allow $26; test rule drafts at min(60/7, 6.5) = 6.50
        self.assertEqual(self.ev(p, spend=flat(7, ago(5), RUN)).rule, 'never_sold')
        self.assertEqual(self.ev(p, clicks={ago(1): 25}).rule, 'never_sold')
        self.assertIsNone(self.ev(p, spend=flat(6, ago(5), RUN)))

    def test_lc_tag_without_sale_never_lc_rules(self):
        p = self.P(self.L, price=60)
        d = self.ev(p, spend=flat(30, D(2026, 12, 11), RUN))
        self.assertNotIn(d.rule, ('lc_draft', 'lc_return'))

    def test_lc_tag_sale_after_run_day_ignored(self):
        d = self.ev(self.P(self.L, price=60), sales=[RUN + datetime.timedelta(days=1)], spend=flat(7, ago(5), RUN))
        self.assertEqual(d.rule, 'never_sold')

    def test_lc_tag_without_sale_uses_testing_spend(self):
        T, L = '24512817508', '24553162277'
        p = self.P(self.L, pid='2')
        rows = [('2', T, ago(1), 2.0, 0), ('2', L, ago(1), 9.0, 0)]
        bc = self.data.align_by_campaign(rows, {}, {ago(1): 1.0})
        sp, _ = self.data.compose_by_class([p], {}, bc, RUN, self.rules.role)
        self.assertAlmostEqual(sum(sp['2'].values()), 2.0)

    def test_lc_tag_mismatch_reported(self):
        mm = self.rules.label_mismatches([self.P(self.L, pid='7'), self.P(self.L, pid='8')], {'8': [ago(3)]}, RUN)
        self.assertEqual(mm['lc_tag_without_sale'], ['7'])

    def test_lc_draft_on_testing_spend(self):
        d = self.ev(self.P(self.L, price=60), sales=[D(2026, 11, 20)], spend=flat(26.01, D(2026, 12, 11), RUN))
        self.assertEqual(d.rule, 'lc_draft')

    def test_lc_cap_exact_kept(self):
        self.assertIsNone(self.ev(self.P(self.L, price=60), sales=[D(2026, 11, 20)], spend=flat(26, D(2026, 12, 11), RUN)))


class HoldDemotions(Base):
    def decs(self):
        R = self.rules.Decision
        return [R('weak_seller', '1', 'h1', 'x', {}), R('zombie', '2', 'h2', 'x', {}), R('never_sold', '3', 'h3', 'x', {}),
                R('first_sale', '4', 'h4', 'x', {}), R('lc_draft', '5', 'h5', 'x', {}), R('lc_return', '6', 'h6', 'x', {})]

    def test_enabled_writes_all(self):
        ok, held = self.rules.hold_demotions(self.decs(), 'ENABLED')
        self.assertEqual((len(ok), held), (6, []))

    def test_paused_holds_demotions_only(self):
        for status in ('PAUSED', 'REMOVED', 'NOT_FOUND', 'UNKNOWN (RuntimeError)', None, ''):
            ok, held = self.rules.hold_demotions(self.decs(), status)
            self.assertEqual(sorted(d.rule for d in held), ['weak_seller', 'zombie'], status)
            self.assertEqual(sorted(d.rule for d in ok), ['first_sale', 'lc_draft', 'lc_return', 'never_sold'], status)

    def test_engine_status_read_failure_holds(self):
        # engine sets lc_status to 'UNKNOWN (...)' when the read raises -> not ENABLED -> held
        ok, held = self.rules.hold_demotions(self.decs()[:1], 'UNKNOWN (ConnectionError)')
        self.assertEqual((ok, len(held)), ([], 1))

    def test_warning_says_held(self):
        d = self.rules.Decision('weak_seller', '1', 'h1', 'x', {})
        out = self.engine.single_mode_warnings([self.P({'w_campaign'})], {'w_campaign': True, 'lc_campaign': False}, 'PAUSED', [d])
        self.assertTrue(any('1 demotions HELD' in x for x in out))

    def test_telegram_lists_held(self):
        txt = self.notify.summary({'run_date': '2026-12-02', 'live': True, 'spend': {}, 'roles': {}, 'rules': {},
                                   'single_campaign': True, 'lc_mode': 'campaign', 'lc_status': 'PAUSED',
                                   'testing_serves': {}, 'label_mismatches': {}, 'warnings': [],
                                   'held_demotions': [{'handle': 'dana-quilted', 'pid': '1', 'rule': 'weak_seller', 'reason': 'x'}]})
        self.assertIn('1 demotion(s) HELD (Last Chance campaign PAUSED): dana-quilted', txt)


class InTestingMode(Base):
    ENV = {**EVERLY, 'NS_LC_MODE': 'in_testing'}

    def test_lc_label_needs_testing_to_serve_it(self):
        self.assertEqual(self.C.campaign_ids(), ['24512817508'])
        self.assertEqual(self.C.class_campaigns('last_chance'), ['24512817508'])
        shop = FakeShop()
        d = self.rules.Decision('weak_seller', '9', 'h9', 'x', {})
        self.actions.apply(shop, d, self.P({'w_campaign'}, pid='9'), RUN, served={'lc_campaign': False})
        self.assertEqual(shop.labels(), [])
        self.assertEqual(self.rules.ACTION['weak_seller'], 'mark_last_chance_stay_in_testing')


class DraftMode(Base):
    ENV = {**EVERLY, 'NS_LC_MODE': 'draft'}

    def test_weak_seller_drafts(self):
        self.assertEqual(self.rules.ACTION['weak_seller'], 'draft_winner')
        shop = FakeShop()
        d = self.rules.Decision('weak_seller', '9', 'h9', 'x', {})
        self.assertEqual(self.actions.apply(shop, d, self.P({'w_campaign'}, pid='9'), RUN, served={}), 'ok')
        self.assertTrue(any('status:DRAFT' in q for q, _ in shop.calls))
        self.assertEqual(shop.labels(), [])
        self.assertIn(['w_campaign'], [v.get('rm') for _, v in shop.calls if 'rm' in v])


# =============================================================== label handling / no-move guarantee
class FakeShop:
    def __init__(self):
        self.calls = []

    def gql(self, q, v=None):
        self.calls.append((q, v or {}))
        return {'data': {}}

    def read(self, q, v=None):
        self.calls.append((q, v or {}))
        return {'product': {'publishedAt': '2026-11-20T00:00:00Z'}}

    def labels(self):
        return [m['value'] for q, v in self.calls if 'metafieldsSet' in q for m in v['mf']]


TREE_NOW = [  # Everly Testing AG 6775215610 on 2026-11-30 (read-only query)
    {'id': '15629990928', 'parent': None, 'type': 'SUBDIVISION', 'index': None, 'value': None},
    {'id': '15629990931', 'parent': '15629990928', 'type': 'UNIT_EXCLUDED', 'index': 'INDEX1', 'value': 'w_campaign'},
    {'id': '15629990934', 'parent': '15629990928', 'type': 'UNIT_EXCLUDED', 'index': 'INDEX1', 'value': 'lc_campaign'},
    {'id': '15629990937', 'parent': '15629990928', 'type': 'UNIT_INCLUDED', 'index': 'INDEX1', 'value': None},
]
TREE_FIXED = [  # after testing_include_winners.py
    {'id': '15629990928', 'parent': None, 'type': 'SUBDIVISION', 'index': None, 'value': None},
    {'id': '1', 'parent': '15629990928', 'type': 'UNIT_INCLUDED', 'index': 'INDEX1', 'value': 'w_campaign'},
    {'id': '2', 'parent': '15629990928', 'type': 'UNIT_INCLUDED', 'index': 'INDEX1', 'value': 'lc_campaign'},
    {'id': '15629990937', 'parent': '15629990928', 'type': 'UNIT_INCLUDED', 'index': 'INDEX1', 'value': None},
]


class LabelServed(Base):
    def test_current_tree_excludes_winners(self):
        self.assertIs(self.data.label_served(TREE_NOW, 'w_campaign'), False)
        self.assertIs(self.data.label_served(TREE_NOW, 'lc_campaign'), False)
        self.assertIs(self.data.label_served(TREE_NOW, 'cat_dresses'), True)

    def test_fixed_tree_serves(self):
        self.assertIs(self.data.label_served(TREE_FIXED, 'w_campaign'), True)
        self.assertIs(self.data.label_served(TREE_FIXED, 'LC_CAMPAIGN '), True)

    def test_root_only(self):
        self.assertIs(self.data.label_served([{'id': '1', 'parent': None, 'type': 'UNIT_INCLUDED'}], 'w_campaign'), True)
        self.assertIs(self.data.label_served([{'id': '1', 'parent': None, 'type': 'UNIT_EXCLUDED'}], 'w_campaign'), False)

    def test_unknown_shapes_are_none(self):
        self.assertIsNone(self.data.label_served([], 'w_campaign'))
        deep = TREE_FIXED[:1] + [{'id': '5', 'parent': '15629990928', 'type': 'SUBDIVISION', 'index': 'INDEX1', 'value': 'w_campaign'}]
        self.assertIsNone(self.data.label_served(deep, 'w_campaign'))
        other_dim = TREE_FIXED[:1] + [{'id': '5', 'parent': '15629990928', 'type': 'UNIT_INCLUDED', 'index': 'INDEX2', 'value': None}]
        self.assertIsNone(self.data.label_served(other_dim, 'w_campaign'))

    def test_tree_parse(self):
        class FakeAds:
            def stream(self, q):
                assert 'asset_group.id = 6775215610' in q
                return [{'assetGroupListingGroupFilter': {'id': '15629990928', 'type': 'SUBDIVISION'}},
                        {'assetGroupListingGroupFilter': {'id': '15629990931', 'type': 'UNIT_EXCLUDED',
                         'parentListingGroupFilter': 'customers/1/assetGroupListingGroupFilters/6775215610~15629990928',
                         'caseValue': {'productCustomAttribute': {'index': 'INDEX1', 'value': 'w_campaign'}}}},
                        {'assetGroupListingGroupFilter': {'id': '15629990937', 'type': 'UNIT_INCLUDED',
                         'parentListingGroupFilter': 'customers/1/assetGroupListingGroupFilters/6775215610~15629990928',
                         'caseValue': {'productCustomAttribute': {'index': 'INDEX1'}}}}]
        nodes = self.data.fetch_testing_tree(FakeAds())
        self.assertIs(self.data.label_served(nodes, 'w_campaign'), False)
        self.assertIs(self.data.label_served(nodes, 'x'), True)

    def test_engine_tree_read_failure_means_not_served(self):
        class Boom:
            def stream(self, q):
                raise RuntimeError('x')
        served, note = self.engine.testing_serves(Boom())
        self.assertEqual(served, {'w_campaign': None, 'lc_campaign': None})
        self.assertIn('failed', note)


class NoMove(Base):
    def dec(self, rule, **det):
        return self.rules.Decision(rule, '9', 'h9', 'x', det)

    def test_first_sale_tree_excludes_tags_only(self):
        shop = FakeShop()
        r = self.actions.apply(shop, self.dec('first_sale', last_sale='2026-12-01'), self.P(pid='9'), RUN,
                               served={'w_campaign': False, 'lc_campaign': False})
        self.assertEqual(r, 'ok')
        self.assertEqual(shop.labels(), [])                          # no label that Testing excludes
        self.assertIn(['w_campaign', 'w_since:2026-12-01'], [v.get('add') for _, v in shop.calls])

    def test_first_sale_unknown_tree_tags_only(self):
        shop = FakeShop()
        self.actions.apply(shop, self.dec('first_sale', last_sale='2026-12-01'), self.P(pid='9'), RUN, served=None)
        self.assertEqual(shop.labels(), [])

    def test_first_sale_tree_serves_label_written(self):
        shop = FakeShop()
        self.actions.apply(shop, self.dec('first_sale', last_sale='2026-12-01'), self.P(pid='9'), RUN,
                           served={'w_campaign': True, 'lc_campaign': True})
        self.assertEqual(shop.labels(), ['w_campaign'])

    def test_demote_moves_to_lc_campaign(self):
        # campaign LC mode: lc_campaign label IS written (that is the move to Last Chance) although Testing excludes it
        shop = FakeShop()
        self.actions.apply(shop, self.dec('weak_seller'), self.P({'w_campaign', 'w_since:2026-12-01'}, pid='9'), RUN,
                           served={'w_campaign': True, 'lc_campaign': False})
        self.assertEqual(shop.labels(), ['lc_campaign'])
        tagcall = [v for _, v in shop.calls if 'add' in v][0]
        self.assertIn('lc_campaign', tagcall['add'])
        self.assertIn('w_campaign', tagcall['rm'])
        self.assertFalse(any('DRAFT' in q for q, _ in shop.calls))   # demote is not a kill
        self.assertIn('Last Chance campaign 24553162277', self.actions.label_note('lc_campaign', {}))

    def test_zombie_moves_to_lc_campaign(self):
        shop = FakeShop()
        self.actions.apply(shop, self.dec('zombie'), self.P({'w_campaign'}, pid='9'), RUN, served={})
        self.assertEqual(shop.labels(), ['lc_campaign'])

    def test_lc_return_tree_excludes_tags_only(self):
        shop = FakeShop()
        p = self.P({'lc_campaign', 'lc:2026-12-10'}, pid='9')
        self.actions.apply(shop, self.dec('lc_return', rescue_sale='2026-12-12'), p, RUN, served={'w_campaign': False})
        self.assertEqual(shop.labels(), [])

    def test_lc_return_label_only_if_served(self):
        shop = FakeShop()
        p = self.P({'lc_campaign', 'lc:2026-12-10'}, pid='9')
        self.actions.apply(shop, self.dec('lc_return', rescue_sale='2026-12-12'), p, RUN, served={'w_campaign': True})
        self.assertEqual(shop.labels(), ['w_campaign'])

    def test_actions_module_has_no_google_ads_code(self):
        src = open(self.actions.__file__).read().lower()
        for bad in ('googleads', 'listing_group', 'assetgroup', 'campaign_criterion', 'mutate'):
            self.assertNotIn(bad, src)

    def test_dry_run_writes_nothing(self):
        self.assertFalse(self.C.LIVE)


# =============================================================== true-sales source (Whop checkout -> Shopify orders)
def order(oid='o1', processed='2026-11-28T15:00:00Z', lines=(('42', 58.95),), subtotal=None, list_total=None,
          tags=('whop-checkout',), test=False, cancelled=None, codes=(), titles=()):
    li = [{'pid': p, 'amount': a} for p, a in lines]
    sub = sum(a for _, a in lines) if subtotal is None else subtotal
    lst = sum(a for _, a in lines) if list_total is None else list_total
    return {'id': oid, 'name': '#' + oid, 'processedAt': processed, 'createdAt': processed, 'cancelledAt': cancelled,
            'test': test, 'tags': list(tags), 'subtotal': sub, 'discount_codes': list(codes), 'discount_titles': list(titles),
            'list_total': lst, 'lineItems': li}


class SalesSource(Base):
    def s(self, *orders):
        return self.data.sales_by_product(list(orders))

    def test_whop_order_counts_on_new_york_day(self):
        # 03:30 UTC on the 28th = 22:30 on the 27th in New York
        self.assertEqual(self.s(order(processed='2026-11-28T03:30:00Z')), {'42': [D(2026, 11, 27)]})

    def test_ny_midnight_boundary(self):
        self.assertEqual(self.s(order(processed='2026-11-28T05:00:00Z')), {'42': [D(2026, 11, 28)]})

    def test_before_cutover_not_a_sale(self):
        self.assertEqual(self.s(order(processed='2026-11-19T09:44:59Z')), {})
        self.assertEqual(self.s(order(processed='2026-11-19T09:45:00Z')), {'42': [D(2026, 11, 19)]})

    def test_store_credit_tag_mainly_credit_excluded(self):        # Whop checkout tag, 100% / 60% credit
        self.assertEqual(self.s(order(tags=['store_credit', 'whop-checkout'], subtotal=0.0, list_total=47.95)), {})
        self.assertEqual(self.s(order(tags=['store_credit'], subtotal=20, list_total=50)), {})

    def test_store_credit_tag_small_credit_counts(self):
        self.assertEqual(self.s(order(tags=['store_credit'], subtotal=40, list_total=50)), {'42': [D(2026, 11, 28)]})

    def test_credit_code_excluded(self):
        self.assertEqual(self.s(order(codes=['CREDIT-ABC'], subtotal=10, list_total=50)), {})

    def test_test_and_cancelled_excluded(self):
        self.assertEqual(self.s(order(test=True)), {})
        self.assertEqual(self.s(order(tags=['test-order'])), {})
        self.assertEqual(self.s(order(cancelled='2026-11-28T16:00:00Z')), {})

    def test_zero_value_support_exchange_not_a_sale(self):           # #EL1196 / #EL1205 shape
        self.assertEqual(self.s(order(tags=['support-exchange', 'support-desk-order'], lines=(('42', 0.0),), list_total=0)), {})

    def test_old_order_copy_excluded(self):
        self.assertEqual(self.s(order(tags=['old-order-#1001'])), {})

    def test_two_lines_same_product_one_order_one_sale(self):        # #EL1220 shape
        self.assertEqual(self.s(order(lines=(('42', 43.95), ('42', 43.95)), subtotal=79.11)), {'42': [D(2026, 11, 28)]})

    def test_two_orders_two_sales(self):
        self.assertEqual(len(self.s(order('a'), order('b'))['42']), 2)

    def test_line_without_product_ignored(self):                     # e.g. a protection / custom line
        self.assertEqual(self.s(order(lines=(('42', 58.95), (None, 3.0)))), {'42': [D(2026, 11, 28)]})

    def test_refund_does_not_uncount(self):
        o = order(); o['refunded'] = 58.95
        self.assertEqual(self.s(o), {'42': [D(2026, 11, 28)]})

    def test_revenue_after_order_discount(self):
        rev = self.data.revenue_by_product([order(lines=(('42', 102.95), ('43', 58.95)), subtotal=145.71)])
        self.assertAlmostEqual(rev['42'] + rev['43'], 145.71, places=2)
        self.assertAlmostEqual(rev['42'], 102.95 * 145.71 / 161.90, places=2)

    def test_revenue_skips_excluded(self):
        self.assertEqual(self.data.revenue_by_product([order(test=True), order(tags=['store_credit'], subtotal=0)]), {})


# =============================================================== engine table / report
class EngineReport(Base):
    def test_product_table_classes_and_roas(self):
        ps = [self.P({'w_campaign'}, pid='1'), self.P(pid='2'), self.P(pid='3'), self.P({'w_campaign'}, pid='4')]
        sales = {'1': [ago(2)]}
        spend = {'1': {ago(1): 2.0}, '2': {ago(1): 7.0}, '4': {ago(1): 1.0}}
        decs = self.rules.evaluate(ps, sales, spend, {}, RUN)
        rows = {r['pid']: r for r in self.engine.product_table(ps, sales, {'1': 58.95}, spend, decs, RUN)}
        self.assertEqual(set(rows), {'1', '2', '4'})                 # 3: no spend/sale/tag -> not listed
        self.assertEqual((rows['1']['class'], rows['1']['decision'], rows['1']['roas']), ('winner', 'keep', 29.48))
        self.assertEqual((rows['2']['class'], rows['2']['decision']), ('testing', 'never_sold'))
        self.assertEqual((rows['4']['class'], rows['4']['decision']), ('testing', 'keep'))

    def test_telegram_shows_single_mode_and_warning(self):
        txt = self.notify.summary({'run_date': '2026-11-30', 'live': False, 'spend': {}, 'roles': {}, 'rules': {},
                                   'single_campaign': True, 'lc_mode': 'campaign', 'lc_status': 'PAUSED',
                                   'testing_serves': {'w_campaign': False}, 'label_mismatches': {'tag_without_sale': []},
                                   'warnings': ['31 active products carry w_campaign ...']})
        self.assertIn('Winners in Testing, LC mode campaign (LC campaign PAUSED)', txt)
        self.assertIn('!! 31 active', txt)


if __name__ == '__main__':
    unittest.main()
