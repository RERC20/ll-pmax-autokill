# surf/data4.py - network reads for rules v4 (read only; the one budget write stays in gads.set_budget).
#   store_orders   Shopify orders created in [a, b) with exactly the fields tst.py reads (+ every line item)
#   refund_orders  orders updated since a, with their refunds (informational only)
#   account_hours  ALL-campaign hourly Google Ads spend of the account (customer resource), {utc_hour: usd}
#   usd_gbp        ECB USD->GBP rate for a UK date (same source as hourly.py / the daily PnL)
import datetime as dt

from . import hourly
from .rules import NY, UTC

ORDER_NODE = ("id name createdAt processedAt test cancelledAt tags discountCodes totalPriceSet{shopMoney{amount}} "
              "subtotalPriceSet{shopMoney{amount}} lineItems(first:50){pageInfo{hasNextPage endCursor} nodes{"
              "product{id} originalTotalSet{shopMoney{amount}} discountAllocations{allocatedAmountSet{shopMoney{amount}}}}}")
ORDERS_Q = ("query($c:String,$q:String){orders(first:50,after:$c,sortKey:CREATED_AT,query:$q){"
            "pageInfo{hasNextPage endCursor} nodes{" + ORDER_NODE + "}}}")
LINES_Q = ("query($id:ID!,$c:String){order(id:$id){lineItems(first:50,after:$c){pageInfo{hasNextPage endCursor} nodes{"
           "product{id} originalTotalSet{shopMoney{amount}} discountAllocations{allocatedAmountSet{shopMoney{amount}}}}}}}")
REFUNDS_Q = ("query($c:String,$q:String){orders(first:100,after:$c,query:$q){pageInfo{hasNextPage endCursor} "
             "nodes{name test refunds{createdAt totalRefundedSet{shopMoney{amount}}}}}}")


def iso(t):
    return t.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _pages(gql, q, query, max_pages=200):
    out, cur = [], None
    for _ in range(max_pages):
        page = gql(q, {"c": cur, "q": query})["orders"]
        out += page["nodes"]
        if not page["pageInfo"]["hasNextPage"]:
            return out
        cur = page["pageInfo"]["endCursor"]
    raise RuntimeError("Shopify: too many order pages")


def store_orders(gql, a_utc, b_utc):
    """gql(query, variables) -> data dict (surf.shop.Shop.gql). Every line item is fetched (paged past 50)."""
    nodes = _pages(gql, ORDERS_Q, f"created_at:>='{iso(a_utc)}' created_at:<'{iso(b_utc)}'")
    for o in nodes:
        li = o["lineItems"]
        nxt, cur = (li.get("pageInfo") or {}).get("hasNextPage"), (li.get("pageInfo") or {}).get("endCursor")
        while nxt:
            x = gql(LINES_Q, {"id": o["id"], "c": cur})["order"]["lineItems"]
            li["nodes"] += x["nodes"]
            nxt, cur = x["pageInfo"]["hasNextPage"], x["pageInfo"]["endCursor"]
    return nodes


def refund_orders(gql, a_utc):
    return _pages(gql, REFUNDS_Q, f"updated_at:>='{iso(a_utc)}'")


def account_hours(ny_from, ny_to, a=None):
    """ALL campaigns of the account, hourly: {utc_hour_start: usd} for NY dates [ny_from, ny_to]."""
    a = a or hourly.ADS
    rows = a.search("SELECT segments.date, segments.hour, metrics.cost_micros FROM customer "
                    f"WHERE segments.date BETWEEN '{ny_from}' AND '{ny_to}'")
    out = {}
    for r in rows:
        s = r.get("segments", {})
        y, m, d = map(int, s["date"].split("-"))
        t = dt.datetime(y, m, d, int(s.get("hour", 0) or 0), tzinfo=NY).astimezone(UTC)
        out[t] = out.get(t, 0.0) + int(r.get("metrics", {}).get("costMicros", 0)) / 1e6
    return out


def usd_gbp(uk_date):
    """(rate, rate_day, source) USD->GBP for a UK date; rate None when no source answered."""
    rates, src = hourly.fx_rates(uk_date, uk_date)
    v = rates.get(uk_date.isoformat(), {}).get("usd_gbp")
    return (v[0], v[1], src.get("usd_gbp")) if v else (None, None, src.get("usd_gbp"))
