"""
데이터 파이프라인 한 번에 실행: 수집 → 정리·결합(건수 검증표) → 샘플 갱신 → 테스트

  python run_pipeline.py                    # 직전 달까지 꽉 찬 12개월 계약 기준으로 전체 실행
  python run_pipeline.py --start 20251201 --end 20261130   # 기간 직접 지정
  python run_pipeline.py --skip-collect     # 수집은 건너뛰고 data/raw 로 정리부터 (키 불필요)
  python run_pipeline.py --dry-run          # 실행할 명령만 출력

- 인증키는 .env 에서 collect.py 가 직접 읽는다. 이 스크립트는 키가 '있는지'만 확인하고 값은 출력하지 않는다.
- 단계가 하나라도 실패하면 그 자리에서 멈춘다 (뒤 단계가 낡은 데이터로 돌지 않도록).
- 서울 전월세는 날짜별로 이어받기 하므로, 끊겨도 다시 실행하면 받은 날은 건너뛴다.
  단, 끝에서 --refresh-recent 일(기본 35일)은 늦게 들어온 신고를 반영하려고 매번 새로 받는다.
"""
import argparse
import datetime as dt
import os
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
PY = sys.executable


def default_period(today: dt.date | None = None) -> tuple[str, str]:
    """직전에 끝난 달까지 꽉 찬 12개월 (예: 오늘 2026-12-02 → 20251201 ~ 20261130).
    이번 달을 넣으면 며칠치만 있는 달(신고 0건일 수도 있음)이 끼어 '최근 N개월'이 어긋나므로 뺀다."""
    today = today or dt.date.today()
    end = today.replace(day=1) - dt.timedelta(days=1)          # 지난달 말일
    start = dt.date(end.year - 1, end.month, 1) + dt.timedelta(days=32)
    start = start.replace(day=1)                                  # 12개월 전 달의 다음 달 1일
    return start.strftime("%Y%m%d"), end.strftime("%Y%m%d")


def ym_shift(yyyymm: str, months: int) -> str:
    y, m = int(yyyymm[:4]), int(yyyymm[4:6]) + months
    y, m = y + (m - 1) // 12, (m - 1) % 12 + 1
    return f"{y}{m:02d}"


def check_env() -> None:
    """키가 비어 있는지만 확인 (값은 출력하지 않음)"""
    try:
        from dotenv import dotenv_values
        env = {**dotenv_values(ROOT / ".env"), **os.environ}
    except ImportError:
        env = dict(os.environ)
    missing = [k for k in ("SEOUL_API_KEY", "ECOS_API_KEY", "ECOS_SERIES") if not (env.get(k) or "").strip()]
    if missing:
        sys.exit(f"[중단] .env 에 {', '.join(missing)} 값이 없습니다. .env.example 을 복사해 채워 주세요.\n"
                 f"       키 없이 기존 data/raw 로 정리만 하려면 --skip-collect 를 붙이세요.")
    print("[확인] .env 에 SEOUL_API_KEY, ECOS_API_KEY, ECOS_SERIES 가 있습니다. (값은 출력하지 않음)")


def run(step: str, args: list[str], dry: bool) -> None:
    cmd = [PY, *args]
    shown = "python " + " ".join(args)
    print(f"\n{'=' * 70}\n▶ {step}\n  $ {shown}\n{'=' * 70}", flush=True)
    if dry:
        return
    t0 = time.time()
    r = subprocess.run(cmd, cwd=ROOT, env={**os.environ, "PYTHONIOENCODING": "utf-8"})
    if r.returncode != 0:
        sys.exit(f"\n[중단] '{step}' 단계가 실패했습니다 (종료 코드 {r.returncode}). 위 메시지를 확인하세요.")
    print(f"✔ {step} 완료 ({time.time() - t0:,.0f}초)")


def main() -> None:
    d_start, d_end = default_period()
    p = argparse.ArgumentParser(description="수집 → 정리·결합 → 샘플 → 테스트")
    p.add_argument("--start", default=d_start, help=f"계약일 시작 YYYYMMDD (기본 {d_start})")
    p.add_argument("--end", default=d_end, help=f"계약일 끝 YYYYMMDD (기본 {d_end}, 지난달 말일)")
    p.add_argument("--ecos-start", default=None, help="ECOS 금리 시작 YYYYMM (기본: 계약 시작 11개월 전, 추이 그래프용)")
    p.add_argument("--workers", type=int, default=6, help="서울 API 동시 요청 날짜 수")
    p.add_argument("--refresh-recent", type=int, default=35, help="끝에서 N일은 매번 새로 받기 (기본 35)")
    p.add_argument("--skip-collect", action="store_true", help="수집 건너뛰기 (data/raw 그대로 사용)")
    p.add_argument("--skip-sample", action="store_true", help="샘플 갱신 건너뛰기")
    p.add_argument("--skip-test", action="store_true", help="테스트 건너뛰기")
    p.add_argument("--dry-run", action="store_true", help="명령만 출력하고 실행하지 않음")
    a = p.parse_args()

    for name, v in (("--start", a.start), ("--end", a.end)):
        try:
            dt.datetime.strptime(v, "%Y%m%d")
        except ValueError:
            sys.exit(f"[중단] {name} 는 YYYYMMDD 형식이어야 합니다: {v}")
    if a.start > a.end:
        sys.exit(f"[중단] 시작일({a.start})이 종료일({a.end})보다 늦습니다.")

    ecos_start = a.ecos_start or ym_shift(a.start[:6], -11)
    ecos_end = dt.date.today().strftime("%Y%m")   # 아직 공표 안 된 달은 ECOS가 알아서 빼고 준다
    print(f"계약 기간 {a.start} ~ {a.end} · ECOS {ecos_start} ~ {ecos_end}")

    t0 = time.time()
    if not a.skip_collect:
        if not a.dry_run:
            check_env()
        run("1/5 서울 전월세 수집 (계약일 하루씩)",
            ["src/collect.py", "--days", a.start, a.end, "--workers", str(a.workers),
             "--refresh-recent", str(a.refresh_recent)], a.dry_run)
        run("2/5 ECOS 금리 수집", ["src/collect.py", "--ecos", ecos_start, ecos_end], a.dry_run)
    else:
        print("\n[건너뜀] 수집 — data/raw 의 기존 파일 사용")
    run("3/5 정리·결합 + 건수 검증표", ["src/clean.py", "--start", a.start, "--end", a.end], a.dry_run)
    if not a.skip_sample:
        run("4/5 샘플 데이터 갱신 (data/sample)", ["src/make_sample.py"], a.dry_run)
    if not a.skip_test:
        run("5/5 테스트", ["-m", "pytest", "-q", "tests"], a.dry_run)

    print(f"\n✅ 파이프라인 완료 ({time.time() - t0:,.0f}초)")
    print("   건수 검증표: reports/count_check.md · 결과: data/processed/ · 샘플: data/sample/")


if __name__ == "__main__":
    main()
