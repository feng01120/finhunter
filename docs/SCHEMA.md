# JSON 输出说明

`python -m finhunter scan 600518 --year 2017 --json` 会在报告旁边生成同名 `.json`。
所有字段都是稳定契约：字段只增不改，数值保留原始精度，单位统一为元（比率除外）。

```json
{
  "code": "600518",
  "name": "康美药业",
  "year": 2017,
  "score": 75.0,
  "level": "高危",
  "confidence": "高",
  "confidence_reasons": [],
  "industry": "中药Ⅱ",
  "industry_peers": 66,
  "layer_scores": {"model": 35.0, "structure": 40.0, "articulation": 0},
  "category_scores": {"收入质量": 21.0, "存货与资产": 26.0, "利润结构": 11.0, "同业相对": 5.0},
  "struct_discount": 1.0,
  "history_years": 12,
  "data_completeness": 1.0,
  "notes": ["..."],
  "models": [
    {
      "key": "beneish_m",
      "name": "Beneish M-Score",
      "value": -1.4338,
      "verdict": "异常",
      "detail": "M = -1.43 > 阈值 -1.78，落入盈余操纵高发区间",
      "components": {"DSRI 应收指数": 1.9857, "GMI 毛利指数": 0.774},
      "imputed": []
    }
  ],
  "rules": [
    {
      "id": "REV01",
      "name": "应收账款增速远超营收",
      "category": "收入质量",
      "weight": 8.0,
      "detail": "应收账款同比 61.29%，营收同比 -18.78%，缺口 80.06%",
      "evidence": {"应收账款同比": "61.29%", "营收同比": "-18.78%"},
      "advice": "核查前五大欠款方是否为关联方、账龄结构与坏账计提比例"
    }
  ]
}
```

## 字段约定

| 字段 | 类型 | 说明 |
|---|---|---|
| `score` | float | 0–100，三层封顶后相加，已含结构层等比例折算与重组折扣 |
| `level` | str | 高危 / 可疑 / 关注 / 低风险，阈值见 `config.RISK_BANDS` |
| `confidence` | str | 高 / 中 / 低，由覆盖率、金融业、缺上年、缺基准、年报期数扣分得出 |
| `layer_scores` | object | 三层各自的**计分后**贡献，`structure` 已封顶已折扣；三项之和 = `score` |
| `category_scores` | object | 结构层按类别汇总的**原始命中**合计，未折算，用来看"哪类证据在推高分数" |
| `struct_discount` | float | 重组折扣系数，1.0 表示未打折 |
| `models[].value` | float | 模型原始值（M / Z / F / 应计比率），不是分数 |
| `models[].verdict` | str | 异常 / 关注 / 正常 / 无法计算 |
| `models[].components` | object | 模型分项，键为中文指标名（如 `DSRI 应收指数`） |
| `models[].imputed` | list | 因缺数据按中性值填补的变量名，空列表表示全部为真实计算 |
| `rules[].evidence` | object | 已格式化的证据对，键是中文指标名，值带单位，可直接展示 |
| `notes` | list | 人类可读的提示：覆盖率不足、行业缺失、填补了哪些变量等 |

## 批量输出

`batch` 会同时写三份：`batch_scan.csv`（Excel 直接打开，UTF-8 BOM）、`batch_scan.html`（榜单页）、
`batch_scan.json`（给脚本用）：

```json
{
  "generated": "2026-12-12T13:20:00",
  "year": 2017,
  "count": 8,
  "results": [ { "code": "600518", "score": 75.0, "layer_scores": {...}, "rules": [...] } ],
  "not_included": [ { "code": "601398", "reason": "不适用：银行Ⅱ（本工具不覆盖金融业报表）" } ]
}
```

`results` 里每一项与单家扫描的 JSON 字段完全一致（同一构造函数），所以消费代码可以复用。
`not_included` 把"取数失败"与"金融业不适用"分开，避免把后者当网络故障重试。

## 消费建议

- 做批量筛选时用 `batch` 的 CSV 或 JSON 而不是逐份 JSON，前者字段更少、排序已完成。
- 需要自己重算分数时，读 `rules[].weight` 与 `layer_scores`，封顶规则见 `docs/METHODOLOGY.md` 第 3.3 节。
- `score >= 32` 是"可疑"线。回测显示零误报点在 35.8 附近，两者之间是刻意留的复核缓冲带。
- 不要拿 `score` 当概率。它没有校准，只能横向比较同一批公司，或纵向比较同一家公司的不同年度。
