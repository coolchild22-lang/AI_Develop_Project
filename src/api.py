"""
API 서버 (FastAPI)

실행:  uvicorn src.api:app --reload --port 8000      (teamC_data_stage 폴더에서)
문서:  http://localhost:8000/docs

엔드포인트
  GET  /health        서버 상태 · 데이터 출처(real/sample)
  GET  /options       선택지(자치구·건물용도·면적대·조회 가능 개월 수)
  GET  /market        조건별 전세·월세 시세 중앙값과 거래 건수 (0건이면 조건 완화 제안)
  GET  /rates         최근 공표 금리(기본값)와 월별 금리 추이
  POST /compare       1년 총비용 비교

범위 밖 입력은 400 + {"ok": false, "errors": [...]} 로 안내하고 계산하지 않는다.
어떤 경우에도 500으로 죽지 않도록 예상 못 한 오류도 안내 메시지로 돌려준다.
"""
from __future__ import annotations

import logging
import sys
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel

sys.path.insert(0, str(Path(__file__).resolve().parent))
import service  # noqa: E402

log = logging.getLogger("api")
app = FastAPI(title="서울 전세·월세 총비용 비교 API", version="1.0")


# ----------------------------------------------------------------- 오류 처리
def _err(status: int, messages: list[str]) -> JSONResponse:
    return JSONResponse(status_code=status, content={"ok": False, "errors": messages})


@app.exception_handler(service.InputError)
async def _input_error(_: Request, exc: service.InputError):
    return _err(400, exc.messages)


@app.exception_handler(RequestValidationError)
async def _validation_error(_: Request, exc: RequestValidationError):
    msgs = []
    for e in exc.errors():
        field = ".".join(str(x) for x in e.get("loc", [])[1:]) or "입력"
        msgs.append(f"'{field}' 값이 올바르지 않습니다. 숫자 형식을 확인해 주세요.")
    return _err(400, msgs or ["입력 형식이 올바르지 않습니다."])


@app.exception_handler(Exception)
async def _unexpected(_: Request, exc: Exception):
    log.exception("unexpected error")
    return _err(500, ["서버에서 처리 중 문제가 발생했습니다. 조건을 바꿔 다시 시도해 주세요."])


# ----------------------------------------------------------------- 엔드포인트
@app.get("/health")
def health():
    d = service.load_data()
    return {"ok": True, "source": d.source, "n_contracts": int(len(d.contracts))}


@app.get("/options")
def get_options():
    return {"ok": True, **service.options()}


@app.get("/market")
def get_market(gu: str = service.ALL, usage: str = service.ALL, area_band: str = service.ALL,
               months: int = 3):
    return {"ok": True, **service.market(gu, usage, area_band, months)}


@app.get("/rates")
def get_rates():
    return {"ok": True, "latest": service.latest_rates(), "history": service.rate_history()}


class CompareIn(BaseModel):
    jeonse_deposit: float   # 만원
    loan_ratio: float       # %
    loan_rate: float        # %
    deposit_rate: float     # %
    wolse_deposit: float    # 만원
    monthly_rent: float     # 만원


@app.post("/compare")
def post_compare(body: CompareIn):
    return {"ok": True, **service.compare(**body.model_dump())}
