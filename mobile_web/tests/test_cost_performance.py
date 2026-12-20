# -*- coding: utf-8 -*-
"""
纯领域单元测试：单位等价合并、客观度 3 档划分、单归属与首屏主流冠军轮播 (`models.cost_performance`)。
"""
import unittest

from models.cost_performance import (
    TIER_PACKAGING,
    TIER_PRECISE,
    TIER_VAGUE,
    rank_products_by_cost_performance,
    resolve_unit_spec,
)


def _mk_doc(pid, price, base_unit, total_value, structure=None):
    struct = structure if structure is not None else [{"unit": base_unit, "value": total_value}]
    return {
        "platform": "pdd",
        "product_id": pid,
        "name": f"商品_{pid}",
        "activity_price": float(price),
        "format_status": "success",
        "format_activity_price": float(price),
        "format_info": {
            f"{pid}_0": {
                "price": float(price),
                "pricing_basis": {
                    "base_unit": base_unit,
                    "total_value": total_value,
                    "structure": struct,
                },
            }
        },
    }


def _rank_ids(docs):
    ranked = rank_products_by_cost_performance(
        docs,
        normalize_summary=lambda d: {"product_id": d["product_id"], "name": d.get("name", "")},
    )
    return [item["product_id"] for item in ranked]


class TestCostPerformanceUnifiedModel(unittest.TestCase):
    def test_physical_unit_conversions_and_missing_aliases(self):
        # 重量：两、公斤、lb/LB、吨、g/斤/kg 全部精确换算到同一“质量”族
        self.assertEqual(resolve_unit_spec("两", 10), (TIER_PRECISE, "质量", 500000.0))
        self.assertEqual(resolve_unit_spec("斤", 1), (TIER_PRECISE, "质量", 500000.0))
        self.assertEqual(resolve_unit_spec("公斤", 1), (TIER_PRECISE, "质量", 1000000.0))
        self.assertEqual(resolve_unit_spec("lb", 2), resolve_unit_spec("磅", 2))
        self.assertEqual(resolve_unit_spec("LB", 2), resolve_unit_spec("磅", 2))
        self.assertEqual(resolve_unit_spec("吨", 1)[2], 1000000000.0)

        # 容积：含小写 l
        self.assertEqual(resolve_unit_spec("l", 2), (TIER_PRECISE, "容积与体积", 2000.0))

        # 长度：mm/cm/m/米
        self.assertEqual(resolve_unit_spec("cm", 100), resolve_unit_spec("米", 1))
        self.assertEqual(resolve_unit_spec("m", 5), (TIER_PRECISE, "长度", 5000.0))

        # 时长：会员月卡/季卡/年卡直接按单天价格可比
        docs = [
            _mk_doc("MONTH", 25.0, "月", 1),       # 25元/30天 = 0.833元/天
            _mk_doc("YEAR", 268.0, "年", 1),       # 268元/365天 = 0.734元/天
            _mk_doc("QUARTER", 50.0, "个月", 3),   # 50元/90天 = 0.556元/天 (最划算)
        ]
        self.assertEqual(_rank_ids(docs), ["QUARTER", "YEAR", "MONTH"])

    def test_discrete_equivalences_and_draw_vs_sheet_strict_separation(self):
        # 袋/包合并、桶/碗/杯合并、粒/颗/节合并、本/册合并、台/部合并、片/贴合并
        self.assertEqual(resolve_unit_spec("袋", 24), resolve_unit_spec("包", 24))
        self.assertEqual(resolve_unit_spec("桶", 12), resolve_unit_spec("杯", 12))
        self.assertEqual(resolve_unit_spec("桶", 12), resolve_unit_spec("碗", 12))
        self.assertEqual(resolve_unit_spec("粒", 40), resolve_unit_spec("节", 40))
        self.assertEqual(resolve_unit_spec("粒", 40), resolve_unit_spec("颗", 40))
        self.assertEqual(resolve_unit_spec("本", 10), resolve_unit_spec("册", 10))
        self.assertEqual(resolve_unit_spec("台", 1), resolve_unit_spec("部", 1))
        self.assertEqual(resolve_unit_spec("片", 10), resolve_unit_spec("贴", 10))

        # 严禁将抽纸“抽”与“张”合并（防 4 层 400 张压过 100 抽）
        draw_spec = resolve_unit_spec("抽", 100)
        sheet_spec = resolve_unit_spec("张", 400)
        self.assertEqual(draw_spec[0], TIER_PRECISE)
        self.assertEqual(sheet_spec[0], TIER_PRECISE)
        self.assertNotEqual(draw_spec[1], sheet_spec[1])

    def test_single_pack_tier2_auto_demotes_to_tier3_while_tier1_singletons_stay(self):
        # 第 2 档包装单位数量 <= 1 自动降入第 3 档（如 1瓶洗发水 / 1袋大米 / 1包纸尿裤 / 1盒面膜）
        self.assertEqual(resolve_unit_spec("瓶", 1), (TIER_VAGUE, "单装:瓶", 1.0))
        self.assertEqual(resolve_unit_spec("袋", 1), (TIER_VAGUE, "单装:袋", 1.0))
        self.assertEqual(resolve_unit_spec("包", 1), (TIER_VAGUE, "单装:袋", 1.0))
        self.assertEqual(resolve_unit_spec("盒", 1), (TIER_VAGUE, "单装:盒", 1.0))

        # 数量 > 1 保留第 2 档
        self.assertEqual(resolve_unit_spec("瓶", 3), (TIER_PACKAGING, "瓶", 3.0))
        self.assertEqual(resolve_unit_spec("袋", 24), (TIER_PACKAGING, "袋", 24.0))

        # 第 1 档天生单件专属与物理单位即使数量 = 1 也绝不降档
        self.assertEqual(resolve_unit_spec("台", 1), (TIER_PRECISE, "台", 1.0))
        self.assertEqual(resolve_unit_spec("双", 1), (TIER_PRECISE, "双", 1.0))
        self.assertEqual(resolve_unit_spec("g", 1), (TIER_PRECISE, "质量", 1000.0))

    def test_single_best_unit_prevents_lightweight_snack_stealing_bag_champion(self):
        # 35g*30包干脆面(27元) 底层单位是 g（38.9g/元，重量组垫底），不得跨去“袋/包”组抢正餐 24袋方便面的冠军
        docs = [
            _mk_doc("G1", 20.0, "g", 2000, [{"unit": "袋", "value": 20}, {"unit": "g", "value": 100}]),  # 100 g/元
            _mk_doc("G2", 20.0, "g", 1600, [{"unit": "袋", "value": 16}, {"unit": "g", "value": 100}]),  # 80 g/元
            _mk_doc("SNACK", 27.0, "g", 1050, [{"unit": "包", "value": 30}, {"unit": "g", "value": 35}]),  # 38.9 g/元
            _mk_doc("BAG_24", 18.7, "袋", 24, [{"unit": "箱", "value": 1}, {"unit": "袋", "value": 24}]),  # 0.78元/袋
            _mk_doc("PACK_24", 23.75, "包", 24),  # 0.99元/包（与袋合并后排 BAG_24 之后）
            _mk_doc("BAG_10", 15.0, "袋", 10),    # 1.50元/袋
        ]
        ids = _rank_ids(docs)
        # 第 1 轮：重量冠军 G1 -> 袋/包冠军 BAG_24（SNACK 不能冒充袋组冠军）
        self.assertEqual(ids[:2], ["G1", "BAG_24"])
        # 袋/包组内 0.78元/袋 > 0.99元/包 > 1.50元/袋
        bag_order = [pid for pid in ids if pid in ("BAG_24", "PACK_24", "BAG_10")]
        self.assertEqual(bag_order, ["BAG_24", "PACK_24", "BAG_10"])
        # 全部商品无重复无遗漏
        self.assertEqual(len(ids), len(docs))
        self.assertEqual(set(ids), {d["product_id"] for d in docs})

    def test_instant_noodle_realistic_ranking_champions_in_first_screen_and_boxes_demoted(self):
        # 模拟真实“方便面”搜索：
        # - 第 1 档重量组：10 件（主流）
        # - 第 2 档袋/包组：6 件（主流，含 24袋 18.7元 冠军）
        # - 第 2 档桶/杯组：4 件（主流）
        # - 第 2 档孤品盒组：1 件（零星，不进首屏第 1 轮）
        # - 第 3 档模糊 1箱：12 件（全排在清晰可比区 21 件之后）
        # - 未清洗兜底：1 件（排在最末尾）
        docs = []
        for i in range(1, 11):
            docs.append(_mk_doc(f"W{i}", 10.0 + i, "g", 1000))  # W1 最便宜
        docs.append(_mk_doc("TARGET_24BAG", 18.7, "袋", 24, [{"unit": "箱", "value": 1}, {"unit": "袋", "value": 24}]))
        for i in range(2, 7):
            docs.append(_mk_doc(f"BAG{i}", 20.0 + i * 2, "包", 24))
        for i in range(1, 5):
            docs.append(_mk_doc(f"CUP{i}", 15.0 + i * 3, "桶" if i % 2 else "杯", 12))
        docs.append(_mk_doc("MINOR_BOX4", 12.0, "盒", 4))  # 1/21 = 4.7% 但 count=1 < 3 -> 零星
        for i in range(1, 13):
            docs.append(_mk_doc(f"VAGUE_BOX{i}", 8.0 + i * 0.5, "箱", 1))
        docs.append({
            "platform": "pdd", "product_id": "UNFMT_TAIL", "name": "未清洗商品",
            "activity_price": 1.0,
        })

        ids = _rank_ids(docs)
        self.assertEqual(len(ids), len(docs))
        self.assertEqual(len(set(ids)), len(docs))

        # 首屏第 1 轮：重量冠军 W1 -> 袋/包冠军 TARGET_24BAG -> 桶/杯冠军 CUP1
        self.assertEqual(ids[:3], ["W1", "TARGET_24BAG", "CUP1"])
        # 零星单位 MINOR_BOX4 不得抢占首屏前 4 格
        self.assertNotIn("MINOR_BOX4", ids[:4])
        # 第 2 轮重量组优先出 W2, W3, W4（配额 3）
        self.assertEqual(ids[3:6], ["W2", "W3", "W4"])

        # 全部 21 件清晰可比商品（1~2 档）必须全部排在 12 件模糊“1箱”（3 档）之前
        clear_ids = {f"W{i}" for i in range(1, 11)} | {"TARGET_24BAG", "MINOR_BOX4"} | {f"BAG{i}" for i in range(2, 7)} | {f"CUP{i}" for i in range(1, 5)}
        vague_ids = {f"VAGUE_BOX{i}" for i in range(1, 13)}
        self.assertEqual(set(ids[:21]), clear_ids)
        self.assertEqual(set(ids[21:33]), vague_ids)
        self.assertEqual(ids[21], "VAGUE_BOX1")  # 模糊组内仍按单价从低到高
        self.assertEqual(ids[-1], "UNFMT_TAIL")  # 未清洗永远垫底

    def test_pure_tier3_category_surfaces_cleanly_without_empty_results(self):
        # 模拟“羽绒服”：全部是 1件 / 1个（纯第 3 档），前段为空时后段自动顶上，按价格升序
        docs = [
            _mk_doc("COAT_300", 300.0, "件", 1),
            _mk_doc("COAT_150", 150.0, "件", 1),
            _mk_doc("COAT_200", 200.0, "个", 1),
        ]
        self.assertEqual(_rank_ids(docs), ["COAT_150", "COAT_200", "COAT_300"])

    def test_small_result_fallback_shows_all_clear_unit_champions(self):
        # 当有效商品极少、没有任何单位 >= 3 件时，全量视为主流，首轮各出第 1 名
        docs = [
            _mk_doc("W1", 10.0, "g", 500),
            _mk_doc("W2", 20.0, "g", 500),
            _mk_doc("B1", 10.0, "袋", 10),
            _mk_doc("B2", 20.0, "包", 10),
        ]
        self.assertEqual(_rank_ids(docs), ["W1", "B1", "W2", "B2"])

    def test_multi_sku_prefers_higher_objectivity_tier_over_vague_tier(self):
        doc = {
            "platform": "pdd",
            "product_id": "MULTI",
            "name": "多规格商品",
            "activity_price": 20.0,
            "format_status": "success",
            "format_activity_price": 20.0,
            "format_info": {
                "SKU_VAGUE": {
                    "price": 20.0,
                    "pricing_basis": {"base_unit": "箱", "total_value": 1, "structure": [{"unit": "箱", "value": 1}]},
                },
                "SKU_PRECISE": {
                    "price": 20.0,
                    "pricing_basis": {"base_unit": "g", "total_value": 1000, "structure": [{"unit": "g", "value": 1000}]},
                },
            },
        }
        vague_peer = _mk_doc("ONLY_VAGUE", 10.0, "箱", 1)
        # MULTI 选择了精准的 SKU_PRECISE（第 1 档），因此排在更便宜但模糊的 ONLY_VAGUE（第 3 档）前面
        self.assertEqual(_rank_ids([vague_peer, doc]), ["MULTI", "ONLY_VAGUE"])


if __name__ == "__main__":
    unittest.main()
