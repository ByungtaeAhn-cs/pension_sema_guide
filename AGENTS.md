# PROJECT KNOWLEDGE BASE

> **Tool-call encoding**: Always write Korean (and other non-ASCII) strings in tool-call parameters as literal UTF-8; never as `\uXXXX` unicode escapes.

**Generated:** 2026-06-30
**Commit:** e75b991
**Branch:** main

## OVERVIEW

Korean retirement pension fund portfolio recommendation system for 과학기술공제회 (SEMA). Prompt-defined multi-agent system (no app runtime — logic lives in plugin markdown + a Python ETL/TDF-enrichment toolchain). Fund data sourced from 제로인(Zeroin), stored as JSON. Hallucination prevention is the core design constraint.

## STRUCTURE

```
pension_sema_guide/
├── AGENTS.md                   # This file (project knowledge base)
├── README.md                   # Public guide & quick start
│
├── .claude/                    # Claude Code project config
│   ├── settings.json           # enabledPlugins + extraKnownMarketplaces (pension-sema-guide)
│   └── plugins/                # Vendored marketplace + plugins (NOT a submodule)
│       ├── .claude-plugin/
│       │   └── marketplace.json  # Marketplace manifest (name: pension-sema-guide)
│       ├── investments-portfolio/  # AGENTS.md — 3 agents + portfolio-analyze + 11 skills
24#NV|│       ├── macro-analysis/          # AGENTS.md — 7 shared macro agents (no command)
25#KS|│       ├── stock-consultation/      # AGENTS.md — 5 agents + stock-consult command + 3 skills
26#NM|│       ├── equity-research/         # single equity-research-analyst agent
27#XT|│       └── pension-tax-advisor/     # AGENTS.md — 5 agents + tax-consult command + 4 skills

│       ├── macro-analysis/          # AGENTS.md — 7 shared macro agents (no command)
│       ├── stock-consultation/      # AGENTS.md — 5 agents + stock-consult command + 3 skills
│       └── equity-research/         # single equity-research-analyst agent
│
├── funds/                      # Core fund data (public, non-personal) — see funds/AGENTS.md
│   ├── fund_data.json          # Master data (204 investable funds)
│   ├── fund_fees.json          # Fee data (key: fundCode)
│   ├── fund_classification.json # Category classification (key: 펀드명, 9 types)
│   ├── tdf_data.json           # TDF master (75 funds, deterministic enrichment)
│   ├── tdf_fees.json           # TDF fees
│   ├── deposit_rates.json      # Deposit rates (manual-update only)
│   └── all/                    # Full universe (2169 funds, *_all_* — authoritative for TDF enrichment)
│
├── tests/                      # pytest suite for TDF enrichment (update_tdf_data.py)
├── index-data.json             # Market index data (index-fetcher output snapshot)
├── pytest.ini                  # testpaths=tests
│
├── portfolios/samples/         # Anonymized PUBLIC example reports only
│   └── sample-aggressive/      # 00-macro → 01-fund → 02-compliance → 03-verify → 04-summary
│
├── consultations/              # Stock/ETF consultation reports (non-personal)
├── resource/                   # Source CSV/XLSX from SEMA (monthly 상품제안서)
├── docs/                       # Reference documentation
├── scripts/                    # 검증/CI 도구 (verify_consistency.py 게이트) — scripts/AGENTS.md
├── .github/workflows/          # CI: consistency-gate.yml (gate + pytest, push/PR)
│
└── confidentialData/           # 🔒 개인정보 보관소 (GITIGNORED — 저장소 미포함)
    ├── investor-profile.md                  #   투자자 프로필
    ├── nouse/                  #   개인 투자계획·잔고
    └── portfolios/             #   실제(개인) 분석 산출물
```

## WHERE TO LOOK

| Task | Location | Notes |
|------|----------|-------|
| **Portfolio Analysis** | `.claude/plugins/investments-portfolio/` | Vendored multi-agent plugin |
| Plugin manifest | `.claude/plugins/.claude-plugin/marketplace.json` | Marketplace: pension-sema-guide |
| Fund master data | `funds/fund_data.json` | Single source of truth (204 funds, `_meta.version`) |
| Fund data schema | `funds/AGENTS.md` | Schema + join keys + TDF contract |
| Portfolio plugin | `.claude/plugins/investments-portfolio/AGENTS.md` | Orchestration + DC limits + anti-patterns |
| Macro agents | `.claude/plugins/macro-analysis/AGENTS.md` | 7 shared agents (reused by other plugins) |
| Stock/ETF consult | `.claude/plugins/stock-consultation/AGENTS.md` | stock-consult orchestration |
67#YT|| **Pension Tax Advisor** | `.claude/plugins/pension-tax-advisor/AGENTS.md` | tax-consult orchestration |

| Data ETL scripts | `.claude/plugins/investments-portfolio/skills/data-updater/scripts/` | CSV→JSON, TDF enrichment |
| Tests | `tests/AGENTS.md` | pytest suite (442 passed) |
| 정책 파일 → 코드 배분(새 경로) | `docs/policy-redesign.md` | `policy_alloc.py`·`tilt_validation.py`, 기존 경로와 나란히 |
| 밸류에이션 백분위·과열 점검(주간 보고서) | `docs/policy-redesign.md` §3.1 | `valuation.py`: ECOS·KRX 지수·KRX 유가증권 일별매매정보·연준 Z.1(허용 출처만) → git 무시 store → 과거 20년 백분위·결측·한 곳 출처·기준일 표시 → `kr/us/dev/em_valuation_pct` 관측(정책 승인 전 효과 0) |
| 추정 비중 규칙 알림(매일·매주) | `docs/policy-redesign.md` §5.1 | `drift_watch.py`: 실행 기준 + KRX 대리 → 추정 비중 → `rebalance` 밴드·70%·쏠림 → 새 이탈만 알림 |
| Verification / CI | `scripts/AGENTS.md` | 정합성 게이트·PII 스캔·git hook·CI |
| Annotation Convention | `docs/consistency/annotation-convention.md` | Data tagging rules |
| SSOT Registry | `docs/consistency/date-ssot-registry.md` | Single Source of Truth for dates |
| Public sample reports | `portfolios/samples/` | Anonymized examples ONLY |
| Source CSV files | `resource/` | Monthly 상품제안서 CSV/XLSX |
| **Personal data (🔒)** | `confidentialData/` | GITIGNORED — never committed |

## CONVENTIONS

### Commit Protocol

파일 변경 후 **반드시** 아래 절차를 따를 것:

1. **변경 요약 작성**: 무엇이 변경되었는지 명확히 정리
2. **커밋 메시지 제안**: 상세한 커밋 메시지 작성
3. **사용자 확인 요청**: 커밋 여부를 사용자에게 문의

**커밋 메시지 형식**:
```
<type>: <subject>

<body>
- 변경 사항 1
- 변경 사항 2

<footer>
```

**Type 종류**:
| Type | 설명 |
|------|------|
| `feat` | 새로운 기능/계획 추가 |
| `fix` | 오류 수정 |
| `docs` | 문서 수정 |
| `refactor` | 구조 변경 (기능 변화 없음) |
| `chore` | 기타 유지보수 |

### Language Policy

- 모든 설명과 지침은 항상 한국어로 작성할 것

### 개인정보 보관 정책 (confidentialData)

- **이 저장소는 공개(Public) 저장소입니다.** 개인정보는 절대 커밋하지 않는다.
- 개인별 데이터(투자자 프로필 `investor-profile.md`, 개인 투자계획·잔고, 실제 분석 산출물 등)는
  **반드시 `confidentialData/` 디렉토리에만 저장**한다.
- `confidentialData/`는 `.gitignore`에 등록되어 있어 저장소에 포함되지 않는다.
- 공개 가능한 예시는 **익명화**하여 `portfolios/samples/`에 둔다 (실명·생년·소속·계좌 금지).
- 커밋 전 `scripts/verify_no_pii.sh`로 PII 누출이 없는지 검증할 것.

## NOTES

- **Data source**: 과학기술공제회 퇴직연금 + 펀드평가사 제로인
- **Base date**: `funds/fund_data.json` `_meta`(version 2026-10-30, sourceFile `26년11월_상품제안서_퇴직연금(DCIRP).csv`, recordCount 204, missing `["K55105CK8670","K55205BU9205","K55223C80096"]`). `funds/all/` = 2169. TDF(`tdf_data.json`, 75개)는 `update_tdf_data.py --from-proposal`로 같은 상품제안서 기준일(2026-10-30)에 맞췄지만 별도 SSOT·누적 단위 — 직접 교차비교 금지. 예금 금리 2026-10-31(공제회 공개 페이지 기준일, 소유자 포털 값과 일치).
- **STALE**: `funds/README.md`(구버전 2015펀드/5분류) 무시. 실제 기준은 항상 각 JSON의 `_meta`.
- **Plugin**: `.claude/plugins/`는 vendored 마켓플레이스(`pension-sema-guide`) + 5개 플러그인(서브모듈 아님). 마켓플레이스 매니페스트는 `.claude/plugins/.claude-plugin/marketplace.json`, 각 플러그인 source는 `./<name>`(마켓플레이스 루트 `.claude/plugins` 기준 상대경로).

- **Plugin registration**: `.claude/settings.json`의 `extraKnownMarketplaces`(directory source, `path: ./.claude/plugins`)로 프로젝트를 열고 신뢰하면 자동 등록·프롬프트. 수동 등록 시 `/plugin marketplace add ./.claude/plugins` 후 `investments-portfolio@pension-sema-guide` 활성화
- **PII 검증**: `scripts/verify_no_pii.sh` (히스토리 전수 스캔), `scripts/verify_plugin.sh` (플러그인 매니페스트 검증)
- **Consistency Gate (NEW)**: `python3 scripts/verify_consistency.py` — dangling refs, date sync, freshness, dup tests, manifest 등 5개 항목 검증. 데이터 업데이트나 프롬프트 수정 후 필수 실행.
- **Annotation Convention**: `docs/consistency/annotation-convention.md` 참고.
- **SSOT Registry**: `docs/consistency/date-ssot-registry.md` 참고.
- **Tests**: `pytest` 442 passed (GREEN, 2026-11-23). `tests/conftest.py` 경로 설정이 올바르게 되어 있어 모듈 로드 이슈 없음.
