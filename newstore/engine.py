#!/usr/bin/env python3
# newstore/engine.py - the new-store auto-kill run (gwvmrw-vm + Google Ads 778). DRY by default.
#
#   python -m newstore.engine                     # dry run: reads live data, prints what each rule WOULD do
#   python -m newstore.engine --json out.json     # ... and saves the full plan
#   NS_LIVE=1 python -m newstore.engine --live    # writes tags / labels / drafts (both switches needed)
#
# Credentials (env or _secrets_local.py, never in this repo): GOOGLE_CLIENT_ID, GOOGLE_CLIENT_SECRET, GOOGLE_REFRESH_TOKEN,
# GOOGLE_DEVELOPER_TOKEN, NS_SHOPIFY_CLIENT_ID, NS_SHOPIFY_CLIENT_SECRET (an app installed on gwvmrw-vm).
# Schedule: config.SCHEDULE_MINUTES (30) -> Railway cron config.RAILWAY_CRON. Google Ads ops per run: 3.
import argparse
import datetime
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from creds import cred                                    # noqa: E402  (env first, then _secrets_local.py)

from . import actions, config as C, data, notify, rules   # noqa: E402

EXAMPLES = 10


def testing_serves(ads):
    """Single-campaign mode: does the Testing listing filter serve the w_campaign / lc_campaign labels?
    -> ({label: True/False/None}, note). Any read problem = None for both (= label writes skipped, tags still written)."""
    try:
        nodes = data.fetch_testing_tree(ads)
    except Exception as ex:                      # noqa: BLE001
        return {C.WINNER_TAG: None, C.LC_TAG: None}, f'Testing filter read failed ({type(ex).__name__}) - label writes skipped'
    served = {v: data.label_served(nodes, v) for v in (C.WINNER_TAG, C.LC_TAG)}
    return served, f'Testing AG {C.TESTING_AG_ID} filter serves: ' + ', '.join(f'{k}={v}' for k, v in served.items())


def single_mode_warnings(products, served, lc_status, decisions):
    """Single mode: what in the Google setup would hurt products right now (pure; printed + sent to Telegram)."""
    out = []
    n_w = sum(1 for p in products if p.status == 'ACTIVE' and C.WINNER_TAG in p.tags and C.LC_TAG not in p.tags)
    n_lc = sum(1 for p in products if p.status == 'ACTIVE' and C.LC_TAG in p.tags)
    n_dem = sum(1 for d in decisions if d.rule in ('weak_seller', 'zombie'))
    if n_w and served.get(C.WINNER_TAG) is not True:
        out.append(f'{n_w} active winners carry {C.WINNER_TAG} but the Testing filter does not serve it '
                   f'({served.get(C.WINNER_TAG)}) - they get NO impressions until Testing includes {C.WINNER_TAG}')
    if C.LC_MODE == 'campaign':
        if served.get(C.LC_TAG) is True:
            out.append(f'Testing also serves {C.LC_TAG}: Last Chance products would be in Testing AND Last Chance')
        if (n_lc or n_dem) and lc_status != 'ENABLED':
            out.append(f'Last Chance campaign {C.LC_CAMPAIGN_ID} is {lc_status}: {n_lc} Last Chance products get NO '
                       f'impressions; {n_dem} demotions HELD this run (not written) - enable the Last Chance campaign')
    elif C.LC_MODE == 'in_testing' and n_lc and served.get(C.LC_TAG) is not True:
        out.append(f'{n_lc} products carry {C.LC_TAG} but the Testing filter does not serve it')
    return out


def product_table(products, sales, revenue, spend, decisions, run):
    """One row per active product that has spend, a sale, a decision or a winner/LC tag (dry-run table)."""
    dec = {d.pid: d for d in decisions}
    rows = []
    for p in products:
        if p.status != 'ACTIVE':
            continue
        s = [d for d in sales.get(p.pid, ()) if d <= run]
        sp = sum(v for d, v in spend.get(p.pid, {}).items() if d <= run)
        d = dec.get(p.pid)
        tagged = C.WINNER_TAG in p.tags or C.LC_TAG in p.tags
        if not (s or sp > 0 or d or tagged):
            continue
        rev = revenue.get(p.pid, 0.0)
        cls = rules.role(p, s)
        head = ''
        if cls == 'winner' and p.price > 0:              # rule 3c headroom: price/2 - spend since the winner anchor
            anchor = rules.winners_anchor(p, s)[0]
            since = rules.spend_between(spend.get(p.pid, {}), anchor + datetime.timedelta(days=1), run)
            head = round(p.price / C.WEAK_PRICE_DIV - since, 2)
        rows.append({'pid': p.pid, 'handle': p.handle, 'price': p.price, 'tag': ('lc_campaign' if C.LC_TAG in p.tags else
                     'w_campaign' if C.WINNER_TAG in p.tags else ''), 'sales': len(s), 'last_sale': max(s).isoformat() if s else '',
                     'revenue': round(rev, 2), 'spend': round(sp, 2), 'roas': round(rev / sp, 2) if sp > 0 else None,
                     'class': cls, 'spend_since_anchor_headroom_to_lc': head,
                     'decision': d.rule if d else 'keep', 'action': d.action if d else '', 'reason': d.reason if d else ''})
    order = {'winner': 0, 'last_chance': 1, 'testing': 2}
    rows.sort(key=lambda r: (order[r['class']], r['decision'] == 'keep', -r['spend']))
    return rows


def run(run_date=None, live=False, json_out=None, fx_raw=None, table_out=None):
    now_uk = datetime.datetime.now(data.UK)
    run_date = run_date or now_uk.date()
    live = live and C.LIVE
    print(f"== new-store engine == {run_date} | store {C.SHOPIFY_STORE} | Ads {C.GOOGLE_CUSTOMER_ID} | "
          f"{'LIVE' if live else 'DRY RUN (nothing written)'} | every {C.SCHEDULE_MINUTES} min")
    if C.SINGLE_CAMPAIGN:
        print(f"   SINGLE-TESTING mode: winners stay in Testing (Winners campaign ignored) | winner = >= 1 eligible sale since "
              f"{C.CUTOVER} | metrics: test+winner = Testing {C.TESTING_CAMPAIGN_ID}, Last Chance = "
              f"{C.class_campaigns('last_chance')} | LC mode: {C.LC_MODE}")
    else:
        print(f"   campaigns counted: {C.campaign_ids()} | routing: tag + custom_label_1 metafield -> feed label -> "
              f"Winners/Last Chance listing filters (no listing-tree item moves)")
    print(f"   new-setup sales only: processed >= {C.CUTOVER}, old-order copies ignored | zombie clock: "
          f"{'from Winners launch ' + C.WINNERS_LAUNCH_DATE if C.WINNERS_LAUNCH_DATE else 'OFF (Winners never enabled)'}")
    ads = data.Ads(cred)
    data.check_account(ads)
    spend, clicks, sinfo = data.fetch_spend(ads, run_date, fx_raw)
    print(f"   spend: {sinfo['rows']} product-day rows, USD {sinfo['usd_total']:.2f} total, "
          f"1 USD = {C.STORE_CURRENCY} {sinfo['fx_latest']:.4f} ({'ECB' if C.STORE_CURRENCY != C.ACCOUNT_CURRENCY else 'same currency'}) | Google Ads ops this run: {ads.run_ops}")
    by_campaign = sinfo.pop('by_campaign', None)
    print(f"   spend by campaign (USD): {sinfo['usd_by_campaign']}")
    served, tree_note = (testing_serves(ads) if C.SINGLE_CAMPAIGN else ({}, ''))
    lc_status = None
    if C.SINGLE_CAMPAIGN and C.LC_MODE == 'campaign':
        try:
            lc_status = data.campaign_status(ads, C.LC_CAMPAIGN_ID)
        except Exception as ex:                  # noqa: BLE001
            lc_status = f'UNKNOWN ({type(ex).__name__})'
        tree_note += f' | Last Chance campaign {C.LC_CAMPAIGN_ID}: {lc_status}'
    if tree_note:
        print('   ' + tree_note)
    shop = data.Shop(cred)
    data.check_shop(shop)
    products = data.fetch_products(shop)
    orders = data.fetch_orders(shop)
    sales = data.sales_by_product(orders)
    n_sales = sum(len(v) for v in sales.values())
    excl = sum(1 for o in orders if data.is_excluded_order(o))
    copies = sum(1 for o in orders if data.is_old_store_copy(o))
    credit = [(o['name'], data.credit_reason(o)) for o in orders if not data.is_old_store_copy(o) and data.credit_reason(o)]
    print(f"   shopify: {len(products)} active products | {len(orders)} orders processed since {C.ORDERS_SINCE} "
          f"({excl} cancelled/test, {copies} old-store copies, {len(credit)} store-credit - ignored) | NEW-setup sales: {n_sales} on {len(sales)} products")
    for name, why in credit:
        print(f"   store-credit order ignored: {name} ({why})")
    if not products or not orders:
        raise RuntimeError('products or orders pull returned 0 - data glitch, nothing judged')
    roles = {r: sum(1 for p in products if rules.role(p, [d for d in sales.get(p.pid, ()) if d <= run_date]) == r)
             for r in ('testing', 'winner', 'last_chance')}
    print(f"   roles: {roles}")
    mism, warnings = {}, []
    if C.SINGLE_CAMPAIGN:
        spend, clicks = data.compose_by_class(products, sales, by_campaign or {}, run_date, rules.role)
        mism = rules.label_mismatches(products, sales, run_date)
        print(f"   w_campaign tag vs sales: {len(mism['tag_without_sale'])} tagged without a sale (judged as TEST products), "
              f"{len(mism['sale_without_tag'])} sold without the tag (first_sale tags them)")

    decisions = rules.evaluate(products, sales, spend, clicks, run_date)
    if C.SINGLE_CAMPAIGN:
        warnings = single_mode_warnings(products, served, lc_status, decisions)
        for w in warnings:
            print('   !! ' + w)
    allowed, blocked = rules.apply_caps(decisions)
    allowed, held = rules.hold_demotions(allowed, lc_status)
    if held:
        print(f"   !! {len(held)} demotion(s) HELD: Last Chance campaign {C.LC_CAMPAIGN_ID} is {lc_status} - nothing moved: "
              + ', '.join(d.handle[:40] for d in held[:10]))
    by_pid = {p.pid: p for p in products}
    report = {'run_date': run_date.isoformat(), 'live': live, 'store': C.SHOPIFY_STORE, 'account': C.GOOGLE_CUSTOMER_ID,
              'campaigns': C.campaign_ids(), 'spend': sinfo, 'roles': roles, 'google_ops_this_run': ads.run_ops,
              'single_campaign': C.SINGLE_CAMPAIGN, 'lc_mode': C.LC_MODE, 'testing_serves': served, 'lc_status': lc_status,
              'label_mismatches': mism, 'warnings': warnings,
              'held_demotions': [{'handle': d.handle, 'pid': d.pid, 'rule': d.rule, 'reason': d.reason} for d in held],
              'rules': {}}
    for r in rules.RULES:
        ds = [d for d in decisions if d.rule == r]
        report['rules'][r] = {'action': rules.ACTION[r], 'count': len(ds), 'cap': C.CAPS[r],
                              'blocked_by_cap': r in blocked,
                              'examples': [{'handle': d.handle, 'pid': d.pid, 'reason': d.reason} for d in ds[:EXAMPLES]],
                              'all': [{'handle': d.handle, 'pid': d.pid, 'reason': d.reason, **d.detail} for d in ds]}
        flag = f'  !! {len(ds)} > cap {C.CAPS[r]}: NONE written this run' if r in blocked else ''
        print(f"\n-- {r} -> {rules.ACTION[r]}: {len(ds)}{flag}")
        for d in ds[:EXAMPLES]:
            print(f"     {d.handle[:70]} | {d.reason}")
    results = {}
    if live:
        for d in allowed:
            results[d.pid] = actions.apply(shop, d, by_pid[d.pid], run_date, served)
            print(f"   write {d.rule} {d.handle[:50]} -> {results[d.pid]}")
    elif C.SINGLE_CAMPAIGN and allowed:
        print('\n-- dry run: writes this run WOULD make (nothing written)')
        for d in allowed:
            lab = {'first_sale': C.WINNER_TAG, 'lc_return': C.WINNER_TAG}.get(d.rule)
            if d.rule in ('weak_seller', 'zombie') and C.LC_MODE != 'draft':
                lab = C.LC_TAG
            print(f"   {d.rule:12} {d.handle[:50]:50} -> {d.action}" + (f" | {actions.label_note(lab, served)}" if lab else ''))
    if table_out:
        revenue = data.revenue_by_product(orders)
        rows = product_table(products, sales, revenue, spend, decisions, run_date)
        import csv
        with open(table_out, 'w', newline='', encoding='utf-8') as f:
            w = csv.DictWriter(f, fieldnames=list(rows[0].keys()) if rows else ['pid'])
            w.writeheader(); w.writerows(rows)
        print(f"\nproduct table ({len(rows)} rows: spend, sale, decision or tag) -> {table_out}")
        report['table_rows'] = len(rows)
    report['writes'] = results
    if json_out:
        with open(json_out, 'w', encoding='utf-8') as f:
            json.dump(report, f, indent=1, default=str)
        print(f"\nplan saved -> {json_out}")
    return report


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument('--live', action='store_true', help='write (also needs NS_LIVE=1)')
    ap.add_argument('--run-date')
    ap.add_argument('--json')
    ap.add_argument('--table', help='write a per-product CSV (product, sales, spend, ROAS, class, decision)')
    ap.add_argument('--no-telegram', action='store_true', help='do not send the Telegram run report')
    a = ap.parse_args(argv)
    if a.live and not C.LIVE:
        print('--live given but NS_LIVE is not 1: running DRY')
    tg = C.TELEGRAM and not a.no_telegram
    try:
        report = run(datetime.date.fromisoformat(a.run_date) if a.run_date else None, a.live, a.json, table_out=a.table)
    except Exception as ex:
        if tg:
            notify.send(cred, notify.failure(ex))
        raise
    if tg:
        notify.send(cred, notify.summary(report))


if __name__ == '__main__':
    main()
