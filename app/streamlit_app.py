"""
Streamlit 화면 — 서울 전세·월세 1년 총비용 비교

실행:  streamlit run app/streamlit_app.py      (teamC_data_stage 폴더에서, API 서버를 먼저 켜 둔다)

API 서버(API_URL, 기본 http://localhost:8000)에 조건을 보내 결과를 받는다.
API 서버에 연결할 수 없으면(예: Streamlit 무료 배포) 같은 계산 코드(src/service.py)로 CSV를 직접 읽어 계산한다.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

import altair as alt
import pandas as pd
import requests
import streamlit as st

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
import service  # noqa: E402

try:
    from dotenv import load_dotenv
    load_dotenv(ROOT / ".env")
except ImportError:
    pass

API_URL = os.getenv("API_URL", "http://localhost:8000").rstrip("/")
ALL = service.ALL

st.set_page_config(page_title="전세 vs 월세 총비용 비교", page_icon="🏠", layout="wide")


# ======================================================================= API 호출 (실패 시 직접 계산)
class Client:
    """API 서버를 우선 쓰고, 연결이 안 되면 service 모듈을 직접 호출한다.
    반환: (ok, data 또는 오류 메시지 목록)"""

    def __init__(self):
        self.mode = "api" if self._ping() else "local"

    @staticmethod
    def _ping() -> bool:
        try:
            return requests.get(f"{API_URL}/health", timeout=2).ok
        except requests.RequestException:
            return False

    def _call(self, method: str, path: str, local_fn, **kw):
        if self.mode == "api":
            try:
                if method == "GET":
                    r = requests.get(f"{API_URL}{path}", params=kw, timeout=30)
                else:
                    r = requests.post(f"{API_URL}{path}", json=kw, timeout=30)
                body = r.json()
                return (True, body) if body.get("ok") else (False, body.get("errors", ["알 수 없는 오류"]))
            except (requests.RequestException, ValueError):
                self.mode = "local"   # 서버가 중간에 꺼진 경우 → 직접 계산으로 전환
        try:
            return True, local_fn(**kw)
        except service.InputError as e:
            return False, e.messages
        except Exception:  # 화면이 멈추지 않도록
            return False, ["계산 중 문제가 발생했습니다. 조건을 바꿔 다시 시도해 주세요."]

    def options(self):
        return self._call("GET", "/options", service.options)

    def market(self, **kw):
        return self._call("GET", "/market", service.market, **kw)

    def rates(self):
        return self._call("GET", "/rates", lambda: {"latest": service.latest_rates(),
                                                   "history": service.rate_history()})

    def compare(self, **kw):
        return self._call("POST", "/compare", service.compare, **kw)


@st.cache_resource(ttl=60)
def get_client() -> Client:
    return Client()


client = get_client()
fmt = service.fmt_manwon


def show_errors(msgs):
    for m in msgs:
        st.warning(m)


# ======================================================================= 머리말
st.title("🏠 서울 전세 vs 월세, 1년 총비용 비교")
st.caption("내가 고른 지역·면적·자금 조건에서 1년 동안 드는 총비용이 더 낮은 쪽은 어디일까요?")

ok, opt = client.options()
if not ok:
    show_errors(opt)
    st.stop()

badges = []
badges.append("API 서버 연결" if client.mode == "api" else "API 서버 없음 → CSV 직접 계산 모드")
badges.append({"real": "실제 데이터", "serve": "실제 데이터 (배포용 data/serve)"}
              .get(opt["source"], "샘플 데이터 (data/sample)"))
st.info(" · ".join(badges) + f" · 계약 {opt['n_contracts']:,}건 · 기간 {opt['months'][0]}~{opt['months'][-1]}")

# ======================================================================= 1. 조건 선택 (사이드바)
with st.sidebar:
    st.header("1. 조건 선택")
    gu = st.selectbox("자치구", [ALL] + opt["gu"], index=0, key="gu")
    usage = st.selectbox("건물용도", [ALL] + opt["usage"], index=0, key="usage")
    band = st.selectbox("면적대 (전용면적)", [ALL] + opt["area_band"], index=0, key="band")
    months = st.slider("조회 기간 (최근 N개월)", 1, int(opt["max_months"]), min(3, int(opt["max_months"])),
                       key="months")


def apply_suggestion(s):
    st.session_state["gu"], st.session_state["usage"], st.session_state["band"] = s["gu"], s["usage"], s["area_band"]


ok, mk = client.market(gu=gu, usage=usage, area_band=band, months=months)
if not ok:
    show_errors(mk)
    st.stop()

ok_r, rates = client.rates()
latest = rates["latest"] if ok_r else {"ym": None, "deposit_rate": None, "loan_rate": None,
                                       "loan_series": None, "loan_assumed": False}

# ----------------------------------------------------------------- 시세 요약
st.subheader("2. 선택 조건의 시세")
st.caption(f"{gu} · {usage} · {band} · {mk['query']['period']} 계약 기준 (중앙값)")
c1, c2 = st.columns(2)
for col, key, name in [(c1, "jeonse", "전세"), (c2, "wolse", "월세")]:
    s = mk[key]
    with col:
        if s["no_data"]:
            st.error(f"**{name}: 거래 없음** — 선택한 조건에 {name} 계약이 0건입니다.")
        else:
            if key == "jeonse":
                st.metric(f"{name} 보증금 중앙값", fmt(s["median_deposit"]), help=f"거래 {s['n']:,}건")
            else:
                st.metric(f"{name} 보증금 / 월세 중앙값",
                          f"{fmt(s['median_deposit'])} / {fmt(s['median_rent'])}", help=f"거래 {s['n']:,}건")
            st.write(f"거래 **{s['n']:,}건**" + (" · ⚠️ **표본이 적어 신뢰도가 낮습니다** (3건 이하)"
                                                if s["low_confidence"] else ""))

if mk["jeonse"]["no_data"] or mk["wolse"]["no_data"]:
    if mk["suggestions"]:
        st.write("**조건을 넓혀 보세요.**")
        cols = st.columns(len(mk["suggestions"]))
        for col, s in zip(cols, mk["suggestions"]):
            col.button(f"{s['label']} (전세 {s['n_jeonse']:,} · 월세 {s['n_wolse']:,}건)",
                       on_click=apply_suggestion, args=(s,), key=f"sg_{s['label']}")
    else:
        st.write("조회 기간을 늘리거나 조건을 '전체'로 바꿔 보세요.")
    st.write("아래에 금액을 직접 입력해 비교할 수도 있습니다.")

# ======================================================================= 3. 금액·금리 입력
st.subheader("3. 내 조건 입력")
st.caption("기본값은 위 시세 중앙값과 최근 ECOS 금리입니다. 직접 고쳐서 비교할 수 있습니다. (금액 단위: 만원)")

# 조건이 바뀌면 기본값도 바뀌도록 위젯 key 에 조건을 넣는다
ck = f"{gu}|{usage}|{band}|{months}"
j_def = mk["jeonse"]["median_deposit"] or 0.0
w_dep_def = mk["wolse"]["median_deposit"] or 0.0
w_rent_def = mk["wolse"]["median_rent"] or 0.0

ci1, ci2, ci3 = st.columns(3)
with ci1:
    st.markdown("**전세**")
    j_dep = st.number_input("전세 보증금 (만원)", value=float(j_def), step=500.0, key=f"jd_{ck}")
    loan_ratio = st.number_input("대출 비율 (%)", value=70.0, step=5.0, key="loan_ratio")
with ci2:
    st.markdown("**월세**")
    w_dep = st.number_input("월세 보증금 (만원)", value=float(w_dep_def), step=100.0, key=f"wd_{ck}")
    rent = st.number_input("월세 (만원)", value=float(w_rent_def), step=5.0, key=f"wr_{ck}")
with ci3:
    st.markdown("**금리 (%)**")
    loan_rate = st.number_input("대출 금리 (%)", value=float(latest["loan_rate"] or 4.0), step=0.1,
                                format="%.2f", key="loan_rate")
    dep_rate = st.number_input("예금 금리 (%)", value=float(latest["deposit_rate"] or 3.0), step=0.1,
                               format="%.2f", key="dep_rate")
    if latest["ym"]:
        st.caption(f"기본값: ECOS {latest['ym']} 공표 금리 · 대출금리 계열: {latest['loan_series']}")
    if latest.get("loan_assumed"):
        st.caption("⚠️ 전세자금대출 금리가 없어 주택담보대출 금리로 대체한 가정입니다.")

# ======================================================================= 4. 결과
st.subheader("4. 1년 총비용 비교")
missing = [n for n, side, v in [("전세 보증금", "jeonse", j_dep), ("월세", "wolse", rent)]
           if mk[side]["no_data"] and v == 0]
if missing:
    ok, res = None, None
    st.info(f"거래가 없어 {', '.join(missing)} 기본값이 비어 있습니다. "
            "위에서 조건을 넓히거나 금액을 직접 입력하면 비교 결과가 나옵니다.")
else:
    ok, res = client.compare(jeonse_deposit=j_dep, loan_ratio=loan_ratio, loan_rate=loan_rate,
                             deposit_rate=dep_rate, wolse_deposit=w_dep, monthly_rent=rent)
if ok is None:
    pass
elif not ok:
    st.error("입력값을 확인해 주세요. 범위를 벗어난 값이 있어 계산하지 않았습니다.")
    show_errors(res)
else:
    j, w = res["jeonse"], res["wolse"]
    if res["winner"] in ("jeonse", "wolse"):
        st.success(f"### 👉 {res['conclusion']}")
    else:
        st.info(f"### {res['conclusion']}")

    left, right = st.columns([1, 1])
    with left:
        table = pd.DataFrame({
            "항목": ["대출 이자", "보증금 기회비용(예금이자)", "월세 납부", "연 비용 합계", "월 환산 비용"],
            "전세": [fmt(j["loan_interest"]), fmt(j["opportunity_cost"]), "-", fmt(j["annual"]), fmt(j["monthly"])],
            "월세": ["-", fmt(w["opportunity_cost"]), fmt(w["rent_annual"]), fmt(w["annual"]), fmt(w["monthly"])],
        })
        st.dataframe(table, hide_index=True, use_container_width=True)
        st.caption(f"전세: 대출 {fmt(j['loan_amount'])} × {loan_rate:g}% + 자기자금 {fmt(j['own_fund'])} × {dep_rate:g}%  \n"
                   f"월세: 월세 {fmt(rent)} × 12 + 보증금 {fmt(w_dep)} × {dep_rate:g}%")
    with right:
        bars = pd.DataFrame([
            {"구분": "전세", "항목": "대출 이자", "월 비용(만원)": j["loan_interest"] / 12},
            {"구분": "전세", "항목": "보증금 기회비용", "월 비용(만원)": j["opportunity_cost"] / 12},
            {"구분": "월세", "항목": "월세 납부", "월 비용(만원)": w["rent_annual"] / 12},
            {"구분": "월세", "항목": "보증금 기회비용", "월 비용(만원)": w["opportunity_cost"] / 12},
        ])
        chart = alt.Chart(bars).mark_bar().encode(
            x=alt.X("구분:N", title=None, axis=alt.Axis(labelAngle=0)),
            y=alt.Y("sum(월 비용(만원)):Q", title="월 환산 비용 (만원)"),
            color=alt.Color("항목:N", legend=alt.Legend(orient="bottom", title=None)),
            tooltip=["구분", "항목", alt.Tooltip("월 비용(만원):Q", format=",.1f")],
        ).properties(height=320)
        st.altair_chart(chart, use_container_width=True)

# ======================================================================= 5. 근거
st.subheader("5. 근거")
g1, g2 = st.columns([1, 1])
with g1:
    st.markdown("**시세 산출에 쓴 거래 건수**")
    ev = pd.DataFrame([
        {"구분": "전세", "거래 건수": mk["jeonse"]["n"],
         "신뢰도": "거래 없음" if mk["jeonse"]["no_data"] else ("낮음 (3건 이하)" if mk["jeonse"]["low_confidence"] else "보통")},
        {"구분": "월세", "거래 건수": mk["wolse"]["n"],
         "신뢰도": "거래 없음" if mk["wolse"]["no_data"] else ("낮음 (3건 이하)" if mk["wolse"]["low_confidence"] else "보통")},
    ])
    st.dataframe(ev, hide_index=True, use_container_width=True)
    if mk["n_rate_substituted"]:
        st.caption(f"선택 기간 계약 중 {mk['n_rate_substituted']:,}건은 금리가 아직 공표되지 않은 달의 계약이라 "
                   f"가장 최근 공표 금리({latest['ym']})로 대체했습니다.")
with g2:
    st.markdown("**금리 추이 (ECOS, 예금은행 신규취급액 기준)**")
    if ok_r and rates["history"]:
        h = pd.DataFrame(rates["history"]).rename(columns={
            "deposit": "정기예금", "jeonse_loan": "전세자금대출", "mortgage": "주택담보대출"})
        h["월"] = pd.to_datetime(h["ym"], format="%Y%m")
        long = h.melt(id_vars=["월"], value_vars=["전세자금대출", "주택담보대출", "정기예금"],
                      var_name="금리", value_name="연리(%)").dropna()
        line = alt.Chart(long).mark_line(point=True).encode(
            x=alt.X("월:T", title=None, axis=alt.Axis(format="%y.%m")),
            y=alt.Y("연리(%):Q", scale=alt.Scale(zero=False)),
            color=alt.Color("금리:N", legend=alt.Legend(orient="bottom", title=None)),
            tooltip=[alt.Tooltip("월:T", format="%Y-%m"), "금리", "연리(%)"],
        ).properties(height=280)
        st.altair_chart(line, use_container_width=True)
    else:
        st.write("금리 데이터를 불러오지 못했습니다.")

with st.expander("한계와 가정"):
    st.markdown(
        "- 전세 시세와 월세 시세는 **서로 다른 집의 계약**에서 나온 값입니다. 같은 자치구·건물용도·면적대로 좁혀 맞추지만 "
        "층·연식 차이는 반영하지 못하므로 결과는 참고용입니다. 시세 값을 직접 고쳐 비교해 보세요.\n"
        "- 연 비용은 1년 기준 단순 계산이며 관리비, 중개수수료, 세금은 포함하지 않습니다.\n"
        "- 금리는 한국은행 ECOS 예금은행 가중평균금리이며, 1~2개월 늦게 공표되어 최근 공표값을 기본값으로 씁니다.\n"
        "- 출처: 서울 열린데이터광장 서울시 부동산 전월세가 정보, 한국은행 ECOS 121Y006·121Y002"
    )
