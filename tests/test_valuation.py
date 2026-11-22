"""valuation.py: 허용 출처 밸류에이션·과열 지표 → 결정적 과거 백분위 → 정책 관측(승인 전 효과 0) 계약."""
from __future__ import annotations

import io
import json
import subprocess
import sys
import zipfile
from decimal import Decimal
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / ".claude/plugins/investments-portfolio/skills/dc-pension-rules/scripts"
SCRIPT = SCRIPTS / "valuation.py"
POLICY_SCRIPT = SCRIPTS / "policy_alloc.py"
POLICY = json.loads((Path(__file__).parent / "fixtures/policy/policy.json").read_text(encoding="utf-8"))
sys.path.insert(0, str(SCRIPTS))

import valuation as va  # noqa: E402


def months(end: str, count: int) -> list[str]:
    year, month = map(int, end.split("-"))
    index = year * 12 + month - 1
    return [f"{i // 12:04d}-{i % 12 + 1:02d}" for i in range(index - count + 1, index + 1)]


def ramp(end: str, count: int, start: int = 1) -> dict[str, str]:
    return {m: str(start + i) for i, m in enumerate(months(end, count))}


def series(points: dict[str, str]) -> dict:
    return {"points": points, "fetchedAt": "2026-11-22T10:00:00+09:00", "url": "https://ecos.bok.or.kr/api/StatisticSearch/(인증키)/x"}


def store_with(**entries: dict[str, str]) -> dict:
    return {"_meta": {"kind": "valuation-store"}, "series": {sid: series(points) for sid, points in entries.items()}}


def run(tmp_path: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, str(SCRIPT), *args], capture_output=True, text=True, check=False, cwd=tmp_path)


def check_cli(tmp_path: Path, store: dict, as_of: str = "2026-11-27") -> tuple[int, dict, str]:
    path = tmp_path / "store.json"
    path.write_text(json.dumps(store, ensure_ascii=False), encoding="utf-8")
    done = run(tmp_path, "check", "--store", str(path), "--as-of", as_of)
    assert done.stdout, done.stderr
    return done.returncode, json.loads(done.stdout), done.stdout


def row(result: dict, metric: str) -> dict:
    return next(r for r in result["metrics"] if r["id"] == metric)


def observation(result: dict, indicator: str) -> dict:
    return next(o for o in result["observations"] if o["indicator"] == indicator)


def test_percentile_is_mid_rank_and_direction_aware():
    values = [Decimal(v) for v in ("1", "2", "2", "3")]
    up = va.percentile(values, Decimal(2), 1)
    down = va.percentile(values, Decimal(1), -1)
    assert (up["below"], up["equal"], up["above"], up["heatPct"]) == (1, 2, 1, Decimal("50.0"))
    assert down["heatPct"] == Decimal("87.5")  # 배당수익률처럼 낮을수록 과열: 1보다 높은 값 3개 + 같은 값 절반 / 4


def test_same_store_gives_same_bytes_and_expected_percentile(tmp_path):
    store = store_with(ecos_kospi_per=ramp("2026-09", 240))
    first = check_cli(tmp_path, store)
    second = check_cli(tmp_path, store)
    assert first[2] == second[2]
    per = row(first[1], "kr_per")
    # 마지막 값이 240개 가운데 가장 큼: (239 + 0.5) / 240 = 99.79… → 99.8
    assert (per["latest"]["period"], per["window"]["points"], per["heatPct"]) == ("2026-09", 240, "99.8")
    assert per["window"]["from"] == "2006-10"


def test_missing_series_is_missing_and_policy_observation_has_no_value(tmp_path):
    _, result, _ = check_cli(tmp_path, store_with())
    per = row(result, "kr_per")
    obs = observation(result, "kr_valuation_pct")
    assert per["status"] == "결측" and per["heatPct"] is None and "자료 없음" in per["reason"]
    assert obs["value"] is None and obs["computed"]["missing"].startswith("결측")
    assert "결측" in result["summary"]


def test_single_source_is_labelled_on_every_metric(tmp_path):
    _, result, _ = check_cli(tmp_path, store_with(ecos_kospi_per=ramp("2026-09", 240)))
    sourced = [r for r in result["metrics"] if r["sources"]]
    assert sourced and all(r["independentSources"] == 1 and "한 곳" in r["sourceLabel"] for r in sourced)
    assert all(r["status"] == "결측" and r["sourceLabel"] == "출처 없음" for r in result["metrics"] if not r["sources"])
    assert "한 곳 출처" in result["summary"]


def test_stale_latest_point_warns_but_is_still_shown(tmp_path):
    _, result, _ = check_cli(tmp_path, store_with(ecos_kospi_per=ramp("2026-05", 240)))
    per = row(result, "kr_per")
    assert (per["status"], per["stale"], per["heatPct"]) == ("기준일 오래됨", True, "99.8")
    assert "기준일 오래됨" in result["summary"]
    assert observation(result, "kr_valuation_pct")["computed"]["stale"] is True


def test_failed_fetch_with_old_values_is_flagged(tmp_path):
    store = store_with(ecos_kospi_per=ramp("2026-09", 240))
    store["series"]["ecos_kospi_per"]["error"] = "ecos.bok.or.kr: URLError: timed out"
    _, result, _ = check_cli(tmp_path, store)
    per = row(result, "kr_per")
    assert (per["status"], per["heatPct"]) == ("최근 받기 실패(이전 값)", "99.8") and "timed out" in per["fetchError"]
    assert "받기 실패" in result["summary"] and observation(result, "kr_valuation_pct")["computed"]["fetchError"]


def test_krx_ratio_uses_only_dates_both_indices_have(tmp_path):
    store = store_with(krx_k200_it_mcap={"2026-11-19": "50", "2026-11-20": "60"},
                       krx_kospi_mcap={"2026-11-19": "100"})
    _, result, _ = check_cli(tmp_path, store)
    share = row(result, "kr_it_share")
    assert (share["latestDay"], share["latest"]["value"]) == ("2026-11-19", "50.00")


def test_periods_ending_after_as_of_are_not_used(tmp_path):
    _, result, _ = check_cli(tmp_path, store_with(ecos_kospi_per=ramp("2026-06", 240)), as_of="2026-06-15")
    assert row(result, "kr_per")["latest"]["period"] == "2026-05"


@pytest.mark.parametrize("as_of", ["2026-11-27", "2026-12-01"])
def test_unsettled_krx_value_is_not_called_month_end(tmp_path, as_of):
    store = store_with(krx_k200_it_mcap={"2026-10-30": "40", "2026-11-20": "50"},
                       krx_kospi_mcap={"2026-10-30": "100", "2026-11-20": "100"})
    store["krxMonths"] = {"idx/kospi_dd_trd": {"2026-10": {"date": "2026-10-30", "final": True},
                                               "2026-11": {"date": "2026-11-20", "final": False}}}
    _, result, _ = check_cli(tmp_path, store, as_of=as_of)
    assert row(result, "kr_it_share")["latestDayLabel"] == "그 달 확정 전 최근 거래일(월말 아님)"
    assert "월말 거래일 2026-11-20" not in result["summary"]
    _, settled, _ = check_cli(tmp_path, store, as_of="2026-11-05")
    assert row(settled, "kr_it_share")["latestDayLabel"] == "월말 거래일"


def test_failed_fetch_without_values_is_counted_in_summary(tmp_path):
    store = store_with()
    store["series"]["ecos_kospi_per"] = {"points": {}, "error": "ecos.bok.or.kr: URLError: timed out"}
    _, result, _ = check_cli(tmp_path, store)
    assert row(result, "kr_per")["fetchError"] and "받기 실패 0개" not in result["summary"]


def test_late_krx_value_is_picked_up_before_the_month_settles(tmp_path, monkeypatch):
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    (secrets / "krx").write_text("FAKEKRXKEY", encoding="utf-8")
    late = {"arrived": False}

    def krx(url, headers, _secrets, *rest):
        if "krx.co.kr" not in url:
            raise va.Missing("not under test")
        if not url.endswith("basDd=20260930") or "kospi_dd_trd" not in url:
            return {"OutBlock_1": []}
        rows = [{"IDX_NM": "코스피", "MKTCAP": "100"}]
        return {"OutBlock_1": rows + ([{"IDX_NM": "코스피 200", "MKTCAP": "60"}] if late["arrived"] else [])}

    monkeypatch.setattr(va, "http_json", krx)
    monkeypatch.setattr(va, "http_bytes", krx)
    store = tmp_path / "store.json"
    va.fetch(store, va.date(2026, 10, 3), secrets)
    late["arrived"] = True
    va.fetch(store, va.date(2026, 10, 4), secrets)
    saved = json.loads(store.read_text(encoding="utf-8"))
    assert saved["series"]["krx_k200_mcap"]["points"]["2026-09-30"] == "60"
    assert saved["krxMonths"]["idx/kospi_dd_trd"]["2026-09"]["final"] is False


def test_partial_krx_month_end_is_asked_again(tmp_path, monkeypatch):
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    (secrets / "krx").write_text("FAKEKRXKEY", encoding="utf-8")
    names = ("코스피", "코스피 200", "코스피 200 정보기술", "코스피 200 초대형제외 지수", "KRX TMI", "KRX 반도체")
    late = {"arrived": False}

    def krx(url, headers, _secrets, *rest):
        if "krx.co.kr" not in url:
            raise va.Missing("not under test")
        day = url.rsplit("=", 1)[1]
        shown = names if (day != "20261030" or late["arrived"]) else ("코스피",)
        return {"OutBlock_1": [{"IDX_NM": n, "MKTCAP": "100"} for n in shown]}

    monkeypatch.setattr(va, "http_json", krx)
    monkeypatch.setattr(va, "http_bytes", krx)
    store = tmp_path / "store.json"
    va.fetch(store, va.date(2026, 11, 20), secrets)
    first = json.loads(store.read_text(encoding="utf-8"))
    assert first["krxMonths"]["idx/kospi_dd_trd"]["2026-10"]["partial"] is True
    assert "2026-10-30" not in first["series"]["krx_k200_mcap"]["points"]
    late["arrived"] = True
    va.fetch(store, va.date(2026, 11, 20), secrets)
    second = json.loads(store.read_text(encoding="utf-8"))
    record = second["krxMonths"]["idx/kospi_dd_trd"]["2026-10"]
    assert (record["partial"], record["final"]) == (False, True)
    assert second["series"]["krx_k200_mcap"]["points"]["2026-10-30"] == "100"


def test_fetch_failures_never_keep_the_key(tmp_path, monkeypatch):
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    for name in ("ecos", "krx"):
        (secrets / name).write_text(f"FAKE{name.upper()}KEY", encoding="utf-8")

    def echo(url, headers, _secrets, *rest):
        raise va.Missing(f"server said: bad request {url} {headers}")

    monkeypatch.setattr(va, "http_bytes", echo)
    monkeypatch.setattr(va, "http_json", echo)
    store = tmp_path / "store.json"
    result, code = va.fetch(store, va.date(2026, 11, 20), secrets)
    written = store.read_text(encoding="utf-8") + json.dumps(result, ensure_ascii=False)
    assert code == 1 and result["problems"]
    assert "FAKEECOSKEY" not in written and "FAKEKRXKEY" not in written and "***" in written


def test_window_is_twenty_calendar_years_even_with_gaps(tmp_path):
    points = ramp("2026-09", 300)
    for month in months("2015-12", 12):
        points.pop(month)
    _, result, _ = check_cli(tmp_path, store_with(ecos_kospi_per=points))
    per = row(result, "kr_per")
    assert (per["window"]["from"], per["window"]["points"]) == ("2006-10", 228)
    assert "창 짧음" in result["summary"]


def test_short_history_gives_no_percentile(tmp_path):
    _, result, _ = check_cli(tmp_path, store_with(ecos_kospi_per=ramp("2026-09", 59)))
    per = row(result, "kr_per")
    assert (per["status"], per["heatPct"]) == ("결측", None) and "표본 부족" in per["reason"]


def test_developed_and_emerging_valuation_are_missing_with_reason(tmp_path):
    _, result, _ = check_cli(tmp_path, store_with(ecos_kospi_per=ramp("2026-09", 240)))
    for indicator in ("dev_valuation_pct", "em_valuation_pct"):
        obs = observation(result, indicator)
        assert obs["value"] is None and "허용" in obs["computed"]["missing"]


def test_ratio_metrics_use_common_months_and_units(tmp_path):
    store = store_with(ecos_credit={"2026-09": "30000000000000", "2026-10": "31000000000000"},
                       ecos_kospi_mcap={"2026-09": "2000000000000"}, ecos_kosdaq_mcap={"2026-09": "1000000000000"})
    _, result, _ = check_cli(tmp_path, store)
    ratio = row(result, "kr_credit_ratio")
    # 신용융자 30조 원 / (코스피 2,000조 + 코스닥 1,000조, 천원 단위 ×1000) = 1.00%
    assert (ratio["latest"]["period"], ratio["latest"]["value"]) == ("2026-09", "1.00")


def test_record_appends_once_and_refuses_a_different_line(tmp_path):
    store = tmp_path / "store.json"
    store.write_text(json.dumps(store_with(ecos_kospi_per=ramp("2026-09", 240)), ensure_ascii=False), encoding="utf-8")
    latest, log = tmp_path / "latest.json", tmp_path / "valuation-log.jsonl"
    assert run(tmp_path, "check", "--store", str(store), "--as-of", "2026-11-27", "--out", str(latest)).returncode == 0
    first = run(tmp_path, "record", "--latest", str(latest), "--log", str(log), "--month", "2026-11")
    again = run(tmp_path, "record", "--latest", str(latest), "--log", str(log), "--month", "2026-11")
    assert (first.returncode, again.returncode) == (0, 0)
    assert "RECORDED" in first.stdout and "UNCHANGED" in again.stdout
    assert len(log.read_text(encoding="utf-8").splitlines()) == 1
    store.write_text(json.dumps(store_with(ecos_kospi_per=ramp("2026-09", 240, start=5)), ensure_ascii=False), encoding="utf-8")
    run(tmp_path, "check", "--store", str(store), "--as-of", "2026-11-27", "--out", str(latest))
    changed = run(tmp_path, "record", "--latest", str(latest), "--log", str(log), "--month", "2026-11")
    assert changed.returncode == 1 and "REFUSED" in changed.stdout


def test_recorded_single_source_valuation_has_zero_effect_in_decide(tmp_path):
    store = tmp_path / "store.json"
    store.write_text(json.dumps(store_with(ecos_kospi_per=ramp("2026-09", 240)), ensure_ascii=False), encoding="utf-8")
    latest, log = tmp_path / "latest.json", tmp_path / "valuation-log.jsonl"
    run(tmp_path, "check", "--store", str(store), "--as-of", "2026-11-27", "--out", str(latest))
    run(tmp_path, "record", "--latest", str(latest), "--log", str(log), "--month", "2026-11")
    policy = json.loads(json.dumps(POLICY))
    policy["indicators"].append({"id": "kr_valuation_pct", "sourceKind": "market", "tolerance": "0", "maxAgeMonths": 3})
    policy["longTermMacro"]["rules"].append({"indicator": "kr_valuation_pct", "neutral": "50", "scale": "50",
                                             "effects": {"sleeves": {"kr": "-1"}}})
    policy["cadence"]["minVerifiedMonths"] = 1
    (tmp_path / "policy.json").write_text(json.dumps(policy, ensure_ascii=False), encoding="utf-8")
    done = subprocess.run([sys.executable, str(POLICY_SCRIPT), "decide", "--policy", str(tmp_path / "policy.json"),
                           "--funds-dir", str(Path(__file__).parent / "fixtures/dc_limits"), "--log", str(log),
                           "--month", "2026-11"], capture_output=True, text=True, check=False)
    result = json.loads(done.stdout)
    audit = next(o for o in result["observations"] if o["indicator"] == "kr_valuation_pct")
    signal = next(r for r in result["indicatorSignals"] if r["indicator"] == "kr_valuation_pct")
    assert done.returncode == 0 and not audit["verified"] and "독립 출처 1곳" in audit["note"]
    assert (signal["state"], result["basePct"]["kr"]) == ("결측: 효과 0", "20")


def test_parsers_read_real_shapes_and_errors_hide_keys():
    ecos = {"StatisticSearch": {"row": [{"TIME": "202608", "DATA_VALUE": "11.2"}, {"TIME": "202609", "DATA_VALUE": "11.4"}]}}
    assert va.parse_ecos(ecos, "M") == {"2026-08": "11.2", "2026-09": "11.4"}
    with pytest.raises(va.Missing, match="INFO-200"):
        va.parse_ecos({"RESULT": {"CODE": "INFO-200", "MESSAGE": "해당하는 데이터가 없습니다."}}, "M")
    block = [{"IDX_NM": "코스피", "MKTCAP": "3990987923241281"}, {"IDX_NM": "코스피 200 초대형제외 지수", "MKTCAP": ""}]
    assert va.krx_values(block, ("코스피", "코스피 200 초대형제외 지수")) == {"코스피": "3990987923241281"}
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("csv/F51_1_s.csv", "date,LM893064105.Q,LM103164105.Q\n2026:Q1,1,80\n2026:Q2,2,ND\n")
    assert va.z1_column(buffer.getvalue(), "csv/F51_1_s.csv", "LM103164105.Q") == {"2026-Q1": "80"}
    assert va.scrub("https://ecos.bok.or.kr/api/StatisticSearch/SECRETKEY/json", ("SECRETKEY",)) == \
        "https://ecos.bok.or.kr/api/StatisticSearch/***/json"
