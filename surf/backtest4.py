# surf/backtest4.py - replay rules v4 (surf/rules4.py decide_check / decide_eod, the live decision code) on real hourly
# data: store TRUE sales by order createdAt (tst.py rules) and ALL-campaign Google Ads spend per hour.
#
#   python -m surf.backtest4 DATASET.json SCHEDULE.json BUDGET_EVENTS.json OUT_DIR [--days 2026-11-17..2026-11-29]
#
# DATASET: {"pulled_at", "orders": [raw Shopify nodes], "all_usd": {utc_hour: usd}, "testing_usd": {utc_hour: usd},
#           "usd_gbp": {uk_date: [rate, rate_day, source]}}  (scripts in the v4_build folder pull it read-only)
# BUDGET_EVENTS: [[ny_time "YYYY-MM-DD HH:MM:SS(.f)", old_usd, new_usd, client], ...] = the ACTUAL Testing budget path
#
# Response model when the simulated Testing budget differs from the budget that was really live in that hour:
#   Testing spend = observed Testing spend x (sim budget / actual budget)^0.75, at most max(observed, GBP 150) per hour
#   (Agent B's calibration on the 26 Nov real surf), other campaigns unchanged.
#   Sales on the extra (or missing) spend: model A = the hour's observed blended ROAS; model B = 1.9 (verified marginal
#   return incl. lag); model C (sensitivity only) = 1.3. Extra orders = extra sales / average order value (whole orders, cumulative within the day).
#   A decision at cutoff C is made at C+50 min (the :50 run), so the new budget applies from hour C+1h; the end-of-day
#   decision applies from 00:00. FLAT = the same model with the budget fixed at $300; ACTUAL = the data as observed.
import argparse
import csv
import datetime as dt
import json
import math
import os
from collections import defaultdict

from .rules import HOUR, NY, UK, UTC, _hours_of, parse_ads_time, parse_schedule, remaining_ny_run_hours, ny_run_hours
from .rules4 import (Cfg4, Snap4, check_cutoffs, classify, count_from, decide_check, decide_eod, new_day_state,
                     ny_floor_value, uk_midnight)

COGS = 0.368
HOLD = 0.095
SPEND_EXP = 0.75
HOUR_CAP_GBP = 150.0
MARGINAL_B = 1.9
MARGINAL_C = 1.3          # sensitivity only (Agent B realistic estimate), not one of the two owner models


def budget_path(events, start_budget=300.0):
    """[(utc_time, new_usd)] sorted; budget_at(path, t) = the amount live at instant t."""
    out = []
    for e in events:
        if e[2] is None or e[2] < 0:
            continue
        out.append((parse_ads_time(e[0]), float(e[2])))
    return sorted(out), start_budget


def budget_at(path, t):
    events, b = path
    for at, new in events:
        if at <= t:
            b = new
    return b


def profit(sales, spend):
    return sales * (1 - COGS) - spend


def cash_profit(sales, spend):
    return sales * (1 - HOLD) * (1 - COGS) - spend


class Data:
    def __init__(self, ds):
        self.kept, self.excluded = classify(ds["orders"])
        self.all_usd = {dt.datetime.fromisoformat(k): float(v) for k, v in ds["all_usd"].items()}
        self.t_usd = {dt.datetime.fromisoformat(k): float(v) for k, v in ds["testing_usd"].items()}
        self.fx = {k: float(v[0]) for k, v in ds["usd_gbp"].items()}
        self.pulled = dt.datetime.fromisoformat(ds["pulled_at"])
        self.sales_h, self.n_h = defaultdict(float), defaultdict(int)
        for t, v, _ in self.kept:
            h = t.replace(minute=0, second=0, microsecond=0)
            self.sales_h[h] += v; self.n_h[h] += 1
        self.aov = sum(v for _, v, _ in self.kept) / max(1, len(self.kept))

    def complete(self, h):
        """Hour h (UTC start) is fully in the data."""
        return h + HOUR <= self.pulled


def simulate(data, days, sched, path, model, cfg=None, flat=False):
    """-> (decision rows, per-day rows, hourly rows). model: 'A' | 'B' | 'actual' (observed, no decisions)."""
    cfg = cfg or Cfg4()
    sim_b = cfg.base
    log, per_day, hourly = [], [], []
    for day in days:
        rate = data.fx[day.isoformat()]
        hours = list(_hours_of(day, UK))
        ds = new_day_state()
        start_budget = sim_b
        cuts = set(check_cutoffs(day, sched))
        pending = None                       # (apply_from_hour, budget)
        cum = {"spend": 0.0, "sales": 0.0, "extra_orders": 0.0}
        hrs = []                             # per hour: (h, all_usd, t_usd, sales_gbp, orders_obs, extra_orders_float)
        partial = False
        for h in hours:
            if not data.complete(h):
                partial = True
                break
            if pending and h >= pending[0]:
                sim_b = pending[1]; pending = None
            obs_all, obs_t = data.all_usd.get(h, 0.0), data.t_usd.get(h, 0.0)
            obs_sales, obs_n = data.sales_h.get(h, 0.0), data.n_h.get(h, 0)
            act_b = budget_at(path, h)
            b_used = act_b if model == "actual" else (cfg.base if flat else sim_b)
            ratio = b_used / act_b if act_b > 0 else 1.0
            t_new = obs_t * ratio ** SPEND_EXP
            t_new = min(t_new, max(obs_t, HOUR_CAP_GBP / rate))
            extra_t = t_new - obs_t
            hr_roas = obs_sales / (obs_all * rate) if obs_all > 0 else 0.0
            r = hr_roas if model in ("A", "actual") else MARGINAL_C if model == "C" else MARGINAL_B
            extra_sales = max(extra_t * rate * r, -obs_sales)        # removed spend never makes sales negative
            hrs.append((h, obs_all + extra_t, t_new, obs_sales + extra_sales, obs_n, extra_sales / data.aov))
            hourly.append({"model": f"flat_{model}" if flat else model, "uk_day": day.isoformat(),
                           "uk_hour": h.astimezone(UK).strftime("%H:%M"), "budget_usd": round(b_used, 2),
                           "actual_budget_usd": act_b, "spend_all_gbp": round((obs_all + extra_t) * rate, 2),
                           "testing_gbp": round(t_new * rate, 2), "sales_gbp": round(obs_sales + extra_sales, 2),
                           "obs_spend_all_gbp": round(obs_all * rate, 2), "obs_sales_gbp": round(obs_sales, 2)})
            c = h + HOUR
            if model == "actual" or flat or c not in cuts or not data.complete(h):
                continue
            # ---- hourly check at cutoff c, decided at c + 50 min
            fig = _fig(hrs, day, c, rate, count_from(ds, hours_ad_start(day, sched)))
            at = c + dt.timedelta(minutes=50)
            ny_d = at.astimezone(NY).date()
            ny_start = dt.datetime(ny_d.year, ny_d.month, ny_d.day, tzinfo=NY).astimezone(UTC)
            ny_spend = sum(x[2] for x in hrs if ny_start <= x[0] < c)
            floor = ny_floor_value(cfg, ny_spend, len(ny_run_hours(ny_d, sched)), remaining_ny_run_hours(at, sched))
            s = Snap4(cutoff=c, budget=sim_b if not pending else pending[1], spend_gbp=fig["spend_gbp"],
                      sales_gbp=fig["sales_gbp"], new_orders=fig["new_orders"], blended=fig["blended"], floor=floor)
            dec, ds = decide_check(cfg, s, ds)
            log.append(_row(model, day, c, at, dec, fig))
            if abs(dec["budget_after"] - s.budget) >= 0.5:
                pending = (c + HOUR, dec["budget_after"])
        if pending:
            sim_b = pending[1]
        spend = sum(x[1] for x in hrs) * rate
        sales = sum(x[3] for x in hrs)
        end_b = (cfg.base if flat else sim_b) if model != "actual" else budget_at(path, hours[-1])
        nxt = end_b
        if model != "actual" and not flat and not partial:
            fig = _fig(hrs, day, uk_midnight(day + dt.timedelta(days=1)), rate, uk_midnight(day))
            s = Snap4(cutoff=uk_midnight(day + dt.timedelta(days=1)), budget=sim_b, spend_gbp=fig["spend_gbp"],
                      sales_gbp=fig["sales_gbp"], new_orders=0, blended=fig["blended"])
            dec = decide_eod(cfg, day, s, False)
            at = uk_midnight(day + dt.timedelta(days=1)) + dt.timedelta(minutes=50)
            log.append(_row(model, day, s.cutoff, at, dec, fig))
            sim_b = nxt = dec["budget_after"]
        per_day.append({"model": f"flat_{model}" if flat else model, "uk_day": day.isoformat(), "partial": partial,
                        "start_budget": start_budget if model != "actual" else budget_at(path, hours[0]),
                        "spend_gbp": round(spend, 2), "sales_gbp": round(sales, 2),
                        "blended": round(sales / spend, 3) if spend > 0 else None, "end_budget": end_b,
                        "next_day_start": nxt, "raises": ds["raises"], "undos": ds["undos"], "cuts": ds["cuts"],
                        "profit_cogs": round(profit(sales, spend), 2), "cash_profit": round(cash_profit(sales, spend), 2),
                        "usd_gbp": rate})
    return log, per_day, hourly


def hours_ad_start(day, sched):
    from .rules4 import ad_day_start
    return ad_day_start(day, sched)


def _fig(hrs, day, c, rate, cf):
    a = uk_midnight(day)
    sel = [x for x in hrs if a <= x[0] < c]
    spend = sum(x[1] for x in sel) * rate
    sales = sum(x[3] for x in sel)
    new_obs = sum(x[4] for x in sel if x[0] >= cf)
    new_extra = sum(x[5] for x in sel if x[0] >= cf)
    return {"spend_gbp": round(spend, 2), "sales_gbp": round(sales, 2), "blended": sales / spend if spend > 0 else None,
            "new_orders": max(0, new_obs + math.floor(round(new_extra, 9))), "count_from": cf}


def _row(model, day, c, at, dec, fig):
    return {"model": model, "uk_day": day.isoformat(), "kind": dec["kind"],
            "data_through_uk": c.astimezone(UK).strftime("%d %b %H:%M"), "decided_at_uk": at.astimezone(UK).strftime("%d %b %H:%M"),
            "day_spend_gbp": fig["spend_gbp"], "day_sales_gbp": fig["sales_gbp"],
            "day_blended": None if fig["blended"] is None else round(fig["blended"], 3),
            "new_orders": fig["new_orders"] if dec["kind"] == "check" else "",
            "action": dec["action"], "budget_before": dec["budget_before"], "budget_after": dec["budget_after"],
            "stack": "|".join(f"{x:g}" for x in dec.get("stack", [])), "reason": dec["reason"]}


def write_csv(path, rows):
    if not rows:
        return
    with open(path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]))
        w.writeheader(); w.writerows(rows)


def totals(per_day, complete_only=True):
    rows = [r for r in per_day if not (complete_only and r["partial"])]
    sp, sl = sum(r["spend_gbp"] for r in rows), sum(r["sales_gbp"] for r in rows)
    return {"days": len(rows), "spend_gbp": round(sp, 2), "sales_gbp": round(sl, 2),
            "blended": round(sl / sp, 3) if sp else None, "profit_cogs": round(profit(sl, sp), 2),
            "cash_profit": round(cash_profit(sl, sp), 2), "days_blended_ge_2": sum(1 for r in rows if (r["blended"] or 0) >= 2.0)}


def run(dataset, sched_rows, events, out_dir, d_from, d_to):
    data = Data(dataset)
    sched = parse_schedule(sched_rows)
    path = budget_path(events)
    days = [d_from + dt.timedelta(days=i) for i in range((d_to - d_from).days + 1)]
    os.makedirs(out_dir, exist_ok=True)
    res = {}
    for name, model, flat in (("actual", "actual", False), ("A", "A", False), ("B", "B", False),
                              ("C_sensitivity_1.3", "C", False),
                              # flat $300 under each response model (they differ only where the real budget was not $300)
                              ("flat_A", "A", True), ("flat_B", "B", True), ("flat_C", "C", True)):
        log, per_day, hourly = simulate(data, days, sched, path, model, flat=flat)
        res[name] = {"log": log, "per_day": per_day, "totals": totals(per_day)}
        write_csv(os.path.join(out_dir, f"per_day_{name}.csv"), per_day)
        write_csv(os.path.join(out_dir, f"hourly_{name}.csv"), hourly)
        if log:
            write_csv(os.path.join(out_dir, f"decisions_{name}.csv"), log)
    summary = {k: v["totals"] for k, v in res.items()}
    summary["aov_gbp"] = round(data.aov, 2)
    summary["excluded_orders"] = data.excluded
    with open(os.path.join(out_dir, "summary.json"), "w") as f:
        json.dump(summary, f, indent=1)
    return res


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("dataset"); ap.add_argument("schedule"); ap.add_argument("events"); ap.add_argument("out")
    ap.add_argument("--days", default="2026-11-17..2026-11-29")
    a = ap.parse_args(argv)
    lo, hi = (dt.date.fromisoformat(x) for x in a.days.split(".."))
    loaded = []
    for p in (a.dataset, a.schedule, a.events):
        with open(p) as f:
            loaded.append(json.load(f))
    res = run(*loaded, a.out, lo, hi)
    for k, v in res.items():
        print(k, v["totals"])


if __name__ == "__main__":
    main()
