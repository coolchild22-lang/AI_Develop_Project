"""
정리 · 결합 · 건수 검증표 생성

입력 (data/raw/)
  seoul_rent_*.csv        서울 전월세 계약 원본   (collect.py)
  ecos_rate.csv           ECOS 월별 금리          (collect.py)
  kosis_conversion.csv    (선택) KOSIS 전월세전환율 — 없으면 해당 단계 건너뜀
  collect_log.json        API 총 건수 기록        (collect.py)

출력
  data/processed/contracts_clean.csv   정리 후 계약 (행 1개 = 계약 1건)
  data/processed/merged.csv            금리·전환율까지 붙은 최종 계약
  data/processed/market.csv            자치구 × 건물용도 × 면적대 × 연월 × 전월세구분 시세 집계
  reports/count_check.md               건수 검증표

모든 등식(원본 − 제거 = 정리 후, 전체 = 매칭 성공 + 매칭 실패)은
assert 로 검사하므로, 숫자가 안 맞으면 표가 만들어지지 않고 멈춘다.

사용 예)
  python src/clean.py
  python src/clean.py --start 20251101 --end 20261031 --new-only
"""
import argparse
import json
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
RAW = ROOT / "data" / "raw"
OUT = ROOT / "data" / "processed"
REPORT = ROOT / "reports" / "count_check.md"

# 예전 필드명(2024년 개편 전) -> 현재 필드명
RENAME = {
    "ACC_YEAR": "RCPT_YR", "SGG_CD": "CGG_CD", "SGG_NM": "CGG_NM",
    "BJDONG_CD": "STDG_CD", "BJDONG_NM": "STDG_NM", "CNTRCT_DE": "CTRT_DAY",
    "RENT_GBN": "RENT_SE", "RENT_GTN": "GRFE", "RENT_FEE": "RTFE",
    "HOUSE_GBN_NM": "BLDG_USG", "FLR_NO": "FLR",
}
REQUIRED = ["CTRT_DAY", "CGG_NM", "RENT_SE", "GRFE", "RTFE", "RENT_AREA", "BLDG_USG"]
USAGES = ["아파트", "연립다세대", "단독다가구", "오피스텔"]
# 면적대 (임대면적 ㎡, 왼쪽 포함·오른쪽 미포함). 11/20 피드백 예시(33㎡ 미만, 33~60㎡)를 따름
AREA_BINS = [0, 33, 60, 85, float("inf")]
AREA_LABELS = ["33㎡ 미만", "33~60㎡", "60~85㎡", "85㎡ 이상"]
# ECOS 금리는 1~2개월 늦게 공표됨 -> 같은 달 금리가 없으면 '가장 최근 공표 금리'를 쓰되 최대 N개월 전까지만
MAX_RATE_LAG = 3

# 서울 25개 자치구 (행정표준코드 앞 5자리)
SEOUL_GU = {
    "11110": "종로구", "11140": "중구", "11170": "용산구", "11200": "성동구", "11215": "광진구",
    "11230": "동대문구", "11260": "중랑구", "11290": "성북구", "11305": "강북구", "11320": "도봉구",
    "11350": "노원구", "11380": "은평구", "11410": "서대문구", "11440": "마포구", "11470": "양천구",
    "11500": "강서구", "11530": "구로구", "11545": "금천구", "11560": "영등포구", "11590": "동작구",
    "11620": "관악구", "11650": "서초구", "11680": "강남구", "11710": "송파구", "11740": "강동구",
}


# ======================================================================= 유틸
class Ledger:
    """정리 단계 기록: 단계마다 제거 건수와 '0건이면 어떻게 확인했는지'를 남긴다."""

    def __init__(self, n0: int):
        self.n0, self.steps, self.n = n0, [], n0

    def drop(self, df: pd.DataFrame, mask: pd.Series, name: str, rule: str, detail: str = "",
             zero: str = "") -> pd.DataFrame:
        k = int(mask.sum())
        ex = ""
        if k:
            cols = [c for c in ["CTRT_DAY", "CGG_NM", "BLDG_NM", "RENT_SE", "GRFE", "RTFE", "RENT_AREA"] if c in df]
            sub = df.loc[mask, cols].head(2).astype(object).fillna("(빈값)")
            ex = "; ".join(" / ".join(map(str, r)) for r in sub.itertuples(index=False))
        self.steps.append(dict(name=name, k=k, rule=rule, detail=detail, ex=ex, zero=zero))
        self.n -= k
        out = df.loc[~mask].copy()
        assert len(out) == self.n, f"{name}: 제거 후 행 수 불일치"
        return out


def md_table(header: list, rows: list) -> str:
    s = "| " + " | ".join(header) + " |\n|" + "|".join(["---"] * len(header)) + "|\n"
    for r in rows:
        s += "| " + " | ".join(str(x) for x in r) + " |\n"
    return s


def f(n) -> str:
    return f"{int(n):,}"


def norm_ym(s: str) -> str:
    """'2024.01', '2024. 1', '2024-01', '202401', '2024년 01월' -> '202401'"""
    d = "".join(ch if ch.isdigit() else " " for ch in str(s)).split()
    if len(d) == 1 and len(d[0]) == 6:
        return d[0]
    if len(d) >= 2 and len(d[0]) == 4:
        return d[0] + d[1].zfill(2)
    return ""


def norm_region(s: str) -> str:
    s = str(s).strip().replace(" ", "")
    return {"서울특별시": "서울", "서울시": "서울"}.get(s, s)


# ======================================================================= 로드
def load_rent() -> pd.DataFrame:
    # 계약일 수집 결과(seoul_rent_days.csv)가 있으면 그것만 쓴다.
    # 예전 --all/--years 결과 파일이 함께 남아 있으면 같은 계약을 두 번 세게 되기 때문.
    days_file = RAW / "seoul_rent_days.csv"
    files = [days_file] if days_file.exists() else sorted(RAW.glob("seoul_rent_*.csv"))
    ignored = [p.name for p in RAW.glob("seoul_rent_*.csv") if p not in files]
    if ignored:
        print(f"[정리] 계약일 수집 파일만 사용, 무시한 파일: {', '.join(ignored)}")
    if not files:
        raise SystemExit("data/raw/seoul_rent_*.csv 가 없습니다. 먼저 collect.py 를 실행하세요.")
    df = pd.concat([pd.read_csv(p, dtype=str, keep_default_na=False) for p in files], ignore_index=True)
    df = df.rename(columns=RENAME)
    df = df.apply(lambda c: c.str.strip())
    df = df.replace("", pd.NA)
    return df, [p.name for p in files]


def load_ecos() -> pd.DataFrame:
    e = pd.read_csv(RAW / "ecos_rate.csv", dtype=str)
    e["ym"] = e["TIME"].map(norm_ym)
    e["val"] = pd.to_numeric(e["DATA_VALUE"], errors="coerce")
    e["series"] = e["STAT_CODE"].astype(str) + "_" + e["ITEM_CODE1"].astype(str)
    names = e.groupby("series")["ITEM_NAME1"].first().to_dict()
    wide = e.pivot_table(index="ym", columns="series", values="val", aggfunc="first")
    wide.columns = [f"rate_{c}" for c in wide.columns]
    return wide.reset_index(), names, len(e)


def load_kosis() -> pd.DataFrame:
    """긴 형식(지역, 연월, 전환율) 또는 KOSIS 기본 넓은 형식(지역 + 시점 열들) 모두 받는다."""
    k = pd.read_csv(RAW / "kosis_conversion.csv", dtype=str, encoding="utf-8-sig")
    n_raw = len(k)
    if {"지역", "연월", "전환율"} <= set(k.columns):
        long = k[["지역", "연월", "전환율"]].copy()
    else:
        region_col = k.columns[0]
        time_cols = [c for c in k.columns if norm_ym(c)]
        long = k.melt(id_vars=[region_col], value_vars=time_cols, var_name="연월", value_name="전환율")
        long = long.rename(columns={region_col: "지역"})
    long["지역"] = long["지역"].map(norm_region)
    long["연월"] = long["연월"].map(norm_ym)
    long["전환율"] = pd.to_numeric(long["전환율"], errors="coerce")
    return long, n_raw


# ======================================================================= 메인
def main(a):
    OUT.mkdir(parents=True, exist_ok=True)
    REPORT.parent.mkdir(parents=True, exist_ok=True)
    md = []

    raw, files = load_rent()
    log = json.loads((RAW / "collect_log.json").read_text(encoding="utf-8")) if (RAW / "collect_log.json").exists() else {}

    # ---------------------------------------------------------------- 0. 수집
    md.append("# 건수 검증표 — 서울 전세 vs 월세\n")
    md.append(f"- 정리 기준 계약기간: {a.start} ~ {a.end} · 건물용도: {a.usage or '전체'} · "
              f"계약: {'신규만' if a.new_only else '신규+갱신'}\n")
    md.append("## 행 하나의 정의\n")
    md.append(md_table(["데이터", "행 1개 =", "키"], [
        ["서울 전월세 원본·정리 후", "전월세 **계약 1건**", "자치구·법정동·지번·층·계약일·보증금·임대료"],
        ["ECOS 금리", "**1개월** (항목별)", "기준연월 YYYYMM"],
        ["(선택) KOSIS 전월세전환율", "**서울 × 1개월**", "기준연월"],
        ["최종 결합 데이터 (요건정의서 기준)", "대출·예금 금리가 붙은 **계약 1건**", "결합 키: 계약연월"],
        ["화면용 시세 집계", "**자치구 × 건물용도 × 면적대 × 연월 × 구분**", "건수·보증금 중앙값·월세 중앙값"],
    ]))

    md.append("\n## 0단계. 수집 — API가 알려준 건수만큼 다 받았는가\n")
    rows0, tot_api, tot_recv = [], 0, 0
    for y, v in sorted(log.get("seoul", {}).items()):
        diff = v["api_total_count"] - v["received_rows"]
        rows0.append([f"서울 전월세 {y} ({v['usage_filter']})", f(v["api_total_count"]), f(v["received_rows"]),
                      f(diff), "✅" if diff == 0 else "⚠️"])
        tot_api += v["api_total_count"]
        tot_recv += v["received_rows"]
    for code, v in log.get("ecos", {}).get("items", {}).items():
        diff = v["api_total_count"] - v["received_rows"]
        rows0.append([f"ECOS {code}", f(v["api_total_count"]), f(v["received_rows"]), f(diff), "✅" if diff == 0 else "⚠️"])
    if rows0:
        md.append(md_table(["수집 대상", "API list_total_count", "실제 받은 행", "차이", ""], rows0))
        md.append("\n- 확인 방법: 첫 호출 응답의 `list_total_count` 와 저장한 CSV 행 수를 비교 (collect_log.json)\n")
    for k, v in log.get("seoul", {}).items():
        if "days" in v:
            md.append(f"- {k}: {v['days']}일을 하루씩 조회 → 일별 API 건수 합계 {f(v['api_total_count'])} = 받은 행 "
                      f"{f(v['received_rows'])} · 건수 불일치한 날 {len(v['mismatch_days'])}일 · 거래 0건인 날 "
                      f"{len(v['zero_days'])}일 {', '.join(v['zero_days'][:10])}\n")
    if log.get("seoul"):
        assert tot_recv == len(raw), "collect_log 의 받은 행 합계와 CSV 행 수가 다릅니다."
    md.append(f"- 원본 파일: {', '.join(files)} → 합계 **{f(len(raw))}행**\n")

    # ---------------------------------------------------------------- 1. 정리
    L = Ledger(len(raw))
    df = raw.copy()

    df = L.drop(df, df.duplicated(keep="first"), "완전 중복 행",
                "모든 열 값이 같은 행 (첫 행만 남김)",
                "계약 고유번호가 없어 '모든 열 동일'을 중복으로 봄",
                zero="df.duplicated().sum() == 0")

    na = df[REQUIRED].isna()
    detail = ", ".join(f"{c} {int(na[c].sum())}" for c in REQUIRED if na[c].sum())
    df = L.drop(df, na.any(axis=1), "필수값 결측", f"{', '.join(REQUIRED)} 중 하나라도 빈 값",
                detail, zero="열별 df[col].isna().sum() 이 모두 0")

    # '2024013' 같은 7자리도 날짜로 통과되는 것을 막기 위해 8자리 숫자인지 먼저 확인
    ok8 = df["CTRT_DAY"].str.fullmatch(r"\d{8}").fillna(False).astype(bool)
    df["ctrt_dt"] = pd.to_datetime(df["CTRT_DAY"].where(ok8), format="%Y%m%d", errors="coerce")
    for c in ["GRFE", "RTFE", "RENT_AREA"]:
        df[c + "_n"] = pd.to_numeric(df[c].str.replace(",", ""), errors="coerce")
    bad_fmt = df["ctrt_dt"].isna() | df[["GRFE_n", "RTFE_n", "RENT_AREA_n"]].isna().any(axis=1)
    df = L.drop(df, bad_fmt, "형식 오류", "계약일이 YYYYMMDD 날짜가 아니거나 보증금·임대료·면적이 숫자가 아님",
                zero="계약일 8자리 정규식 + 날짜 변환, to_numeric 변환 실패 수가 0")

    df = L.drop(df, ~df["RENT_SE"].isin(["전세", "월세"]), "전월세구분 값 오류", "RENT_SE 가 '전세'/'월세'가 아님",
                "발견된 값: " + ", ".join(sorted(df.loc[~df["RENT_SE"].isin(['전세', '월세']), "RENT_SE"].astype(str).unique())[:5]),
                zero="RENT_SE 고유값이 {전세, 월세} 두 개뿐")

    bad_val = ((df["RENT_AREA_n"] <= 0)
               | ((df["RENT_SE"] == "전세") & ((df["RTFE_n"] > 0) | (df["GRFE_n"] <= 0)))
               | ((df["RENT_SE"] == "월세") & (df["RTFE_n"] <= 0))
               | (df["GRFE_n"] < 0))
    df = L.drop(df, bad_val, "값 논리 오류",
                "면적 ≤ 0 / 전세인데 월세액 > 0 또는 보증금 ≤ 0 / 월세인데 월세액 ≤ 0 / 보증금 < 0",
                zero="네 조건 각각의 해당 건수가 0")

    bad_usg = ~df["BLDG_USG"].isin(USAGES)
    df = L.drop(df, bad_usg, "건물용도 값 오류", f"BLDG_USG 가 {'/'.join(USAGES)} 가 아님",
                "발견된 값: " + ", ".join(sorted(df.loc[bad_usg, "BLDG_USG"].astype(str).unique())[:5]),
                zero="BLDG_USG 고유값이 4종뿐")

    start, end = pd.Timestamp(a.start), pd.Timestamp(a.end)
    out_rng = (df["ctrt_dt"] < start) | (df["ctrt_dt"] > end)
    df = L.drop(df, out_rng, "분석기간 밖 계약", f"계약일이 {a.start}~{a.end} 밖",
                "API가 최근 약 3년 치를 주므로 분석 기간(최근 12개월) 밖 계약이 섞여 있음",
                zero="계약일 최솟값·최댓값이 기간 안")

    if a.usage:
        df = L.drop(df, df["BLDG_USG"] != a.usage, "분석 대상 외 건물용도", f"BLDG_USG ≠ {a.usage}",
                    zero="BLDG_USG 고유값 확인")

    if a.new_only and "NEW_UPDT_YN" in df:
        df = L.drop(df, df["NEW_UPDT_YN"] != "신규", "갱신 계약(분석 대상 외)", "NEW_UPDT_YN ≠ 신규",
                    "갱신 계약은 인상률 5% 상한 등으로 현재 시세를 반영하지 못해 신규 계약만 사용",
                    zero="NEW_UPDT_YN 고유값 확인")

    clean = df
    assert L.n0 - sum(s["k"] for s in L.steps) == len(clean)

    md.append("\n## 1단계. 정리 — 원본 − 제거 = 정리 후 (행 1개 = 계약 1건)\n")
    r1 = [["원본 행", f(L.n0), "", ""]]
    for s in L.steps:
        how = s["detail"]
        if s["k"] == 0:
            how = (how + " · " if how else "") + f"**0건 확인**: {s['zero']}"
        elif s["ex"]:
            how = (how + " · " if how else "") + f"예: {s['ex']}"
        r1.append([f"− {s['name']}", f(s["k"]), s["rule"], how])
    r1.append(["**= 정리 후 행**", f"**{f(len(clean))}**", "", ""])
    md.append(md_table(["단계", "건수", "제거 기준", "비고 / 0건 확인 방법"], r1))
    md.append(f"\n- 검산: {f(L.n0)} − {f(L.n0 - len(clean))} = {f(len(clean))} ✅\n")
    by_type = clean["RENT_SE"].value_counts()
    md.append(f"- 정리 후 구성: 전세 {f(by_type.get('전세', 0))} + 월세 {f(by_type.get('월세', 0))} = {f(len(clean))}\n")
    assert by_type.sum() == len(clean)
    clean["area_band"] = pd.cut(clean["RENT_AREA_n"], AREA_BINS, labels=AREA_LABELS, right=False).astype(str)
    by_usg = clean["BLDG_USG"].value_counts().reindex(USAGES, fill_value=0)
    by_area = clean["area_band"].value_counts().reindex(AREA_LABELS, fill_value=0)
    assert by_usg.sum() == len(clean) and by_area.sum() == len(clean)
    md.append("- 건물용도별: " + " + ".join(f"{k} {f(v)}" for k, v in by_usg.items()) + f" = {f(len(clean))}\n")
    md.append("- 면적대별: " + " + ".join(f"{k} {f(v)}" for k, v in by_area.items()) + f" = {f(len(clean))}\n")

    # ---------------------------------------------------------------- 2. 자치구 매칭
    md.append("\n## 2단계. 자치구 매칭 — 데이터의 자치구 = 표준 25개 구와 매칭 성공 + 실패\n")
    gu_in_data = sorted(clean["CGG_NM"].unique())
    gu_ok = [g for g in gu_in_data if g in SEOUL_GU.values()]
    gu_ng = [g for g in gu_in_data if g not in SEOUL_GU.values()]
    gu_missing = [g for g in SEOUL_GU.values() if g not in gu_in_data]
    gu_ng_n = int(clean["CGG_NM"].isin(gu_ng).sum())
    code_bad = 0
    if "CGG_CD" in clean:
        exp = clean["CGG_CD"].astype(str).str[:5].map(SEOUL_GU)
        code_bad = int((exp.notna() & (exp != clean["CGG_NM"])).sum())
    md.append(md_table(["항목", "건수", "비고"], [
        ["데이터에 나온 자치구 수", len(gu_in_data), ""],
        ["= 매칭 성공 + 매칭 실패", f"{len(gu_ok)} + {len(gu_ng)}",
         (", ".join(f"'{g}'" for g in gu_ng) + " — 표준 구 이름과 표기가 다름(공백·오타 등)") if gu_ng
         else "실패 0 — 데이터의 구 이름 집합 ⊂ 표준 25개 구 이름 집합 확인"],
        ["매칭 실패 구에 속한 계약 건수", f(gu_ng_n), "4단계에서 제외"],
        ["표준 25개 구 중 데이터에 없는 구", len(gu_missing), ", ".join(gu_missing) or "0 — 25개 구 모두 등장"],
        ["자치구코드 ↔ 자치구명 불일치 계약", f(code_bad), "코드 앞 5자리로 찾은 구 이름과 CGG_NM 비교"],
    ]))
    assert len(gu_in_data) == len(gu_ok) + len(gu_ng)

    # ---------------------------------------------------------------- 3. ECOS 결합
    clean["ym"] = clean["ctrt_dt"].dt.strftime("%Y%m")
    ecos, ecos_names, ecos_n = load_ecos()
    rate_cols = [c for c in ecos.columns if c.startswith("rate_")]
    full = sorted(ecos.loc[ecos[rate_cols].notna().all(axis=1), "ym"])   # 모든 금리가 있는 달
    latest = full[-1] if full else "없음"

    def month_diff(a_ym: str, b_ym: str) -> int:
        return (int(a_ym[:4]) - int(b_ym[:4])) * 12 + int(a_ym[4:]) - int(b_ym[4:])

    months = sorted(clean["ym"].unique())
    rate_ym, how = {}, {}
    for m in months:
        if m in full:
            rate_ym[m], how[m] = m, "정확"
            continue
        prev = [x for x in full if x <= m]
        if a.rate_mode == "asof" and prev and month_diff(m, prev[-1]) <= MAX_RATE_LAG:
            rate_ym[m], how[m] = prev[-1], "대체"
        else:
            how[m] = "실패"
    m_exact = [m for m in months if how[m] == "정확"]
    m_sub = [m for m in months if how[m] == "대체"]
    m_ng = [m for m in months if how[m] == "실패"]
    cnt = clean["ym"].value_counts()
    c_exact, c_sub, c_ng = (int(cnt[x].sum()) if x else 0 for x in (m_exact, m_sub, m_ng))

    md.append("\n## 3단계. ECOS 금리 결합 (키: 계약연월) — 대출금리·예금금리가 모두 있어야 성공\n")
    md.append(f"- ECOS 원본: {f(ecos_n)}행 = 항목 {len(rate_cols)}개 × 월 · 항목: "
              + ", ".join(f"{k}({v})" for k, v in ecos_names.items()) + "\n")
    md.append(f"- 모든 금리가 공표된 가장 최근 월: **{latest}** (ECOS 가중평균금리는 다음 달 말 공표)\n")
    md.append(f"- 결합 방식: `{a.rate_mode}` — "
              + ("같은 달 금리가 없으면 그 이전 가장 최근 공표 금리 사용(최대 "
                 f"{MAX_RATE_LAG}개월 전까지), 11/20 피드백 반영" if a.rate_mode == "asof"
                 else "계약 연월과 같은 달 금리만 사용") + "\n\n")
    sub_txt = ", ".join(f"{m}→{rate_ym[m]}" for m in m_sub)
    md.append(md_table(["기준", "전체", "= 매칭 성공 (같은 달 + 최근 공표값)", "+ 매칭 실패", "실패 목록 / 사유"], [
        ["계약연월 수", len(months), f"{len(m_exact)} + {len(m_sub)}", len(m_ng),
         (", ".join(m_ng) + " — 공표 금리 없음(수집 기간 밖 또는 지연 한도 초과)") if m_ng
         else "0 — 모든 계약연월에 금리 배정됨(코드에서 월별 배정 결과 집계)"],
        ["계약 건수", f(len(clean)), f"{f(c_exact)} + {f(c_sub)}", f(c_ng), "실패한 연월에 속한 계약"],
    ]))
    if m_sub:
        md.append(f"\n- 최근 공표값 대체 내역: {sub_txt}\n")
    if a.rate_mode == "asof":
        md.append(f"- 참고: 같은 달 금리로만 결합했다면 매칭 실패 {len(m_sub) + len(m_ng)}개월 · "
                  f"{f(c_sub + c_ng)}건 (전체 계약의 {100 * (c_sub + c_ng) / max(len(clean), 1):.1f}%)\n")
    assert len(months) == len(m_exact) + len(m_sub) + len(m_ng)
    assert len(clean) == c_exact + c_sub + c_ng

    clean["rate_ym"] = clean["ym"].map(rate_ym)
    clean["rate_match"] = clean["ym"].map(how)
    merged = clean.merge(ecos.rename(columns={"ym": "rate_ym"}), on="rate_ym", how="left", validate="many_to_one")
    assert len(merged) == len(clean), "금리 결합 후 행 수가 늘었습니다 (ECOS 연월 중복)."
    md.append(f"\n- 결합 후 행 수 {f(len(merged))} = 결합 전 {f(len(clean))} (left join, 1개월 1행이라 행이 늘지 않음 ✅)\n")

    # ---------------------------------------------------------------- 4. 최종
    gu_fail = ~merged["CGG_NM"].isin(gu_ok)
    rate_fail = merged[rate_cols].isna().any(axis=1) & ~gu_fail
    final = merged[~gu_fail & ~rate_fail].copy()
    md.append("\n## 4단계. 최종 — 정리 후 계약 − 매칭 실패 = 분석 사용 계약\n")
    md.append("앞 단계에서 실패한 계약은 뒤 단계에서 다시 세지 않도록 순서대로 뺍니다. "
              "금리 매칭 실패 계약은 버리지 않고 `data/processed/rate_unmatched.csv` 로 분리해 기록합니다.\n\n")
    md.append(md_table(["단계", "건수", "비고"], [
        ["정리 후 계약", f(len(merged)), "1단계 결과"],
        ["− 자치구 매칭 실패", f(int(gu_fail.sum())), ", ".join(gu_ng) or "0"],
        ["− 금리 매칭 실패", f(int(rate_fail.sum())), ", ".join(m_ng) or "0"],
        ["**= 최종 분석 사용 계약**", f"**{f(len(final))}**", ""],
    ]))
    assert len(merged) - int(gu_fail.sum()) - int(rate_fail.sum()) == len(final)
    md.append(f"\n- 검산: {f(len(merged))} − {f(int(gu_fail.sum()))} − {f(int(rate_fail.sum()))} = {f(len(final))} ✅\n")
    fb = final["RENT_SE"].value_counts()
    md.append(f"- 최종 구성: 전세 {f(fb.get('전세', 0))} + 월세 {f(fb.get('월세', 0))} = {f(len(final))}\n")

    g = (final.groupby(["CGG_NM", "BLDG_USG", "area_band", "ym", "RENT_SE"])
         .agg(n_contracts=("GRFE_n", "size"), median_deposit=("GRFE_n", "median"), median_rent=("RTFE_n", "median"))
         .reset_index())
    low = int((g["n_contracts"] <= 3).sum())
    md.append(f"\n- 화면용 시세 집계(자치구×건물용도×면적대×연월×구분) {f(len(g))}행, 집계 건수 합 "
              f"{f(g['n_contracts'].sum())} = 최종 계약 {f(len(final))} ✅ · 이 중 거래 3건 이하(신뢰도 낮음) {f(low)}행\n")
    assert g["n_contracts"].sum() == len(final)

    # ---------------------------------------------------------------- 5. (선택) KOSIS
    kpath = RAW / "kosis_conversion.csv"
    if kpath.exists():
        kosis, kosis_n = load_kosis()
        kosis_ok = kosis.dropna(subset=["전환율"])
        kosis_ok = kosis_ok[kosis_ok["지역"] == "서울"].drop_duplicates(["연월"])
        fm = sorted(final["ym"].unique())
        k_ok = [m for m in fm if m in set(kosis_ok["연월"])]
        k_ng = [m for m in fm if m not in set(kosis_ok["연월"])]
        md.append("\n## 5단계. (선택) KOSIS 전월세전환율 — 비교용, 계약을 제외하지 않음\n")
        md.append(f"- KOSIS 원본 {f(kosis_n)}행 중 '서울' 값이 있는 월 {len(kosis_ok)}개\n\n")
        md.append(md_table(["기준", "전체", "= 매칭 성공", "+ 매칭 실패", "실패 목록 / 사유"], [
            ["최종 계약의 연월 수", len(fm), len(k_ok), len(k_ng),
             (", ".join(k_ng) + " — 전환율 미발표") if k_ng else "0 — 모든 연월에 서울 전환율 존재"],
        ]))
        assert len(fm) == len(k_ok) + len(k_ng)
        final = final.merge(kosis_ok[["연월", "전환율"]].rename(columns={"연월": "ym", "전환율": "conv_rate"}),
                            on="ym", how="left", validate="many_to_one")
    else:
        md.append("\n## 5단계. (선택) KOSIS 전월세전환율 — 파일 없음, 건너뜀\n")

    # ---------------------------------------------------------------- 저장
    keep = [c for c in clean.columns if not c.endswith("_n")]
    clean[keep].to_csv(OUT / "contracts_clean.csv", index=False, encoding="utf-8-sig")
    final.to_csv(OUT / "merged.csv", index=False, encoding="utf-8-sig")
    merged[rate_fail].to_csv(OUT / "rate_unmatched.csv", index=False, encoding="utf-8-sig")
    g.to_csv(OUT / "market.csv", index=False, encoding="utf-8-sig")
    md.append("\n---\n이 표는 `python src/clean.py` 실행 시 자동 생성되며, 모든 등식은 코드의 assert 로 검사됩니다.\n")
    REPORT.write_text("".join(md), encoding="utf-8")
    print("".join(md))
    print(f"\n저장: {REPORT.relative_to(ROOT)}")


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--start", default="20251101", help="분석 계약일 시작 YYYYMMDD")
    p.add_argument("--end", default="20261031", help="분석 계약일 끝 YYYYMMDD")
    p.add_argument("--usage", default=None, help="건물용도 한정 (예: 아파트)")
    p.add_argument("--new-only", action="store_true", help="신규 계약만 분석 (갱신 계약 제외)")
    p.add_argument("--rate-mode", choices=["asof", "exact"], default="asof",
                   help="asof: 같은 달 금리 없으면 최근 공표 금리 / exact: 같은 달만")
    main(p.parse_args())
