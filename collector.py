#!/usr/bin/env python3
"""Private Cloudflare RUM daily archive. Python 3.9+; no dependencies."""
import argparse
import collections
import csv
import datetime as dt
import fcntl
import io
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import time
import urllib.error
import urllib.request

UTC = dt.timezone.utc
DAY = dt.timedelta(days=1)
ENDPOINT = "https://api.cloudflare.com/client/v4/graphql"
SCHEMA = 1
EXACT = "exact"
MAX_LIMIT = 1000
STATUSES = {EXACT, "no_record", "sampled", "partial_interval", "ambiguous_tag",
            "invalid_row", "api_error", "row_limit", "budget_exhausted"}
ALIASES = {
    EXACT: "已核实未抽样", "no_record": "无记录（未证明零流量）",
    "sampled": "有抽样", "partial_interval": "分段未齐",
    "ambiguous_tag": "多属性/重复风险", "invalid_row": "口径未核实",
    "api_error": "接口失败", "row_limit": "接口行数触顶",
    "budget_exhausted": "达到请求预算", "not_collected": "未采集",
}


def parse_date(s):
    v = dt.date.fromisoformat(s)
    if v.isoformat() != s:
        raise ValueError("date must be YYYY-MM-DD")
    return v


def midnight(d):
    return dt.datetime.combine(d, dt.time(), UTC)


def iso(t):
    return t.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def canonical(s):
    if not isinstance(s, str):
        return ""
    h = s.strip().lower().rstrip(".")
    return h[4:] if h.startswith("www.") else h


def load_roster(path, expected):
    out = []
    name_re = re.compile(r"(?=^.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        try:
            d = canonical(line.strip().encode("idna").decode("ascii"))
        except UnicodeError:
            raise ValueError("roster contains an invalid IDN") from None
        if not name_re.fullmatch(d):
            raise ValueError("roster contains an invalid hostname")
        out.append(d)
    if len(out) != expected or len(set(out)) != len(out):
        raise ValueError(f"roster needs {expected} unique domains; found {len(out)} rows, {len(set(out))} unique")
    return sorted(out)


def secure_dir(path):
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    if path.stat().st_mode & 0o077:
        raise ValueError(f"output directory must be private (chmod 700): {path}")


def atomic(path, data):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=".", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def write_json(path, value):
    atomic(path, (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))


def write_csv(path, fields, rows):
    s = io.StringIO(newline="")
    w = csv.DictWriter(s, fieldnames=fields, extrasaction="ignore")
    w.writeheader()
    w.writerows(rows)
    atomic(path, s.getvalue().encode("utf-8-sig"))


class FetchError(Exception):
    def __init__(self, kind):
        self.kind = kind
        super().__init__(kind)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class Api:
    """No network calls in fixture mode; avoid printing API responses/tokens."""
    def __init__(self, account, fixture, timeout, budget):
        self.account = account
        self.fixture = fixture
        self.timeout = timeout
        self.remaining = budget
        self.calls = 0
        self.token = None
        if fixture is None:
            if not re.fullmatch(r"[a-fA-F0-9]{32}", account or ""):
                raise ValueError("set CLOUDFLARE_ACCOUNT_ID to the 32-character account ID")
            self.token = os.environ.get("CLOUDFLARE_API_TOKEN")
            if not self.token or not re.fullmatch(r"[A-Za-z0-9_\-]{20,256}", self.token):
                raise ValueError("provide read-only CLOUDFLARE_API_TOKEN via runtime environment")
            self.opener = urllib.request.build_opener(NoRedirect)
        else:
            self.cases = {}
            for case in fixture["cases"]:
                k = (case["start"], case["end"], tuple(sorted(case["domains"])))
                if k in self.cases:
                    raise ValueError("duplicate fixture case")
                self.cases[k] = case

    def tick(self):
        if self.remaining <= 0:
            raise FetchError("budget_exhausted")
        self.remaining -= 1
        self.calls += 1

    def fetch(self, domains, start, end):
        if self.fixture is not None:
            self.tick()
            k = (iso(start), iso(end), tuple(sorted(domains)))
            if k not in self.cases:
                raise ValueError(f"fixture query not covered: {k}")
            case = self.cases[k]
            if "error" in case:
                raise FetchError(case["error"])
            rows = case["rows"]
        else:
            hosts = sorted(h for d in domains for h in (d, "www." + d))
            query = ("query GeoSpage($account:String!,"
                     "$filter:AccountRumPageloadEventsAdaptiveGroupsFilter_InputObject!)"
                     "{viewer{accounts(filter:{accountTag:$account}){"
                     "rumPageloadEventsAdaptiveGroups(limit:" + str(MAX_LIMIT) + ",filter:$filter)"
                     "{count avg{sampleInterval} sum{visits} dimensions{requestHost siteTag bot}}"
                     "}}}")
            variables = {"account": self.account, "filter": {"datetime_geq": iso(start),
                         "datetime_lt": iso(end), "requestHost_in": hosts}}
            request = urllib.request.Request(
                ENDPOINT, data=json.dumps({"query": query, "variables": variables}).encode(),
                headers={"Authorization": "Bearer " + self.token, "Content-Type": "application/json",
                         "Accept": "application/json"}, method="POST")
            response = None
            for retry in range(3):
                self.tick()
                try:
                    with self.opener.open(request, timeout=self.timeout) as f:
                        response = json.loads(f.read(8 * 1024 * 1024))
                    break
                except urllib.error.HTTPError as e:
                    if e.code not in (429, 500, 502, 503, 504) or retry == 2:
                        raise FetchError("api_error") from None
                    wait = e.headers.get("Retry-After", "")
                    time.sleep(min(30, int(wait)) if wait.isdigit() else 2 ** retry)
                except (OSError, ValueError):
                    if retry == 2:
                        raise FetchError("api_error") from None
                    time.sleep(2 ** retry)
            if not isinstance(response, dict) or response.get("errors"):
                raise FetchError("api_error")
            try:
                accounts = response["data"]["viewer"]["accounts"]
                if len(accounts) != 1:
                    raise ValueError("expected a single account")
                rows = accounts[0]["rumPageloadEventsAdaptiveGroups"]
            except (ValueError, KeyError, TypeError):
                raise FetchError("api_error") from None
        if not isinstance(rows, list):
            raise FetchError("invalid_row")
        if len(rows) >= MAX_LIMIT:
            raise FetchError("row_limit")
        return rows


def result(status, pv=None, visits=None, source="direct", tags=(), pieces=1):
    return {"status": status, "pv": pv, "visits": visits, "method": source,
            "site_tags": sorted(tags), "segments": pieces}


def integer(x):
    return type(x) is int and x >= 0


def summarize(rows):
    if not rows:
        return result("no_record")
    tags = set()
    keys = set()
    pv = visits = 0
    for row in rows:
        try:
            d = row["dimensions"]
            h, t, bot = d["requestHost"], d["siteTag"], d["bot"]
            weight = row["avg"]["sampleInterval"]
            p, v = row["count"], row["sum"]["visits"]
            if not isinstance(h, str) or not isinstance(t, str) or not t or type(bot) is not int or bot not in (0, 1):
                return result("invalid_row")
            if type(weight) not in (int, float) or weight < 1:
                return result("invalid_row")
            if weight != 1:
                return result("sampled")
            if not integer(p) or not integer(v) or v > p:
                return result("invalid_row")
            key = (h.lower().rstrip("."), t, bot)
            if key in keys:
                return result("invalid_row")
            keys.add(key)
            tags.add(t)
            if bot == 0:
                pv += p
                visits += v
        except (KeyError, TypeError):
            return result("invalid_row")
    if len(tags) != 1:
        return result("ambiguous_tag", tags=tags)
    # Exact bot-only rows show an observed scope; empty API responses alone are never zero.
    return result(EXACT, pv, visits, tags=tags)


def query_results(api, names, start, end):
    try:
        rows = api.fetch(names, start, end)
    except FetchError as e:
        if e.kind == "row_limit" and len(names) > 1:
            m = len(names) // 2
            return {**query_results(api, names[:m], start, end),
                    **query_results(api, names[m:], start, end)}
        return {d: result(e.kind if e.kind in STATUSES else "api_error") for d in names}
    out = {d: [] for d in names}
    for row in rows:
        try:
            d = canonical(row["dimensions"]["requestHost"])
        except (KeyError, TypeError):
            return {h: result("invalid_row") for h in names}
        if d not in out:
            return {h: result("invalid_row") for h in names}
        out[d].append(row)
    return {d: summarize(r) for d, r in out.items()}


def refine(api, domain, start, end, base, depth, minimum):
    if depth == 0 or end - start < 2 * minimum or base["status"] not in {"sampled", "row_limit"}:
        return base
    second_count = int((end - start).total_seconds())
    mid = start + dt.timedelta(seconds=second_count // 2)
    parts = []
    for a, b in ((start, mid), (mid, end)):
        r = query_results(api, [domain], a, b)[domain]
        parts.append(refine(api, domain, a, b, r, depth - 1, minimum))
    tags = {t for p in parts for t in p["site_tags"]}
    segment_count = sum(p["segments"] for p in parts)
    if all(p["status"] == EXACT for p in parts):
        if len(tags) == 1:
            return result(EXACT, sum(p["pv"] for p in parts), sum(p["visits"] for p in parts),
                          "split", tags, segment_count)
        return result("ambiguous_tag", source="split", tags=tags, pieces=segment_count)
    for problem in ("budget_exhausted", "api_error", "row_limit", "invalid_row", "ambiguous_tag"):
        if any(p["status"] == problem for p in parts):
            return result(problem, source="split", tags=tags, pieces=segment_count)
    return result("partial_interval", source="split", tags=tags, pieces=segment_count)


def read_day(path, day):
    if not path.exists():
        return None
    doc = json.loads(path.read_text(encoding="utf-8"))
    if doc.get("schema") != SCHEMA or doc.get("date") != day.isoformat():
        raise ValueError("archive schema/date mismatch")
    return doc


def collect(api, roster, day, args):
    path = args.out / "daily" / (day.isoformat() + ".json")
    old = read_day(path, day)
    old_rows = {} if old is None else {r["domain"]: r for r in old["rows"]}
    if old is not None and sorted(old_rows) != roster:
        raise ValueError("existing daily archive uses a different roster")
    if old is not None and old.get("source") != ("fixture" if api.fixture is not None else "cloudflare_graphql"):
        raise ValueError("do not mix fixture and live archives")
    result_by_domain = {}
    candidates = [d for d in roster if args.refresh_exact or old_rows.get(d, {}).get("status") != EXACT]
    start, end = midnight(day), midnight(day + DAY)
    for i in range(0, len(candidates), args.batch):
        names = candidates[i:i + args.batch]
        incoming = query_results(api, names, start, end)
        for domain, r in incoming.items():
            if len(names) > 1 and r["status"] in {"sampled", "row_limit"}:
                # A narrower whole-day query often avoids adaptive sampling without splitting.
                tighter = query_results(api, [domain], start, end)[domain]
                # An empty narrowed query cannot undo earlier evidence of sampling.
                if tighter["status"] != "no_record":
                    r = tighter
            if r["status"] in {"sampled", "row_limit"}:
                r = refine(api, domain, start, end, r, args.split_depth,
                           dt.timedelta(minutes=args.min_minutes))
            prior = old_rows.get(domain)
            if prior and prior["status"] == EXACT and r["status"] != EXACT:
                r = prior
            result_by_domain[domain] = r
    all_rows = []
    for domain in roster:
        row = result_by_domain.get(domain) or old_rows[domain]
        # Keep provider identifiers only in memory. Public archive is an allowlist, not raw rows.
        all_rows.append({"domain": domain, "date": day.isoformat(),
                         **{field: row[field] for field in ("status", "pv", "visits", "method", "segments")}})
    good = [r for r in all_rows if r["status"] == EXACT]
    stats = dict(collections.Counter(r["status"] for r in all_rows))
    summary = {"roster": len(roster), "confirmed_sites": len(good), "missing_sites": len(roster)-len(good),
               "confirmed_pv": sum(r["pv"] for r in good) if good else None,
               "confirmed_visits": sum(r["visits"] for r in good) if good else None, "statuses": stats}
    output = {"schema": SCHEMA, "source": "fixture" if api.fixture is not None else "cloudflare_graphql",
              "date": day.isoformat(), "start_utc": iso(start), "end_utc_exclusive": iso(end),
              "generated_utc": iso(dt.datetime.now(UTC)), "summary": summary, "rows": all_rows}
    write_json(path, output)
    write_csv(path.with_suffix(".csv"),
              ["date", "domain", "pv", "visits", "status", "method", "segments", "status_zh"],
              [{**r, "status_zh": ALIASES[r["status"]]} for r in all_rows])
    print(json.dumps({"date": day.isoformat(), **summary}, ensure_ascii=False))
    return summary


def weekly(roster, end_day, out):
    dates = [end_day - dt.timedelta(days=d) for d in range(6, -1, -1)]
    dates_str = [d.isoformat() for d in dates]
    by_day = []
    sources = set()
    for d in dates:
        doc = read_day(out / "daily" / (d.isoformat() + ".json"), d)
        archived = {} if doc is None else {r["domain"]: r for r in doc["rows"]}
        if doc is not None:
            if sorted(archived) != roster:
                raise ValueError("weekly roster differs from daily archive")
            sources.add(doc["source"])
        by_day.append(archived)
    if len(sources) > 1:
        raise ValueError("cannot roll up fixture and live archives")
    daily, site_rows, normalized = [], [], []
    for h in roster:
        values = []
        for date, day in zip(dates_str, by_day):
            r = day.get(h, result("not_collected", pieces=0))
            if r["status"] == EXACT and (not integer(r["pv"]) or not integer(r["visits"])):
                raise ValueError("an exact row has invalid counts")
            values.append(r)
            normalized.append({"domain": h, "date": date, "status": r["status"],
                               "status_zh": ALIASES[r["status"]], "pv": r["pv"], "visits": r["visits"]})
        good = [r for r in values if r["status"] == EXACT]
        complete = len(good) == 7
        pp = sum(r["pv"] for r in good) if good else None
        vv = sum(r["visits"] for r in good) if good else None
        row = {"domain": h, "confirmed_days": len(good), "full_week": complete, "confirmed_pv": pp,
               "confirmed_visits": vv, "full_week_daily_avg_pv": pp / 7 if complete else None,
               "full_week_daily_avg_visits": vv / 7 if complete else None}
        row.update({date+"_status": r["status"] for date, r in zip(dates_str, values)})
        site_rows.append(row)
    cohort = {r["domain"] for r in site_rows if r["full_week"]}
    for date, day in zip(dates_str, by_day):
        valid = [r for r in day.values() if r["status"] == EXACT]
        c = [day[h] for h in cohort]
        daily.append({"date": date, "roster": len(roster), "confirmed_sites": len(valid),
                      "missing_sites": len(roster) - len(valid),
                      "confirmed_pv": sum(r["pv"] for r in valid) if valid else None,
                      "confirmed_visits": sum(r["visits"] for r in valid) if valid else None,
                      "fixed_cohort_sites": len(cohort),
                      "fixed_cohort_pv": sum(r["pv"] for r in c) if c else None,
                      "fixed_cohort_visits": sum(r["visits"] for r in c) if c else None})
    c_p = sum(r["fixed_cohort_pv"] for r in daily) if cohort else None
    c_v = sum(r["fixed_cohort_visits"] for r in daily) if cohort else None
    confirmed = [r for r in normalized if r["status"] == EXACT]
    summary = {"schema": SCHEMA, "source": next(iter(sources), "no_archive"), "period_utc": dates_str,
               "roster": len(roster), "any_confirmed_sites": sum(bool(r["confirmed_days"]) for r in site_rows),
               "confirmed_site_days": len(confirmed), "missing_site_days": len(roster)*7-len(confirmed),
               "mixed_coverage_confirmed_pv": sum(r["pv"] for r in confirmed) if confirmed else None,
               "mixed_coverage_confirmed_visits": sum(r["visits"] for r in confirmed) if confirmed else None,
               "fixed_cohort_sites": len(cohort), "fixed_cohort_pv": c_p, "fixed_cohort_visits": c_v,
               "fixed_cohort_daily_avg_pv": c_p / 7 if cohort else None,
               "fixed_cohort_daily_avg_visits": c_v / 7 if cohort else None,
               "all_roster_complete": len(cohort) == len(roster)}
    path = out / "weekly" / (dates_str[0] + "_to_" + dates_str[-1])
    write_json(path / "summary.json", {**summary, "daily": daily})
    write_csv(path / "daily.csv", list(daily[0]), daily)
    write_csv(path / "sites.csv", list(site_rows[0]), site_rows)
    write_csv(path / "site_days.csv", list(normalized[0]), normalized)
    print(json.dumps(summary, ensure_ascii=False))


def bounded(lo, hi):
    def parser(s):
        v = int(s)
        if not lo <= v <= hi:
            raise argparse.ArgumentTypeError(f"expected {lo}..{hi}")
        return v
    return parser


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--roster", required=True, type=Path)
    ap.add_argument("--out", required=True, type=Path)
    ap.add_argument("--roster-size", default=517, type=bounded(1, 1000))
    subs = ap.add_subparsers(dest="cmd", required=True)
    d = subs.add_parser("collect", help="collect last complete UTC day plus up to five days of retry")
    d.add_argument("--end", type=parse_date, default=dt.datetime.now(UTC).date() - DAY)
    d.add_argument("--backfill", type=bounded(1, 5), default=3, help="total days including end")
    d.add_argument("--batch", default=14, type=bounded(1, 100))
    d.add_argument("--split-depth", default=3, type=bounded(0, 6))
    d.add_argument("--min-minutes", default=60, type=bounded(5, 720))
    d.add_argument("--timeout", default=18, type=bounded(1, 60))
    d.add_argument("--query-budget", default=250, type=bounded(1, 2000))
    d.add_argument("--fixture", type=Path, help="offline fixture: no credentials/no network")
    d.add_argument("--refresh-exact", action="store_true")
    w = subs.add_parser("weekly", help="locally summarize seven UTC days ending on given date")
    w.add_argument("--end", type=parse_date, required=True)
    a = ap.parse_args()
    roster = load_roster(a.roster, a.roster_size)
    secure_dir(a.out)
    lock = a.out / ".lock"
    with os.fdopen(os.open(lock, os.O_CREAT | os.O_RDWR, 0o600), "w") as l:
        fcntl.flock(l, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if a.cmd == "weekly":
            weekly(roster, a.end, a.out)
            return 0
        now = dt.datetime.now(UTC)
        fixture = json.loads(a.fixture.read_text(encoding="utf-8")) if a.fixture else None
        if fixture is not None:
            now = dt.datetime.fromisoformat(fixture["now_utc"].replace("Z", "+00:00"))
        if a.end >= now.date():
            raise ValueError("end date must be a complete UTC day")
        days = [a.end - dt.timedelta(days=d) for d in range(a.backfill)]
        if any(midnight(d) < now - dt.timedelta(days=7) for d in days):
            raise ValueError("requested day begins outside Cloudflare's seven-day unsampled retention")
        api = Api(os.environ.get("CLOUDFLARE_ACCOUNT_ID"), fixture, a.timeout, a.query_budget)
        errors = 0
        for day in days:
            s = collect(api, roster, day, a)
            errors += sum(s["statuses"].get(k, 0) for k in ("api_error", "row_limit", "budget_exhausted"))
        print(json.dumps({"queries": api.calls, "operational_error_rows": errors}))
        return 2 if errors else 0


if __name__ == "__main__":
    os.umask(0o077)
    try:
        sys.exit(main())
    except (OSError, ValueError) as e:
        print(f"error: {e}", file=sys.stderr)
        sys.exit(1)
