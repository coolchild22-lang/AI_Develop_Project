"""
샘플 데이터 만들기 — 인증키가 없는 사람도 서비스를 실행할 수 있게 data/sample/ 을 만든다.

입력:  data/processed/merged.csv, data/raw/ecos_rate.csv   (clean.py 실행 결과)
출력:  data/sample/contracts_sample.csv   (자치구×건물용도×면적대×구분 그룹마다 최대 N건 무작위 추출)
       data/sample/ecos_rate_sample.csv   (ECOS 월별 금리 그대로 복사 — 수십 행이라 전체 사용)
       data/serve/contracts.csv.gz        (배포용: 전체 계약, 화면에 필요한 7개 열만, gzip)
       data/serve/ecos_rate.csv           (배포용 금리)

샘플은 그룹별로 잘라 낸 것이라 시세 중앙값이 실제 데이터와 다를 수 있다 (화면에 '샘플 데이터' 표시).

사용 예)  python src/make_sample.py            # 그룹당 40건
          python src/make_sample.py --per-group 20
"""
import argparse
import shutil
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
SRC_CONTRACTS = ROOT / "data" / "processed" / "merged.csv"
SRC_RATES = ROOT / "data" / "raw" / "ecos_rate.csv"
OUT = ROOT / "data" / "sample"
SERVE = ROOT / "data" / "serve"
COLS = ["CGG_NM", "BLDG_USG", "area_band", "ym", "RENT_SE", "GRFE_n", "RTFE_n"]
GROUP = ["CGG_NM", "BLDG_USG", "area_band", "RENT_SE"]


def main(per_group: int, seed: int) -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    df = pd.read_csv(SRC_CONTRACTS, usecols=COLS, dtype={"ym": str}, encoding="utf-8-sig")
    # 전체를 섞은 뒤 그룹마다 앞에서 N건 → 그룹별 무작위 최대 N건
    sample = (df.sample(frac=1, random_state=seed).groupby(GROUP).head(per_group)
                .sort_values(GROUP + ["ym"]).reset_index(drop=True))
    sample.to_csv(OUT / "contracts_sample.csv", index=False, encoding="utf-8-sig")
    shutil.copyfile(SRC_RATES, OUT / "ecos_rate_sample.csv")

    # 배포용 전체 데이터: 화면에 필요한 7개 열만, gzip 압축 (merged.csv 120MB는 GitHub 100MB 제한 초과)
    SERVE.mkdir(parents=True, exist_ok=True)
    df.to_csv(SERVE / "contracts.csv.gz", index=False, encoding="utf-8", compression="gzip")
    shutil.copyfile(SRC_RATES, SERVE / "ecos_rate.csv")
    back = pd.read_csv(SERVE / "contracts.csv.gz", dtype={"ym": str})
    assert len(back) == len(df), "배포용 파일 행 수가 원본과 다릅니다."
    print(f"배포용: {SERVE / 'contracts.csv.gz'} ({len(back):,}건 = 정리·결합 후 {len(df):,}건, "
          f"{(SERVE / 'contracts.csv.gz').stat().st_size / 1e6:.1f}MB)")

    n_groups = df.groupby(GROUP).ngroups
    print(f"원본 계약 {len(df):,}건 → 샘플 {len(sample):,}건 (그룹 {n_groups:,}개 × 최대 {per_group}건)")
    print(f"샘플 그룹 수 {sample.groupby(GROUP).ngroups:,} = 원본 그룹 수 {n_groups:,}")
    assert sample.groupby(GROUP).ngroups == n_groups
    print(f"저장: {OUT / 'contracts_sample.csv'}, {OUT / 'ecos_rate_sample.csv'}")


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--per-group", type=int, default=40)
    p.add_argument("--seed", type=int, default=42)
    a = p.parse_args()
    main(a.per_group, a.seed)
