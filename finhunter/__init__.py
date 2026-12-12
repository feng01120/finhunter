"""FinHunter —— A 股财报舞弊风险扫描引擎。

三路证据融合：
1. 学术模型（Beneish M / Altman Z / Piotroski F / Sloan 应计）
2. 结构红旗（30+ 条可解释规则）
3. 勾稽与审计（报表恒等式、跨表一致性、审计意见）
"""

from .config import VERSION

__all__ = ["VERSION"]
