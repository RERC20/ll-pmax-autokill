# surf/run.py - the LolaLooks "surf scaler" for PMax | Testing | UK (Railway cron service lolalooks-surf-scaler).
#
#   python -m surf.run                 auto by the clock: minute 05-19 -> reset at UK 00:05, else idle; other minutes
#                                      -> 30-minute window decision
#   python -m surf.run --mode window   force a window decision (rolling 60 min ending at the last :00 / :30 mark)
#   python -m surf.run --mode reset    force the daily reset
#
# Railway cron is UTC: "5,20,50 * * * *". The :20 run judges the window ending at :00, the :50 run the window ending
# at :30. The :05 run only does something at UK 00:05 (= 00:05 UTC in winter, 23:05 UTC in summer), else it exits.
#
# Window spend (Google Ads has hourly segments only): every run stores the cumulative Testing spend of the current NY
# (account) day as Ads reports it, keyed by the run's 30-minute mark. Window spend = reading(mark) - reading(mark-60),
# previous 60 min = reading(mark-60) - reading(mark-120); every reading is taken ~20 min after its mark, so the Ads
# reporting lag is (nearly) the same at both ends and cancels. Across NY midnight the earlier day's final total is
# added. When a reading is missing (first runs, a missed run) both windows fall back to hourly segments: a finished hour
# split evenly over its two halves, the running hour pro rata (reported spend x 30 / minutes elapsed).
# True sales: Shopify orders by createdAt inside the window, Testing share by the hourly.py split rule.
#
# SURF_LIVE=1 writes the budget; anything else (default) is a DRY RUN: same reads, same decision, a "would do"
# Telegram message, and a virtual budget kept in the state file so the next runs follow the path it would take.
# Variables: GADS_* (Google Ads OAuth, as stores-monitor), SHOPIFY_NEWLOLA_* (new LolaLooks store), TELEGRAM_BOT_TOKEN /
# TELEGRAM_CHAT_ID, SURF_FIRST_STEP / SURF_STEP / SURF_STEP_DOWN and other SURF_* rule overrides (rules.Cfg),
# SURF_DATA_DIR (state + JSON-lines log; default /data when it exists). Secrets are never printed.
# SURF_RULESET=v3 selects rules v3 (rules.decide_v3: 3-hour window ending 60 min before the :00/:30 mark, smoothed
# ROAS; state under "v3" in the same state file, own virtual budget); anything else keeps rules v2 below.
# SURF_RULESET=v4 selects rules v4 (surf/rules4.py: hourly day-blended store TRUE sales / ALL account spend in GBP,
# raise x1.5 / hold / undo-stack / cut 50% / end-of-day keep or reset; SURF4_* overrides). v4 plans every run itself
# from the clock (run_v4): the :50 run judges the day through the hour that ended 50 min earlier, the :05 / :20 runs
# only catch up if it failed, the 00:50 run (retries to 06:50) makes the end-of-day decision. State under "v4".
# Safe morning (SURF4_SAFE_MORNING=1, default): the end-of-day decision always sets $300 for the new UK day; a "keep"
# stores the kept budget as "carry" in v4.eod[day] and the next day state, restored once from 12:00 UK (rules4.py).
import argparse
import datetime as dt
import html
import json
import os
import sys
import traceback
from pathlib import Path

import requests

from . import data4, gads, sales
from .rules import (HALF, HOUR, NY, UK, UTC, Cfg, CfgV3, Snap, SnapV3, budget_floor, decide, decide_reset, decide_v3,
                    floor_v3, hour_of, last_mark, manual_changes, new_day_state, new_state_v3, ny_run_hours,
                    parse_schedule, remaining_ny_run_hours, reset_v3, ruleset, runs_at, spend_prorated, v3_window,
                    window_figures, window_sales_orders)
from .rules4 import (Cfg4, Snap4, ad_day_start, apply_manual, classify, count_from, decide_check, decide_eod, figures,
                     manual_events, new_day_state as new_day_state4, ny_floor_value, plan, refunds_between, uk_midnight)
from .shop import Shop

TITLE = "Surf scaler | PMax Testing UK"
CHANGE_ACTIONS = ("step_up", "step_down", "base_pace", "reset")


def live_mode():
    return (os.environ.get("SURF_LIVE") or "0").strip() == "1"


def data_dir():
    p = os.environ.get("SURF_DATA_DIR") or ("/data" if os.path.isdir("/data") else str(Path(__file__).parent / "_data"))
    Path(p).mkdir(parents=True, exist_ok=True)
    return Path(p)


def on_volume(path):
    """True when the state file's folder is on a mounted volume (Railway mounts it at /data): some ancestor other
    than '/' is a mount point. A container's own filesystem is lost on every deploy."""
    p = Path(path).resolve().parent
    for q in [p] + list(p.parents):
        if str(q) != "/" and os.path.ismount(q):
            return True
    return False


class Store:
    """State file: {"v": 2, "days": {uk_date: day_state}, "writes": [{at, old_micros, new_micros}],
    "snaps": {mark_iso_utc: {at, ny_date, cum}}, "virtual_budget": dry-run budget (null = use the live budget)}."""

    def __init__(self, path=None):
        self.path = Path(path) if path else data_dir() / "surf_state.json"

    def load(self):
        try:
            st = json.loads(self.path.read_text())
        except Exception:
            st = {}
        if st.get("v") != 2:                      # v1 (hourly rules) day states are not compatible: start fresh days
            st = {"v": 2, "days": {}, "writes": st.get("writes", []), "virtual_budget": st.get("virtual_budget")}
        st.setdefault("days", {}); st.setdefault("writes", []); st.setdefault("snaps", {})
        return st

    def status(self):
        """'ok' | 'missing' | 'corrupt' (load() silently starts fresh in the last two cases)."""
        if not self.path.exists():
            return "missing"
        try:
            json.loads(self.path.read_text())
            return "ok"
        except Exception:                     # noqa: BLE001
            return "corrupt"

    def save(self, st):
        days = sorted(st.get("days", {}))
        st["days"] = {k: st["days"][k] for k in days[-10:]}
        st["writes"] = st.get("writes", [])[-100:]
        snaps = sorted(st.get("snaps", {}))
        st["snaps"] = {k: st["snaps"][k] for k in snaps[-16:]}
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(st, indent=1, sort_keys=True))
        tmp.replace(self.path)


def log_line(rec):
    line = json.dumps(rec, default=str, sort_keys=True)
    print("SURF_JSON " + line, flush=True)
    try:
        with open(data_dir() / "surf_runs.jsonl", "a") as f:
            f.write(line + "\n")
    except Exception as e:                    # noqa: BLE001
        print(f"log file not written ({type(e).__name__})")


def telegram(text, html_mode=True):
    tok, chat = os.environ.get("TELEGRAM_BOT_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
    if not (tok and chat):
        print("telegram: not configured - skipped"); return False
    data = {"chat_id": chat, "text": text[:4000]}
    if html_mode:
        data["parse_mode"] = "HTML"
    try:
        r = requests.post(f"https://api.telegram.org/bot{tok}/sendMessage", data=data, timeout=30)
        print("telegram: sent" if r.status_code == 200 else f"telegram: refused (HTTP {r.status_code})")
        return r.status_code == 200
    except Exception as e:                    # noqa: BLE001  (the URL holds the token: print the type only)
        print(f"telegram: failed ({type(e).__name__})"); return False


def _ctx(now_utc):
    """Live campaign facts shared by both modes."""
    camp = gads.campaign()
    problems = []
    if camp["budget_rn"] != gads.BUDGET_RN:
        problems.append(f"campaign budget is {camp['budget_rn']}, expected {gads.BUDGET_RN}")
    if camp["explicitly_shared"]:
        problems.append("budget is shared")
    if camp["period"] not in (None, "DAILY"):
        problems.append(f"budget period {camp['period']}")
    sched = parse_schedule(gads.schedule_rows())
    return camp, problems, sched


_WROTE = None      # set the moment gads.set_budget returns: (old, new, at) - main() reports it if a later error happens


def _write(state, old, new, dec):
    """Read back, write amount_micros, verify. Mutates dec."""
    global _WROTE
    now = gads.campaign()
    if now["amount_micros"] != int(round(old * 1e6)):
        dec["would"] = {"action": dec["action"], "new": new}; dec["action"] = "refused"; dec["new"] = now["amount_micros"] / 1e6
        dec.setdefault("reasons", []).append(f"REFUSED: budget moved to ${now['amount_micros'] / 1e6:,.2f} between read and write")
        return False
    at = gads.set_budget(int(round(new * 1e6)))
    _WROTE = (float(old), float(new), at.isoformat())
    state.setdefault("writes", []).append({"at": at.isoformat(), "old_micros": int(round(old * 1e6)),
                                            "new_micros": int(round(new * 1e6))})
    after = gads.campaign()["amount_micros"]
    dec["verified"] = after == int(round(new * 1e6))
    if not dec["verified"]:
        dec.setdefault("reasons", []).append(f"VERIFY FAILED: budget reads ${after / 1e6:,.2f} after writing ${new:,.2f}")
    return True


# ------------------------------------------------------------------ Telegram table
COLS = [("window", 11, "<"), ("spend", 7, ">"), ("prev", 7, ">"), ("rise", 4, "<"), ("sales", 7, ">"),
        ("ROAS", 5, ">"), ("dROAS", 5, ">"), ("action", 12, "<"), ("old→new", 11, ">"), ("floor", 6, ">")]


def action_label(dec):
    a = dec["action"]
    if a == "step_up":
        return f"UP x{dec.get('mult') or 0:g}" + ("*" if dec.get("carried") else "")
    if a == "carry":
        w = (dec.get("would") or {}).get("action", "")
        return "CARRY " + {"step_up": "UP", "step_down": "DOWN", "base_pace": "BASE"}.get(w, w)
    return {"step_down": "DOWN /1.5", "base_pace": "BASE PACE", "hold": "HOLD", "skip_lag": "SKIP data",
            "no_eval": "NO EVAL", "refused": "REFUSED", "already_evaluated": "DONE", "reset": "RESET",
            "reset_noop": "RESET ok"}.get(a, a.upper())


def table_row(dec):
    n = lambda x, f="{:.2f}": "-" if x is None else f.format(x)          # noqa: E731
    bud = f"{dec['old']:,.0f}→{dec['new']:,.0f}" if abs(dec["new"] - dec["old"]) >= 0.5 else f"{dec['old']:,.0f}"
    if dec.get("would") and dec["action"] in ("carry", "refused"):
        bud = f"({dec['old']:,.0f}→{dec['would']['new']:,.0f})"
    rise = "-" if dec.get("rising") is None else ("yes" if dec["rising"] else "no")
    return {"window": dec.get("window", ""), "spend": n(dec.get("w_spend")), "prev": n(dec.get("p_spend")),
            "rise": rise if "w_spend" in dec else "-", "sales": n(dec.get("w_sales")), "ROAS": n(dec.get("roas")),
            "dROAS": n(dec.get("day_roas")), "action": action_label(dec), "old→new": bud,
            "floor": n(dec.get("floor"), "{:,.0f}")}


def render_table(rows):
    def line(vals):
        return " ".join(f"{str(vals[c])[:w]:{al}{w}}" for c, w, al in COLS)
    return "\n".join([line({c: c for c, _, _ in COLS})] + [line(r) for r in rows])


def message(live, now_uk, dec, rows, foot):
    tag = "LIVE" if live else "DRY RUN"
    out = [f"<b>{html.escape(TITLE)} | {tag} | {now_uk:%a %d %b %H:%M} UK</b>",
           "<pre>" + html.escape(render_table(rows)) + "</pre>"]
    a = dec["action"]
    if a in CHANGE_ACTIONS:
        out.append(("Budget" if live else "Would set budget") + f": ${dec['old']:,.0f} → ${dec['new']:,.0f} ({a})")
    out += ["• " + html.escape(r) for r in dec["reasons"]]
    out += [html.escape(x) for x in foot if x]
    if live and a in CHANGE_ACTIONS:
        out.append("Verified: " + ("yes" if dec.get("verified") else "NO - check the account"))
    return "\n".join(out)


def _keep_snap(snaps, mark, now_utc, ny_date, cum):
    """One reading per mark; keep the one taken closest to 20 min after the mark (the cron reading)."""
    k, new = mark.isoformat(), {"at": now_utc.isoformat(), "ny_date": ny_date, "cum": cum}
    old = snaps.get(k)
    off = lambda s: abs((dt.datetime.fromisoformat(s["at"]) - mark).total_seconds() - 1200)   # noqa: E731
    if old is None or off(new) < off(old):
        snaps[k] = new


def window_run(now_utc, cfg, live, store):
    end = last_mark(now_utc)
    uk_now = now_utc.astimezone(UK)
    uk_date = (end - HALF).astimezone(UK).date()
    day_start = dt.datetime(uk_date.year, uk_date.month, uk_date.day, tzinfo=UK).astimezone(UTC)
    w = dt.timedelta(minutes=cfg.window_min)
    camp, problems, sched = _ctx(now_utc)
    ny_today = now_utc.astimezone(NY).date()
    ny_from = min((min(end - 2 * w, day_start)).astimezone(NY).date(), ny_today - dt.timedelta(days=1))
    seg, day_totals = gads.testing_spend(ny_from.isoformat(), ny_today.isoformat())
    ny_spend = day_totals.get(ny_today.isoformat(), 0.0)
    nyc = len(ny_run_hours(ny_today, sched))
    rem = remaining_ny_run_hours(now_utc, sched)
    floor = budget_floor(ny_spend, cfg.base, nyc, rem, cfg.buffer)

    orders = sales.testing_orders(Shop("NEWLOLA"), min(end - 2 * w, day_start), end)
    g2u, fx_src = sales.gbp_usd(uk_date)
    if g2u is None:
        raise RuntimeError("GBP->USD rate not available")

    st = store.load()
    _keep_snap(st["snaps"], end, now_utc, ny_today.isoformat(), ny_spend)
    fig = window_figures(seg, day_totals, st["snaps"], orders, g2u, end, now_utc, day_start, cfg.window_min)
    key = uk_date.isoformat()
    day = st["days"].get(key) or new_day_state()
    live_budget = camp["amount_micros"] / 1e6
    budget = live_budget if live else (st.get("virtual_budget") or live_budget)
    manual = manual_changes(gads.budget_events(now_utc), st.get("writes"), now_utc)
    status = camp["status"] if not problems else "MISCONFIGURED (" + "; ".join(problems) + ")"
    end_run, cur_run = runs_at(end - HALF, sched), runs_at(now_utc, sched)
    snap = Snap(end=end, w_spend=fig["w_spend"], p_spend=fig["p_spend"], w_sales=fig["w_sales"],
                day_spend=fig["day_spend"], day_sales=fig["day_sales"], end_run=end_run, cur_run=cur_run, floor=floor,
                budget=budget, campaign_status=status, manual_recent=tuple(manual),
                same_day=uk_date == uk_now.date(), last_half_spend=fig["last_half_spend"],
                pace=cfg.base / max(1, nyc))
    dec, day2 = decide(cfg, snap, day)
    if dec["action"] in CHANGE_ACTIONS:
        if live:
            if not _write(st, budget, dec["new"], dec):
                day2["changes"] -= 1
        else:
            st["virtual_budget"] = dec["new"]
    day2.setdefault("rows", []).append(table_row(dec))
    day2["rows"] = day2["rows"][-60:]
    st["days"][key] = day2
    store.save(st)

    foot = [f"Spend method: {fig['spend_method']} | day {uk_date:%d %b}: spend ${fig['day_spend']:,.2f}, "
            f"true sales ${fig['day_sales']:,.2f} | GBP→USD {g2u}",
            f"Floor ${floor:,.2f} = (NY-day Testing spend ${ny_spend:,.2f} + ${cfg.base:,.0f}/{nyc} x {rem} run hrs left) x "
            f"{1 + cfg.buffer:g} | live budget ${live_budget:,.0f} | in run hours: window {'yes' if end_run else 'no'}, "
            f"now {'yes' if cur_run else 'no'}",
            f"Steps: x{cfg.first_mult:g} from base, then x{cfg.step_mult:g}; down /{cfg.down_div:g}; no cap | "
            f"min spend: up ${dec.get('need_up', 0):,.2f}, down ${dec.get('need_down', 0):,.2f} | "
            + (f"last step-up window ends {dt.datetime.fromisoformat(day2['last_up_end']).astimezone(UK):%H:%M} | "
               if day2.get("last_up_end") else "") +
            f"changes today {day2['changes']}" + (f" | pending: {day2['pending']['action']}" if day2.get("pending") else "")]
    rec = {"mode": "window", "live": live, "at": now_utc.isoformat(), "uk_now": uk_now.isoformat(), "uk_date": key,
           "window_end": end.isoformat(), "end_run": end_run, "cur_run": cur_run, "ny_date": ny_today.isoformat(),
           "ny_run_hours": nyc, "remaining_ny_run_hours": rem, "ny_spend_usd": ny_spend, "live_budget": live_budget,
           "campaign_status": camp["status"], "problems": problems, "manual_recent": manual, "fx_gbp_usd": g2u,
           "figures": fig, "decision": dec, "day_state": {k: v for k, v in day2.items() if k not in ("evals", "rows")}}
    rec["notified"] = telegram(message(live, uk_now, dec, day2["rows"][-8:], foot))
    log_line(rec)
    return rec


def reset_run(now_utc, cfg, live, store):
    uk_now = now_utc.astimezone(UK)
    camp, problems, sched = _ctx(now_utc)
    ny_today = now_utc.astimezone(NY).date()
    ny_spend = gads.ny_day_spend(ny_today.isoformat())
    nyc, rem = len(ny_run_hours(ny_today, sched)), remaining_ny_run_hours(now_utc, sched)
    floor = budget_floor(ny_spend, cfg.base, nyc, rem, cfg.buffer)
    st = store.load()
    key = uk_now.date().isoformat()
    day = st["days"].get(key) or new_day_state()
    live_budget = camp["amount_micros"] / 1e6
    budget = live_budget if live else (st.get("virtual_budget") or live_budget)
    manual = manual_changes(gads.budget_events(now_utc), st.get("writes"), now_utc)
    status = camp["status"] if not problems else "MISCONFIGURED (" + "; ".join(problems) + ")"
    dec = decide_reset(cfg, budget, floor, rem, status, tuple(manual))
    dec["window"] = f"{uk_now:%H:%M} reset"
    if dec["action"] == "reset":
        if not live:
            st["virtual_budget"] = dec["new"]; day["changes"] += 1
        elif _write(st, budget, dec["new"], dec):
            day["changes"] += 1
    day.setdefault("rows", []).append(table_row(dec))
    st["days"][key] = day
    store.save(st)
    foot = [f"Floor ${floor:,.2f} = (NY-day Testing spend ${ny_spend:,.2f} + ${cfg.base:,.0f}/{nyc} x {rem} run hrs left) x "
            f"{1 + cfg.buffer:g} | live budget ${live_budget:,.0f}"]
    rec = {"mode": "reset", "live": live, "at": now_utc.isoformat(), "uk_now": uk_now.isoformat(), "ny_date": ny_today.isoformat(),
           "remaining_ny_run_hours": rem, "ny_spend_usd": ny_spend, "live_budget": live_budget,
           "campaign_status": camp["status"], "problems": problems, "manual_recent": manual, "decision": dec}
    rec["notified"] = telegram(message(live, uk_now, dec, day["rows"][-8:], foot))
    log_line(rec)
    return rec


# ==================================================================================================== rules v3
COLS3 = [("window", 11, "<"), ("spend", 7, ">"), ("sales", 7, ">"), ("ord", 3, ">"), ("raw", 5, ">"),
         ("smooth", 6, ">"), ("action", 9, "<"), ("old→new", 11, ">"), ("floor", 5, ">")]
LABEL3 = {"step_up": "UP", "step_down": "DOWN /1.3", "base_pace": "BASE", "hold": "HOLD", "skip": "SKIP",
          "out_of_hours": "OFF HRS", "paused": "PAUSED", "already_evaluated": "DONE", "reset": "RESET",
          "reset_noop": "RESET ok"}


def table_row3(d):
    n = lambda x, f="{:.2f}": "-" if x is None else f.format(x)          # noqa: E731
    a = d["action"]
    lab = f"UP x{d.get('mult', 0):g}" if a == "step_up" else LABEL3.get(a, a.upper())
    o, nw = d["budget_before"], d["budget_after"]
    bud = f"{o:,.0f}→{nw:,.0f}" if abs(nw - o) >= 0.5 else f"{o:,.0f}"
    win = (f"{d['window_start'].astimezone(UK):%H:%M}-{d['window_end'].astimezone(UK):%H:%M}"
           if d.get("window_start") else d.get("window", ""))
    return {"window": win, "spend": n(d.get("spend")), "sales": n(d.get("sales")), "ord": n(d.get("orders"), "{}"),
            "raw": n(d.get("raw_roas")), "smooth": n(d.get("smoothed_roas")), "action": lab, "old→new": bud,
            "floor": n(d.get("floor"), "{:,.0f}")}


def render_table3(rows):
    def line(vals):
        return " ".join(f"{str(vals[c])[:w]:{al}{w}}" for c, w, al in COLS3)
    return "\n".join([line({c: c for c, _, _ in COLS3})] + [line(r) for r in rows])


def message3(live, now_uk, dec, rows, foot):
    tag = "LIVE" if live else "DRY RUN"
    out = [f"<b>{html.escape(TITLE)} | v3 | {tag} | {now_uk:%a %d %b %H:%M} UK</b>",
           "<pre>" + html.escape(render_table3(rows)) + "</pre>"]
    a = dec["action"]
    if a in CHANGE_ACTIONS:
        out.append(("Budget" if live else "Would set budget") +
                   f": ${dec['budget_before']:,.0f} → ${dec['budget_after']:,.0f} ({a})")
    out.append("Reason: " + html.escape(dec.get("reason", "")))
    out += [html.escape(x) for x in foot if x]
    if live and a in CHANGE_ACTIONS:
        out.append("Verified: " + ("yes" if dec.get("verified") else "NO - check the account"))
    return "\n".join(out)


def _v3_state(st, budget):
    v = st.get("v3")
    if not v:
        v = new_state_v3(budget)
        v["at_base"] = abs(budget - CfgV3().base) < 0.5
        v["virtual_budget"] = None
        v["rows"] = []
    return v


def _usd_orders(raw):
    """[(created_utc, testing_pennies_gbp)] -> [(created_utc, testing_usd)] at the ECB rate of each order's UK date."""
    rates, out = {}, []
    for t, p in raw:
        d = t.astimezone(UK).date()
        if d not in rates:
            rates[d] = sales.gbp_usd(d)[0]
            if rates[d] is None:
                raise RuntimeError(f"GBP->USD rate not available for {d}")
        out.append((t, p / 100.0 * rates[d]))
    return out, {k.isoformat(): v for k, v in rates.items()}


def window_run_v3(now_utc, cfg, live, store):
    mark = last_mark(now_utc)
    uk_now = now_utc.astimezone(UK)
    a, b = v3_window(mark, cfg)
    camp, problems, sched = _ctx(now_utc)
    ny_today = now_utc.astimezone(NY).date()
    ny_from = min(a.astimezone(NY).date(), ny_today - dt.timedelta(days=1))
    seg, day_totals = gads.testing_spend(ny_from.isoformat(), ny_today.isoformat())
    ny_spend = day_totals.get(ny_today.isoformat(), 0.0)
    nyc = len(ny_run_hours(ny_today, sched))
    rem = remaining_ny_run_hours(now_utc, sched)
    floor = floor_v3(ny_spend, nyc, rem, cfg)
    spend = spend_prorated(seg, a, b)
    last_h = hour_of(b - dt.timedelta(minutes=1))
    incomplete = runs_at(last_h, sched) and float(seg.get(last_h, 0.0)) <= 0.0
    orders, fx = _usd_orders(sales.testing_orders(Shop("NEWLOLA"), a, b, drop_store_credit=True))
    w_sales, w_orders = window_sales_orders(orders, a, b)

    st = store.load()
    live_budget = camp["amount_micros"] / 1e6
    v = _v3_state(st, live_budget)
    budget = live_budget if live else (v.get("virtual_budget") or live_budget)
    manual = manual_changes(gads.budget_events(now_utc), st.get("writes"), now_utc)
    status = camp["status"] if not problems else "MISCONFIGURED (" + "; ".join(problems) + ")"
    snap = SnapV3(mark=mark, spend=spend, sales=w_sales, orders=w_orders, in_hours=runs_at(mark, sched), floor=floor,
                  budget=budget, live=live, last_hour_incomplete=incomplete, manual_recent=tuple(manual),
                  campaign_status=status)
    rules_state = {k: v[k] for k in new_state_v3() if k in v}
    dec, rs2 = decide_v3(cfg, snap, rules_state)
    if not live and manual:
        dec["reason"] += " | manual budget change seen (" + "; ".join(manual) + ") - ignored in dry run"
    if dec["action"] in CHANGE_ACTIONS:
        if live:
            if not _write(st, budget, dec["budget_after"], dec):
                rs2 = rules_state                       # nothing was written: the decision did not happen
                dec["budget_after"] = dec.get("new", budget)
        else:
            v["virtual_budget"] = dec["budget_after"]
    v.update(rs2)
    v["rows"] = (v.get("rows") or [])[-40:] + [table_row3(dec)]
    st["v3"] = v
    store.save(st)

    foot = [f"Window {a.astimezone(UK):%d %b %H:%M}-{b.astimezone(UK):%H:%M} UK (3 h ending 60 min before the "
            f"{mark.astimezone(UK):%H:%M} mark) | spend pro-rated from hourly Ads | GBP→USD {fx or '-'}",
            f"Floor ${floor:,.2f} = (NY-day Testing spend ${ny_spend:,.2f} + ${cfg.base:,.0f}/{nyc} x {rem} run hrs "
            f"left) x {1 + cfg.buffer:g} | live budget ${live_budget:,.0f} | mark in run hours: "
            f"{'yes' if snap.in_hours else 'no'}",
            f"Up: smoothed >= {cfg.up_roas:g}, spend >= ${cfg.up_min_spend:g}, orders >= {cfg.up_min_orders}, "
            f"x{cfg.first_mult:g} from base else x{cfg.step_mult:g} | down: smoothed < {cfg.down_roas:g}, spend >= "
            f"${cfg.down_min_spend:g}, /{cfg.down_div:g}; 2 in a row = base pace | prior {cfg.prior_roas:g} x "
            f"${cfg.prior_spend:g}" + (f" | last step-up mark {dt.datetime.fromisoformat(v['last_up_mark']).astimezone(UK):%d %b %H:%M}"
                                     if v.get("last_up_mark") else "")]
    rec = {"mode": "window", "ruleset": "v3", "live": live, "at": now_utc.isoformat(), "uk_now": uk_now.isoformat(),
           "mark": mark.isoformat(), "window": [a.isoformat(), b.isoformat()], "ny_date": ny_today.isoformat(),
           "ny_run_hours": nyc, "remaining_ny_run_hours": rem, "ny_spend_usd": ny_spend, "live_budget": live_budget,
           "campaign_status": camp["status"], "problems": problems, "manual_recent": manual, "fx_gbp_usd": fx,
           "last_hour_incomplete": incomplete, "decision": dec,
           "state": {k: val for k, val in v.items() if k != "rows"}}
    rec["notified"] = telegram(message3(live, uk_now, dec, v["rows"][-8:], foot))
    log_line(rec)
    return rec


def reset_run_v3(now_utc, cfg, live, store):
    uk_now = now_utc.astimezone(UK)
    camp, problems, sched = _ctx(now_utc)
    st = store.load()
    live_budget = camp["amount_micros"] / 1e6
    v = _v3_state(st, live_budget)
    budget = live_budget if live else (v.get("virtual_budget") or live_budget)
    manual = manual_changes(gads.budget_events(now_utc), st.get("writes"), now_utc)
    rules_state = {k: v[k] for k in new_state_v3() if k in v}
    dec, rs2 = reset_v3(cfg, rules_state, budget)
    dec["window"] = f"{uk_now:%H:%M} reset"
    if dec["action"] == "reset":
        if live and (manual or camp["status"] != "ENABLED" or problems):
            dec["would"] = {"action": "reset", "new": dec["budget_after"]}
            dec["action"], dec["budget_after"], rs2 = "paused", budget, rules_state
            dec["reason"] += " | paused: " + ("; ".join(manual) or camp["status"] or "; ".join(problems))
        elif live:
            if not _write(st, budget, dec["budget_after"], dec):
                rs2 = rules_state
                dec["budget_after"] = dec.get("new", budget)
        else:
            v["virtual_budget"] = dec["budget_after"]
    v.update(rs2)
    v["rows"] = (v.get("rows") or [])[-40:] + [table_row3(dec)]
    st["v3"] = v
    store.save(st)
    rec = {"mode": "reset", "ruleset": "v3", "live": live, "at": now_utc.isoformat(), "uk_now": uk_now.isoformat(),
           "live_budget": live_budget, "campaign_status": camp["status"], "problems": problems,
           "manual_recent": manual, "decision": dec}
    rec["notified"] = telegram(message3(live, uk_now, dec, v["rows"][-8:], [f"live budget ${live_budget:,.0f}"]))
    log_line(rec)
    return rec


# ==================================================================================================== rules v4
COLS4 = [("time", 9, "<"), ("spend£", 7, ">"), ("sales£", 7, ">"), ("blend", 5, ">"), ("new", 3, ">"),
         ("action", 9, "<"), ("old→new", 11, ">")]
LABEL4 = {"raise": "RAISE", "undo": "UNDO", "cut": "CUT 50%", "hold": "HOLD", "hold_gate": "HOLD gate",
          "hold_wait": "HOLD wait", "hold_floor": "HOLD min", "hold_cap": "HOLD cap", "eod_keep_capped": "EOD keep≤",
          "eod_keep_manual": "EOD owner", "hold_error": "NO DATA", "paused": "PAUSED", "eod_keep": "EOD keep",
          "eod_reset": "EOD reset", "write_failed": "WRITE ERR", "refused": "REFUSED", "restore": "RESTORE",
          "hold_morning": "HOLD am"}
CHANGE4 = ("raise", "restore", "undo", "cut", "eod_reset", "eod_keep", "eod_keep_capped")


def table_row4(d):
    n = lambda x, f="{:.2f}": "-" if x is None else f.format(x)          # noqa: E731
    o, nw = d["budget_before"], d["budget_after"]
    bud = f"{o:,.0f}→{nw:,.0f}" if abs(nw - o) >= 0.5 else f"{o:,.0f}"
    t = d["cutoff"].astimezone(UK)
    when = f"EOD {d['day'][8:10]}" if d["kind"] == "eod" else f"≤{t:%H:%M}"
    return {"time": when, "spend£": n(d.get("spend_gbp")), "sales£": n(d.get("sales_gbp")), "blend": n(d.get("blended")),
            "new": "-" if d["kind"] == "eod" else n(d.get("new_orders"), "{}"),
            "action": LABEL4.get(d["action"], d["action"].upper()), "old→new": bud}


def render_table4(rows):
    def line(vals):
        return " ".join(f"{str(vals[c])[:w]:{al}{w}}" for c, w, al in COLS4)
    return "\n".join([line({c: c for c, _, _ in COLS4})] + [line(r) for r in rows])


def message4(live, now_uk, dec, rows, foot):
    out = [f"<b>{html.escape(TITLE)} | v4 | {'LIVE' if live else 'DRY RUN'} | {now_uk:%a %d %b %H:%M} UK</b>",
           "<pre>" + html.escape(render_table4(rows)) + "</pre>"]
    a = dec["action"]
    if a in CHANGE4 and abs(dec["budget_after"] - dec["budget_before"]) >= 0.5:
        out.append(("Budget" if live else "Would set budget") +
                   f": ${dec['budget_before']:,.0f} → ${dec['budget_after']:,.0f} ({a})")
    out.append("Reason: " + html.escape(dec.get("reason", "")))
    out += ["• " + html.escape(r) for r in dec.get("reasons", [])]
    out += [html.escape(x) for x in foot if x]
    if live and dec.get("verified") is not None:
        out.append("Verified: " + ("yes" if dec["verified"] else "NO - check the account"))
    return "\n".join(out)


def new_state4():
    return {"virtual_budget": None, "days": {}, "eod": {}, "rows": []}


def _v4_figures(cfg, day, c, count_from_t, sched, now_utc, check_last_hour=True):
    """Read everything one v4 decision needs. API errors become `problems` (-> no change), never exceptions."""
    problems, info = [], {}
    a = uk_midnight(day)
    kept, excl, hours, rate = [], {}, {}, None
    shop = Shop("NEWLOLA")
    try:
        nodes = data4.store_orders(shop.gql, a, c)
        kept, excl = classify(nodes)
    except Exception as e:                    # noqa: BLE001
        problems.append(f"Shopify orders: {type(e).__name__}: {str(e)[:120]}")
    try:
        hours = data4.account_hours(a.astimezone(NY).date().isoformat(),
                                    (c - dt.timedelta(minutes=1)).astimezone(NY).date().isoformat())
    except Exception as e:                    # noqa: BLE001
        problems.append(f"Google Ads spend: {type(e).__name__}: {str(e)[:120]}")
    try:
        rate, rate_day, rate_src = data4.usd_gbp(day)
        info["usd_gbp"] = {"rate": rate, "rate_day": rate_day, "source": rate_src}
        if rate is None:
            problems.append("USD->GBP rate not available")
        elif not cfg.fx_min <= rate <= cfg.fx_max:
            problems.append(f"USD->GBP rate {rate} outside {cfg.fx_min:g}-{cfg.fx_max:g} - bad data")
            rate = None
    except Exception as e:                    # noqa: BLE001
        problems.append(f"USD->GBP rate: {type(e).__name__}")
    try:
        info["refunds_gbp"], info["refunds_n"] = refunds_between(data4.refund_orders(shop.gql, a), a, c)
    except Exception as e:                    # noqa: BLE001  (informational only: never blocks a decision)
        info["refunds_gbp"], info["refunds_n"] = None, None
        info["refunds_error"] = f"{type(e).__name__}"
    fig = figures(kept, hours, rate or 0.0, day, c, count_from_t or a)
    if check_last_hour and not problems and c - HOUR >= a and runs_at(c - HOUR, sched):
        hr = f"{(c - HOUR).astimezone(UK):%H:%M}-{c.astimezone(UK):%H:%M} UK"
        if fig["judged_hour_spend_usd"] <= 0:
            problems.append(f"no Ads spend reported for the ad hour {hr} - data incomplete")
        else:
            try:                              # B8: Testing itself must show spend for the judged ad hour
                h0 = c - HOUR
                tseg, _ = gads.testing_spend(h0.astimezone(NY).date().isoformat(), h0.astimezone(NY).date().isoformat())
                fig["judged_hour_testing_usd"] = round(float(tseg.get(h0, 0.0)), 2)
                if fig["judged_hour_testing_usd"] <= 0:
                    problems.append(f"no Testing spend reported for the ad hour {hr} - data incomplete or Testing "
                                    "not serving")
            except Exception as e:            # noqa: BLE001
                problems.append(f"Testing hourly spend: {type(e).__name__}")
    fig["excluded"] = excl
    fig.update(info)
    return fig, problems


def _alert_rec(base_rec, live, uk_now, note):
    base_rec["note"] = note
    base_rec["notified"] = telegram(f"{TITLE} | v4 | {'LIVE' if live else 'DRY RUN'} | {uk_now:%a %d %b %H:%M} UK\n"
                                    + note, html_mode=False)
    log_line(base_rec)
    return base_rec


def store_problems(store):
    """B4: why the state file cannot be trusted (missing / corrupt / not on the mounted volume), else []."""
    out = []
    stt = store.status()
    if stt == "corrupt":
        out.append(f"state file {store.path} does not parse")
    elif stt == "missing" and (os.environ.get("SURF4_NEW_STATE_OK") or "").strip() != "1":
        out.append(f"state file {store.path} is missing (set SURF4_NEW_STATE_OK=1 for one run to start a new one)")
    if not on_volume(store.path):
        out.append(f"state folder {store.path.parent} is not on a mounted volume (state would be lost on redeploy)")
    return out


def run_v4(now_utc, cfg, live, store):
    global _WROTE
    uk_now = now_utc.astimezone(UK)
    camp, cproblems, sched = _ctx(now_utc)
    kind, day, c = plan(now_utc, cfg, sched)
    live_budget = camp["amount_micros"] / 1e6
    base_rec = {"mode": kind, "ruleset": "v4", "live": live, "at": now_utc.isoformat(), "uk_now": uk_now.isoformat(),
                "uk_date": day.isoformat(), "cutoff": c.isoformat(), "live_budget": live_budget,
                "campaign_status": camp["status"], "problems_campaign": cproblems}
    if kind == "idle":
        base_rec["note"] = "no check for this cutoff"
        log_line(base_rec)
        return base_rec
    sp = store_problems(store)
    warnings = []
    if sp and live:                           # B4: live never decides on state it cannot trust; nothing is saved
        return _alert_rec(base_rec, live, uk_now, "NO CHANGE - HOLD: " + "; ".join(sp) + ". Fix the volume / state "
                          "file before the scaler can act.")
    if sp:
        warnings += ["WARNING (dry run continues): " + x for x in sp]
    st = store.load()
    v = st.get("v4") or new_state4()
    for k, val in new_state4().items():
        v.setdefault(k, val)
    if live and v.get("last_mode") != "live":
        # B5: first live run after dry runs - drop the dry-run day path (stack, evals, virtual budget, EOD marks), so
        # nothing the dry run decided is ever undone or replayed on the live budget
        v["days"], v["eod"], v["virtual_budget"] = {}, {}, None
        warnings.append("first LIVE run after dry runs: dry-run day state cleared, the bot starts from the live budget")
    v["last_mode"] = "live" if live else "dry"
    budget = live_budget if live else (v.get("virtual_budget") or live_budget)
    base_rec["budget"] = budget
    key = day.isoformat()
    new_ds = key not in v["days"]
    ds = v["days"].get(key) or new_day_state4()
    if kind == "eod_late" and key not in v["eod"]:
        v["eod"][key] = {"action": "missed", "at": now_utc.isoformat(), "budget_before": budget, "budget_after": budget}
        st["v4"] = v; store.save(st)
        return _alert_rec(base_rec, live, uk_now, f"END OF DAY {key} NOT DECIDED before the first ad hour (all runs "
                          f"00:50-06:50 failed?) - no change, budget stays ${budget:,.0f}")
    if kind == "eod_late" or (kind == "check" and c.isoformat() in ds.get("evals", [])) or \
            (kind == "eod" and key in v["eod"]):
        base_rec["note"] = "already decided for this cutoff / day - nothing to do (no double action)"
        if warnings:
            base_rec["warnings"] = warnings
            st["v4"] = v; store.save(st)
        log_line(base_rec)
        return base_rec
    if kind == "check" and new_ds:
        ds["start_budget"] = budget
    if kind == "check" and (new_ds or "carry" not in ds):
        # safe morning: yesterday's end-of-day "keep" left a carry in its eod record (records written before
        # 30 Nov 2026 have none -> no carry); a day state saved before then gets the key here
        ds["carry"] = (v["eod"].get((day - dt.timedelta(days=1)).isoformat()) or {}).get("carry") if cfg.safe_morning \
            else None

    status = camp["status"] if not cproblems else "MISCONFIGURED (" + "; ".join(cproblems) + ")"
    manual, mev, floor, extra, applied = [], [], None, {}, None
    try:
        hours_back = max(3, int((now_utc - uk_midnight(day)).total_seconds() // 3600) + 2)
        events = gads.budget_events(now_utc, hours=hours_back)
        manual = manual_changes(events, st.get("writes"), now_utc)
        mev = manual_events(events, st.get("writes"))
    except Exception as e:                    # noqa: BLE001
        manual = None; extra["manual_error"] = type(e).__name__
    if kind == "check" and live and mev:      # B3: the owner's change resets the day's undo stack / order count
        ds, applied = apply_manual(ds, day, mev)
    if kind == "check":
        ad_start = ad_day_start(day, sched)
        cf = count_from(ds, ad_start)
        fig, problems = _v4_figures(cfg, day, c, cf, sched, now_utc)
        try:
            ny_today = now_utc.astimezone(NY).date()
            ny_spend = gads.ny_day_spend(ny_today.isoformat())
            nyc, rem = len(ny_run_hours(ny_today, sched)), remaining_ny_run_hours(now_utc, sched)
            floor = ny_floor_value(cfg, ny_spend, nyc, rem)
            extra.update({"ny_date": ny_today.isoformat(), "testing_ny_spend_usd": ny_spend, "ny_run_hours": nyc,
                          "remaining_ny_run_hours": rem})
        except Exception as e:                # noqa: BLE001
            problems.append(f"NY-day Testing spend (floor): {type(e).__name__}")
    else:
        # end of day: the last hour ended >= 50 min ago (settled); a quiet 23:00 hour is not treated as missing data
        fig, problems = _v4_figures(cfg, day, uk_midnight(day + dt.timedelta(days=1)), None, sched, now_utc,
                                    check_last_hour=False)
    if manual is None:
        problems.append("budget change history not readable (manual-override check)")
        manual = []
    snap = Snap4(cutoff=fig["cutoff"], budget=budget, spend_gbp=fig["spend_gbp"], sales_gbp=fig["sales_gbp"],
                 new_orders=fig["new_orders"], blended=fig["_blended_raw"], is_check=True, floor=floor,
                 spend_usd=fig.get("spend_usd"),
                 problems=tuple(problems), live=live, manual_recent=tuple(manual), campaign_status=status)
    manual_today = [m for m in mev if m[0].astimezone(UK).date() == day]
    if kind == "check":
        dec, ds2 = decide_check(cfg, snap, ds)
    else:
        prev = (v["eod"].get((day - dt.timedelta(days=1)).isoformat()) or {}).get("budget_after")
        start = (v["days"].get(key) or {}).get("start_budget") or prev or cfg.base
        dec, ds2 = decide_eod(cfg, day, snap, False, manual_today=tuple(manual_today) if live else (),
                              start_budget=start), None
    dec["reasons"] = warnings + dec["reasons"]
    if applied:
        dec["reasons"].append(f"Manual budget change at {applied[0].astimezone(UK):%H:%M} UK (${applied[1]:,.0f}->"
                              f"${applied[2]:,.0f}): undo stack cleared, new orders now count from that moment")
    if not live and manual_today:
        dec["reasons"].append("manual budget change(s) today (" + "; ".join(
            f"{t.astimezone(UK):%H:%M} ${o:,.0f}->${n:,.0f}" for t, o, n, _ in manual_today) +
            ") - ignored in dry run (live would pause 60 min, clear the undo stack and skip the end-of-day reset)")

    judged = dec["action"] not in ("hold_error", "paused")
    change = dec["action"] in CHANGE4 and abs(dec["budget_after"] - budget) >= 0.5

    def commit(day_state, eod_rec):
        if kind == "check":
            v["days"][key] = day_state
        elif eod_rec is not None:
            v["eod"][key] = eod_rec
    eod_rec = ({"action": dec["action"], "blended": dec["blended"], "budget_before": budget,
                "budget_after": dec["budget_after"], "at": now_utc.isoformat()} if kind == "eod" and judged else None)
    if eod_rec is not None and dec.get("carry") is not None:
        eod_rec["carry"] = dec["carry"]
    if change and live:
        # mark the cutoff / day as decided BEFORE writing: a crash after the write can never cause a second write
        commit(ds2, eod_rec); st["v4"] = v; store.save(st)
        target, _WROTE = dec["budget_after"], None
        try:
            ok = _write(st, budget, target, dec)
        except Exception as e:                # noqa: BLE001
            ok = _after_write_error(st, budget, target, dec, e)
        if not ok:                            # nothing (known) changed: keep "judged" but undo the stack / wait effects
            dec["budget_after"] = dec.get("new", budget) if dec.get("new") is not None else budget
            if kind == "check":
                keep = dict(ds, evals=ds2["evals"]); commit(keep, None)
            else:                             # a reset is absolute (not x / ÷): safe to retry at the next run
                v["eod"].pop(key, None)
    else:
        if judged:
            commit(ds2, eod_rec)
        elif applied and kind == "check":
            v["days"][key] = ds               # keep the manual reset even when this check could not decide
        if change and not live:
            v["virtual_budget"] = dec["budget_after"]
    if kind == "eod" and judged:                 # the new UK day starts with an empty undo stack
        v["days"].pop((day + dt.timedelta(days=1)).isoformat(), None)
    v["rows"] = (v.get("rows") or [])[-40:] + [table_row4(dec)]
    v["days"] = {k: v["days"][k] for k in sorted(v["days"])[-10:]}
    v["eod"] = {k: v["eod"][k] for k in sorted(v["eod"])[-15:]}
    st["v4"] = v
    store.save(st)

    rate = (fig.get("usd_gbp") or {}).get("rate")
    end_lbl = ("24:00" if fig["cutoff"] == uk_midnight(fig["window_start"].astimezone(UK).date() + dt.timedelta(days=1))
               else f"{fig['cutoff'].astimezone(UK):%H:%M}")
    foot = [f"Window {fig['window_start'].astimezone(UK):%d %b %H:%M}-{end_lbl} UK "
            f"(through the last settled hour) | all-campaign spend ${fig['spend_usd']:,.2f} x {rate} USD→GBP "
            f"= £{fig['spend_gbp']:,.2f} | true sales £{fig['sales_gbp']:,.2f} ({fig['orders_day']} orders) | "
            f"refunds today (not subtracted) " + ("n/a" if fig.get("refunds_gbp") is None else
                                                  f"£{fig['refunds_gbp']:,.2f} ({fig['refunds_n']})"),
            f"Excluded orders: {fig.get('excluded') or 'none'}"]
    if kind == "check":
        foot.append(f"New orders since {fig['count_from'].astimezone(UK):%H:%M}: {fig['new_orders']} | stack "
                    f"{dec.get('stack', ds.get('stack'))} | wait {dec.get('wait', ds.get('wait'))} | gate £{cfg.gate_spend_gbp:g} | "
                    + (f"NY floor ${floor:,.2f}" if floor is not None else "NY floor n/a")
                    + (f" | cap ${cfg.max_budget:,.0f}" if cfg.max_budget > 0 else " | no cap"))
        if cfg.safe_morning:
            dsx = v["days"].get(key) or ds
            foot.append(f"Safe morning: no undo / cut up to {cfg.morning_end_uk:02d}:00 UK, then only with day spend >= "
                        f"£{cfg.cut_gate_gbp():g} | carry " + (f"${dsx['carry']:,.0f}" if dsx.get("carry") else "none")
                        + (" (restore decision taken)" if dsx.get("restore_done") else ""))
    elif cfg.safe_morning and dec.get("action") in ("eod_keep", "eod_keep_capped", "eod_reset"):
        foot.append("Safe morning: tomorrow starts at $" + f"{cfg.base:,.0f}" + (
            f", carry ${dec['carry']:,.0f} restored from {cfg.morning_end_uk:02d}:00 UK when the raise rule holds"
            if dec.get("carry") else ", no carry"))
    rec = dict(base_rec, figures={k: val for k, val in fig.items() if not k.startswith("_")}, decision=dec,
               manual_recent=manual, manual_today=[(t.isoformat(), o, n, cl) for t, o, n, cl in manual_today],
               floor=floor, problems=problems, warnings=warnings, **extra,
               day_state=v["days"].get(key) if kind == "check" else v["eod"].get(key))
    rec["foot"] = foot
    rec["notified"] = telegram(message4(live, uk_now, dec, v["rows"][-8:], foot))
    log_line(rec)
    return rec


def _after_write_error(st, old, new, dec, e):
    """B1: set_budget (or the verify read) raised. Re-read the budget and report what is TRUE.
    -> True when the new amount is in place (treated as a successful write)."""
    global _WROTE
    newm, oldm = int(round(new * 1e6)), int(round(old * 1e6))
    err = f"{type(e).__name__}: {str(e)[:150]}"
    returned = _WROTE is not None                # set_budget itself returned before the error
    try:
        now_m = gads.campaign()["amount_micros"]
    except Exception as e2:                   # noqa: BLE001
        now_m = None
        reread = f"re-read failed ({type(e2).__name__})"
    if now_m == newm or (now_m is None and returned):
        if not returned:
            st.setdefault("writes", []).append({"at": dt.datetime.now(UTC).isoformat(), "old_micros": oldm,
                                                "new_micros": newm})
            _WROTE = (float(old), float(new), dt.datetime.now(UTC).isoformat())
        dec["verified"] = True if now_m == newm else None
        dec.setdefault("reasons", []).append(
            f"budget write raised {err}, but " + (f"a re-read shows ${new:,.2f}: the write WAS applied" if now_m == newm
                                                  else f"set_budget had returned and {reread}: the write was sent, "
                                                       "NOT verified - check the account"))
        return True
    dec["would"] = {"action": dec["action"], "new": new}
    dec["action"] = "write_failed"
    if now_m == oldm:
        dec["new"] = old
        dec.setdefault("reasons", []).append(f"WRITE FAILED: {err} - a re-read shows the budget unchanged at ${old:,.2f}")
    elif now_m is None:
        dec["new"] = None
        dec.setdefault("reasons", []).append(f"WRITE FAILED: {err} - {reread}: the budget is UNKNOWN, check the account")
    else:
        dec["new"] = now_m / 1e6
        dec.setdefault("reasons", []).append(f"WRITE FAILED: {err} - a re-read shows ${now_m / 1e6:,.2f} (neither the old "
                                             f"${old:,.2f} nor the new ${new:,.2f}) - check the account")
    return False


def auto_mode(now_utc):
    uk = now_utc.astimezone(UK)
    if 5 <= uk.minute < 20:
        return "reset" if uk.hour == 0 else "idle"
    return "window"


def wrote_note():
    if _WROTE:
        o, n, at = _WROTE
        return (f"A budget write WAS made before the failure: ${o:,.0f} → ${n:,.0f} (at {at}). "
                "Check the account and the state file.")
    return "Nothing was written."


def main(argv=None):
    global _WROTE
    _WROTE = None
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=["auto", "window", "hourly", "reset"], default=os.environ.get("SURF_MODE") or "auto")
    a = ap.parse_args(argv)
    now = dt.datetime.now(UTC)
    uk = now.astimezone(UK)
    mode = {"hourly": "window"}.get(a.mode, a.mode)
    if mode == "auto":
        mode = auto_mode(now)
    live = live_mode()
    if ruleset() == "v4":                     # v4 plans every run by the clock itself (cutoff, check / end of day)
        try:
            run_v4(now, Cfg4.from_env(), live, Store())
            return 0
        except Exception as e:                # noqa: BLE001
            traceback.print_exc()
            msg = (f"{TITLE} | v4 | {'LIVE' if live else 'DRY RUN'} | {uk:%a %d %b %H:%M} UK\nFAILED: "
                   f"{type(e).__name__}: {str(e)[:300]}\n{wrote_note()}")
            log_line({"mode": "v4", "ruleset": "v4", "at": now.isoformat(), "live": live, "wrote": _WROTE,
                      "error": f"{type(e).__name__}: {str(e)[:300]}", "notified": telegram(msg, html_mode=False)})
            return 1
    if mode == "idle":
        log_line({"mode": "idle", "at": now.isoformat(), "uk_now": uk.isoformat(), "live": live,
                  "note": "the :05 run only resets at UK 00:05"})
        return 0
    try:
        if ruleset() == "v3":
            (window_run_v3 if mode == "window" else reset_run_v3)(now, CfgV3.from_env(), live, Store())
        else:
            cfg = Cfg.from_env()
            (window_run if mode == "window" else reset_run)(now, cfg, live, Store())
        return 0
    except Exception as e:                    # noqa: BLE001
        traceback.print_exc()
        msg = (f"{TITLE} | {ruleset()} | {'LIVE' if live else 'DRY RUN'} | {uk:%a %d %b %H:%M} UK\nFAILED ({mode}): "
               f"{type(e).__name__}: {str(e)[:300]}\n{wrote_note()}")
        log_line({"mode": mode, "at": now.isoformat(), "live": live, "error": f"{type(e).__name__}: {str(e)[:300]}",
                  "notified": telegram(msg, html_mode=False)})
        return 1


if __name__ == "__main__":
    sys.exit(main())
