"""valuation.py: 허용 출처 밸류에이션·과열 지표 → 결정적 과거 백분위 → 정책 관측(승인 전 효과 0) 계약."""
from __future__ import annotations

import copy
import http.server
import ssl
import io
import json
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import zipfile
from decimal import Decimal
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / ".claude/plugins/investments-portfolio/skills/dc-pension-rules/scripts"
SCRIPT = SCRIPTS / "valuation.py"
POLICY_SCRIPT = SCRIPTS / "policy_alloc.py"
POLICY = json.loads((Path(__file__).parent / "fixtures/policy/policy.json").read_text(encoding="utf-8"))
# 합성 숫자(실제 KRX 값 아님). 필드 이름·모양만 실제 sto/stk_bydd_trd·idx/kospi_dd_trd 응답과 같다.
KRX_FIXTURE = json.loads((Path(__file__).parent / "fixtures/valuation/krx_synthetic.json").read_text(encoding="utf-8"))
TOP2 = ("krx_samsung_mcap", "krx_hynix_mcap", "krx_kospi_stocks_mcap")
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


@pytest.fixture(autouse=True)
def no_krx_pause(monkeypatch):
    """KRX 요청 간격은 실제 받기용. 간격 자체를 보는 테스트만 다시 켠다."""
    monkeypatch.setattr(va, "KRX_INTERVAL_SECONDS", 0, raising=False)


class KrxStub:
    """127.0.0.1의 KRX Open API 고정 응답 서버. 픽스처에 없는 날은 빈 OutBlock_1(휴장)이다."""

    def __init__(self, root: Path):
        self.days = copy.deepcopy({k: v for k, v in KRX_FIXTURE.items() if k != "_meta"})
        self.status: dict[str, int] = {}  # 엔드포인트 → 본문 대신 돌려줄 HTTP 상태(예: 401)
        self.failures: dict[str, int] = {}  # 엔드포인트 → 정상 응답 전에 돌려줄 503 횟수
        self.seen: list[tuple[str, str, str]] = []  # (엔드포인트, basDd, AUTH_KEY)
        self.secrets = root / "secrets"
        self.secrets.mkdir()
        (self.secrets / "krx").write_text("FAKEKRXKEY", encoding="utf-8")
        self.store = root / "store.json"
        stub = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                url = urllib.parse.urlsplit(self.path)
                endpoint = url.path.removeprefix("/svc/apis/")
                day = urllib.parse.parse_qs(url.query).get("basDd", [""])[0]
                stub.seen.append((endpoint, day, self.headers.get("AUTH_KEY", "")))
                if not url.path.startswith("/svc/apis/"):
                    status, body = 404, {}
                elif endpoint in stub.status:
                    status, body = stub.status[endpoint], {"respMsg": "Unauthorized API Call", "respCode": "401"}
                elif stub.failures.get(endpoint, 0) > 0:
                    stub.failures[endpoint] -= 1
                    status, body = 503, {}
                else:
                    status, body = 200, {"OutBlock_1": stub.days.get(endpoint, {}).get(day, [])}
                data = json.dumps(body, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"

    def asked(self, endpoint: str) -> list[str]:
        return [day for ep, day, _ in self.seen if ep == endpoint]


@pytest.fixture
def krx(tmp_path, monkeypatch):
    stub = KrxStub(tmp_path)
    thread = threading.Thread(target=stub.server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setattr(va, "KRX_BASE", stub.base + "/svc/apis/")
    monkeypatch.setattr(va, "Z1_ZIP", stub.base + "/z1.zip")
    monkeypatch.setattr(va, "KRX_FIRST_MONTH", "2026-10")
    yield stub
    stub.server.shutdown()
    stub.server.server_close()
    thread.join()


def saved(stub: KrxStub) -> dict:
    return json.loads(stub.store.read_text(encoding="utf-8"))


def top2_store(days: list[str], samsung: list[str] | None = None) -> dict:
    samsung = samsung or ["300"] * len(days)
    return store_with(krx_samsung_mcap=dict(zip(days, samsung)), krx_hynix_mcap={d: "200" for d in days},
                      krx_kospi_stocks_mcap={d: "1000" for d in days}, krx_kospi_mcap={d: "1000" for d in days})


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
        rows = [{"BAS_DD": "20260930", "IDX_NM": "코스피", "MKTCAP": "100"}]
        return {"OutBlock_1": rows + ([{"BAS_DD": "20260930", "IDX_NM": "코스피 200", "MKTCAP": "60"}] if late["arrived"] else [])}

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
        return {"OutBlock_1": [{"BAS_DD": day, "IDX_NM": n, "MKTCAP": "100"} for n in shown]}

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
    block = [{"BAS_DD": "20261120", "IDX_NM": "코스피", "MKTCAP": "3990987923241281"},
             {"BAS_DD": "20261120", "IDX_NM": "코스피 200 초대형제외 지수", "MKTCAP": ""}]
    assert va.krx_values(block, ("코스피", "코스피 200 초대형제외 지수"), "20261120") == {"코스피": "3990987923241281"}
    for bad in ({"IDX_NM": "코스피", "MKTCAP": "1"}, {"BAS_DD": "20261119", "IDX_NM": "코스피", "MKTCAP": "1"}):
        with pytest.raises(va.Missing, match="BAS_DD"):
            va.krx_values([bad], ("코스피",), "20261120")  # 날짜 없는·다른 날 행은 검산 근거가 못 됨
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("csv/F51_1_s.csv", "date,LM893064105.Q,LM103164105.Q\n2026:Q1,1,80\n2026:Q2,2,ND\n")
    assert va.z1_column(buffer.getvalue(), "csv/F51_1_s.csv", "LM103164105.Q") == {"2026-Q1": "80"}
    assert va.scrub("https://ecos.bok.or.kr/api/StatisticSearch/SECRETKEY/json", ("SECRETKEY",)) == \
        "https://ecos.bok.or.kr/api/StatisticSearch/***/json"


def top2_line(summary: str) -> str:
    return next(line for line in summary.splitlines() if "삼성전자(보통주)+SK하이닉스" in line)


def test_top2_share_is_computed_from_stock_daily_trades_and_settled_months_are_not_asked_again(krx):
    result, _ = va.fetch(krx.store, va.date(2026, 11, 20), krx.secrets)
    data = saved(krx)
    assert not [p for p in result["problems"] if p.startswith(TOP2)]
    assert data["series"]["krx_samsung_mcap"]["points"] == {"2026-10-30": "280", "2026-11-20": "300"}
    assert data["series"]["krx_hynix_mcap"]["points"] == {"2026-10-30": "160", "2026-11-20": "200"}
    # 분모 = 그날 유가증권 전 종목(삼성전자우 포함) 합, 분자에는 우선주 없음
    assert data["series"]["krx_kospi_stocks_mcap"]["points"] == {"2026-10-30": "1000", "2026-11-20": "1000"}
    assert {key for endpoint, _, key in krx.seen if not endpoint.startswith("/")} == {"FAKEKRXKEY"}
    assert data["krxMonths"]["sto/stk_bydd_trd"]["2026-10"]["final"] is True
    share = row(va.check(data, va.date(2026, 11, 20)), "kr_top2_share")
    assert (share["latest"]["period"], share["latest"]["value"], share["latestDay"]) == ("2026-11", "50.00", "2026-11-20")
    assert share["latestDayLabel"] == "그 달 확정 전 최근 거래일(월말 아님)"
    assert [s["series"] for s in share["sources"]] == list(TOP2)
    assert (share["crossCheck"]["status"], share["crossCheck"]["mismatchMonths"]) == ("맞음", [])  # 10월 +0.1%도 범위 안
    october = krx.asked("sto/stk_bydd_trd").count("20261030")
    va.fetch(krx.store, va.date(2026, 11, 20), krx.secrets)
    assert krx.asked("sto/stk_bydd_trd").count("20261030") == october == 1


def test_top2_share_unauthorized_service_is_a_named_fetch_failure(krx):
    krx.status["sto/stk_bydd_trd"] = 401
    result, code = va.fetch(krx.store, va.date(2026, 11, 20), krx.secrets)
    data = saved(krx)
    assert code == 1 and any(p.startswith("krx_samsung_mcap") and "401" in p for p in result["problems"])
    assert data["series"]["krx_kospi_mcap"]["points"]  # 지수 서비스는 그대로 받음
    assert len(krx.asked("sto/stk_bydd_trd")) == 1  # 401은 다시 묻지 않음
    share = row(va.check(data, va.date(2026, 11, 20)), "kr_top2_share")
    assert share["status"] == "결측" and share["fetchError"]
    assert "받기 실패" in share["reason"] and "401" in share["reason"] and "이용 승인" in share["reason"]
    assert "FAKEKRXKEY" not in krx.store.read_text(encoding="utf-8") + json.dumps(result, ensure_ascii=False)
    # 종목 서비스 실패는 정책 관측(코스피 PER·미국 주식/GDP) 입력 실패가 아니다 → 래퍼는 이때도 record한다
    assert {p.split(":")[0] for p in result["policyInputProblems"]} == {"ecos_kospi_per", "z1_nonfin_equity", "z1_gdp"}


def test_top2_share_walks_back_over_a_market_holiday_and_never_asks_weekends(krx):
    for endpoint in ("sto/stk_bydd_trd", "idx/kospi_dd_trd"):
        krx.days[endpoint]["20261029"] = [dict(r, BAS_DD="20261029") for r in krx.days[endpoint].pop("20261030")]
    va.fetch(krx.store, va.date(2026, 11, 22), krx.secrets)
    data = saved(krx)
    record = data["krxMonths"]["sto/stk_bydd_trd"]["2026-10"]
    assert (record["date"], record["final"]) == ("2026-10-29", True)
    assert "2026-10-30" in data["krxEmpty"]["sto/stk_bydd_trd"]
    assert not {"20261031", "20261121", "20261122"} & set(krx.asked("sto/stk_bydd_trd"))
    share = row(va.check(data, va.date(2026, 11, 22)), "kr_top2_share")
    assert (share["latestDay"], share["latest"]["value"]) == ("2026-11-20", "50.00")


def test_stock_rows_must_match_known_codes_names_and_market():
    rows = KRX_FIXTURE["sto/stk_bydd_trd"]["20261120"]
    names = tuple(va.SERIES[sid].spec[1] for sid in TOP2)
    assert va.stock_values(rows, names, "20261120") == {"005930": "300", "000660": "200", names[2]: "1000"}
    renamed = [dict(r, ISU_NM="하이닉스") if r["ISU_CD"] == "000660" else r for r in rows]
    assert va.stock_values(renamed, names, "20261120")["000660"] == "200"  # 2012-03 상호 변경 전 이름
    broken = {
        "이름": [dict(r, ISU_NM="SK스퀘어") if r["ISU_CD"] == "000660" else r for r in rows],
        "MKTCAP": [dict(r, MKTCAP="-") if r["ISU_CD"] == "900001" else r for r in rows],
        "두 번": rows + [rows[0]],
        "KOSDAQ": [dict(r, MKT_NM="KOSDAQ") if r["ISU_CD"] == "900002" else r for r in rows],
        "005930 없음": [r for r in rows if r["ISU_CD"] != "005930"],
        "BAS_DD": [dict(r, BAS_DD="20261119") if r["ISU_CD"] == "900001" else r for r in rows],
    }
    for message, block in broken.items():
        with pytest.raises(va.Missing, match=message):
            va.stock_values(block, names, "20261120")


def test_top2_share_cross_checks_the_total_against_the_kospi_index(tmp_path):
    days = [f"{m}-20" for m in months("2026-11", 203)]
    store = top2_store(days)
    result = va.check(store, va.date(2026, 11, 20))
    ok = row(result, "kr_top2_share")
    assert (ok["status"], ok["crossCheck"]["status"], ok["crossCheck"]["mismatchMonths"]) == ("정상", "맞음", [])
    store["series"]["krx_kospi_mcap"]["points"]["2026-11-20"] = "980"  # 전 종목 합이 지수 시총보다 2.04% 큼
    store["series"]["krx_kospi_mcap"]["points"]["2015-03-20"] = "1100"
    bad = va.check(store, va.date(2026, 11, 20))
    share = row(bad, "kr_top2_share")
    assert (share["status"], share["crossCheck"]["status"]) == ("검산 불일치", "불일치")
    assert share["crossCheck"]["mismatchMonths"] == ["2015-03", "2026-11"]
    assert "검산 불일치" in top2_line(bad["summary"]) and "2.041%" in top2_line(bad["summary"])
    del store["series"]["krx_kospi_mcap"]["points"]["2026-11-20"]
    unknown = row(va.check(store, va.date(2026, 11, 20)), "kr_top2_share")
    assert unknown["crossCheck"]["status"] == "검산 못 함" and unknown["status"] == "검산 불일치"
    store = top2_store(days)
    store["series"]["krx_kospi_mcap"]["points"]["2026-11-20"] = "1001"  # 전 종목 합이 0.1% 작음 = 행이 빠졌을 수 있음
    short = row(va.check(store, va.date(2026, 11, 20)), "kr_top2_share")
    assert (short["status"], short["crossCheck"]["status"], short["crossCheck"]["diffPct"]) == ("검산 불일치", "불일치", "-0.100")
    store = top2_store(days)
    store["series"]["krx_kospi_mcap"]["points"] = {}
    none = row(va.check(store, va.date(2026, 11, 20)), "kr_top2_share")
    assert (none["status"], len(none["crossCheck"]["uncheckedMonths"])) == ("검산 못 함", 203)


def test_top2_share_line_is_deterministic_and_says_the_history_starts_in_2010(tmp_path):
    days = [f"{m}-20" for m in months("2026-11", 203)]
    store = top2_store(days, [str(100 + i) for i in range(203)])
    first = check_cli(tmp_path, store, as_of="2026-11-20")
    second = check_cli(tmp_path, store, as_of="2026-11-20")
    assert first[2] == second[2]
    line = top2_line(first[1]["summary"])
    assert "결측" not in line and "과거 2010-01~2026-11 203점 중 과열 쪽 백분위 99.8" in line
    assert "창 짧음(목표 240점, 자료가 2010-01부터라)" in line


def test_krx_calls_are_spaced_and_only_transient_errors_are_retried_up_to_the_cap(krx, monkeypatch):
    monkeypatch.setattr(va, "KRX_INTERVAL_SECONDS", 0.05)
    calls: list[tuple[float, float]] = []
    real = va.http_json

    def timed(url, headers, secrets):
        start = time.monotonic()
        try:
            return real(url, headers, secrets)
        finally:
            calls.append((start, time.monotonic()))

    monkeypatch.setattr(va, "http_json", timed)
    krx.failures["sto/stk_bydd_trd"] = 2  # 503 두 번 뒤 정상
    result, _ = va.fetch(krx.store, va.date(2026, 11, 20), krx.secrets)
    assert not [p for p in result["problems"] if p.startswith(TOP2)]
    assert krx.asked("sto/stk_bydd_trd")[:3] == ["20261030"] * 3
    assert all(nxt[0] - prev[1] >= 0.05 for prev, nxt in zip(calls, calls[1:]))
    krx.failures["sto/stk_bydd_trd"] = 99
    krx.store.unlink()
    before = len(krx.asked("sto/stk_bydd_trd"))
    result, code = va.fetch(krx.store, va.date(2026, 11, 20), krx.secrets)
    assert code == 1 and any(p.startswith("krx_samsung_mcap") and "503" in p for p in result["problems"])
    assert len(krx.asked("sto/stk_bydd_trd")) - before == 1 + va.KRX_RETRIES


def test_top2_share_never_reaches_policy_observations(tmp_path):
    base = store_with(ecos_kospi_per=ramp("2026-09", 240))
    with_top2 = copy.deepcopy(base)
    with_top2["series"].update(top2_store([f"{m}-20" for m in months("2026-11", 203)])["series"])
    plain, top2 = va.check(base, va.date(2026, 11, 20)), va.check(with_top2, va.date(2026, 11, 20))
    assert row(top2, "kr_top2_share")["heatPct"] is not None
    assert plain["observations"] == top2["observations"]
    assert all(o["computed"]["metric"] != "kr_top2_share" for o in top2["observations"])


def test_krx_rows_must_be_for_the_asked_day_and_shape(krx):
    krx.days["sto/stk_bydd_trd"]["20261120"] = [dict(r, BAS_DD="20261119") for r in krx.days["sto/stk_bydd_trd"]["20261120"]]
    result, code = va.fetch(krx.store, va.date(2026, 11, 20), krx.secrets)
    assert code == 1 and any(p.startswith("krx_samsung_mcap") and "BAS_DD" in p for p in result["problems"])
    assert "2026-11-20" not in saved(krx)["series"]["krx_samsung_mcap"]["points"]
    assert "2026-11" not in saved(krx)["krxMonths"]["sto/stk_bydd_trd"]


@pytest.mark.parametrize("payload", [{}, {"respCode": "500", "respMsg": "error"}, {"OutBlock_1": None}, []])
def test_krx_response_without_a_block_list_is_a_failure_not_a_holiday(tmp_path, monkeypatch, payload):
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    (secrets / "krx").write_text("FAKEKRXKEY", encoding="utf-8")
    monkeypatch.setattr(va, "KRX_FIRST_MONTH", "2026-10")

    def krx(url, headers, _secrets, *rest):
        if "krx.co.kr" not in url:
            raise va.Missing("not under test")
        return payload

    monkeypatch.setattr(va, "http_json", krx)
    monkeypatch.setattr(va, "http_bytes", krx)
    store = tmp_path / "store.json"
    result, code = va.fetch(store, va.date(2026, 11, 20), secrets)
    data = json.loads(store.read_text(encoding="utf-8"))
    assert code == 1 and any(p.startswith("krx_samsung_mcap") and "OutBlock_1" in p for p in result["problems"])
    assert not data["krxEmpty"].get("sto/stk_bydd_trd") and not data["krxMonths"].get("sto/stk_bydd_trd")


@pytest.mark.parametrize("error, transient", [
    (urllib.error.URLError(ssl.SSLCertVerificationError("certificate verify failed")), False),
    (ssl.SSLError("wrong version number"), False),
    (urllib.error.URLError("unknown url type: htps"), False),
    (urllib.error.URLError(TimeoutError("timed out")), True),
    (TimeoutError("The read operation timed out"), True),
    (ConnectionResetError("reset by peer"), True),
])
def test_only_passing_network_errors_are_retried(monkeypatch, error, transient):
    calls = []

    def urlopen(request, timeout):
        calls.append(request.full_url)
        raise error

    monkeypatch.setattr(va.urllib.request, "urlopen", urlopen)
    with pytest.raises(va.Missing) as caught:
        va.krx_caller("FAKEKRXKEY", ("FAKEKRXKEY",))("https://data-dbg.krx.co.kr/svc/apis/sto/stk_bydd_trd?basDd=20261120")
    assert caught.value.transient is transient
    assert len(calls) == (1 + va.KRX_RETRIES if transient else 1)
