# surf/rules4.py - rules v4 for the LolaLooks "surf scaler" (PMax | Testing | UK). Pure functions, no network.
# Selected with SURF_RULESET=v4 (v2 stays the default, v3 stays selectable). Owner spec 29 Nov 2026.
#
# METRIC  day blended = store TRUE sales of the UK day so far (GBP) / ALL Google Ads spend of account 7783704709 in
#         the same window (USD converted to GBP at the UK day's ECB USD->GBP rate; the rate is recorded).
#         TRUE sales = tst.py rules exactly (true_sales_* below): no test / cancelled / test-tag / old-order* /
#         #LLX4460 / #LLX4461 / store-credit orders; refunds NOT subtracted (reported separately); by createdAt.
# WINDOW  [UK midnight, C) where C = the last full hour whose Ads spend is settled = hour_of(now - SETTLE_MIN).
#         Measured (Railway v3 logs 27-29 Nov vs final Ads hourly data): ~20 min after an hour ends its spend is
#         95-100% reported (min 75%); ~50 min after, >= 98.7% in 27/28 cases. SETTLE_MIN = 35 makes the :50 cron run
#         judge C = that hour's start (the hour that ended 50 min earlier); the :05 / :20 runs of the next hour see
#         the same C and only catch up if the :50 run failed. Sales use the SAME cutoff C, so both sides of the ratio
#         cover the same minutes.
# CHECKS  one per cutoff C, for every C whose previous hour [C-1h, C) is a scheduled ad hour (live ad schedule,
#         read in New York time) and C is still the same UK day (UK 07-13, 14-16, 18-24 -> C = 08..13, 15, 16,
#         19..23). A cutoff is judged at most once (state "evals"), so the 3 cron runs per hour never double-act.
#   RAISE  blended >= 2.0 AND >= 2 new TRUE orders created since the last raise's cutoff (since the first ad hour
#          of the UK day if no raise yet) AND no wait pending -> budget x 1.5 (half-up to the dollar); push the old
#          budget on the day's stack.
#   HOLD   1.85 <= blended < 2.0, or < 2 new orders, or a wait pending.
#   UNDO   blended < 1.85 and day spend >= GBP 25 (minimum-data gate): pop the stack -> budget before the last raise;
#          stack empty (no raise today) -> cut 50%. Never below $300; never above the current budget; with
#          SURF4_NY_FLOOR=1 never below the NY-day floor (Testing NY-day spend + $300 pace for the remaining NY run
#          hours, +10%) so Google does not stop serving for the rest of the account day. The next judged check may
#          not raise (wait 1 check). An undo / cut that cannot lower the budget (already at $300 / the floor) is
#          "hold_floor": no change, no wait, the stack is kept.
#   GATE   blended < 1.85 but day spend < GBP 25: hold (no undo / cut) - an added safety.
# END OF DAY  first run with C in [UK midnight, first ad hour) of the next UK day (00:50 run; retries until 06:50;
#          a run after the first ad hour has started never changes the budget for the old day - "eod_late"):
#          full-day blended (00:00-24:00, settled) >= 2.0 -> keep the end budget; else reset to $300. At UK
#          00:50-04:59 that is NY 19:50-23:59 of the old account day (no Testing ad hours left), after 05:00 UK it is
#          the new NY day before its first ad hour (NY 02:00 = UK 07:00): either way the new amount is in place
#          before the first ad hour of the Google day that the next UK ad day falls in.
# SAFE MORNING (owner 30 Nov 2026, SURF4_SAFE_MORNING=1 default; 0 = the rules above unchanged):
#   - every UK day starts at the base $300: the end-of-day "keep" sets $300 and remembers the kept budget as `carry`
#     (eod record + the next day's state); a reset leaves no carry.
#   - cutoffs up to and including SURF4_MORNING_END_UK (12):00 UK: no undo / cut ("hold_morning"); raises x1.5 as usual.
#   - restore: the first check with cutoff >= 12:00 UK that meets the raise rule (>= 2.0, >= 2 new orders, no wait)
#     takes the day's one restore decision: carry > budget -> budget = carry in one step ("restore", pushed on the
#     stack like a raise, so an undo goes back); else a normal x1.5 raise. A manual budget change (live) drops the carry.
#   - undo / cut only for cutoffs after 12:00 UK and day spend >= max(SURF4_GATE_SPEND_GBP, SURF4_MIN_CUT_SPEND_GBP=60).
# SAFETY  any API error / missing data (incl. an ad hour with no Ads spend reported) -> no change, logged, not
#         marked judged (a later run in the same hour retries). No budget cap, no change limit.
import copy
import datetime as dt
import math
import os
from dataclasses import dataclass, field, fields

from .rules import HOUR, NY, UK, UTC, _hours_of, budget_floor, hour_of, ny_hour_runs, parse_ads_time, round_dollar

ENV_PREFIX = "SURF4_"


@dataclass
class Cfg4:
    base: float = 300.0            # SURF4_BASE: lowest budget ($) and the end-of-day reset value
    raise_roas: float = 2.0        # SURF4_RAISE_ROAS: day blended >= this (and enough orders) -> raise
    undo_roas: float = 1.85        # SURF4_UNDO_ROAS: day blended < this -> undo / cut
    keep_roas: float = 2.0         # SURF4_KEEP_ROAS: end of day blended >= this -> keep the budget, else reset
    raise_mult: float = 1.5        # SURF4_RAISE_MULT
    cut_mult: float = 0.5          # SURF4_CUT_MULT: no raise to undo today -> budget x this
    min_new_orders: int = 2        # SURF4_MIN_NEW_ORDERS: new TRUE orders since the last raise needed to raise
    gate_spend_gbp: float = 25.0   # SURF4_GATE_SPEND_GBP: day spend needed before an undo / cut is allowed
    wait_checks: int = 1           # SURF4_WAIT_CHECKS: judged checks after an undo / cut that may not raise
    settle_min: int = 35           # SURF4_SETTLE_MIN: cutoff C = hour_of(now - this)
    ny_floor: int = 1              # SURF4_NY_FLOOR: 1 = undo / cut never below the NY-day floor
    buffer: float = 0.10           # SURF4_BUFFER: NY-day floor buffer
    max_budget: float = 0.0        # SURF4_MAX_BUDGET: highest budget a raise may set (USD); 0 = no cap (owner rule)
    max_carry_mult: float = 0.0    # SURF4_MAX_CARRY_MULT: an end-of-day "keep" carries at most this x the day's
                                   # start budget into tomorrow; 0 = off (owner rule: keep the whole end budget)
    fx_min: float = 0.5            # SURF4_FX_MIN / SURF4_FX_MAX: a USD->GBP rate outside this range is bad data
    fx_max: float = 1.0
    safe_morning: int = 1          # SURF4_SAFE_MORNING: 1 = "safe morning" rules (owner 30 Nov 2026); 0 = v4 as before
    morning_end_uk: int = 12       # SURF4_MORNING_END_UK: cutoffs <= this UK hour = morning (no undo / cut); the
                                   # carry restore may happen from the cutoff at this hour on
    min_cut_spend_gbp: float = 60.0  # SURF4_MIN_CUT_SPEND_GBP: day spend needed before an undo / cut (safe morning)
    # DOUBLE (owner 1 Dec 2026): the first check of the UK day with day blended >= double_roas AND day ad spend >=
    # double_min_spend_usd doubles the budget once (no new-order condition); every later check uses the normal rules.
    double_roas: float = 3.0       # SURF4_DOUBLE_ROAS (0 = off)
    double_min_spend_usd: float = 100.0  # SURF4_DOUBLE_MIN_SPEND_USD: day account spend (USD) needed for the double
    double_mult: float = 2.0       # SURF4_DOUBLE_MULT

    @classmethod
    def from_env(cls, env=None):
        env = os.environ if env is None else env
        kw = {}
        for f in fields(cls):
            v = env.get(ENV_PREFIX + f.name.upper())
            if v not in (None, ""):
                kw[f.name] = int(float(v)) if isinstance(f.default, int) else float(v)
        c = cls(**kw)
        c.validate()
        return c

    def validate(self):
        if self.raise_mult <= 1:
            raise ValueError("SURF4_RAISE_MULT must be > 1")
        if not 0 < self.cut_mult < 1:
            raise ValueError("SURF4_CUT_MULT must be between 0 and 1")
        if self.undo_roas > self.raise_roas:
            raise ValueError("SURF4_UNDO_ROAS must be <= SURF4_RAISE_ROAS")
        if self.base < 300:
            raise ValueError("SURF4_BASE must be >= 300 (hard limit)")
        if self.raise_mult > 2:
            raise ValueError("SURF4_RAISE_MULT must be <= 2 (hard limit)")
        if self.min_new_orders < 0 or self.gate_spend_gbp < 0 or self.wait_checks < 0:
            raise ValueError("orders / gate / wait must be >= 0")
        if self.max_budget < 0 or (0 < self.max_budget < self.base):
            raise ValueError("SURF4_MAX_BUDGET must be 0 (no cap) or >= SURF4_BASE")
        if self.max_carry_mult < 0 or (0 < self.max_carry_mult < 1):
            raise ValueError("SURF4_MAX_CARRY_MULT must be 0 (off) or >= 1")
        if not 0 < self.fx_min < self.fx_max:
            raise ValueError("SURF4_FX_MIN must be > 0 and < SURF4_FX_MAX")
        if not 0 <= self.settle_min < 60:
            raise ValueError("SURF4_SETTLE_MIN must be 0-59")
        if self.safe_morning not in (0, 1):
            raise ValueError("SURF4_SAFE_MORNING must be 0 or 1")
        if not 1 <= self.morning_end_uk <= 23:
            raise ValueError("SURF4_MORNING_END_UK must be 1-23")
        if self.min_cut_spend_gbp < 0:
            raise ValueError("SURF4_MIN_CUT_SPEND_GBP must be >= 0")
        return self

    def cut_gate_gbp(self):
        """Day spend (GBP) needed before an undo / cut: the old GBP 25 gate, raised to SURF4_MIN_CUT_SPEND_GBP under
        the safe-morning rules."""
        return max(self.gate_spend_gbp, self.min_cut_spend_gbp) if self.safe_morning else self.gate_spend_gbp

    def phase(self, cutoff_utc):
        """'morning' (UK cutoff before morning_end_uk:00: no undo / cut, no restore yet), 'noon' (exactly morning_end_uk:00:
        restore allowed, still no undo / cut), 'day' (later: normal surfing). Always 'day' when safe_morning is off."""
        if not self.safe_morning:
            return "day"
        t = cutoff_utc.astimezone(UK)
        m, end = t.hour * 60 + t.minute, self.morning_end_uk * 60
        return "morning" if m < end else ("noon" if m == end else "day")


def cmp_round(x):
    """Ratios are compared after rounding to 6 decimals, so 2.0 computed as 1.9999999999 still counts as 2.0."""
    return None if x is None else round(x, 6)


# ==================================================================== TRUE sales (= tst.py, line for line)
EXCLUDED_NAMES = ("#LLX4460", "#LLX4461")
TEST_TAGS = ("test-order", "test_order", "test")
CREDIT_PREFIX = "CREDIT-"


def _amount(money):
    return float(money["shopMoney"]["amount"])


def order_lines(o):
    """tst.py lines(): [(product id, value after line discounts, list value)]."""
    return [((li.get("product") or {}).get("id"),
             _amount(li["originalTotalSet"]) - sum(_amount(a["allocatedAmountSet"]) for a in li.get("discountAllocations") or []),
             _amount(li["originalTotalSet"])) for li in o["lineItems"]["nodes"]]


def exclusion(o):
    """tst.py bad(): reason string or None. test flag, cancelled, test tag (case-insensitive exact), tag starting
    'old-order' (case as stored, like tst.py), #LLX4460 / #LLX4461."""
    if o.get("test"):
        return "test"
    if o.get("cancelledAt"):
        return "cancelled"
    tags = o.get("tags") or []
    if any(t.lower() in TEST_TAGS for t in tags):
        return "test_tag"
    if any(t.startswith("old-order") for t in tags):
        return "old_order"
    if o.get("name") in EXCLUDED_NAMES:
        return "excluded_name"
    return None


def is_store_credit(o):
    """tst.py credit(): CREDIT- code covering >= 50% of list value, or paid subtotal < 20% of list value."""
    L = order_lines(o)
    lst = sum(x[2] for x in L)
    sub = float(o["subtotalPriceSet"]["shopMoney"]["amount"])
    if lst <= 0:
        return False
    sh = sub / lst
    cr = any(c.upper().startswith(CREDIT_PREFIX) for c in o.get("discountCodes") or [])
    return (cr and 1 - sh >= 0.5) or sh < 0.2


def order_sales(o):
    """tst.py: the order total spread over its lines by value -> store total = total x (sum of positive line values /
    (that sum or 1)), i.e. the total when any line has value, else 0."""
    L = order_lines(o)
    tot = float(o["totalPriceSet"]["shopMoney"]["amount"])
    w = sum(max(x[1], 0) for x in L) or 1
    return sum(tot * max(v, 0) / w for _, v, _ in L)


def parse_ts(s):
    return dt.datetime.fromisoformat(str(s).replace("Z", "+00:00")).astimezone(UTC)


def classify(nodes):
    """Raw Shopify order nodes -> (kept [(created_utc, sales_gbp, name)], excluded {reason: count}). Refunds are NOT
    subtracted (owner rule)."""
    kept, excl = [], {}
    for o in nodes:
        why = exclusion(o) or ("store_credit" if is_store_credit(o) else None)
        if why:
            excl[why] = excl.get(why, 0) + 1
            continue
        kept.append((parse_ts(o["createdAt"]), order_sales(o), o.get("name")))
    return sorted(kept), excl


def refunds_between(nodes, a, b):
    """Informational: (GBP refunded, number of refunds) for refunds created in [a, b), test orders left out."""
    tot, n = 0.0, 0
    for o in nodes:
        if o.get("test"):
            continue
        for r in o.get("refunds") or []:
            if a <= parse_ts(r["createdAt"]) < b:
                tot += _amount(r["totalRefundedSet"]); n += 1
    return round(tot, 2), n


# ==================================================================== time / schedule
def uk_midnight(d):
    return dt.datetime(d.year, d.month, d.day, tzinfo=UK).astimezone(UTC)


def cutoff(now_utc, cfg):
    return hour_of(now_utc - dt.timedelta(minutes=cfg.settle_min))


def ad_hours(day, sched):
    """UTC starts of the hours of UK date `day` that are scheduled ad hours (schedule read in New York time)."""
    return [t for t in _hours_of(day, UK) if ny_hour_runs(t.astimezone(NY), sched)]


def ad_day_start(day, sched):
    h = ad_hours(day, sched)
    return h[0] if h else None


def check_cutoffs(day, sched):
    """Cutoffs C judged on UK date `day`: the end of every ad hour that ends inside the day (the hour ending at
    midnight is covered by the end-of-day decision)."""
    return [t + HOUR for t in ad_hours(day, sched) if (t + HOUR).astimezone(UK).date() == day]


def plan(now_utc, cfg, sched):
    """-> (kind, uk_date, C). kind: 'eod' (end of day for uk_date = the day before C's day), 'eod_late' (the end of
    day was not decided before the first ad hour started: too late, no change), 'check', or 'idle'."""
    c = cutoff(now_utc, cfg)
    d = c.astimezone(UK).date()
    mid = uk_midnight(d)
    start = ad_day_start(d, sched)
    eod_end = start if start is not None and start > mid else mid + HOUR
    if mid <= c < eod_end:
        return ("eod" if now_utc < eod_end else "eod_late"), d - dt.timedelta(days=1), c
    if c in check_cutoffs(d, sched):
        return "check", d, c
    return "idle", d, c


# ==================================================================== day figures
def spend_between(hours, a, b):
    """hours: {utc_hour_start: usd} (all campaigns) -> USD spent in hours starting in [a, b)."""
    return sum(float(v) for t, v in hours.items() if a <= t < b)


def figures(kept, hours, usd_gbp, day, c, count_from):
    a = uk_midnight(day)
    spend_usd = spend_between(hours, a, c)
    spend_gbp = spend_usd * usd_gbp
    sales = sum(v for t, v, _ in kept if a <= t < c)
    blended = sales / spend_gbp if spend_gbp > 0 else None
    return {"window_start": a, "cutoff": c, "spend_usd": round(spend_usd, 2), "usd_gbp": usd_gbp,
            "spend_gbp": round(spend_gbp, 2), "sales_gbp": round(sales, 2),
            "orders_day": sum(1 for t, _, _ in kept if a <= t < c),
            "count_from": count_from,
            "new_orders": sum(1 for t, _, _ in kept if count_from <= t < c),
            "blended": None if blended is None else round(blended, 4), "_blended_raw": blended,
            "judged_hour_spend_usd": round(spend_between(hours, c - HOUR, c), 2)}


def new_day_state():
    # carry: the budget yesterday's end-of-day "keep" remembered for today's restore (None = no carry);
    # restore_done: the one restore decision of the day was taken (day states saved before 30 Nov 2026 lack both keys)
    return {"stack": [], "last_raise_cutoff": None, "wait": 0, "evals": [], "raises": 0, "undos": 0, "cuts": 0,
            "manual_at": None, "start_budget": None, "carry": None, "restore_done": False,
            "double_done": False}


def count_from(day_state, ad_start):
    """New orders count from the latest of: the first ad hour, the last raise's cutoff, a manual budget change."""
    ds = day_state or {}
    c = [dt.datetime.fromisoformat(ds[k]) for k in ("last_raise_cutoff", "manual_at") if ds.get(k)]
    c += [ad_start] if ad_start is not None else []
    return max(c) if c else None


def manual_events(events, own_writes, slack_s=300):
    """Budget change_events that are NOT the scaler's own writes (same new amount within slack_s seconds) ->
    [(utc_time, old_usd, new_usd, client)] oldest first (no e-mail addresses kept)."""
    out = []
    for r in events or []:
        e = r.get("changeEvent", r)
        t = parse_ads_time(e["changeDateTime"])
        new = int(((e.get("newResource") or {}).get("campaignBudget") or {}).get("amountMicros", -1))
        old = int(((e.get("oldResource") or {}).get("campaignBudget") or {}).get("amountMicros", -1))
        mine = any(abs((dt.datetime.fromisoformat(w["at"]) - t).total_seconds()) <= slack_s and int(w["new_micros"]) == new
                   for w in own_writes or [])
        if not mine:
            out.append((t, old / 1e6, new / 1e6, e.get("clientType", "?")))
    return sorted(out)


def apply_manual(day_state, day, mevents):
    """B3: a manual budget change on UK date `day` that this day state has not seen yet clears the undo stack and
    restarts the new-order count from that moment (the bot carries on from the owner's budget). -> (state, applied)"""
    ds = dict(day_state)
    todays = [m for m in mevents if m[0].astimezone(UK).date() == day]
    if not todays:
        return ds, None
    last = todays[-1]
    seen = ds.get("manual_at")
    if seen and dt.datetime.fromisoformat(seen) >= last[0]:
        return ds, None
    ds["stack"], ds["manual_at"], ds["wait"] = [], last[0].isoformat(), 0
    ds["carry"] = None                        # the owner set the budget: no automatic restore to yesterday's carry
    return ds, last


def ny_floor_value(cfg, testing_ny_spend_usd, ny_run_hours, remaining):
    """The v2/v3 NY-day floor, only while the account day still has run hours; else None."""
    if not cfg.ny_floor or remaining <= 0:
        return None
    return budget_floor(testing_ny_spend_usd, cfg.base, ny_run_hours, remaining, cfg.buffer)


# ==================================================================== decisions
@dataclass
class Snap4:
    cutoff: dt.datetime
    budget: float                  # current budget (live, or the dry-run virtual budget), USD
    spend_gbp: float = 0.0
    sales_gbp: float = 0.0
    new_orders: int = 0
    blended: float = None          # sales / spend (None when spend is 0)
    is_check: bool = True          # C ends a scheduled ad hour of the day
    floor: float = None            # NY-day floor (USD) or None
    problems: tuple = ()           # API errors / missing data -> no change
    live: bool = False
    manual_recent: tuple = ()
    campaign_status: str = "ENABLED"
    spend_usd: float = None        # day account spend in USD (for the double rule); None = unknown -> no double


def _base_dec(s, kind):
    return {"kind": kind, "cutoff": s.cutoff, "action": "hold", "budget_before": s.budget, "budget_after": s.budget,
            "blended": None if s.blended is None else round(s.blended, 4), "spend_gbp": round(s.spend_gbp, 2),
            "sales_gbp": round(s.sales_gbp, 2), "new_orders": s.new_orders, "floor": s.floor, "reason": "",
            "reasons": [], "would": None}


def _down_target(cfg, s, raw):
    """Undo / cut target: >= base, >= NY floor (if any), never above the current budget."""
    t = max(raw, cfg.base)
    if s.floor is not None:
        t = max(t, float(math.ceil(round(s.floor, 6))))
    return min(s.budget, t)


def decide_check(cfg, s, state):
    """One hourly check -> (decision, new day state). Pure."""
    st = copy.deepcopy(state) if state else new_day_state()
    for k, v in new_day_state().items():
        st.setdefault(k, copy.deepcopy(v))
    d = _base_dec(s, "check")
    key = s.cutoff.isoformat()
    b = cmp_round(s.blended)
    if not s.is_check:
        d["action"], d["reason"] = "no_check", "cutoff does not end a scheduled ad hour of the UK day: no check"
        return d, st
    if key in st["evals"]:
        d["action"], d["reason"] = "already_evaluated", "this cutoff was already judged this hour (no double action)"
        return d, st
    if s.problems:
        d["action"], d["reason"] = "hold_error", "NO CHANGE - data problem: " + "; ".join(s.problems)
        return d, st
    if s.live and (s.manual_recent or s.campaign_status != "ENABLED"):
        why = (f"campaign is {s.campaign_status}" if s.campaign_status != "ENABLED" else
               "budget changed manually in the last 60 min (" + "; ".join(s.manual_recent) + ")")
        d["action"], d["reason"] = "paused", f"NO CHANGE - paused: {why}"
        return d, st
    if b is None:
        d["action"], d["reason"] = "hold_error", "NO CHANGE - day spend is 0, blended undefined"
        return d, st

    waiting = st["wait"] > 0
    st["wait"] = max(0, st["wait"] - 1)
    st["evals"] = st["evals"][-47:] + [key]
    m = f"day blended {b:.2f} on £{s.spend_gbp:,.2f} spend / £{s.sales_gbp:,.2f} true sales, {s.new_orders} new orders"
    act, new = "hold", s.budget
    phase = cfg.phase(s.cutoff)
    gate = cfg.cut_gate_gbp()
    carry = st.get("carry")
    if b < cfg.undo_roas and phase != "day":
        act = "hold_morning"
        d["reason"] = (f"{m}: < {cfg.undo_roas:g} but safe morning (cutoffs up to {cfg.morning_end_uk:02d}:00 UK) -> "
                       "hold (no undo / cut before the afternoon)")
    elif b < cfg.undo_roas:
        if s.spend_gbp < gate:
            act = "hold_gate"
            d["reason"] = (f"{m}: < {cfg.undo_roas:g} but day spend £{s.spend_gbp:,.2f} < £{gate:g} "
                           "minimum-data gate -> hold (no undo / cut)")
        else:
            undo = bool(st["stack"])
            raw = float(st["stack"][-1]) if undo else round_dollar(s.budget * cfg.cut_mult)
            new = _down_target(cfg, s, raw)
            if abs(new - s.budget) < 0.5:
                # nothing can be lowered (already $300, or the NY-day floor is at / above the budget): no change,
                # no wait, the stack is kept for the next check
                act = "hold_floor"
                d["reason"] = (f"{m}: < {cfg.undo_roas:g} -> {'undo' if undo else 'cut'} wanted (${raw:,.0f}) but the "
                               f"budget ${s.budget:,.0f} is already at the lowest allowed (${cfg.base:,.0f}"
                               + (f" / NY-day floor ${s.floor:,.2f}" if s.floor is not None else "") + ") -> hold")
            else:
                if undo:
                    st["stack"].pop(); act = "undo"; st["undos"] += 1
                    d["reason"] = f"{m}: < {cfg.undo_roas:g} -> undo the last raise, back to ${raw:,.0f}"
                else:
                    act = "cut"; st["cuts"] += 1
                    d["reason"] = f"{m}: < {cfg.undo_roas:g}, no raise to undo today -> cut x{cfg.cut_mult:g} = ${raw:,.0f}"
                if abs(new - raw) >= 0.5:
                    d["reason"] += (f", held at ${new:,.0f} (never below ${cfg.base:,.0f}"
                                    + (f" / NY-day floor ${s.floor:,.2f}" if s.floor is not None else "") + ")")
                st["wait"] = cfg.wait_checks
                d["reason"] += f"; no raise at the next {cfg.wait_checks} check(s)" if cfg.wait_checks else ""
    elif (cfg.double_roas > 0 and b >= cfg.double_roas and not st.get("double_done") and not waiting
          and s.spend_usd is not None and s.spend_usd >= cfg.double_min_spend_usd):
        # DOUBLE: once per UK day, no new-order condition; counts as a raise (an undo goes back to the budget before it)
        want = round_dollar(s.budget * cfg.double_mult)
        capped = cfg.max_budget > 0 and want > cfg.max_budget
        new = max(s.budget, float(cfg.max_budget)) if capped else want
        st["double_done"] = True
        if abs(new - s.budget) < 0.5:
            act, new = "hold_cap", s.budget
            d["reason"] = f"{m}: double conditions met but the budget is already at the cap -> hold"
        else:
            act = "double"
            if phase != "morning" and cfg.safe_morning and not st["restore_done"] and not \
                    (carry and float(carry) > new + 0.5):
                st["restore_done"] = True
            st["stack"].append(float(s.budget)); st["raises"] += 1
            st["last_raise_cutoff"] = key
            d["reason"] = (f"{m}: >= {cfg.double_roas:g} on ${s.spend_usd:,.2f} day spend (>= "
                           f"${cfg.double_min_spend_usd:,.0f}) -> double x{cfg.double_mult:g} (once today)"
                           + (f", capped at SURF4_MAX_BUDGET ${new:,.0f}" if capped else ""))
    elif b >= cfg.raise_roas:
        if s.new_orders < cfg.min_new_orders:
            d["reason"] = f"{m}: >= {cfg.raise_roas:g} but {s.new_orders} new orders < {cfg.min_new_orders} -> hold"
        elif waiting:
            act = "hold_wait"
            d["reason"] = f"{m}: >= {cfg.raise_roas:g} but this is the check right after an undo / cut -> wait, hold"
        elif phase != "morning" and cfg.safe_morning and not st["restore_done"] and carry and \
                (min(float(carry), float(cfg.max_budget)) if cfg.max_budget > 0 else float(carry)) > s.budget + 0.5:
            # restore: the first afternoon check that meets the raise rule jumps straight to yesterday's carry (once)
            new = min(float(carry), float(cfg.max_budget)) if cfg.max_budget > 0 else float(carry)
            act = "restore"
            st["restore_done"] = True
            st["stack"].append(float(s.budget)); st["raises"] += 1
            st["last_raise_cutoff"] = key
            d["reason"] = (f"{m}: >= {cfg.raise_roas:g} and >= {cfg.min_new_orders} new orders, first such check from "
                           f"{cfg.morning_end_uk:02d}:00 UK -> restore yesterday's kept budget ${float(carry):,.0f}"
                           + (f", capped at SURF4_MAX_BUDGET ${new:,.0f}" if new < float(carry) - 0.5 else "")
                           + " (counts as a raise: an undo goes back to "
                           f"${s.budget:,.0f})")
        else:
            if phase != "morning" and cfg.safe_morning and not st["restore_done"]:
                # the first afternoon check that meets the raise rule takes the day's one restore decision: no carry,
                # or the budget is already at / above it -> a normal x1.5 raise and no restore later today
                st["restore_done"] = True
            want = round_dollar(s.budget * cfg.raise_mult)
            capped = cfg.max_budget > 0 and want > cfg.max_budget
            new = max(s.budget, float(cfg.max_budget)) if capped else want
            if abs(new - s.budget) < 0.5:
                act, new = "hold_cap", s.budget
                d["reason"] = (f"{m}: raise conditions met but the budget ${s.budget:,.0f} is already at the cap "
                               f"SURF4_MAX_BUDGET ${cfg.max_budget:,.0f} -> hold")
            else:
                act = "raise"
                st["stack"].append(float(s.budget)); st["raises"] += 1
                st["last_raise_cutoff"] = key
                d["reason"] = (f"{m}: >= {cfg.raise_roas:g} and >= {cfg.min_new_orders} new orders -> raise "
                               f"x{cfg.raise_mult:g}" + (f", capped at SURF4_MAX_BUDGET ${new:,.0f}" if capped else ""))
    else:
        d["reason"] = f"{m}: between {cfg.undo_roas:g} and {cfg.raise_roas:g} -> hold"
    d["action"], d["budget_after"] = act, float(new)
    d["stack"], d["wait"] = list(st["stack"]), st["wait"]
    if cfg.safe_morning:
        d["phase"], d["carry"], d["restore_done"] = phase, st.get("carry"), st["restore_done"]
    return d, st


def decide_eod(cfg, day, s, done, manual_today=(), start_budget=None):
    """End of UK day `day` (s = full-day figures, cutoff = next UK midnight or later) -> decision.
    manual_today (live only): manual budget changes of that UK day -> the owner's budget is kept (no reset).
    start_budget: the day's start budget, for SURF4_MAX_CARRY_MULT."""
    d = _base_dec(s, "eod")
    d["day"] = day.isoformat()
    b = cmp_round(s.blended)
    if done:
        d["action"], d["reason"] = "eod_done", f"end of day {day} already decided"
        return d
    if s.problems:
        d["action"], d["reason"] = "hold_error", "NO CHANGE - data problem: " + "; ".join(s.problems)
        return d
    if s.live and (s.manual_recent or s.campaign_status != "ENABLED"):
        why = (f"campaign is {s.campaign_status}" if s.campaign_status != "ENABLED" else
               "budget changed manually in the last 60 min (" + "; ".join(s.manual_recent) + ")")
        d["action"], d["reason"] = "paused", f"NO CHANGE - paused: {why}"
        return d
    if s.live and manual_today:
        t, o, n, _ = manual_today[-1]
        d["action"] = "eod_keep_manual"
        d["reason"] = (f"the owner changed the budget manually on {day} (last at {t.astimezone(UK):%H:%M} UK, "
                       f"${o:,.0f}->${n:,.0f}) -> end-of-day reset SKIPPED, keeping ${s.budget:,.0f}")
        return d
    if b is None:
        d["action"], d["reason"] = "hold_error", "NO CHANGE - no Ads spend recorded for the day, blended undefined"
        return d
    m = f"{day} full-day blended {b:.2f} (£{s.sales_gbp:,.2f} / £{s.spend_gbp:,.2f})"
    if b >= cfg.keep_roas:
        d["action"], d["reason"] = "eod_keep", f"{m} >= {cfg.keep_roas:g} -> keep ${s.budget:,.0f} for tomorrow"
        if cfg.max_carry_mult > 0 and start_budget:
            lim = max(cfg.base, round_dollar(cfg.max_carry_mult * start_budget))
            if s.budget > lim + 0.5:
                d["action"], d["budget_after"] = "eod_keep_capped", float(lim)
                d["reason"] = (f"{m} >= {cfg.keep_roas:g} -> keep, but SURF4_MAX_CARRY_MULT {cfg.max_carry_mult:g} x the "
                               f"day's start ${start_budget:,.0f} limits tomorrow to ${lim:,.0f}")
        if cfg.safe_morning:
            # safe morning: the kept budget is remembered as tomorrow's carry (restored from the afternoon when the
            # raise rule holds); tomorrow still starts at the base
            d["carry"] = float(d["budget_after"])
            d["budget_after"] = float(cfg.base)
            d["reason"] += (f"; safe morning: carry ${d['carry']:,.0f} for tomorrow's restore, tomorrow starts at the "
                            f"base ${cfg.base:,.0f}")
    else:
        d["action"], d["budget_after"] = "eod_reset", float(cfg.base)
        d["reason"] = f"{m} < {cfg.keep_roas:g} -> reset to ${cfg.base:,.0f}"
        if cfg.safe_morning:
            d["carry"] = None
            d["reason"] += " (no carry for tomorrow)"
    return d
