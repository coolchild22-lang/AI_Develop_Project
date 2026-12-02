"""
검증 테스트 — pytest -q

1) 요건정의서 5장 손계산 예시와 서비스 계산이 일치하는가
2) 범위 밖 입력·0건 조건에서 서버가 멈추지 않고 안내하는가
3) 시세 건수가 데이터와 맞는가 (전체 = 전세 + 월세)

실제 데이터가 있어도 샘플 데이터로 검사한다 (누구나 같은 결과).
"""
import os
import sys
from pathlib import Path

os.environ["DATA_SOURCE"] = "sample"
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import pandas as pd  # noqa: E402
import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import service  # noqa: E402
from api import app  # noqa: E402

client = TestClient(app, raise_server_exceptions=False)
HAND = dict(jeonse_deposit=30000, loan_ratio=70, loan_rate=4, deposit_rate=3, wolse_deposit=5000, monthly_rent=100)


# ----------------------------------------------------------------- 1. 손계산
def test_hand_calculation():
    r = service.compare(**HAND)
    assert r["jeonse"]["loan_interest"] == 840       # 2억1천 × 4%
    assert r["jeonse"]["opportunity_cost"] == 270    # 9천 × 3%
    assert r["jeonse"]["annual"] == 1110
    assert r["jeonse"]["monthly"] == 92.5
    assert r["wolse"]["rent_annual"] == 1200
    assert r["wolse"]["opportunity_cost"] == 150
    assert r["wolse"]["annual"] == 1350
    assert r["wolse"]["monthly"] == 112.5
    assert r["winner"] == "jeonse"
    assert r["diff_annual"] == 240 and r["diff_monthly"] == 20
    assert r["conclusion"] == "전세가 연 240만원(월 20만원) 더 저렴합니다."


def test_hand_calculation_via_api():
    r = client.post("/compare", json=HAND)
    assert r.status_code == 200
    assert r.json()["conclusion"] == "전세가 연 240만원(월 20만원) 더 저렴합니다."


def test_wolse_cheaper_and_same():
    assert service.compare(30000, 70, 4, 3, 5000, 50)["winner"] == "wolse"
    # 전세 1110 = 월세 1110 (월세 80 × 12 = 960 + 5000×3% = 150)
    assert service.compare(30000, 70, 4, 3, 5000, 80)["winner"] == "same"


def test_fmt_manwon():
    assert service.fmt_manwon(30000) == "3억원"
    assert service.fmt_manwon(21000) == "2억 1,000만원"
    assert service.fmt_manwon(92.5) == "92.5만원"


# ----------------------------------------------------------------- 2. 범위 밖 입력
@pytest.mark.parametrize("field,value", [
    ("jeonse_deposit", -1), ("jeonse_deposit", 0), ("wolse_deposit", -100), ("monthly_rent", -5),
    ("loan_ratio", -1), ("loan_ratio", 101), ("loan_rate", -0.1), ("loan_rate", 25),
    ("deposit_rate", 99), ("jeonse_deposit", 10**9),
])
def test_out_of_range_rejected(field, value):
    with pytest.raises(service.InputError):
        service.compare(**{**HAND, field: value})
    r = client.post("/compare", json={**HAND, field: value})
    assert r.status_code == 400 and r.json()["ok"] is False and r.json()["errors"]


def test_non_numeric_input():
    r = client.post("/compare", json={**HAND, "monthly_rent": "abc"})
    assert r.status_code == 400 and r.json()["ok"] is False


def test_boundaries_accepted():
    service.compare(**{**HAND, "loan_ratio": 0})
    service.compare(**{**HAND, "loan_ratio": 100})
    service.compare(**{**HAND, "wolse_deposit": 0, "deposit_rate": 0})


@pytest.mark.parametrize("params", [
    {"gu": "부산진구"}, {"usage": "상가"}, {"area_band": "100㎡"}, {"months": 0}, {"months": 99},
])
def test_market_bad_query(params):
    r = client.get("/market", params=params)
    assert r.status_code == 400 and r.json()["ok"] is False


def test_market_months_not_int():
    r = client.get("/market", params={"months": "abc"})
    assert r.status_code == 400


# ----------------------------------------------------------------- 3. 시세·0건
def test_market_counts_match_data():
    d = service.load_data()
    r = service.market(service.ALL, service.ALL, service.ALL, d.contracts["ym"].nunique())
    assert r["jeonse"]["n"] + r["wolse"]["n"] == len(d.contracts)
    assert r["jeonse"]["n"] == int((d.contracts["RENT_SE"] == "전세").sum())


def test_zero_result_gives_suggestions():
    """실제로 0건인 조합을 데이터에서 찾아서 검사"""
    d = service.load_data()
    c = d.contracts
    combos = pd.MultiIndex.from_product([sorted(c["CGG_NM"].unique()), service.USAGES, service.AREA_BANDS])
    seen = set(map(tuple, c[c["RENT_SE"] == "전세"][["CGG_NM", "BLDG_USG", "area_band"]].drop_duplicates().values))
    empty = [x for x in combos if x not in seen]
    assert empty, "샘플에 전세 0건 조합이 없음"
    gu, usage, band = empty[0]
    n_months = service.options()["max_months"]   # 데이터에 있는 개월 수 (12로 고정하면 기간이 짧을 때 400)
    r = client.get("/market", params={"gu": gu, "usage": usage, "area_band": band, "months": n_months})
    assert r.status_code == 200
    body = r.json()
    assert body["jeonse"]["no_data"] is True and body["jeonse"]["n"] == 0
    assert body["jeonse"]["median_deposit"] is None
    assert isinstance(body["suggestions"], list)


def test_low_confidence_flag():
    s = service._side_stats(pd.DataFrame({"GRFE_n": [1, 2, 3], "RTFE_n": [0, 0, 0]}))
    assert s["low_confidence"] is True
    s = service._side_stats(pd.DataFrame({"GRFE_n": [1, 2, 3, 4], "RTFE_n": [0, 0, 0, 0]}))
    assert s["low_confidence"] is False


def test_rates_latest():
    r = client.get("/rates").json()
    assert r["ok"] and r["latest"]["ym"] and r["latest"]["loan_rate"] > 0
    assert r["history"]


def test_options_and_health():
    assert client.get("/health").json()["source"] == "sample"
    o = client.get("/options").json()
    assert len(o["gu"]) == 25 and o["max_months"] >= 1
