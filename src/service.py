"""
서비스 핵심 로직 — API 서버(src/api.py)와 Streamlit 화면(app/streamlit_app.py)이 함께 쓴다.

데이터 선택 (위에서부터 있는 것을 사용)
  1) real   : data/processed/merged.csv + data/raw/ecos_rate.csv  (clean.py 결과, 키로 수집한 사람)
  2) serve  : data/serve/contracts.csv.gz + data/serve/ecos_rate.csv (GitHub에 올린 배포용 전체 데이터)
  3) sample : data/sample/ (그룹별 최대 40건 샘플)
  - 환경변수 DATA_SOURCE=sample (또는 serve) 로 강제 지정 가능

단위
  - 금액: 만원 (API 원본 GRFE·RTFE 단위 그대로)
  - 금리·대출비율: % (예: 4.0 = 4%)

계산식 (요건정의서 3장)
  전세 연 비용 = 보증금×대출비율×대출금리 + 보증금×(1−대출비율)×예금금리
  월세 연 비용 = 월세×12 + 월세 보증금×예금금리
"""
from __future__ import annotations

import math
import os
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
REAL_CONTRACTS = ROOT / "data" / "processed" / "merged.csv"
REAL_RATES = ROOT / "data" / "raw" / "ecos_rate.csv"
SERVE_CONTRACTS = ROOT / "data" / "serve" / "contracts.csv.gz"
SERVE_RATES = ROOT / "data" / "serve" / "ecos_rate.csv"
SAMPLE_CONTRACTS = ROOT / "data" / "sample" / "contracts_sample.csv"
SAMPLE_RATES = ROOT / "data" / "sample" / "ecos_rate_sample.csv"
PATHS = {
    "real": (REAL_CONTRACTS, REAL_RATES),
    "serve": (SERVE_CONTRACTS, SERVE_RATES),
    "sample": (SAMPLE_CONTRACTS, SAMPLE_RATES),
}

ALL = "전체"
USAGES = ["아파트", "연립다세대", "단독다가구", "오피스텔"]
AREA_BANDS = ["33㎡ 미만", "33~60㎡", "60~85㎡", "85㎡ 이상"]
LOW_CONFIDENCE_MAX = 3          # 거래 3건 이하 → 신뢰도 낮음

# ECOS 항목코드 (reports/count_check.md 3단계와 동일)
RATE_DEPOSIT = "BEABAA211"      # 121Y002 정기예금
RATE_JEONSE = "BECBLA03041"     # 121Y006 전세자금대출
RATE_MORTGAGE = "BECBLA0302"    # 121Y006 주택담보대출 (전세자금대출이 없을 때 대체)

# 범위 밖 입력 판정 기준
MAX_AMOUNT = 1_000_000          # 만원 = 100억원
MAX_RATE = 20.0                 # %

CONTRACT_COLS = ["CGG_NM", "BLDG_USG", "area_band", "ym", "RENT_SE", "GRFE_n", "RTFE_n"]


# ======================================================================= 데이터 적재
@dataclass
class Data:
    contracts: pd.DataFrame   # 행 1개 = 계약 1건
    rates: pd.DataFrame       # 행 1개 = 1개월, 열 = ym, deposit, jeonse_loan, mortgage
    source: str               # "real" | "serve" | "sample"


def _pick_source() -> str:
    forced = os.getenv("DATA_SOURCE", "").lower()
    if forced in PATHS and all(p.exists() for p in PATHS[forced]):
        return forced
    for name in ("real", "serve"):
        if all(p.exists() for p in PATHS[name]):
            return name
    return "sample"


def _load_rates(path: Path) -> pd.DataFrame:
    e = pd.read_csv(path, dtype={"TIME": str, "ITEM_CODE1": str}, encoding="utf-8-sig")
    e["DATA_VALUE"] = pd.to_numeric(e["DATA_VALUE"], errors="coerce")
    wide = e.pivot_table(index="TIME", columns="ITEM_CODE1", values="DATA_VALUE", aggfunc="first")
    wide = wide.rename(columns={RATE_DEPOSIT: "deposit", RATE_JEONSE: "jeonse_loan", RATE_MORTGAGE: "mortgage"})
    for c in ["deposit", "jeonse_loan", "mortgage"]:
        if c not in wide.columns:
            wide[c] = float("nan")
    out = wide[["deposit", "jeonse_loan", "mortgage"]].reset_index().rename(columns={"TIME": "ym"})
    return out.sort_values("ym").reset_index(drop=True)


@lru_cache(maxsize=1)
def load_data() -> Data:
    source = _pick_source()
    c_path, r_path = PATHS[source]
    c = pd.read_csv(c_path, usecols=CONTRACT_COLS, dtype={"ym": str}, encoding="utf-8-sig")  # .gz 자동 해제
    c = c.dropna(subset=["CGG_NM", "BLDG_USG", "area_band", "ym", "RENT_SE", "GRFE_n", "RTFE_n"])
    return Data(contracts=c, rates=_load_rates(r_path), source=source)


# ======================================================================= 선택지
def recent_months(contracts: pd.DataFrame, n: int) -> list[str]:
    months = sorted(contracts["ym"].unique())
    return months[-n:]


def options() -> dict:
    d = load_data()
    months = sorted(d.contracts["ym"].unique())
    return {
        "source": d.source,
        "gu": sorted(d.contracts["CGG_NM"].unique()),
        "usage": [u for u in USAGES if u in set(d.contracts["BLDG_USG"])],
        "area_band": [b for b in AREA_BANDS if b in set(d.contracts["area_band"])],
        "months": months,
        "max_months": len(months),
        "n_contracts": int(len(d.contracts)),
    }


# ======================================================================= 검증
class InputError(ValueError):
    """범위 밖 입력. messages 에 사용자 안내 문구 목록을 담는다."""

    def __init__(self, messages: list[str]):
        super().__init__("; ".join(messages))
        self.messages = messages


def _bad_number(x) -> bool:
    return x is None or not isinstance(x, (int, float)) or isinstance(x, bool) or not math.isfinite(x)


def validate_market_query(gu: str, usage: str, area_band: str, months: int) -> None:
    opt = options()
    msgs = []
    if gu != ALL and gu not in opt["gu"]:
        msgs.append(f"자치구 '{gu}'는 서울 25개 구에 없습니다.")
    if usage != ALL and usage not in USAGES:
        msgs.append(f"건물용도는 {', '.join(USAGES)} 중 하나여야 합니다.")
    if area_band != ALL and area_band not in AREA_BANDS:
        msgs.append(f"면적대는 {', '.join(AREA_BANDS)} 중 하나여야 합니다.")
    if _bad_number(months) or months != int(months) or not 1 <= months <= opt["max_months"]:
        msgs.append(f"조회 기간은 1~{opt['max_months']}개월 사이의 정수여야 합니다.")
    if msgs:
        raise InputError(msgs)


def validate_compare(jeonse_deposit, loan_ratio, loan_rate, deposit_rate, wolse_deposit, monthly_rent) -> None:
    msgs = []
    amounts = {"전세 보증금": jeonse_deposit, "월세 보증금": wolse_deposit, "월세": monthly_rent}
    for name, v in amounts.items():
        if _bad_number(v):
            msgs.append(f"[{name}] 숫자로 입력해 주세요.")
        elif v < 0:
            msgs.append(f"[{name}] 음수는 입력할 수 없습니다. (입력값 {v:,.0f}만원)")
        elif v > MAX_AMOUNT:
            msgs.append(f"[{name}] 값이 너무 큽니다. 100억원(1,000,000만원) 이하로 입력해 주세요.")
    if not _bad_number(jeonse_deposit) and jeonse_deposit == 0:
        msgs.append("[전세 보증금] 0보다 커야 합니다.")
    if _bad_number(loan_ratio):
        msgs.append("[대출 비율] 숫자로 입력해 주세요.")
    elif not 0 <= loan_ratio <= 100:
        msgs.append(f"[대출 비율] 0~100% 사이여야 합니다. (입력값 {loan_ratio:g}%)")
    for name, v in {"대출 금리": loan_rate, "예금 금리": deposit_rate}.items():
        if _bad_number(v):
            msgs.append(f"[{name}] 숫자로 입력해 주세요.")
        elif not 0 <= v <= MAX_RATE:
            msgs.append(f"[{name}] 0~{MAX_RATE:g}% 사이여야 합니다. (입력값 {v:g}%)")
    if msgs:
        raise InputError(msgs)


# ======================================================================= 시세
def _filter(c: pd.DataFrame, gu: str, usage: str, area_band: str, months: list[str]) -> pd.DataFrame:
    m = c["ym"].isin(months)
    if gu != ALL:
        m &= c["CGG_NM"] == gu
    if usage != ALL:
        m &= c["BLDG_USG"] == usage
    if area_band != ALL:
        m &= c["area_band"] == area_band
    return c[m]


def _side_stats(df: pd.DataFrame) -> dict:
    n = int(len(df))
    if n == 0:
        return {"n": 0, "median_deposit": None, "median_rent": None, "low_confidence": False, "no_data": True}
    return {
        "n": n,
        "median_deposit": float(df["GRFE_n"].median()),
        "median_rent": float(df["RTFE_n"].median()),
        "low_confidence": n <= LOW_CONFIDENCE_MAX,
        "no_data": False,
    }


def market(gu: str, usage: str, area_band: str, months: int) -> dict:
    """선택 조건의 전세·월세 시세(중앙값)와 거래 건수. 거래 0건이면 조건 완화 제안을 붙인다."""
    validate_market_query(gu, usage, area_band, months)
    d = load_data()
    ms = recent_months(d.contracts, int(months))
    sel = _filter(d.contracts, gu, usage, area_band, ms)
    jeonse = _side_stats(sel[sel["RENT_SE"] == "전세"])
    wolse = _side_stats(sel[sel["RENT_SE"] == "월세"])

    # 금리 공표 전 달의 계약 수 (가장 최근 공표 금리로 대체되는 계약)
    latest_rate_ym = latest_rates()["ym"]
    n_rate_sub = int((sel["ym"] > latest_rate_ym).sum()) if latest_rate_ym else 0

    out = {
        "query": {"gu": gu, "usage": usage, "area_band": area_band, "months": int(months),
                  "period": f"{ms[0]}~{ms[-1]}"},
        "jeonse": jeonse,
        "wolse": wolse,
        "n_rate_substituted": n_rate_sub,
        "suggestions": [],
        "source": d.source,
    }
    if jeonse["no_data"] or wolse["no_data"]:
        out["suggestions"] = _relax_suggestions(d.contracts, gu, usage, area_band, ms)
    return out


def _relax_suggestions(c, gu, usage, area_band, ms) -> list[dict]:
    """조건을 하나씩 넓혔을 때 전세·월세 건수. 둘 다 1건 이상인 것만 제안."""
    cands = []
    if gu != ALL:
        cands.append(("자치구 전체로 확대", ALL, usage, area_band))
    if usage != ALL:
        cands.append(("건물용도 전체로 확대", gu, ALL, area_band))
    if area_band != ALL:
        cands.append(("면적대 전체로 확대", gu, usage, ALL))
    out = []
    for label, g, u, b in cands:
        s = _filter(c, g, u, b, ms)
        nj, nw = int((s["RENT_SE"] == "전세").sum()), int((s["RENT_SE"] == "월세").sum())
        if nj > 0 and nw > 0:
            out.append({"label": label, "gu": g, "usage": u, "area_band": b, "n_jeonse": nj, "n_wolse": nw})
    return out


# ======================================================================= 금리
def latest_rates() -> dict:
    """가장 최근에 예금금리와 대출금리가 모두 공표된 달의 금리 (화면 기본값).
    전세자금대출 금리가 없으면 주택담보대출 금리로 대체하고 loan_assumed=True."""
    r = load_data().rates
    ok = r[r["deposit"].notna() & (r["jeonse_loan"].notna() | r["mortgage"].notna())]
    if ok.empty:
        return {"ym": None, "deposit_rate": None, "loan_rate": None, "loan_series": None, "loan_assumed": False}
    row = ok.iloc[-1]
    assumed = pd.isna(row["jeonse_loan"])
    return {
        "ym": row["ym"],
        "deposit_rate": float(row["deposit"]),
        "loan_rate": float(row["mortgage"] if assumed else row["jeonse_loan"]),
        "loan_series": "주택담보대출(전세자금대출 대체 가정)" if assumed else "전세자금대출",
        "loan_assumed": bool(assumed),
    }


def rate_history() -> list[dict]:
    r = load_data().rates
    return [
        {"ym": row.ym,
         "deposit": None if pd.isna(row.deposit) else float(row.deposit),
         "jeonse_loan": None if pd.isna(row.jeonse_loan) else float(row.jeonse_loan),
         "mortgage": None if pd.isna(row.mortgage) else float(row.mortgage)}
        for row in r.itertuples()
    ]


# ======================================================================= 비용 비교
def compare(jeonse_deposit, loan_ratio, loan_rate, deposit_rate, wolse_deposit, monthly_rent) -> dict:
    """요건정의서 3장 계산식. 범위 밖 입력이면 InputError (계산하지 않음)."""
    validate_compare(jeonse_deposit, loan_ratio, loan_rate, deposit_rate, wolse_deposit, monthly_rent)
    lr, ir, dr = loan_ratio / 100, loan_rate / 100, deposit_rate / 100
    loan = jeonse_deposit * lr
    own = jeonse_deposit * (1 - lr)
    j_interest = loan * ir
    j_opportunity = own * dr
    j_annual = j_interest + j_opportunity
    w_rent = monthly_rent * 12
    w_opportunity = wolse_deposit * dr
    w_annual = w_rent + w_opportunity
    diff = w_annual - j_annual          # > 0 이면 전세가 저렴

    r2 = lambda x: round(x, 2)
    if abs(diff) < 0.005:
        winner, conclusion = "same", "두 방식의 1년 총비용이 같습니다."
    elif diff > 0:
        winner = "jeonse"
        conclusion = f"전세가 연 {fmt_manwon(diff)}(월 {fmt_manwon(diff / 12)}) 더 저렴합니다."
    else:
        winner = "wolse"
        conclusion = f"월세가 연 {fmt_manwon(-diff)}(월 {fmt_manwon(-diff / 12)}) 더 저렴합니다."
    return {
        "jeonse": {"loan_amount": r2(loan), "own_fund": r2(own), "loan_interest": r2(j_interest),
                   "opportunity_cost": r2(j_opportunity), "annual": r2(j_annual), "monthly": r2(j_annual / 12)},
        "wolse": {"rent_annual": r2(w_rent), "opportunity_cost": r2(w_opportunity),
                  "annual": r2(w_annual), "monthly": r2(w_annual / 12)},
        "diff_annual": r2(abs(diff)),
        "diff_monthly": r2(abs(diff) / 12),
        "winner": winner,
        "conclusion": conclusion,
    }


def fmt_manwon(x: float) -> str:
    """만원 단위 숫자를 읽기 쉬운 문자열로. 30000 → '3억원', 2100.5 → '2,100.5만원'"""
    if x is None:
        return "-"
    neg, x = x < 0, abs(x)
    eok, man = divmod(round(x, 2), 10000)
    man_s = f"{man:,.2f}".rstrip("0").rstrip(".")
    if eok >= 1:
        s = f"{int(eok)}억" + (f" {man_s}만원" if man >= 0.005 else "원")
    else:
        s = f"{man_s}만원"
    return ("-" if neg else "") + s
