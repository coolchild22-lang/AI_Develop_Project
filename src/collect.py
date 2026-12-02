"""
공공 API에서 원본 데이터를 수집해 data/raw/ 에 저장한다.

  1) 서울 열린데이터광장 - 서울시 부동산 전월세가 정보 (tbLnOpendataRentV)
     -> data/raw/seoul_rent_{접수연도 또는 all}.csv
  2) 한국은행 ECOS - 예금은행 가중평균 대출금리(주담대·전세자금대출) + 수신금리(정기예금)
     -> data/raw/ecos_rate.csv
  3) 수집 로그(API가 알려준 총 건수 vs 실제 받은 건수)
     -> data/raw/collect_log.json   (건수 검증표 0단계에 사용)

(선택) KOSIS 전월세전환율은 KOSIS 통계표에서 CSV로 내려받아
data/raw/kosis_conversion.csv 로 저장한다.

사용 예)
  python src/collect.py --days 20261020 20261020     # 하루치로 먼저 시험
  python src/collect.py --days 20251201 20261130     # 계약일 기준 하루씩 수집 (권장)
  python src/collect.py --all                        # (비권장) 전체 약 270만 건, 매우 느림
  python src/collect.py --ecos-items 121Y006 121Y002 # ECOS 항목코드 목록 확인
  python src/collect.py --ecos 202501 202611         # ECOS 금리 수집
"""
import argparse
import datetime as dt
import json
from concurrent.futures import ThreadPoolExecutor, as_completed
import os
import sys
import time
from pathlib import Path

import pandas as pd
import requests

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:  # python-dotenv 미설치여도 환경변수로 동작
    pass

ROOT = Path(__file__).resolve().parents[1]
RAW = ROOT / "data" / "raw"
RAW.mkdir(parents=True, exist_ok=True)
LOG_PATH = RAW / "collect_log.json"

SEOUL_KEY = os.getenv("SEOUL_API_KEY", "")
ECOS_KEY = os.getenv("ECOS_API_KEY", "")

# ECOS_SERIES=통계표코드:항목코드 를 쉼표로 나열 (.env)
#   121Y006 = 예금은행 가중평균금리 대출금리(신규취급액) -> 주택담보대출, 전세자금대출
#   121Y002 = 예금은행 가중평균금리 수신금리(신규취급액) -> 정기예금
#   항목코드는 `python src/collect.py --ecos-items 121Y006 121Y002` 로 확인
ECOS_SERIES = [tuple(x.strip().split(":", 1)) for x in os.getenv("ECOS_SERIES", "").split(",") if ":" in x]

SEOUL_SERVICE = "tbLnOpendataRentV"
PAGE = 1000  # 서울 열린데이터광장 1회 최대 1,000건


def load_log() -> dict:
    if LOG_PATH.exists():
        return json.loads(LOG_PATH.read_text(encoding="utf-8"))
    return {}


def save_log(log: dict) -> None:
    LOG_PATH.write_text(json.dumps(log, ensure_ascii=False, indent=2), encoding="utf-8")


def mask(text: str) -> str:
    """오류 메시지에 섞인 인증키를 *** 로 가린다 (requests 오류 메시지에는 키가 든 URL이 들어 있음)."""
    for k in (SEOUL_KEY, ECOS_KEY):
        if k:
            text = text.replace(k, "***")
    return text


def get_json(url: str, retries: int = 3) -> dict:
    for i in range(retries):
        try:
            r = requests.get(url, timeout=60)
            r.raise_for_status()
            return r.json()
        except Exception as e:  # 네트워크 일시 오류 재시도
            msg = mask(f"{type(e).__name__}: {e}")
            if i == retries - 1:
                # 원래 예외를 이어 붙이면 traceback 에 키가 든 URL이 찍히므로 끊는다 (from None)
                raise RuntimeError(f"API 호출 {retries}번 실패 — {msg}") from None
            print(f"  재시도 {i + 1}/{retries}: {msg}")
            time.sleep(3)
    return {}


# ---------------------------------------------------------------- 서울 전월세
def seoul_url(start: int, end: int, year: str) -> str:
    # 선택인자는 순서대로 붙는다: RCPT_YR/CGG_CD/...  year == "all" 이면 필터 없음
    tail = "" if year == "all" else f"{year}/"
    return f"http://openapi.seoul.go.kr:8088/{SEOUL_KEY}/json/{SEOUL_SERVICE}/{start}/{end}/" + tail


def collect_seoul(year: str) -> None:
    first = get_json(seoul_url(1, 1, year))
    body = first.get(SEOUL_SERVICE)
    if body is None:
        print(f"[서울] {year} 응답 오류: {first.get('RESULT', first)}")
        sys.exit(1)
    total = int(body["list_total_count"])
    label = "전체(필터 없음)" if year == "all" else f"접수연도 {year}"
    print(f"[서울] {label}: API 총 건수 {total:,} → 약 {total // PAGE + 1:,}번 호출")

    rows = []
    for start in range(1, total + 1, PAGE):
        end = min(start + PAGE - 1, total)
        data = get_json(seoul_url(start, end, year))
        part = data.get(SEOUL_SERVICE, {}).get("row", [])
        if not part:
            print(f"\n  ⚠️ {start}~{end} 구간이 비어 있음: {data.get('RESULT', '')}")
        rows.extend(part)
        print(f"  {end:,}/{total:,}", end="\r")
        time.sleep(0.05)
    print()

    df = pd.DataFrame(rows)
    out = RAW / f"seoul_rent_{year}.csv"
    df.to_csv(out, index=False, encoding="utf-8-sig")

    log = load_log()
    log.setdefault("seoul", {})[year] = {
        "api_total_count": total,
        "received_rows": len(df),
        "usage_filter": "전체",
        "file": out.name,
        "collected_at": time.strftime("%Y-%m-%d %H:%M"),
    }
    save_log(log)
    print(f"[서울] 저장: {out.name} ({len(df):,}행) / API 총 건수와 차이 {total - len(df):,}")
    if "CTRT_DAY" in df:
        print(f"[서울] 계약일 범위: {df['CTRT_DAY'].min()} ~ {df['CTRT_DAY'].max()}")


# ---------------------------------------------------------------- 서울 전월세: 계약일 하루씩
DAY_DIR = RAW / "seoul_days"


def day_url(start: int, end: int, day: str) -> str:
    # 선택인자 순서: RCPT_YR/CGG_CD/CGG_NM/STDG_CD/LOTNO_SE/MNO/SNO/CTRT_DAY
    # 앞의 7개는 공백(%20)으로 비우고 8번째 CTRT_DAY에 날짜를 넣는다.
    blanks = "/".join(["%20"] * 7)
    return f"http://openapi.seoul.go.kr:8088/{SEOUL_KEY}/json/{SEOUL_SERVICE}/{start}/{end}/{blanks}/{day}/"


def fetch_day(day: str) -> dict:
    """하루치 계약을 모두 받아 data/raw/seoul_days/{day}.csv 로 저장. 이미 있으면 건너뜀(이어받기)."""
    out = DAY_DIR / f"{day}.csv"
    meta = DAY_DIR / f"{day}.json"
    if out.exists() and meta.exists():
        return json.loads(meta.read_text(encoding="utf-8")) | {"skipped": True}

    first = get_json(day_url(1, PAGE, day))
    body = first.get(SEOUL_SERVICE)
    if body is None:  # INFO-200 = 해당 데이터 없음 (휴일 등)
        code = first.get("RESULT", {}).get("CODE", "")
        if code == "INFO-200":
            info = {"day": day, "api_total_count": 0, "received_rows": 0}
            pd.DataFrame().to_csv(out, index=False, encoding="utf-8-sig")
            meta.write_text(json.dumps(info), encoding="utf-8")
            return info
        raise RuntimeError(f"{day} 응답 오류: {first.get('RESULT', first)}")

    total = int(body["list_total_count"])
    rows = list(body.get("row", []))
    for start in range(PAGE + 1, total + 1, PAGE):
        end = min(start + PAGE - 1, total)
        rows.extend(get_json(day_url(start, end, day)).get(SEOUL_SERVICE, {}).get("row", []))

    df = pd.DataFrame(rows)
    if len(df) and (df["CTRT_DAY"].astype(str) != day).any():
        raise RuntimeError(f"{day}: 계약일 필터가 적용되지 않았습니다 (다른 날짜가 섞임). 수집을 멈춥니다.")
    df.to_csv(out, index=False, encoding="utf-8-sig")
    info = {"day": day, "api_total_count": total, "received_rows": len(df)}
    meta.write_text(json.dumps(info), encoding="utf-8")
    return info


def collect_days(start_day: str, end_day: str, workers: int, refresh_recent: int = 0) -> None:
    DAY_DIR.mkdir(parents=True, exist_ok=True)
    d0 = dt.datetime.strptime(start_day, "%Y%m%d").date()
    d1 = dt.datetime.strptime(end_day, "%Y%m%d").date()
    days = [(d0 + dt.timedelta(n)).strftime("%Y%m%d") for n in range((d1 - d0).days + 1)]
    print(f"[서울] 계약일 {start_day}~{end_day}: {len(days)}일, 동시 {workers}개씩 수집 (끊겨도 다시 실행하면 이어받음)")

    # 전월세 신고는 계약 후 30일 안에 하면 되므로, 최근 날짜는 나중에 건수가 늘어난다.
    # 이미 받아 둔 파일이 있어도 끝에서 refresh_recent 일은 지우고 다시 받는다.
    if refresh_recent > 0:
        cut = (d1 - dt.timedelta(refresh_recent - 1)).strftime("%Y%m%d")
        n_del = 0
        for d in days:
            if d >= cut:
                for p in (DAY_DIR / f"{d}.csv", DAY_DIR / f"{d}.json"):
                    if p.exists():
                        p.unlink()
                        n_del += 1
        print(f"[서울] 최근 {refresh_recent}일({cut}~{end_day})은 새로 받음 (기존 파일 {n_del}개 삭제)")

    t0 = time.time()
    infos, done = [], 0
    with ThreadPoolExecutor(max_workers=workers) as ex:
        futs = {ex.submit(fetch_day, d): d for d in days}
        for fu in as_completed(futs):
            infos.append(fu.result())
            done += 1
            got = sum(i["received_rows"] for i in infos)
            print(f"  {done}/{len(days)}일 완료 · 누적 {got:,}건 · {time.time() - t0:,.0f}초", end="\r")
    print()

    infos.sort(key=lambda i: i["day"])
    api_total = sum(i["api_total_count"] for i in infos)
    received = sum(i["received_rows"] for i in infos)
    bad_days = [i["day"] for i in infos if i["api_total_count"] != i["received_rows"]]
    zero_days = [i["day"] for i in infos if i["api_total_count"] == 0]

    frames = [pd.read_csv(DAY_DIR / f"{d}.csv", dtype=str, keep_default_na=False)
              for d in days if (DAY_DIR / f"{d}.csv").stat().st_size > 10]
    df = pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()
    out = RAW / "seoul_rent_days.csv"   # 시험 실행 결과는 본 수집이 덮어씀
    df.to_csv(out, index=False, encoding="utf-8-sig")
    assert len(df) == received, "일별 파일 합계와 합친 파일 행 수가 다릅니다."

    log = load_log()
    log["seoul"] = {}  # 계약일 수집 결과 하나만 남김 (이전 --all/--years 기록 제거)
    log["seoul"][f"계약일 {start_day}~{end_day}"] = {
        "api_total_count": api_total, "received_rows": received, "usage_filter": "전체",
        "file": out.name, "days": len(days), "zero_days": zero_days, "mismatch_days": bad_days,
        "collected_at": time.strftime("%Y-%m-%d %H:%M"),
    }
    save_log(log)
    print(f"[서울] 저장: {out.name} ({received:,}행) / 일별 API 건수 합계 {api_total:,} / 차이 {api_total - received:,}")
    print(f"[서울] 건수 0인 날: {len(zero_days)}일 {zero_days[:10]} / 건수 불일치 날: {bad_days or '없음'}")


# ---------------------------------------------------------------- ECOS 금리
def ecos_list_items(stats: list[str]) -> None:
    for stat in stats:
        url = f"https://ecos.bok.or.kr/api/StatisticItemList/{ECOS_KEY}/json/kr/1/300/{stat}"
        data = get_json(url)
        rows = data.get("StatisticItemList", {}).get("row", [])
        print(f"===== {stat} =====")
        if not rows:
            print(data)
            continue
        for r in rows:
            print(f"{stat}:{r.get('ITEM_CODE')}\t{r.get('ITEM_NAME')}\t{r.get('CYCLE')}\t"
                  f"{r.get('START_TIME')}~{r.get('END_TIME')}")


def collect_ecos(start_ym: str, end_ym: str) -> None:
    if not ECOS_SERIES:
        sys.exit("[ECOS] .env의 ECOS_SERIES 가 비어 있습니다. --ecos-items 로 코드를 확인하세요.")
    frames, log_items = [], {}
    for stat, item in ECOS_SERIES:
        url = (f"https://ecos.bok.or.kr/api/StatisticSearch/{ECOS_KEY}/json/kr/1/1000/"
               f"{stat}/M/{start_ym}/{end_ym}/{item}")
        data = get_json(url)
        body = data.get("StatisticSearch")
        if body is None:
            print(f"[ECOS] {stat}:{item} 응답 오류: {data.get('RESULT', data)}")
            continue
        df = pd.DataFrame(body["row"])
        frames.append(df)
        log_items[f"{stat}:{item}"] = {"api_total_count": int(body["list_total_count"]), "received_rows": len(df)}
        print(f"[ECOS] {stat}:{item} {df['ITEM_NAME1'].iloc[0]}: {len(df)}개월 "
              f"({df['TIME'].min()}~{df['TIME'].max()})")
    if not frames:
        sys.exit(1)
    out = RAW / "ecos_rate.csv"
    pd.concat(frames).to_csv(out, index=False, encoding="utf-8-sig")
    log = load_log()
    log["ecos"] = {"period": f"{start_ym}~{end_ym}", "items": log_items,
                   "collected_at": time.strftime("%Y-%m-%d %H:%M")}
    save_log(log)
    print(f"[ECOS] 저장: {out.name}")


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--years", nargs="*", default=[], help="서울 전월세 접수연도 (예: 2025 2026)")
    p.add_argument("--all", action="store_true", help="(비권장) 서울 전월세를 연도 필터 없이 전체 수집")
    p.add_argument("--days", nargs=2, metavar=("START", "END"), help="계약일 기준 하루씩 수집 (예: 20251201 20261130)")
    p.add_argument("--workers", type=int, default=6, help="동시에 받을 날짜 수 (기본 6)")
    p.add_argument("--refresh-recent", type=int, default=0,
                   help="--days 끝에서 N일은 받아 둔 파일이 있어도 다시 받음 (늦게 들어온 신고 반영, 권장 35)")
    p.add_argument("--ecos", nargs=2, metavar=("START_YM", "END_YM"), help="ECOS 기간 (예: 202501 202611)")
    p.add_argument("--ecos-items", nargs="+", metavar="STAT", help="통계표 항목코드 목록 (예: 121Y006 121Y002)")
    a = p.parse_args()

    if a.ecos_items:
        if not ECOS_KEY:
            sys.exit("ECOS_API_KEY 가 .env에 없습니다.")
        ecos_list_items(a.ecos_items)
    if (a.years or a.all or a.days) and not SEOUL_KEY:
        sys.exit("SEOUL_API_KEY 가 .env에 없습니다.")
    for y in (["all"] if a.all else a.years):
        collect_seoul(y)
    if a.days:
        collect_days(a.days[0], a.days[1], a.workers, a.refresh_recent)
    if a.ecos:
        if not ECOS_KEY:
            sys.exit("ECOS_API_KEY 가 .env에 없습니다.")
        collect_ecos(*a.ecos)
