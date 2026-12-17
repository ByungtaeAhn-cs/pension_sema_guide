"""update_fund_data.py: 상품제안서 CSV → fund_data.json 변환의 순자산 단위와 위험등급 파싱."""
import csv
import importlib.util
import json
from decimal import Decimal as D

import pytest

import update_fund_data
from conftest import REPO_ROOT
from update_tdf_data import refresh_from_proposal

HEADER = [
    "펀드코드", "펀드명", "운용회사명", "수익률(3Y)", "수익률(1Y)", "수익률(6M)",
    "위험등급", "비율(%)", "1년투자비용(원)", "순자산총액(억원)", "설정일", "계열사 여부", "비고",
]


def csv_row(code="K55223D29737", risk="2등급(높은 위험)", net_assets="7,172"):
    return [code, f"시험펀드{code}", "시험운용", "18.99", "6.56", "-5.71",
            risk, "0.69", "1,000", net_assets, "20150101", "", "펀드"]


def convert(tmp_path, rows, dry_run=False):
    source = tmp_path / "proposal.csv"
    with open(source, "w", encoding="utf-8-sig", newline="") as f:
        csv.writer(f, lineterminator="\r\n").writerows([
            ["사업자명", "미래에셋증권"], ["제도유형", "DC/IRP"], ["상품유형", "실적배당형"],
            ["기준일", "2026-12-01, 제로인"], [], [], [], HEADER, *rows,
        ])
    codes = tmp_path / "codes.json"
    codes.write_text(json.dumps({"codes": [row[0] for row in rows if row[0]]}), encoding="utf-8")
    out = tmp_path / "funds"
    update_fund_data.process_csv(source, out, dry_run, codes)
    return out


def load(path):
    return json.loads(path.read_text(encoding="utf-8"))


def size_points(net_assets):
    path = (REPO_ROOT / ".claude/plugins/investments-portfolio/skills/fund-selection-criteria"
            / "scripts/fund_score.py")
    spec = importlib.util.spec_from_file_location("fund_score_for_units", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.size_points(D(net_assets))


# --- 순자산: 억원 → 천원 (1억원 = 100,000천원) ---

@pytest.mark.parametrize("eok, thousand_krw", [
    ("7,172", "717200000"), ("100", "10000000"), ("0.29", "29000"), ("0", "0"), ("", "0"),
])
def test_net_assets_are_stored_in_thousand_krw(eok, thousand_krw):
    fund = update_fund_data.parse_fund_data(csv_row(net_assets=eok), HEADER)
    assert fund["netAssets"] == thousand_krw


@pytest.mark.parametrize("eok, points", [("99", 0), ("100", 15), ("708", 15), ("1,000", 15)])
def test_size_score_threshold_is_10_billion_krw_of_the_source_csv(eok, points):
    fund = update_fund_data.parse_fund_data(csv_row(net_assets=eok), HEADER)
    assert size_points(fund["netAssets"]) == points


def test_converted_files_declare_the_net_assets_unit(tmp_path):
    out = convert(tmp_path, [csv_row()])
    for path in (out / "fund_data.json", out / "all" / "all_fund_data.json"):
        assert load(path)["_meta"]["netAssetsUnit"] == "천원"


def test_tdf_rows_carry_the_same_net_assets_as_the_converted_proposal(tmp_path):
    out = convert(tmp_path, [csv_row()])
    all_data = load(out / "all" / "all_fund_data.json")
    tdf = {"_meta": {}, "funds": [{"fundCode": "K55223D29737", "name": "KB 온국민 적격TDF 2055"}]}
    row = refresh_from_proposal(tdf, all_data)["funds"][0]
    assert row["netAssets"] == all_data["funds"][0]["netAssets"] == "717200000"


# --- 위험등급: 공백·줄바꿈 허용, 못 읽으면 멈춤 ---

@pytest.mark.parametrize("cell, expected", [
    ("2등급(높은 위험)", (2, "높은위험")),
    ("1등급\n(매우 높은 위험)", (1, "매우높은위험")),       # 26년 12월 상품제안서
    ("1등급\r\n(매우 높은\r\n위험)", (1, "매우높은위험")),
    (" 6 등급 ( 매우 낮은 위험 ) ", (6, "매우낮은위험")),
])
def test_risk_level_ignores_whitespace_and_line_breaks(cell, expected):
    assert update_fund_data.parse_risk_level(cell) == expected


@pytest.mark.parametrize("cell", ["", "높은 위험", "2등급", "2등급()", "0등급(없음)", "7등급(없음)", "12등급(없음)"])
def test_unreadable_risk_level_is_an_error_not_zero(cell):
    with pytest.raises(ValueError, match="위험등급"):
        update_fund_data.parse_risk_level(cell)


def test_proposal_with_line_breaks_in_risk_cells_converts(tmp_path):
    out = convert(tmp_path, [csv_row("K00000000001", "1등급\n(매우 높은 위험)"),
                             csv_row("K00000000002", "5등급\n(낮은 위험)")])
    for path in (out / "fund_data.json", out / "all" / "all_fund_data.json"):
        assert [(f["riskLevel"], f["riskName"]) for f in load(path)["funds"]] == [
            (1, "매우높은위험"), (5, "낮은위험")]


@pytest.mark.parametrize("dry_run", [False, True])
def test_unreadable_risk_rows_stop_the_conversion_before_any_file_is_written(tmp_path, dry_run):
    rows = [csv_row("K00000000001"), csv_row("K00000000002", "확인중"), csv_row("K00000000003", "")]
    with pytest.raises(ValueError) as error:
        convert(tmp_path, rows, dry_run)
    message = str(error.value)
    assert "K00000000002" in message and "확인중" in message and "K00000000003" in message
    assert "K00000000001" not in message
    assert not (tmp_path / "funds").exists()


def test_note_row_without_a_fund_code_is_still_skipped(tmp_path):
    note = ["", "※ 수익률은 세전 기준", *[""] * (len(HEADER) - 2)]
    out = convert(tmp_path, [csv_row(), note])
    assert load(out / "fund_data.json")["_meta"]["recordCount"] == 1
