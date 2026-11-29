# Everly SINGLE-CAMPAIGN mode (NS_SINGLE_CAMPAIGN=1, owner 2026-11-30): winners stay in Testing, winner rules only for
# products with >= 1 eligible sale, test rules only for products without one, metrics from Testing only, the routing
# label is never written when the Testing listing filter would exclude it. LolaLooks (flag off) is checked unchanged.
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
    def test_testing_only_even_with_winner_lc_ids_set(self):
        self.assertTrue(self.C.SINGLE_CAMPAIGN)
        self.assertEqual(self.C.campaign_ids(), ['24512817508'])

    def test_lc_mode_defaults_to_in_testing(self):
        self.assertEqual(self.C.LC_MODE, 'in_testing')

    def test_single_with_lc_campaign_mode_refused(self):
        with self.assertRaises(ValueError):
            load({**EVERLY, 'NS_LC_MODE': 'campaign'})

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
            self.assertIn('campaign.id IN (24512817508)', q)
            self.assertNotIn('24553157915', q)
            self.assertNotIn('24553162277', q)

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


class LolaUnchanged(Base):
    ENV = {}            # no NS_ vars = LolaLooks defaults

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
        self.assertEqual(d.action, 'mark_last_chance_stay_in_testing')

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
        self.assertEqual(mm, {'tag_without_sale': ['1'], 'sale_without_tag': ['2']})


class LastChanceInTesting(Base):
    L = {'lc_campaign', 'lc:2026-12-10'}

    def test_lc_rescue(self):
        d = self.ev(self.P(self.L), sales=[D(2026, 11, 20), D(2026, 12, 12)])
        self.assertEqual((d.rule, d.action), ('lc_return', 'mark_winner_stay_in_testing'))

    def test_lc_draft_on_testing_spend(self):
        d = self.ev(self.P(self.L, price=60), sales=[D(2026, 11, 20)], spend=flat(26.01, D(2026, 12, 11), RUN))
        self.assertEqual(d.rule, 'lc_draft')

    def test_lc_cap_exact_kept(self):
        self.assertIsNone(self.ev(self.P(self.L, price=60), sales=[D(2026, 11, 20)], spend=flat(26, D(2026, 12, 11), RUN)))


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

    def test_demote_in_testing_never_excluding_label(self):
        shop = FakeShop()
        self.actions.apply(shop, self.dec('weak_seller'), self.P({'w_campaign', 'w_since:2026-12-01'}, pid='9'), RUN,
                           served={'w_campaign': True, 'lc_campaign': False})
        self.assertEqual(shop.labels(), [])
        added = [v.get('add') for _, v in shop.calls if 'add' in v][0]
        self.assertIn('lc_campaign', added)
        self.assertFalse(any('DRAFT' in q for q, _ in shop.calls))   # demote is not a kill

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
                                   'single_campaign': True, 'lc_mode': 'in_testing',
                                   'testing_serves': {'w_campaign': False}, 'label_mismatches': {'tag_without_sale': []},
                                   'warnings': ['31 active products carry w_campaign ...']})
        self.assertIn('One campaign', txt)
        self.assertIn('!! 31 active', txt)


if __name__ == '__main__':
    unittest.main()
