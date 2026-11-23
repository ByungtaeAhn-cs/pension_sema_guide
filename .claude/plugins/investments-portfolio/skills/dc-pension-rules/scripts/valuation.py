#!/usr/bin/env python3
"""밸류에이션 수준·대중 참여(빚투)·상장 증가·업종/초대형주 쏠림을 약관이 허용한 출처에서만 모아 과거 분포 백분위로 보인다.

fetch  : 한국은행 ECOS Open API·한국거래소 Open API(지수·유가증권 일별매매정보)·미 연준 Z.1 공개 CSV만 받아 git 무시 경로(store)에
         기간별로 더한다. KRX 종목 자료는 고른 두 종목과 전 종목 합만 남긴다. KRX 호출은 사이를 띄우고 일시 오류만 상한까지 다시 묻는다.
         FRED는 API로 받은 자료의 저장을 약관이 금지하고, Yahoo 등은 자동 수집 금지라 쓰지 않는다. 키 값은 출력하지 않는다.
check  : 외부 접속 없이 store만 읽어 Decimal로 계산한다. 같은 store·같은 --as-of면 같은 바이트.
         지표마다 최근 값·기준 기간·과거 창 안 과열 쪽 백분위·범위·출처(모두 한 곳)·결측·기준일 오래됨을 그대로 적는다.
record : check의 정책 지표 관측(kr/us/dev/em_valuation_pct)을 월 한 줄 JSONL(valuation-log)로 남긴다.
         policy_alloc.py decide --log <macro-log> --log <valuation-log>로 읽고, 정책 승인 전에는 비중 효과 0이다.
과거 백분위는 지금이 과거 분포의 어디쯤인지만 말한다. 시점을 맞히지 못하므로 이 출력으로 매매 시점을 정하지 않는다.
"""
from __future__ import annotations

import argparse
import calendar
import csv
import http.client
import io
import json
import os
import socket
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_EVEN
from pathlib import Path
from typing import Callable

sys.path.insert(0, str(Path(__file__).resolve().parent))
import policy_alloc as pa  # noqa: E402
from dc_limits import InputError, mapping  # noqa: E402

KST = timezone(timedelta(hours=9))
ZERO, HUNDRED, TENTH = Decimal(0), Decimal(100), Decimal("0.1")
ECOS_SEARCH = "https://ecos.bok.or.kr/api/StatisticSearch/{key}/json/kr/1/10000/{table}/{cycle}/{start}/{end}/{item}"
KRX_BASE = "https://data-dbg.krx.co.kr/svc/apis/"
Z1_ZIP = "https://www.federalreserve.gov/releases/z1/current/z1_csv_files.zip"
KRX_FIRST_MONTH = "2010-01"
KRX_LOOKBACK_DAYS = 10
# KRX 일별 값은 장 마감 뒤에 올라온다. 그 날부터 이만큼 지나야 빈 날(휴장)·그 달 월말 값을 확정으로 보고 다시 묻지 않는다.
KRX_SETTLED_DAYS = 7
WINDOW = {"M": 240, "Q": 80, "A": 20}
MIN_POINTS = {"M": 60, "Q": 20, "A": 10}
# 기준 기간 끝 달에서 --as-of 달까지 허용 개월: ECOS 월 자료는 약 2개월 늦게, Z.1은 분기 끝 약 2.5개월 뒤, 연 GDP는 다음 해 3월쯤 나온다.
MAX_AGE_MONTHS = {"M": 2, "Q": 6, "A": 23}
KRX_MAX_AGE_DAYS = 7
# KRX 호출은 사람 속도에 가깝게: 앞 응답이 끝난 뒤 이만큼 쉬고(다시 물을 때는 그 배수), 시간 초과·429·5xx만 이 횟수까지 다시 묻는다.
KRX_INTERVAL_SECONDS = 1.0
KRX_RETRIES = 2
# 유가증권 일별매매정보: 종목코드 → 응답 ISU_NM으로 받아들이는 이름(SK하이닉스는 2012-03 상호 변경 전 "하이닉스").
STOCK_NAMES = {"005930": ("삼성전자",), "000660": ("하이닉스", "SK하이닉스")}
KOSPI_STOCKS = "유가증권 전 종목 합"
# 전 종목 MKTCAP 합 − 같은 날 코스피 지수 상장시가총액(idx/kospi_dd_trd), 지수 대비 % 허용 범위.
# 2010-01~2026-11 203달 실측 +0.007~+0.176%(늘 전 종목 합이 큼). 아래로 벗어나면 응답에서 행이 빠졌을 수 있고,
# 위로 벗어나면 다른 시장·중복 행이 섞였을 수 있다. (결과 본 뒤 바꾼 정의: 처음엔 ±0.5%)
KRX_TOTAL_RANGE_PCT = (Decimal("-0.05"), Decimal("0.5"))
# 표시 기준(형 미승인 제안): 비중·매매와 무관하고 보고서 문구만 정한다.
HIGH, ELEVATED, LOW = Decimal(90), Decimal(80), Decimal(10)
ATTRIBUTION = ("한국은행 ECOS에서 제공된 정보", "한국거래소 통계정보", "Federal Reserve Board Z.1 Financial Accounts(public domain)")
DEV_EM_MISSING = ("결측: 약관상 자동 수집·저장이 허용된 선진국(미국 제외)·신흥국 밸류에이션 자료 없음"
                  "(MSCI·S&P는 사전 허락 필요, JPX·World Bank(WFE 원자료)·Shiller는 허용 문구 미확인, FRED는 저장 금지)")


class Missing(Exception):
    def __init__(self, message: str, status: int | None = None, transient: bool = False):
        super().__init__(message)
        self.status, self.transient = status, transient


@dataclass(frozen=True)
class Series:
    id: str
    provider: str
    freq: str
    label: str
    unit: str
    producer: str
    spec: tuple[str, ...]

    @property
    def publisher(self) -> str:
        return {"ecos": "한국은행 ECOS", "krx": "한국거래소 Open API", "z1": "Federal Reserve Board Z.1"}[self.provider]


def ecos(sid: str, table: str, cycle: str, item: str, start: str, label: str, unit: str, producer: str) -> Series:
    return Series(sid, "ecos", cycle, label, unit, producer, (table, cycle, item, start))


def krx(sid: str, endpoint: str, name: str) -> Series:
    return Series(sid, "krx", "D", f"{name} 상장시가총액", "원", "한국거래소", (endpoint, name))


def krx_stock(sid: str, code: str, label: str) -> Series:
    return Series(sid, "krx", "D", label, "원", "한국거래소", ("sto/stk_bydd_trd", code))


SERIES = {s.id: s for s in (
    ecos("ecos_kospi_per", "901Y014", "M", "1110000", "200401", "KOSPI 주가이익비율(PER)", "배", "한국거래소"),
    ecos("ecos_kospi_dy", "901Y014", "M", "1100000", "200401", "KOSPI 배당수익률", "%", "한국거래소"),
    ecos("ecos_kospi_mcap", "901Y014", "M", "1040000", "200501", "KOSPI 시가총액", "천원", "한국거래소"),
    ecos("ecos_kosdaq_mcap", "901Y014", "M", "2040000", "200401", "KOSDAQ 시가총액", "천원", "한국거래소"),
    ecos("ecos_kospi_firms", "901Y014", "M", "1010000", "200501", "KOSPI 회사수", "사", "한국거래소"),
    ecos("ecos_kosdaq_firms", "901Y014", "M", "2010000", "200401", "KOSDAQ 회사수", "사", "한국거래소"),
    ecos("ecos_credit", "901Y056", "M", "S23E", "199806", "신용융자 잔고", "원", "금융투자협회"),
    ecos("ecos_deposits", "901Y056", "M", "S23A", "199806", "투자자 예탁금", "원", "금융투자협회"),
    ecos("ecos_kospi_mcap_a", "901Y014", "A", "1040000", "1984", "KOSPI 연말 시가총액", "천원", "한국거래소"),
    ecos("ecos_gdp_a", "200Y105", "A", "1400", "1953", "명목 국내총생산(GDP)", "십억원", "한국은행"),
    ecos("ecos_ktb10", "721Y001", "M", "5050000", "200010", "국고채 10년 월평균 금리", "연%", "한국은행"),
    krx("krx_kospi_mcap", "idx/kospi_dd_trd", "코스피"),
    krx("krx_k200_mcap", "idx/kospi_dd_trd", "코스피 200"),
    krx("krx_k200_it_mcap", "idx/kospi_dd_trd", "코스피 200 정보기술"),
    krx("krx_k200_exmega_mcap", "idx/kospi_dd_trd", "코스피 200 초대형제외 지수"),
    krx("krx_tmi_mcap", "idx/krx_dd_trd", "KRX TMI"),
    krx("krx_semi_mcap", "idx/krx_dd_trd", "KRX 반도체"),
    krx_stock("krx_samsung_mcap", "005930", "삼성전자(보통주 005930) 상장시가총액"),
    krx_stock("krx_hynix_mcap", "000660", "SK하이닉스(000660) 상장시가총액"),
    krx_stock("krx_kospi_stocks_mcap", KOSPI_STOCKS, "유가증권시장 전 종목(우선주 포함) 상장시가총액 합"),
    Series("z1_nonfin_equity", "z1", "Q", "Nonfinancial corporate business; corporate equities; liability (market value)",
           "백만 달러", "Federal Reserve Board", ("csv/F51_1_s.csv", "LM103164105.Q")),
    Series("z1_gdp", "z1", "Q", "Gross domestic product (GDP), quarterly flow NSA", "백만 달러", "BEA(연준 Z.1 재게시)",
           ("csv/S1_1_i_q.csv", "FU086902005.Q")),
)}

Data = dict[str, dict[str, Decimal]]


def month_key(index: int) -> str:
    return pa.month_name(index)


def quarter_index(period: str) -> int:
    year, quarter = period.split("-Q")
    return int(year) * 4 + int(quarter) - 1


def quarter_key(index: int) -> str:
    return f"{index // 4:04d}-Q{index % 4 + 1}"


def end_month(period: str, freq: str) -> int:
    if freq == "M":
        return pa.month_index(period)
    if freq == "Q":
        index = quarter_index(period)
        return (index // 4) * 12 + (index % 4) * 3 + 2
    return int(period) * 12 + 11


def as_of_date(period: str, freq: str) -> str:
    if freq == "M":
        return period
    index = end_month(period, freq)
    year, month = index // 12, index % 12 + 1
    return f"{year:04d}-{month:02d}-{calendar.monthrange(year, month)[1]:02d}"


def share(part: Decimal, whole: Decimal) -> Decimal:
    return part / whole * HUNDRED


def both(a: dict[str, Decimal], b: dict[str, Decimal], fn: Callable[[Decimal, Decimal], Decimal]) -> dict[str, Decimal]:
    return {p: fn(a[p], b[p]) for p in sorted(set(a) & set(b)) if b[p] != 0}


def market_cap(d: Data) -> dict[str, Decimal]:
    """코스피+코스닥 시가총액(원). ECOS는 천원 단위."""
    return both(d["ecos_kospi_mcap"], d["ecos_kosdaq_mcap"], lambda x, y: (x + y) * 1000)


def us_equity_gdp(d: Data) -> dict[str, Decimal]:
    equity, gdp = d["z1_nonfin_equity"], {quarter_index(p): v for p, v in d["z1_gdp"].items()}
    out = {}
    for period, value in equity.items():
        index = quarter_index(period)
        flows = [gdp.get(i) for i in range(index - 3, index + 1)]
        if all(f is not None for f in flows) and sum(flows, ZERO) != 0:
            out[period] = share(value, sum(flows, ZERO))
    return out


def listed_net12(d: Data) -> dict[str, Decimal]:
    firms = both(d["ecos_kospi_firms"], d["ecos_kosdaq_firms"], lambda x, y: x + y)
    by_index = {pa.month_index(p): v for p, v in firms.items()}
    return {month_key(i): v - by_index[i - 12] for i, v in sorted(by_index.items()) if i - 12 in by_index}


@dataclass(frozen=True)
class Metric:
    id: str
    group: str
    label: str
    unit: str
    direction: int
    freq: str
    inputs: tuple[str, ...]
    compute: Callable[[Data], dict[str, Decimal]] | None
    places: Decimal
    note: str
    missing: str | None = None
    crosscheck: tuple[str, str] | None = None  # (계산에 쓴 합계 시계열, 같은 날 견줄 공식 합계 시계열)


CENT, WHOLE = Decimal("0.01"), Decimal(1)
METRICS = (
    Metric("kr_per", "valuation", "코스피 PER", "배", 1, "M", ("ecos_kospi_per",), lambda d: d["ecos_kospi_per"], CENT,
           "후행 PER(지난 1년 이익 기준, 한국거래소 산출)"),
    Metric("kr_dy", "valuation", "코스피 배당수익률", "%", -1, "M", ("ecos_kospi_dy",), lambda d: d["ecos_kospi_dy"], CENT,
           "낮을수록 비싼 쪽이라 낮은 쪽 기준 백분위"),
    Metric("kr_earnings_gap", "valuation", "코스피 이익수익률 − 국고채 10년", "%p", -1, "M", ("ecos_kospi_per", "ecos_ktb10"),
           lambda d: both(d["ecos_kospi_per"], d["ecos_ktb10"], lambda per, rate: HUNDRED / per - rate), CENT,
           "이익수익률 = 100 ÷ PER. 금리보다 주식 이익이 덜 남을수록(낮을수록) 비싼 쪽. 미국판은 S&P 이익 자료 라이선스 때문에 없음"),
    Metric("kr_mcap_gdp", "valuation", "코스피 시가총액/명목 GDP", "%", 1, "A", ("ecos_kospi_mcap_a", "ecos_gdp_a"),
           lambda d: both(d["ecos_kospi_mcap_a"], d["ecos_gdp_a"], lambda m, g: share(m * 1000, g * 1_000_000_000)), CENT,
           "연말 코스피 시총 ÷ 그해 명목 GDP(코스닥 제외)"),
    Metric("us_equity_gdp", "valuation", "미국 비금융법인 주식 시가/명목 GDP", "%", 1, "Q", ("z1_nonfin_equity", "z1_gdp"),
           us_equity_gdp, CENT, "연준 Z.1 비금융법인 주식(상장·비상장, 시가) ÷ 최근 4분기 명목 GDP 합"),
    Metric("kr_credit_ratio", "participation", "신용융자 잔고/코스피·코스닥 시총", "%", 1, "M",
           ("ecos_credit", "ecos_kospi_mcap", "ecos_kosdaq_mcap"),
           lambda d: both(d["ecos_credit"], market_cap(d), share), CENT, "같은 달 신용융자 잔고 ÷ 코스피+코스닥 시가총액"),
    Metric("kr_credit_level", "participation", "신용융자 잔고", "조원", 1, "M", ("ecos_credit",),
           lambda d: {p: v / Decimal(10) ** 12 for p, v in d["ecos_credit"].items()}, TENTH,
           "규모는 시장이 커지면 같이 커져 거의 늘 높게 나오니 시총 대비 줄과 같이 봐"),
    Metric("kr_deposit_ratio", "participation", "투자자 예탁금/코스피·코스닥 시총", "%", 1, "M",
           ("ecos_deposits", "ecos_kospi_mcap", "ecos_kosdaq_mcap"),
           lambda d: both(d["ecos_deposits"], market_cap(d), share), CENT, "주식 사려고 증권사에 넣어 둔 돈 ÷ 시가총액"),
    Metric("kr_listed_net12", "listing", "상장회사 수 12개월 순증(코스피+코스닥)", "사", 1, "M",
           ("ecos_kospi_firms", "ecos_kosdaq_firms"), listed_net12, WHOLE,
           "신규상장 건수가 아니라 신규상장 − 상장폐지(이전상장 포함)"),
    Metric("kr_ipo", "listing", "공모(IPO) 건수·공모금액", "", 1, "M", (), None, WHOLE, "",
           "결측: 자동 수집·저장이 허용된 공모 통계 출처 없음(KIND 이용 조건 확인 불가, 공공데이터포털 주식발행정보는 키 없음·저장 조건 미확인)"),
    Metric("kr_it_share", "concentration", "코스피200 정보기술 업종 시총/코스피 시총", "%", 1, "M",
           ("krx_k200_it_mcap", "krx_kospi_mcap"), lambda d: both(d["krx_k200_it_mcap"], d["krx_kospi_mcap"], share), CENT,
           "상장시가총액 기준, 그 달 마지막 공통 거래일"),
    Metric("kr_mega_share", "concentration", "코스피 초대형주 시총/코스피 시총", "%", 1, "M",
           ("krx_k200_mcap", "krx_k200_exmega_mcap", "krx_kospi_mcap"),
           lambda d: both(both(d["krx_k200_mcap"], d["krx_k200_exmega_mcap"], lambda a, b: a - b), d["krx_kospi_mcap"], share),
           CENT, "초대형주 = 코스피200 가운데 유동시총 비중 10%를 넘어 '코스피200 초대형제외 지수'가 뺀 종목. 종목은 시점마다 "
                 "바뀔 수 있고 이름은 확인하지 않았어"),
    Metric("kr_top2_share", "concentration", "삼성전자(보통주)+SK하이닉스 시총/코스피 시총", "%", 1, "M",
           ("krx_samsung_mcap", "krx_hynix_mcap", "krx_kospi_stocks_mcap"),
           lambda d: both(both(d["krx_samsung_mcap"], d["krx_hynix_mcap"], lambda a, b: a + b), d["krx_kospi_stocks_mcap"], share),
           CENT, "유가증권 일별매매정보의 종목별 상장시가총액, 그 달 마지막 거래일. 분자는 보통주만(삼성전자우 등 우선주 빼고), "
                 "분모는 그날 유가증권시장 전 종목(우선주 포함) 합. SK하이닉스는 2012-03 전 이름 하이닉스",
           crosscheck=("krx_kospi_stocks_mcap", "krx_kospi_mcap")),
    Metric("kr_semi_share", "concentration", "KRX 반도체 시총/KRX TMI(코스피+코스닥) 시총", "%", 1, "M",
           ("krx_semi_mcap", "krx_tmi_mcap"), lambda d: both(d["krx_semi_mcap"], d["krx_tmi_mcap"], share), CENT,
           "상장시가총액 기준, 그 달 마지막 공통 거래일"),
)
GROUPS = (("valuation", "밸류에이션 수준"), ("participation", "대중 참여(빚투)"), ("listing", "상장 증가"),
          ("concentration", "업종·초대형주 쏠림"))
POLICY_OBSERVATIONS = (("kr_valuation_pct", "kr_per", "market"), ("us_valuation_pct", "us_equity_gdp", "official"),
                       ("dev_valuation_pct", None, "market"), ("em_valuation_pct", None, "market"))


def scrub(text: str, secrets: tuple[str, ...]) -> str:
    for secret in secrets:
        if secret:
            text = text.replace(secret, "***")
    return text


def http_bytes(url: str, headers: dict[str, str], secrets: tuple[str, ...], limit: int = 64 << 20) -> bytes:
    try:
        request = urllib.request.Request(url, headers={"User-Agent": "pension-sema-guide valuation.py", **headers})
        with urllib.request.urlopen(request, timeout=60) as response:
            body = response.read(limit + 1)
    except urllib.error.HTTPError as exc:
        raise Missing(f"{urllib.parse.urlsplit(url).hostname}: {type(exc).__name__}: {scrub(str(exc), secrets)}",
                      status=exc.code, transient=exc.code == 429 or exc.code >= 500) from None
    except (OSError, http.client.HTTPException) as exc:
        raise Missing(f"{urllib.parse.urlsplit(url).hostname}: {type(exc).__name__}: {scrub(str(exc), secrets)}",
                      transient=passing(exc)) from None
    if len(body) > limit:
        raise Missing(f"{urllib.parse.urlsplit(url).hostname}: 응답이 {limit}바이트보다 큼")
    return body


def passing(exc: BaseException) -> bool:
    """다시 물으면 나을 수 있는 네트워크 오류만(시간 초과·연결 끊김·이름 조회·응답 중단). 인증서·TLS·주소 형식 오류는 같으니 다시 안 묻는다."""
    reason = exc.reason if isinstance(exc, urllib.error.URLError) else exc
    if isinstance(reason, ssl.SSLError):
        return False
    return isinstance(reason, (TimeoutError, ConnectionError, socket.gaierror, http.client.HTTPException))


def http_json(url: str, headers: dict[str, str], secrets: tuple[str, ...]) -> object:
    body = http_bytes(url, headers, secrets)
    try:
        return json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise Missing(f"{urllib.parse.urlsplit(url).hostname}: JSON 아님: {type(exc).__name__}") from None


def number_text(raw: object) -> str | None:
    text = str(raw if raw is not None else "").replace(",", "").strip()
    if not text or text in ("-", "ND", "NA"):
        return None
    try:
        value = Decimal(text)
    except InvalidOperation:
        return None
    return str(value) if value.is_finite() else None


def parse_ecos(payload: object, cycle: str) -> dict[str, str]:
    data = mapping(payload, "ECOS 응답")
    if "StatisticSearch" not in data:
        result = mapping(data.get("RESULT", {}), "ECOS RESULT")
        raise Missing(f"ECOS {result.get('CODE')}: {result.get('MESSAGE')}")
    points = {}
    for row in mapping(data["StatisticSearch"], "StatisticSearch").get("row", []):
        period, value = str(row.get("TIME", "")), number_text(row.get("DATA_VALUE"))
        if value is None:
            continue
        points[f"{period[:4]}-{period[4:6]}" if cycle == "M" else period[:4]] = value
    return points


def krx_values(block: list[dict], names: tuple[str, ...], day: str) -> dict[str, str]:
    """지수 일별시세 하루치(day = 물은 basDd) → 고른 지수의 MKTCAP. 날짜 없는·다른 날 행은 그날 값이라고 볼 수 없어 받기 실패."""
    out = {}
    for row in block:
        if row.get("BAS_DD") != day:
            raise Missing(f"지수 일별시세 행 BAS_DD {row.get('BAS_DD')!r}이 물은 날 {day}와 다름")
        name = row.get("IDX_NM")
        value = number_text(row.get("MKTCAP"))
        if name in names and value is not None and name not in out:
            out[name] = value
    return out


def stock_values(block: list[dict], names: tuple[str, ...], day: str) -> dict[str, str]:
    """유가증권 일별매매정보 하루치(day = 물은 basDd) → 고른 종목코드의 MKTCAP과 전 종목 MKTCAP 합(KOSPI_STOCKS).

    합계는 한 행이라도 빠지면 틀리므로, 모양이 어긋나면(다른 날 행·코스피 아닌 행·같은 코드 두 번·MKTCAP 없음·이름 다름·
    고른 종목 없음) 조용히 빼지 않고 그날 받기 실패로 멈춘다. 빈 블록은 휴장이다."""
    out: dict[str, str] = {}
    total, seen = ZERO, set()
    for row in block:
        code, name, market = row.get("ISU_CD"), row.get("ISU_NM"), row.get("MKT_NM")
        if row.get("BAS_DD") != day:
            raise Missing(f"유가증권 일별매매정보 행 BAS_DD {row.get('BAS_DD')!r}이 물은 날 {day}와 다름")
        if market != "KOSPI":
            raise Missing(f"유가증권 일별매매정보에 KOSPI 아닌 행({code} {market})")
        if code in seen:
            raise Missing(f"유가증권 일별매매정보에 종목 {code}이 두 번 나옴")
        seen.add(code)
        value = number_text(row.get("MKTCAP"))
        if value is None:
            raise Missing(f"종목 {code} MKTCAP 값 없음({row.get('MKTCAP')!r}), 전 종목 합을 못 냄")
        total += Decimal(value)
        if code in names:
            if name not in STOCK_NAMES[code]:
                raise Missing(f"종목 {code} 이름 {name!r}이 예상({'·'.join(STOCK_NAMES[code])})과 다름")
            out[code] = value
    if block:
        absent = [code for code in names if code != KOSPI_STOCKS and code not in out]
        if absent:
            raise Missing(f"유가증권 일별매매정보에 {', '.join(absent)} 없음")
        if KOSPI_STOCKS in names:
            out[KOSPI_STOCKS] = str(total)
    return out


def krx_block(payload: object) -> list[dict]:
    """휴장은 {"OutBlock_1": []}다. OutBlock_1 목록이 없는 200 응답(오류 객체 등)은 휴장으로 보지 않고 받기 실패다."""
    block = payload.get("OutBlock_1") if isinstance(payload, dict) else None
    if not isinstance(block, list) or not all(isinstance(row, dict) for row in block):
        keys = sorted(payload)[:5] if isinstance(payload, dict) else type(payload).__name__
        raise Missing(f"KRX 응답에 OutBlock_1 목록 없음({keys})")
    return block


def krx_caller(key: str, secrets: tuple[str, ...]) -> Callable[[str], list[dict]]:
    """KRX 호출 하나: 앞 응답이 끝난 뒤 KRX_INTERVAL_SECONDS(다시 물을 때는 그 배수)만큼 쉬고, 일시 오류만 KRX_RETRIES번까지 다시 묻는다.
    401·403 같은 거절은 다시 묻지 않는다."""
    finished: list[float] = []

    def call(url: str) -> list[dict]:
        attempt = 0
        while True:
            if finished:
                wait = KRX_INTERVAL_SECONDS * (attempt + 1) - (time.monotonic() - finished[0])
                if wait > 0:
                    time.sleep(wait)
            try:
                return krx_block(http_json(url, {"AUTH_KEY": key}, secrets))
            except Missing as exc:
                if not exc.transient or attempt >= KRX_RETRIES:
                    raise
                attempt += 1
            finally:
                finished[:] = [time.monotonic()]

    return call


def z1_column(archive: bytes, member: str, column: str) -> dict[str, str]:
    with zipfile.ZipFile(io.BytesIO(archive)) as zf:
        reader = csv.DictReader(io.StringIO(zf.read(member).decode("utf-8")))
        if column not in (reader.fieldnames or []):
            raise Missing(f"Z.1 {member}: {column} 열 없음")
        points = {}
        for row in reader:
            value = number_text(row.get(column))
            if value is not None:
                year, quarter = row["date"].split(":Q")
                points[f"{year}-Q{quarter}"] = value
    return points


def load_store(path: Path) -> dict:
    if not path.exists():
        return {"_meta": {"kind": "valuation-store"}, "series": {}, "revisions": [], "krxMonths": {}, "krxEmpty": {}}
    data = mapping(json.loads(path.read_text(encoding="utf-8")), "store")
    if mapping(data.get("_meta", {}), "store _meta").get("kind") != "valuation-store":
        raise InputError("store _meta.kind는 valuation-store여야 함")
    return data


def merge(store: dict, sid: str, points: dict[str, str], url: str, now: str) -> None:
    entry = store["series"].setdefault(sid, {"points": {}})
    for period, value in sorted(points.items()):
        old = entry["points"].get(period)
        if old is not None and old != value:
            store.setdefault("revisions", []).append({"series": sid, "period": period, "old": old, "new": value, "seenAt": now})
        entry["points"][period] = value
    entry["points"] = dict(sorted(entry["points"].items()))
    entry.update(url=url, fetchedAt=now, error=None)


def month_end(month: str) -> date:
    year, number = map(int, month.split("-"))
    return date(year, number, calendar.monthrange(year, number)[1])


def fetch(store_path: Path, as_of: date, secrets_dir: Path) -> tuple[dict, int]:
    as_of = min(as_of, datetime.now(KST).date())
    store = load_store(store_path)
    keys = {}
    for name in ("ecos", "krx"):
        path = secrets_dir / name
        key = path.read_text(encoding="utf-8").strip() if path.exists() else ""
        if key and any(ch.isspace() for ch in key):
            raise InputError(f"{name} 키 파일 형식 오류(공백·줄바꿈 포함). 키 값은 출력하지 않음")
        keys[name] = key
    secrets = tuple(k for k in keys.values() if k)
    now = datetime.now(KST).isoformat(timespec="seconds")
    problems: list[str] = []

    def fail(sid: str, message: str) -> None:
        message = scrub(message, secrets)
        problems.append(f"{sid}: {message}")
        store["series"].setdefault(sid, {"points": {}}).update(error=message, failedAt=now)

    for s in (s for s in SERIES.values() if s.provider == "ecos"):
        table, cycle, item, start = s.spec
        if not keys["ecos"]:
            fail(s.id, "ECOS 키 없음")
            continue
        end = as_of.strftime("%Y%m") if cycle == "M" else str(as_of.year)
        url = ECOS_SEARCH.format(key=keys["ecos"], table=table, cycle=cycle, start=start, end=end, item=item)
        try:
            merge(store, s.id, parse_ecos(http_json(url, {}, secrets), cycle), url.replace(keys["ecos"], "(인증키)"), now)
        except Missing as exc:
            fail(s.id, str(exc))

    endpoints: dict[str, list[Series]] = {}
    for s in (s for s in SERIES.values() if s.provider == "krx"):
        endpoints.setdefault(s.spec[0], []).append(s)
    current = as_of.strftime("%Y-%m")
    months = [month_key(i) for i in range(pa.month_index(KRX_FIRST_MONTH), pa.month_index(current) + 1)]
    krx_get = krx_caller(keys["krx"], secrets)
    for endpoint, wanted in sorted(endpoints.items()):
        if not keys["krx"]:
            for s in wanted:
                fail(s.id, "KRX 키 없음")
            continue
        done = store.setdefault("krxMonths", {}).setdefault(endpoint, {})
        empty = set(store.setdefault("krxEmpty", {}).get(endpoint, []))
        names = tuple(s.spec[1] for s in wanted)
        stopped = None
        expected: set[str] = set()
        for month in months:
            record = done.get(month, {})
            if record.get("final"):
                expected = set(record.get("names") or [s.spec[1] for s in wanted
                                                         if record["date"] in store["series"].get(s.id, {}).get("points", {})])
                continue
            last = min(month_end(month), as_of)
            for back in range(KRX_LOOKBACK_DAYS + 1):
                day = last - timedelta(days=back)
                iso = day.isoformat()
                # 확정 전 달은 매번 최근 날부터 다시 묻는다(늦게 채워진 지수 값을 놓치지 않게).
                if day.strftime("%Y-%m") != month:
                    break
                if day.weekday() >= 5 or iso in empty:
                    continue
                url = f"{KRX_BASE}{endpoint}?basDd={day:%Y%m%d}"
                try:
                    block = krx_get(url)
                    values = (stock_values(block, names, f"{day:%Y%m%d}") if endpoint.startswith("sto/")
                              else krx_values(block, names, f"{day:%Y%m%d}"))
                except Missing as exc:
                    stopped = f"{endpoint} basDd={day:%Y%m%d}: {exc}"
                    if exc.status in (401, 403):
                        stopped += f" — KRX Open API에서 이 키의 '{endpoint}' 서비스 이용 승인 확인 필요"
                    break
                if not values:
                    if (as_of - day).days >= KRX_SETTLED_DAYS:
                        empty.add(iso)
                    continue
                for s in wanted:
                    if s.spec[1] in values:
                        merge(store, s.id, {iso: values[s.spec[1]]}, f"{KRX_BASE}{endpoint}?basDd=YYYYMMDD", now)
                # 지난 확정 달에 있던 지수가 빠지면(먼저 올라온 지수만 있음) 확정하지 않고 다음 받기에서 같은 날을 다시 묻는다.
                partial = not expected <= set(values)
                done[month] = {"date": iso, "names": sorted(values), "partial": partial,
                               "final": not partial and (as_of - month_end(month)).days >= KRX_SETTLED_DAYS}
                if not partial:
                    expected = set(values)
                break
            if stopped:
                break
        store["krxEmpty"][endpoint] = sorted(empty)
        if stopped:
            for s in wanted:
                fail(s.id, stopped)

    try:
        archive = http_bytes(Z1_ZIP, {}, secrets)
        for s in (s for s in SERIES.values() if s.provider == "z1"):
            try:
                merge(store, s.id, z1_column(archive, *s.spec), Z1_ZIP, now)
            except (Missing, KeyError, ValueError, zipfile.BadZipFile) as exc:
                fail(s.id, f"{type(exc).__name__}: {exc}")
    except Missing as exc:
        for s in (s for s in SERIES.values() if s.provider == "z1"):
            fail(s.id, str(exc))

    store["_meta"] = {"kind": "valuation-store", "lastFetchAsOf": as_of.isoformat(), "lastFetchAt": now,
                      "note": "원시 시계열(ECOS·KRX·연준 Z.1). KRX는 제3자 제공 금지라 공개 저장소·다른 사람에게 옮기지 않는다"}
    store_path.parent.mkdir(parents=True, exist_ok=True)
    store_path.write_text(json.dumps(store, ensure_ascii=False, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    counts = {sid: len(store["series"].get(sid, {}).get("points", {})) for sid in sorted(SERIES)}
    # 정책 관측(record)에 들어가는 지표의 입력 시계열 실패만 따로: 표시용 지표(예: 종목 쏠림) 받기 실패가 정책 기록을 막지 않게.
    policy_inputs = {sid for m in METRICS if m.id in {metric for _, metric, _ in POLICY_OBSERVATIONS} for sid in m.inputs}
    return {"fetch": "PARTIAL" if problems else "OK", "problems": problems,
            "policyInputProblems": [p for p in problems if p.split(":", 1)[0] in policy_inputs],
            "points": counts}, (1 if problems else 0)


def series_data(store: dict, as_of: date) -> Data:
    """--as-of까지의 값만. KRX는 날짜(YYYY-MM-DD)별 값 그대로, 나머지는 기간(월·분기·연)별."""
    data: Data = {}
    for sid, s in SERIES.items():
        points = mapping(mapping(store.get("series", {}), "series").get(sid, {}), sid).get("points", {})
        if s.freq == "D":
            data[sid] = {p: Decimal(v) for p, v in points.items() if p <= as_of.isoformat()}
        else:
            data[sid] = {p: Decimal(v) for p, v in points.items() if period_end(p, s.freq) <= as_of}
    return data


def period_end(period: str, freq: str) -> date:
    return month_end(period) if freq == "M" else date.fromisoformat(as_of_date(period, freq))


def month_end_values(metric: Metric, data: Data) -> tuple[Data, dict[str, str]]:
    """KRX 입력은 모든 입력에 값이 있는 같은 날짜만 쓴다: 그 달의 마지막 공통 날짜 값이 월 값이다. 달 → 고른 날짜도 돌려준다."""
    daily = [sid for sid in metric.inputs if SERIES[sid].freq == "D"]
    if not daily:
        return data, {}
    chosen: dict[str, str] = {}
    for iso in sorted(set.intersection(*(set(data[sid]) for sid in daily))):
        chosen[iso[:7]] = iso
    aligned = dict(data)
    for sid in daily:
        aligned[sid] = {month: data[sid][iso] for month, iso in chosen.items()}
    return aligned, chosen


def cross_check(metric: Metric, data: Data, chosen: dict[str, str], window: list[str]) -> dict:
    """계산에 쓴 합계가 같은 날 공식 합계와 허용 차이 안인지 창 안 달마다 본다(최근 달은 따로 적음)."""
    total_id, official_id = metric.crosscheck
    diffs: dict[str, Decimal | None] = {}
    for month in window:
        day = chosen[month]
        total, official = data[total_id].get(day), data[official_id].get(day)
        diffs[month] = None if total is None or not official else (total - official) / official * HUNDRED
    low, high = KRX_TOTAL_RANGE_PCT
    current = diffs[window[-1]]
    status = "검산 못 함" if current is None else "맞음" if low <= current <= high else "불일치"
    known = [d for d in diffs.values() if d is not None]
    pct = lambda d: f"{d.quantize(Decimal('0.001'), rounding=ROUND_HALF_EVEN):+}"  # noqa: E731
    return {"against": official_id, "day": chosen[window[-1]], "status": status,
            "diffPct": None if current is None else pct(current), "rangePct": [str(low), str(high)],
            "windowRangePct": [pct(min(known)), pct(max(known))] if known else None,
            "mismatchMonths": [m for m, d in diffs.items() if d is not None and not low <= d <= high],
            "uncheckedMonths": [m for m, d in diffs.items() if d is None]}


def period_index(period: str, freq: str) -> int:
    return pa.month_index(period) if freq == "M" else quarter_index(period) if freq == "Q" else int(period)


def percentile(values: list[Decimal], current: Decimal, direction: int) -> dict:
    below = sum(1 for v in values if v < current)
    equal = sum(1 for v in values if v == current)
    above = len(values) - below - equal
    cooler = below if direction > 0 else above
    heat = (Decimal(cooler) + Decimal(equal) / 2) / len(values) * HUNDRED
    return {"below": below, "equal": equal, "above": above, "heatPct": heat.quantize(TENTH, rounding=ROUND_HALF_EVEN)}


def level(heat: Decimal) -> str:
    if heat >= HIGH:
        return "높음"
    if heat >= ELEVATED:
        return "다소 높음"
    return "낮음" if heat <= LOW else "중간"


def fmt(value: Decimal, places: Decimal) -> str:
    return f"{value.quantize(places, rounding=ROUND_HALF_EVEN):,}" if places == WHOLE else str(value.quantize(places, rounding=ROUND_HALF_EVEN))


def source_rows(metric: Metric, store: dict, last: dict[str, str]) -> list[dict]:
    out = []
    for sid in metric.inputs:
        s, entry = SERIES[sid], mapping(store.get("series", {}), "series").get(sid, {})
        out.append({"series": sid, "label": s.label, "publisher": s.publisher, "producer": s.producer,
                    "url": entry.get("url"), "fetchedAt": entry.get("fetchedAt"), "lastPeriod": last.get(sid),
                    "fetchError": entry.get("error")})
    return out


def source_label(sources: list[dict]) -> str:
    providers = {s["publisher"] for s in sources}
    producers = "·".join(dict.fromkeys(s["producer"] for s in sources))
    if providers == {"한국은행 ECOS"}:
        return f"한 곳 출처: {producers} 작성·한국은행 ECOS 게시(독립 2곳 검증 아님)"
    if providers == {"한국거래소 Open API"}:
        return "한 곳 출처: 한국거래소 자체 API(1차, 독립 2곳 검증 아님)"
    return f"한 곳 출처: 연준 Z.1 공식 통계({producers}, 독립 2곳 검증 아님)"


def evaluate(metric: Metric, data: Data, store: dict, as_of: date) -> dict:
    row = {"id": metric.id, "group": metric.group, "label": metric.label, "unit": metric.unit,
           "direction": "높을수록 과열" if metric.direction > 0 else "낮을수록 과열", "note": metric.note,
           "status": "결측", "reason": None, "latest": None, "inputValue": None, "window": None, "heatPct": None,
           "rank": None, "range": None, "level": None, "stale": False, "staleNote": None, "latestDay": None,
           "latestDayLabel": None, "fetchError": None, "crossCheck": None}
    last = {sid: max(data[sid]) for sid in metric.inputs if data.get(sid)}
    row["sources"] = source_rows(metric, store, last)
    row["independentSources"] = 1 if row["sources"] else 0
    row["sourceLabel"] = source_label(row["sources"]) if row["sources"] else "출처 없음"
    if metric.compute is None:
        row["reason"] = metric.missing
        return row
    errors = {s["series"]: s["fetchError"] for s in row["sources"] if s["fetchError"]}
    if errors:
        row["fetchError"] = "; ".join(f"{sid}({e})" for sid, e in errors.items())
    absent = [sid for sid in metric.inputs if not data.get(sid)]
    if absent:
        failed = [f"{sid}({errors[sid]})" for sid in absent if sid in errors]
        row["reason"] = "결측: 자료 없음 " + ", ".join(absent) + (" — 받기 실패 " + "; ".join(failed) if failed else "")
        return row
    aligned, chosen = month_end_values(metric, data)
    latest_day = max(chosen.values()) if chosen else None
    values = metric.compute(aligned)
    if not values:
        row["reason"] = "결측: 입력 시계열의 겹치는 기간(같은 날짜) 없음"
        return row
    periods = sorted(values, key=lambda p: period_index(p, metric.freq))
    latest = periods[-1]
    current = values[latest]
    row["latest"] = {"period": latest, "value": fmt(current, metric.places)}
    row["inputValue"] = str(current)
    first = period_index(latest, metric.freq) - WINDOW[metric.freq] + 1
    window = [p for p in periods if period_index(p, metric.freq) >= first]
    row["window"] = {"from": window[0], "to": window[-1], "points": len(window), "target": WINDOW[metric.freq],
                     "dataStart": periods[0]}
    if metric.crosscheck:
        row["crossCheck"] = cross_check(metric, data, chosen, window)
    if latest_day:
        row["latestDay"] = latest_day
        records = [mapping(store.get("krxMonths", {}), "krxMonths").get(SERIES[sid].spec[0], {}).get(latest_day[:7], {})
                   for sid in metric.inputs if SERIES[sid].freq == "D"]
        settled = all(r.get("final") and r.get("date") == latest_day for r in records)
        row["latestDayLabel"] = "월말 거래일" if settled else "그 달 확정 전 최근 거래일(월말 아님)"
        age = (as_of - date.fromisoformat(latest_day)).days
        if age > KRX_MAX_AGE_DAYS:
            row["stale"], row["staleNote"] = True, f"최근 값 {row['latestDay']}, {age}일 전(허용 {KRX_MAX_AGE_DAYS}일)"
    else:
        age = pa.month_index(as_of.strftime("%Y-%m")) - end_month(latest, metric.freq)
        if age > MAX_AGE_MONTHS[metric.freq]:
            row["stale"], row["staleNote"] = True, f"기준 기간 {latest}, {age}개월 전(허용 {MAX_AGE_MONTHS[metric.freq]}개월)"
    if len(window) < MIN_POINTS[metric.freq]:
        row["reason"] = f"결측: 표본 부족 {len(window)}점(최소 {MIN_POINTS[metric.freq]}점)"
        return row
    sample = [values[p] for p in window]
    rank = percentile(sample, current, metric.direction)
    low = min(window, key=lambda p: (values[p], p))
    high = max(window, key=lambda p: (values[p], p))
    ordered = sorted(sample)
    middle = len(ordered) // 2
    median = ordered[middle] if len(ordered) % 2 else (ordered[middle - 1] + ordered[middle]) / 2
    checked = row["crossCheck"]
    mismatch = bool(checked and (checked["status"] == "불일치" or checked["mismatchMonths"]))
    status = ("기준일 오래됨" if row["stale"] else "최근 받기 실패(이전 값)" if row["fetchError"]
              else "검산 불일치" if mismatch else "검산 못 함" if checked and checked["status"] == "검산 못 함" else "정상")
    row.update(status=status, heatPct=str(rank["heatPct"]), level=level(rank["heatPct"]),
               rank={k: rank[k] for k in ("below", "equal", "above")},
               range={"min": {"period": low, "value": fmt(values[low], metric.places)},
                      "max": {"period": high, "value": fmt(values[high], metric.places)},
                      "median": fmt(median, metric.places)})
    return row


def observations(rows: dict[str, dict]) -> list[dict]:
    out = []
    for indicator, metric_id, kind in POLICY_OBSERVATIONS:
        row = rows.get(metric_id) if metric_id else None
        if row is None or row["heatPct"] is None:
            missing = DEV_EM_MISSING if row is None else (row["reason"] or "결측: 백분위 없음")
            out.append({"indicator": indicator, "value": None, "asOf": None, "sourceKind": kind, "sources": [],
                        "computed": {"by": "valuation.py", "metric": metric_id, "missing": missing}})
            continue
        metric = next(m for m in METRICS if m.id == metric_id)
        as_of = as_of_date(row["latest"]["period"], metric.freq)
        text = "; ".join(f"{s['label']} {s['lastPeriod']}" for s in row["sources"])
        publisher = row["sources"][0]["publisher"] + "(작성: " + "·".join(dict.fromkeys(s["producer"] for s in row["sources"])) + ")"
        out.append({"indicator": indicator, "value": row["heatPct"], "asOf": as_of, "sourceKind": kind,
                    "sources": [{"publisher": publisher, "url": row["sources"][0]["url"] or "",
                                 "accessedAt": row["sources"][0]["fetchedAt"] or "",
                                 "originalText": f"{text} → {metric.label} {row['latest']['value']}{metric.unit}",
                                 "value": row["inputValue"], "asOf": as_of}],
                    "computed": {"by": "valuation.py", "metric": metric_id, "inputValue": row["inputValue"],
                                 "window": row["window"], "rank": row["rank"], "direction": metric.direction,
                                 "stale": row["stale"], "fetchError": row["fetchError"],
                                 "method": "과열 쪽 중간 순위 백분위 = (덜 과열인 점 + 같은 점/2) ÷ 창 점수 × 100"}})
    return out


def cross_check_text(check: dict) -> str:
    where = f"분모(전 종목 합)와 {check['day']} 코스피 지수 상장시가총액"
    allowed = f"허용 {check['rangePct'][0]}~+{check['rangePct'][1]}%"
    if check["status"] == "검산 못 함":
        text = f". 경고: 검산 못 함({check['day']} 코스피 지수 상장시가총액 없음)"
    elif check["status"] == "맞음":
        text = f". 검산: {where} 차이 {check['diffPct']}%({allowed})"
    else:
        text = f". 경고: 검산 불일치, {where} 차이 {check['diffPct']}%({allowed})"
    months = check["mismatchMonths"]
    if months:
        text += f". 경고: 검산 불일치 달 창 안 {len(months)}개({', '.join(months[:3])}{' 등' if len(months) > 3 else ''})"
    if check["uncheckedMonths"]:
        text += f". 같은 날 지수 시총이 없어 검산 못 한 달 {len(check['uncheckedMonths'])}개"
    return text


def describe(row: dict) -> str:
    unit = row["unit"]
    if row["latest"] is None:
        return f"- {row['label']}: 결측 — {row['reason'].removeprefix('결측: ')}"
    head = f"- {row['label']}: {row['latest']['value']}{unit} ({row['latest']['period']}"
    head += f", {row['latestDayLabel']} {row['latestDay']})" if row["latestDay"] else ")"
    if row["heatPct"] is None:
        text = head + f" — 백분위 결측: {row['reason'].removeprefix('결측: ')}"
    else:
        w, r = row["window"], row["range"]
        hotter = row["rank"]["above"] if row["direction"] == "높을수록 과열" else row["rank"]["below"]
        text = (head + f" — 과거 {w['from']}~{w['to']} {w['points']}점 중 과열 쪽 백분위 {row['heatPct']}({row['level']}),"
                f" 더 과열이었던 기간 {hotter}점. 범위 {r['min']['value']}~{r['max']['value']}{unit}, 중앙값 {r['median']}{unit}")
        if w["points"] < w["target"]:
            text += (f". 창 짧음(목표 {w['target']}점, 자료가 {w['from']}부터라)" if w["from"] == w["dataStart"]
                     else f". 창 짧음(목표 {w['target']}점)")
    if row["stale"]:
        text += f". 경고: 기준일 오래됨({row['staleNote']})"
    if row["fetchError"]:
        text += f". 경고: 이번에 받기 실패, 전에 받은 값으로 계산({row['fetchError']})"
    if row["crossCheck"]:
        text += cross_check_text(row["crossCheck"])
    text += f". {row['sourceLabel']}"
    return text + (f". {row['note']}" if row["note"] else "")


def summary_text(result: dict) -> str:
    rows = result["metrics"]
    counts = {name: sum(1 for r in rows if r["level"] == name) for name in ("높음", "다소 높음", "중간", "낮음")}
    lines = [f"과열 점검 ({result['_meta']['asOf']} 기준, valuation.py 출력 그대로)",
             "- 비중은 이걸로 움직이지 않아. 장기 기본 비중의 밸류에이션 칸은 정책 승인 전이라 효과 0이고, 켜는 건 형 승인 뒤야.",
             "- 과열 쪽 백분위 = 과거 창 안에서 지금보다 덜 과열이었던 기간 비율(같은 값은 절반). 90 이상 높음, 80 이상 다소 높음, "
             "10 이하 낮음(보고서 표시 기준일 뿐 매매 신호 아님).",
             "- 한눈에: " + " · ".join(f"{k} {v}개" for k, v in counts.items())
             + f" · 결측 {sum(1 for r in rows if r['heatPct'] is None)}개 · 기준일 오래됨 {sum(1 for r in rows if r['stale'])}개"
             + f" · 받기 실패 {sum(1 for r in rows if r['fetchError'])}개"]
    for group, title in GROUPS:
        lines.append(f"■ {title}")
        lines += [describe(r) for r in rows if r["group"] == group]
    lines.append("■ 장기 기본 비중 칸(정책 지표) 상태")
    for o in result["observations"]:
        if o["value"] is None:
            lines.append(f"- {o['indicator']}: 결측 — {o['computed']['missing'].removeprefix('결측: ')}")
        else:
            lines.append(f"- {o['indicator']}: {o['value']}({o['computed']['metric']} 기준, {o['asOf']}) — 정책 승인 전이라 비중 효과 0"
                         + (", 기준일 오래됨" if o["computed"]["stale"] else ""))
    lines.append("읽는 법: 밸류에이션은 먼 미래(10년) 수익률과 관계가 있어도 시점은 못 맞혀. 이 표로 사고팔 때를 정하지 않아.")
    lines.append("출처 표시: " + " · ".join(ATTRIBUTION) + ". 모든 줄이 한 곳 출처라 독립 2곳 검증은 아니야.")
    return "\n".join(lines)


def check(store: dict, as_of: date) -> dict:
    data = series_data(store, as_of)
    rows = [evaluate(m, data, store, as_of) for m in METRICS]
    result = {"_meta": {"kind": "valuation-check", "asOf": as_of.isoformat(), "storeSha256": pa.sha256(store),
                        "attribution": list(ATTRIBUTION)},
              "metrics": rows, "observations": observations({r["id"]: r for r in rows}),
              "revisions": [r for r in store.get("revisions", []) if r.get("series") in SERIES][-20:]}
    result["summary"] = summary_text(result)
    return result


def record(latest: dict, log_path: Path, month: str, replace: bool) -> tuple[str, int]:
    pa.month_index(month)
    if latest.get("_meta", {}).get("kind") != "valuation-check":
        raise InputError("--latest는 valuation.py check 출력이어야 함")
    line = {"month": month, "collectedAt": latest["_meta"]["asOf"], "source": "valuation.py check",
            "storeSha256": latest["_meta"]["storeSha256"], "observations": latest["observations"], "alerts": []}
    text = json.dumps(line, ensure_ascii=False, sort_keys=True)
    existing = log_path.read_text(encoding="utf-8").splitlines() if log_path.exists() else []
    kept, found = [], None
    for raw in existing:
        if raw.strip() and json.loads(raw).get("month") == month:
            found = raw
        elif raw.strip():
            kept.append(raw)
    if found == text:
        return f"UNCHANGED {month}", 0
    if found is not None and not replace:
        return f"REFUSED {month}: 이미 다른 값이 기록됨(--replace로만 바꿈)", 1
    kept.append(text)
    kept.sort(key=lambda raw: json.loads(raw)["month"])
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_path.write_text("\n".join(kept) + "\n", encoding="utf-8")
    return f"{'REPLACED' if found else 'RECORDED'} {month}", 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    fetch_cmd = commands.add_parser("fetch", help="허용 출처에서 받아 store에 더함")
    check_cmd = commands.add_parser("check", help="store로 백분위·결측·기준일 판정(외부 접속 없음)")
    for command in (fetch_cmd, check_cmd):
        command.add_argument("--store", type=Path, required=True)
        command.add_argument("--as-of", default=datetime.now(KST).date().isoformat())
    fetch_cmd.add_argument("--secrets-dir", type=Path,
                           default=Path(os.environ.get("DORI_SECRETS_DIR", Path.home() / ".config/dori-secrets")))
    check_cmd.add_argument("--out", type=Path, help="결과 JSON도 저장(record·summary가 읽음)")
    summary_cmd = commands.add_parser("summary", help="check 결과의 보고서용 글")
    record_cmd = commands.add_parser("record", help="정책 지표 관측을 월 한 줄 JSONL로")
    for command in (summary_cmd, record_cmd):
        command.add_argument("--latest", type=Path, required=True)
    record_cmd.add_argument("--log", type=Path, required=True)
    record_cmd.add_argument("--month", required=True)
    record_cmd.add_argument("--replace", action="store_true", help="같은 달 다른 줄이 있으면 바꿈")
    args = parser.parse_args(argv)
    try:
        if args.command == "summary":
            print(mapping(json.loads(args.latest.read_text(encoding="utf-8")), "latest")["summary"])
            return 0
        if args.command == "record":
            message, code = record(mapping(json.loads(args.latest.read_text(encoding="utf-8")), "latest"),
                                   args.log, args.month, args.replace)
            print(message)
            return code
        as_of = date.fromisoformat(args.as_of)
        if args.command == "fetch":
            result, code = fetch(args.store, as_of, args.secrets_dir)
        else:
            result, code = check(load_store(args.store), as_of), 0
            if args.out:
                args.out.write_text(pa.dump(result) + "\n", encoding="utf-8")
    except (InputError, OSError, ValueError, KeyError, TypeError, InvalidOperation) as exc:
        result, code = {"status": "ERROR", "messages": [f"{type(exc).__name__}: {exc}"]}, 1
    print(pa.dump(result))
    return code


if __name__ == "__main__":
    sys.exit(main())
