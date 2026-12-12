"""模型层：四个被学术界与实务界广泛引用的财务舞弊/财务困境模型。

所有函数都是纯函数：输入 YearPanel，输出带完整分项的可序列化结果，
方便在报告里逐项展示"这个分数是怎么算出来的"。

参考文献
- Beneish, M. D. (1999). The Detection of Earnings Manipulation. FAJ.
- Altman, E. I. (1968). Financial Ratios, Discriminant Analysis and the Prediction of Corporate Bankruptcy. JF.
- Piotroski, J. D. (2000). Value Investing: The Use of Historical Financial Statement Information. JAR.
- Sloan, R. G. (1996). Do Stock Prices Fully Reflect Information in Accruals and Cash Flows? TAR.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from . import metrics as M
from .normalize import YearPanel


@dataclass
class ModelResult:
    key: str
    name: str
    value: float | None
    verdict: str            # 正常 / 关注 / 异常 / 无法计算
    detail: str
    components: dict[str, float | None] = field(default_factory=dict)
    reference: str = ""
    imputed: list[str] = field(default_factory=list)


def _ratio(cur, prev) -> float | None:
    if cur is None or prev is None or prev == 0:
        return None
    return cur / prev


# ---------------------------------------------------------------- Beneish M
def beneish_m(cur: YearPanel, prev: YearPanel) -> ModelResult:
    """8 变量 M-Score。M > -1.78 判定为存在盈余操纵嫌疑。"""
    comp: dict[str, float | None] = {}
    imputed: list[str] = []

    dsri = _ratio(
        M.safe_div(cur["ar"], cur["revenue"]),
        M.safe_div(prev["ar"], prev["revenue"]),
    )
    # 应收账款几乎为零时（预收款模式的消费/资源类公司），DSRI 是纯噪声：
    # 分母极小会把指数放大到 2~3，凭空抬高 M。两边应收都低于总资产 0.5% 时按中性值处理。
    ar_scale = min(
        M.safe_div(cur["ar"], cur["total_assets"]) or 0,
        M.safe_div(prev["ar"], prev["total_assets"]) or 0,
    )
    dsri_note = ""
    if dsri is not None and ar_scale < 0.005:
        dsri = 1.0
        dsri_note = "应收/总资产 < 0.5%，DSRI 按中性值 1.0 处理"
    gmi = _ratio(M.gross_margin(prev), M.gross_margin(cur))
    aqi = _ratio(M.asset_quality_index(cur), M.asset_quality_index(prev))

    sgi = _ratio(cur["revenue"], prev["revenue"])

    # 折旧率：DEPI = 上期折旧率 / 本期折旧率；折旧率下降意味着延长折旧年限、虚增利润
    depi = _ratio(M.depreciation_rate(prev), M.depreciation_rate(cur))

    # 销售管理费用率变化：SGAI = 本期SGAI / 上期SGAI
    sgai = _ratio(M.sgai_ratio(cur), M.sgai_ratio(prev))

    lev_cur = M.safe_div(
        (cur["current_liab"] or 0) + (cur["long_loan"] or 0), cur["total_assets"]
    )
    lev_prev = M.safe_div(
        (prev["current_liab"] or 0) + (prev["long_loan"] or 0), prev["total_assets"]
    )
    lvgi = _ratio(lev_cur, lev_prev)

    tata = M.accrual_ratio(cur)

    raw = {
        "DSRI 应收指数": dsri,
        "GMI 毛利指数": gmi,
        "AQI 资产质量指数": aqi,
        "SGI 营收增长指数": sgi,
        "DEPI 折旧指数": depi,
        "SGAI 销管费用指数": sgai,
        "LVGI 杠杆指数": lvgi,
        "TATA 总应计": tata,
    }
    # 缺失项按中性值 1.0 填补（TATA 用 0），并在结果中标注，绝不静默忽略
    neutral = {"DEPI 折旧指数": 1.0, "SGAI 销管费用指数": 1.0, "TATA 总应计": 0.0,
               "DSRI 应收指数": 1.0, "GMI 毛利指数": 1.0, "AQI 资产质量指数": 1.0,
               "SGI 营收增长指数": 1.0, "LVGI 杠杆指数": 1.0}
    for k, v in raw.items():
        if v is None:
            raw[k] = neutral[k]
            imputed.append(k)

    m = (
        -4.84
        + 0.920 * raw["DSRI 应收指数"]
        + 0.528 * raw["GMI 毛利指数"]
        + 0.404 * raw["AQI 资产质量指数"]
        + 0.892 * raw["SGI 营收增长指数"]
        + 0.115 * raw["DEPI 折旧指数"]
        - 0.172 * raw["SGAI 销管费用指数"]
        + 4.679 * raw["TATA 总应计"]
        - 0.327 * raw["LVGI 杠杆指数"]
    )
    if m > -1.78:
        verdict = "异常"
        detail = f"M = {m:.2f} > 阈值 -1.78，落入盈余操纵高发区间"
    elif m > -2.22:
        verdict = "关注"
        detail = f"M = {m:.2f}，处于灰色区间（-2.22 ~ -1.78）"
    else:
        verdict = "正常"
        detail = f"M = {m:.2f} ≤ -2.22，未见盈余操纵特征"

    if dsri_note:
        detail += f"（注：{dsri_note}）"

    return ModelResult(
        key="beneish_m", name="Beneish M-Score", value=round(m, 4), verdict=verdict,
        detail=detail, components={k: (round(v, 4) if v is not None else None) for k, v in raw.items()},
        reference="Beneish (1999)，阈值 -1.78", imputed=imputed,
    )


# ---------------------------------------------------------------- Altman Z
def altman_z(p: YearPanel, use_book_equity: bool = True) -> ModelResult:
    """制造业上市公司版 Z-Score。Z < 1.81 财务困境，Z > 2.99 安全区。"""
    ta = p["total_assets"]
    if ta is None or ta <= 0:
        return ModelResult("altman_z", "Altman Z-Score", None, "无法计算", "总资产缺失")

    wc = None
    if p["current_assets"] is not None and p["current_liab"] is not None:
        wc = p["current_assets"] - p["current_liab"]
    re = None
    if p["unassign_profit"] is not None or p["surplus_reserve"] is not None:
        re = (p["unassign_profit"] or 0) + (p["surplus_reserve"] or 0)
    ebit = None
    if p["total_profit"] is not None:
        ebit = p["total_profit"] + (p["finance_exp"] or 0)

    x1 = M.safe_div(wc, ta)
    x2 = M.safe_div(re, ta)
    x3 = M.safe_div(ebit, ta)
    x4 = M.safe_div(p["parent_equity"], p["total_liab"])
    x5 = M.safe_div(p["revenue"], ta)

    if None in (x1, x2, x3, x4, x5):
        return ModelResult(
            "altman_z", "Altman Z-Score", None, "无法计算",
            "关键科目缺失，无法计算 Z 值",
            components={"X1": x1, "X2": x2, "X3": x3, "X4": x4, "X5": x5},
        )

    z = 1.2 * x1 + 1.4 * x2 + 3.3 * x3 + 0.6 * x4 + 1.0 * x5
    if z < 1.81:
        verdict, detail = "异常", f"Z = {z:.2f} < 1.81，财务困境区"
    elif z < 2.99:
        verdict, detail = "关注", f"Z = {z:.2f}，灰色区（1.81 ~ 2.99）"
    else:
        verdict, detail = "正常", f"Z = {z:.2f} > 2.99，安全区"

    return ModelResult(
        "altman_z", "Altman Z-Score", round(z, 4), verdict, detail,
        components={"X1 营运资本/资产": round(x1, 4), "X2 留存收益/资产": round(x2, 4),
                    "X3 EBIT/资产": round(x3, 4), "X4 权益/负债": round(x4, 4),
                    "X5 营收/资产": round(x5, 4)},
        reference="Altman (1968)，阈值 1.81 / 2.99",
    )


# ---------------------------------------------------------------- Piotroski F
def piotroski_f(cur: YearPanel, prev: YearPanel) -> ModelResult:
    """9 项打分，0-9 分。≤3 分表示基本面持续恶化。"""
    checks: dict[str, float | None] = {}

    roa_c = M.roa(cur)
    roa_p = M.roa(prev)
    checks["1. ROA>0"] = 1.0 if (roa_c or -1) > 0 else 0.0
    checks["2. CFO>0"] = 1.0 if (cur["cfo"] or -1) > 0 else 0.0
    checks["3. ΔROA>0"] = (
        1.0 if (roa_c is not None and roa_p is not None and roa_c > roa_p) else 0.0
    )
    checks["4. CFO>净利润"] = (
        1.0 if (cur["cfo"] is not None and cur["net_profit"] is not None
                and cur["cfo"] > cur["net_profit"]) else 0.0
    )

    lt_c = M.safe_div(cur["long_loan"], cur["total_assets"])
    lt_p = M.safe_div(prev["long_loan"], prev["total_assets"])
    checks["5. 杠杆下降"] = (
        1.0 if (lt_c is not None and lt_p is not None and lt_c < lt_p) else 0.0
    )

    cr_c, cr_p = M.current_ratio(cur), M.current_ratio(prev)
    checks["6. 流动比率上升"] = (
        1.0 if (cr_c is not None and cr_p is not None and cr_c > cr_p) else 0.0
    )
    sc_c, sc_p = cur["share_capital"], prev["share_capital"]
    checks["7. 未增发股份"] = (
        1.0 if (sc_c is not None and sc_p is not None and sc_c <= sc_p * 1.02) else 0.0
    )

    gm_c, gm_p = M.gross_margin(cur), M.gross_margin(prev)
    checks["8. 毛利率上升"] = (
        1.0 if (gm_c is not None and gm_p is not None and gm_c > gm_p) else 0.0
    )
    at_c, at_p = M.asset_turnover(cur), M.asset_turnover(prev)
    checks["9. 资产周转上升"] = (
        1.0 if (at_c is not None and at_p is not None and at_c > at_p) else 0.0
    )

    score = int(sum(v for v in checks.values() if v is not None))
    if score <= 3:
        verdict, detail = "异常", f"F = {score}/9，基本面多项指标同时恶化"
    elif score <= 5:
        verdict, detail = "关注", f"F = {score}/9，基本面中性偏弱"
    else:
        verdict, detail = "正常", f"F = {score}/9，基本面稳健"

    return ModelResult(
        "piotroski_f", "Piotroski F-Score", float(score), verdict, detail,
        components={k: v for k, v in checks.items()},
        reference="Piotroski (2000)，阈值 3 / 6",
    )


# ---------------------------------------------------------------- Sloan 应计
def sloan_accrual(p: YearPanel) -> ModelResult:
    a = M.accrual_ratio(p)
    if a is None:
        return ModelResult("sloan_accrual", "Sloan 应计异象", None, "无法计算", "净利润或经营现金流缺失")
    if a >= 0.20:
        verdict, detail = "异常", f"应计比率 {a:.2%}，利润与现金流严重背离"
    elif a >= 0.10:
        verdict, detail = "关注", f"应计比率 {a:.2%}，高于 10% 的经验警戒线"
    else:
        verdict, detail = "正常", f"应计比率 {a:.2%}，利润有现金流支撑"
    return ModelResult(
        "sloan_accrual", "Sloan 应计异象", round(a, 4), verdict, detail,
        components={"应计比率": round(a, 4), "净利润": p["net_profit"], "经营现金流": p["cfo"]},
        reference="Sloan (1996)，阈值 10% / 20%",
    )


# ---------------------------------------------------------------- 汇总
def run_all_models(cur: YearPanel, prev: YearPanel) -> list[ModelResult]:
    return [
        beneish_m(cur, prev),
        altman_z(cur),
        piotroski_f(cur, prev),
        sloan_accrual(cur),
    ]
