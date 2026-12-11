from datetime import date, datetime, timedelta
from decimal import Decimal as D, ROUND_HALF_UP
from zoneinfo import ZoneInfo
import calendar
IST = ZoneInfo("Asia/Kolkata")
RUN = date(2026, 12, 11)
NKEYS = 0
def K(v):
    global NKEYS
    NKEYS += 1
    return v
def inr(n):
    n = D(str(n))
    neg = n < 0; n = abs(n)
    whole = int(n); frac = n - whole
    s = str(whole)
    if len(s) > 3:
        head, tail = s[:-3], s[-3:]
        parts = []
        while len(head) > 2:
            parts.insert(0, head[-2:]); head = head[:-2]
        if head: parts.insert(0, head)
        s = ",".join(parts) + "," + tail
    if frac:
        s += "." + str(frac.quantize(D("0.01"), ROUND_HALF_UP))[2:]
    return ("-" if neg else "") + "₹" + s
def conv(y, mo, d, h, mi, src, dst="Asia/Kolkata"):
    t = datetime(y, mo, d, h, mi, tzinfo=ZoneInfo(src)).astimezone(ZoneInfo(dst))
    return t.strftime("%d %b %H:%M")
def wd_add(d0, n):
    d = d0
    while n:
        d += timedelta(days=1)
        if d.weekday() < 5: n -= 1
    return d
def emi(p, rate, n):
    r = D(rate) / 1200
    f = (1 + r) ** n
    return (D(p) * r * f / (f - 1)).quantize(D("0.01"), ROUND_HALF_UP)
def fmt(d): return d.strftime("%a %d %b %Y")
def nth_sat(y, m, n):
    sats = [d for d in calendar.Calendar().itermonthdates(y, m) if d.month == m and d.weekday() == 5]
    return sats[n - 1]
