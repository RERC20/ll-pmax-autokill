# Tests for the surf scaler rules v4 (surf/rules4.py, surf/data4.py, surf/run.py SURF_RULESET=v4, surf/backtest4.py).
#   python -m unittest tests.test_surf_v4 -v        (no network)
import datetime as dt
import json
import os
import random
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from surf import backtest4, data4, rules4, run                                          # noqa: E402
from surf.rules import NY, UK, UTC, parse_schedule, ruleset                             # noqa: E402
from surf.rules4 import (Cfg4, Snap4, ad_day_start, ad_hours, check_cutoffs, classify, cmp_round, count_from,  # noqa: E402
                         cutoff, decide_check, decide_eod, exclusion, figures, is_store_credit, new_day_state,
                         ny_floor_value, order_sales, plan, refunds_between, uk_midnight)

DAYS = ["MONDAY", "TUESDAY", "WEDNESDAY", "THURSDAY", "FRIDAY", "SATURDAY", "SUNDAY"]
ROWS = [{"campaignCriterion": {"adSchedule": {"dayOfWeek": d, "startHour": s, "endHour": e}}}
        for d in DAYS for s, e in ((2, 8), (9, 11), (13, 19))]          # = the live Testing schedule (NY time)
SCHED = parse_schedule(ROWS)
C = Cfg4(safe_morning=0)     # the v4 rules before 30 Nov 2026 (still selectable: SURF4_SAFE_MORNING=0)
N = Cfg4()                   # the defaults = v4 with the safe-morning rules


def uk(d, h, m=0, month=11, year=2026):
    return dt.datetime(year, month, d, h, m, tzinfo=UK).astimezone(UTC)


def money(x):
    return {"shopMoney": {"amount": f"{x:.2f}"}}


def node(name="#LLX1", created=None, total=40.0, lines=((40.0, 0.0),), test=False, cancelled=None, tags=(),
         codes=(), subtotal=None, refunds=()):
    """Shopify order node with the fields tst.py reads. lines: (list value, line discount)."""
    sub = sum(l - d for l, d in lines) if subtotal is None else subtotal
    return {"id": "gid://shopify/Order/1", "name": name, "createdAt": (created or uk(27, 9)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "processedAt": None, "test": test, "cancelledAt": cancelled, "tags": list(tags), "discountCodes": list(codes),
            "totalPriceSet": money(total), "subtotalPriceSet": money(sub),
            "lineItems": {"pageInfo": {"hasNextPage": False, "endCursor": None},
                          "nodes": [{"product": {"id": f"p{i}"}, "originalTotalSet": money(l),
                                     "discountAllocations": [{"allocatedAmountSet": money(d)}] if d else []}
                                    for i, (l, d) in enumerate(lines)]},
            "refunds": [{"createdAt": t.strftime("%Y-%m-%dT%H:%M:%SZ"), "totalRefundedSet": money(a)} for t, a in refunds]}


# ---- tst.py, verbatim (the owner's reference rules) - used to prove rules4 matches it
def _tst_lines(o): return [((li['product'] or {}).get('id'),float(li['originalTotalSet']['shopMoney']['amount'])-sum(float(a['allocatedAmountSet']['shopMoney']['amount']) for a in li['discountAllocations']),float(li['originalTotalSet']['shopMoney']['amount'])) for li in o['lineItems']['nodes']]  # noqa: E501,E704
def _tst_bad(o): return o['test'] or o['cancelledAt'] or any(t.lower() in('test-order','test_order','test') for t in o['tags']) or any(t.startswith('old-order') for t in o['tags']) or o['name'] in('#LLX4460','#LLX4461')  # noqa: E501,E704


def _tst_credit(o):
    L = _tst_lines(o); lst = sum(x[2] for x in L); sub = float(o['subtotalPriceSet']['shopMoney']['amount'])
    if lst <= 0: return False                                                     # noqa: E701
    sh = sub / lst; cr = any(c.upper().startswith('CREDIT-') for c in o['discountCodes'])
    return (cr and 1 - sh >= 0.5) or sh < 0.2


def _tst_sales(o):
    L = _tst_lines(o); tot = float(o['totalPriceSet']['shopMoney']['amount']); w = sum(max(x[1], 0) for x in L) or 1
    return sum(tot * max(v, 0) / w for _, v, _ in L)


def snap(blended=2.0, spend=100.0, orders=2, budget=300.0, c=None, **kw):
    return Snap4(cutoff=c or uk(27, 10), budget=budget, spend_gbp=spend, sales_gbp=(blended or 0) * spend,
                 new_orders=orders, blended=blended, **kw)


# ============================================================================================ config / switch
class Config(unittest.TestCase):
    def test_defaults_are_the_owner_rules(self):
        self.assertEqual((C.base, C.raise_roas, C.undo_roas, C.keep_roas, C.raise_mult, C.cut_mult, C.min_new_orders,
                          C.gate_spend_gbp, C.wait_checks), (300.0, 2.0, 1.85, 2.0, 1.5, 0.5, 2, 25.0, 1))

    def test_every_threshold_env_configurable(self):
        env = {"SURF4_BASE": "350", "SURF4_RAISE_ROAS": "2.2", "SURF4_UNDO_ROAS": "1.7", "SURF4_KEEP_ROAS": "2.1",
               "SURF4_RAISE_MULT": "2", "SURF4_CUT_MULT": "0.6", "SURF4_MIN_NEW_ORDERS": "3",
               "SURF4_GATE_SPEND_GBP": "40", "SURF4_WAIT_CHECKS": "2", "SURF4_SETTLE_MIN": "40", "SURF4_NY_FLOOR": "0",
               "SURF4_BUFFER": "0.2", "SURF4_MAX_BUDGET": "2400", "SURF4_MAX_CARRY_MULT": "2", "SURF4_FX_MIN": "0.6",
               "SURF4_FX_MAX": "0.9"}
        c = Cfg4.from_env(env)
        self.assertEqual((c.base, c.raise_roas, c.undo_roas, c.keep_roas, c.raise_mult, c.cut_mult, c.min_new_orders,
                          c.gate_spend_gbp, c.wait_checks, c.settle_min, c.ny_floor, c.buffer),
                         (350.0, 2.2, 1.7, 2.1, 2.0, 0.6, 3, 40.0, 2, 40, 0, 0.2))
        self.assertEqual((c.max_budget, c.max_carry_mult, c.fx_min, c.fx_max), (2400.0, 2.0, 0.6, 0.9))
        self.assertEqual((C.max_budget, C.max_carry_mult, C.fx_min, C.fx_max), (0.0, 0.0, 0.5, 1.0))   # off by default
        self.assertEqual(Cfg4.from_env({"SURF4_BASE": ""}), Cfg4())
        self.assertEqual(Cfg4.from_env({"SURF4_SAFE_MORNING": "0"}), C)

    def test_invalid_values_refused(self):
        for k, v in (("SURF4_RAISE_MULT", "1"), ("SURF4_CUT_MULT", "1"), ("SURF4_CUT_MULT", "0"),
                     ("SURF4_UNDO_ROAS", "2.5"), ("SURF4_SETTLE_MIN", "60"), ("SURF4_BASE", "0"),
                     ("SURF4_WAIT_CHECKS", "-1"), ("SURF4_BASE", "299.99"), ("SURF4_RAISE_MULT", "2.01"),
                     ("SURF4_MAX_BUDGET", "200"), ("SURF4_MAX_BUDGET", "-1"), ("SURF4_MAX_CARRY_MULT", "0.5"),
                     ("SURF4_FX_MIN", "1.2")):
            with self.assertRaises(ValueError, msg=k):
                Cfg4.from_env({k: v})

    def test_ruleset_switch(self):
        self.assertEqual(ruleset({"SURF_RULESET": "v4"}), "v4"); self.assertEqual(ruleset({"SURF_RULESET": " V4 "}), "v4")
        self.assertEqual(ruleset({"SURF_RULESET": "v3"}), "v3"); self.assertEqual(ruleset({}), "v2")
        self.assertEqual(ruleset({"SURF_RULESET": "v5"}), "v2")

    def test_cmp_round(self):
        self.assertEqual(cmp_round(1.9999999999), 2.0); self.assertEqual(cmp_round(1.849999), 1.849999)
        self.assertIsNone(cmp_round(None))


# ============================================================================================ TRUE sales
class TrueSales(unittest.TestCase):
    def test_kept_order_counts_total_incl_shipping(self):
        o = node(total=44.95, lines=((39.95, 0),))
        self.assertIsNone(exclusion(o)); self.assertFalse(is_store_credit(o))
        self.assertAlmostEqual(order_sales(o), 44.95)

    def test_exclusions(self):
        self.assertEqual(exclusion(node(test=True)), "test")
        self.assertEqual(exclusion(node(cancelled="2026-11-27T10:00:00Z")), "cancelled")
        for t in ("test", "Test", "TEST-ORDER", "test_order"):
            self.assertEqual(exclusion(node(tags=[t])), "test_tag", t)
        for t in ("testing", "tester", "my-test"):
            self.assertIsNone(exclusion(node(tags=[t])), t)
        for t in ("old-order", "old-order-123", "old-orders"):
            self.assertEqual(exclusion(node(tags=[t])), "old_order", t)
        self.assertIsNone(exclusion(node(tags=["Old-Order"])))            # tst.py: case-sensitive startswith
        for n in ("#LLX4460", "#LLX4461"):
            self.assertEqual(exclusion(node(name=n)), "excluded_name")
        self.assertIsNone(exclusion(node(name="#LLX4462")))

    def test_store_credit(self):
        self.assertTrue(is_store_credit(node(codes=["CREDIT-AB12"], lines=((40, 20),))))        # code covers 50%
        self.assertTrue(is_store_credit(node(codes=["credit-ab12"], lines=((40, 30),))))        # case-insensitive
        self.assertFalse(is_store_credit(node(codes=["CREDIT-AB12"], lines=((40, 16),))))       # covers 40%
        self.assertFalse(is_store_credit(node(codes=["WELCOME10"], lines=((40, 30),))))         # 25% paid, no code
        self.assertTrue(is_store_credit(node(codes=["WELCOME10"], lines=((40, 33),))))          # paid < 20%
        self.assertFalse(is_store_credit(node(lines=((40, 0),), subtotal=8.0)))                 # exactly 20%: kept
        self.assertFalse(is_store_credit(node(lines=((0, 0),), subtotal=0.0)))                  # list 0: not credit

    def test_zero_value_lines_give_zero_sales_but_count(self):
        o = node(total=4.95, lines=((10, 10),), subtotal=5.0)       # fully discounted line, shipping paid, sub 50%
        kept, _ = classify([o])
        self.assertEqual(len(kept), 1); self.assertEqual(kept[0][1], 0.0)

    def test_classify_counts_reasons_and_sorts(self):
        nodes = [node("#2", uk(27, 10)), node("#1", uk(27, 9)), node(test=True), node(cancelled="x"),
                 node(codes=["CREDIT-X"], lines=((40, 40),)), node(tags=["old-order"])]
        kept, excl = classify(nodes)
        self.assertEqual([k[2] for k in kept], ["#1", "#2"])
        self.assertEqual(excl, {"test": 1, "cancelled": 1, "store_credit": 1, "old_order": 1})

    def test_matches_tst_py_on_random_orders(self):
        rnd = random.Random(7)
        tags = ["", "test", "Test", "old-order-9", "Old-Order", "vip", "TEST_ORDER", "testing"]
        codes = ["", "CREDIT-1", "credit-2", "SAVE10"]
        for i in range(3000):
            lines = [(round(rnd.uniform(0, 60), 2), 0.0) for _ in range(rnd.randint(1, 4))]
            lines = [(l, round(rnd.choice([0, 0, l * rnd.random(), l]), 2)) for l, _ in lines]
            o = node(name=rnd.choice(["#LLX4460", "#LLX4461", f"#LLX{i}"]), total=round(rnd.uniform(0, 120), 2),
                     lines=lines, test=rnd.random() < 0.05, cancelled="x" if rnd.random() < 0.05 else None,
                     tags=[t for t in rnd.sample(tags, 2) if t], codes=[c for c in rnd.sample(codes, 1) if c],
                     subtotal=round(rnd.uniform(0, 100), 2) if rnd.random() < 0.3 else None)
            keep_ref = not _tst_bad(o) and not _tst_credit(o)
            kept, _ = classify([o])
            self.assertEqual(bool(kept), bool(keep_ref), o)
            if kept:
                self.assertAlmostEqual(kept[0][1], _tst_sales(o), places=9)

    def test_refunds_not_subtracted_but_reported(self):
        o = node(total=50.0, lines=((50, 0),), refunds=[(uk(27, 11), 20.0), (uk(26, 15), 5.0)])
        kept, _ = classify([o])
        self.assertEqual(kept[0][1], 50.0)                                   # refund NOT subtracted
        self.assertEqual(refunds_between([o, node(test=True, refunds=[(uk(27, 9), 99.0)])], uk(27, 0), uk(27, 12)),
                         (20.0, 1))                                          # in window, test orders ignored
        self.assertEqual(refunds_between([o], uk(27, 0), uk(27, 11)), (0.0, 0))   # half-open window


# ============================================================================================ schedule / time
class Schedule(unittest.TestCase):
    def test_ad_hours_read_from_the_ny_schedule(self):
        hrs = [t.astimezone(UK).hour for t in ad_hours(dt.date(2026, 11, 27), SCHED)]
        self.assertEqual(hrs, [7, 8, 9, 10, 11, 12, 14, 15, 18, 19, 20, 21, 22, 23])
        self.assertEqual(ad_day_start(dt.date(2026, 11, 27), SCHED), uk(27, 7))

    def test_check_cutoffs(self):
        cs = [t.astimezone(UK).hour for t in check_cutoffs(dt.date(2026, 11, 27), SCHED)]
        self.assertEqual(cs, [8, 9, 10, 11, 12, 13, 15, 16, 19, 20, 21, 22, 23])

    def test_cutoff_uses_settle_minutes(self):
        self.assertEqual(cutoff(uk(27, 10, 50), C), uk(27, 10))
        self.assertEqual(cutoff(uk(27, 10, 35), C), uk(27, 10))
        self.assertEqual(cutoff(uk(27, 10, 34), C), uk(27, 9))
        self.assertEqual(cutoff(uk(27, 11, 20), C), uk(27, 10))
        self.assertEqual(cutoff(uk(27, 11, 5), C), uk(27, 10))

    def test_plan_each_cron_minute(self):
        P = lambda d, h, m: plan(uk(d, h, m), C, SCHED)[::2]               # noqa: E731
        self.assertEqual(P(27, 8, 50), ("check", uk(27, 8)))
        self.assertEqual(P(27, 8, 20), ("idle", uk(27, 7)))               # 06-07 is not an ad hour
        self.assertEqual(P(27, 9, 5), ("check", uk(27, 8)))               # catch-up of the 08:50 run (same cutoff)
        self.assertEqual(P(27, 9, 20), ("check", uk(27, 8)))
        self.assertEqual(P(27, 13, 50), ("check", uk(27, 13)))
        self.assertEqual(P(27, 14, 50), ("idle", uk(27, 14)))             # 13-14 off
        self.assertEqual(P(27, 15, 50), ("check", uk(27, 15)))
        self.assertEqual(P(27, 17, 50), ("idle", uk(27, 17)))
        self.assertEqual(P(27, 18, 50), ("idle", uk(27, 18)))
        self.assertEqual(P(27, 23, 50), ("check", uk(27, 23)))
        self.assertEqual(P(28, 0, 5), ("check", uk(27, 23)))              # catch-up of 23:50, still the 27th
        self.assertEqual(plan(uk(28, 0, 50), C, SCHED), ("eod", dt.date(2026, 11, 27), uk(28, 0)))
        self.assertEqual(plan(uk(28, 6, 50), C, SCHED)[:2], ("eod", dt.date(2026, 11, 27)))
        self.assertEqual(plan(uk(28, 7, 5), C, SCHED)[:2], ("eod_late", dt.date(2026, 11, 27)))   # ads started
        self.assertEqual(P(28, 7, 50), ("idle", uk(28, 7)))

    def test_eod_lands_in_the_right_google_day(self):
        # 00:50 UK = 19:50 NY of the OLD account day, after its last Testing hour (NY 19:00)
        t = uk(28, 0, 50).astimezone(NY)
        self.assertEqual((t.date(), t.hour), (dt.date(2026, 11, 27), 19))
        self.assertIsNone(ny_floor_value(C, 500.0, 14, 0))                 # no run hours left -> no floor
        # the latest EOD run (06:50 UK) is NY 01:50 of the new account day, before its first ad hour (NY 02:00)
        t = uk(28, 6, 50).astimezone(NY)
        self.assertEqual((t.date(), t.hour, t.minute), (dt.date(2026, 11, 28), 1, 50))
        self.assertEqual(ad_day_start(dt.date(2026, 11, 28), SCHED).astimezone(NY).hour, 2)

    def test_dst_mismatch_week_follows_the_live_schedule(self):
        # 17 Mar 2027: New York already on EDT (from 14 Mar), London still GMT (to 28 Mar) -> NY 02:00 = UK 06:00
        d = dt.date(2027, 3, 17)
        self.assertEqual(ad_day_start(d, SCHED).astimezone(UK).hour, 6)
        self.assertEqual(plan(dt.datetime(2027, 3, 17, 5, 50, tzinfo=UK), C, SCHED)[0], "eod")
        self.assertEqual(plan(dt.datetime(2027, 3, 17, 6, 5, tzinfo=UK), C, SCHED)[0], "eod_late")
        # summer: both on daylight time, UK 07:00 again
        self.assertEqual(ad_day_start(dt.date(2027, 7, 14), SCHED).astimezone(UK).hour, 7)

    def test_no_schedule_means_all_day(self):
        self.assertEqual(len(check_cutoffs(dt.date(2026, 11, 27), None)), 23)
        self.assertEqual(plan(uk(28, 0, 50), C, None)[0], "eod")


# ============================================================================================ figures
class Figures(unittest.TestCase):
    def test_window_half_open_currency_and_new_orders(self):
        kept = [(uk(26, 23, 59), 100.0, "a"), (uk(27, 6, 30), 20.0, "b"), (uk(27, 8, 10), 30.0, "c"),
                (uk(27, 9, 59), 30.0, "d"), (uk(27, 10, 0), 500.0, "e")]
        hours = {uk(26, 23): 50.0, uk(27, 6): 5.0, uk(27, 8): 20.0, uk(27, 9): 25.0, uk(27, 10): 99.0}
        f = figures(kept, hours, 0.8, dt.date(2026, 11, 27), uk(27, 10), uk(27, 7))
        self.assertEqual((f["spend_usd"], f["spend_gbp"], f["sales_gbp"], f["orders_day"], f["new_orders"]),
                         (50.0, 40.0, 80.0, 3, 2))
        self.assertEqual(f["blended"], 2.0); self.assertEqual(f["judged_hour_spend_usd"], 25.0)
        self.assertEqual(f["usd_gbp"], 0.8)

    def test_zero_spend_blended_none(self):
        self.assertIsNone(figures([], {}, 0.8, dt.date(2026, 11, 27), uk(27, 10), uk(27, 7))["blended"])

    def test_count_from(self):
        self.assertEqual(count_from(new_day_state(), uk(27, 7)), uk(27, 7))
        self.assertEqual(count_from({"last_raise_cutoff": uk(27, 11).isoformat()}, uk(27, 7)), uk(27, 11))

    def test_ny_floor(self):
        self.assertAlmostEqual(ny_floor_value(C, 100.0, 14, 7), (100 + 300 / 14 * 7) * 1.1)
        self.assertIsNone(ny_floor_value(Cfg4(ny_floor=0), 100.0, 14, 7))


# ============================================================================================ decisions
class Check(unittest.TestCase):
    def test_raise_at_exactly_2_with_2_orders(self):
        d, st = decide_check(C, snap(2.0, orders=2), None)
        self.assertEqual((d["action"], d["budget_after"]), ("raise", 450.0))
        self.assertEqual((st["stack"], st["last_raise_cutoff"], st["raises"]), ([300.0], uk(27, 10).isoformat(), 1))

    def test_float_noise_at_2_counts_as_2(self):
        self.assertEqual(decide_check(C, snap(1.99999999), None)[0]["action"], "raise")
        self.assertEqual(decide_check(C, snap(1.9999), None)[0]["action"], "hold")

    def test_one_vs_two_orders(self):
        d, st = decide_check(C, snap(3.5, orders=1), None)
        self.assertEqual((d["action"], d["budget_after"], st["stack"]), ("hold", 300.0, []))
        self.assertIn("1 new orders < 2", d["reason"])
        self.assertEqual(decide_check(C, snap(3.5, orders=2), None)[0]["action"], "raise")

    def test_hold_band(self):
        for b in (1.85, 1.9, 1.99):
            d, st = decide_check(C, snap(b, orders=5), None)
            self.assertEqual((d["action"], d["budget_after"]), ("hold", 300.0), b)

    def test_exactly_1_85_holds_just_below_undoes(self):
        st = dict(new_day_state(), stack=[300.0])
        self.assertEqual(decide_check(C, snap(1.85, budget=450), st)[0]["action"], "hold")
        d, _ = decide_check(C, snap(1.8499, budget=450), st)
        self.assertEqual((d["action"], d["budget_after"]), ("undo", 300.0))

    def test_raise_rounds_half_up_to_the_dollar(self):
        d, _ = decide_check(C, snap(2.5, budget=675.0), None)
        self.assertEqual(d["budget_after"], 1013.0)                     # 1012.5 -> 1013

    def test_multi_level_undo_then_cut_then_floor(self):
        st, b, cs = None, 300.0, [uk(27, h) for h in (8, 9, 10, 11, 12, 13, 15, 16)]
        for c in cs[:3]:                                                  # 300 -> 450 -> 675 -> 1013
            d, st = decide_check(C, snap(2.5, budget=b, c=c), st); b = d["budget_after"]
        self.assertEqual((b, st["stack"]), (1013.0, [300.0, 450.0, 675.0]))
        exp = [("undo", 675.0), ("undo", 450.0), ("undo", 300.0), ("hold_floor", 300.0), ("hold_floor", 300.0)]
        for c, (a, nb) in zip(cs[3:], exp):
            d, st = decide_check(C, snap(1.5, budget=b, c=c), st); b = d["budget_after"]
            self.assertEqual((d["action"], b), (a, nb), c)
        self.assertEqual((st["stack"], st["undos"], st["cuts"]), ([], 3, 0))

    def test_cut_50_when_no_raise_today(self):
        d, st = decide_check(C, snap(1.2, budget=1000.0), None)
        self.assertEqual((d["action"], d["budget_after"], st["wait"]), ("cut", 500.0, 1))
        d, st = decide_check(C, snap(1.2, budget=500.0, c=uk(27, 12)), st)
        self.assertEqual((d["action"], d["budget_after"]), ("cut", 300.0))   # 250 -> never below $300
        self.assertIn("held at $300", d["reason"])
        d, _ = decide_check(C, snap(1.2, budget=1013.0), None)
        self.assertEqual(d["budget_after"], 507.0)                            # 506.5 half-up

    def test_cut_at_300_is_no_change_and_no_wait(self):
        d, st = decide_check(C, snap(0.0, spend=30.0, orders=0), None)
        self.assertEqual((d["action"], d["budget_after"], st["wait"], st["cuts"]), ("hold_floor", 300.0, 0, 0))
        self.assertEqual(decide_check(C, snap(2.5, c=uk(27, 11)), st)[0]["action"], "raise")    # no wait imposed

    def test_undo_and_cut_respect_ny_floor_but_never_raise(self):
        d, _ = decide_check(C, snap(1.2, budget=1000.0, floor=612.3), None)
        self.assertEqual(d["budget_after"], 613.0)
        d, st = decide_check(C, snap(1.2, budget=400.0, floor=612.3), dict(new_day_state(), stack=[300.0]))
        self.assertEqual((d["action"], d["budget_after"], st["stack"], st["wait"]), ("hold_floor", 400.0, [300.0], 0))
        d, _ = decide_check(C, snap(1.2, budget=450.0, floor=330.0), dict(new_day_state(), stack=[300.0]))
        self.assertEqual((d["action"], d["budget_after"]), ("undo", 330.0))

    def test_minimum_data_gate(self):
        st = dict(new_day_state(), stack=[300.0])
        d, st2 = decide_check(C, snap(0.5, spend=24.99, budget=450.0), st)
        self.assertEqual((d["action"], d["budget_after"], st2["stack"], st2["wait"]), ("hold_gate", 450.0, [300.0], 0))
        self.assertIn("minimum-data gate", d["reason"])
        d, _ = decide_check(C, snap(0.0, spend=1.0, orders=0), None)          # 1 click, 0 orders, early hour
        self.assertEqual((d["action"], d["budget_after"]), ("hold_gate", 300.0))
        d, _ = decide_check(C, snap(0.5, spend=25.0, budget=450.0), st)       # exactly GBP 25 -> undo allowed
        self.assertEqual(d["action"], "undo")

    def test_gate_does_not_block_a_raise(self):
        self.assertEqual(decide_check(C, snap(5.0, spend=5.0, orders=2), None)[0]["action"], "raise")

    def test_wait_one_check_after_undo(self):
        st = dict(new_day_state(), stack=[300.0])
        d, st = decide_check(C, snap(1.5, budget=450.0, c=uk(27, 10)), st)
        self.assertEqual((d["action"], st["wait"]), ("undo", 1))
        d, st = decide_check(C, snap(2.6, budget=300.0, c=uk(27, 11)), st)
        self.assertEqual((d["action"], d["budget_after"], st["wait"]), ("hold_wait", 300.0, 0))
        d, st = decide_check(C, snap(2.6, budget=300.0, c=uk(27, 12)), st)
        self.assertEqual((d["action"], d["budget_after"]), ("raise", 450.0))

    def test_wait_after_cut_and_across_a_schedule_gap(self):
        d, st = decide_check(C, snap(1.5, budget=800.0, c=uk(27, 13)), None)
        self.assertEqual(d["action"], "cut")
        d, st = decide_check(C, snap(2.6, budget=400.0, c=uk(27, 15)), st)    # the NEXT check is 15:00
        self.assertEqual(d["action"], "hold_wait")

    def test_wait_not_used_up_by_an_error_or_no_check(self):
        st = dict(new_day_state(), wait=1)
        _, st = decide_check(C, snap(2.6, c=uk(27, 11), problems=("Shopify down",)), st)
        _, st = decide_check(C, snap(2.6, c=uk(27, 14), is_check=False), st)
        self.assertEqual(st["wait"], 1)
        self.assertEqual(decide_check(C, snap(2.6, c=uk(27, 12)), st)[0]["action"], "hold_wait")

    def test_wait_configurable(self):
        c2 = Cfg4(wait_checks=0, safe_morning=0)
        _, st = decide_check(c2, snap(1.5, budget=450.0), dict(new_day_state(), stack=[300.0]))
        self.assertEqual(decide_check(c2, snap(2.6, c=uk(27, 11)), st)[0]["action"], "raise")

    def test_schedule_off_hour_is_not_a_check(self):
        st0 = new_day_state()
        d, st = decide_check(C, snap(3.0, is_check=False), st0)
        self.assertEqual((d["action"], d["budget_after"], st), ("no_check", 300.0, st0))

    def test_double_cron_same_cutoff_acts_once(self):
        d1, st = decide_check(C, snap(2.5), None)
        d2, st2 = decide_check(C, snap(2.5, budget=450.0), st)
        self.assertEqual((d1["action"], d2["action"], d2["budget_after"]), ("raise", "already_evaluated", 450.0))
        self.assertEqual(st2, st)

    def test_api_failure_holds_and_allows_retry(self):
        st0 = dict(new_day_state(), stack=[300.0])
        d, st = decide_check(C, snap(1.0, budget=450.0, problems=("Google Ads spend: HTTPError",)), st0)
        self.assertEqual((d["action"], d["budget_after"], st), ("hold_error", 450.0, st0))
        self.assertIn("NO CHANGE", d["reason"])
        self.assertEqual(decide_check(C, snap(1.0, budget=450.0), st)[0]["action"], "undo")     # retry works

    def test_zero_spend_is_missing_data(self):
        d, st = decide_check(C, snap(None, spend=0.0), None)
        self.assertEqual((d["action"], st["evals"]), ("hold_error", []))

    def test_manual_override_and_status_pause_live_only(self):
        d, _ = decide_check(C, snap(2.5, live=True, manual_recent=("10:05 UK $300->$500 via WEB",)), None)
        self.assertEqual((d["action"], d["budget_after"]), ("paused", 300.0))
        self.assertEqual(decide_check(C, snap(2.5, live=True, campaign_status="PAUSED"), None)[0]["action"], "paused")
        self.assertEqual(decide_check(C, snap(2.5, manual_recent=("x",)), None)[0]["action"], "raise")

    def test_evals_list_bounded(self):
        st = dict(new_day_state(), evals=[str(i) for i in range(48)])
        _, st = decide_check(C, snap(1.9), st)
        self.assertEqual(len(st["evals"]), 48); self.assertEqual(st["evals"][-1], uk(27, 10).isoformat())


class EndOfDay(unittest.TestCase):
    def s(self, b, budget=1013.0, **kw):
        return Snap4(cutoff=uk(28, 0), budget=budget, spend_gbp=300.0, sales_gbp=(b or 0) * 300.0, blended=b, **kw)

    def test_keep_at_exactly_2(self):
        d = decide_eod(C, dt.date(2026, 11, 27), self.s(2.0), False)
        self.assertEqual((d["action"], d["budget_after"]), ("eod_keep", 1013.0))

    def test_reset_below_2(self):
        d = decide_eod(C, dt.date(2026, 11, 27), self.s(1.99), False)
        self.assertEqual((d["action"], d["budget_after"]), ("eod_reset", 300.0))

    def test_done_error_zero_spend_paused(self):
        D = dt.date(2026, 11, 27)
        self.assertEqual(decide_eod(C, D, self.s(1.0), True)["action"], "eod_done")
        self.assertEqual(decide_eod(C, D, self.s(1.0, problems=("x",)), False)["budget_after"], 1013.0)
        self.assertEqual(decide_eod(C, D, self.s(None), False)["action"], "hold_error")
        self.assertEqual(decide_eod(C, D, self.s(1.0, live=True, manual_recent=("m",)), False)["action"], "paused")
        self.assertEqual(decide_eod(C, D, self.s(1.0, live=True, campaign_status="REMOVED"), False)["action"], "paused")


# ============================================================================================ data4 (faked APIs)
class Data4(unittest.TestCase):
    def test_store_orders_pages_and_fetches_extra_lines(self):
        o = node(); o["lineItems"]["pageInfo"] = {"hasNextPage": True, "endCursor": "L1"}
        pages = {None: {"orders": {"nodes": [o], "pageInfo": {"hasNextPage": True, "endCursor": "P1"}}},
                 "P1": {"orders": {"nodes": [node("#2")], "pageInfo": {"hasNextPage": False, "endCursor": None}}}}
        calls = []

        def gql(q, v):
            calls.append(v)
            if "order(id" in q:
                return {"order": {"lineItems": {"nodes": [o["lineItems"]["nodes"][0]],
                                                "pageInfo": {"hasNextPage": False, "endCursor": None}}}}
            return pages[v["c"]]
        nodes = data4.store_orders(gql, uk(27, 0), uk(27, 10))
        self.assertEqual(len(nodes), 2); self.assertEqual(len(nodes[0]["lineItems"]["nodes"]), 2)
        self.assertEqual(calls[0]["q"], "created_at:>='2026-11-27T00:00:00Z' created_at:<'2026-11-27T10:00:00Z'")

    def test_account_hours_maps_ny_hours_to_utc(self):
        class A:
            def search(self, q):
                self.q = q
                return [{"segments": {"date": "2026-11-26", "hour": 19}, "metrics": {"costMicros": "1500000"}},
                        {"segments": {"date": "2026-11-27", "hour": 2}, "metrics": {"costMicros": "2500000"}}]
        a = A()
        h = data4.account_hours("2026-11-26", "2026-11-27", a)
        self.assertIn("FROM customer", a.q)
        self.assertEqual(h, {uk(27, 0): 1.5, uk(27, 7): 2.5})

    def test_usd_gbp(self):
        with mock.patch.object(data4.hourly, "fx_rates", lambda a, b: ({"2026-11-27": {"usd_gbp": (0.76, "2026-11-27")}},
                                                                       {"usd_gbp": "ECB"})):
            self.assertEqual(data4.usd_gbp(dt.date(2026, 11, 27)), (0.76, "2026-11-27", "ECB"))
        with mock.patch.object(data4.hourly, "fx_rates", lambda a, b: ({"2026-11-27": {}}, {"usd_gbp": None})):
            self.assertIsNone(data4.usd_gbp(dt.date(2026, 11, 27))[0])


# ============================================================================================ run.py wiring
class Fake:
    def __init__(self, budget=300.0, status="ENABLED", hours=None, orders=(), events=(), rate=0.8, ny_spend=50.0):
        self.micros, self.status, self.hours, self.orders = int(budget * 1e6), status, dict(hours or {}), list(orders)
        self.events, self.rate, self.ny_spend, self.writes, self.fail = list(events), rate, ny_spend, [], {}
        self.data_calls = 0

    def campaign(self, a=None):
        if "campaign" in self.fail:
            raise RuntimeError("Google Ads down")
        return {"id": "1", "name": "t", "status": self.status, "serving_status": "SERVING",
                "budget_rn": run.gads.BUDGET_RN, "amount_micros": self.micros, "explicitly_shared": False, "period": "DAILY"}

    def schedule_rows(self, a=None):
        return ROWS

    def budget_events(self, now, a=None, hours=3):
        self.events_hours = hours
        if "events" in self.fail:
            raise RuntimeError("boom")
        return self.events

    def ny_day_spend(self, d, a=None):
        return self.ny_spend

    def set_budget(self, micros, a=None):
        if "write" in self.fail:
            raise RuntimeError("mutate HTTP 500")
        self.writes.append(micros)
        if "verify" not in self.fail:
            self.micros = micros
        return dt.datetime.now(UTC)

    def store_orders(self, gql, a, b):
        self.data_calls += 1
        if "shop" in self.fail:
            raise RuntimeError("Shopify not answering")
        return [o for o in self.orders if a <= rules4.parse_ts(o["createdAt"]) < b]

    def refund_orders(self, gql, a):
        if "refunds" in self.fail:
            raise RuntimeError("x")
        return [o for o in self.orders if o.get("refunds")]

    def testing_spend(self, ny_from, ny_to, a=None):
        if "testing" in self.fail:
            raise RuntimeError("Google Ads HTTP 500")
        seg = self.testing if getattr(self, "testing", None) is not None else self.hours
        return seg, {}

    def account_hours(self, f, t, a=None):
        if "ads" in self.fail:
            raise RuntimeError("Google Ads HTTP 503")
        return self.hours

    def usd_gbp(self, d):
        return (self.rate, d.isoformat(), "test")


def day27(spend_per_hour=10.0, orders_at=((8, 10), (9, 30))):
    hours = {uk(27, h): spend_per_hour for h in range(7, 24)}
    orders = [node(f"#{i}", uk(27, h, m), total=30.0, lines=((30, 0),)) for i, (h, m) in enumerate(orders_at)]
    return hours, orders


class RunV4(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["SURF_DATA_DIR"] = self.tmp.name
        self.store = run.Store(os.path.join(self.tmp.name, "s.json"))
        self.store.save(self.store.load())              # an existing state file, as on the Railway volume
        self.msgs, self.logs = [], []
        self.volume = True

    def tearDown(self):
        self.tmp.cleanup()

    def fresh(self):
        self.tearDown(); self.setUp()

    def go(self, f, now, live=False, cfg=None):
        sent = lambda text, html_mode=True: self.msgs.append(text) or True     # noqa: E731
        with mock.patch.multiple(run.gads, campaign=f.campaign, schedule_rows=f.schedule_rows,
                                 budget_events=f.budget_events, ny_day_spend=f.ny_day_spend, set_budget=f.set_budget,
                                 testing_spend=f.testing_spend), \
                mock.patch.multiple(run.data4, store_orders=f.store_orders, refund_orders=f.refund_orders,
                                    account_hours=f.account_hours, usd_gbp=f.usd_gbp), \
                mock.patch.object(run, "Shop", lambda env: mock.Mock(gql=None)), \
                mock.patch.object(run, "on_volume", lambda p: self.volume), \
                mock.patch.object(run, "telegram", sent), mock.patch.object(run, "log_line", self.logs.append):
            return run.run_v4(now, cfg or C, live, self.store)

    def test_dry_run_raise_logs_all_metrics_and_never_writes(self):
        h, o = day27()                                   # 07-10: $30 x 0.8 = GBP 24 spend, GBP 60 sales -> 2.5
        f = Fake(hours=h, orders=o)
        rec = self.go(f, uk(27, 10, 50))
        d = rec["decision"]
        self.assertEqual((d["action"], d["budget_before"], d["budget_after"]), ("raise", 300.0, 450.0))
        fig = rec["figures"]
        self.assertEqual((fig["spend_usd"], fig["spend_gbp"], fig["sales_gbp"], fig["new_orders"], fig["blended"]),
                         (30.0, 24.0, 60.0, 2, 2.5))
        self.assertEqual(fig["usd_gbp"]["rate"], 0.8)
        self.assertEqual(f.writes, [])
        v = self.store.load()["v4"]
        self.assertEqual(v["virtual_budget"], 450.0)
        self.assertEqual(v["days"]["2026-11-27"]["stack"], [300.0])
        m = self.msgs[-1]
        for s in ("DRY RUN", "v4", "Would set budget: $300 → $450", "≤10:00", "RAISE", "USD→GBP", "refunds today"):
            self.assertIn(s, m)

    def test_second_and_third_run_same_cutoff_do_nothing(self):
        h, o = day27()
        f = Fake(hours=h, orders=o)
        self.go(f, uk(27, 10, 50))
        calls = f.data_calls
        for t in (uk(27, 11, 5), uk(27, 11, 20)):
            rec = self.go(f, t)
            self.assertNotIn("decision", rec); self.assertIn("already decided", rec["note"])
        self.assertEqual(f.data_calls, calls)               # no re-read, no second action
        self.assertEqual(self.store.load()["v4"]["virtual_budget"], 450.0)
        self.assertEqual(len(self.msgs), 1)

    def test_idle_outside_checks(self):
        f = Fake()
        rec = self.go(f, uk(27, 14, 50))
        self.assertEqual(rec["mode"], "idle"); self.assertEqual(self.msgs, []); self.assertEqual(f.data_calls, 0)

    def test_new_orders_counted_from_last_raise(self):
        h, o = day27(orders_at=((8, 10), (9, 30), (10, 20)))
        f = Fake(hours=h, orders=o)
        self.go(f, uk(27, 10, 50))                         # raise (2 orders since 07:00)
        rec = self.go(f, uk(27, 11, 50))                    # only the 10:20 order is new
        self.assertEqual((rec["figures"]["new_orders"], rec["decision"]["action"]), (1, "hold"))
        self.assertEqual(rec["figures"]["count_from"], uk(27, 10))

    def test_live_raise_writes_and_verifies(self):
        h, o = day27()
        f = Fake(hours=h, orders=o)
        rec = self.go(f, uk(27, 10, 50), live=True)
        self.assertEqual(f.writes, [450_000_000]); self.assertTrue(rec["decision"]["verified"])
        st = self.store.load()
        self.assertEqual(st["writes"][-1]["new_micros"], 450_000_000)
        self.assertIn(uk(27, 10).isoformat(), st["v4"]["days"]["2026-11-27"]["evals"])
        self.assertIn("Verified: yes", self.msgs[-1])

    def test_live_verify_failure_is_flagged(self):
        h, o = day27()
        f = Fake(hours=h, orders=o); f.fail["verify"] = 1
        rec = self.go(f, uk(27, 10, 50), live=True)
        self.assertFalse(rec["decision"]["verified"]); self.assertIn("VERIFY FAILED", " ".join(rec["decision"]["reasons"]))

    def test_live_write_failure_changes_nothing_and_never_retries_the_cutoff(self):
        h, o = day27()
        f = Fake(hours=h, orders=o); f.fail["write"] = 1
        rec = self.go(f, uk(27, 10, 50), live=True)
        self.assertEqual((rec["decision"]["action"], rec["decision"]["budget_after"]), ("write_failed", 300.0))
        ds = self.store.load()["v4"]["days"]["2026-11-27"]
        self.assertEqual((ds["stack"], ds["raises"]), ([], 0))
        self.assertIn(uk(27, 10).isoformat(), ds["evals"])
        del f.fail["write"]
        self.go(f, uk(27, 11, 20), live=True)
        self.assertEqual(f.writes, [])

    def test_live_refused_when_budget_moved_between_read_and_write(self):
        h, o = day27()
        f = Fake(hours=h, orders=o)
        orig = f.campaign
        n = {"i": 0}

        def moving(a=None):
            n["i"] += 1
            c = orig()
            if n["i"] >= 2:
                c["amount_micros"] = 500_000_000
            return c
        f.campaign = moving
        rec = self.go(f, uk(27, 10, 50), live=True)
        self.assertEqual((rec["decision"]["action"], f.writes), ("refused", []))
        self.assertEqual(self.store.load()["v4"]["days"]["2026-11-27"]["stack"], [])

    def test_crash_after_write_cannot_double_raise(self):
        h, o = day27()
        f = Fake(hours=h, orders=o)
        real_save, n = self.store.save, {"i": 0}

        def flaky_save(st):
            n["i"] += 1
            if n["i"] == 2:                                   # the save AFTER the budget write dies
                raise OSError("disk full")
            real_save(st)
        with mock.patch.object(self.store, "save", flaky_save):
            with self.assertRaises(OSError):
                self.go(f, uk(27, 10, 50), live=True)
        self.assertEqual(f.writes, [450_000_000])
        # the cutoff was saved as decided BEFORE the write: the catch-up runs of the hour do nothing
        for t in (uk(27, 11, 5), uk(27, 11, 20)):
            rec = self.go(f, t, live=True)
            self.assertIn("already decided", rec["note"])
        self.assertEqual(f.writes, [450_000_000])

    def test_api_failures_hold_and_a_later_run_retries(self):
        for what in ("shop", "ads", "events"):
            with self.subTest(what=what):
                self.fresh()
                h, o = day27()
                f = Fake(hours=h, orders=o); f.fail[what] = 1
                rec = self.go(f, uk(27, 10, 50), live=True)
                self.assertEqual((rec["decision"]["action"], f.writes), ("hold_error", []))
                self.assertIn("NO CHANGE", self.msgs[-1])
                del f.fail[what]
                rec = self.go(f, uk(27, 11, 5), live=True)             # catch-up run, same cutoff
                self.assertEqual((rec["decision"]["action"], f.writes), ("raise", [450_000_000]))

    def test_missing_rate_holds(self):
        h, o = day27()
        f = Fake(hours=h, orders=o, rate=None)
        self.assertEqual(self.go(f, uk(27, 10, 50))["decision"]["action"], "hold_error")

    def test_judged_ad_hour_without_spend_is_incomplete_data(self):
        h, o = day27()
        h[uk(27, 9)] = 0.0
        rec = self.go(Fake(hours=h, orders=o), uk(27, 10, 50))
        self.assertEqual(rec["decision"]["action"], "hold_error")
        self.assertIn("data incomplete", rec["decision"]["reason"])

    def test_refund_read_failure_never_blocks(self):
        h, o = day27()
        o[0]["refunds"] = [{"createdAt": "2026-11-27T09:00:00Z", "totalRefundedSet": money(10)}]
        rec = self.go(Fake(hours=h, orders=o), uk(27, 10, 50))
        self.assertEqual((rec["figures"]["refunds_gbp"], rec["figures"]["sales_gbp"]), (10.0, 60.0))
        f = Fake(hours=h, orders=o); f.fail["refunds"] = 1
        self.fresh()
        rec = self.go(f, uk(27, 10, 50))
        self.assertEqual((rec["decision"]["action"], rec["figures"]["refunds_gbp"]), ("raise", None))

    def test_gate_and_undo_and_ny_floor_from_ads(self):
        h, o = day27(spend_per_hour=10.0, orders_at=())
        f = Fake(budget=1000.0, hours=h, orders=o, ny_spend=40.0)
        rec = self.go(f, uk(27, 10, 50), live=True)          # GBP 24 spend, 0 sales: gate
        self.assertEqual(rec["decision"]["action"], "hold_gate")
        rec = self.go(f, uk(27, 11, 50), live=True)          # GBP 32 spend: cut 50%
        self.assertEqual((rec["decision"]["action"], f.writes), ("cut", [500_000_000]))
        self.assertAlmostEqual(rec["floor"], round((40 + 300 / 14 * 10) * 1.1, 2))     # 11:50 UK = NY 06:50: 10 run hrs left

    def test_eod_reset_dry_and_once(self):
        h, o = day27(spend_per_hour=10.0, orders_at=((8, 10),))
        f = Fake(hours=h, orders=o)
        st = self.store.load(); st["v4"] = dict(run.new_state4(), virtual_budget=675.0); self.store.save(st)
        rec = self.go(f, uk(28, 0, 50))
        d = rec["decision"]
        self.assertEqual((d["kind"], d["action"], d["budget_before"], d["budget_after"]), ("eod", "eod_reset", 675.0, 300.0))
        self.assertEqual(rec["figures"]["window_start"], uk(27, 0)); self.assertEqual(rec["figures"]["cutoff"], uk(28, 0))
        self.assertEqual(self.store.load()["v4"]["virtual_budget"], 300.0)
        rec = self.go(f, uk(28, 1, 20))
        self.assertIn("already decided", rec["note"]); self.assertEqual(f.writes, [])

    def test_eod_keep_live_no_write(self):
        h, o = day27(spend_per_hour=1.0, orders_at=((8, 10), (20, 0)))
        f = Fake(budget=675.0, hours=h, orders=o)
        rec = self.go(f, uk(28, 0, 50), live=True)
        self.assertEqual((rec["decision"]["action"], f.writes), ("eod_keep", []))

    def test_eod_live_reset_writes(self):
        h, o = day27(spend_per_hour=10.0, orders_at=())
        f = Fake(budget=675.0, hours=h, orders=o)
        rec = self.go(f, uk(28, 0, 50), live=True)
        self.assertEqual((rec["decision"]["action"], f.writes), ("eod_reset", [300_000_000]))

    def test_eod_write_failure_is_retried(self):
        h, o = day27(spend_per_hour=10.0, orders_at=())
        f = Fake(budget=675.0, hours=h, orders=o); f.fail["write"] = 1
        self.assertEqual(self.go(f, uk(28, 0, 50), live=True)["decision"]["action"], "write_failed")
        self.assertNotIn("2026-11-27", self.store.load()["v4"]["eod"])
        del f.fail["write"]
        rec = self.go(f, uk(28, 1, 20), live=True)
        self.assertEqual((rec["decision"]["action"], f.writes), ("eod_reset", [300_000_000]))

    def test_eod_quiet_last_hour_still_decides(self):
        h, o = day27(spend_per_hour=10.0, orders_at=())
        h[uk(27, 23)] = 0.0
        self.assertEqual(self.go(Fake(budget=675.0, hours=h, orders=o), uk(28, 0, 50))["decision"]["action"], "eod_reset")

    def test_eod_error_retries_then_late_alert_no_change(self):
        h, o = day27(spend_per_hour=10.0, orders_at=())
        f = Fake(budget=675.0, hours=h, orders=o); f.fail["ads"] = 1
        self.assertEqual(self.go(f, uk(28, 0, 50), live=True)["decision"]["action"], "hold_error")
        self.assertEqual(self.go(f, uk(28, 6, 50), live=True)["decision"]["action"], "hold_error")
        rec = self.go(f, uk(28, 7, 5), live=True)
        self.assertIn("NOT DECIDED", rec["note"]); self.assertEqual(f.writes, [])
        n = len(self.msgs)
        self.go(f, uk(28, 7, 20), live=True)                  # alerted once only
        self.assertEqual(len(self.msgs), n)

    def test_new_day_starts_with_empty_stack(self):
        h, o = day27(spend_per_hour=1.0, orders_at=((8, 10), (9, 30), (10, 10), (10, 40)))
        f = Fake(hours=h, orders=o)
        self.go(f, uk(27, 10, 50)); self.go(f, uk(27, 11, 50))          # 300 -> 450 -> 675, stack [300, 450]
        self.assertEqual(self.store.load()["v4"]["days"]["2026-11-27"]["stack"], [300.0, 450.0])
        h2 = dict(h); h2.update({uk(28, k): 10.0 for k in range(7, 12)})
        f.hours = h2
        self.assertEqual(self.go(f, uk(28, 0, 50))["decision"]["action"], "eod_keep")   # 675 carried
        rec = self.go(f, uk(28, 11, 50))                      # bad morning: no raise TODAY -> cut 50%, not undo
        self.assertEqual((rec["decision"]["action"], rec["decision"]["budget_after"]), ("cut", 338.0))
        self.assertEqual(self.store.load()["v4"]["days"]["2026-11-28"]["stack"], [])

    def test_dry_run_ignores_manual_change_but_reports_it(self):
        ev = [{"changeEvent": {"changeDateTime": (uk(27, 10, 30).astimezone(NY)).strftime("%Y-%m-%d %H:%M:%S"),
                               "clientType": "GOOGLE_ADS_WEB_CLIENT", "newResource": {"campaignBudget": {"amountMicros": "500000000"}},
                               "oldResource": {"campaignBudget": {"amountMicros": "300000000"}}}}]
        h, o = day27()
        rec = self.go(Fake(hours=h, orders=o, events=ev), uk(27, 10, 50))
        self.assertEqual(rec["decision"]["action"], "raise")
        self.assertIn("ignored in dry run", " ".join(rec["decision"]["reasons"]))
        self.fresh()
        rec = self.go(Fake(hours=h, orders=o, events=ev), uk(27, 10, 50), live=True)
        self.assertEqual(rec["decision"]["action"], "paused")

    def test_main_dispatches_v4_and_failure_writes_nothing(self):
        with mock.patch.dict(os.environ, {"SURF_RULESET": "v4"}), \
                mock.patch.object(run, "run_v4", return_value={}) as rv:
            self.assertEqual(run.main(["--mode", "auto"]), 0)
            self.assertIsInstance(rv.call_args[0][1], Cfg4)
        with mock.patch.dict(os.environ, {"SURF_RULESET": "v4"}), \
                mock.patch.object(run, "run_v4", side_effect=RuntimeError("campaign read failed")), \
                mock.patch.object(run.traceback, "print_exc", lambda: None), \
                mock.patch.object(run, "telegram", lambda t, html_mode=True: self.msgs.append(t) or True), \
                mock.patch.object(run, "log_line", self.logs.append):
            self.assertEqual(run.main([]), 1)
        self.assertIn("Nothing was written", self.msgs[-1]); self.assertEqual(self.logs[-1]["ruleset"], "v4")

    def test_surf_live_default_is_dry(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("SURF_LIVE", None)
            self.assertFalse(run.live_mode())

    def test_write_tolerates_v3_decision_shape(self):
        f = Fake(budget=500.0)
        dec = {"action": "step_up", "reason": ""}
        with mock.patch.multiple(run.gads, campaign=f.campaign, set_budget=f.set_budget):
            self.assertFalse(run._write({}, 300.0, 450.0, dec))
        self.assertIn("REFUSED", dec["reasons"][0])


# ============================================================================================ backtest
def tiny_dataset(sales_hours=(8, 9, 10, 11), spend=10.0, total=40.0):
    orders = []
    for i, h in enumerate(sales_hours):
        orders.append(node(f"#{i}", uk(17, h, 15), total=total, lines=((total, 0),)))
    all_usd = {uk(17, h).isoformat(): spend for h in range(7, 24)}
    all_usd.update({uk(18, h).isoformat(): spend for h in range(7, 24)})
    return {"pulled_at": uk(19, 0, 30).isoformat(), "orders": orders, "all_usd": all_usd, "testing_usd": dict(all_usd),
            "usd_gbp": {"2026-11-17": [0.8, "x", "t"], "2026-11-18": [0.8, "x", "t"]}}


class Backtest(unittest.TestCase):
    def test_budget_path(self):
        p = backtest4.budget_path([["2026-11-18 04:46:44.0", 300.0, 354.0, "API"], ["2026-11-17 04:45:16", -1e-6, -1e-6, "W"]])
        self.assertEqual(backtest4.budget_at(p, uk(18, 9)), 300.0)
        self.assertEqual(backtest4.budget_at(p, uk(18, 10)), 354.0)

    def test_profit_formulas(self):
        self.assertAlmostEqual(backtest4.profit(158.2, 100.0), 0.0, places=1)      # break-even 1.58
        self.assertAlmostEqual(backtest4.cash_profit(174.8, 100.0), 0.0, places=1)  # cash break-even 1.75

    def test_flat_equals_observed_when_budget_was_300(self):
        data = backtest4.Data(tiny_dataset())
        path = backtest4.budget_path([])
        _, pd, _ = backtest4.simulate(data, [dt.date(2026, 11, 17)], SCHED, path, "B", flat=True)
        self.assertEqual((pd[0]["spend_gbp"], pd[0]["sales_gbp"]), (round(17 * 10 * 0.8, 2), 160.0))

    def test_raise_applies_from_the_next_hour_and_model_b_earns_1_9(self):
        data = backtest4.Data(tiny_dataset())
        log, pd, hourly = backtest4.simulate(data, [dt.date(2026, 11, 17)], SCHED, backtest4.budget_path([]), "B")
        first = [r for r in log if r["action"] == "raise"][0]
        self.assertEqual(first["data_through_uk"], "17 Nov 10:00")      # 07-10: GBP 24, GBP 80 sales, 2 new orders
        hb = {r["uk_hour"]: r for r in hourly}
        self.assertEqual(hb["10:00"]["budget_usd"], 300.0)              # decided at 10:50: hour 10 on the old budget
        self.assertEqual(hb["11:00"]["budget_usd"], 450.0)
        extra = (450 / 300) ** 0.75 * 10 - 10
        self.assertAlmostEqual(hb["11:00"]["testing_gbp"], round(10 * (450 / 300) ** 0.75 * 0.8, 2), places=2)
        self.assertAlmostEqual(hb["11:00"]["sales_gbp"], round(40 + extra * 0.8 * 1.9, 2), places=2)
        for col in ("data_through_uk", "decided_at_uk", "day_blended", "new_orders", "action", "budget_before",
                    "budget_after", "reason"):
            self.assertIn(col, first)
        self.assertEqual(log[-1]["kind"], "eod")
        self.assertEqual(pd[0]["next_day_start"], log[-1]["budget_after"])

    def test_model_a_uses_the_hours_roas_and_never_negative_sales(self):
        data = backtest4.Data(tiny_dataset())
        path = backtest4.budget_path([["2026-11-16 00:00:00", 300.0, 600.0, "API"]])   # actual was $600
        _, pd, hourly = backtest4.simulate(data, [dt.date(2026, 11, 17)], SCHED, path, "A", flat=True)
        self.assertTrue(all(r["sales_gbp"] >= 0 for r in hourly))
        h8 = [r for r in hourly if r["uk_hour"] == "08:00"][0]
        ratio = (300 / 600) ** 0.75
        self.assertAlmostEqual(h8["sales_gbp"], round(40 + (10 * ratio - 10) * 0.8 * (40 / 8.0), 2), places=2)

    def test_partial_day_has_no_eod(self):
        ds = tiny_dataset(); ds["pulled_at"] = uk(18, 12, 30).isoformat()
        data = backtest4.Data(ds)
        log, pd, _ = backtest4.simulate(data, [dt.date(2026, 11, 17), dt.date(2026, 11, 18)], SCHED,
                                        backtest4.budget_path([]), "B")
        self.assertTrue(pd[1]["partial"]); self.assertFalse(any(r["kind"] == "eod" and r["uk_day"] == "2026-11-18" for r in log))
        self.assertEqual(backtest4.totals(pd)["days"], 1)

    def test_run_writes_csvs(self):
        with tempfile.TemporaryDirectory() as d:
            backtest4.run(tiny_dataset(), ROWS, [], d, dt.date(2026, 11, 17), dt.date(2026, 11, 18))
            for f in ("decisions_A.csv", "decisions_B.csv", "decisions_C_sensitivity_1.3.csv", "per_day_flat_A.csv",
                      "per_day_flat_B.csv", "per_day_actual.csv", "hourly_B.csv", "summary.json", "cap_scenarios.csv",
                      "method_checks.csv", "per_day_saturating_B.csv"):
                self.assertTrue(os.path.exists(os.path.join(d, f)), f)
            with open(os.path.join(d, "summary.json")) as fh:
                sm = json.load(fh)
            self.assertEqual(set(sm) >= {"actual", "A", "B", "flat_A", "flat_B", "flat_C"}, True)


if __name__ == "__main__":
    unittest.main()


# ============================================================================================ audit fixes (30 Nov)
def manual_ev(t_utc, old, new, client="GOOGLE_ADS_WEB_CLIENT"):
    return {"changeEvent": {"changeDateTime": t_utc.astimezone(NY).strftime("%Y-%m-%d %H:%M:%S"), "clientType": client,
                            "newResource": {"campaignBudget": {"amountMicros": str(int(new * 1e6))}},
                            "oldResource": {"campaignBudget": {"amountMicros": str(int(old * 1e6))}}}}


class AuditPure(unittest.TestCase):
    def test_r1_cap_limits_a_raise_and_holds_at_the_cap(self):
        c = Cfg4(max_budget=1200, safe_morning=0)
        d, st = decide_check(c, snap(2.5, budget=1013.0), None)
        self.assertEqual((d["action"], d["budget_after"], st["stack"]), ("raise", 1200.0, [1013.0]))
        self.assertIn("capped", d["reason"])
        d, st = decide_check(c, snap(2.5, budget=1200.0), None)
        self.assertEqual((d["action"], d["budget_after"], st["stack"], st["raises"]), ("hold_cap", 1200.0, [], 0))
        self.assertEqual(decide_check(C, snap(2.5, budget=1200.0), None)[0]["budget_after"], 1800.0)   # 0 = no cap

    def test_r1_carry_limit_at_end_of_day(self):
        s = Snap4(cutoff=uk(28, 0), budget=1013.0, spend_gbp=100.0, sales_gbp=250.0, blended=2.5)
        d = decide_eod(Cfg4(max_carry_mult=2, safe_morning=0), dt.date(2026, 11, 27), s, False, start_budget=300.0)
        self.assertEqual((d["action"], d["budget_after"]), ("eod_keep_capped", 600.0))
        s2 = Snap4(cutoff=uk(28, 0), budget=500.0, spend_gbp=100.0, sales_gbp=250.0, blended=2.5)
        self.assertEqual(decide_eod(Cfg4(max_carry_mult=2, safe_morning=0), dt.date(2026, 11, 27), s2, False, start_budget=300.0)["action"],
                         "eod_keep")
        self.assertEqual(decide_eod(C, dt.date(2026, 11, 27), s, False, start_budget=300.0)["action"], "eod_keep")

    def test_r1_hard_limits_refuse_to_start(self):
        for env in ({"SURF4_BASE": "200"}, {"SURF4_RAISE_MULT": "3"}):
            with self.assertRaises(ValueError):
                Cfg4.from_env(env)
        self.assertEqual(Cfg4.from_env({"SURF4_BASE": "300", "SURF4_RAISE_MULT": "2"}).raise_mult, 2.0)

    def test_b3_manual_events_and_apply(self):
        own = [{"at": uk(27, 10, 51).isoformat(), "new_micros": 450_000_000}]
        evs = [manual_ev(uk(27, 10, 51), 300, 450), manual_ev(uk(27, 12, 10), 450, 1000), manual_ev(uk(26, 22), 300, 500)]
        m = rules4.manual_events(evs, own)
        self.assertEqual([(t, o, n) for t, o, n, _ in m], [(uk(26, 22), 300.0, 500.0), (uk(27, 12, 10), 450.0, 1000.0)])
        ds = dict(new_day_state(), stack=[300.0], wait=1, last_raise_cutoff=uk(27, 10).isoformat())
        ds2, ap = rules4.apply_manual(ds, dt.date(2026, 11, 27), m)
        self.assertEqual((ds2["stack"], ds2["wait"], ds2["manual_at"], ap[2]), ([], 0, uk(27, 12, 10).isoformat(), 1000.0))
        self.assertEqual(count_from(ds2, uk(27, 7)), uk(27, 12, 10))
        ds3, ap = rules4.apply_manual(dict(ds2, stack=[1000.0]), dt.date(2026, 11, 27), m)    # already seen: idempotent
        self.assertEqual((ds3["stack"], ap), ([1000.0], None))
        self.assertEqual(rules4.apply_manual(ds, dt.date(2026, 11, 28), m)[1], None)        # other day's events

    def test_b3_eod_keeps_the_owners_budget_live_only(self):
        s = Snap4(cutoff=uk(28, 0), budget=1000.0, spend_gbp=300.0, sales_gbp=300.0, blended=1.0, live=True)
        mt = ((uk(27, 12, 10), 450.0, 1000.0, "WEB"),)
        d = decide_eod(C, dt.date(2026, 11, 27), s, False, manual_today=mt)
        self.assertEqual((d["action"], d["budget_after"]), ("eod_keep_manual", 1000.0))
        self.assertIn("SKIPPED", d["reason"])
        self.assertEqual(decide_eod(C, dt.date(2026, 11, 27), s, False)["action"], "eod_reset")


class AuditRun(RunV4):
    def test_b1_timeout_after_google_applied_is_a_success(self):        # = audit proof_bugs.test_timeout_after_apply
        h, o = day27(); f = Fake(hours=h, orders=o)
        real = f.set_budget

        def applied_then_timeout(m, a=None):
            real(m); raise TimeoutError("read timeout")
        f.set_budget = applied_then_timeout
        rec = self.go(f, uk(27, 10, 50), live=True)
        d = rec["decision"]; st = self.store.load()
        self.assertEqual((f.micros, d["action"], d["budget_after"], d["verified"]), (450_000_000, "raise", 450.0, True))
        self.assertEqual(st["v4"]["days"]["2026-11-27"]["stack"], [300.0])
        self.assertEqual([w["new_micros"] for w in st["writes"]], [450_000_000])
        self.assertIn("WAS applied", " ".join(d["reasons"]))
        self.assertNotIn("budget unchanged", self.msgs[-1])

    def test_b1_failure_reports_the_reread_truthfully(self):
        h, o = day27()
        for applied, expect in ((None, "unchanged at $300.00"), (500_000_000, "re-read shows $500.00"), ("fail", "UNKNOWN")):
            with self.subTest(applied=applied):
                self.fresh()
                f = Fake(hours=h, orders=o)

                def bad_write(m, a=None, applied=applied):
                    if isinstance(applied, int):
                        f.micros = applied
                    if applied == "fail":
                        f.fail["campaign"] = 1
                    raise RuntimeError("mutate HTTP 500")
                f.set_budget = bad_write
                rec = self.go(f, uk(27, 10, 50), live=True)
                d = rec["decision"]
                self.assertEqual(d["action"], "write_failed")
                self.assertIn(expect, " ".join(d["reasons"]))
                self.assertEqual(self.store.load()["v4"]["days"]["2026-11-27"]["stack"], [])
                if applied == 500_000_000:
                    self.assertEqual(d["budget_after"], 500.0)

    def test_b2_main_reports_a_write_made_before_a_crash(self):    # = audit proof_bugs.test_main_msg_after_write
        h, o = day27(); f = Fake(hours=h, orders=o)
        real_save, n = self.store.save, {"i": 0}

        def flaky(st):
            n["i"] += 1
            if n["i"] == 2:
                raise OSError("disk full")
            real_save(st)
        now = uk(27, 10, 50)

        class D(dt.datetime):
            @classmethod
            def now(cls, tz=None):
                return now
        msgs = []
        with mock.patch.object(self.store, "save", flaky), mock.patch.object(run, "Store", lambda: self.store), \
                mock.patch.dict(os.environ, {"SURF_RULESET": "v4", "SURF_LIVE": "1"}), \
                mock.patch.object(run.dt, "datetime", D), \
                mock.patch.multiple(run.gads, campaign=f.campaign, schedule_rows=f.schedule_rows,
                                    budget_events=f.budget_events, ny_day_spend=f.ny_day_spend,
                                    set_budget=f.set_budget, testing_spend=f.testing_spend), \
                mock.patch.multiple(run.data4, store_orders=f.store_orders, refund_orders=f.refund_orders,
                                    account_hours=f.account_hours, usd_gbp=f.usd_gbp), \
                mock.patch.object(run, "Shop", lambda env: mock.Mock(gql=None)), \
                mock.patch.object(run, "on_volume", lambda p: True), \
                mock.patch.object(run.traceback, "print_exc", lambda: None), \
                mock.patch.object(run, "telegram", lambda text, html_mode=True: msgs.append(text) or True), \
                mock.patch.object(run, "log_line", lambda r: None):
            rc = run.main(["--mode", "auto"])
        self.assertEqual((rc, f.writes), (1, [450_000_000]))
        self.assertIn("A budget write WAS made before the failure: $300 → $450", msgs[-1])
        self.assertNotIn("Nothing was written", msgs[-1])

    def test_b2_failure_without_write_still_says_nothing_written(self):
        msgs = []
        with mock.patch.dict(os.environ, {"SURF_RULESET": "v4"}), \
                mock.patch.object(run, "run_v4", side_effect=RuntimeError("x")), \
                mock.patch.object(run.traceback, "print_exc", lambda: None), \
                mock.patch.object(run, "telegram", lambda t, html_mode=True: msgs.append(t) or True), \
                mock.patch.object(run, "log_line", lambda r: None):
            run._WROTE = (1.0, 2.0, "stale from an earlier run")
            self.assertEqual(run.main([]), 1)
        self.assertIn("Nothing was written", msgs[-1])        # main() clears the flag at start

    def test_r1_main_refuses_to_start_on_hard_limits(self):
        msgs = []
        with mock.patch.dict(os.environ, {"SURF_RULESET": "v4", "SURF4_BASE": "200"}), \
                mock.patch.object(run, "run_v4") as rv, \
                mock.patch.object(run.traceback, "print_exc", lambda: None), \
                mock.patch.object(run, "telegram", lambda t, html_mode=True: msgs.append(t) or True), \
                mock.patch.object(run, "log_line", lambda r: None):
            self.assertEqual(run.main([]), 1)
        rv.assert_not_called(); self.assertIn("SURF4_BASE must be >= 300", msgs[-1])

    def test_b3_manual_change_clears_stack_and_restarts_order_count(self):
        h, o = day27()
        f = Fake(hours=h, orders=o)
        self.go(f, uk(27, 10, 50), live=True)                       # raise 300 -> 450, stack [300]
        f.micros = 1_000_000_000                                    # the owner sets $1,000 at 12:10
        f.events = [manual_ev(uk(27, 12, 10), 450, 1000)]
        rec = self.go(f, uk(27, 12, 50), live=True)                 # within 60 min: paused, but stack cleared
        self.assertEqual(rec["decision"]["action"], "paused")
        self.assertEqual(self.store.load()["v4"]["days"]["2026-11-27"]["stack"], [])
        self.assertGreaterEqual(f.events_hours, 14)                 # looks back to UK midnight
        rec = self.go(f, uk(27, 13, 50), live=True)                 # blended 60/48 = 1.25: no raise of today's to undo
        d = rec["decision"]
        self.assertEqual((d["action"], d["budget_after"]), ("cut", 500.0))          # NOT undo to $300
        self.assertEqual(rec["figures"]["count_from"], uk(27, 12, 10))
        self.assertEqual(f.writes[-1], 500_000_000)

    def test_b3_end_of_day_keeps_owner_budget_and_says_so(self):
        h, o = day27(spend_per_hour=10.0, orders_at=())
        f = Fake(budget=1000.0, hours=h, orders=o, events=[manual_ev(uk(27, 15, 0), 300, 1000)])
        rec = self.go(f, uk(28, 0, 50), live=True)
        self.assertEqual((rec["decision"]["action"], f.writes), ("eod_keep_manual", []))
        self.assertIn("reset SKIPPED", self.msgs[-1])
        self.fresh()
        rec = self.go(Fake(budget=1000.0, hours=h, orders=o, events=[manual_ev(uk(27, 15, 0), 300, 1000)]), uk(28, 0, 50))
        self.assertEqual(rec["decision"]["action"], "eod_reset")    # dry run: rule as written, with a note
        self.assertIn("ignored in dry run", " ".join(rec["decision"]["reasons"]))

    def test_b4_live_holds_on_untrusted_state(self):
        h, o = day27()
        cases = (("missing", lambda: os.remove(self.store.path), True),
                 ("corrupt", lambda: self.store.path.write_text("{not json"), True),
                 ("volume", lambda: None, False))
        for name, breakit, vol in cases:
            with self.subTest(name=name):
                self.fresh(); breakit(); self.volume = vol
                before = self.store.path.read_text() if self.store.path.exists() else None
                f = Fake(hours=h, orders=o)
                rec = self.go(f, uk(27, 10, 50), live=True)
                self.assertNotIn("decision", rec); self.assertEqual(f.writes, []); self.assertEqual(f.data_calls, 0)
                self.assertIn("NO CHANGE - HOLD", self.msgs[-1])
                after = self.store.path.read_text() if self.store.path.exists() else None
                self.assertEqual(before, after)                     # nothing saved over the evidence

    def test_b4_new_state_allowed_explicitly_and_dry_run_warns(self):
        h, o = day27()
        os.remove(self.store.path)
        with mock.patch.dict(os.environ, {"SURF4_NEW_STATE_OK": "1"}):
            self.assertEqual(self.go(Fake(hours=h, orders=o), uk(27, 10, 50), live=True)["decision"]["action"], "raise")
        self.fresh(); self.store.path.write_text("{not json")
        rec = self.go(Fake(hours=h, orders=o), uk(27, 10, 50))
        self.assertEqual(rec["decision"]["action"], "raise")
        self.assertIn("WARNING (dry run continues)", " ".join(rec["warnings"]))

    def test_b5_first_live_run_drops_the_dry_run_path(self):
        h, o = day27()
        f = Fake(hours=h, orders=o)
        self.go(f, uk(27, 10, 50))                                  # dry: virtual 450, stack [300]
        f.micros, f.orders = 1_000_000_000, []                      # live budget $1,000; bad numbers from now on
        rec = self.go(f, uk(27, 11, 50), live=True)
        d = rec["decision"]
        self.assertEqual((d["action"], d["budget_after"]), ("cut", 500.0))           # not "undo" to the dry $300
        self.assertIn("first LIVE run", " ".join(rec["warnings"]))
        v = self.store.load()["v4"]
        self.assertEqual((v["virtual_budget"], v["last_mode"]), (None, "live"))
        rec = self.go(f, uk(27, 12, 50), live=True)                 # only the first live run clears
        self.assertEqual(rec["warnings"], [])

    def test_b7_fx_out_of_range_holds(self):
        h, o = day27()
        for rate in (1.27, 0.4):
            with self.subTest(rate=rate):
                self.fresh()
                rec = self.go(Fake(hours=h, orders=o, rate=rate), uk(27, 10, 50))
                self.assertEqual(rec["decision"]["action"], "hold_error")
                self.assertIn("outside 0.5-1", rec["decision"]["reason"])

    def test_b8_testing_spend_required_for_the_judged_hour(self):
        h, o = day27()
        f = Fake(hours=h, orders=o); f.testing = dict(h); f.testing[uk(27, 9)] = 0.0
        rec = self.go(f, uk(27, 10, 50))
        self.assertEqual(rec["decision"]["action"], "hold_error")
        self.assertIn("no Testing spend", rec["decision"]["reason"])
        self.fresh()
        f = Fake(hours=h, orders=o); f.fail["testing"] = 1
        self.assertEqual(self.go(f, uk(27, 10, 50))["decision"]["action"], "hold_error")
        self.fresh()
        rec = self.go(Fake(hours=h, orders=o), uk(27, 10, 50))
        self.assertEqual(rec["figures"]["judged_hour_testing_usd"], 10.0)

    def test_b9_footer_shows_24_00_for_the_end_of_day(self):
        h, o = day27(spend_per_hour=10.0, orders_at=())
        rec = self.go(Fake(hours=h, orders=o), uk(28, 0, 50))
        self.assertIn("27 Nov 00:00-24:00 UK", rec["foot"][0])
        self.fresh()
        rec = self.go(Fake(hours=h, orders=o), uk(27, 10, 50))
        self.assertIn("27 Nov 00:00-10:00 UK", rec["foot"][0])

    def test_r1_live_carry_cap_writes_the_limit(self):
        h, o = day27(spend_per_hour=1.0, orders_at=((8, 10), (9, 30), (10, 10), (10, 40)))
        f = Fake(hours=h, orders=o)
        cfg = Cfg4(max_carry_mult=2, safe_morning=0)
        self.go(f, uk(27, 10, 50), live=True, cfg=cfg); self.go(f, uk(27, 11, 50), live=True, cfg=cfg)   # 300->450->675
        rec = self.go(f, uk(28, 0, 50), live=True, cfg=cfg)
        self.assertEqual((rec["decision"]["action"], rec["decision"]["budget_after"]), ("eod_keep_capped", 600.0))
        self.assertEqual(f.writes[-1], 600_000_000)


class BacktestFixes(unittest.TestCase):
    """Verifier 1 (30 Nov): timing, whole orders, saturating curve, cap / carry scenarios."""
    def ds(self):
        return tiny_dataset(sales_hours=(8, 9, 10, 10, 11, 11, 12, 12))

    def test_consecutive_changes_each_apply_from_the_next_hour(self):
        data = backtest4.Data(self.ds())
        log, _, hourly = backtest4.simulate(data, [dt.date(2026, 11, 17)], SCHED, backtest4.budget_path([]), "B")
        ups = [(r["data_through_uk"], r["budget_after"]) for r in log if r["action"] == "raise"][:2]
        self.assertEqual(ups, [("17 Nov 10:00", 450.0), ("17 Nov 11:00", 675.0)])
        hb = {r["uk_hour"]: r["budget_usd"] for r in hourly}
        self.assertEqual((hb["10:00"], hb["11:00"], hb["12:00"]), (300.0, 450.0, 675.0))

    def test_legacy_timing_reproduces_the_first_build_bug(self):
        data = backtest4.Data(self.ds())
        log, _, hourly = backtest4.simulate(data, [dt.date(2026, 11, 17)], SCHED, backtest4.budget_path([]), "B",
                                            legacy_timing=True)
        ups = [(r["data_through_uk"], r["budget_after"]) for r in log if r["action"] == "raise"][:2]
        self.assertEqual(ups, [("17 Nov 10:00", 450.0), ("17 Nov 11:00", 675.0)])     # same decisions...
        hb = {r["uk_hour"]: r["budget_usd"] for r in hourly}
        self.assertEqual(hb["11:00"], 300.0)                                   # ...but the $450 hour was lost

    def test_whole_orders_only(self):
        self.assertEqual(backtest4.extra_orders(79.0, 40.0), 1.0)
        self.assertEqual(backtest4.extra_orders(39.9, 40.0), 0.0)
        self.assertEqual(backtest4.extra_orders(-50.0, 40.0), -1.0)           # removed spend: whole orders too
        self.assertAlmostEqual(backtest4.extra_orders(39.9, 40.0, "window_floor"), 0.9975)
        hrs = [(uk(17, h), 10.0, 10.0, 0.0, 0, 0.6) for h in range(7, 10)]     # three 0.6 fractions
        self.assertEqual(backtest4._fig(hrs, dt.date(2026, 11, 17), uk(17, 10), 0.8, uk(17, 7))["new_orders"], 1)
        hrs = [(uk(17, h), 10.0, 10.0, 0.0, 0, 0.0) for h in range(7, 10)]     # the same hours, whole orders
        self.assertEqual(backtest4._fig(hrs, dt.date(2026, 11, 17), uk(17, 10), 0.8, uk(17, 7))["new_orders"], 0)

    def test_saturating_curve(self):
        self.assertAlmostEqual(backtest4.sat_curve(1123), 1123 ** 0.88)
        self.assertLess(backtest4.sat_curve(4000) / backtest4.sat_curve(2000), 2 ** 0.36)
        data = backtest4.Data(tiny_dataset(spend=500.0))                       # GBP 400/h observed: above the cap
        path = backtest4.budget_path([["2026-11-16 00:00:00", 300.0, 600.0, "API"]])
        _, _, hourly = backtest4.simulate(data, [dt.date(2026, 11, 17)], SCHED, path, "B", flat=True,
                                          spend_curve="saturating")
        h8 = [r for r in hourly if r["uk_hour"] == "08:00"][0]
        self.assertAlmostEqual(h8["testing_gbp"], round(500 * 0.8 * backtest4.sat_curve(300) / backtest4.sat_curve(600), 2),
                               places=2)

    def test_marginals_and_cap_scenarios(self):
        self.assertEqual((backtest4.marginal_of("B"), backtest4.marginal_of("C"), backtest4.marginal_of("1.6")), (1.9, 1.3, 1.6))
        self.assertIsNone(backtest4.marginal_of("A"))
        data = backtest4.Data(self.ds())
        log, pd, _ = backtest4.simulate(data, [dt.date(2026, 11, 17)], SCHED, backtest4.budget_path([]), "1.9",
                                        cfg=Cfg4(max_budget=450, safe_morning=0))
        self.assertEqual(max(r["budget_after"] for r in log), 450.0)
        self.assertIn("hold_cap", [r["action"] for r in log])
        with tempfile.TemporaryDirectory() as d:
            res = backtest4.run(self.ds(), ROWS, [], d, dt.date(2026, 11, 17), dt.date(2026, 11, 18))
            sc = {(r["scenario"], r["marginal"]) for r in res["cap_scenarios"]}
            for m in ("1.3", "1.6", "1.9"):
                for name in ("flat $300", "no cap", "max $1,200", "max $2,400", "carry <= 2x"):
                    self.assertIn((name, m), sc)
            self.assertEqual({(r["rules"], r["model"]) for r in res["ruleset_compare"]},
                             {(r, m) for r in ("old v4", "safe morning") for m in ("A", "B", "1.6", "1.3")})
            self.assertTrue(os.path.exists(os.path.join(d, "ruleset_compare_days.csv")))


# ============================================================================================ safe morning (30 Nov 2026)
def nov30(h, m=0):
    return uk(30, h, m)


def dec1(h, m=0):
    return uk(1, h, m, month=12)


def walk(cfg, st, steps, budget=300.0):
    """steps: [(uk_hour, blended, spend_gbp, new_orders)] on 30 Nov -> (decisions, state, budget)."""
    out = []
    for h, b, sp, n in steps:
        d, st = decide_check(cfg, snap(b, spend=sp, orders=n, budget=budget, c=nov30(h)), st)
        out.append(d); budget = d["budget_after"]
    return out, st, budget


class SafeMorningConfig(unittest.TestCase):
    def test_defaults_and_env(self):
        self.assertEqual((N.safe_morning, N.morning_end_uk, N.min_cut_spend_gbp, N.base, N.gate_spend_gbp, N.max_budget),
                         (1, 12, 60.0, 300.0, 25.0, 0.0))
        c = Cfg4.from_env({"SURF4_MORNING_END_UK": "11", "SURF4_MIN_CUT_SPEND_GBP": "80", "SURF4_SAFE_MORNING": "1"})
        self.assertEqual((c.morning_end_uk, c.min_cut_spend_gbp, c.cut_gate_gbp()), (11, 80.0, 80.0))
        self.assertEqual((N.cut_gate_gbp(), C.cut_gate_gbp()), (60.0, 25.0))
        self.assertEqual(Cfg4(gate_spend_gbp=90).cut_gate_gbp(), 90.0)     # the larger gate wins
        for k, v in (("SURF4_SAFE_MORNING", "2"), ("SURF4_MORNING_END_UK", "0"), ("SURF4_MORNING_END_UK", "24"),
                     ("SURF4_MIN_CUT_SPEND_GBP", "-1")):
            with self.assertRaises(ValueError, msg=k):
                Cfg4.from_env({k: v})

    def test_phase_boundaries(self):
        self.assertEqual([N.phase(nov30(h)) for h in (8, 11, 12, 13, 23)], ["morning", "morning", "noon", "day", "day"])
        self.assertEqual(N.phase(uk(15, 12, month=7)), "noon")             # BST: still 12:00 UK
        self.assertEqual(C.phase(nov30(8)), "day")                         # old rules: no morning


class SafeMorningPure(unittest.TestCase):
    def test_a_carry_empty_morning_then_restore_then_evening_undo(self):
        st = dict(new_day_state(), carry=1013.0)
        steps = [(8, 0.0, 12.6, 0), (9, 0.0, 29.9, 0), (10, 0.0, 48.2, 0), (11, 0.0, 67.9, 0), (12, 0.0, 83.1, 0)]
        ds, st, b = walk(N, st, steps)
        self.assertEqual([d["action"] for d in ds], ["hold_morning"] * 5)          # no cut all morning, even at GBP 83
        self.assertEqual([d["budget_after"] for d in ds], [300.0] * 5)
        self.assertEqual((st["cuts"], st["undos"], st["wait"], st["restore_done"]), (0, 0, 0, False))
        ds, st, b = walk(N, st, [(13, 1.23, 102.0, 3)], b)                         # afternoon, bad, at $300: nothing lower
        self.assertEqual((ds[0]["action"], b, st["wait"]), ("hold_floor", 300.0, 0))
        ds, st, b = walk(N, st, [(15, 2.24, 125.7, 6)], b)                         # raise rule met -> restore
        d = ds[0]
        self.assertEqual((d["action"], d["budget_before"], d["budget_after"], d["stack"]), ("restore", 300.0, 1013.0, [300.0]))
        self.assertEqual((st["raises"], st["restore_done"], st["last_raise_cutoff"]), (1, True, nov30(15).isoformat()))
        ds, st, b = walk(N, st, [(16, 2.19, 160.0, 1)], b)                         # 1 new order: hold
        self.assertEqual((ds[0]["action"], b), ("hold", 1013.0))
        ds, st, b = walk(N, st, [(19, 1.80, 200.0, 0)], b)                         # evening drop -> undo to 300, wait
        self.assertEqual((ds[0]["action"], b, st["stack"], st["wait"]), ("undo", 300.0, [], 1))
        ds, st, b = walk(N, st, [(20, 2.3, 220.0, 3), (21, 2.3, 230.0, 3)], b)
        self.assertEqual([d["action"] for d in ds], ["hold_wait", "raise"])        # waited, then x1.5 - no 2nd restore
        self.assertEqual(b, 450.0)

    def test_b_strong_morning_raise_then_noon_restore(self):
        st = dict(new_day_state(), carry=1013.0)
        ds, st, b = walk(N, st, [(8, 0.0, 10.0, 0), (9, 2.5, 30.0, 3), (10, 1.5, 45.0, 0), (11, 1.9, 60.0, 0)])
        self.assertEqual([d["action"] for d in ds], ["hold_morning", "raise", "hold_morning", "hold"])
        self.assertEqual((b, st["stack"], st["restore_done"]), (450.0, [300.0], False))   # x1.5 in the morning, no restore
        ds, st, b = walk(N, st, [(12, 2.3, 80.0, 2)], b)                           # 12:00 good -> restore (1013 > 450)
        self.assertEqual((ds[0]["action"], b, st["stack"]), ("restore", 1013.0, [300.0, 450.0]))
        ds, st, b = walk(N, st, [(13, 1.7, 100.0, 0)], b)                          # undo goes back to 450
        self.assertEqual((ds[0]["action"], b, st["wait"]), ("undo", 450.0, 1))

    def test_noon_bad_is_still_morning_for_cuts(self):
        st = dict(new_day_state(), stack=[300.0])
        ds, st, b = walk(N, st, [(12, 1.2, 100.0, 0), (13, 1.2, 110.0, 0)], 450.0)
        self.assertEqual([d["action"] for d in ds], ["hold_morning", "undo"]); self.assertEqual(b, 300.0)

    def test_carry_not_above_budget_is_a_normal_raise_and_uses_up_the_restore(self):
        st = dict(new_day_state(), carry=400.0)
        ds, st, b = walk(N, st, [(9, 2.5, 30.0, 3), (13, 2.5, 80.0, 2), (15, 1.7, 100.0, 0), (19, 1.0, 150.0, 0),
                                 (20, 2.5, 200.0, 5), (21, 2.5, 220.0, 5)])
        self.assertEqual([d["action"] for d in ds], ["raise", "raise", "undo", "undo", "hold_wait", "raise"])
        self.assertEqual([d["budget_after"] for d in ds], [450.0, 675.0, 450.0, 300.0, 300.0, 450.0])   # never "restore"

    def test_no_carry_means_normal_raise(self):
        ds, st, b = walk(N, new_day_state(), [(15, 2.24, 125.0, 6)])
        self.assertEqual((ds[0]["action"], b, st["restore_done"]), ("raise", 450.0, True))

    def test_restore_waits_for_the_raise_rule(self):
        st = dict(new_day_state(), carry=1013.0, stack=[300.0], wait=1)
        ds, st, b = walk(N, st, [(13, 2.5, 80.0, 3), (15, 2.5, 90.0, 1), (16, 2.5, 100.0, 3)], 450.0)
        self.assertEqual([d["action"] for d in ds], ["hold_wait", "hold", "restore"])  # wait, < 2 orders, then restore
        self.assertEqual(b, 1013.0)

    def test_restore_respects_the_cap(self):
        c = Cfg4(max_budget=800)
        ds, st, b = walk(c, dict(new_day_state(), carry=1013.0), [(15, 2.5, 90.0, 3)])
        self.assertEqual((ds[0]["action"], b), ("restore", 800.0))
        self.assertIn("SURF4_MAX_BUDGET", ds[0]["reason"])

    def test_d_cut_gate_60(self):
        ds, st, b = walk(N, dict(new_day_state(), stack=[300.0]), [(13, 1.2, 40.0, 0), (14, 1.2, 70.0, 0)], 450.0)
        self.assertEqual([d["action"] for d in ds], ["hold_gate", "undo"]); self.assertEqual(b, 300.0)
        self.assertIn("£60", ds[0]["reason"])
        ds, st, b = walk(N, new_day_state(), [(13, 1.2, 40.0, 0), (14, 1.2, 70.0, 0)], 1000.0)   # no raise: cut 50%
        self.assertEqual([d["action"] for d in ds], ["hold_gate", "cut"]); self.assertEqual(b, 500.0)
        ds, _, _ = walk(Cfg4(min_cut_spend_gbp=80), new_day_state(), [(14, 1.2, 70.0, 0)], 1000.0)
        self.assertEqual(ds[0]["action"], "hold_gate")

    def test_morning_raise_needs_no_spend_gate(self):                 # the GBP 25 gate never applied to raises
        ds, _, b = walk(N, new_day_state(), [(8, 3.0, 10.0, 2)])
        self.assertEqual((ds[0]["action"], b), ("raise", 450.0))

    def test_c_bad_day_resets_and_leaves_no_carry(self):
        ds, st, b = walk(N, new_day_state(), [(h, 1.0, 20.0 * (h - 7), 0) for h in (8, 9, 10, 11, 12, 13, 15, 16, 19, 23)])
        self.assertTrue(all(d["budget_after"] == 300.0 for d in ds))
        self.assertEqual([d["action"] for d in ds[:5]], ["hold_morning"] * 5)
        self.assertEqual({d["action"] for d in ds[5:]}, {"hold_floor"})
        e = decide_eod(N, dt.date(2026, 11, 30), Snap4(cutoff=dec1(0), budget=b, spend_gbp=300.0, sales_gbp=300.0,
                                                       blended=1.0), False)
        self.assertEqual((e["action"], e["budget_after"], e["carry"]), ("eod_reset", 300.0, None))

    def test_eod_keep_sets_base_and_carries(self):
        s = Snap4(cutoff=dec1(0), budget=1013.0, spend_gbp=300.0, sales_gbp=600.0, blended=2.0)
        e = decide_eod(N, dt.date(2026, 11, 30), s, False)
        self.assertEqual((e["action"], e["budget_before"], e["budget_after"], e["carry"]), ("eod_keep", 1013.0, 300.0, 1013.0))
        e = decide_eod(Cfg4(max_carry_mult=2), dt.date(2026, 11, 30), s, False, start_budget=300.0)
        self.assertEqual((e["action"], e["budget_after"], e["carry"]), ("eod_keep_capped", 300.0, 600.0))
        e = decide_eod(C, dt.date(2026, 11, 30), s, False)                       # old rules unchanged
        self.assertEqual((e["action"], e["budget_after"], "carry" in e), ("eod_keep", 1013.0, False))

    def test_e_old_day_state_without_carry_keys(self):
        old = {"cuts": 5, "evals": [nov30(h).isoformat() for h in (8, 9, 10, 11, 12, 13, 15, 16)],
               "last_raise_cutoff": nov30(16).isoformat(), "manual_at": None, "raises": 1, "stack": [327.0],
               "start_budget": 1013.0, "undos": 0, "wait": 0}                      # = the live 30 Nov 16:53 state
        d, st = decide_check(N, snap(1.7, spend=200.0, orders=0, budget=491.0, c=nov30(19)), old)
        self.assertEqual((d["action"], d["budget_after"], st["carry"], st["restore_done"]), ("undo", 327.0, None, False))
        d, st = decide_check(N, snap(2.5, spend=200.0, orders=3, budget=491.0, c=nov30(19)), old)
        self.assertEqual((d["action"], d["budget_after"]), ("raise", 737.0))

    def test_manual_change_drops_the_carry(self):
        ds, _ = rules4.apply_manual(dict(new_day_state(), carry=1013.0), dt.date(2026, 11, 30),
                             [(nov30(10), 300.0, 500.0, "WEB")])
        self.assertIsNone(ds["carry"])


LIVE_30NOV = {"cuts": 5, "evals": ["2026-11-30T08:00:00+00:00", "2026-11-30T09:00:00+00:00", "2026-11-30T10:00:00+00:00",
                                   "2026-11-30T11:00:00+00:00", "2026-11-30T12:00:00+00:00", "2026-11-30T13:00:00+00:00",
                                   "2026-11-30T15:00:00+00:00", "2026-11-30T16:00:00+00:00"],
              "last_raise_cutoff": "2026-11-30T16:00:00+00:00", "manual_at": None, "raises": 1, "stack": [327.0],
              "start_budget": 1013.0, "undos": 0, "wait": 0}


class SafeMorningRun(RunV4):
    def live_like_state(self):
        """The state file as the Railway volume holds it on 30 Nov 2026 ~18:00 UTC (no carry fields anywhere)."""
        st = self.store.load()
        st["v4"] = {"virtual_budget": 491.0, "last_mode": "dry", "rows": [],
                    "days": {"2026-11-29": {"stack": [300.0, 450.0, 675.0], "evals": [], "raises": 3, "undos": 0,
                                            "cuts": 0, "wait": 0, "last_raise_cutoff": "2026-11-29T23:00:00+00:00",
                                            "manual_at": None, "start_budget": 300.0},
                             "2026-11-30": json.loads(json.dumps(LIVE_30NOV))},
                    "eod": {"2026-11-29": {"action": "eod_keep", "at": "2026-11-30T00:50:42.124374+00:00",
                                           "blended": 3.2831, "budget_after": 1013.0, "budget_before": 1013.0}}}
        self.store.save(st)

    def data(self):
        hours = {nov30(h): 5.0 for h in range(7, 24)}
        hours.update({dec1(h): 5.0 for h in range(7, 24)})
        orders = [node(f"#A{i}", nov30(h, 10), total=30.0, lines=((30, 0),)) for i, h in enumerate((8, 9, 10, 11, 13, 14))]
        orders += [node("#B1", nov30(17, 10), total=30.0, lines=((30, 0),)), node("#B2", nov30(18, 10), total=30.0,
                                                                                  lines=((30, 0),))]
        orders += [node(f"#C{i}", dec1(h, 10), total=30.0, lines=((30, 0),)) for i, h in enumerate((13, 13, 14))]
        return hours, orders

    def test_e_migration_then_eod_carry_then_restore_dry_run(self):
        self.live_like_state()
        h, o = self.data()
        f = Fake(budget=300.0, hours=h, orders=o)
        rec = self.go(f, nov30(19, 50), cfg=N)          # first run on the new code: today's old-format state
        d = rec["decision"]                              # GBP 48 spend, GBP 240 sales, 2 new since 16:00 -> raise
        self.assertEqual((d["action"], d["budget_before"], d["budget_after"]), ("raise", 491.0, 737.0))
        ds = self.store.load()["v4"]["days"]["2026-11-30"]
        self.assertEqual((ds["carry"], ds["restore_done"], ds["stack"], ds["cuts"]), (None, True, [327.0, 491.0], 5))
        self.assertEqual(f.writes, [])
        rec = self.go(f, dec1(0, 50), cfg=N)            # end of day: 240 / 68 -> keep: carry 737, start at 300
        d = rec["decision"]
        self.assertEqual((d["action"], d["budget_before"], d["budget_after"], d["carry"]), ("eod_keep", 737.0, 300.0, 737.0))
        v = self.store.load()["v4"]
        self.assertEqual((v["virtual_budget"], v["eod"]["2026-11-30"]["carry"]), (300.0, 737.0))
        self.assertIn("carry $737", " ".join(rec["foot"]))
        rec = self.go(f, dec1(8, 50), cfg=N)            # 1 Dec morning: no sales -> safe hold at 300
        self.assertEqual((rec["decision"]["action"], rec["decision"]["budget_after"]), ("hold_morning", 300.0))
        self.assertEqual(self.store.load()["v4"]["days"]["2026-12-01"]["carry"], 737.0)
        rec = self.go(f, dec1(15, 50), cfg=N)           # 3 orders, GBP 90 / GBP 32 -> restore 737
        d = rec["decision"]
        self.assertEqual((d["action"], d["budget_before"], d["budget_after"]), ("restore", 300.0, 737.0))
        self.assertEqual(self.store.load()["v4"]["virtual_budget"], 737.0); self.assertEqual(f.writes, [])
        self.assertIn("RESTORE", self.msgs[-1])

    def test_old_eod_record_gives_no_carry(self):
        self.live_like_state()
        st = self.store.load(); del st["v4"]["days"]["2026-11-30"]; self.store.save(st)   # a fresh day after an old keep
        h, o = self.data()
        rec = self.go(Fake(hours=h, orders=o), nov30(13, 50), cfg=N)
        self.assertIsNone(self.store.load()["v4"]["days"]["2026-11-30"]["carry"])
        self.assertEqual(rec["decision"]["action"], "raise")                     # x1.5 of 491, not a restore

    def test_live_eod_keep_writes_the_base(self):
        h, o = day27(spend_per_hour=1.0, orders_at=((8, 10), (20, 0)))
        f = Fake(budget=675.0, hours=h, orders=o)
        rec = self.go(f, uk(28, 0, 50), live=True, cfg=N)
        self.assertEqual((rec["decision"]["action"], f.writes), ("eod_keep", [300_000_000]))
        self.assertEqual(self.store.load()["v4"]["eod"]["2026-11-27"]["carry"], 675.0)

    def test_live_eod_keep_write_failure_is_retried(self):
        h, o = day27(spend_per_hour=1.0, orders_at=((8, 10), (20, 0)))
        f = Fake(budget=675.0, hours=h, orders=o); f.fail["write"] = 1
        self.assertEqual(self.go(f, uk(28, 0, 50), live=True, cfg=N)["decision"]["action"], "write_failed")
        self.assertNotIn("2026-11-27", self.store.load()["v4"]["eod"])
        del f.fail["write"]
        rec = self.go(f, uk(28, 1, 20), live=True, cfg=N)
        self.assertEqual((rec["decision"]["action"], f.writes), ("eod_keep", [300_000_000]))

    def test_c_bad_day_run_resets_and_next_day_has_no_carry(self):
        h, o = day27(spend_per_hour=10.0, orders_at=())
        h.update({uk(28, k): 5.0 for k in range(7, 24)})
        o = [node("#X1", uk(28, 13, 10)), node("#X2", uk(28, 14, 10)), node("#X3", uk(28, 14, 20))]
        f = Fake(budget=300.0, hours=h, orders=o)
        self.assertEqual(self.go(f, uk(27, 10, 50), cfg=N)["decision"]["action"], "hold_morning")
        self.assertEqual(self.go(f, uk(27, 13, 50), cfg=N)["decision"]["action"], "hold_gate")    # GBP 48 < 60
        self.assertEqual(self.go(f, uk(27, 16, 50), cfg=N)["decision"]["action"], "hold_floor")   # GBP 72, at $300
        rec = self.go(f, uk(28, 0, 50), cfg=N)
        self.assertEqual((rec["decision"]["action"], rec["decision"]["carry"]), ("eod_reset", None))
        self.assertNotIn("carry", self.store.load()["v4"]["eod"]["2026-11-27"])
        rec = self.go(f, uk(28, 15, 50), cfg=N)                                   # GBP 120 sales / GBP 32 -> x1.5 only
        self.assertEqual((rec["decision"]["action"], rec["decision"]["budget_after"]), ("raise", 450.0))
        self.assertIsNone(self.store.load()["v4"]["days"]["2026-11-28"]["carry"])


class SafeMorningBacktest(unittest.TestCase):
    def test_carry_flows_to_the_next_day(self):
        ds = tiny_dataset()
        data = backtest4.Data(ds)
        log, pd, _ = backtest4.simulate(data, [dt.date(2026, 11, 17), dt.date(2026, 11, 18)], SCHED,
                                        backtest4.budget_path([]), "1.9", cfg=N)
        self.assertEqual(pd[0]["next_day_start"], 300.0)
        self.assertEqual(pd[1]["carry_in"], pd[0]["next_carry"])
        self.assertTrue(all(r["action"] not in ("undo", "cut") or r["data_through_uk"][-5:] > "12:00" for r in log))
        log0, pd0, _ = backtest4.simulate(data, [dt.date(2026, 11, 17), dt.date(2026, 11, 18)], SCHED,
                                          backtest4.budget_path([]), "1.9", cfg=C)
        self.assertIsNone(pd0[1]["carry_in"])


# ============================================================================================ double rule (1 Dec 2026)
class DoubleRule(unittest.TestCase):
    def setUp(self):
        self.cfg = Cfg4()

    def test_double_once_at_3_and_100_usd_without_new_orders(self):
        st = rules4.new_day_state(); st["restore_done"] = True
        d, st = rules4.decide_check(self.cfg, snap(3.2, spend=80.0, orders=0, budget=300.0, c=uk(1, 15), spend_usd=104.0), st)
        self.assertEqual(d["action"], "double"); self.assertEqual(d["budget_after"], 600.0)
        self.assertTrue(st["double_done"]); self.assertEqual(st["stack"][-1], 300.0)
        # next hour, still >= 3 with spend: normal x1.5 rules (needs 2 new orders)
        d2, st = rules4.decide_check(self.cfg, snap(3.5, spend=150.0, orders=0, budget=600.0, c=uk(1, 16), spend_usd=196.0), st)
        self.assertEqual(d2["action"], "hold")
        d3, st = rules4.decide_check(self.cfg, snap(3.5, spend=200.0, orders=2, budget=600.0, c=uk(1, 19), spend_usd=260.0), st)
        self.assertEqual(d3["action"], "raise"); self.assertEqual(d3["budget_after"], 900.0)

    def test_no_double_under_100_usd_or_under_3(self):
        st = rules4.new_day_state(); st["restore_done"] = True
        d, _ = rules4.decide_check(self.cfg, snap(3.5, spend=60.0, orders=0, budget=300.0, c=uk(1, 15), spend_usd=78.0), st)
        self.assertNotEqual(d["action"], "double")
        d, _ = rules4.decide_check(self.cfg, snap(2.9, spend=90.0, orders=0, budget=300.0, c=uk(1, 15), spend_usd=117.0), st)
        self.assertNotEqual(d["action"], "double")
        d, _ = rules4.decide_check(self.cfg, snap(3.5, spend=90.0, orders=2, budget=300.0, c=uk(1, 15)), st)
        self.assertEqual(d["action"], "raise")   # spend_usd unknown -> no double, normal raise

    def test_undo_after_double_goes_back(self):
        st = rules4.new_day_state(); st["restore_done"] = True
        d, st = rules4.decide_check(self.cfg, snap(3.1, spend=80.0, orders=0, budget=300.0, c=uk(1, 15), spend_usd=104.0), st)
        d, st = rules4.decide_check(self.cfg, snap(1.5, spend=200.0, orders=0, budget=600.0, c=uk(1, 19), spend_usd=260.0), st)
        self.assertEqual(d["action"], "undo"); self.assertEqual(d["budget_after"], 300.0)

    def test_double_off_with_zero(self):
        cfg = Cfg4(double_roas=0.0); st = rules4.new_day_state(); st["restore_done"] = True
        d, _ = rules4.decide_check(cfg, snap(3.5, spend=90.0, orders=0, budget=300.0, c=uk(1, 15), spend_usd=117.0), st)
        self.assertEqual(d["action"], "hold")
