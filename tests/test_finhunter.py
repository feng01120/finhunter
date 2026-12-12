"""单元测试：不联网，全部基于手工构造的财务快照。

覆盖四个层面：
1. 指标计算的边界（除零、负基期、缺科目）；
2. 学术模型的分项与阈值（含 M-Score 的中性解）；
3. 规则引擎的关键判定，尤其是"标准无保留意见"不能被误判；
4. 融合引擎的分数边界与分级。
"""

from __future__ import annotations

import os
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from finhunter import config

# 仓库不含抓取数据（data/cache 被 .gitignore 排除，约 30MB）。
# 少数测试断言的是"真实抓取结果"里的数值（公告覆盖率、信号审计条数、快照雷达分），
# 本地开发有缓存所以一直绿，CI 的干净克隆只能拿到 0 或 None——那不是代码坏了。
# 与其让 CI 红一片去掩盖别的问题，不如显式跳过并写明原因。
CACHE_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                         "data", "cache")
_HAS_CACHE = bool(os.path.isdir(CACHE_DIR)
                  and any(f.startswith("ann_") for f in os.listdir(CACHE_DIR)))
needs_cache = unittest.skipUnless(_HAS_CACHE, "需要本地 data/cache 抓取缓存（仓库不含数据）")
from finhunter import export
from finhunter import metrics as M
from finhunter import stats
from finhunter import watch as watch_mod
from finhunter.engine import assess_confidence, score_year
from finhunter.industry import IndustryBench
from finhunter.industry_rules import evaluate_industry
from finhunter.report import contributions, fmt_comp
from finhunter.models import altman_z, beneish_m, piotroski_f, sloan_accrual
from finhunter.normalize import YearPanel, build_panels, to_num
from finhunter.rules import r_opinion


def make_panel(year=2020, **over) -> YearPanel:
    base = {
        "total_assets": 1000.0, "total_liab": 400.0, "total_equity": 600.0,
        "parent_equity": 600.0, "minority_equity": 0.0,
        "cash": 100.0, "ar": 50.0, "inventory": 100.0,
        "current_assets": 400.0, "current_liab": 200.0,
        "noncurrent_assets": 600.0, "noncurrent_liab": 200.0,
        "fixed_asset": 300.0, "cip": 0.0, "goodwill": 0.0, "intangible": 0.0,
        "short_loan": 50.0, "long_loan": 100.0, "bond_payable": 0.0,
        "noncurrent_liab_1y": 0.0, "short_fin_payable": 0.0, "lease_liab": 0.0,
        "other_rece": 0.0, "other_payable": 0.0, "prepayment": 0.0,
        "accounts_payable": 100.0, "surplus_reserve": 50.0, "unassign_profit": 350.0,
        "share_capital": 100.0, "capital_reserve": 100.0,
        "contract_liab": 0.0, "advance_receivables": 0.0, "develop_expense": 0.0,
        "revenue": 500.0, "oper_revenue": 500.0, "cost": 300.0, "total_cost": 400.0,
        "sale_exp": 30.0, "manage_exp": 30.0, "finance_exp": 5.0, "rd_exp": 10.0,
        "operate_profit": 100.0, "total_profit": 100.0, "income_tax": 20.0,
        "net_profit": 80.0, "parent_net_profit": 80.0, "deduct_parent_np": 78.0,
        "minority_interest": 0.0, "interest_income": 3.0, "interest_expense": 5.0,
        "invest_income": 0.0, "fairvalue_change": 0.0, "other_income": 0.0,
        "asset_impair": 0.0, "credit_impair": 0.0,
        "cfo": 90.0, "cfi": -50.0, "cff": -20.0, "sales_cash": 520.0,
        "depreciation": 30.0, "ia_amortize": 0.0, "lpe_amortize": 0.0,
        "net_profit_cf": 80.0,
    }
    base.update(over)
    return YearPanel(year=year, code="000001", name="测试公司", data=base,
                     opinion="标准无保留意见")


class TestMetrics(unittest.TestCase):
    def test_safe_div_edge_cases(self):
        self.assertIsNone(M.safe_div(1, 0))
        self.assertIsNone(M.safe_div(None, 2))
        self.assertEqual(M.safe_div(10, 4), 2.5)

    def test_growth_negative_base(self):
        self.assertIsNone(M.growth(100, -50))   # 基期为负无经济意义
        self.assertAlmostEqual(M.growth(150, 100), 0.5)

    def test_accrual(self):
        p = make_panel(net_profit=100.0, cfo=40.0, total_assets=1000.0)
        self.assertAlmostEqual(M.accrual_ratio(p), 0.06)

    def test_interest_bearing_debt(self):
        p = make_panel()
        self.assertEqual(M.interest_bearing_debt(p), 150.0)

    def test_to_num(self):
        self.assertIsNone(to_num("--"))
        self.assertEqual(to_num("1,234.5"), 1234.5)


class TestBeneish(unittest.TestCase):
    def test_neutral_solution(self):
        """所有指数取中性值 1 时，M = -4.84 + Σ系数 + 4.679×TATA。
        本例 TATA = (80-90)/1000 = -0.01，故 M = -2.48 - 0.0468 = -2.5268。"""
        p = make_panel()
        r = beneish_m(p, make_panel(year=2019))
        self.assertAlmostEqual(r.value, -2.5268, places=3)
        self.assertEqual(r.verdict, "正常")
        self.assertEqual(r.imputed, [])  # 本例所有变量均可计算

    def test_high_accrual_raises_score(self):
        p = make_panel(net_profit=300.0, cfo=90.0)  # TATA = 0.21
        r = beneish_m(p, make_panel(year=2019))
        self.assertGreater(r.value, -1.78)
        self.assertEqual(r.verdict, "异常")

    def test_missing_depreciation_is_imputed(self):
        p = make_panel(depreciation=None)
        r = beneish_m(p, make_panel(year=2019, depreciation=None))
        self.assertIn("DEPI 折旧指数", r.imputed)


class TestAltman(unittest.TestCase):
    def test_healthy_company(self):
        p = make_panel(revenue=800.0, cost=500.0, total_profit=200.0,
                       current_assets=500.0, current_liab=150.0)
        r = altman_z(p)
        # X1=0.35 X2=0.4 X3=0.205 X4=1.5 X5=0.8
        expect = 1.2 * 0.35 + 1.4 * 0.4 + 3.3 * 0.205 + 0.6 * 1.5 + 1.0 * 0.8
        self.assertAlmostEqual(r.value, round(expect, 4), places=3)
        self.assertEqual(r.verdict, "正常")

    def test_grey_zone(self):
        # 默认快照：Z = 2.5465，落在 1.81~2.99 的灰色区
        self.assertEqual(altman_z(make_panel()).verdict, "关注")

    def test_distress(self):
        p = make_panel(total_liab=900.0, total_equity=100.0, parent_equity=100.0,
                       current_assets=150.0, net_profit=-50.0, total_profit=-60.0,
                       unassign_profit=-100.0, surplus_reserve=0.0)
        r = altman_z(p)
        self.assertEqual(r.verdict, "异常")


class TestPiotroski(unittest.TestCase):
    def test_all_nine_pass(self):
        cur = make_panel(
            net_profit=100.0, cfo=120.0, parent_net_profit=100.0,
            long_loan=80.0, current_assets=450.0, share_capital=100.0,
            revenue=600.0, cost=330.0,
        )
        prev = make_panel(net_profit=60.0, cfo=50.0, long_loan=120.0,
                          current_assets=380.0, revenue=500.0, cost=300.0)
        r = piotroski_f(cur, prev)
        self.assertEqual(r.value, 9.0)
        self.assertEqual(r.verdict, "正常")

    def test_all_nine_fail(self):
        cur = make_panel(net_profit=-10.0, cfo=-20.0, long_loan=200.0,
                         current_assets=300.0, share_capital=200.0,
                         revenue=400.0, cost=320.0)
        prev = make_panel(net_profit=10.0, cfo=20.0, long_loan=100.0,
                          current_assets=400.0, revenue=500.0, cost=300.0)
        r = piotroski_f(cur, prev)
        self.assertLessEqual(r.value, 2.0)
        self.assertEqual(r.verdict, "异常")


class TestSloan(unittest.TestCase):
    def test_thresholds(self):
        # 应计比率 = (净利润 - 经营现金流) / 总资产
        self.assertEqual(sloan_accrual(make_panel(net_profit=300, cfo=90)).verdict, "异常")  # 0.21
        self.assertEqual(sloan_accrual(make_panel(net_profit=200, cfo=90)).verdict, "关注")  # 0.11
        self.assertEqual(sloan_accrual(make_panel(net_profit=80, cfo=90)).verdict, "正常")   # -0.01


class TestOpinionRule(unittest.TestCase):
    """回归测试：'标准无保留意见' 含子串 '保留'，早期版本曾因此全线误报。"""

    def test_clean_opinion_not_flagged(self):
        p = make_panel()
        p.opinion = "标准无保留意见"
        self.assertIsNone(r_opinion([p], 0))

    def test_qualified_opinion_flagged(self):
        p = make_panel()
        p.opinion = "保留意见"
        hit = r_opinion([p], 0)
        self.assertIsNotNone(hit)
        self.assertEqual(hit.weight, 15.0)

    def test_disclaimer_flagged(self):
        p = make_panel()
        p.opinion = "无法表示意见"
        self.assertIsNotNone(r_opinion([p], 0))

    def test_emphasis_is_softer(self):
        p = make_panel()
        p.opinion = "带强调事项段的无保留意见"
        hit = r_opinion([p], 0)
        self.assertIsNotNone(hit)
        self.assertEqual(hit.weight, 6.0)


class TestEngine(unittest.TestCase):
    def test_clean_company_scores_zero(self):
        ps = [make_panel(2019), make_panel(2020)]
        res = score_year(ps, 1)
        self.assertLess(res.score, 20.0)
        self.assertEqual(res.level, "低风险")

    def test_fraud_signature_scores_high(self):
        fraud = make_panel(
            cash=350.0, total_liab=600.0, short_loan=300.0, long_loan=200.0,
            ar=320.0, inventory=350.0, revenue=500.0, cost=320.0,
            net_profit=120.0, cfo=-80.0, interest_income=0.8,
            sales_cash=380.0, total_assets=1000.0,
        )
        ps = [make_panel(2019), fraud]
        res = score_year(ps, 1)
        self.assertGreater(res.score, 50.0)
        self.assertEqual(res.level, "高危")
        self.assertIn("CASH04", [h.rule_id for h in res.rule_hits])

    def test_score_bounds(self):
        ps = [make_panel(2019), make_panel(2020)]
        res = score_year(ps, 1)
        self.assertGreaterEqual(res.score, 0.0)
        self.assertLessEqual(res.score, 100.0)

    def test_missing_prev_still_works(self):
        ps = [make_panel(2020)]
        res = score_year(ps, 0)
        self.assertGreaterEqual(res.score, 0.0)
        self.assertTrue(any("上年同期" in n for n in res.notes))

    def test_restructuring_note(self):
        big = make_panel(total_assets=2000.0, total_liab=900.0)
        ps = [make_panel(2019), big]
        res = score_year(ps, 1)
        self.assertTrue(any("资产重组" in n for n in res.notes))


class TestIndustryBench(unittest.TestCase):
    def setUp(self):
        self.bench = IndustryBench(year=2020)
        self.bench.by_industry = {
            "白酒Ⅱ": {"gross_margin": [70.0, 75.0, 80.0, 85.0]},
        }
        self.bench.market = {"gross_margin": [10.0, 20.0, 30.0]}
        self.bench.industry_of = {"600519": "白酒Ⅱ"}
        self.bench.sample_size = {"白酒Ⅱ": 4}

    def test_industry_lookup(self):
        self.assertEqual(self.bench.industry("600519"), "白酒Ⅱ")
        self.assertIsNone(self.bench.industry("000001"))

    def test_median_prefers_industry(self):
        self.assertAlmostEqual(self.bench.median("白酒Ⅱ", "gross_margin"), 77.5)
        # 行业缺失时回落全市场
        self.assertAlmostEqual(self.bench.median("不存在的行业", "gross_margin"), 20.0)

    def test_percentile_extremes(self):
        self.assertAlmostEqual(self.bench.percentile("白酒Ⅱ", "gross_margin", 90.0), 100.0)
        self.assertAlmostEqual(self.bench.percentile("白酒Ⅱ", "gross_margin", 60.0), 0.0)
        # 等于样本值时取中位秩
        self.assertAlmostEqual(self.bench.percentile("白酒Ⅱ", "gross_margin", 75.0), 37.5)

    def test_percentile_missing_input(self):
        self.assertIsNone(self.bench.percentile("白酒Ⅱ", "gross_margin", None))
        self.assertIsNone(self.bench.percentile("白酒Ⅱ", "roe", 10.0))


class TestIndustryRules(unittest.TestCase):
    def _bench(self):
        b = IndustryBench(year=2020, loaded=True)
        b.by_industry = {"制造业": {
            "gross_margin": [20.0, 22.0, 24.0, 26.0, 28.0, 30.0, 32.0, 34.0],
            "net_margin": [5.0, 6.0, 7.0, 8.0, 9.0, 10.0, 11.0, 12.0],
            "ocf_to_eps": [0.8, 0.9, 1.0, 1.1, 1.2, 1.3, 1.4, 1.5],
            "rev_growth": [5.0, 6.0, 7.0, 8.0, 9.0, 10.0, 11.0, 12.0],
        }}
        b.market = b.by_industry["制造业"]
        b.industry_of = {"000001": "制造业"}
        b.sample_size = {"制造业": 8}
        return b

    def test_margin_jump_to_top_hits_ind01(self):
        prev = make_panel(2019, revenue=500.0, cost=400.0, net_profit=50.0)
        cur = make_panel(2020, revenue=500.0, cost=250.0, net_profit=120.0, cfo=120.0)
        hits = evaluate_industry(cur, prev, self._bench())
        self.assertIn("IND01", [h.rule_id for h in hits])

    def test_stable_high_margin_no_ind01(self):
        # 一直高毛利（茅台型）：无同比跳升，不应触发
        prev = make_panel(2019, revenue=500.0, cost=100.0, net_profit=200.0, cfo=200.0)
        cur = make_panel(2020, revenue=520.0, cost=104.0, net_profit=210.0, cfo=210.0)
        hits = evaluate_industry(cur, prev, self._bench())
        self.assertNotIn("IND01", [h.rule_id for h in hits])

    def test_cash_conversion_gap_hits_ind04(self):
        cur = make_panel(2020, net_profit=100.0, cfo=5.0)
        hits = evaluate_industry(cur, make_panel(2019), self._bench())
        self.assertIn("IND04", [h.rule_id for h in hits])

    def test_without_prev_still_works(self):
        hits = evaluate_industry(make_panel(2020), None, self._bench())
        self.assertNotIn("IND01", [h.rule_id for h in hits])


class TestBeneishDsriGuard(unittest.TestCase):
    def test_tiny_ar_neutralised(self):
        # 应收仅占总资产 0.02%：DSRI 按中性值处理，不能靠分母噪声抬高 M
        prev = make_panel(2019, ar=0.2, revenue=500.0)
        cur = make_panel(2020, ar=0.6, revenue=505.0)
        m = beneish_m(cur, prev)
        self.assertAlmostEqual(m.components["DSRI 应收指数"], 1.0)
        self.assertIn("DSRI", m.detail)

    def test_normal_ar_kept(self):
        prev = make_panel(2019, ar=50.0, revenue=500.0)
        cur = make_panel(2020, ar=80.0, revenue=510.0)
        m = beneish_m(cur, prev)
        self.assertAlmostEqual(m.components["DSRI 应收指数"], 80 / 510 / (50 / 500), places=3)


class TestReportFormatting(unittest.TestCase):
    def test_fmt_comp_amount(self):
        self.assertEqual(fmt_comp("净利润", 2143556370.02), "21.44 亿元")
        self.assertEqual(fmt_comp("净利润", 5.0), "5.000")

    def test_fmt_comp_ratio_and_bool(self):
        self.assertEqual(fmt_comp("应计比率", 0.107), "10.70%")
        self.assertEqual(fmt_comp("CFO>0", 0), "未通过")
        self.assertEqual(fmt_comp("CFO>0", 1), "通过")
        self.assertEqual(fmt_comp("某项", None), "—")
        self.assertEqual(fmt_comp("某项", "现成字符串"), "现成字符串")

    def test_contributions_sum_matches_layers(self):
        # 结构层原始命中显然超过 40 分，折算后必须正好等于分层得分
        fraud = make_panel(
            cash=350.0, total_liab=600.0, short_loan=300.0, long_loan=200.0,
            ar=320.0, inventory=350.0, revenue=500.0, cost=320.0,
            net_profit=120.0, cfo=-80.0, interest_income=0.8,
            sales_cash=380.0, total_assets=1000.0,
        )
        res = score_year([make_panel(2019), fraud], 1)
        items = contributions(res)
        struct_sum = sum(i["pts"] for i in items if i["layer"] == "structure")
        self.assertAlmostEqual(struct_sum, res.layer_scores["structure"], delta=0.15)
        self.assertLessEqual(struct_sum, config.LAYER_CAPS["structure"] + 0.01)
        model_sum = sum(i["pts"] for i in items if i["layer"] == "model")
        self.assertAlmostEqual(model_sum, res.layer_scores["model"], delta=0.15)


class TestStats(unittest.TestCase):
    def test_layer_auc_decomposition(self):
        """分层 AUC：正样本各层都高、负样本各层都低时，每一层都应是 1.0。"""
        from types import SimpleNamespace

        def rec(model, struct, artic, fraud):
            ns = SimpleNamespace(layer_scores={"model": model, "structure": struct,
                                               "articulation": artic})
            return SimpleNamespace(score=model + struct + artic, is_fraud=fraud, res=ns)

        records = [rec(30, 40, 10, True), rec(25, 35, 10, True),
                   rec(5, 0, 0, False), rec(10, 5, 0, False)]
        rows = stats.layer_auc(records)
        names = [r["name"] for r in rows]
        self.assertEqual(names[0], "完整分数")
        self.assertIn("结构 + 勾稽", names)
        for row in rows:
            self.assertAlmostEqual(row["auc"], 1.0, places=4)

    def test_layer_auc_needs_both_classes(self):
        self.assertEqual(stats.layer_auc([]), [])

    def test_bootstrap_reproducible(self):
        pos, neg = [75, 60, 49, 40], [5, 10, 13, 26, 35]
        a = stats.bootstrap_auc(pos, neg, n=500, seed=7)
        b = stats.bootstrap_auc(pos, neg, n=500, seed=7)
        self.assertEqual(a, b)
        self.assertLessEqual(a["lo"], a["auc"] + 1e-9)
        self.assertGreaterEqual(a["hi"], a["auc"] - 1e-9)

    def test_bootstrap_handles_empty(self):
        r = stats.bootstrap_auc([], [1, 2])
        self.assertNotEqual(r["auc"], r["auc"])  # NaN

    def test_pr_curve_zero_fp_point(self):
        pos, neg = [75, 60, 49], [5, 10, 35]
        curve = stats.pr_curve(pos, neg)
        top = curve[0]
        self.assertEqual(top["threshold"], 75)
        self.assertEqual(top["precision"], 1.0)
        self.assertAlmostEqual(top["recall"], 1 / 3, places=3)

    def test_ablated_score_matches_direct_recompute(self):
        fraud = make_panel(
            cash=350.0, total_liab=600.0, short_loan=300.0, long_loan=200.0,
            ar=320.0, inventory=350.0, revenue=500.0, cost=320.0,
            net_profit=120.0, cfo=-80.0, interest_income=0.8,
            sales_cash=380.0, total_assets=1000.0,
        )
        res = score_year([make_panel(2019), fraud], 1)
        excluded = {res.rule_hits[0].rule_id}
        expected_struct = sum(h.weight for h in res.rule_hits
                              if h.layer == "structure" and h.rule_id not in excluded)
        expected = (res.layer_scores["model"]
                    + min(expected_struct, config.LAYER_CAPS["structure"]) * res.struct_discount
                    + min(sum(h.weight for h in res.rule_hits
                              if h.layer == "articulation" and h.rule_id not in excluded),
                          config.LAYER_CAPS["articulation"]))
        self.assertAlmostEqual(stats.ablated_score(res, excluded), round(expected, 1), places=1)

    def test_lift_table_buckets_and_rates(self):
        from finhunter.backtest import CaseRecord
        recs = [CaseRecord("000001", "甲", 2020, 5, "低风险", False),
                CaseRecord("000002", "乙", 2020, 12, "低风险", True),
                CaseRecord("000003", "丙", 2020, 45, "可疑", True),
                CaseRecord("000004", "丁", 2020, 72, "高危", True),
                CaseRecord("000005", "戊", 2020, -1, "取数失败", False)]
        rows = stats.lift_table(recs)
        bands = {r["band"]: r for r in rows}
        self.assertEqual(bands["0–9"]["n"], 1)
        self.assertEqual(bands["0–9"]["fraud"], 0)
        self.assertEqual(bands["40–49"]["rate"], 1.0)
        self.assertEqual(sum(r["n"] for r in rows), 4)  # 取数失败的行不计入

    def test_threshold_stability_within_grid(self):
        pos, neg = [75, 60, 49, 40], [5, 10, 13, 26, 35]
        a = stats.threshold_stability(pos, neg, n=50, seed=3, lo=20, hi=45, step=0.5)
        b = stats.threshold_stability(pos, neg, n=50, seed=3, lo=20, hi=45, step=0.5)
        self.assertEqual(a, b)  # 固定种子可复现
        for k in ("median", "p05", "p95"):
            self.assertGreaterEqual(a[k], 20.0)
            self.assertLessEqual(a[k], 45.0)
        self.assertLessEqual(a["p05"], a["median"])
        self.assertLessEqual(a["median"], a["p95"])
        self.assertTrue(0.0 <= a["share_30_36"] <= 1.0)

    def test_weight_sensitivity_reproducible(self):
        from finhunter.backtest import CaseRecord
        recs = []
        for score, is_fraud in [(70, True), (12, False), (45, True), (8, False)]:
            res = score_year([make_panel(2019), make_panel(2020)], 1)
            res.score = score
            recs.append(CaseRecord("000001", "甲", 2020, score, "高危" if is_fraud else "低风险",
                                   is_fraud, "", [], res))
        a = stats.weight_sensitivity(recs, n=40, seed=5)
        b = stats.weight_sensitivity(recs, n=40, seed=5)
        self.assertEqual(a, b)
        self.assertLessEqual(a["p05"], a["median"])
        self.assertLessEqual(a["median"], a["p95"])
        self.assertGreaterEqual(a["worst"], 0.0)
        self.assertLessEqual(a["worst"], 1.0)

    def test_ablation_and_audit_shapes(self):
        recs = []
        for score, is_fraud, proj in [(70, True, "A"), (10, False, "B")]:
            res = score_year([make_panel(2019), make_panel(2020)], 1)
            res.score = score
            from finhunter.backtest import CaseRecord
            recs.append(CaseRecord("000001", "营收" if proj == "A" else "分部" + proj,
                                   2020, score, "高危" if is_fraud else "低风险", is_fraud, "", [], res))
        rows = stats.ablation(recs, level="category", min_hits=1)
        self.assertIsInstance(rows, list)
        audit = stats.rule_audit(recs)
        self.assertIsInstance(audit, list)
        for r in audit:
            self.assertIn("precision", r)
            self.assertEqual(r["fraud"] + r["clean"], r["total"])


class TestBaseline(unittest.TestCase):
    def test_features_reads_panel_keys(self):
        from finhunter import baseline
        cur, prev = make_panel(2020), make_panel(2019, revenue=400.0, total_assets=800.0)
        f = baseline.features(cur, prev)
        self.assertEqual(set(f), set(baseline.FEATURES))
        self.assertAlmostEqual(f["accrual"], (80.0 - 90.0) / 1000.0, places=6)
        self.assertAlmostEqual(f["leverage"], 0.4, places=6)
        self.assertAlmostEqual(f["asset_growth"], 0.25, places=6)
        self.assertIsNone(baseline.features(cur)["rev_growth"])  # 无上年 → 缺同比

    def test_transform_uses_training_median_for_missing(self):
        from finhunter import baseline
        train = [{"y": 0, **{k: 0.0 for k in baseline.FEATURES}},
                 {"y": 0, **{k: 2.0 for k in baseline.FEATURES}}]
        X, feats, params = baseline._prepare(train)
        self.assertEqual(len(X), 2)
        test_row = {k: None for k in baseline.FEATURES}
        v = baseline._transform(test_row, feats, params)
        # 缺失值用训练集中位数（1.0，即均值）填补，标准化后应为 0
        for x in v:
            self.assertAlmostEqual(x, 0.0, places=6)

    def test_loo_separable_data_has_perfect_auc(self):
        from finhunter import baseline
        rows = []
        for i in range(6):
            rows.append({"y": 1, **{k: 5.0 + i for k in baseline.FEATURES}})
            rows.append({"y": 0, **{k: -5.0 - i for k in baseline.FEATURES}})
        rep = baseline.report(rows)
        self.assertEqual(rep["loo_auc"], 1.0)
        self.assertEqual(rep["insample_auc"], 1.0)
        self.assertGreater(rep["mean_fraud_prob"], rep["mean_clean_prob"])


class TestReportRender(unittest.TestCase):
    """渲染层的守卫：坏数据不能变成 'None'、'nan' 或空表格出现在用户眼前。"""

    def _res(self):
        from finhunter.report import render
        ps = [make_panel(2019), make_panel(2020, cash=350.0, short_loan=300.0, long_loan=200.0,
                                          ar=320.0, inventory=350.0, net_profit=120.0, cfo=-80.0)]
        res = score_year(ps, 1)
        return res, ps, render

    def test_report_has_no_raw_none_or_nan(self):
        res, ps, render = self._res()
        html = render(res, ps)
        for bad in (">None<", "None 亿", ">nan<", "nan%", ">NaN<"):
            self.assertNotIn(bad, html)
        for must in ("结论可信度", "评分构成", "红旗规则", config.VERSION):
            self.assertIn(must, html)

    def test_leaderboard_and_watch_render(self):
        from finhunter.report import render_leaderboard, render_watch
        res, _ps, _ = self._res()
        board = render_leaderboard([res])
        self.assertIn(res.name, board)
        self.assertIn("可信度", board)
        self.assertIn("高危", board)  # 等级分布摘要
        self.assertIn("点表头可排序", board)
        watch_html = render_watch([{
            "code": res.code, "name": res.name, "year": res.year, "score": res.score,
            "level": res.level, "prev_score": res.score - 5, "delta": 5.0,
            "added": ["测试红旗"], "removed": [], "is_new": False, "note": "结构层已封顶",
        }])
        self.assertIn("测试红旗", watch_html)
        self.assertIn("结构层已封顶", watch_html)

    def test_trend_page(self):
        from finhunter.report import render_trend
        rows = [
            {"year": 2016, "score": 14.8, "level": "低风险", "color": "#27ae60",
             "confidence": "高", "has_bench": True,
             "hits": [{"id": "REV04", "name": "净利润长期无现金流支撑", "weight": 8}]},
            {"year": 2017, "score": 75.0, "level": "高危", "color": "#c0392b",
             "confidence": "中", "has_bench": False, "hits": []},
        ]
        html = render_trend("600518", "康美药业", rows)
        for must in ("康美药业", "2016", "2017", "75", "首次越过可疑线在 2017 年",
                     "最高 75 分", config.VERSION):
            self.assertIn(must, html)
        # 缺基准的年度必须在可信度列体现，不能静默混口径
        self.assertIn("（无基准）", html)
        for bad in (">None<", "None 分", "nan%"):
            self.assertNotIn(bad, html)
        # 柱子数量应与年度数一致（每根柱子一个 rect，另有网格线不含 rect）
        self.assertEqual(html.count("<rect "), 2)

    def test_trend_requires_rows(self):
        from finhunter.report import render_trend
        with self.assertRaises(ValueError):
            render_trend("600518", "康美药业", [])


class TestRuleMeta(unittest.TestCase):
    def test_every_rule_has_note_and_unique_id(self):
        from finhunter import rules as R
        from finhunter.industry_rules import INDUSTRY_RULE_META
        ids = [r.rule_id for r in R.RULES]
        self.assertEqual(len(ids), len(set(ids)))
        for r in R.RULES:
            self.assertIn(r.rule_id, R.RULE_NOTES, f"{r.rule_id} 缺少一句话理由")
        self.assertEqual(len(ids) + len(INDUSTRY_RULE_META), 34)
        self.assertEqual({m[0] for m in INDUSTRY_RULE_META}, {"IND01", "IND02", "IND03", "IND04"})
        for _rid, name, w in INDUSTRY_RULE_META:
            self.assertTrue(name and w > 0)


class TestWatch(unittest.TestCase):
    def test_load_codes_skips_header(self):
        import tempfile
        with tempfile.NamedTemporaryFile("w", suffix=".csv", delete=False,
                                         encoding="utf-8") as f:
            f.write("代码,名称\n600518,康美药业\n600519\n")
            path = f.name
        try:
            codes = watch_mod.load_codes(path)
        finally:
            os.unlink(path)
        self.assertEqual(codes, [("600518", "康美药业"), ("600519", "")])

    def test_diff_detects_new_and_rising(self):
        res = score_year([make_panel(2019), make_panel(2020)], 1)
        old = {"000001": {"year": res.year, "score": res.score - 12.0, "rules": []}}
        rows = watch_mod.diff(old, [res])
        self.assertEqual(len(rows), 1)
        self.assertFalse(rows[0]["is_new"])
        self.assertAlmostEqual(rows[0]["delta"], 12.0, places=1)
        rows2 = watch_mod.diff({}, [res])
        self.assertTrue(rows2[0]["is_new"])

    def test_state_roundtrip(self):
        import tempfile
        res = score_year([make_panel(2019), make_panel(2020)], 1)
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "s.json")
            watch_mod.save_state(p, [res])
            st = watch_mod.load_state(p)
        self.assertIn("000001", st)
        self.assertEqual(st["000001"]["score"], res.score)

    def test_year_switch_is_not_reported_as_change(self):
        """新一版年报出来后，不能把跨年分数差当成"公司变了"。"""
        res = score_year([make_panel(2019), make_panel(2020)], 1)
        old = {"000001": {"year": 2019, "score": 5.0, "rules": []}}
        rows = watch_mod.diff(old, [res])
        self.assertIsNone(rows[0]["delta"])
        self.assertTrue(rows[0]["year_changed"])
        self.assertIn("年度切换", rows[0]["note"])

    def test_failed_fetch_keeps_old_state(self):
        """本次没取到的公司应保留在快照里，否则下次会被误报为"首次纳入"。"""
        import tempfile
        res = score_year([make_panel(2019), make_panel(2020)], 1)
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "s.json")
            watch_mod.save_state(p, [res])
            watch_mod.save_state(p, [])  # 模拟本次一家都没取到
            st = watch_mod.load_state(p)
        self.assertIn("000001", st)


class TestCliEndToEnd(unittest.TestCase):
    """命令行接线测试：桩掉取数与基准，验证"命令跑完，文件真的落在磁盘上"。

    之前的测试都停在函数层，没人证明 `python -m finhunter scan` 这条链是通的。
    """

    def _panels(self):
        return [make_panel(2019),
                make_panel(2020, cash=350.0, short_loan=300.0, long_loan=200.0,
                           ar=320.0, inventory=350.0, net_profit=120.0, cfo=-80.0)]

    def test_scan_writes_html_and_json(self):
        import contextlib
        import io
        import json
        import tempfile
        from unittest import mock
        from finhunter import cli

        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(cli, "build_panels", return_value=self._panels()):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = cli.main(["--no-bench", "--cache", d, "scan", "600518", "--year", "2020",
                               "--out", d, "--json"])
            self.assertEqual(rc, 0)
            htmls = [n for n in os.listdir(d) if n.endswith("_finhunter.html")]
            jsons = [n for n in os.listdir(d) if n.endswith("_finhunter.json")]
            self.assertEqual(len(htmls), 1)
            self.assertEqual(len(jsons), 1)
            html_path = os.path.join(d, htmls[0])
            json_path = os.path.join(d, jsons[0])
            with open(html_path, encoding="utf-8") as f:
                self.assertIn("结论可信度", f.read())
            with open(json_path, encoding="utf-8") as f:
                data = json.load(f)
            self.assertEqual(data["code"], "000001")
            self.assertEqual(data["year"], 2020)
            self.assertIn("风险分", buf.getvalue())

    def test_scan_rejects_missing_year(self):
        import contextlib
        import io
        import tempfile
        from unittest import mock
        from finhunter import cli

        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(cli, "build_panels", return_value=self._panels()):
            err = io.StringIO()
            with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
                rc = cli.main(["--no-bench", "--cache", d, "scan", "600518", "--year", "1999"])
        self.assertEqual(rc, 2)
        self.assertIn("可选年份", err.getvalue())

    def test_batch_writes_csv_html_json(self):
        import contextlib
        import io
        import json
        import tempfile
        from unittest import mock
        from finhunter import cli

        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(cli, "build_panels", return_value=self._panels()):
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                rc = cli.main(["--no-bench", "--cache", d, "batch", "600518", "600519",
                               "--year", "2020", "--out", d, "--workers", "2"])
            self.assertEqual(rc, 0)
            self.assertTrue(os.path.exists(os.path.join(d, "batch_scan.csv")))
            self.assertTrue(os.path.exists(os.path.join(d, "batch_scan.html")))
            with open(os.path.join(d, "batch_scan.json"), encoding="utf-8") as f:
                data = json.load(f)
            self.assertEqual(data["count"], 2)
            self.assertEqual(len(data["results"]), 2)
            self.assertIn("not_included", data)

    def test_trend_writes_page(self):
        import contextlib
        import io
        import tempfile
        from unittest import mock
        from finhunter import cli

        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(cli, "build_panels", return_value=self._panels()):
            with contextlib.redirect_stdout(io.StringIO()):
                rc = cli.main(["--no-bench", "--cache", d, "trend", "600518", "--out", d])
            self.assertEqual(rc, 0)
            path = os.path.join(d, "600518_trend.html")
            self.assertTrue(os.path.exists(path))
            with open(path, encoding="utf-8") as f:
                html = f.read()
            self.assertIn("风险分轨迹", html)
            self.assertIn("2019", html)
            self.assertIn("2020", html)

    def test_watch_dry_run_keeps_state(self):
        import contextlib
        import io
        import tempfile
        from unittest import mock
        from finhunter import cli

        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(cli, "build_panels", return_value=self._panels()):
            csv_path = os.path.join(d, "list.csv")
            with open(csv_path, "w", encoding="utf-8") as f:
                f.write("600518,康美药业\n")
            state = os.path.join(d, "state.json")
            out = os.path.join(d, "out")
            with contextlib.redirect_stdout(io.StringIO()):
                rc = cli.main(["--no-bench", "--cache", d, "watch", "--file", csv_path,
                               "--state", state, "--year", "2020", "--out", out, "--dry-run"])
            self.assertEqual(rc, 0)
            self.assertTrue(os.path.exists(os.path.join(out, "watch.html")))
            self.assertFalse(os.path.exists(state), "--dry-run 不应写快照")


class TestFinancialIndustry(unittest.TestCase):
    def test_bank_and_broker_are_financial(self):
        from finhunter.industry import is_financial_industry
        self.assertTrue(is_financial_industry("银行Ⅱ"))
        self.assertTrue(is_financial_industry("证券Ⅱ"))
        self.assertTrue(is_financial_industry("保险Ⅱ"))
        self.assertFalse(is_financial_industry("通信设备"))
        self.assertFalse(is_financial_industry(None))

    def test_scan_reports_not_applicable_for_bank(self):
        """银行取不到通用报表时，应给"不适用"而不是"取数失败"。"""
        import contextlib
        import io
        import tempfile
        from unittest import mock
        from finhunter import cli
        from finhunter.datafeed import DataFeedError

        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(cli, "build_panels",
                                  side_effect=DataFeedError("返回数据为空")), \
                mock.patch.object(cli, "_industry_name", return_value="银行Ⅱ"):
            err = io.StringIO()
            with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
                rc = cli.main(["--cache", d, "scan", "601398", "--year", "2023"])
        self.assertEqual(rc, config.EXIT_NOT_APPLICABLE)
        self.assertIn("不适用", err.getvalue())


class TestDataFeed(unittest.TestCase):
    """数据层的解析与缓存。之前这一层没有测试，而历史上最严重的错误
    （把"标准无保留意见"误判为非标）虽然不是出在这里，但"取到哪一行"
    决定了后面所有结论，必须锁住。"""

    def _payload(self):
        return {"success": True, "result": {"data": [
            {"REPORT_DATE": "2022-12-31 00:00:00", "UPDATE_DATE": "2023-04-01", "SECURITY_NAME_ABBR": "测试公司",
             "TOTAL_ASSETS": 100},
            {"REPORT_DATE": "2022-12-31 00:00:00", "UPDATE_DATE": "2024-01-20", "SECURITY_NAME_ABBR": "测试公司",
             "TOTAL_ASSETS": 120},  # 更正后披露，应取这一行
            {"REPORT_DATE": "2023-06-30 00:00:00", "UPDATE_DATE": "2023-08-30", "TOTAL_ASSETS": 110},
            {"REPORT_DATE": "2021-12-31 00:00:00", "UPDATE_DATE": "2022-04-01", "TOTAL_ASSETS": 90},
        ]}}

    def test_annual_keeps_only_year_end_and_latest_update(self):
        import tempfile
        from finhunter.datafeed import DataFeed
        with tempfile.TemporaryDirectory() as d:
            feed = DataFeed(cache_dir=d)
            feed._http_json = lambda url, retries=3: self._payload()  # noqa: ARG005
            out = feed.annual("000001")
        rows = out["balance"]
        self.assertEqual([r["REPORT_DATE"][:4] for r in rows], ["2022", "2021"])  # 降序
        self.assertEqual(rows[0]["TOTAL_ASSETS"], 120)  # 同年度取 UPDATE_DATE 最新

    def test_cache_written_then_reused_offline(self):
        import tempfile
        from finhunter.datafeed import DataFeed
        with tempfile.TemporaryDirectory() as d:
            feed = DataFeed(cache_dir=d)
            feed._http_json = lambda url, retries=3: self._payload()  # noqa: ARG005
            feed.annual("000001")
            files = [n for n in os.listdir(d) if n.startswith("000001_")]
            self.assertTrue(files)

            offline = DataFeed(cache_dir=d)
            def boom(url, retries=3):  # noqa: ARG001
                raise AssertionError("有缓存时不应再发请求")
            offline._http_json = boom
            out = offline.annual("000001")
            self.assertTrue(out["balance"])

    def test_api_failure_raises(self):
        import tempfile
        from finhunter.datafeed import DataFeed, DataFeedError
        with tempfile.TemporaryDirectory() as d:
            feed = DataFeed(cache_dir=d)
            feed._http_json = lambda url, retries=3: {"success": False, "message": "无权限"}  # noqa: ARG005
            with self.assertRaises(DataFeedError):
                feed.annual("000001")


class TestBacktestMath(unittest.TestCase):
    """回测指标本身也要有测试：AUC 算错的话，前面所有结论都是空的。"""

    def _rec(self, score, fraud):
        from finhunter.backtest import CaseRecord
        return CaseRecord("000001", "测试", 2020, score, "x", fraud)

    def test_auc_perfect_and_chance(self):
        from finhunter.backtest import auc
        perfect = [self._rec(80, True), self._rec(70, True), self._rec(10, False), self._rec(5, False)]
        self.assertAlmostEqual(auc(perfect), 1.0)
        # AUC 只看正负样本的相对次序，与记录顺序无关
        self.assertAlmostEqual(auc(list(reversed(perfect))), 1.0)
        # 正样本 [80, 20] 对负样本 [50, 10]：3 胜 1 负 → 0.75
        mixed = [self._rec(80, True), self._rec(20, True), self._rec(50, False), self._rec(10, False)]
        self.assertAlmostEqual(auc(mixed), 0.75)
        # 全部同分：每一对都是平局，AUC 应为 0.5
        tied = [self._rec(50, True), self._rec(50, False)]
        self.assertAlmostEqual(auc(tied), 0.5)

    def test_confusion_counts(self):
        from finhunter.backtest import confusion
        recs = [self._rec(60, True), self._rec(35, True), self._rec(33, False), self._rec(10, False)]
        c = confusion(recs, 40)
        self.assertEqual((c["tp"], c["fn"], c["fp"], c["tn"]), (1, 1, 0, 2))
        self.assertAlmostEqual(c["recall"], 0.5)
        self.assertAlmostEqual(c["fpr"], 0.0)

    def test_failed_fetch_is_excluded(self):
        """score = -1 表示取数失败，不能混进 AUC 或混淆矩阵。"""
        from finhunter.backtest import auc, confusion
        recs = [self._rec(-1.0, True), self._rec(70, True), self._rec(10, False)]
        self.assertAlmostEqual(auc(recs), 1.0)
        self.assertEqual(confusion(recs, 32)["tp"], 1)


class TestIndustryMembers(unittest.TestCase):
    def test_members_and_match(self):
        b = IndustryBench(year=2023)
        b.industry_of = {"600519": "白酒Ⅱ", "000858": "白酒Ⅱ", "000001": "银行Ⅱ"}
        self.assertEqual(b.members("白酒Ⅱ"), ["000858", "600519"])
        self.assertEqual(b.members("不存在的行业"), [])
        self.assertEqual(b.match_industries("白酒"), ["白酒Ⅱ"])

    def test_batch_industry_requires_year(self):
        import contextlib
        import io
        import tempfile
        from finhunter import cli
        with tempfile.TemporaryDirectory() as d:
            err = io.StringIO()
            with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
                rc = cli.main(["--cache", d, "batch", "--industry", "白酒Ⅱ", "--out", d])
        self.assertEqual(rc, 2)
        self.assertIn("--year", err.getvalue())


class TestExport(unittest.TestCase):
    def test_find_browser_returns_path_or_none(self):
        b = export.find_browser()
        self.assertTrue(b is None or os.path.exists(b))


class TestConfidence(unittest.TestCase):
    def test_full_data_is_high(self):
        level, reasons = assess_confidence(make_panel(2020), True, 1.0, True, 5)
        self.assertEqual(level, "高")
        self.assertEqual(reasons, [])

    def test_missing_prev_and_bench_is_low(self):
        level, reasons = assess_confidence(make_panel(2020), False, 1.0, False, 1)
        self.assertEqual(level, "低")
        self.assertEqual(len(reasons), 3)

    def test_financial_is_flagged(self):
        p = make_panel(2020, total_assets=1e10, revenue=1e9)
        p.is_financial = True
        level, reasons = assess_confidence(p, True, 1.0, True, 5)
        self.assertIn(level, ("中", "低"))
        self.assertTrue(any("金融" in r for r in reasons))


class TestConfig(unittest.TestCase):
    def test_secucode(self):
        self.assertEqual(config.secucode("600518"), "600518.SH")
        self.assertEqual(config.secucode("000651"), "000651.SZ")
        self.assertEqual(config.secucode("300267"), "300267.SZ")
        self.assertEqual(config.secucode("430047"), "430047.BJ")

    def test_bands_monotonic(self):
        scores = [b[0] for b in config.RISK_BANDS]
        self.assertEqual(scores, sorted(scores, reverse=True))


class TestNormalize(unittest.TestCase):
    def test_build_panels_picks_annual_only(self):
        tables = {
            "balance": [
                {"REPORT_DATE": "2020-12-31 00:00:00", "TOTAL_ASSETS": "1000", "SECURITY_NAME_ABBR": "A"},
                {"REPORT_DATE": "2020-09-30 00:00:00", "TOTAL_ASSETS": "900", "SECURITY_NAME_ABBR": "A"},
            ],
            "income": [], "cashflow": [], "main": [],
        }
        panels = build_panels("000001", tables)
        self.assertEqual(len(panels), 1)
        self.assertEqual(panels[0].year, 2020)
        self.assertEqual(panels[0]["total_assets"], 1000.0)



class TestBacktestDashboard(unittest.TestCase):
    """回测仪表盘：分布泳道 + 决策曲线 + KPI，纯静态 HTML。"""

    def _summary(self):
        return {
            "auc": 0.9559, "auc_ci": [0.9073, 0.9884],
            "zero_fp_best": {"threshold": 35.8, "recall": 0.636},
            "threshold_stability": {"median": 26.5},
            "nb_best_pt10": {"threshold": 10},
            "operating_points": [
                {"threshold": 30, "recall": 0.727, "fpr": 0.039,
                 "tp": 16, "fn": 6, "fp": 2, "tn": 49},
            ],
            "decision_curve": [
                {"threshold": t, "pt": pt, "nb": 0.2 - t / 400.0,
                 "nb_all": 0.05 - t / 500.0, "gain_over_all": 0.1}
                for pt in (0.10, 0.25, 0.50, 0.75, 0.90) for t in (10, 30, 50)
            ],
        }

    def test_renders_sections(self):
        from finhunter.backtest import CaseRecord
        from finhunter.report import render_backtest
        recs = [CaseRecord("600518", "康美药业", 2017, 75.0, "高危", True),
                CaseRecord("600519", "贵州茅台", 2023, 5.0, "低风险", False)]
        html = render_backtest(self._summary(), recs)
        self.assertIn("回测仪表盘", html)
        self.assertEqual(html.count("<svg"), 2)
        self.assertIn("决策曲线", html)
        self.assertIn("72.7%", html)
        self.assertIn("0.9559", html)

    def test_empty_decision_curve_still_renders(self):
        from finhunter.report import render_backtest
        s = self._summary()
        s["decision_curve"] = []
        html = render_backtest(s, [])
        self.assertIn("回测仪表盘", html)
        self.assertEqual(html.count("<svg"), 1)  # 只剩分布图，不报错



class TestOrigin(unittest.TestCase):
    """原报口径：行名归一化、年报列筛选、字段映射与去重。"""

    SAMPLE = (
        "报表日期\t20231231\t20230630\t20221231\n"
        "单位\t元\t元\t元\n"
        "货币资金\t1,000\t500\t800\n"
        "一、营业总收入\t3,000\t1,000\t2,000\n"
        "减：所得税费用\t100\t50\t80\n"
        "五、净利润\t600\t200\t400\n"
    )

    def test_norm_label(self):
        from finhunter.origin import norm_label
        self.assertEqual(norm_label("一、营业总收入"), "营业总收入")
        self.assertEqual(norm_label("减：所得税费用"), "所得税费用")
        self.assertEqual(norm_label("其中:对联营企业的投资收益"), "对联营企业的投资收益")
        self.assertEqual(norm_label("货币资金"), "货币资金")

    def test_parse_table_only_annual(self):
        from finhunter.origin import INCOME_FIELDS, parse_table
        data = parse_table(self.SAMPLE, INCOME_FIELDS)
        self.assertEqual(sorted(data), [2022, 2023])          # 中期列 20230630 被丢掉
        self.assertEqual(data[2023]["revenue"], 3000.0)
        self.assertEqual(data[2023]["net_profit"], 600.0)
        self.assertEqual(data[2022]["income_tax"], 80.0)
        self.assertNotIn("cash", data[2023])                   # 非本表字段不串表

    def test_duplicate_label_first_wins(self):
        from finhunter.origin import parse_table
        text = "报表日期\t20231231\n固定资产净额\t100\n固定资产及清理(合计)\t999\n"
        data = parse_table(text, {"固定资产净额": "fixed_asset",
                                  "固定资产及清理(合计)": "fixed_asset"})
        self.assertEqual(data[2023]["fixed_asset"], 100.0)

    def test_empty_and_garbage_rows(self):
        from finhunter.origin import parse_table
        text = "报表日期\t20231231\n货币资金\t--\n存货\t\n"
        data = parse_table(text, {"货币资金": "cash", "存货": "inventory"})
        self.assertEqual(data, {})



class TestOriginUnitAndReport(unittest.TestCase):
    """原报：万元列折算、渲染层两张图不炸。"""

    def test_wan_unit_scaled(self):
        from finhunter.origin import parse_table
        text = ("报表日期\t20231231\n"
                "单位\t万元\n"
                "货币资金\t1,000\n")
        data = parse_table(text, {"货币资金": "cash"})
        self.assertEqual(data[2023]["cash"], 1000 * 1e4)

    def test_render_origin(self):
        from finhunter.report import render_origin
        rows = [{"code": "002450", "name": "康得新", "year": 2017, "origin": 24.0,
                 "restated": 43.0, "is_fraud": True, "rules": ["CASH01"]},
                {"code": "600519", "name": "贵州茅台", "year": 2023, "origin": 5.0,
                 "restated": 5.0, "is_fraud": False, "rules": []}]
        html = render_origin(rows, 0.93, 0.9599, 22, 11, 15)
        self.assertIn("原报口径", html)
        self.assertEqual(html.count("<svg"), 1)
        self.assertIn("+19.0", html)
        self.assertIn("11/22", html)



class TestExcludeAndPairedAuc(unittest.TestCase):
    """同规则集对比：exclude 过滤命中；配对 bootstrap 的方向与退化输入。"""

    def test_exclude_rule_lowers_score(self):
        from unittest.mock import patch

        from finhunter import engine
        from finhunter.rules import RuleHit
        ps = [make_panel(), make_panel(2021)]
        hit = RuleHit("ART04", "非标准审计意见", "勾稽关系", "articulation", 15.0, "测试")
        with patch.object(engine, "evaluate", return_value=[hit]):
            full = engine.score_year(ps, 1)
            cut = engine.score_year(ps, 1, exclude={"ART04"})
        self.assertEqual(full.score - cut.score, 15.0)
        self.assertNotIn("ART04", [h.rule_id for h in cut.rule_hits])

    def test_paired_delta_direction(self):
        from finhunter.stats import paired_auc_delta
        # a 完全分开、b 有重叠 → delta 应明显为正，区间下界 > 0
        pos_a, neg_a = [90, 88, 86, 84, 82, 80], [10, 12, 14, 16, 18, 20]
        pos_b, neg_b = [20, 18, 16, 14, 12, 10], [10, 12, 14, 16, 18, 20]
        d = paired_auc_delta(pos_a, neg_a, pos_b, neg_b, n=300)
        self.assertGreater(d["delta"], 0.2)
        self.assertGreater(d["lo"], 0)

    def test_paired_delta_bad_input(self):
        from finhunter.stats import paired_auc_delta
        d = paired_auc_delta([1, 2], [3], [1], [3], n=50)
        self.assertNotEqual(d["delta"], d["delta"])  # nan




class TestSignalLayer(unittest.TestCase):
    """公告词典与年度窗口（合并自 radar 项目）。"""

    def test_case_keyword(self):
        from finhunter.signals import classify
        hits = classify.classify("关于收到中国证监会立案告知书的公告")
        self.assertEqual([h["cat"] for h in hits], ["CASE"])

    def test_reply_dampened(self):
        from finhunter.signals import classify
        full = classify.classify("关于收到问询函的公告")[0]
        reply = classify.classify("关于问询函的回复公告")[0]
        self.assertLess(reply["weight"], full["weight"])

    def test_routine_dropped(self):
        from finhunter.signals import classify
        rows = [{"date": "2024-04-30", "title": "非经营性资金占用及其他关联资金往来情况的专项审计说明",
                 "code": "600519", "art_code": "x1"}]
        self.assertEqual(classify.classify_rows(rows), [])

    def test_year_window_boundaries(self):
        from finhunter.signals import yearly
        events = [{"date": "2016-12-31", "cat": "INQ", "weight": 14.0},
                  {"date": "2017-01-01", "cat": "INQ", "weight": 14.0},
                  {"date": "2018-04-30", "cat": "CASE", "weight": 40.0},
                  {"date": "2018-05-01", "cat": "PEN", "weight": 35.0}]
        window = yearly.events_for_year(events, 2017)
        self.assertEqual([e["date"] for e in window], ["2017-01-01", "2018-04-30"])

    def test_year_score_takes_max(self):
        from finhunter.signals import yearly
        events = [{"date": "2017-05-01", "cat": "INQ", "weight": 14.0},
                  {"date": "2017-06-01", "cat": "INQ", "weight": 7.0},
                  {"date": "2017-07-01", "cat": "CASE", "weight": 40.0}]
        score, cats = yearly.year_score(events, 2017)
        self.assertEqual(score, 54.0)
        self.assertEqual(cats["INQ"], 14.0)


class TestJointMath(unittest.TestCase):
    def test_radar_norm_cap(self):
        from finhunter import joint
        self.assertEqual(joint.radar_norm(120), 100.0)
        self.assertEqual(joint.radar_norm(30), 50.0)

    def test_combine_weights(self):
        from finhunter import joint
        self.assertAlmostEqual(joint.combine(50.0, 60.0), 70.0, places=2)

    def test_render_html_smoke(self):
        from finhunter import joint
        rows = [
            {"code": "600518", "name": "康美药业", "year": 2018, "label": "fraud",
             "fin": 50.0, "radar_raw": 78.0, "radar": 100.0, "joint": 70.0, "radar_cats": {"CASE": 40.0}},
            {"code": "600519", "name": "贵州茅台", "year": 2018, "label": "clean",
             "fin": 5.0, "radar_raw": 0.0, "radar": 0.0, "joint": 3.0, "radar_cats": {}},
        ]
        auc = {"auc": 0.96, "lo": 0.91, "hi": 0.99}
        result = {
            "rows": rows, "n": 2, "n_fraud": 1, "n_clean": 1,
            "joint_auc": auc, "fin_auc": auc, "radar_auc": auc,
            "delta": {"delta": 0.0, "lo": -0.03, "hi": 0.03},
            "both": [], "only_fin": [], "only_rad": [], "clean_only_rad": [],
            "decision": [{"mode": "fin", "name": "财报 ≥32", "tp": 1, "npos": 1, "fp": 0,
                          "nneg": 1, "recall": 1.0, "fpr": 0.0},
                         {"mode": "or@30", "name": "财报 ≥32 或 公告 ≥30", "tp": 1, "npos": 1,
                          "fp": 0, "nneg": 1, "recall": 1.0, "fpr": 0.0}],
            "weight_sensitivity": [{"w": 0.6, "auc": 0.96}],
            "weights": {"fin": 0.6, "radar": 0.4, "cap": 60.0},
        }
        html = joint.render_html(result)
        self.assertIn("双证据联合判断", html)
        self.assertIn("康美药业", html)
        self.assertIn("<svg", html)


if __name__ == "__main__":
    unittest.main(verbosity=2)


class TestReportIndex(unittest.TestCase):
    """报告索引页：把一目录的产物摆成导航面板，且不会把分数标签搞错。"""

    def test_render_groups_and_chips(self):
        from finhunter import report as R

        items = [
            {"kind": "scan", "label": "康美药业 600518", "meta": "2017 年报", "href": "600518_2017_finhunter.html",
             "mtime": "2026-12-12 10:00", "score": 75.0, "level": "高危", "color": "#c0392b"},
            {"kind": "trend", "label": "600518 轨迹", "meta": "", "href": "600518_trend.html",
             "mtime": "2026-12-12 11:00", "score": None, "level": None},
        ]
        html = R.render_index(items, "测试索引")
        self.assertIn("测试索引", html)
        self.assertIn("单家公司扫描", html)
        self.assertIn("多年轨迹", html)
        self.assertIn('href="600518_2017_finhunter.html"', html)
        self.assertIn('>75</span>', html)
        self.assertNotIn("批量榜单", html, "没有任何批量页时不该出现空分组")

    def test_render_empty(self):
        from finhunter import report as R

        html = R.render_index([])
        self.assertIn("还没有 HTML 报告", html)

    def test_cli_index_after_scan(self):
        import contextlib
        import io
        import tempfile
        from unittest import mock
        from finhunter import cli

        panels = [make_panel(2019),
                  make_panel(2020, cash=350.0, short_loan=300.0, long_loan=200.0,
                             ar=320.0, inventory=350.0, net_profit=120.0, cfo=-80.0)]
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(cli, "build_panels", return_value=panels):
            with contextlib.redirect_stdout(io.StringIO()):
                cli.main(["--no-bench", "--cache", d, "scan", "600518", "--year", "2020",
                          "--out", d, "--json"])
                rc = cli.main(["--no-bench", "--cache", d, "index", "--dir", d])
            self.assertEqual(rc, 0)
            path = os.path.join(d, "index.html")
            self.assertTrue(os.path.exists(path))
            with open(path, encoding="utf-8") as f:
                html = f.read()
            self.assertIn("单家公司扫描", html)
            self.assertIn("_finhunter.html", html)

    def test_cli_index_missing_dir(self):
        import contextlib
        import io
        from finhunter import cli

        err = io.StringIO()
        with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
            rc = cli.main(["--no-bench", "index", "--dir", "C:/definitely/not/here"])
        self.assertEqual(rc, 2)
        self.assertIn("目录不存在", err.getvalue())

    def test_classify_reads_json(self):
        import json
        import tempfile
        from finhunter import cli

        with tempfile.TemporaryDirectory() as d:
            html_path = os.path.join(d, "600519_2023_finhunter.html")
            with open(html_path, "w", encoding="utf-8") as f:
                f.write("<title>贵州茅台</title>")
            with open(os.path.join(d, "600519_2023_finhunter.json"), "w", encoding="utf-8") as f:
                json.dump({"code": "600519", "name": "贵州茅台", "year": 2023, "score": 5.0,
                           "level": "低风险", "industry": "白酒Ⅱ", "confidence": "高"},
                          f, ensure_ascii=False)
            item = cli._classify_report(html_path)
            self.assertEqual(item["kind"], "scan")
            self.assertEqual(item["score"], 5.0)
            self.assertIn("贵州茅台", item["label"])
            self.assertIn("白酒Ⅱ", item["meta"])


class TestMcStability(unittest.TestCase):
    """分数稳健性：噪声为 0 必须不动，恒等式必须被修复，分布要能对齐。"""

    def _panels(self):
        return [make_panel(2019),
                make_panel(2020, cash=350.0, short_loan=300.0, long_loan=200.0,
                           ar=320.0, inventory=350.0, net_profit=120.0, cfo=-80.0)]

    def test_zero_noise_is_identity(self):
        from finhunter import stats

        panels = self._panels()
        r = stats.mc_stability(panels, 1, None, n=20, noise=0.0)
        base = r["base"]
        self.assertAlmostEqual(r["p05"], base)
        self.assertAlmostEqual(r["p95"], base)
        self.assertEqual(r["same_band"], 1.0)

    def test_bands_sum_to_n(self):
        from finhunter import stats

        r = stats.mc_stability(self._panels(), 1, None, n=50, noise=0.03)
        self.assertEqual(sum(r["bands"].values()), 50)
        self.assertLessEqual(r["lo"], r["p50"])
        self.assertLessEqual(r["p50"], r["hi"])

    def test_seed_reproducible(self):
        from finhunter import stats

        a = stats.mc_stability(self._panels(), 1, None, n=30, noise=0.05, seed=7)
        b = stats.mc_stability(self._panels(), 1, None, n=30, noise=0.05, seed=7)
        self.assertEqual(a["p50"], b["p50"])
        self.assertEqual(a["bands"], b["bands"])

    def test_repair_identities(self):
        from finhunter import stats

        d = {"total_assets": 1000.0, "total_liab": 400.0, "total_equity": 500.0,
             "minority_equity": 30.0, "net_profit": 90.0, "parent_net_profit": 70.0,
             "net_profit_cf": 60.0, "current_assets": 300.0, "noncurrent_assets": 900.0,
             "current_liab": 200.0}
        out = stats._repair_identities(d)
        self.assertAlmostEqual(out["total_assets"], out["total_liab"] + out["total_equity"])
        self.assertAlmostEqual(out["parent_equity"], 600.0 - 30.0)
        self.assertAlmostEqual(out["minority_interest"], 20.0)
        self.assertAlmostEqual(out["net_profit_cf"], 90.0)
        self.assertAlmostEqual(out["noncurrent_assets"], 700.0)
        self.assertAlmostEqual(out["noncurrent_liab"], 200.0)

    def test_cli_stress_writes_json(self):
        import contextlib
        import io
        import json
        import tempfile
        from unittest import mock
        from finhunter import cli

        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(cli, "build_panels", return_value=self._panels()):
            out = os.path.join(d, "stress.json")
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = cli.main(["--no-bench", "--cache", d, "stress", "600518", "--year", "2020",
                               "-n", "20", "--json", out])
            self.assertEqual(rc, 0)
            self.assertIn("等级稳定", buf.getvalue())
            with open(out, encoding="utf-8") as f:
                data = json.load(f)
            self.assertEqual(data["year"], 2020)
            self.assertEqual(data["n"], 20)

class TestRobustnessInReport(unittest.TestCase):
    """稳健性胶囊：有数据才显示，颜色跟着翻转率走。"""

    def _render(self, robustness):
        from finhunter.engine import score_year
        from finhunter import report as R
        panels = [make_panel(2019),
                  make_panel(2020, cash=350.0, short_loan=300.0, long_loan=200.0,
                             ar=320.0, inventory=350.0, net_profit=120.0, cfo=-80.0)]
        res = score_year(panels, 1, None)
        return R.render(res, panels, robustness=robustness)

    def test_chip_shown(self):
        html = self._render({"same_band": 0.75, "p05": 39, "p95": 53, "noise": 0.05})
        self.assertIn("等级稳定 75%", html)
        self.assertIn("39–53", html)
        self.assertIn("#e67e22", html)

    def test_chip_absent(self):
        self.assertNotIn("等级稳定", self._render(None))

    def test_scan_stress_flag_writes_chip(self):
        import contextlib
        import io
        import tempfile
        from unittest import mock
        from finhunter import cli

        panels = [make_panel(2019),
                  make_panel(2020, cash=350.0, short_loan=300.0, long_loan=200.0,
                             ar=320.0, inventory=350.0, net_profit=120.0, cfo=-80.0)]
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(cli, "build_panels", return_value=panels):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = cli.main(["--no-bench", "--cache", d, "scan", "600518", "--year", "2020",
                               "--out", d, "--stress", "--stress-n", "20"])
            self.assertEqual(rc, 0)
            self.assertIn("稳健性", buf.getvalue())
            with open(os.path.join(d, "000001_2020_finhunter.html"), encoding="utf-8") as f:
                self.assertIn("等级稳定", f.read())

class TestCrossCheck(unittest.TestCase):
    """两源核对：解析、差异分级、口径提示。"""

    FIXTURE = (
        "报表日期\t20231231\t20221231\n"
        "单位\t元\t元\n"
        "资产总计\t1000\t900\n"
        "负债合计\t400\t300\n"
        "所有者权益(或股东权益)合计\t600\t600\n"
        "货币资金\t100\t100\n"
        "应收账款\t150\t120\n"
        "存货\t80\t80\n"
        "营业收入\t2000\t1800\n"
        "五、净利润\t120\t100\n"
        "经营活动产生的现金流量净额\t90\t80\n"
    )

    def test_parse_only_annual(self):
        from finhunter import crosscheck as C

        data = C.parse(self.FIXTURE)
        self.assertEqual(sorted(data), [2022, 2023])
        self.assertEqual(data[2023]["total_assets"], 1000.0)
        self.assertEqual(data[2023]["net_profit"], 120.0)
        self.assertEqual(data[2023]["cfo"], 90.0)

    def test_status_thresholds(self):
        from finhunter import crosscheck as C

        self.assertEqual(C.status_of(0.0), "一致")
        self.assertEqual(C.status_of(0.01), "一致")
        self.assertEqual(C.status_of(0.05), "口径差异")
        self.assertEqual(C.status_of(0.30), "显著不一致")
        self.assertEqual(C.status_of(None), "缺一侧")

    def test_compare_math(self):
        from finhunter import crosscheck as C
        from finhunter.normalize import YearPanel

        p = YearPanel(year=2023, code="000001",
                      data={"total_assets": 1000.0, "revenue": 1900.0, "cash": None})
        sina = {"total_assets": 1000.0, "revenue": 2000.0, "cash": 5.0}
        rows = {r["field"]: r for r in C.compare(p, sina)}
        self.assertEqual(rows["total_assets"]["status"], "一致")
        self.assertAlmostEqual(rows["revenue"]["diff"], 100 / 1900)
        self.assertEqual(rows["cash"]["status"], "缺一侧")

    def test_summary_counts(self):
        from finhunter import crosscheck as C

        rows = [{"diff": 0.0, "status": "一致"}, {"diff": 0.05, "status": "口径差异"},
                {"diff": 0.9, "status": "显著不一致"}, {"diff": None, "status": "缺一侧"}]
        s = C.summary(rows)
        self.assertEqual(s["consistent"], 1)
        self.assertEqual(s["caliber"], 1)
        self.assertEqual(s["mismatch"], 1)
        self.assertAlmostEqual(s["max_diff"], 0.9)

    def test_cli_verify_json(self):
        import contextlib
        import io
        import json
        import tempfile
        from unittest import mock
        from finhunter import cli, crosscheck

        panels = [make_panel(2020)]
        sina = {2020: {"total_assets": 1000.0, "revenue": 900.0}}
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(cli, "build_panels", return_value=panels), \
                mock.patch.object(crosscheck, "fetch_all", return_value=sina):
            out = os.path.join(d, "verify.json")
            with contextlib.redirect_stdout(io.StringIO()):
                rc = cli.main(["--no-bench", "--cache", d, "verify", "600518",
                               "--year", "2020", "--json", out])
            self.assertEqual(rc, 0)
            with open(out, encoding="utf-8") as f:
                data = json.load(f)
            self.assertEqual(data["code"], "600518")
            self.assertTrue(any(r["year"] == 2020 for r in data["rows"]))

class TestDecisionCurve(unittest.TestCase):
    """决策曲线：t=0 时必须等于"全部核查"，最优阈值随代价比变化。"""

    class R:
        def __init__(self, score, fraud):
            self.score = score
            self.is_fraud = fraud

    def _records(self):
        return [self.R(80, True), self.R(60, True), self.R(40, True),
                self.R(30, False), self.R(20, False), self.R(5, False)]

    def test_t0_equals_check_all(self):
        from finhunter import stats

        curve = stats.decision_curve(self._records())
        row = next(r for r in curve if r["threshold"] == 0 and r["pt"] == 0.5)
        self.assertAlmostEqual(row["nb"], row["nb_all"], places=6)
        self.assertAlmostEqual(row["gain_over_all"], 0.0, places=6)

    def test_net_benefit_math(self):
        from finhunter import stats

        recs = self._records()
        curve = stats.decision_curve(recs, thresholds=[40])
        row = next(r for r in curve if r["pt"] == 0.5)
        # TP=1 (score 80 only >= 40? also 60,40 -> 3), FP=0
        self.assertEqual(row["tp"], 3)
        self.assertEqual(row["fp"], 0)
        self.assertAlmostEqual(row["nb"], 3 / 6, places=6)

    def test_best_threshold_moves_with_cost(self):
        from finhunter import stats

        curve = stats.decision_curve(self._records())
        cheap_fp = stats.best_net_benefit(curve, 0.10)
        costly_fp = stats.best_net_benefit(curve, 0.90)
        self.assertIsNotNone(cheap_fp)
        self.assertIsNotNone(costly_fp)
        self.assertLessEqual(cheap_fp["threshold"], costly_fp["threshold"])

    def test_empty(self):
        from finhunter import stats

        self.assertEqual(stats.decision_curve([]), [])
        self.assertIsNone(stats.best_net_benefit([], 0.1))


class TestJointExternal(unittest.TestCase):
    """外样本块：清单、覆盖度、命中关系。整批只 build 一次，避免重复读缓存。"""

    @classmethod
    def setUpClass(cls):
        from finhunter import joint
        cls.r = joint.build()

    def test_external_rows_complete(self):
        ext = self.r["external"]
        self.assertEqual(ext["n"], 32)
        self.assertEqual(len(ext["rows"]), 32)
        for row in ext["rows"]:
            self.assertIn("ann_count", row)
            self.assertIn("first_case", row)
            self.assertEqual(row["label"], "fraud_ext")

    @needs_cache
    def test_coverage_flags_prelisting(self):
        from finhunter import config
        from finhunter.signals import yearly
        cache = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                             "data", "cache")
        self.assertEqual(yearly.coverage("688555", 2016, cache), 0)   # 2020 年才上市
        self.assertGreater(yearly.coverage("002781", 2016, cache), 0)
        self.assertEqual(len(config.EXTERNAL_CASES), 11)

    def test_external_hit_arithmetic(self):
        ext = self.r["external"]
        self.assertLessEqual(ext["hits"]["fin"], ext["n"])
        self.assertGreaterEqual(ext["hits"]["or"], ext["hits"]["fin"])
        self.assertLessEqual(ext["radar_cov_hits"], ext["n_covered"])
        self.assertEqual(ext["n_covered"] + ext["n_uncovered"], ext["n"])
        self.assertTrue(0.0 <= ext["joint_auc"] <= 1.0)

    def test_external_clean_control(self):
        ext = self.r["external"]
        self.assertEqual(ext["clean_n"], 40)
        self.assertEqual(len(ext["clean_rows"]), 40)
        self.assertTrue(0.0 <= ext["auc_ext"] <= 1.0)
        self.assertTrue(0.0 <= ext["clean_fpr"] <= 1.0)
        self.assertEqual(len(ext["clean_flagged"]), round(ext["clean_fpr"] * 40))

    def test_external_clean_not_in_sample(self):
        from finhunter import config
        sample = {c[0] for c in config.FRAUD_CASES} | {c[0] for c in config.CLEAN_CASES}
        for code, _name, _years in config.EXTERNAL_CLEAN_CASES:
            self.assertNotIn(code, sample)


class TestSignalsCli(unittest.TestCase):
    """signals 子命令的三个动作：清单、对账，以及缓存清单本身的自洽。"""

    def _cache(self):
        return os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                            "data", "cache")

    @needs_cache
    def test_summary_counts(self):
        from finhunter.signals import cli
        r = cli.summary(self._cache())
        self.assertGreaterEqual(r["n_companies"], 28)
        self.assertGreater(r["n_raw"], 35000)
        self.assertGreater(r["n_signals"], 0)
        for row in r["rows"]:
            self.assertLessEqual(row["signals"], row["raw"])

    @needs_cache
    def test_score_detail_matches_year_score(self):
        from finhunter.signals import cli
        d = cli.score_detail("600518", 2018, self._cache())
        self.assertAlmostEqual(d["score"], sum(d["cats"].values()), places=2)
        self.assertGreater(d["raw"], 0)
        self.assertGreater(d["score"], 0)

    def test_cache_filename_roundtrip(self):
        from finhunter.signals import cli, dictionary
        files = cli.cached_files(self._cache())
        suffix = f"_{dictionary.START}_{dictionary.END}.json"
        self.assertTrue(all(f.endswith(suffix) for f in files))
        codes = [f[len("ann_"):-len(suffix)] for f in files]
        self.assertEqual(len(codes), len(set(codes)))


class TestDossier(unittest.TestCase):
    """单公司档案：年度行、空年度剔除、渲染冒烟。"""

    @classmethod
    def setUpClass(cls):
        from finhunter import dossier
        cls.d = dossier.build("600518")

    def test_years_and_scores(self):
        rows = self.d["rows"]
        self.assertGreaterEqual(len(rows), 8)
        self.assertEqual(rows[0]["year"], 2014)
        for r in rows:
            self.assertTrue(0 <= r["fin"] <= 100)
            self.assertAlmostEqual(
                r["joint"],
                round(0.6 * r["fin"] + 0.4 * min(r["radar_raw"], 60) / 60 * 100, 2), places=2)

    def test_delisted_shell_years_dropped(self):
        from finhunter import dossier
        d = dossier.build("002450")
        self.assertLessEqual(d["rows"][-1]["year"], 2021)   # 老三板壳年度被剔除

    def test_missing_code_message(self):
        from finhunter import dossier
        with self.assertRaises(ValueError):
            dossier.build("999999")

    def test_render_smoke(self):
        from finhunter import dossier
        html = dossier.render_html(self.d)
        self.assertIn("联合档案", html)
        self.assertIn("康美药业", html)
        self.assertIn("<svg", html)
        md = dossier.render_markdown(self.d)
        self.assertIn("| 年度 | 财报分 |", md)


class TestWatchAnnouncements(unittest.TestCase):
    """监控接入公告：快照、差分、无缓存公司的表达。"""

    @needs_cache
    def test_snapshot_with_and_without_cache(self):
        from finhunter import watch
        snap = watch.announcement_snapshot([("600518", "康美"), ("999999", "无")], 2018,
                                           self._cache(), days=3650)
        self.assertIsNotNone(snap["600518"]["radar"])
        self.assertTrue(snap["600518"]["signals"])
        self.assertIsNone(snap["999999"]["radar"])
        self.assertEqual(snap["999999"]["signals"], [])

    def test_diff_new_signals(self):
        from finhunter import watch
        row = {"code": "600518", "name": "康美", "year": 2018, "score": 50.0, "level": "可疑"}
        ann = {"600518": {"radar": 78.0, "signals": [
            {"key": "k1", "date": "2026-01-01", "cat": "CASE", "label": "监管立案",
             "weight": 40.0, "title": "t1"}]}}
        old = {"_announcements": {"600518": {"radar": 60.0, "signals": []}}}
        watch._attach_ann(row, old, ann)
        self.assertEqual(row["radar"], 78.0)
        self.assertEqual(row["radar_delta"], 18.0)
        self.assertEqual(len(row["new_signals"]), 1)

    def test_render_watch_with_ann(self):
        from finhunter import report
        rows = [{"code": "600518", "name": "康美", "year": 2018, "score": 50.0,
                 "level": "可疑", "prev_score": 40.0, "delta": 10.0, "added": ["毛利率异常"],
                 "removed": [], "is_new": False, "note": "", "year_changed": False,
                 "radar": 78.0, "radar_prev": 60.0, "radar_delta": 18.0,
                 "new_signals": [{"key": "k1", "date": "2026-01-01", "cat": "CASE",
                                  "label": "监管立案", "weight": 40.0, "title": "立案调查"}],
                 "signal_count": 1}]
        html = report.render_watch(rows)
        self.assertIn("公告分", html)
        self.assertIn("监管立案", html)

    @staticmethod
    def _cache():
        return os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                            "data", "cache")


class TestSignalAudit(unittest.TestCase):
    """逐类审计与权重扫描：结构、口径、以及"不显著也要如实报"的约定。"""

    @classmethod
    def setUpClass(cls):
        from finhunter.signals import audit
        cls.cache = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                 "data", "cache")
        cls.res = audit.build(cls.cache)

    @needs_cache
    def test_audit_covers_all_cases(self):
        self.assertEqual(self.res["n_covered"], self.res["n_cases"])
        self.assertGreater(self.res["n_cases"], 100)
        self.assertEqual(len(self.res["cats"]), 13)

    def test_audit_rates_are_fractions(self):
        for row in self.res["cats"]:
            for key in ("in_pos_rate", "in_neg_rate", "ext_pos_rate", "ext_neg_rate"):
                v = row[key]
                if v is not None:
                    self.assertGreaterEqual(v, 0.0)
                    self.assertLessEqual(v, 1.0)

    def test_sweep_picks_are_within_grid(self):
        from finhunter.signals import sweep
        res = sweep.build(self.cache)
        self.assertIn("in", res["base_auc"])
        self.assertIn("ext", res["base_auc"])
        for p in res["picks"]:
            if p["change"] is None:
                continue
            self.assertIn(p["best"]["mult"], (0.0, 0.5, 1.0, 1.5, 2.0))
            # 采纳的档位不能在任一组上明显变差
            self.assertGreaterEqual(p["best"]["d_in"], -0.0005)
            self.assertGreaterEqual(p["best"]["d_ext"], -0.0005)

    def test_current_weights_match_decisions(self):
        from finhunter.signals import dictionary
        self.assertEqual(dictionary.CATEGORIES["INQ"]["weight"], 7.0)
        self.assertEqual(dictionary.CATEGORIES["DISC"]["weight"], 8.0)
        self.assertEqual(dictionary.CATEGORIES["DOWN"]["weight"], 18.0)


class TestDocsCheck(unittest.TestCase):
    """文档数字守卫：旧数字必须被抓住，当前数字必须放行。"""

    def _mk(self, tmp, line):
        os.makedirs(os.path.join(tmp, "docs"), exist_ok=True)
        with open(os.path.join(tmp, "README.md"), "w", encoding="utf-8") as f:
            f.write("| 合并（6:4，公告 60 封顶） | " + line + " | 0.936–0.996 |\n")

    def test_flags_stale_metric(self):
        import tempfile
        import sys
        sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tools"))
        import docs_check
        reports = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "reports")
        with tempfile.TemporaryDirectory() as tmp:
            self._mk(tmp, "**0.9617**")
            bad = docs_check.check(reports, root=tmp)
        self.assertEqual(len(bad), 1)
        self.assertEqual(bad[0][2], "0.9617")

    def test_accepts_current_metric(self):
        import sys
        sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tools"))
        import docs_check
        import json
        base = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        reports = os.path.join(base, "reports")
        with open(os.path.join(reports, "joint.json"), "r", encoding="utf-8") as f:
            cur = json.load(f)["joint_auc"]["auc"]
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            self._mk(tmp, f"**{cur:.4f}**")
            bad = docs_check.check(reports, root=tmp)
        self.assertEqual(bad, [])


class TestJointAuditSection(unittest.TestCase):
    """joint 报告第五节：审计结果必须真的进页面，且带口径说明。"""

    def test_section_rendered(self):
        from finhunter import joint
        from finhunter.signals import audit
        base = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        cache = os.path.join(base, "data", "cache")
        res = joint.build(cache_dir=cache, with_external=False)
        res["audit"] = audit.build(cache)
        html = joint.render_html(res)
        self.assertIn("哪一类公告在挣这个 AUC", html)
        self.assertIn("去掉该类后的公告层 AUC", html)
        self.assertIn("监管立案", html)


class TestWatchSummary(unittest.TestCase):
    """监控摘要：cron 与告警读的就是这几个数。"""

    def test_summarize_counts(self):
        from finhunter import watch
        rows = [
            {"score": 50.0, "delta": 12.0, "added": ["A", "B"], "removed": [],
             "is_new": False, "new_signals": [{"key": "k"}], "radar": 40.0},
            {"score": 80.0, "delta": -3.0, "added": [], "removed": ["C"],
             "is_new": True, "new_signals": [], "radar": None},
        ]
        s = watch.summarize(rows)
        self.assertEqual(s["n"], 2)
        self.assertEqual(s["moved_up"], 1)
        self.assertEqual(s["moved_down"], 1)
        self.assertEqual(s["new_flags"], 2)
        self.assertEqual(s["new_signals"], 1)
        self.assertEqual(s["first_seen"], 1)
        self.assertEqual(s["max_score"], 80.0)
        self.assertTrue(s["triggered"]["new_flag"])
        self.assertTrue(s["triggered"]["new_signal"])

    def test_summarize_empty(self):
        from finhunter import watch
        s = watch.summarize([])
        self.assertEqual(s["n"], 0)
        self.assertEqual(s["max_score"], 0.0)
        self.assertFalse(s["triggered"]["new_flag"])


class TestMisses(unittest.TestCase):
    """漏报解剖：只收低于操作点的造假年度，且每行都要给出缺口与缺席层。"""

    @classmethod
    def setUpClass(cls):
        from finhunter import misses
        base = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        cls.res = misses.build(os.path.join(base, "data", "cache"))
        cls.ms = misses

    def test_only_below_band(self):
        for r in self.res["rows"]:
            self.assertLess(r["score"], self.res["band"])
            self.assertGreater(r["gap"], 0)

    def test_fields_present(self):
        self.assertGreater(self.res["n_missed"], 0)
        for r in self.res["rows"]:
            self.assertIn("missing_layers", r)
            self.assertIsInstance(r["top"], list)
        self.assertTrue(self.res["missing_tally"])

    def test_markdown_mentions_band(self):
        md = self.ms.render_markdown(self.res)
        self.assertIn("漏报解剖", md)
        self.assertIn("哪一族最常缺席", md)


class TestJointBenchFlag(unittest.TestCase):
    """同业层对照：参数必须在，且 build 支持按年度提供 bench。"""

    def test_help_mentions_bench(self):
        import contextlib
        import io as _io
        from finhunter import cli
        buf = _io.StringIO()
        with contextlib.redirect_stdout(buf):
            with self.assertRaises(SystemExit):
                cli.main(["joint", "--help"])
        self.assertIn("--bench", buf.getvalue())

    def test_build_accepts_bench_factory_kwarg(self):
        import inspect
        from finhunter import joint
        sig = inspect.signature(joint.build)
        self.assertIn("bench_factory", sig.parameters)
        self.assertIsNone(sig.parameters["bench_factory"].default)


class TestDoctor(unittest.TestCase):
    """自检：结构稳定、失败能计数、markdown 能渲染。"""

    def test_run_shape(self):
        from finhunter import doctor
        result = doctor.run(verbose=False)
        self.assertEqual(len(result["checks"]), 7)
        for c in result["checks"]:
            self.assertEqual(set(c), {"name", "ok", "detail"})
        self.assertEqual(result["failures"],
                         sum(1 for c in result["checks"] if not c["ok"]))

    def test_markdown_lists_every_check(self):
        from finhunter import doctor
        result = {"version": "0.0.0", "failures": 1,
                  "checks": [{"name": "甲", "ok": True, "detail": "好"},
                             {"name": "乙", "ok": False, "detail": "坏"}]}
        md = doctor.render_markdown(result)
        self.assertIn("| 甲 | 通过 | 好 |", md)
        self.assertIn("| 乙 | 失败 | 坏 |", md)
        self.assertIn("1/2 项通过", md)


class TestPublishTool(unittest.TestCase):
    """发布工具：命令拼得对、通道排得对、sha 不对就不许说成功。"""

    def test_repo_slug_https_and_ssh(self):
        import tools.publish as P
        self.assertEqual(P.repo_slug("https://github.com/feng01120/finhunter.git"), "feng01120/finhunter")
        self.assertEqual(P.repo_slug("git@github.com:feng01120/finhunter.git"), "feng01120/finhunter")
        self.assertEqual(P.repo_slug("https://github.com/feng01120/finhunter"), "feng01120/finhunter")

    def test_https_cmd_forces_proxy_and_ascii_ca(self):
        import tools.publish as P
        ch = P.Channel("direct", "https", None, "")
        cmd = P.git_cmd(ch, "https://github.com/a/b.git", "refs/heads/main:refs/heads/main",
                        "C:\\ProgramData\\ca.crt")
        self.assertIn("http.proxy=", cmd)                     # 显式清空，防环境代理偷偷生效
        self.assertIn("http.sslCAInfo=C:/ProgramData/ca.crt", cmd)   # 反斜杠必须转正斜杠
        self.assertEqual(cmd[-3:], ["push", "https://github.com/a/b.git",
                                    "refs/heads/main:refs/heads/main"])

    def test_ssh_cmd_uses_443(self):
        import tools.publish as P
        ch = P.Channel("ssh443", "ssh", None, "")
        cmd = P.git_cmd(ch, "https://github.com/a/b.git", "refs/heads/main:refs/heads/main", None)
        self.assertIn("ssh://git@ssh.github.com:443/a/b.git", cmd)
        self.assertTrue(any("-p 443" in part for part in cmd))

    def test_rank_channels_only_live_sorted(self):
        import tools.publish as P
        rows = [{"name": "a", "ok": False, "ms": 5}, {"name": "b", "ok": True, "ms": 900},
                {"name": "c", "ok": True, "ms": 120}]
        # 能用的按延迟在前，探测失败的排最后兜底（不是直接丢掉）
        self.assertEqual([r["name"] for r in P.rank_channels(rows)], ["c", "b", "a"])

    def test_uu_detection_ignores_unrelated(self):
        import tools.publish as P
        fake = '\n"uu.exe","1","Console","1","10 K"\n"chrome.exe","2","Console","1","10 K"\n"UUGameBooster.exe","3","Console","1","10 K"\n'
        hits = P.parse_tasklist(fake)   # 纯解析，平台无关，CI 在 Linux 上也能测
        self.assertIn("uu.exe", hits)
        self.assertIn("uugamebooster.exe", hits)
        self.assertNotIn("chrome.exe", hits)

    def test_publish_falls_back_until_sha_matches(self):
        import tools.publish as P
        live = [{"name": "bad", "kind": "https", "ok": True, "ms": 10},
                {"name": "good", "kind": "ssh", "ok": True, "ms": 20}]
        with patch.object(P, "local_sha", return_value="abc123"), \
             patch.object(P, "run", side_effect=[(1, "boom"), (0, "pushed")]), \
             patch.object(P, "remote_sha", return_value="abc123"):
            ok, used = P.publish(live, "https://github.com/a/b.git", "r:r", "refs/heads/main",
                                 None, tries=1, log=lambda *a: None)
        self.assertTrue(ok)
        self.assertEqual(used, "good")

    def test_channel_gets_second_chance(self):
        import tools.publish as P
        live = [{"name": "flaky", "kind": "https", "ok": True, "ms": 10}]
        calls = []

        def fake_run(cmd, timeout=180.0):
            calls.append(cmd)
            return (1, "boom") if len(calls) == 1 else (0, "pushed")

        with patch.object(P, "local_sha", return_value="abc123"), \
             patch.object(P, "run", side_effect=fake_run), \
             patch.object(P, "time", SimpleNamespace(sleep=lambda *_: None)), \
             patch.object(P, "remote_sha", return_value="abc123"):
            ok, used = P.publish(live, "https://github.com/a/b.git", "r:r",
                                 "refs/heads/main", None, tries=2, log=lambda *a: None)
        self.assertTrue(ok)
        self.assertEqual(used, "flaky")
        self.assertEqual(len(calls), 2)      # 第一次失败、第二次成功

    def test_publish_refuses_when_remote_sha_differs(self):
        import tools.publish as P
        live = [{"name": "one", "kind": "https", "ok": True, "ms": 10}]
        with patch.object(P, "local_sha", return_value="abc123"), \
             patch.object(P, "run", return_value=(0, "pushed")), \
             patch.object(P, "remote_sha", return_value="deadbeef"):
            ok, used = P.publish(live, "https://github.com/a/b.git", "r:r", "refs/heads/main",
                                 None, log=lambda *a: None)
        self.assertFalse(ok)
        self.assertEqual(used, "")

    def test_error_is_translated_to_next_step(self):
        import tools.publish as P
        self.assertIn("公钥", P.explain("ERROR: Repository not found."))
        self.assertIn("换下一条", P.explain("SSL: UNEXPECTED_EOF_WHILE_READING"))
        self.assertEqual(P.explain("something else"), "")

    def test_check_exit_code_depends_on_any_channel(self):
        import tools.publish as P
        alive = [{"name": "direct", "kind": "https", "ok": True, "ms": 100, "detail": ""}]
        dead = [{"name": "direct", "kind": "https", "ok": False, "ms": 8000, "detail": "timeout"}]
        with patch.object(P, "probe_channel", return_value=alive[0]), \
             patch.object(P, "uu_processes", return_value=[]), \
             patch.object(P, "ca_for_git", return_value=None):
            self.assertEqual(P.main(["--check", "--remote", "https://github.com/a/b.git"]), 0)
        with patch.object(P, "probe_channel", return_value=dead[0]), \
             patch.object(P, "uu_processes", return_value=[]), \
             patch.object(P, "ca_for_git", return_value=None):
            self.assertEqual(P.main(["--check", "--remote", "https://github.com/a/b.git"]), 2)


class TestEgressProbe(unittest.TestCase):
    """出口探测：能解析 ipinfo、能判 Google 204、能把 UU 的控制端口和代理端口分开。"""

    class _Conn:
        """假 socket：__enter__/__exit__ 必须定义在类上，SimpleNamespace 不吃协议。"""

        def __init__(self, reply=b""):
            self.reply = reply

        def sendall(self, data):
            return None

        def recv(self, n):
            return self.reply

        def settimeout(self, t):
            return None

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    class _Resp:
        def __init__(self, body=b"", status=200):
            self.body, self.status = body, status

        def read(self, n=-1):
            return self.body

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def test_egress_parses_ipinfo(self):
        import tools.publish as P
        body = b'{"ip":"203.0.113.9","city":"Hong Kong","region":"HK","country":"HK","org":"AS1 Demo"}'
        with patch.object(P, "_open", return_value=self._Resp(body)):
            info = P.egress_info()
        self.assertTrue(info["ok"])
        self.assertEqual(info["ip"], "203.0.113.9")
        self.assertEqual(info["country"], "HK")

    def test_egress_reports_error_instead_of_raising(self):
        import tools.publish as P
        with patch.object(P, "_open", side_effect=OSError("boom")):
            info = P.egress_info()
        self.assertFalse(info["ok"])
        self.assertIn("boom", info["error"])

    def test_google_204_is_reachable(self):
        import tools.publish as P
        with patch.object(P, "_open", return_value=self._Resp(b"", 204)):
            ok, why = P.google_ok()
        self.assertTrue(ok)
        self.assertEqual(why, "HTTP 204")

    def test_google_000_is_not(self):
        import tools.publish as P
        with patch.object(P, "_open", return_value=self._Resp(b"", 200)):
            ok, _ = P.google_ok()
        self.assertFalse(ok)

    def test_port_kind_http_proxy(self):
        import tools.publish as P
        conn = self._Conn(b"HTTP/1.0 200 Connection established\r\n")
        with patch.object(P.socket, "create_connection", return_value=conn):
            self.assertEqual(P.port_kind(7897), "http")

    def test_port_kind_socks5_proxy(self):
        import tools.publish as P
        silent = self._Conn(b"")
        socks = self._Conn(b"\x05\x00")
        with patch.object(P.socket, "create_connection", side_effect=[silent, socks]):
            self.assertEqual(P.port_kind(1080), "socks5")

    def test_port_kind_closed(self):
        import tools.publish as P
        with patch.object(P.socket, "create_connection", side_effect=OSError("refused")):
            self.assertEqual(P.port_kind(65000), "closed")


class TestFetchMany(unittest.TestCase):
    """批量公告抓取：并发但不丢单只失败，且缓存命中时不开网络。"""

    def test_many_ok_and_failed_isolated(self):
        from finhunter.signals import fetch as F
        calls = []

        def fake(code, **kw):
            calls.append(code)
            if code == "000001":
                raise F.FetchError("模拟失败")
            return [{"date": "2020-01-01", "title": "t"}]

        old = F.fetch_announcements
        F.fetch_announcements = fake
        try:
            ok, failed = F.fetch_many(["600518", "000001", "600519"], workers=3, log=lambda *a: None)
        finally:
            F.fetch_announcements = old
        self.assertEqual(sorted(ok), ["600518", "600519"])
        self.assertEqual(len(failed), 1)
        self.assertEqual(failed[0][0], "000001")
        self.assertEqual(sorted(calls), ["000001", "600518", "600519"])

    def test_many_empty(self):
        from finhunter.signals import fetch as F
        ok, failed = F.fetch_many([], log=lambda *a: None)
        self.assertEqual((ok, failed), ({}, []))

    def test_cli_fetch_failure_exit_code(self):
        from finhunter.signals import cli as SC
        old = SC.fetch.fetch_many
        SC.fetch.fetch_many = lambda codes, **kw: ({c: [] for c in codes if c != "600518"},
                                                   [("600518", "boom")])
        try:
            rc = SC.run("fetch", ["600518", "600519"], cache_dir="data/cache")
        finally:
            SC.fetch.fetch_many = old
        self.assertEqual(rc, 1)


class TestAnnouncementLayerGuards(unittest.TestCase):
    """公告层缺失时必须失败，而不是算出一个 0.5 的 AUC 继续往下走。"""

    def test_joint_refuses_without_announcement_cache(self):
        import contextlib
        import io
        import tempfile
        from unittest import mock
        from finhunter import cli, config

        fake = {"radar_covered": 0}
        err = io.StringIO()
        with tempfile.TemporaryDirectory() as d, \
                mock.patch("finhunter.joint.build", return_value=fake), \
                contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
            rc = cli.main(["--cache", d, "joint", "--out", d])
        self.assertEqual(rc, config.EXIT_USAGE)
        self.assertIn("雷达层未生效", err.getvalue())

    def test_audit_without_cache_errors(self):
        import contextlib
        import io
        import tempfile
        from finhunter.signals import cli as S

        with tempfile.TemporaryDirectory() as d, contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(S.run("audit", [], d, out=d), 2)
            self.assertEqual(S.run("sweep", [], d, out=d), 2)

    def test_fetch_defaults_to_sample_universe(self):
        import tempfile
        from unittest import mock
        from finhunter.signals import cli as S

        seen = []

        def fake(code, **kw):
            seen.append(code)
            return [{"date": "2020-01-01", "title": "t", "code": code, "name": "n", "column": ""}]

        with tempfile.TemporaryDirectory() as d, \
                mock.patch("finhunter.signals.fetch.fetch_announcements", side_effect=fake):
            self.assertEqual(S.run("fetch", [], d), 0)
        self.assertEqual(len(seen), len(S.sample_codes()))

    def test_report_starts_with_announcement_fetch(self):
        from finhunter import cli
        steps = cli._report_steps("reports", fast=True, watch=False)
        self.assertEqual(steps[0][1][:2], ["signals", "fetch"])


class TestDoctorCacheTolerance(unittest.TestCase):
    """缓存检查不能把"干净克隆没数据"当成故障。"""

    def _run(self, files: list[str]):
        import tempfile
        from unittest import mock
        from finhunter import doctor

        d = tempfile.mkdtemp()
        try:
            for f in files:
                open(os.path.join(d, f), "w", encoding="utf-8").write("{}")
            with mock.patch.object(doctor.os.path, "join", return_value=d):
                return doctor.check_cache()
        finally:
            for f in files:
                try:
                    os.remove(os.path.join(d, f))
                except OSError:
                    pass
            os.rmdir(d)

    def test_empty_cache_passes_with_hint(self):
        r = self._run([])
        self.assertTrue(r["ok"])
        self.assertIn("尚未抓取", r["detail"])

    def test_missing_cache_dir_passes(self):
        """data/cache 整个不存在（干净克隆）也是"尚未抓取"，不是故障。"""
        from unittest import mock
        from finhunter import doctor

        ghost = os.path.join(os.path.dirname(os.path.abspath(__file__)), "no_such_cache_98765")
        with mock.patch.object(doctor.os.path, "join", return_value=ghost):
            r = doctor.check_cache()
        self.assertTrue(r["ok"])
        self.assertIn("尚未抓取", r["detail"])

    def test_partial_cache_passes_but_says_incomplete(self):
        r = self._run(["600518_balance.json"])
        self.assertTrue(r["ok"])
        self.assertIn("不完整", r["detail"])


class TestDossierPeers(unittest.TestCase):
    """同业位置：默认关、可开，页面上要真出现这一节。"""

    def test_build_signature(self):
        import inspect
        from finhunter import dossier
        sig = inspect.signature(dossier.build)
        self.assertIn("with_peers", sig.parameters)
        self.assertFalse(sig.parameters["with_peers"].default)

    def test_render_shows_peer_rows(self):
        from finhunter import dossier
        result = {"code": "000001", "name": "测试公司", "cache_dir": ".",
                  "n_timeline": 0, "has_ann": False, "timeline": [],
                  "rows": [{"year": 2018, "fin": 40.0, "level": "可疑", "radar_raw": 0.0,
                            "radar": 0.0, "joint": 24.0, "cats": {}, "ann": 0,
                            "top_rules": "—",
                            "peer": {"industry": "白酒Ⅱ", "peers": 20, "items": [
                                {"metric": "gross_margin", "label": "毛利率", "value": 70.1,
                                 "median": 55.0, "pct": 88.0}]}}]}
        html = dossier.render_html(result)
        self.assertIn("同业位置", html)
        self.assertIn("白酒Ⅱ（20 家）", html)
        self.assertIn("P88", html)


class TestDiff(unittest.TestCase):
    """年度对照：三摞结构要稳，markdown 要能读，层名要中文化。"""

    def _sample(self):
        return {"code": "600518", "name": "康美药业", "y1": 2016, "y2": 2017,
                "delta": 60.2,
                "a": {"score": 14.8, "level": "低风险", "n_hits": 1,
                      "layers": {"model": 10.0, "structure": 4.8}},
                "b": {"score": 75.0, "level": "高危", "n_hits": 9,
                      "layers": {"model": 35.0, "structure": 40.0}},
                "added": [{"id": "AST01", "name": "应收增速远超营收", "weight": 8.0,
                           "layer": "structure", "detail": "应收同比 61.29%，营收同比 -18.78%"}],
                "removed": [],
                "kept": [{"id": "CASH03", "name": "净利润长期无现金流支撑", "weight": 8.0,
                          "layer": "structure", "weight_prev": 8.0, "detail": "连续三年 OCF/NI<0.5"}],
                "layer_delta": [{"layer": "model", "from": 10.0, "to": 35.0},
                                {"layer": "structure", "from": 4.8, "to": 40.0}]}

    def test_markdown_has_three_blocks(self):
        from finhunter import diff
        md = diff.render_markdown(self._sample())
        self.assertIn("新增命中", md)
        self.assertIn("消失的命中", md)
        self.assertIn("两年都在", md)
        self.assertIn("+60.2", md)
        self.assertIn("模型层", md)

    def test_html_layer_names_translated(self):
        from finhunter import diff
        page = diff.render_html(self._sample())
        self.assertIn("结构层", page)
        self.assertNotIn(">structure<", page)
        self.assertIn("应收增速远超营收", page)


class TestStability(unittest.TestCase):
    """按年度召回：聚合口径要对，没有造假样本的年度不能混进召回表。"""

    def _rows(self):
        return [
            {"code": "A", "year": 2016, "label": "fraud", "fin": 40.0, "joint": 50.0},
            {"code": "B", "year": 2016, "label": "fraud", "fin": 10.0, "joint": 12.0},
            {"code": "C", "year": 2017, "label": "fraud_ext", "fin": 35.0, "joint": 30.0},
            {"code": "D", "year": 2016, "label": "clean", "fin": 5.0, "joint": 6.0},
            {"code": "E", "year": 2020, "label": "clean_ext", "fin": 8.0, "joint": 9.0},
        ]

    def test_build_counts(self):
        from finhunter import stability
        r = stability.build(self._rows())
        by = {y["year"]: y for y in r["years"]}
        self.assertEqual(by[2016]["fraud"], 2)
        self.assertEqual(by[2016]["hit"], 1)
        self.assertAlmostEqual(by[2016]["recall"], 0.5)
        self.assertEqual(by[2016]["clean"], 1)
        self.assertEqual(by[2017]["hit"], 1)
        self.assertEqual(by[2017]["hit_or"], 0)   # 合并 30 < 32
        self.assertIsNone(by[2020]["recall"])

    def test_render_keeps_clean_only_years_out_of_table(self):
        from finhunter import stability
        md = stability.render_markdown(stability.build(self._rows()))
        table = [ln for ln in md.splitlines() if ln.startswith("| 20")]
        self.assertEqual(len(table), 2)           # 只有 2016、2017 进表
        self.assertIn("只有规范样本的年度", md)


class TestReportCommand(unittest.TestCase):
    """全套：步骤清单固定、顺序对、--fast 真的跳过回测。"""

    def test_full_steps_shape(self):
        from finhunter.cli import _report_steps
        steps = _report_steps("reports", fast=False, watch=True)
        labels = [s[0] for s in steps]
        self.assertEqual(len(steps), 17)
        self.assertEqual(steps[-1][1][0], "index")       # 索引必须最后
        self.assertTrue(any("回测" in x for x in labels))
        self.assertTrue(any("关注名单" in x for x in labels))
        # 依赖顺序：stability 必须在 joint 之后
        self.assertLess(labels.index("双证据联合判断"), labels.index("按年度看召回"))

    def test_fast_and_nowatch(self):
        from finhunter.cli import _report_steps
        steps = _report_steps("reports", fast=True, watch=False)
        labels = [s[0] for s in steps]
        self.assertFalse(any("回测" in x for x in labels))
        self.assertFalse(any("关注名单" in x for x in labels))
        self.assertEqual(len(steps), 15)


class TestCodeHealth(unittest.TestCase):
    """代码体检必须是干净的：死代码/多余 import 一旦回来，测试当场红。"""

    @classmethod
    def setUpClass(cls):
        import importlib.util
        path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                            "tools", "code_health.py")
        spec = importlib.util.spec_from_file_location("code_health", path)
        cls.mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.mod)

    def test_no_dead_functions(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        dead = self.mod.dead_functions(self.mod.py_files(root), root)
        self.assertEqual(dead, [], f"没人调用的函数：{dead}")

    def test_no_unused_imports(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        bad = []
        for f in self.mod.py_files(root):
            bad += [(f, ln, nm) for ln, nm in self.mod.unused_imports(f)]
        self.assertEqual(bad, [], f"多余 import：{bad}")

    def test_no_cross_file_duplicates(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        dups = self.mod.find_duplicates(self.mod.py_files(root), root)
        self.assertEqual(dups, [], f"重复块：{[d['where'] for d in dups[:3]]}")


class TestCliFileErrors(unittest.TestCase):
    """名单文件写错路径时，要给人话 + 退出码 2，而不是 traceback。"""

    def test_batch_missing_file(self):
        from finhunter.cli import main
        self.assertEqual(main(["batch", "--file", "no_such_list_98765.csv"]), 2)

    def test_watch_missing_file(self):
        from finhunter.cli import main
        self.assertEqual(main(["watch", "--file", "no_such_list_98765.csv"]), 2)


class TestInvariants(unittest.TestCase):
    """把"口径只有一个来源"写成断言。

    这些东西靠 code review 记不住：阈值抄一份、退出码撞一个，都不会报错，
    只会在某天两页数字对不上时才发现。放在测试里，改坏了当场红。
    """

    def test_band_constants_match_risk_bands(self):
        from finhunter import config
        thresholds = [b[0] for b in config.RISK_BANDS]
        self.assertEqual(thresholds[:2], [config.BAND_HIGH, config.BAND_SUSPECT])
        self.assertGreater(config.BAND_HIGH, config.BAND_SUSPECT)

    def test_modules_share_one_band(self):
        from finhunter import config, joint, misses, stability
        self.assertIs(joint.BAND, config.BAND_SUSPECT)
        self.assertIs(misses.BAND, config.BAND_SUSPECT)
        self.assertIs(stability.BAND, config.BAND_SUSPECT)

    def test_no_threshold_literals_outside_config(self):
        """分数线只许写在 config 里；别处出现 32.0 / 50.0 就算漂移。"""
        import re
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        pkg = os.path.join(root, "finhunter")
        bad = []
        for dirpath, _dirs, files in os.walk(pkg):
            if "__pycache__" in dirpath:
                continue
            for f in files:
                if not f.endswith(".py") or f == "config.py":
                    continue
                path = os.path.join(dirpath, f)
                with open(path, encoding="utf-8") as fh:
                    for i, line in enumerate(fh, 1):
                        if re.search(r"\b(32\.0|50\.0)\b", line):
                            bad.append(f"{os.path.relpath(path, root)}:{i}")
        self.assertEqual(bad, [], f"分数硬编码：{bad}")

    def test_exit_codes_are_distinct(self):
        from finhunter import config
        codes = [config.EXIT_OK, config.EXIT_FAIL, config.EXIT_USAGE,
                 config.EXIT_ALERT, config.EXIT_NOT_APPLICABLE]
        self.assertEqual(len(set(codes)), 5)
        self.assertEqual(config.EXIT_OK, 0)

    def test_layer_caps_and_weights_are_normalized(self):
        from finhunter import config, joint
        self.assertAlmostEqual(sum(config.LAYER_CAPS.values()), 100.0)
        self.assertAlmostEqual(joint.FIN_WEIGHT + joint.RADAR_WEIGHT, 1.0)
        self.assertLess(joint.RADAR_ALERT, joint.BAND)


class TestPerfRegressions(unittest.TestCase):
    """性能改造与 2.29 bug 修复的守卫。"""

    ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

    def test_auc_rank_matches_bruteforce_with_ties(self):
        from finhunter import stats as st

        def brute(pos, neg):
            if not pos or not neg:
                return float("nan")
            s = 0.0
            for p in pos:
                for n in neg:
                    s += 1.0 if p > n else (0.5 if p == n else 0.0)
            return s / (len(pos) * len(neg))

        import random

        rnd = random.Random(20261212)
        for _ in range(60):
            vals = [round(rnd.uniform(0, 20), 1) for _ in range(30)]   # 一位小数，必然出并列
            pos = [v for v in vals if v % 3 < 1.5]
            neg = [v for v in vals if v % 3 >= 1.5]
            if not pos or not neg:
                continue
            self.assertAlmostEqual(st.auc_scores(pos, neg), brute(pos, neg), places=12)

    def test_auc_empty_is_nan(self):
        from finhunter import stats as st
        self.assertNotEqual(st.auc_scores([], [1.0]), st.auc_scores([], [1.0]))

    def test_jsonable_kills_nan_and_inf(self):
        from finhunter import stats as st
        out = st.jsonable({"a": float("nan"), "b": [1.0, float("inf")], "c": {"d": float("-inf")}})
        self.assertIsNone(out["a"])
        self.assertIsNone(out["b"][1])
        self.assertIsNone(out["c"]["d"])
        self.assertEqual(out["b"][0], 1.0)
        import json
        json.dumps(out, allow_nan=False)   # 不抛，说明确实是合法 JSON

    def test_diff_rejects_same_year(self):
        from finhunter import diff
        with self.assertRaises(ValueError):
            diff.build("600518", 2017, 2017)
        with self.assertRaises(ValueError):
            diff.build("600518", 2018, 2017)

    def test_industry_pickle_roundtrip(self):
        import shutil
        import tempfile
        from finhunter import industry

        tmp = tempfile.mkdtemp()
        try:
            src = os.path.join(self.ROOT, "data", "cache", "market_2017.json")
            if not os.path.exists(src):
                self.skipTest("缺少 market_2017.json")
            shutil.copy(src, os.path.join(tmp, "market_2017.json"))
            industry._BUILD_CACHE.clear()
            a = industry.build(2017, tmp)
            self.assertTrue(os.path.exists(os.path.join(tmp, "bench_2017.pkl")))
            industry._BUILD_CACHE.clear()
            b = industry.build(2017, tmp)      # 走 pickle
            self.assertEqual(a.market, b.market)
            self.assertEqual(a.sample_size, b.sample_size)
            # pickle 写坏 → 必须重建而不是抛错
            with open(os.path.join(tmp, "bench_2017.pkl"), "wb") as f:
                f.write(b"not a pickle")
            industry._BUILD_CACHE.clear()
            c = industry.build(2017, tmp)
            self.assertEqual(a.market, c.market)
        finally:
            industry._BUILD_CACHE.clear()
            shutil.rmtree(tmp, ignore_errors=True)

    def test_abbreviations_rejected(self):
        """`--n` 不能悄悄变成 `--noise`：宁可报错，也不要换个含义继续跑。"""
        import contextlib
        import io
        from finhunter import cli

        err = io.StringIO()
        with contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as ctx:
            cli.main(["stress", "600518", "--n", "5"])
        self.assertEqual(ctx.exception.code, 2)
        self.assertIn("unrecognized arguments", err.getvalue())

    def test_full_option_names_still_work(self):
        """关掉缩写不能把正常写法一起关掉。"""
        from finhunter import cli
        args = cli.build_parser().parse_args(
            ["stress", "600518", "--times", "7", "--noise", "0.05"])
        self.assertEqual(args.times, 7)
        self.assertAlmostEqual(args.noise, 0.05)

    def test_bench_tool_has_cases(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "bench_tool", os.path.join(self.ROOT, "tools", "bench.py"))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        self.assertGreaterEqual(len(mod.CASES), 8)
        names = " ".join(label for label, _ in mod.CASES)
        for want in ("scan", "backtest", "joint", "report"):
            self.assertIn(want, names)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
