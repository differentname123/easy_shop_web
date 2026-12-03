# -*- coding: utf-8 -*-
"""安全门禁（SafetyGate）单元测试。"""
from __future__ import annotations

from promotion_workbench.safety_gate import check_comment_safety


def test_safe_objective_comment_passes():
    res = check_comment_safety("我上周刚凑单买过，80抽18包领完店铺隐藏券实付45块左右，算下来两块五一包。")
    assert res.passed is True
    assert res.violations == []


def test_blocks_diversion_and_obfuscated_tokens():
    for bad in [
        "想要的话可以私信我，我把方法发给你参考一下",
        "去看看我主 页和简介，上面有整理好的省钱清单",
        "搜同名公 众 号就能找到这个实付优惠价格了",
        "加 我 v.x: test123 一起拼单会更便宜一些的",
        "直接打开 https://www.shop.easyeverything.cn 查一下优惠券",
        "复制这段口令￥abc123456￥去打开就行啦",
    ]:
        res = check_comment_safety(bad)
        assert res.passed is False, f"应拦截违规引流句: {bad}"
        assert res.violations


def test_blocks_compliance_and_hype_terms():
    for bad in [
        "通过这个买还能再返现三块钱，直接提现秒到账",
        "今天有神车放出来了，大家抓紧时间上车别错过",
        "这个价格绝对全网最低了，不需要犹豫直接闭眼入",
        "今天只有 5 亓就能拿下一整箱，超级划算！！！",
    ]:
        res = check_comment_safety(bad)
        assert res.passed is False, f"应拦截违规/黑话/营销句: {bad}"


def test_blocks_too_short_or_too_long():
    assert check_comment_safety("太贵了").passed is False
    assert check_comment_safety("好" * 200).passed is False
