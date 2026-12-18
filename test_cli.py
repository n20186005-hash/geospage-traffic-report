#!/usr/bin/env python3
import csv, datetime as dt, json, os, pathlib, subprocess, sys, tempfile

P = pathlib.Path(__file__).resolve().parent
UTC = dt.timezone.utc
names = ["clean.example", "bots.example", "blank.example", "split.example", "split-gap.example", "duplicate.example", "unknown.example", "errors.example"]


def row(host, pv, visits, tag, bot=0, interval=1):
    return {"dimensions": {"requestHost": host, "siteTag": tag, "bot": bot},
            "count": pv, "sum": {"visits": visits}, "avg": {"sampleInterval": interval}}


def stamp(day, hour=0):
    return f"2026-12-{day:02d}T{hour:02d}:00:00Z"


def case(domains, day, rows=None, error=None, first=0, last=24):
    o = {"domains": domains, "start": stamp(day, first),
         "end": stamp(day + 1) if last == 24 else stamp(day, last)}
    if error:
        o["error"] = error
    else:
        o["rows"] = rows
    return o


fixture = {"now_utc": stamp(18), "cases": []}
for day in range(11, 18):
    group = [row("clean.example", 3, 2, "A"), row("www.clean.example", 2, 1, "A"),
             row("clean.example", 70, 44, "A", bot=1), row("bots.example", 9, 8, "B", bot=1),
             row("duplicate.example", 2, 1, "D"), row("www.duplicate.example", 2, 1, "F"),
             row("unknown.example", 1, 1, "U", bot=2)]
    if day == 17:
        for h in ["split.example", "split-gap.example"]:
            sampled = row(h, 50, 40, "S", interval=2)
            group.append(sampled)
            fixture["cases"] += [
                case([h], day, [sampled]), case([h], day, [row(h, 2, 1, "S")], last=12),
                case([h], day, [row(h, 4, 3, "S")] if h=="split.example" else [], first=12)
            ]
    fixture["cases"].append(case(names, day, group))

with tempfile.TemporaryDirectory() as temp:
    base = pathlib.Path(temp)
    fixture_path, roster, out = base/"fixture.json", base/"roster.txt", base/"out"
    fixture_path.write_text(json.dumps(fixture))
    roster.write_text("\n".join(names)+"\n")
    env = dict(os.environ)
    for k in ("CLOUDFLARE_ACCOUNT_ID", "CLOUDFLARE_API_TOKEN"):
        env.pop(k, None)
    common = [sys.executable, str(P/"collector.py"), "--roster", str(roster), "--roster-size", str(len(names)),
              "--out", str(out)]

    def invoke(*args, rc=0):
        p = subprocess.run(common+list(args), env=env, text=True, capture_output=True)
        if p.returncode != rc:
            raise AssertionError(f"unexpected CLI code {p.returncode}: {p.stderr}\n{p.stdout}")
        return p

    # Collect 5, then backfill the two older complete days (UTC).
    daily = ["--fixture", str(fixture_path), "--split-depth", "1"]
    invoke("collect", "--end", "2026-12-17", "--backfill", "5", *daily)
    invoke("collect", "--end", "2026-12-12", "--backfill", "2", *daily)
    d = json.loads((out/"daily/2026-12-17.json").read_text())
    assert d["start_utc"] == stamp(17) and d["end_utc_exclusive"] == stamp(18)
    assert d["summary"]["confirmed_sites"] == 3 and d["summary"]["confirmed_pv"] == 11
    assert all(set(r) == {"domain", "date", "status", "pv", "visits", "method", "segments"} for r in d["rows"])
    assert "site_tags" not in (out/"daily/2026-12-17.json").read_text()
    by = {r["domain"]: r for r in d["rows"]}
    assert by["bots.example"]["status"] == "exact" and by["bots.example"]["pv"] == 0
    assert by["blank.example"]["status"] == "no_record" and by["blank.example"]["pv"] is None
    assert by["split.example"]["pv"] == 6 and by["split.example"]["method"] == "split"
    assert by["split-gap.example"]["status"] == "partial_interval" and by["split-gap.example"]["pv"] is None
    assert by["unknown.example"]["status"] == "invalid_row"
    assert by["duplicate.example"]["status"] == "ambiguous_tag"
    assert (out/"daily/2026-12-17.json").stat().st_mode & 0o777 == 0o600
    retry = {"now_utc": stamp(18), "cases": [case(names, 17, error="api_error")]}
    fixture_path.write_text(json.dumps(retry))
    invoke("collect", "--end", "2026-12-17", "--backfill", "1", "--refresh-exact", *daily, rc=2)
    reconsidered = json.loads((out/"daily/2026-12-17.json").read_text())
    rby = {r["domain"]: r for r in reconsidered["rows"]}
    assert rby["clean.example"]["pv"] == 5 and rby["errors.example"]["status"] == "api_error"
    invoke("weekly", "--end", "2026-12-17")
    folder = out/"weekly/2026-12-11_to_2026-12-17"
    assert len(list(csv.DictReader((folder/"sites.csv").open(encoding="utf-8-sig")))) == len(names)
    assert len(list(csv.DictReader((folder/"site_days.csv").open(encoding="utf-8-sig")))) == len(names)*7
    weekly = json.loads((folder/"summary.json").read_text())
    assert weekly["fixed_cohort_sites"] == 2
    assert weekly["fixed_cohort_pv"] == 35 and weekly["fixed_cohort_daily_avg_pv"] == 5
    assert weekly["fixed_cohort_visits"] == 21 and weekly["fixed_cohort_daily_avg_visits"] == 3
    assert weekly["mixed_coverage_confirmed_pv"] == 41 and not weekly["all_roster_complete"]
    assert weekly["missing_site_days"] + weekly["confirmed_site_days"] == len(names)*7
    invoke("weekly", "--end", "2026-12-10")
    empty = json.loads((out/"weekly/2026-12-04_to_2026-12-10/summary.json").read_text())
    assert empty["fixed_cohort_daily_avg_pv"] is None and empty["mixed_coverage_confirmed_pv"] is None
    assert invoke("collect", "--end", "2026-12-10", "--backfill", "1", *daily, rc=1).stderr.find("retention") >= 0

print("PASS: CLI UTC collection, exact zero, missing, sampling split, partial/invalid/ambiguous, retry preservation, fixed cohort and CSV coverage")

# Exercise the HTTP request construction without making a network call.
import importlib.util
from unittest import mock
spec = importlib.util.spec_from_file_location("collector_for_mock", P/"collector.py")
collector = importlib.util.module_from_spec(spec)
spec.loader.exec_module(collector)
fake_row = row("clean.example", 4, 2, "test-tag")
reply = {"data": {"viewer": {"accounts": [{"rumPageloadEventsAdaptiveGroups": [fake_row]}]}}}
class FakeResponse:
    def __enter__(self):
        return self
    def __exit__(self, *args):
        return False
    def read(self, *args):
        return json.dumps(reply).encode()
class FakeOpener:
    def open(self, request, timeout):
        assert request.full_url == "https://api.cloudflare.com/client/v4/graphql"
        body = json.loads(request.data)
        assert "AccountRumPageloadEventsAdaptiveGroupsFilter_InputObject!" in body["query"]
        assert "limit:1000" in body["query"] and "requestHost siteTag bot" in body["query"]
        assert body["variables"]["filter"] == {
            "datetime_geq": stamp(17), "datetime_lt": stamp(18),
            "requestHost_in": ["clean.example", "www.clean.example"]}
        assert request.get_header("Authorization") == "Bearer " + "A"*40
        return FakeResponse()
with mock.patch.dict(os.environ, {"CLOUDFLARE_API_TOKEN": "A"*40}):
    with mock.patch.object(collector.urllib.request, "build_opener", return_value=FakeOpener()):
        api = collector.Api("a"*32, None, 1, 1)
        start = dt.datetime(2026, 12, 17, tzinfo=UTC)
        assert api.fetch(["clean.example"], start, start + dt.timedelta(days=1)) == [fake_row]
print("PASS: mocked HTTPS GraphQL request, verified filter variables and exclusive UTC end")
