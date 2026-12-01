"""Offline tests: saved sample responses, no live calls (Build plan, Testing)."""
from __future__ import annotations

import base64
import gzip
import hashlib
import json
from pathlib import Path

import pytest
from nacl.signing import SigningKey

from pipeline import http, main as pipeline_main
from pipeline.adapters import Company, ashby, greenhouse, lever, remoteok, weworkremotely, workable
from pipeline.companies import load_companies
from pipeline.countries import country_from_location, countries_in_text
from pipeline.dedupe import dedupe, normalize_url
from pipeline.expire import apply_expiry
from pipeline.normalize import experience_hint, make_job, strip_html, to_iso
from pipeline.sign import sign_manifest, verify_manifest
from pipeline.skills import extract_skills
from pipeline.sponsor import mentioned_in_jd
from pipeline.tier3 import load_tier3
from openpyxl import Workbook

CO = Company("Stripe", "greenhouse", "stripe")


def job(**kw):
    base = dict(provider="greenhouse", tier=1, provider_job_id="1", title="QA Engineer", company="Acme",
                location="London, UK", apply_url="https://example.com/jobs/1")
    base.update(kw)
    return make_job(**base)


# ---- adapters -------------------------------------------------------------------------

def test_greenhouse_parse():
    data = {"jobs": [{"id": 42, "title": "Senior Backend Engineer", "updated_at": "2026-10-01T10:00:00-04:00",
                      "location": {"name": "Remote - US"}, "absolute_url": "https://job-boards.greenhouse.io/stripe/jobs/42",
                      "content": "&lt;p&gt;We use Java and Kafka.&lt;/p&gt;"}]}
    jobs = greenhouse.parse(data, CO)
    assert len(jobs) == 1
    j = jobs[0]
    assert j["job_key"] == "greenhouse:stripe-42"
    assert j["company"] == "Stripe"
    assert j["work_arrangement"] == "remote"
    assert j["remote_eligible_countries"] == ["US"]
    assert j["experience_hint"] == "senior"
    assert "Java" in j["skills"] and "Kafka" in j["skills"]
    assert "<p>" not in j["description"]
    assert j["published_at"] == "2026-10-01T14:00:00Z"


def test_greenhouse_bad_shape():
    with pytest.raises(http.InvalidResponse):
        greenhouse.parse({"oops": 1}, CO)


def test_lever_parse():
    data = [{"id": "abc", "text": "QA Automation Engineer", "categories": {"location": "Berlin"},
             "createdAt": 1790000000000, "hostedUrl": "https://jobs.lever.co/x/abc",
             "applyUrl": "https://jobs.lever.co/x/abc/apply", "descriptionPlain": "Appium and Selenium",
             "lists": [{"text": "Requirements", "content": "<li>Postman</li>"}], "workplaceType": "hybrid"}]
    j = lever.parse(data, Company("X", "lever", "x"))[0]
    assert j["country"] == "DE" and j["work_arrangement"] == "hybrid"
    assert {"Appium", "Selenium", "Postman"} <= set(j["skills"])


def test_ashby_parse():
    data = {"jobs": [{"id": "u1", "title": "Data Analyst", "location": "Bengaluru", "isRemote": False,
                      "workplaceType": "OnSite", "publishedAt": "2026-11-01T00:00:00.000+00:00",
                      "jobUrl": "https://jobs.ashbyhq.com/r/u1", "descriptionPlain": "SQL and Tableau",
                      "compensation": {"compensationTierSummary": "₹20L – ₹30L"}}]}
    j = ashby.parse(data, Company("Ramp", "ashby", "ramp"))[0]
    assert j["country"] == "IN" and j["salary"] == "₹20L – ₹30L"
    assert j["work_arrangement"] == "onsite"


def test_workable_parse():
    data = {"name": "Hugging Face", "jobs": [{"title": "ML Engineer", "shortcode": "ABC", "telecommuting": True,
                                              "country": "France", "city": "Paris", "url": "https://apply.workable.com/huggingface/j/ABC",
                                              "published_on": "2026-10-20", "description": "<p>PyTorch</p>"}]}
    j = workable.parse(data, Company("HF", "workable", "huggingface"))[0]
    assert j["work_arrangement"] == "remote" and j["company"] == "Hugging Face"
    assert "PyTorch" in j["skills"]


def test_remoteok_skips_legal_notice():
    data = [{"legal": "notice"}, {"id": "9", "position": "Dev", "company": "Co", "epoch": 1790000000,
                                  "location": "Worldwide", "url": "https://remoteok.com/remote-jobs/9"}]
    jobs = remoteok.parse(data)
    assert len(jobs) == 1 and jobs[0]["remote_eligible_countries"] == ["WORLDWIDE"]
    assert jobs[0]["source_url"].startswith("https://remoteok.com")


def test_wwr_rejects_entities():
    with pytest.raises(http.InvalidResponse):
        weworkremotely.parse('<?xml version="1.0"?><!DOCTYPE x [<!ENTITY a "b">]><rss/>')


def test_wwr_parse():
    rss = """<rss><channel><item><title>Acme: Senior Rust Developer</title><link>https://weworkremotely.com/x</link>
    <pubDate>Mon, 02 Nov 2026 10:00:00 +0000</pubDate><region>Anywhere in the World</region>
    <description>&lt;p&gt;Rust&lt;/p&gt;</description></item></channel></rss>"""
    j = weworkremotely.parse(rss)[0]
    assert j["company"] == "Acme" and j["title"] == "Senior Rust Developer"
    assert j["remote_eligible_countries"] == ["WORLDWIDE"]


# ---- normalisation --------------------------------------------------------------------

def test_html_is_stripped_safely():
    out = strip_html("<script>alert(1)</script><p>Hello <b>there</b></p><ul><li>One</li></ul>")
    assert "alert" not in out and "<" not in out and "• One" in out


def test_http_links_upgraded_and_bad_links_dropped():
    assert job(apply_url="http://x.com/a")["apply_url"] == "https://x.com/a"
    assert job(apply_url="javascript:alert(1)", source_url=None)["apply_url"] is None


def test_dates():
    assert to_iso("13/10/2026") == "2026-10-13T00:00:00Z"
    assert to_iso(None) is None and to_iso("garbage") is None
    assert to_iso("2999-01-01") is None


def test_countries():
    assert country_from_location("Austin, TX") == "US"
    assert country_from_location("London, UK") == "GB"
    assert country_from_location("London or Berlin") is None  # ambiguous stays unknown
    assert countries_in_text("Remote (EU only)")[:1] and "DE" in countries_in_text("Remote (EU only)")
    assert countries_in_text("Worldwide") == ["WORLDWIDE"]


def test_skills_case_rules():
    assert "Go" not in extract_skills("We go to market fast")
    assert "Go" in extract_skills("Backend in Go and Python")
    assert "C++" in extract_skills("Modern C++ experience")


def test_experience_hint():
    assert experience_hint("Junior QA") == "entry"
    assert experience_hint("Staff Engineer") == "senior"
    assert experience_hint("Engineer", "3+ years of experience") == "mid"
    assert experience_hint("Engineer") == "unknown"


def test_sponsor_phrases():
    assert mentioned_in_jd("Visa sponsorship is available for this role.")
    assert not mentioned_in_jd("We are unable to sponsor visas. Visa sponsorship is available elsewhere.")
    assert not mentioned_in_jd("No sponsorship.")


# ---- dedupe and expiry ----------------------------------------------------------------

def test_dedupe_by_url_prefers_ats():
    a = job(provider="adzuna", tier=3, provider_job_id="z", apply_url="https://example.com/jobs/1?utm_source=adzuna")
    b = job(provider="greenhouse", tier=1, provider_job_id="g", apply_url="https://example.com/jobs/1")
    out, merged = dedupe([a, b])
    assert merged == 1 and len(out) == 1 and out[0]["provider"] == "greenhouse"
    assert a["duplicate_of"] == b["job_key"]


def test_dedupe_by_fingerprint():
    a = job(provider="reed", tier=3, provider_job_id="r", company="Acme Ltd", apply_url="https://reed.co.uk/1")
    b = job(provider="lever", tier=1, provider_job_id="l", company="Acme", apply_url="https://jobs.lever.co/acme/1")
    out, merged = dedupe([a, b])
    assert merged == 1 and out[0]["provider"] == "lever"


def test_normalize_url():
    assert normalize_url("https://www.X.com/a/apply?gh_src=1&id=2") == "https://x.com/a?id=2"


def test_expiry_two_misses_then_closed():
    j = job()
    prev = {j["job_key"]: dict(j)}
    src = {"greenhouse"}  # no board on this job -> source is the provider id
    jobs, closed = apply_expiry([], prev, src, "2026-11-10T00:00:00Z")
    assert closed == 0 and jobs[0]["missed_runs"] == 1 and not jobs[0]["closed"]
    jobs, closed = apply_expiry([], {jobs[0]["job_key"]: jobs[0]}, src, "2026-11-10T06:00:00Z")
    assert closed == 1 and jobs[0]["closed"]


def test_expiry_failed_source_keeps_last_good():
    j = job()
    jobs, closed = apply_expiry([], {j["job_key"]: dict(j)}, set(), "2026-11-10T00:00:00Z")
    assert closed == 0 and jobs[0].get("missed_runs", 0) == 0 and not jobs[0]["closed"]


# ---- signing --------------------------------------------------------------------------

def test_sign_and_verify_and_tamper():
    key = SigningKey.generate()
    pub = base64.b64encode(bytes(key.verify_key)).decode()
    data = b'{"version":1}'
    sig = sign_manifest(data, key, "k1")
    assert verify_manifest(data, sig, {"k1": pub})
    assert not verify_manifest(b'{"version":2}', sig, {"k1": pub})
    assert not verify_manifest(data, sig, {"k2": pub})


# ---- workbook -------------------------------------------------------------------------

def test_workbook_loads_51_companies():
    companies, warnings = load_companies()
    assert len(companies) == 51 and not warnings
    counts = {}
    for c in companies:
        counts[c.ats_type] = counts.get(c.ats_type, 0) + 1
    assert counts == {"greenhouse": 18, "lever": 12, "ashby": 19, "workable": 2}
    assert sum(c.enabled for c in companies) == 45
    assert greenhouse.build_url("stripe") == "https://boards-api.greenhouse.io/v1/boards/stripe/jobs?content=true"


TIER3_IDS = ["adzuna", "jooble", "careerjet", "reed", "usajobs", "findwork"]


def test_country_column_is_read_and_published(tmp_path, monkeypatch):
    from openpyxl import load_workbook
    from pipeline.companies import WORKBOOK
    wb = load_workbook(WORKBOOK)
    ws = wb["Companies"]
    header = [c.value for c in ws[1]]
    assert "country" in header
    col = header.index("country") + 1
    for r in range(2, ws.max_row + 1):
        if ws.cell(r, header.index("slug") + 1).value == "stripe":
            ws.cell(r, col, "US")
    p = tmp_path / "wf.xlsx"
    wb.save(p)
    companies, _ = load_companies(p)
    assert next(c for c in companies if c.slug == "stripe").country == "US"

    key = SigningKey.generate()
    monkeypatch.setenv("DOSSIER_SIGNING_KEY", base64.b64encode(bytes(key)).decode())
    monkeypatch.setattr(pipeline_main, "ats_adapters", lambda: {t: (lambda c, ctx: []) for t in
                                                                ("greenhouse", "lever", "ashby", "workable",
                                                                 "smartrecruiters", "custom")})
    monkeypatch.setattr(pipeline_main, "api_adapters", lambda: {})
    monkeypatch.setattr(pipeline_main, "refresh_uk_register", lambda state, log: None)
    site = tmp_path / "site"
    assert pipeline_main.main(["--site", str(site), "--workbook", str(p)]) == 0
    rows = {s["id"]: s for s in json.loads((site / "manifest.json").read_bytes())["sources"]}
    assert rows["greenhouse/stripe"]["country"] == "US"
    assert "country" not in rows["greenhouse/airbnb"]  # empty cell: no country published


def test_tier3_workbook_lists_every_tier3_site():
    on, warnings = load_tier3(TIER3_IDS)
    assert set(on) == set(TIER3_IDS) and not warnings


def test_tier3_workbook_rules(tmp_path):
    p = tmp_path / "t3.xlsx"
    wb = Workbook()
    ws = wb.active
    ws.title = "Tier3"
    ws.append(["provider_id", "name", "enabled"])
    ws.append(["adzuna", "Adzuna", True])
    ws.append(["reed", "Reed", False])
    ws.append(["jooble", "Jooble", None])      # empty = off
    ws.append(["nosuch", "X", True])           # unknown: warned, ignored
    ws.append(["adzuna", "Adzuna again", False])  # duplicate: warned, first row wins
    wb.save(p)
    on, warnings = load_tier3(TIER3_IDS, p)
    assert on == {"adzuna": True, "reed": False, "jooble": False, "careerjet": False, "usajobs": False,
                  "findwork": False}
    assert any("nosuch" in w for w in warnings) and any("duplicate" in w for w in warnings)
    assert any("'careerjet'" in w for w in warnings)


def test_tier3_missing_workbook_means_all_off(tmp_path):
    on, warnings = load_tier3(TIER3_IDS, tmp_path / "missing.xlsx")
    assert not any(on.values()) and warnings


# ---- end to end (adapters stubbed, no network) ----------------------------------------

def test_end_to_end_publishes_signed_files(tmp_path: Path, monkeypatch):
    key = SigningKey.generate()
    monkeypatch.setenv("DOSSIER_SIGNING_KEY", base64.b64encode(bytes(key)).decode())

    def fake_company(company, ctx):
        if company.slug == "outreach":
            raise http.BoardNotFound("HTTP 404")
        return [job(provider=company.ats_type, provider_job_id=f"{company.slug}-1", company=company.company_name,
                    board=company.slug, apply_url=f"https://example.com/{company.slug}/1")]

    def fake_api(ctx):
        raise http.MissingKey()

    monkeypatch.setattr(pipeline_main, "ats_adapters", lambda: {t: fake_company for t in
                                                                ("greenhouse", "lever", "ashby", "workable",
                                                                 "smartrecruiters", "custom")})
    monkeypatch.setattr(pipeline_main, "api_adapters", lambda: {"adzuna": fake_api})
    monkeypatch.setattr(pipeline_main, "refresh_uk_register", lambda state, log: None)
    site = tmp_path / "site"
    assert pipeline_main.main(["--site", str(site), "--tier3"]) == 0

    manifest = (site / "manifest.json").read_bytes()
    pub = base64.b64encode(bytes(key.verify_key)).decode()
    assert verify_manifest(manifest, (site / "manifest.sig").read_bytes(), {"k1": pub})
    m = json.loads(manifest)
    index_bytes = (site / "jobs_index.json.gz").read_bytes()
    assert hashlib.sha256(index_bytes).hexdigest() == m["index"]["sha256"]
    index = json.loads(gzip.decompress(index_bytes))
    assert m["open_count"] == 44 and "description" not in index["jobs"][0]  # 45 enabled, 1 not found
    first = index["jobs"][0]
    assert hashlib.sha256((site / first["desc"]).read_bytes()).hexdigest() == first["desc_sha256"]
    statuses = {s["id"]: s for s in m["sources"]}
    assert statuses["lever/outreach"]["status"] == "Board not found" and statuses["lever/outreach"]["needs_review"]
    assert statuses["lever/netflix"]["status"] == "Paused"
    assert statuses["adzuna"]["status"] == "Missing key"
    # No personal data and no keys in published files
    blob = b"".join(p.read_bytes() for p in site.rglob("*") if p.is_file())
    assert base64.b64encode(bytes(key)) not in blob

    # Second run with nothing changed keeps the same version (phone downloads nothing).
    v1 = m["version"]
    import time
    time.sleep(1.1)  # make sure run_at differs
    assert pipeline_main.main(["--site", str(site), "--tier3"]) == 0
    assert json.loads((site / "manifest.json").read_bytes())["version"] == v1


def test_tier3_only_on_manual_runs_and_kept_between(tmp_path: Path, monkeypatch):
    key = SigningKey.generate()
    monkeypatch.setenv("DOSSIER_SIGNING_KEY", base64.b64encode(bytes(key)).decode())
    monkeypatch.delenv("DOSSIER_RUN_TIER3", raising=False)
    calls = []

    def fake_adzuna(ctx):
        calls.append(1)
        return [job(provider="adzuna", provider_job_id="a-1", company="Acme", tier=3,
                    apply_url="https://example.com/adzuna/1")]

    monkeypatch.setattr(pipeline_main, "ats_adapters", lambda: {t: (lambda c, ctx: []) for t in
                                                                ("greenhouse", "lever", "ashby", "workable",
                                                                 "smartrecruiters", "custom")})
    monkeypatch.setattr(pipeline_main, "api_adapters", lambda: {"adzuna": fake_adzuna})
    monkeypatch.setattr(pipeline_main, "refresh_uk_register", lambda state, log: None)
    site = tmp_path / "site"

    def run(*extra):
        assert pipeline_main.main(["--site", str(site), *extra]) == 0
        m = json.loads((site / "manifest.json").read_bytes())
        return m, {s["id"]: s for s in m["sources"]}

    # Manual run (env set by the workflow): Tier 3 fetched.
    monkeypatch.setenv("DOSSIER_RUN_TIER3", "true")
    m, st = run()
    assert calls == [1] and st["adzuna"]["status"] == "Succeeded" and m["open_count"] == 1

    # Scheduled run: Tier 3 not called, its job kept.
    monkeypatch.setenv("DOSSIER_RUN_TIER3", "false")
    m, st = run()
    assert calls == [1] and st["adzuna"]["status"] == "Paused" and "manual" in st["adzuna"]["message"]
    assert m["open_count"] == 1

    # Manual run with adzuna switched off in the sheet: not called, its job removed.
    t3 = tmp_path / "t3.xlsx"
    wb = Workbook()
    ws = wb.active
    ws.title = "Tier3"
    ws.append(["provider_id", "enabled"])
    ws.append(["adzuna", False])
    wb.save(t3)
    m, st = run("--tier3", "--tier3-workbook", str(t3))
    assert calls == [1] and st["adzuna"]["status"] == "Paused" and m["open_count"] == 0


def test_refuses_to_run_unsigned(tmp_path, monkeypatch):
    monkeypatch.delenv("DOSSIER_SIGNING_KEY", raising=False)
    assert pipeline_main.main(["--site", str(tmp_path / "s")]) == 2


# ---- GitLab support ---------------------------------------------------------------------

def test_fresh_start_version_is_above_any_earlier_counter(tmp_path, monkeypatch):
    """A run without previous state (e.g. first GitLab run) must still beat phones' stored version."""
    key = SigningKey.generate()
    monkeypatch.setenv("DOSSIER_SIGNING_KEY", base64.b64encode(bytes(key)).decode())
    monkeypatch.setattr(pipeline_main, "ats_adapters", lambda: {t: (lambda c, ctx: []) for t in
                                                                ("greenhouse", "lever", "ashby", "workable",
                                                                 "smartrecruiters", "custom")})
    monkeypatch.setattr(pipeline_main, "api_adapters", lambda: {})
    monkeypatch.setattr(pipeline_main, "refresh_uk_register", lambda state, log: None)
    site = tmp_path / "site"
    assert pipeline_main.main(["--site", str(site)]) == 0
    v = json.loads((site / "manifest.json").read_bytes())["version"]
    assert v > 20_000_000  # minutes since 1970
    # with state (the GitHub branch, or the state downloaded on GitLab) it counts up as before
    from pipeline.publish import read_state
    assert read_state(site)["version"] == v


def test_existing_counter_keeps_counting(tmp_path):
    from pipeline.publish import write_site
    state = {"version": 6, "index_hash": "old"}
    m = write_site(tmp_path / "s", [job()], {}, [], [], state, "2026-11-14T00:00:00Z", {}, None, "k1")
    assert m["version"] == 7  # GitHub history unaffected


def test_fetch_previous_state_never_fails(tmp_path, monkeypatch):
    import sys as _sys
    from tools import fetch_previous_state as fps
    monkeypatch.setattr(_sys, "argv", ["x", "", str(tmp_path / "prev")])
    assert fps.main() == 0  # no address: start fresh

    class Boom:
        def __init__(self, *a, **k):
            raise ConnectionError("offline")
    monkeypatch.setattr(fps.requests, "get", Boom)
    monkeypatch.setattr(_sys, "argv", ["x", "https://example.gitlab.io/dossier-jobs", str(tmp_path / "prev")])
    assert fps.main() == 0
    assert not (tmp_path / "prev" / "state" / "state.json.gz").exists()


def test_gitlab_ci_file_is_valid():
    import yaml
    d = yaml.safe_load(Path(__file__).resolve().parent.parent.joinpath(".gitlab-ci.yml").read_text())
    assert d["pages"]["artifacts"]["paths"] == ["public"]
    assert "pipeline.main --site public" in " ".join(d["pages"]["script"])
    rules = d["pages"]["rules"]
    conditions = " ".join(r["if"] for r in rules)
    assert "schedule" in conditions and "merge_request" not in conditions  # secrets never run for MRs
    # Tier 3 only on manual runs ("web"), never on schedules
    tier3 = [r for r in rules if (r.get("variables") or {}).get("DOSSIER_RUN_TIER3") == "true"]
    assert [r["if"] for r in tier3] == ['$CI_PIPELINE_SOURCE == "web"']
