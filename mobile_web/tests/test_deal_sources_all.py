# -*- coding: utf-8 -*-
"""
全新线报采集插件体系 (`services.deal_sources`) 全量离线回归测试。
================================================================================
覆盖范围（100% 离线 Mock HTTP / 无真实网络或 MongoDB）：
1. 29 频道 / 13 站点声明式配置中心与注册表一致性；
2. HTTP 会话隔离工厂 (`direct` vs `proxy`, `close_connection`) 与瞬断重试；
3. 统一门禁 (`filters`)、HTML 平衡标签解析 (`parsing`)、相对时间解析；
4. 全部 12 个采集插件类 (`XuandanSource`, `Tuan0818Source`, `MZzzdmSource`,
   `TelegramChannelSource`, `IthomeLapinSource`, `KieesSource`, `NiuzaSource`,
   `ZdzdmSource`, `BaicaioSource`, `TehuicaicaiSource`, `GuangdiuSource`, `HaodankuSource`,
   `LanpixiaSource`)；
5. `deal_pipeline.run_fetch_stage` 会话关闭、策略时间覆盖、全量失效触发条件与失败记账。
================================================================================
"""
from __future__ import annotations

import datetime
import json
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import requests

from models.product import SOURCE_SITE_NAMES
from repositories.deal_raw_pool_repo import parse_publish_time_epoch
from services import deal_pipeline as dp_mod
from services.deal_sources import (
    DEFAULT_CHANNEL_CONFIGS,
    BaicaioSource,
    BaseDealSource,
    ChannelConfig,
    DataokeSource,
    FetchContext,
    FetchResult,
    GuideOfShoppingSource,
    HaodankuSource,
    IthomeLapinSource,
    JingtuituiSource,
    JingxianbaoSource,
    KieesSource,
    LanpixiaSource,
    MZzzdmSource,
    ManmanbuySource,
    NiuzaSource,
    PconlineSource,
    QueshuSource,
    TelegramChannelSource,
    XianbaoFunSource,
    XuandanSource,
    ZdzdmSource,
    ZhetaokeSource,
    create_site_session,
    extract_balanced_tag,
    extract_div_by_id,
    get_active_channels,
    get_source,
    has_strong_ecommerce_anchor,
    has_valid_detail_and_tutorial,
    is_confirmed_unsupported_deal,
    list_sources,
    request_with_retry,
    resolve_redirect_url,
)


def _mk_resp(status_code: int = 200, text: str = "", url: str = "", json_data=None, headers=None):
    resp = MagicMock()
    resp.status_code = status_code
    resp.text = text
    resp.url = url
    resp.headers = headers or {}
    if json_data is not None:
        resp.json.return_value = json_data
    return resp


# ------------------------------------------------------------------------------
# 1. 注册表与 182 频道（22 站点：110 启用 / 72 停用）配置中心完整性验证
# ------------------------------------------------------------------------------
def test_catalog_and_registry_completeness():
    assert len(DEFAULT_CHANNEL_CONFIGS) == 182
    active = get_active_channels(DEFAULT_CHANNEL_CONFIGS)
    assert len(active) == 110
    disabled_names = {c.name for c in DEFAULT_CHANNEL_CONFIGS if not c.enabled}
    assert disabled_names == {
        # 历史实证停用 (3)
        "逛丢_热门榜",
        "选单网_低价销量榜",
        "京推推_实时线报",
        # 2026-12-24 首批100%零风险实证停用 (30)
        "牛杂网_首页",
        "牛杂网_24H热榜",
        "发现值得买_首页",
        "发现值得买_24H热榜",
        "折淘客_群8综合",
        "折淘客_群1综合",
        "折淘客_京东凑单秒杀线报群12",
        "鲸线报_淘宝购物",
        "鲸线报_京东购物",
        "太平洋聚超值_优惠专区",
        "折淘客_京东首发家电线报群11",
        "折淘客_京东首发家电线报群12",
        "折淘客_26考研正版书籍群6",
        "线报酷_豆瓣狗组",
        "TG_LIHAI收藏夹",
        "蓝皮虾_严选私家车运营群",
        "蓝皮虾_啾妈官旗母婴优选G14",
        "蓝皮虾_羊都怕我们4",
        "折淘客_猫猫的校园超市",
        "折淘客_熊猫数码分享",
        "折淘客_公牛数码低价通知39群",
        "蓝皮虾_果冻验货素材群",
        "蓝皮虾_小白素材群禁言",
        "蓝皮虾_草莓百宝箱6",
        "蓝皮虾_爱我禁私加",
        "蓝皮虾_樱桃毛攻略",
        "蓝皮虾_皮蛋低价羊毛群7",
        "蓝皮虾_宝妈仙女源头群",
        "折淘客_小可爱捡漏1群",
        "线报酷_新赚吧好价",
        # 2026-12-25 严格100%完全替代零误杀停用 (11: 0损品/0损实拍图)
        "蓝皮虾_小水优质长采集跟发群",
        "大淘客_小米线报跟推群",
        "大淘客_选单省好物精推群",
        "折淘客_A20神车首发",
        "折淘客_精选猫车采集群",
        "折淘客_多啦A梦的人物罐",
        "折淘客_好价汇总A11群",
        "折淘客_京东活动群A3",
        "折淘客_静静的自习室",
        "折淘客_京东猫超小苏群",
        "折淘客_多啦C梦线报采集群",
        # 2026-12-25 15小时全量复核100%确凿停用 (7: 4纯零损重复 + 3纯刷佣/搬砖/纯券零产出)
        "蓝皮虾_招财猫生活日用",
        "折淘客_数码美妆日用线报群",
        "折淘客_托托的吃土兽收容所",
        "大淘客_微博超快神单线报",
        "蓝皮虾_新凯梦全品私家车言",
        "蓝皮虾_Slpy球鞋搬砖10",
        "蓝皮虾_精致女孩的宝藏衣橱",
        # 2026-12-26 26.5小时全量复核100%确凿停用 (3: 1上游停更空群 + 2纯零损逐字双胞胎)
        "大淘客_拉面说专业户精选群",
        "蓝皮虾_喵小可精选跟发采集群",
        "蓝皮虾_柒柒Pxx仙女集合地",
        # 2026-12-27 34小时终审复核100%确凿停用 (18: 6严格零损重复 + 8有害/污染/合规红线 + 4极高重合逐字双胞胎弱方)
        "折淘客_时光京选购物交流1群",
        "大淘客_大G线报跟推群",
        "大淘客_小水狗车",
        "真的值得买_国内优惠",
        "TG_彼岸宇宙",
        "TG_福利资源",
        "折淘客_守候优惠分享二群",
        "折淘客_守候数码家电优惠群",
        "线报酷_豆瓣买组",
        "线报酷_豆瓣拼组",
        "蓝皮虾_超市信息共享3群",
        "折淘客_2023茅台手机VIP线报",
        "折淘客_群10球鞋",
        "折淘客_酷基一手球鞋搬砖0",
        "折淘客_宠优汇同步采集群",
        "蓝皮虾_小蒋2猫车精选采集",
        "大淘客_福妈母婴",
        "0818团_最新线报",
    }

    names = [c.name for c in DEFAULT_CHANNEL_CONFIGS]
    assert len(set(names)) == 182

    sources = list_sources()
    site_keys = {ch.site_key for ch in DEFAULT_CHANNEL_CONFIGS}
    assert len(site_keys) == 22
    for ch in DEFAULT_CHANNEL_CONFIGS:
        assert ch.resolved_source_key in sources
        assert get_source(ch.resolved_source_key) is not None
        assert ch.site_key in SOURCE_SITE_NAMES

    by_name = {c.name: c for c in DEFAULT_CHANNEL_CONFIGS}

    # #1 特惠采采
    assert by_name["特惠采采_首页精选"].interval_seconds == 1200
    assert by_name["特惠采采_首页精选"].fetch_mode == "full_sweep"
    assert by_name["特惠采采_首页精选"].max_pages == 30
    assert by_name["特惠采采_首页精选"].use_fetch_time_as_publish_time is True
    assert by_name["特惠采采_首页精选"].expire_missing_on_sweep is True
    assert by_name["特惠采采_首页精选"].reliability_score == 20
    assert all(
        ch.reliability_score == 10
        for ch in DEFAULT_CHANNEL_CONFIGS
        if ch.name != "特惠采采_首页精选"
    )

    # #2 逛丢（热门榜因与3分钟增量首页实时流100%重叠已停用，小时风云榜保留）
    assert by_name["逛丢_首页实时流"].enabled is True
    assert by_name["逛丢_首页实时流"].interval_seconds == 180
    assert by_name["逛丢_首页实时流"].fetch_mode == "incremental"
    assert by_name["逛丢_首页实时流"].max_pages == 5
    assert by_name["逛丢_首页实时流"].max_details == 60
    assert by_name["逛丢_热门榜"].enabled is False
    assert by_name["逛丢_热门榜"].interval_seconds == 1200
    assert by_name["逛丢_小时风云榜"].enabled is True
    assert by_name["逛丢_小时风云榜"].interval_seconds == 1200

    # #3 好单库（淘宝/京东实时线报为增量遇老即停，百亿补贴维持真全量）
    for n in ("好单库_淘宝实时线报", "好单库_京东实时线报"):
        assert by_name[n].interval_seconds == 1800
        assert by_name[n].fetch_mode == "incremental"
        assert by_name[n].max_pages == 10
        assert by_name[n].use_fetch_time_as_publish_time is False
        assert by_name[n].expire_missing_on_sweep is False
    assert by_name["好单库_淘宝百亿补贴"].interval_seconds == 1800
    assert by_name["好单库_淘宝百亿补贴"].fetch_mode == "full_sweep"
    assert by_name["好单库_淘宝百亿补贴"].use_fetch_time_as_publish_time is True
    assert by_name["好单库_淘宝百亿补贴"].expire_missing_on_sweep is True

    # #4 选单网（2026-12-23 上游直连实证修正：恢复社群文案榜并配1h优先拉取聊天记录实拍；隐藏券榜同步开启 pyq；低价榜50%无素材停用）
    assert by_name["选单网_社群文案榜"].enabled is True
    assert by_name["选单网_社群文案榜"].interval_seconds == 3600
    assert by_name["选单网_社群文案榜"].params.get("fetch_pyq") is True
    assert by_name["选单网_社群文案榜"].max_details == 80
    assert by_name["选单网_隐藏券销量榜"].enabled is True
    assert by_name["选单网_隐藏券销量榜"].interval_seconds == 7200
    assert by_name["选单网_隐藏券销量榜"].params.get("fetch_pyq") is True
    assert by_name["选单网_隐藏券销量榜"].max_details == 120
    assert by_name["选单网_低价销量榜"].enabled is False
    assert by_name["选单网_低价销量榜"].params.get("require_pyq") is True
    for n in ("选单网_社群文案榜", "选单网_隐藏券销量榜", "选单网_低价销量榜"):
        assert by_name[n].fetch_mode == "full_sweep"
        assert by_name[n].use_fetch_time_as_publish_time is True

    # #5 0818团
    assert by_name["0818团_最新线报"].interval_seconds == 3600
    assert by_name["0818团_最新线报"].fetch_mode == "single_page"

    # #6 值值得买
    assert by_name["值值得买_24小时热榜"].site_key == "zzzdm"
    assert by_name["值值得买_24小时热榜"].resolved_source_key == "m_zzzdm"
    assert by_name["值值得买_24小时热榜"].interval_seconds == 1800
    assert by_name["值值得买_24小时热榜"].use_fetch_time_as_publish_time is True

    # #7 #13 #14 Telegram
    assert by_name["TG_真正值得买"].lookback_seconds == 3600
    assert by_name["TG_真正值得买"].interval_seconds == 1800
    assert by_name["TG_真正值得买"].max_pages == 12
    assert by_name["TG_真正值得买"].network_mode == "proxy"
    assert by_name["TG_彼岸情报"].lookback_seconds == 900
    assert by_name["TG_彼岸情报"].interval_seconds == 600
    assert by_name["TG_彼岸情报"].network_mode == "proxy"
    assert by_name["TG_福利资源"].lookback_seconds == 900
    assert by_name["TG_福利资源"].interval_seconds == 600
    assert by_name["TG_福利资源"].network_mode == "proxy"

    # #8 IT之家辣品
    assert by_name["IT之家辣品_好物"].interval_seconds == 3600
    assert by_name["IT之家辣品_好物"].lookback_seconds == 172800

    # #9 #10 发现值得买 & 牛杂网
    for n in ("发现值得买_首页", "发现值得买_24H热榜", "牛杂网_首页", "牛杂网_24H热榜"):
        assert by_name[n].close_connection is True
        assert by_name[n].use_fetch_time_as_publish_time is True
        assert by_name[n].interval_seconds == 1800

    # #11 真的值得买
    assert by_name["真的值得买_国内优惠"].interval_seconds == 1800
    assert by_name["真的值得买_国内优惠"].fetch_mode == "single_page"

    # #12 白菜哦
    assert by_name["白菜哦_编辑推荐"].fetch_mode == "single_page"
    assert by_name["白菜哦_编辑推荐"].use_fetch_time_as_publish_time is False
    assert by_name["白菜哦_小时榜"].fetch_mode == "full_sweep"
    assert by_name["白菜哦_小时榜"].use_fetch_time_as_publish_time is True

    # #15 蓝皮虾
    expected_lpx = {
        "蓝皮虾_PDD买手精选": (362, 900),
        "蓝皮虾_PDD壮壮精选": (277, 900),
        "蓝皮虾_PDD箫启灵精选": (128, 900),
        "蓝皮虾_JD精选首发": (202, 600),
        "蓝皮虾_PDD许愿采集": (431, 900),
        "蓝皮虾_JD富贵精简": (152, 600),
    }
    for cname, (sid, interval) in expected_lpx.items():
        ch_lpx = by_name[cname]
        assert ch_lpx.site_key == "lanpixia"
        assert ch_lpx.fetch_mode == "time_window"
        assert ch_lpx.network_mode == "direct"
        assert ch_lpx.params["source_id"] == sid
        assert ch_lpx.interval_seconds == interval
        assert ch_lpx.lookback_seconds == 3600

    # #16 大淘客单品群 (6 群)
    expected_dtk = {
        "大淘客_飘雪精选": 154,
        "大淘客_福妈母婴": 264,
        "大淘客_芬芬精选": 184,
        "大淘客_大神线报": 141,
        "大淘客_小水猫车": 371,
        "大淘客_小水狗车": 372,
    }
    for cname, gid in expected_dtk.items():
        ch_dtk = by_name[cname]
        assert ch_dtk.site_key == "dataoke"
        assert ch_dtk.fetch_mode == "time_window"
        assert ch_dtk.network_mode == "direct"
        assert ch_dtk.params["group_id"] == gid

    # #17 粉象好价 TOP50
    ch_gos = by_name["粉象好价_TOP50精选"]
    assert ch_gos.site_key == "guideofshopping"
    assert ch_gos.fetch_mode == "full_sweep"
    assert ch_gos.use_fetch_time_as_publish_time is True
    assert ch_gos.params.get("fetch_detail") is True

    # #18 线报酷精选 (7 频道：微博15位买手白名单 + 好单线报发报员Y白名单 + 酷安 + 豆瓣3组 + 新赚吧)
    for cname, cate in (
        ("线报酷_微博精选买手", "weibo"),
        ("线报酷_好单线报_发报员Y", "haodan"),
        ("线报酷_酷安", "kuan"),
        ("线报酷_豆瓣买组", "douban-maizu"),
        ("线报酷_豆瓣拼组", "douban-pinzu"),
        ("线报酷_豆瓣狗组", "douban-gouzu"),
        ("线报酷_新赚吧好价", "xinzuanba"),
    ):
        ch_xb = by_name[cname]
        assert ch_xb.site_key == "xianbaofun"
        assert ch_xb.params["cate"] == cate
    hd_y = by_name["线报酷_好单线报_发报员Y"]
    assert hd_y.enabled is True
    assert hd_y.params["limit"] == 20
    assert hd_y.params["author_whitelist"] == ["发报员Y"]
    assert hd_y.interval_seconds == 300
    wb_wl = by_name["线报酷_微博精选买手"].params["author_whitelist"]
    assert len(wb_wl) == 20
    assert {
        "蘑菇小牙牙",
        "光芒呀shine",
        "小屁屁挖白菜",
        "佩奇线报",
        "丐帮羊毛日记",
        "白菜",
        "是蛋小蛋鸭",
        "奶奶扣今天买买买了吗",
        "天涯花花的百宝袋",
        "买白菜的妹妹",
        "败家少女的日常",
        "我是白菜菌",
        "白菜省钱君",
        "拼夕夕零食bot",
    } <= set(wb_wl)
    assert by_name["线报酷_微博精选买手"].params["limit"] == 20
    assert by_name["线报酷_酷安"].params["limit"] == 20
    assert by_name["线报酷_微博精选买手"].interval_seconds == 300

    # #19 Telegram (6 频道含新增彼岸宇宙与彼岸羊毛薅到底)
    assert by_name["TG_LIHAI收藏夹"].params["tg_channel"] == "lihai"
    assert by_name["TG_LIHAI收藏夹"].lookback_seconds == 259200
    assert by_name["TG_彼岸宇宙"].params["tg_channel"] == "LycorisWorld"
    assert by_name["TG_彼岸宇宙"].network_mode == "proxy"
    assert by_name["TG_彼岸羊毛薅到底"].params["tg_channel"] == "LycorisStore"
    assert by_name["TG_彼岸羊毛薅到底"].network_mode == "proxy"
    assert by_name["TG_彼岸羊毛薅到底"].enabled is True

    # #20-#25 多群去重与独立适配器校验（含 2026-12-24 ABC 三档宽进新增 50 频道）
    lpx_sids = [c.params["source_id"] for c in DEFAULT_CHANNEL_CONFIGS if c.site_key == "lanpixia"]
    assert len(lpx_sids) == len(set(lpx_sids)) == 79 and {283, 420, 809, 556, 335, 658, 174, 837} <= set(lpx_sids)
    dtk_gids = [c.params["group_id"] for c in DEFAULT_CHANNEL_CONFIGS if c.site_key == "dataoke"]
    assert len(dtk_gids) == len(set(dtk_gids)) == 23 and {127, 276, 121, 310, 313, 123, 128, 272, 375, 314, 336, 225, 309} <= set(dtk_gids)
    ztk_gids = [c.params["group_id"] for c in DEFAULT_CHANNEL_CONFIGS if c.site_key == "zhetaoke"]
    assert len(ztk_gids) == len(set(ztk_gids)) == 36 and {"10000156", "10000109", "10000163", "10000118", "10000124", "10000057", "10000102"} <= set(ztk_gids)
    assert {c.name for c in DEFAULT_CHANNEL_CONFIGS if c.site_key == "manmanbuy"} == {
        "慢慢买_精选折扣首页", "慢慢买_好价排行榜", "慢慢买_白菜排行榜", "慢慢买_热评排行榜"
    }
    assert by_name["慢慢买_精选折扣首页"].params["board"] == "main"
    assert by_name["慢慢买_精选折扣首页"].fetch_mode == "single_page"
    assert by_name["慢慢买_精选折扣首页"].use_fetch_time_as_publish_time is False
    assert by_name["慢慢买_精选折扣首页"].interval_seconds == 600
    assert {c.name for c in DEFAULT_CHANNEL_CONFIGS if c.site_key == "jingxianbao"} == {
        "鲸线报_微博线报", "鲸线报_淘宝购物", "鲸线报_京东购物"
    }
    assert by_name["缺书网_捡漏专区"].site_key == "queshu"
    assert by_name["缺书网_捡漏专区"].max_details == 12
    assert by_name["缺书网_捡漏专区"].detail_delay_seconds == 1.0
    assert by_name["缺书网_捡漏专区"].close_connection is True
    assert by_name["京推推_实时线报"].site_key == "jingtuitui"
    assert by_name["京推推_实时线报"].enabled is False
    assert by_name["太平洋聚超值_优惠专区"].site_key == "pconline"
    assert by_name["太平洋聚超值_优惠专区"].max_details == 15
    assert by_name["太平洋聚超值_优惠专区"].detail_delay_seconds == 0.3


# ------------------------------------------------------------------------------
# 2. HTTP 客户端、通用解析与门禁边界验证
# ------------------------------------------------------------------------------
def test_http_client_session_isolation_and_retry(monkeypatch):
    s_direct = create_site_session(network_mode="direct", close_connection=False)
    try:
        assert s_direct.trust_env is False
        assert s_direct.headers.get("Connection") != "close"
    finally:
        s_direct.close()

    s_proxy = create_site_session(network_mode="proxy", close_connection=True)
    try:
        assert s_proxy.trust_env is True
        assert s_proxy.headers.get("Connection") == "close"
    finally:
        s_proxy.close()

    s_explicit = create_site_session(network_mode="proxy", proxy="http://127.0.0.1:7890")
    try:
        assert s_explicit.trust_env is False
        assert s_explicit.proxies["https"] == "http://127.0.0.1:7890"
    finally:
        s_explicit.close()

    calls = {"n": 0}
    mock_sess = MagicMock()

    def flaky_get(url, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise requests.exceptions.ConnectionError("RemoteDisconnected")
        return _mk_resp(200, "ok")

    mock_sess.get.side_effect = flaky_get
    r = request_with_retry(mock_sess, "get", "https://example.com", retries=1, backoff=0.0)
    assert r.status_code == 200
    assert calls["n"] == 2

    # HTTP 404/403/429/500 不应触发重试
    for non_retry in (404, 403, 429, 500):
        calls["n"] = 0
        mock_sess.get.side_effect = lambda url, _c=non_retry, **kw: (
            calls.__setitem__("n", calls["n"] + 1) or _mk_resp(_c, "err")
        )
        r_nr = request_with_retry(mock_sess, "get", "https://example.com", retries=2, backoff=0.0)
        assert r_nr.status_code == non_retry
        assert calls["n"] == 1

    # GET 超时与短暂 502/503/504 自动重试并关闭旧响应；POST 超时不重试
    calls["n"] = 0

    def timeout_then_ok(url, **kw):
        calls["n"] += 1
        if calls["n"] == 1:
            raise requests.exceptions.ReadTimeout("timed out")
        return _mk_resp(200, "ok")

    mock_sess.get.side_effect = timeout_then_ok
    assert request_with_retry(mock_sess, "get", "https://example.com", retries=1, backoff=0.0).status_code == 200
    assert calls["n"] == 2

    r502 = _mk_resp(502, "Bad Gateway")
    mock_sess.get.side_effect = [r502, _mk_resp(200, "ok")]
    assert request_with_retry(mock_sess, "get", "https://example.com", retries=1, backoff=0.0).status_code == 200
    assert r502.close.call_count == 1

    mock_sess.post.side_effect = requests.exceptions.ReadTimeout("post timeout")
    try:
        request_with_retry(mock_sess, "post", "https://example.com", retries=1, backoff=0.0)
        assert False, "POST timeout should not retry"
    except requests.exceptions.ReadTimeout:
        assert mock_sess.post.call_count == 1

    # 0818团源站 Apache Keep-Alive=3s，默认启用 close_connection=True 防复用断连
    assert next(c for c in DEFAULT_CHANNEL_CONFIGS if c.name == "0818团_最新线报").close_connection is True


def test_filters_parsing_and_publish_time_variants():
    # 自站链接（guangdiu/go.ruanmei/t.me/zdzdm）不算有效外部电商锚点
    shell_rec = {
        "has_full_detail": True,
        "tutorial_text": "领券立减20元实付19.9",
        "extracted_links": [
            {"url": "https://go.ruanmei.com/url.aspx?linkid=797"},
            {"url": "https://t.me/s/Pojieapp"},
            {"url": "https://www.zdzdm.com/p/1"},
        ],
        "extracted_tokens": [],
    }
    assert has_valid_detail_and_tutorial(shell_rec) is False

    # 嵌套 balanced tag 与 extract_div_by_id
    html_sample = (
        '<div id="wrap"><div id="dabstract"><div class="inner">步骤1</div><span>步骤2</span></div>'
        '<div id="sidebar">侧边栏</div></div>'
    )
    extracted = extract_div_by_id(html_sample, "dabstract")
    assert "步骤1" in extracted and "步骤2" in extracted and "侧边栏" not in extracted
    assert "侧边栏" in extract_balanced_tag(html_sample, "div", r'id="sidebar"')

    # 复合相对时间与纯时分格式解析
    now = time.time()
    ts_comp = parse_publish_time_epoch("1 小时15分钟前")
    assert ts_comp is not None and 4450 <= (now - ts_comp) <= 4550
    ts_space_min = parse_publish_time_epoch("20 分钟前")
    assert ts_space_min is not None and 1150 <= (now - ts_space_min) <= 1250
    ts_hhmm = parse_publish_time_epoch("08:30")
    assert ts_hhmm is not None and abs(now - ts_hhmm) <= 86400 + 60


# ------------------------------------------------------------------------------
# 3. 各新增光源插件行为单元测试
# ------------------------------------------------------------------------------
def test_xuandan_source_inline_parsing_and_pagination():
    p1_html = """
    <div class="card">
        <a href="/Detail.html?id=501"><img src="/GIF16.gif" data-original="//img.alicdn.com/501.jpg"></a>
        <div class="liLayer hide" id="go_501">
            蒙牛纯牛奶250ml*24盒<br>
            原价：69.9元<br>
            领券: <a href="https://uland.taobao.com/quan/detail?sellerId=1&activityId=2">领券</a><br>
            抢购: <a href="https://uland.taobao.com/item/edetail?id=abc12345">下单</a>
        </div>
    </div>
    <div class="card">
        <a href="/Detail.html?id=502"><img src="https://img.alicdn.com/502.jpg"></a>
        <div class="liLayer hide" id="go_502">已知历史商品</div>
    </div>
    """
    p2_html = """
    <div class="card">
        <a href="/Detail.html?id=503"><img data-original="https://img.alicdn.com/503.jpg"></a>
        <div class="liLayer hide" id="go_503">
            维达抽纸24包<br>拍下实付29.9元<br>
            下单：<a href="https://uland.taobao.com/item/edetail?id=xyz999">直达</a>
        </div>
    </div>
    """
    calls = []

    def fake_get(url, **kw):
        calls.append(url)
        if "pageid=2" in url:
            return _mk_resp(200, p2_html)
        if "pageid=3" in url:
            return _mk_resp(200, p2_html)  # 重复页自动止步
        return _mk_resp(200, p1_html)

    sess = MagicMock()
    sess.get.side_effect = fake_get

    ch = ChannelConfig(
        name="选单网_社群文案榜",
        site_key="xuandan",
        default_url="https://www.xuandan.com/allList.html?type=8",
        params={"type_id": 8, "fetch_pyq": False},
        fetch_mode="full_sweep",
        max_pages=5,
        detail_delay_seconds=0.0,
    )
    res = XuandanSource().fetch(FetchContext(channel=ch, session=sess, known_ids={"502"})).to_dict()
    assert res["status"] == "ok"
    assert res["raw_list_count"] == 3
    assert res["skipped_known"] == 1
    assert set(res["touch_ids"]) == {"501", "502", "503"}
    assert len(res["records"]) == 2
    assert len(calls) == 3  # 第3页全重复即停止，且零详情请求
    rec501 = res["records"][0]
    assert rec501["platform"] == "taobao"
    assert rec501["image_url"] == "https://img.alicdn.com/501.jpg"
    assert "GIF16.gif" not in rec501["image_url"]
    assert any("uland.taobao.com/item/edetail" in lk["url"] for lk in rec501["extracted_links"])


def test_xuandan_source_pyq_material_require_pyq_cap_and_rate_limit():
    list_html = """
    <div class="card">
        <a href="/Detail.html?id=601"><img src="/GIF16.gif" data-original="//img.alicdn.com/601_cover.jpg"></a>
        <div class="liLayer hide" id="go_601">
            三只松鼠迁西燕山甘栗仁共40gX11袋<br>
            原价52.8元 【券后19.8元】包邮<br>
            领券: <a href="https://uland.taobao.com/quan/detail?sellerId=1&activityId=601">领券</a><br>
            抢购: <a href="https://uland.taobao.com/item/edetail?id=ed601">下单</a>
        </div>
    </div>
    <div class="card">
        <a href="/Detail.html?id=602"><img data-original="https://img.alicdn.com/602_cover.jpg"></a>
        <div class="liLayer hide" id="go_602">
            纯官卡无社群素材单品<br>
            原价39.9元 【券后19.9元】包邮<br>
            抢购: <a href="https://uland.taobao.com/item/edetail?id=ed602">下单</a>
        </div>
    </div>
    <div class="card">
        <a href="/Detail.html?id=603"><img data-original="https://img.alicdn.com/603_cover.jpg"></a>
        <div class="liLayer hide" id="go_603">
            超配额等待下轮商品<br>
            抢购: <a href="https://uland.taobao.com/item/edetail?id=ed603">下单</a>
        </div>
    </div>
    """
    pyq_601 = {
        "error": 0,
        "msg": "",
        "data": json.dumps({
            "tk_GoodsId": 601,
            "List": [
                {"type": 1, "data": ["❣️💕❣️—✦🅼🅾︎🆁🅽🅸🅽🅶✦—❣️💕❣️"]},
                {
                    "type": 2,
                    "data": [
                        "http://img.xuandan.net/realimg/601_hand_1.jpg",
                        "http://img.xuandan.net/realimg/601_hand_2.jpg",
                    ],
                    "copy": ["http://img.xuandan.net/realimg/601_hand_1.jpg_400.png"],
                },
                {"type": 1, "data": ["拍11件💰19.8亓 折1.8/包\n#淘口令# AA11\n<span></span>"]},
            ],
        }),
        "GoodsData": {
            "GoodsName": "三只松鼠迁西燕山甘栗仁共40gX11袋",
            "LastPrice": "19.8",
            "GoodsPrice": "52.8",
            "TjRemark": "线下1袋12.8，咱们11袋只要19.8！",
            "ActLink": "https://uland.taobao.com/quan/detail?sellerId=1&activityId=601",
            "GoodsLink": "https://uland.taobao.com/item/edetail?id=SALTED_DUP_ed601",
        },
    }
    pyq_602_empty = {"error": 1, "msg": "暂无数据"}

    def fake_get(url, **kw):
        if "/NewHome/pyqInfov3?id=601" in url:
            return _mk_resp(200, json_data=pyq_601, url=url)
        if "/NewHome/pyqInfov3?id=602" in url:
            return _mk_resp(200, json_data=pyq_602_empty, url=url)
        return _mk_resp(200, text=list_html, url=url)

    sess = MagicMock()
    sess.get.side_effect = fake_get

    # 1. require_pyq=True + max_details=2：601 拿到实拍+聊天文案，602 因无社群素材被拦截，603 触及 max_details 留待下轮
    ch = ChannelConfig(
        name="选单网_低价销量榜",
        site_key="xuandan",
        default_url="https://www.xuandan.com/allList.html?type=11",
        params={"type_id": 11, "fetch_pyq": True, "require_pyq": True},
        fetch_mode="full_sweep",
        max_pages=1,
        max_details=2,
        detail_delay_seconds=0.0,
    )
    res = XuandanSource().fetch(FetchContext(channel=ch, session=sess))
    assert res.status == "ok"
    assert [r["source_item_id"] for r in res.records] == ["601"]
    assert res.skipped_no_detail == 1
    assert res.sweep_completed is False  # 因 603 被 max_details 截断，不可标记全量扫完
    rec = res.records[0]
    assert rec["title"] == "三只松鼠迁西燕山甘栗仁共40gX11袋"
    assert rec["price"] == 19.8
    assert rec["image_url"] == "https://img.alicdn.com/601_cover.jpg"
    assert "http://img.xuandan.net/realimg/601_hand_1.jpg" in rec["tutorial_images"]
    assert "http://img.xuandan.net/realimg/601_hand_2.jpg" in rec["tutorial_images"]
    assert all("_400.png" not in u for u in rec["tutorial_images"])
    assert "折1.8/包" in rec["tutorial_text"]
    assert "线下1袋12.8" in rec["tutorial_text"]
    assert "#淘口令#" not in rec["tutorial_text"]
    assert "<span>" not in rec["tutorial_text"]
    assert rec["hot_metrics"]["has_pyq_material"] is True
    assert rec["hot_metrics"]["pyq_image_count"] == 2
    assert any("uland.taobao.com/quan/detail" in lk["url"] for lk in rec["extracted_links"])
    assert any("uland.taobao.com/item/edetail" in lk["url"] for lk in rec["extracted_links"])
    # 验证动态加盐的同类 GoodsLink 副本不会被重复并入，避免下游 AI-1 误判为两个商品
    assert len([lk for lk in rec["extracted_links"] if "edetail" in lk["url"]]) == 1
    assert all("SALTED_DUP_ed601" not in lk["url"] for lk in rec["extracted_links"])

    # 2. pyqInfov3 触发 HTTP 429 频控时必须 Fail-Closed 立即中止，绝不降级成纯机器官卡
    sess_rl = MagicMock()
    sess_rl.get.side_effect = lambda url, **kw: (
        _mk_resp(429, text="rate limited", url=url)
        if "/NewHome/pyqInfov3" in url
        else _mk_resp(200, text=list_html, url=url)
    )
    ch_rl = ChannelConfig(
        name="选单网_社群文案榜",
        site_key="xuandan",
        default_url="https://www.xuandan.com/allList.html?type=8",
        params={"type_id": 8, "fetch_pyq": True},
        fetch_mode="full_sweep",
        max_pages=1,
        max_details=10,
        detail_delay_seconds=0.0,
    )
    res_rl = XuandanSource().fetch(FetchContext(channel=ch_rl, session=sess_rl))
    assert res_rl.status == "error"
    assert res_rl.rate_limited is True
    assert res_rl.records == []


def test_m_zzzdm_source_isolates_red_envelope_banner():
    rank_html = """
    <a href="/posts/view?sid=s101" class="rank-card">
        <img src="https://img.test/101.jpg" alt="京东 蓝月亮洗衣液 6斤">
        <span>🏬 京东</span>
        <span>￥29.9</span>
    </a>
    <a href="/posts/view?sid=s102" class="rank-card">
        <img src="https://img.test/102.jpg" alt="抖音电商 零食大礼包">
        <span>🏬 抖音</span>
    </a>
    """
    det_html = """
    <html><body>
        <!-- 顶部全站红包广告条（绝不可被当作该商品优惠券） -->
        <section>
            <h2>🎉 淘宝京东双11红包</h2>
            <a href="https://u.jd.com/FGpTvZF">领京东红包</a>
            <a href="https://m.tb.cn/h.jbIMh5M">领淘宝红包</a>
        </section>
        <!-- 优惠券 -->
        <section>
            <h3>🏷️ 优惠券</h3>
            <a href="https://u.jd.com/REALCOUPON1">领取满50减20券</a>
        </section>
        <!-- 优惠详情 -->
        <section>
            <h3>优惠详情</h3>
            <p>京东自营到手29.9元，拍1件立减。</p>
            <p><strong>双11惊喜大礼盒：</strong>每天可领三次</p>
        </section>
        <a href="https://u.jd.com/REALBUY1">🛒 立即购买</a>
    </body></html>
    """
    sess = MagicMock()
    sess.get.side_effect = lambda url, **kw: _mk_resp(200, det_html if "view?sid=s101" in url else rank_html)

    ch = ChannelConfig(
        name="值值得买_24小时热榜",
        site_key="zzzdm",
        source_key="m_zzzdm",
        default_url="https://m.zzzdm.com/posts/ranking.html",
        fetch_mode="full_sweep",
        max_details=10,
        detail_delay_seconds=0.0,
    )
    res = MZzzdmSource().fetch(FetchContext(channel=ch, session=sess)).to_dict()
    assert res["status"] == "ok"
    assert res["skipped_unsupported"] == 1
    assert len(res["records"]) == 1
    rec = res["records"][0]
    assert rec["source_site"] == "zzzdm"
    urls = [lk["url"] for lk in rec["extracted_links"]]
    assert "https://u.jd.com/REALBUY1" in urls
    assert "https://u.jd.com/REALCOUPON1" in urls
    assert "https://u.jd.com/FGpTvZF" not in urls
    assert "https://m.tb.cn/h.jbIMh5M" not in urls
    assert "双11惊喜大礼盒" not in rec["tutorial_text"]


def test_m_zzzdm_source_extracts_order_shots_votes_and_sanitized_comments():
    rank_html = """
    <a href="/posts/view?sid=s201" class="rank-card">
        <img src="https://y.zdmimg.com/cover201.jpg" alt="酷态科 40W充电器">
        <span>🏬 拼多多</span>
        <span>￥26.4</span>
    </a>
    """
    det_html = """
    <html><body>
        <!-- 价格标题 -->
        <section>
            <span>比上次发布低7%</span>
            <button><span>👍</span><span>571</span></button>
            <button><span>👎</span><span>13</span></button>
        </section>
        <!-- 优惠详情 -->
        <section>
            <p>百亿补贴叠福袋券到手26.4元。</p>
        </section>
        <!-- 订单截图 -->
        <section>
            <div class="order-shot-strip">
                <a class="js-order-shot-thumb" href="https://y.zdmimg.com/shot1.jpg" data-full-src="https://y.zdmimg.com/shot1.jpg">
                    <img src="https://y.zdmimg.com/shot1.jpg">
                </a>
                <a class="js-order-shot-thumb" href="https://y.zdmimg.com/shot2.jpg" data-full-src="https://y.zdmimg.com/shot2.jpg">
                    <img src="https://y.zdmimg.com/shot2.jpg">
                </a>
            </div>
        </section>
        <!-- 评论 -->
        <section>
            <h2>用户评价 <span>(47)</span></h2>
            <div><p class="text-sm text-gray-800">345930965</p><span>❤️</span><span>99</span></div>
            <div><p class="text-sm text-gray-800">[图片]</p><span>❤️</span><span>20</span></div>
            <div><p class="text-sm text-gray-800">40W双口这个价确实不错，确认膨胀后再下单 https://evil.spam/x ￥SPAMTOKEN11￥</p><span>❤️</span><span>18</span></div>
            <div><p class="text-sm text-gray-800">彻底没有叠加券了，已黄别去了[皱眉]</p><span>❤️</span><span>192</span></div>
        </section>
        <a href="https://mobile.yangkeduo.com/goods.html?goods_id=88888">🛒 立即购买</a>
    </body></html>
    """
    sess = MagicMock()
    sess.get.side_effect = lambda url, **kw: _mk_resp(200, det_html if "view?sid=s201" in url else rank_html)
    ch = ChannelConfig(
        name="值值得买_24小时热榜",
        site_key="zzzdm",
        source_key="m_zzzdm",
        default_url="https://m.zzzdm.com/posts/ranking.html",
        fetch_mode="full_sweep",
        max_details=10,
        detail_delay_seconds=0.0,
    )
    res = MZzzdmSource().fetch(FetchContext(channel=ch, session=sess))
    assert res.status == "ok" and len(res.records) == 1
    rec = res.records[0]
    assert "https://y.zdmimg.com/shot1.jpg" in rec["tutorial_images"]
    assert "https://y.zdmimg.com/shot2.jpg" in rec["tutorial_images"]
    hm = rec["hot_metrics"]
    assert hm["order_shot_count"] == 2
    assert hm["likes"] == 571 and hm["dislikes"] == 13
    assert hm["worthy_ratio"] == round(571 / 584, 3)
    assert hm["price_tag"] == "比上次发布低7%"
    assert hm["comment_count"] == 47
    assert len(hm["top_comments"]) == 2
    # 高赞排第一且纯数字/纯[图片]已被过滤
    assert "彻底没有叠加券了" in hm["top_comments"][0]["text"]
    assert "345930965" not in rec["tutorial_text"]
    assert "价格标签：比上次发布低7%" in rec["tutorial_text"]
    assert "【网友实测反馈】" in rec["tutorial_text"]
    # 严防评论内恶意链接与口令泄漏到商品链接/口令池！
    assert all("evil.spam" not in lk["url"] for lk in rec["extracted_links"])
    assert all("SPAMTOKEN" not in tk for tk in rec["extracted_tokens"])
    assert "evil.spam" not in rec["tutorial_text"]
    assert "SPAMTOKEN" not in rec["tutorial_text"]


def test_telegram_source_time_window_photos_and_filters():
    now_ts = 1_760_000_000.0
    t_recent = datetime.datetime.fromtimestamp(now_ts - 300, tz=datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S+00:00")
    t_old = datetime.datetime.fromtimestamp(now_ts - 7200, tz=datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S+00:00")

    tg_html = f"""
    <section class="tgme_channel_history">
      <div class="tgme_widget_message_wrap" data-post="zzzdm/100">
        <img class="tgme_widget_message_user_photo" src="https://cdn.t.me/avatar.jpg">
        <a class="tgme_widget_message_photo_wrap" style="background-image:url('https://cdn.t.me/prod100.jpg')"></a>
        <div class="tgme_widget_message_text">【京东】维达抽纸24包\n价格：29.9元\n商家：[京东自营]\n<a href="https://u.jd.com/TG100">立即购买</a></div>
        <time datetime="{t_recent}"></time>
      </div>
      <div class="tgme_widget_message_wrap" data-post="zzzdm/101">
        <div class="tgme_widget_message_text">今日福利夸克网盘资源分享 <a href="https://pan.quark.cn/s/abc">下载</a></div>
        <time datetime="{t_recent}"></time>
      </div>
      <div class="tgme_widget_message_wrap" data-post="zzzdm/99">
        <div class="tgme_widget_message_text">超窗旧消息 <a href="https://u.jd.com/OLD99">购买</a></div>
        <time datetime="{t_old}"></time>
      </div>
    </section>
    """
    sess = MagicMock()
    sess.get.return_value = _mk_resp(200, tg_html)

    ch = ChannelConfig(
        name="TG_真正值得买",
        site_key="telegram",
        default_url="https://t.me/s/zzzdm",
        params={"tg_channel": "zzzdm"},
        fetch_mode="time_window",
        lookback_seconds=3600,
        max_pages=3,
        network_mode="proxy",
    )
    res = TelegramChannelSource().fetch(FetchContext(channel=ch, session=sess, now_ts=now_ts)).to_dict()
    assert res["status"] == "ok"
    assert res["raw_list_count"] == 3
    assert res["skipped_unsupported"] == 1  # pan.quark.cn
    assert res["skipped_out_of_window"] == 1  # t_old
    assert len(res["records"]) == 1
    rec = res["records"][0]
    assert res["records"][0]["source_item_id"] == "zzzdm_100"
    assert rec["image_url"] == "https://cdn.t.me/prod100.jpg"
    assert "avatar.jpg" not in rec["tutorial_images"]


def test_lanpixia_source_pairing_pagination_filtering_and_errors():
    now_ts = 1_760_000_000.0
    t_base = int(now_ts)

    # 1) 测试 362 型（先文后图 + msg_type=47 分隔 + 跨页翻页 + 混发 vip.com + <...> 文本 + known_ids + 闲聊过滤）
    page1_msgs = [
        # 最新闲聊无锚点（应计入 skipped_no_detail）
        {"id": "109", "msg_type": 1, "content": "姐妹们今晚还有好价吗", "send_create": t_base - 30},
        # 群内混发唯品会链接（即使群配置 platform=pinduoduo 也必须拦截 -> skipped_unsupported）
        {"id": "108", "msg_type": 1, "content": "唯品会特卖 49元\nhttps://t.vip.com/qmieIj", "send_create": t_base - 60},
        # 已知 ID（应计入 skipped_known）
        {"id": "107", "msg_type": 1, "content": "已知商品 9.9元\nhttps://p.pinduoduo.com/KNOWN1", "send_create": t_base - 90},
        # 先文后图模式 + 包含 <10元 尖括号文案（需安全保留链接）
        {"id": "106", "msg_type": 3, "bigurl": "//wechat.lanpixia.com/img106", "send_create": t_base - 115},
        {"id": "105", "msg_type": 1, "content": "欧莱雅洁面\n到手<10元 领券https://p.pinduoduo.com/SAFE1 >包邮", "send_create": t_base - 120},
        {"id": "104", "msg_type": 47, "content": "", "send_create": t_base - 125},
        # 跨页边界：本页最旧是一条文本（t_base - 3550），配图落在第 2 页末尾（send_create 更早但仍在 60s 缓冲内）
        {"id": "103", "msg_type": 1, "content": "可复美次抛 19.9元\n下单：https://p.pinduoduo.com/CROSS1", "send_create": t_base - 3550},
    ]
    page2_msgs = [
        # 归属于第 1 页末尾文本 103 的先发配图（比文本早 5 秒，位于第 2 页）
        {"id": "102", "msg_type": 3, "bigurl": "//wechat.lanpixia.com/img102", "send_create": t_base - 3555},
        # 超出 1 小时 lookback_seconds 的旧消息（应计入 skipped_out_of_window）
        {"id": "101", "msg_type": 1, "content": "过期好价 5.9元\nhttps://p.pinduoduo.com/OLD1", "send_create": t_base - 4000},
    ]

    captured_calls = []

    def fake_lpx_get(url, **kw):
        captured_calls.append({"url": url, "params": dict(kw.get("params") or {}), "headers": dict(kw.get("headers") or {})})
        p = kw.get("params") or {}
        if p.get("send_create") == t_base - 3550:
            return _mk_resp(200, json_data={"status": len(page2_msgs), "min": t_base - 4000, "max": t_base - 3555, "result": page2_msgs})
        return _mk_resp(200, json_data={"status": len(page1_msgs), "min": t_base - 3550, "max": t_base - 30, "result": page1_msgs})

    sess = MagicMock()
    sess.get.side_effect = fake_lpx_get
    ch_362 = ChannelConfig(
        name="蓝皮虾_PDD买手精选",
        site_key="lanpixia",
        default_url="https://www.lanpixia.com/groupDetail/?platform=pinduoduo&source_id=362&sourceType=group",
        params={"source_id": 362, "platform": "pinduoduo", "page_size": 50},
        fetch_mode="time_window",
        lookback_seconds=3600,
        max_pages=3,
        detail_delay_seconds=0.0,
    )
    res = LanpixiaSource().fetch(
        FetchContext(channel=ch_362, session=sess, known_ids={"362_107"}, now_ts=now_ts)
    ).to_dict()

    assert res["status"] == "ok"
    assert res["pages_crawled"] == 2
    assert res["raw_list_count"] == 6  # 109, 108, 107, 105, 103, 101
    assert res["skipped_no_detail"] == 1  # 109
    assert res["skipped_unsupported"] == 1  # 108 (t.vip.com)
    assert res["skipped_known"] == 1  # 107
    assert res["skipped_out_of_window"] == 1  # 101
    assert len(res["records"]) == 2
    assert captured_calls[0]["headers"]["x-appid"] == "2104152554"
    assert captured_calls[1]["params"]["send_create"] == t_base - 3550

    rec_new, rec_cross = res["records"][0], res["records"][1]
    assert rec_new["source_item_id"] == "362_105"
    assert rec_new["platform"] == "pdd"
    assert rec_new["image_url"] == "https://wechat.lanpixia.com/img106"
    assert any(lk["url"] == "https://p.pinduoduo.com/SAFE1" for lk in rec_new["extracted_links"])
    assert rec_cross["source_item_id"] == "362_103"
    assert rec_cross["image_url"] == "https://wechat.lanpixia.com/img102"

    # 2) 测试「先图后文」多条接近消息（如 277/128/202 群），不串图并正确识别 JD
    jd_msgs = [
        {"id": "201", "msg_type": 3, "bigurl": "//wechat.lanpixia.com/jd1", "send_create": t_base - 102},
        {"id": "202", "msg_type": 1, "content": "京东维达抽纸 19.9元\nhttps://u.jd.com/JDTEST1", "send_create": t_base - 100},
        {"id": "203", "msg_type": 3, "bigurl": "//wechat.lanpixia.com/jd2", "send_create": t_base - 92},
        {"id": "204", "msg_type": 1, "content": "京东清风纸巾 29.9元\nhttps://u.jd.com/JDTEST2", "send_create": t_base - 90},
    ]
    sess_jd = MagicMock()
    sess_jd.get.return_value = _mk_resp(200, json_data={"status": 4, "min": t_base - 102, "max": t_base - 90, "result": jd_msgs})
    ch_202 = ChannelConfig(
        name="蓝皮虾_JD精选首发",
        site_key="lanpixia",
        default_url="https://www.lanpixia.com/groupDetail/?platform=jingdong&source_id=202&sourceType=group",
        params={"source_id": 202, "platform": "jingdong", "page_size": 50},
        fetch_mode="time_window",
        lookback_seconds=3600,
        max_pages=2,
        detail_delay_seconds=0.0,
    )
    res_jd = LanpixiaSource().fetch(FetchContext(channel=ch_202, session=sess_jd, now_ts=now_ts)).to_dict()
    assert res_jd["status"] == "ok"
    assert len(res_jd["records"]) == 2
    by_sid = {r["source_item_id"]: r for r in res_jd["records"]}
    assert by_sid["202_202"]["image_url"] == "https://wechat.lanpixia.com/jd1"
    assert by_sid["202_204"]["image_url"] == "https://wechat.lanpixia.com/jd2"
    assert by_sid["202_204"]["platform"] == "jd"

    # 3) Fail-Closed 异常与合法空群边界
    sess_err_appid = MagicMock()
    sess_err_appid.get.return_value = _mk_resp(200, json_data={"status": -8040, "result": "APPID 请求头不能为空"})
    r_appid = LanpixiaSource().fetch(FetchContext(channel=ch_202, session=sess_err_appid, now_ts=now_ts)).to_dict()
    assert r_appid["status"] == "error"

    sess_login = MagicMock()
    sess_login.get.return_value = _mk_resp(200, json_data={"action": "login", "status": 0, "result": []})
    r_login = LanpixiaSource().fetch(FetchContext(channel=ch_202, session=sess_login, now_ts=now_ts)).to_dict()
    assert r_login["status"] == "error"

    sess_429 = MagicMock()
    sess_429.get.return_value = _mk_resp(429, "Too Many Requests")
    r_429 = LanpixiaSource().fetch(FetchContext(channel=ch_202, session=sess_429, now_ts=now_ts)).to_dict()
    assert r_429["status"] == "error"
    assert r_429["rate_limited"] is True

    sess_empty = MagicMock()
    sess_empty.get.return_value = _mk_resp(200, json_data={"status": 0, "result": []})
    r_empty = LanpixiaSource().fetch(FetchContext(channel=ch_202, session=sess_empty, now_ts=now_ts)).to_dict()
    assert r_empty["status"] == "ok"
    assert r_empty["raw_list_count"] == 0
    assert r_empty["allow_empty_ok"] is False


def test_ithome_lapin_ajax_pagination_and_app_link_exclusion():
    now_ts = 1_760_000_000.0
    cn_tz = datetime.timezone(datetime.timedelta(hours=8))
    ot1 = datetime.datetime.fromtimestamp(now_ts - 3600, tz=cn_tz).strftime("%Y-%m-%dT%H:%M:%S+08:00")
    ot2 = datetime.datetime.fromtimestamp(now_ts - 7200, tz=cn_tz).strftime("%Y-%m-%dT%H:%M:%S+08:00")

    page1_html = f"""
    <ul class="bl">
      <li data-ot="{ot1}">
        <a class="img" href="/0/800/111.htm"><img data-original="https://img.ithome.com/111.jpg"></a>
        <a class="title" href="/0/800/111.htm">京东精选好物 29.9元</a>
      </li>
    </ul>
    """
    more_html = f"""
    <li data-ot="{ot2}">
      <a class="img" href="/0/800/222.htm"><img src="https://img.ithome.com/222.jpg"></a>
      <a class="title" href="/0/800/222.htm">天猫精选好物 19.9元</a>
    </li>
    """
    det_html_111 = """
    <div id="paragraph">
      <p>满100减50元，领券下单实付29.9元：<a href="https://u.jd.com/IT111">点此购买</a></p>
      <p><a href="https://go.ruanmei.com/url.aspx?linkid=797">下载辣品App</a></p>
      <p class="ad-tips">广告声明：文内含对外跳转链接</p>
    </div>
    """
    det_html_222 = """
    <div id="paragraph">
      <p>立减10元实付19.9元包邮：<a href="https://uland.taobao.com/item/edetail?id=IT222">点此领券</a></p>
    </div>
    """

    sess = MagicMock()
    sess.get.side_effect = lambda url, **kw: _mk_resp(
        200,
        det_html_111 if "111.htm" in url else (det_html_222 if "222.htm" in url else page1_html),
    )
    sess.post.return_value = _mk_resp(200, json_data={"success": True, "content": {"count": 1, "html": more_html}})

    ch = ChannelConfig(
        name="IT之家辣品_好物",
        site_key="ithome_lapin",
        default_url="https://digi.ithome.com/lapin",
        fetch_mode="time_window",
        lookback_seconds=172800,
        max_pages=2,
        max_details=10,
        detail_delay_seconds=0.0,
    )
    res = IthomeLapinSource().fetch(FetchContext(channel=ch, session=sess, now_ts=now_ts)).to_dict()
    assert res["status"] == "ok"
    assert res["pages_crawled"] == 2
    assert len(res["records"]) == 2
    urls_111 = [lk["url"] for lk in res["records"][0]["extracted_links"]]
    assert "https://u.jd.com/IT111" in urls_111
    assert not any("go.ruanmei.com" in u for u in urls_111)
    assert "广告声明" not in res["records"][0]["tutorial_text"]


def test_kiees_and_niuza_empire_deal_sources():
    index_html = """
    <div id="home-left">
      <div class="postbox">
        <h2><a href="/2019/05/01/991.html">老爆款回炉牛奶 <span>29.9元</span></a></h2>
        <img src="https://img.test/991.jpg">
        <a class="imlink_gobuy" href="https://u.jd.com/KIEES991">直达</a>
      </div>
      <div class="postbox">
        <h2><a href="/2024/01/01/992.html">苏宁易购特价电视 <span>999元</span></a></h2>
        <a class="imlink_gobuy" href="https://product.suning.com/992.html">直达</a>
      </div>
    </div>
    <div id="sidebar">侧边栏</div>
    """
    det_html = """
    <html><body>
      <div id="sidebar"><a href="https://s.click.taobao.com/SIDEBAR_NOISE">广告</a></div>
      <div class="postsingle">
        <a id="shop_url" class="tracklink" href="https://u.jd.com/KIEES991">购买链接</a>
        <div class="entry-content">满59减30元，plus实付29.9元包邮</div>
      </div>
    </body></html>
    """
    hot_p1 = """
    <ul>
      <li class="list">
        <h2><a href="/2025/02/02/881.html">牛杂热榜商品 <span>19.9元</span></a></h2>
        <img src="https://img.test/881.jpg">
        <a class="imlink_gobuy" href="https://uland.taobao.com/item/edetail?id=NIUZA881">购买</a>
      </li>
    </ul>
    """
    sess = MagicMock()
    sess.get.side_effect = lambda url, **kw: _mk_resp(
        200,
        det_html if url.endswith(".html") and "/20" in url else (index_html if "kiees.com" in url else hot_p1),
    )

    ch_kiees = ChannelConfig(
        name="发现值得买_首页",
        site_key="kiees",
        default_url="http://www.kiees.com/index.html",
        params={"mode": "index"},
        fetch_mode="full_sweep",
        use_fetch_time_as_publish_time=True,
        max_pages=1,
        max_details=10,
        detail_delay_seconds=0.0,
        close_connection=True,
    )
    res_k = KieesSource().fetch(FetchContext(channel=ch_kiees, session=sess)).to_dict()
    assert res_k["status"] == "ok"
    assert res_k["skipped_unsupported"] == 1  # suning.com filtered
    assert len(res_k["records"]) == 1
    assert isinstance(res_k["records"][0]["publish_ts"], float)
    assert res_k["records"][0]["publish_ts"] > 1_700_000_000
    assert "publish_time" not in res_k["records"][0]
    assert not any("SIDEBAR_NOISE" in lk["url"] for lk in res_k["records"][0]["extracted_links"])

    ch_niuza = ChannelConfig(
        name="牛杂网_24H热榜",
        site_key="niuza",
        default_url="https://www.niuza.com/hot_1",
        params={"mode": "hot_1"},
        fetch_mode="full_sweep",
        use_fetch_time_as_publish_time=True,
        max_pages=1,
        max_details=10,
        detail_delay_seconds=0.0,
        close_connection=True,
    )
    res_n = NiuzaSource().fetch(FetchContext(channel=ch_niuza, session=sess)).to_dict()
    assert res_n["status"] == "ok"
    assert len(res_n["records"]) == 1
    assert res_n["records"][0]["source_site"] == "niuza"


def test_zdzdm_and_baicaio_sources_scope_and_302_unwrap():
    # 1. ZdzdmSource: 仅解析 <article> 并过滤非淘京拼来源 + 隔离右侧边栏广告
    zdz_list = """
    <article class="zd-deal"><a href="/p/71"><h2 class="zd-deal-title">舒肤佳香皂<span class="zd-content-price">12.9元</span></h2><img src="https://img.test/71.jpg"></a></article>
    <article class="zd-deal"><a href="/p/72"><h2 class="zd-deal-title">苏宁电器<span class="zd-content-price">299元</span></h2></a></article>
    """
    zdz_det_71 = """
    <main>
      <article>
        <span class="zd-article-origin">来源：京东自营</span>
        <time datetime="2026-11-20T10:00:00+08:00"></time>
        <div class="zd-article-actions"><a href="https://u.jd.com/ZDZ71">前往购买&gt;</a></div>
        <div class="zd-rich">满20减7元券后12.9元包邮</div>
      </article>
      <aside class="sidebar"><a href="https://s.click.taobao.com/SIDEBAR_AD">右侧推广广告</a></aside>
    </main>
    """
    zdz_det_72 = "<article><span class=\"zd-article-origin\">来源：苏宁易购</span><div class=\"zd-rich\">优惠描述</div></article>"

    sess_zdz = MagicMock()
    sess_zdz.get.side_effect = lambda url, **kw: _mk_resp(
        200, zdz_det_71 if "/p/71" in url else (zdz_det_72 if "/p/72" in url else zdz_list)
    )
    ch_zdz = ChannelConfig(
        name="真的值得买_国内优惠",
        site_key="zdzdm",
        default_url="https://www.zdzdm.com/youhui",
        max_details=10,
        detail_delay_seconds=0.0,
    )
    res_z = ZdzdmSource().fetch(FetchContext(channel=ch_zdz, session=sess_zdz)).to_dict()
    assert res_z["status"] == "ok"
    assert res_z["skipped_unsupported"] == 1
    assert len(res_z["records"]) == 1
    assert not any("SIDEBAR_AD" in lk["url"] for lk in res_z["records"][0]["extracted_links"])
    assert any("u.jd.com/ZDZ71" in lk["url"] for lk in res_z["records"][0]["extracted_links"])

    # 2. BaicaioSource: 忽略导航 orig-show-id-3，兼容省略 </li> 的多条 /nice/，提取 biaoqian 真实商城并解包 tgo 302 跳转
    bc_nice_list = """
    <ul class="J_item">
      <li class="item"><a href="https://www.baicaio.com/item/301.html"><img src="https://img.test/301.jpg"></a><div class="title"><a>清风卷纸</a></div><div class="user"><span>5分钟前</span></div>
      <li class="item"><a href="https://www.baicaio.com/item/302.html"></a><div class="title"><a>唯品会背包</a></div></li>
    </ul>
    """
    bc_hour_empty = """
    <ul class="list mt-20"><!--列表循环start--><!--列表循环end--></ul>
    <div class="mt-40 hour-page"><a href="https://www.baicaio.com/hour-index-hour-20261120220000">前一小时</a></div>
    """
    bc_hour_prev = """
    <ul class="list mt-20">
      <li class="clearfix">
        <a href="https://www.baicaio.com/item/301.html" title="小时榜清风卷纸"><img src="https://img.test/301.jpg"></a>
        <p class="fc-red">￥19.9</p>
      </li>
    </ul>
    """
    bc_det_301 = """
    <nav><a href="https://www.baicaio.com/orig-show-id-3">天猫商城（全站固定导航）</a></nav>
    <h1>清风卷纸 <span class="fc-red">19.9元</span></h1>
    <div class="mt-15 biaoqian"><a title="商城：京东商城">京东</a></div>
    <span>发表时间：2026-11-20 12:00</span>
    <a class="btn-3" href="/?m=item&a=tgo&to=abc">去购买</a>
    <!--正文start-->
    <p>领券满29减10元，实付19.9元：<a href="/?m=item&a=tgo&to=abc">购买</a></p>
    <!--正文end-->
    """
    bc_det_302 = """
    <h1>唯品会背包</h1>
    <div class="mt-15 biaoqian"><a title="商城：唯品会">唯品会</a></div>
    <!--正文start--><p>特卖</p><!--正文end-->
    """

    def fake_bc_get(url, **kw):
        if "a=tgo" in url:
            return _mk_resp(302, "", headers={"Location": "https://u.jd.com/BAICAIO_REAL"})
        if "301.html" in url:
            return _mk_resp(200, bc_det_301)
        if "302.html" in url:
            return _mk_resp(200, bc_det_302)
        if "hour-index-hour-" in url:
            return _mk_resp(200, bc_hour_prev)
        if url.endswith("/hour/"):
            return _mk_resp(200, bc_hour_empty)
        return _mk_resp(200, bc_nice_list)

    sess_bc = MagicMock()
    sess_bc.get.side_effect = fake_bc_get
    ch_bc = ChannelConfig(
        name="白菜哦_编辑推荐",
        site_key="baicaio",
        default_url="https://www.baicaio.com/nice/",
        params={"mode": "nice"},
        max_details=10,
        detail_delay_seconds=0.0,
    )
    res_bc = BaicaioSource().fetch(FetchContext(channel=ch_bc, session=sess_bc)).to_dict()
    assert res_bc["status"] == "ok"
    assert res_bc["raw_list_count"] == 2
    assert res_bc["skipped_unsupported"] == 1
    assert len(res_bc["records"]) == 1
    rec_bc = res_bc["records"][0]
    assert rec_bc["mall_name"] == "京东商城"
    assert any(lk["url"] == "https://u.jd.com/BAICAIO_REAL" for lk in rec_bc["extracted_links"])
    assert not any("a=tgo" in lk["url"] for lk in rec_bc["extracted_links"])

    # 验证 /hour/ 在当前小时无数据时自动回溯「前一小时」榜单
    ch_hour = ChannelConfig(
        name="白菜哦_小时榜",
        site_key="baicaio",
        default_url="https://www.baicaio.com/hour/",
        params={"mode": "hour"},
        fetch_mode="full_sweep",
        use_fetch_time_as_publish_time=True,
        max_details=10,
        detail_delay_seconds=0.0,
    )
    res_hour = BaicaioSource().fetch(FetchContext(channel=ch_hour, session=sess_bc)).to_dict()
    assert res_hour["status"] == "ok"
    assert res_hour["pages_crawled"] == 2
    assert len(res_hour["records"]) == 1
    assert isinstance(res_hour["records"][0]["publish_ts"], float)
    assert res_hour["records"][0]["publish_ts"] > 1_700_000_000
    assert "publish_time" not in res_hour["records"][0]

    # 验证合法空小时页面（无“前一小时”链接时）亦保持 status="ok" 不误报异常
    sess_empty_hour = MagicMock()
    sess_empty_hour.get.return_value = _mk_resp(200, '<ul class="list mt-20"></ul>')
    res_empty = BaicaioSource().fetch(FetchContext(channel=ch_hour, session=sess_empty_hour)).to_dict()
    assert res_empty["status"] == "ok"
    assert res_empty["records"] == []


# ------------------------------------------------------------------------------
# 4. 调度管道策略闭环与孤立会话验证
# ------------------------------------------------------------------------------
def _patch_pipeline_log_paths(monkeypatch, tmp_path) -> None:
    import sys

    for mod_name in ("mobile_web.services.deal_pipeline", "services.deal_pipeline"):
        mod = sys.modules.get(mod_name)
        if mod is None:
            continue
        monkeypatch.setattr(mod.time, "sleep", lambda _: None, raising=False)
        monkeypatch.setattr(mod, "STATS_SNAPSHOT_PATH", str(tmp_path / "stats.json"), raising=False)
        monkeypatch.setattr(mod, "LATEST_OPS_REPORT_PATH", str(tmp_path / "ops.json"), raising=False)
        monkeypatch.setattr(mod, "OPS_REPORT_HISTORY_JSONL", str(tmp_path / "ops_hist.jsonl"), raising=False)
        monkeypatch.setattr(mod, "ERROR_LOG_JSONL_PATH", str(tmp_path / "errors.jsonl"), raising=False)
    for repo_mod_name in ("mobile_web.repositories.deal_raw_pool_repo", "repositories.deal_raw_pool_repo"):
        rmod = sys.modules.get(repo_mod_name)
        if rmod is not None:
            monkeypatch.setattr(rmod, "ERROR_LOG_JSONL_PATH", str(tmp_path / "errors.jsonl"), raising=False)


def test_pipeline_isolated_sessions_policy_flags_and_error_tracking(monkeypatch, tmp_path):
    _patch_pipeline_log_paths(monkeypatch, tmp_path)

    created_sessions = []

    def fake_factory(ch: ChannelConfig):
        s = MagicMock()
        s.network_mode = ch.network_mode
        s.close_connection = ch.close_connection
        created_sessions.append(s)
        return s

    class _SweepOkSource(BaseDealSource):
        site_key = "kiees"

        def fetch(self, ctx: FetchContext) -> FetchResult:
            return FetchResult(
                status="ok",
                http_status=200,
                request_url=ctx.channel.default_url,
                elapsed_ms=2.0,
                raw_list_count=2,
                sweep_completed=True,
                touch_ids=["k1"],
                records=[{
                    "source_site": "kiees",
                    "source_item_id": "k2",
                    "title": "好价测试品",
                    "publish_time": "2019-01-01 00:00:00",  # 应被策略时间覆盖
                    "tutorial_text": "领券拍下立减20元实付9.9元",
                    "extracted_links": [{"url": "https://u.jd.com/k2"}],
                    "has_full_detail": True,
                }],
            )

    class _FailNoRateLimitSource(BaseDealSource):
        site_key = "zdzdm"

        def fetch(self, ctx: FetchContext) -> FetchResult:
            return FetchResult(
                status="error",
                http_status=500,
                request_url=ctx.channel.default_url,
                elapsed_ms=1.0,
                sweep_completed=True,  # 即使返回 True，status="error" 也不得触发缺失淘汰
                rate_limited=False,
                detail_errors=[{"error": "HTTP 500", "http_status": 500, "error_type": "HTTP_500"}],
            )

    channels = [
        ChannelConfig(
            name="发现值得买_全量策略测试",
            site_key="kiees",
            default_url="http://www.kiees.com/index.html",
            fetch_mode="full_sweep",
            use_fetch_time_as_publish_time=True,
            expire_missing_on_sweep=True,
            max_age_days=5.0,
            close_connection=True,
            sleep_after=0.0,
        ),
        ChannelConfig(
            name="真的值得买_500失败测试",
            site_key="zdzdm",
            default_url="https://www.zdzdm.com/youhui",
            expire_missing_on_sweep=True,
            sleep_after=0.0,
        ),
    ]

    touch_calls = []
    save_calls = []
    expire_calls = []

    repo = MagicMock()
    repo.get_existing_detailed_ids.return_value = set()
    repo.generate_pool_summary.return_value = {"total_records": 1}
    repo.touch_seen.side_effect = lambda *a, **kw: touch_calls.append((a, kw)) or 1
    repo.save_batch.side_effect = lambda recs, **kw: (save_calls.append((recs, kw)) or {"inserted": len(recs), "updated": 0})
    repo.expire_missing_from_full_sweep.side_effect = lambda **kw: expire_calls.append(kw) or {"raw_expired": 0, "formal_expired": 0}

    out = dp_mod.run_fetch_stage(
        repo=repo,
        session=None,
        cycle_num=1,
        channels=channels,
        channel_last_run={},
        source_registry={
            "kiees": _SweepOkSource(),
            "zdzdm": _FailNoRateLimitSource(),
        },
        session_factory=fake_factory,
    )

    # 1. 验证每个频道创建独立 Session 并确定性关闭
    assert len(created_sessions) == 2
    assert all(s.close.call_count == 1 for s in created_sessions)

    # 2. 验证 use_fetch_time_as_publish_time 覆盖时间并向 touch_seen/save_batch 透传策略参数
    saved_recs, saved_kw = next((r, k) for r, k in save_calls if r)
    assert isinstance(saved_recs[0]["publish_ts"], float)
    assert saved_recs[0]["publish_ts"] > 1_700_000_000
    assert "publish_time" not in saved_recs[0]
    assert saved_kw["refresh_publish_time"] is True
    assert saved_kw["max_age_days"] == 5.0
    assert touch_calls[0][1]["refresh_publish_time"] is True
    assert touch_calls[0][1]["max_age_days"] == 5.0

    # 3. 只有全量成功频道触发 expire_missing_from_full_sweep；500 失败频道绝不误杀旧品
    assert len(expire_calls) == 1
    assert expire_calls[0]["channel"] == "发现值得买_全量策略测试"

    # 4. 非限流 status="error" 正确汇报为 error 并累计连续失败
    by_task = {t["task_name"]: t for t in out["tasks"]}
    assert by_task["真的值得买_500失败测试"]["status"] == "error"
    assert by_task["真的值得买_500失败测试"]["consecutive_failures"] == 1


# ------------------------------------------------------------------------------
# 5. 收口整合回归验证（平台门禁 / 特惠采采 / 逛丢 / 好单库 / 并发调度 / 重置清洗库）
# ------------------------------------------------------------------------------
def test_confirmed_unsupported_platform_filter_prevents_false_kills():
    assert is_confirmed_unsupported_deal(platform_code="vip") is True
    assert is_confirmed_unsupported_deal(mall_name="美团") is True
    assert is_confirmed_unsupported_deal(mall_name="唯品会") is True
    assert is_confirmed_unsupported_deal(mall_name="亚马逊中国") is True
    assert is_confirmed_unsupported_deal(
        mall_name="",
        links=[{"url": "https://iguangdiu.com/to.php?u=https%3A%2F%2Fclick.meituan.com%2Ft%3Ft%3D9"}],
    ) is True

    assert is_confirmed_unsupported_deal(platform_code="jd") is False
    assert is_confirmed_unsupported_deal(platform_code="pdd") is False
    assert is_confirmed_unsupported_deal(platform_code="tb") is False
    assert is_confirmed_unsupported_deal(mall_name="京东自营") is False
    assert is_confirmed_unsupported_deal(mall_name="天猫超市") is False
    assert is_confirmed_unsupported_deal(
        mall_name="肯德基官方旗舰店",
        links=[{"url": "https://s.click.taobao.com/t?e=1"}],
    ) is False

    # 未知商城或未知第三方短链绝不能误杀
    assert is_confirmed_unsupported_deal(
        mall_name="某品牌官方商城",
        links=[{"url": "https://llipin.cn/3IVaPCR"}],
    ) is False
    assert is_confirmed_unsupported_deal(mall_name="", links=[{"url": "https://u.jd.com/oONAYrQ"}]) is False


def test_tehuicaicai_skips_known_drops_shell_full_sweep_and_watermark():
    from services.deal_sources import TehuicaicaiSource

    list_payload = {
        "code": "OK",
        "data": {
            "items": [
                {"id": 1001, "title": "已知商品 250ml/盒", "platform_code": "jd", "platform_name": "京东", "display_price": "9.9"},
                {"id": 1002, "title": "唯品会女装", "platform_code": "vip", "platform_name": "唯品会", "display_price": "99"},
                {"id": 1003, "title": "无详情空壳商品", "platform_code": "jd", "platform_name": "京东", "display_price": "19.9"},
                {"id": 1004, "title": "优质牛奶", "platform_code": "jd", "platform_name": "京东", "display_price": "29.9"},
            ],
            "pagination": {"page": 1, "total": 4, "has_next": False},
        },
    }
    detail_called = []

    def fake_get(url, headers=None, timeout=15.0):
        if "home-products" in url:
            return _mk_resp(200, json_data=list_payload)
        if "/products/1003/" in url:
            detail_called.append("1003")
            return _mk_resp(200, json_data={
                "code": "OK",
                "data": {"id": 1003, "title": "无详情空壳商品", "platform_code": "jd", "material_info": {}},
            })
        if "/products/1004/" in url:
            detail_called.append("1004")
            return _mk_resp(200, json_data={
                "code": "OK",
                "data": {
                    "id": 1004,
                    "title": "优质牛奶",
                    "platform_code": "jd",
                    "platform_name": "京东",
                    "material_info": {
                        "command_text": "领劵：https://u.jd.com///oaNLA4B\n【京东】优质牛奶\n下单：https://u.jd.com/oaNj0X8\n数量1 付29.9",
                        "purchase_url": "https://u.jd.com/oaNj0X8",
                        "coupon_urls": ["https://u.jd.com/oaNLA4B"],
                    },
                },
            })
        return _mk_resp(404)

    sess = MagicMock()
    sess.get.side_effect = fake_get
    ch = ChannelConfig(
        name="特惠采采_首页精选",
        site_key="tehuicaicai",
        default_url="https://xhhcds.cn/",
        params={"channel": "home", "page_size": 50, "auto_paginate": True},
        fetch_mode="full_sweep",
        max_pages=5,
        max_details=10,
        detail_delay_seconds=0.0,
    )
    res = TehuicaicaiSource().fetch(FetchContext(channel=ch, session=sess, known_ids={"1001"})).to_dict()
    assert res["status"] == "ok"
    assert detail_called == ["1003", "1004"]
    assert res["skipped_known"] == 1
    assert res["skipped_unsupported"] == 1
    assert res["skipped_no_detail"] == 1
    assert len(res["records"]) == 1
    urls = [lk["url"] for lk in res["records"][0]["extracted_links"]]
    assert "https://u.jd.com/oaNLA4B" in urls
    assert "https://u.jd.com/oaNj0X8" in urls

    # 全量巡视配额为 0 亦翻至末页回传 touch_ids；single_page 水位线全已知则第 1 页早停
    p1 = [{"id": 2001, "title": "已知商品A", "platform_code": "jd", "platform_name": "京东"}, {"id": 2002, "title": "新商品B", "platform_code": "jd", "platform_name": "京东"}]
    p2 = [{"id": 2003, "title": "新商品C", "platform_code": "jd", "platform_name": "京东"}]
    requested_pages = []

    def fake_page_get(url, headers=None, timeout=15.0):
        if "page=1" in url:
            requested_pages.append(1)
            return _mk_resp(200, json_data={"data": {"items": p1, "pagination": {"page": 1, "has_next": True}}})
        requested_pages.append(2)
        return _mk_resp(200, json_data={"data": {"items": p2, "pagination": {"page": 2, "has_next": False}}})

    sess2 = MagicMock()
    sess2.get.side_effect = fake_page_get
    res_full = TehuicaicaiSource().fetch(
        FetchContext(
            channel=ChannelConfig(
                name="特惠采采_全量", site_key="tehuicaicai", default_url="https://xhhcds.cn/",
                params={"channel": "home", "auto_paginate": True}, fetch_mode="full_sweep",
                max_pages=10, max_details=0, detail_delay_seconds=0.0,
            ),
            session=sess2,
            known_ids={"2001"},
        )
    ).to_dict()
    assert requested_pages == [1, 2]
    assert res_full["sweep_completed"] is True
    assert res_full["touch_ids"] == ["2001"]

    requested_pages.clear()
    res_early = TehuicaicaiSource().fetch(
        FetchContext(
            channel=ChannelConfig(
                name="特惠采采_早停", site_key="tehuicaicai", default_url="https://xhhcds.cn/",
                params={"channel": "home", "auto_paginate": True}, fetch_mode="single_page",
                max_pages=5, max_details=10, detail_delay_seconds=0.0,
            ),
            session=sess2,
            known_ids={"2001", "2002"},
        )
    ).to_dict()
    assert requested_pages == [1]
    assert res_early["records"] == []


def test_guangdiu_dabstract_filtering_and_relative_gophp_unpack():
    from services.deal_sources import GuangdiuSource

    list_html = """
    <div class="gooditem"><a class="goodname" href="detail.php?id=101">已知商品</a><a class="rightmallname">京东</a></div>
    <div class="gooditem"><a class="goodname" href="detail.php?id=102">海底捞</a><a class="rightmallname">美团</a></div>
    <div class="gooditem"><a class="goodname" href="detail.php?id=103">亚马逊</a><a class="innergototobuybtn" href="https://iguangdiu.com/to.php?u=https%3A%2F%2Fwww.amazon.cn%2Fdp%2FB001">直达</a></div>
    <div class="gooditem"><a class="goodname" href="detail.php?id=104">纯图空壳</a><a class="rightmallname">天猫</a></div>
    <div class="gooditem"><a class="goodname" href="detail.php?id=105">相对链商品</a><a class="rightmallname">京东</a><a class="innergototobuybtn" href="go.php?id=105">直达</a></div>
    """
    called_urls = []

    def fake_get(url, headers=None, timeout=15.0):
        called_urls.append(url)
        if "detail.php?id=104" in url:
            return _mk_resp(200, '<div class="dabstract" id="dabstract"><img src="https://img.test/c.jpg"/></div>', url=url)
        if "detail.php?id=105" in url:
            return _mk_resp(
                200,
                '<span class="dinfoweibo"><span class="latesttime">刚刚</span></span>'
                '<div class="dabstract" id="dabstract"><div class="steps"><div>1. 领取满100减40券</div>'
                '<div>2. 实付59元 <a href="https://iguangdiu.com/to.php?u=https%3A%2F%2Fitem.jd.com%2F105.html">加购</a></div></div></div>',
                url=url,
            )
        if "go.php?id=105" in url:
            return _mk_resp(200, "var target = 'https://union-click.jd.com/jdc?e=valid105';", url=url)
        return _mk_resp(200, list_html, url=url)

    sess = MagicMock()
    sess.get.side_effect = fake_get
    ch = ChannelConfig(
        name="逛丢_首页实时流", site_key="guangdiu", default_url="https://guangdiu.com/",
        params={"channel": "latest", "cookie_file": ""}, max_details=10, detail_delay_seconds=0.0,
    )
    res = GuangdiuSource().fetch(FetchContext(channel=ch, session=sess, known_ids={"101"})).to_dict()
    assert res["status"] == "ok"
    assert res["skipped_known"] == 1
    assert res["skipped_unsupported"] == 2
    assert res["skipped_no_detail"] == 1
    assert not any("id=101" in u or "id=102" in u or "id=103" in u for u in called_urls)
    assert not any("go.php?id=104" in u for u in called_urls)
    assert any(u.startswith("https://guangdiu.com/go.php?id=105") for u in called_urls)
    assert len(res["records"]) == 1
    urls = [lk["url"] for lk in res["records"][0]["extracted_links"]]
    assert "go.php?id=105" not in urls
    assert "https://union-click.jd.com/jdc?e=valid105" in urls
    assert "https://item.jd.com/105.html" in urls


def test_haodanku_source_parsing_fliggy_filter_and_touch_ids():
    mock_payload = {
        "code": 200,
        "msg": "SUCCESS",
        "min_id": 2,
        "data": [
            {
                "wire_id": "9001", "platform": "1", "starttime": "1630000000",
                "images": ["https://img.alicdn.com/img1.jpg,https://img.alicdn.com/img2.jpg"],
                "list": [{"content": "【34.9】高洁丝夜安裤20条"}, {"item_id": "bJZkm9ksOhoR707wwZIy7buQtR-ebK049oszM0NnNZQhq"}],
            },
            {
                "wire_id": "9002", "platform": "2", "starttime": "1630000000",
                "images": ["https://img14.360buyimg.com/jd1.jpg"],
                "list": [{"content": "良品铺子凤爪【29.9元】"}, {"item_id": "https://u.jd.com/o1H337p"}],
            },
            {
                "wire_id": "9003", "platform": "3", "starttime": "1630000000",
                "list": [{"content": "泰国普吉岛游"}, {"item_id": "fliggy_xxx"}],
            },
        ],
    }
    sess = MagicMock()
    sess.get.return_value = _mk_resp(200, json_data=mock_payload)
    ch = ChannelConfig(
        name="好单库_淘宝实时线报", site_key="haodanku", default_url="https://www.haodanku.com/activity/tip_off",
        params={"label_id": 10003}, fetch_mode="full_sweep", use_fetch_time_as_publish_time=True, max_pages=1,
    )
    res = HaodankuSource().fetch(FetchContext(channel=ch, session=sess, known_ids={"9002"})).to_dict()
    assert res["status"] == "ok"
    assert res["skipped_unsupported"] == 1
    assert res["skipped_known"] == 1
    assert "9002" in res["touch_ids"]
    assert len(res["records"]) == 1
    rec = res["records"][0]
    assert len(rec["tutorial_images"]) == 2
    assert isinstance(rec["publish_ts"], float)
    assert rec["publish_ts"] > 1_700_000_000
    assert "publish_time" not in rec
    assert any("uland.taobao.com" in lk["url"] for lk in rec["extracted_links"])


def test_haodanku_inline_positions_and_11char_token_and_parsing_truncated_url_and_guangdiu_time():
    from services.deal_sources.parsing import extract_links_images_and_tokens, html_to_tutorial_text
    from services.deal_sources.guangdiu import GuangdiuSource

    # 1. Haodanku: 保留多商品/凑单穿插位置（不污染标题/价格）+ 11位裸淘口令放入 tokens
    mock_payload = {
        "code": 200,
        "msg": "SUCCESS",
        "min_id": 2,
        "data": [
            {
                "wire_id": "9010",
                "platform": "1",
                "starttime": "1630000000",
                "images": ["https://img.alicdn.com/a.jpg"],
                "list": [
                    {"content": "东鹏特饮250ml×24瓶 到手35.9元"},
                    {"item_id": "bJZkm9ksOhoR707wwZIy7buQtR-ebK049oszM0NnNZQhq"},
                    {"content": "👉叠消费券，凑单商品1件"},
                    {"item_id": "JCnV5YILEw9"},
                ],
            }
        ],
    }
    sess = MagicMock()
    sess.get.return_value = _mk_resp(200, json_data=mock_payload)
    ch = ChannelConfig(
        name="好单库_淘宝实时线报", site_key="haodanku", default_url="https://www.haodanku.com/activity/tip_off",
        params={"label_id": 10003}, fetch_mode="full_sweep", max_pages=1,
    )
    res_hdk = HaodankuSource().fetch(FetchContext(channel=ch, session=sess)).to_dict()
    assert len(res_hdk["records"]) == 1
    r_hdk = res_hdk["records"][0]
    assert r_hdk["title"] == "东鹏特饮250ml×24瓶 到手35.9元"
    assert "￥JCnV5YILEw9￥" in r_hdk["extracted_tokens"]
    assert not any("JCnV5YILEw9" in lk.get("url", "") for lk in r_hdk["extracted_links"])
    tut_lines = r_hdk["tutorial_text"].splitlines()
    assert tut_lines.index("https://uland.taobao.com/item/edetail?id=bJZkm9ksOhoR707wwZIy7buQtR-ebK049oszM0NnNZQhq") < tut_lines.index("👉叠消费券，凑单商品1件")
    assert tut_lines.index("👉叠消费券，凑单商品1件") < tut_lines.index("￥JCnV5YILEw9￥")

    # 2. parsing.py: <a> 展示文本为截断前缀 URL 时仅输出/抽取完整 href，绝不重复产出残缺 raw_url
    full_cpn = "https://coupon.m.jd.com/coupons/show.action?linkKey=AAROH_xIpeffAs_-naABEFoeOj-9iMlEY&to=m.jd.com"
    trunc_cpn = "https://coupon.m.jd.com/coupons/show.action?linkKey=AAROH_xIpeffAs_-naABEF..."
    frag_html = f'<p>先领券：<a href="{full_cpn}">{trunc_cpn}</a> 再拍商品：<a href="https://u.jd.com/o6VybgQ">直达</a></p>'
    links, _imgs, _toks = extract_links_images_and_tokens(frag_html)
    assert [lk["url"] for lk in links] == [full_cpn, "https://u.jd.com/o6VybgQ"]
    txt = html_to_tutorial_text(frag_html)
    assert full_cpn in txt
    assert trunc_cpn not in txt
    assert f"({full_cpn})" not in txt

    # 3. guangdiu: 相对时间如“7分钟前”确定性规范化为 UTC ISO 字符串
    list_html = '<div class="gooditem"><a class="goodname" href="detail.php?id=201">测试好价牛奶</a><a class="rightmallname">京东</a><a class="innergototobuybtn" href="https://u.jd.com/ok201">直达</a></div>'
    det_html = '<span class="dinfoweibo"><span class="latesttime">7分钟前</span></span><div class="dabstract" id="dabstract">领券下单实付19.9元</div>'
    gd_sess = MagicMock()
    gd_sess.get.side_effect = lambda url, **_kw: _mk_resp(200, det_html if "detail.php" in url else list_html, url=url)
    gd_ch = ChannelConfig(name="逛丢_首页实时流", site_key="guangdiu", default_url="https://guangdiu.com/", params={"channel": "latest", "cookie_file": ""}, max_details=5, detail_delay_seconds=0.0)
    res_gd = GuangdiuSource().fetch(FetchContext(channel=gd_ch, session=gd_sess)).to_dict()
    assert len(res_gd["records"]) == 1
    assert isinstance(res_gd["records"][0]["publish_ts"], float)
    assert abs(time.time() - res_gd["records"][0]["publish_ts"] - 420.0) < 30.0
    assert "publish_time" not in res_gd["records"][0]


def test_run_fetch_stage_concurrency_cooldown_and_incremental_dedup(monkeypatch, tmp_path):
    import threading
    from services.deal_pipeline import run_fetch_stage
    from services.deal_sources import DEFAULT_CHANNEL_CONFIGS

    _patch_pipeline_log_paths(monkeypatch, tmp_path)

    # 1. 跨站点并发、同站点串行随机轮转
    barrier = threading.Barrier(2, timeout=2.0)
    seen_threads = {}

    class _BarrierSrc(BaseDealSource):
        def fetch(self, ctx: FetchContext) -> FetchResult:
            seen_threads[ctx.channel.site_key] = threading.get_ident()
            barrier.wait()
            return FetchResult(status="ok", http_status=200, request_url=ctx.channel.default_url, elapsed_ms=1.0)

    repo = MagicMock()
    repo.get_existing_detailed_ids.return_value = set()
    repo.save_batch.return_value = {"inserted": 0, "updated": 0}
    repo.generate_pool_summary.return_value = {"total_records": 0}

    run_fetch_stage(
        repo=repo,
        session=MagicMock(),
        cycle_num=1,
        channels=[
            ChannelConfig(name="A", site_key="site_a", default_url="https://a.test", sleep_after=0.0),
            ChannelConfig(name="B", site_key="site_b", default_url="https://b.test", sleep_after=0.0),
        ],
        channel_last_run={},
        source_registry={"site_a": _BarrierSrc(), "site_b": _BarrierSrc()},
    )
    assert seen_threads["site_a"] != seen_threads["site_b"]

    # 2. 逛丢 Captcha 按频道精准冷却（热门榜/小时榜触发验证码不连坐首页实时流），HTTP 429 仍触发站点级冷却且跨站零干扰
    class _GdChannelCaptchaSrc(BaseDealSource):
        site_key = "guangdiu"

        def fetch(self, ctx: FetchContext) -> FetchResult:
            ch_kind = (ctx.channel.params or {}).get("channel")
            if ch_kind in ("hots", "rank"):
                return FetchResult(
                    status="error", http_status=200, request_url=ctx.channel.default_url, elapsed_ms=1.0,
                    raw_list_count=5, rate_limited=True,
                    detail_errors=[{"item_id": "1", "http_status": 200, "error_type": "CaptchaChallengeDetected", "error": "滑块验证"}],
                )
            return FetchResult(status="ok", http_status=200, request_url="https://guangdiu.com/", elapsed_ms=1.0, raw_list_count=10, skipped_known=10)

    class _ThOkSrc(BaseDealSource):
        site_key = "tehuicaicai"

        def fetch(self, ctx: FetchContext) -> FetchResult:
            return FetchResult(status="ok", http_status=200, request_url="https://xhhcds.cn/", elapsed_ms=1.0, raw_list_count=50, skipped_known=50, sweep_completed=True)

    from dataclasses import replace as dc_replace
    gd_th_channels = [
        dc_replace(c, enabled=True)
        for c in DEFAULT_CHANNEL_CONFIGS
        if c.site_key in ("guangdiu", "tehuicaicai")
    ]
    gd_only_channels = [
        dc_replace(c, enabled=True)
        for c in DEFAULT_CHANNEL_CONFIGS
        if c.site_key == "guangdiu"
    ]

    cooldown_map = {}
    out_captcha = run_fetch_stage(
        repo=repo,
        session=MagicMock(),
        cycle_num=1,
        channels=gd_th_channels,
        channel_last_run={},
        site_cooldown_until=cooldown_map,
        source_registry={"guangdiu": _GdChannelCaptchaSrc(), "tehuicaicai": _ThOkSrc()},
    )
    assert "guangdiu" not in cooldown_map
    assert cooldown_map.get("逛丢_热门榜", 0) > 0
    assert cooldown_map.get("逛丢_小时风云榜", 0) > 0
    assert next(t for t in out_captcha["tasks"] if t["task_name"] == "逛丢_首页实时流")["status"] == "success"
    assert next(t for t in out_captcha["tasks"] if t["site_key"] == "tehuicaicai")["status"] == "success"

    # 第二轮：热门榜/小时榜仍在频道冷却期内被跳过，首页实时流照常成功拉取
    out_captcha_r2 = run_fetch_stage(
        repo=repo,
        session=MagicMock(),
        cycle_num=2,
        channels=gd_only_channels,
        channel_last_run={},
        site_cooldown_until=cooldown_map,
        source_registry={"guangdiu": _GdChannelCaptchaSrc()},
    )
    assert next(t for t in out_captcha_r2["tasks"] if t["task_name"] == "逛丢_首页实时流")["status"] == "success"
    assert sum(1 for t in out_captcha_r2["tasks"] if t["status"] == "cooldown_skipped") == 2

    # 3. 站点级 HTTP 429 限流：仍冷却整个站点，同站其余频道 cooldown_skipped 且跨站零干扰
    gd_429_calls = []

    class _Gd429Src(BaseDealSource):
        site_key = "guangdiu"

        def fetch(self, ctx: FetchContext) -> FetchResult:
            gd_429_calls.append(ctx.channel.params.get("channel"))
            return FetchResult(
                status="error", http_status=429, request_url=ctx.channel.default_url, elapsed_ms=1.0,
                raw_list_count=0, rate_limited=True,
                detail_errors=[{"item_id": "1", "http_status": 429, "error_type": "HTTP_429", "error": "Too Many Requests"}],
            )

    site_cooldown_map = {}
    out_429 = run_fetch_stage(
        repo=repo,
        session=MagicMock(),
        cycle_num=3,
        channels=gd_th_channels,
        channel_last_run={},
        site_cooldown_until=site_cooldown_map,
        source_registry={"guangdiu": _Gd429Src(), "tehuicaicai": _ThOkSrc()},
    )
    assert len(gd_429_calls) == 1
    assert site_cooldown_map.get("guangdiu", 0) > 0
    assert next(t for t in out_429["tasks"] if t["site_key"] == "tehuicaicai")["status"] == "success"
    assert sum(1 for t in out_429["tasks"] if t["site_key"] == "guangdiu" and t["status"] == "cooldown_skipped") == 2


def test_repo_stops_perpetual_refetch_of_terminal_failures_and_allows_relisted_disappeared():
    from repositories.deal_raw_pool_repo import DealRawPoolRepository

    raw_col = MagicMock()
    formal_col = MagicMock()
    repo = DealRawPoolRepository(db_instance=SimpleNamespace(get_collection=lambda n: formal_col if "product" in n else raw_col))
    repo._indexes_ready = True

    # 1. get_existing_detailed_ids 屏蔽已定性失败与低分记录，仅放行 UPSTREAM_DISAPPEARED 重新上榜
    raw_col.find.return_value.sort.return_value.limit.return_value = [{"source_item_id": "perm_fail_1"}]
    ids = repo.get_existing_detailed_ids("haodanku", limit=100)
    assert ids == {"perm_fail_1"}
    find_query = raw_col.find.call_args[0][0]
    assert "$or" in find_query
    statuses = find_query["$or"][0]["clean_status"]["$in"]
    assert {"pending", "cleaned_success", "cleaned_low_score"}.issubset(set(statuses))
    assert find_query["$or"][1] == {"clean_status": "cleaned_failed", "clean_error_code": {"$ne": "UPSTREAM_DISAPPEARED"}}

    # 2. save_batch 仅重置因 UPSTREAM_DISAPPEARED 下架后重新上榜的记录，严禁把确定性失败洗回 pending
    raw_col.update_many.return_value = SimpleNamespace(modified_count=0)
    raw_col.bulk_write.return_value = SimpleNamespace(upserted_count=1, modified_count=0)
    repo.save_batch([{
        "source_site": "haodanku",
        "source_channel": "好单库_京东实时线报",
        "source_item_id": "hdk_123",
        "title": "某商品",
        "tutorial_text": "下单 https://u.jd.com/abc123",
    }])
    reset_filter, reset_update = raw_col.update_many.call_args[0]
    assert reset_filter["clean_status"] == "cleaned_failed"
    assert reset_filter["clean_error_code"] == "UPSTREAM_DISAPPEARED"
    assert "ai_clean_status" not in reset_update["$set"]

    # 3. touch_seen 仅刷新在架(pending/cleaned_success)记录，不动已失败归档时间戳
    raw_col.bulk_write.reset_mock()
    raw_col.bulk_write.return_value = SimpleNamespace(matched_count=1)
    repo.touch_seen("haodanku", ["hdk_123"], refresh_publish_time=False)
    touch_ops = raw_col.bulk_write.call_args[0][0]
    assert touch_ops[0]._filter["clean_status"] == {"$in": ["pending", "cleaned_success"]}


def test_repo_touch_seen_expire_sweep_and_reset_raw_collection():
    from models.deal_constants import DEFAULT_NORMAL_RELIABILITY_SCORE, DEFAULT_RELIABLE_SCORE
    from models.product import ProductSummary, get_source_site_name
    from repositories.deal_raw_pool_repo import DealRawPoolRepository, evaluate_quality_signals
    from repositories.product_repo import ProductRepository
    from services.deal_sources import build_deal_record

    # 1. 可靠分基础等级与信源中文名映射（仅活跃 12 站点）
    assert DEFAULT_NORMAL_RELIABILITY_SCORE == 10
    assert DEFAULT_RELIABLE_SCORE == 20
    assert get_source_site_name("tehuicaicai") == "特惠采采"
    assert get_source_site_name("zzzdm") == "值值得买"
    assert get_source_site_name("baicaio") == "白菜哦"
    rec = build_deal_record(
        source_site="tehuicaicai", source_channel="特惠采采_首页精选", source_item_id="5434",
        source_url="https://xhhcds.cn/#/product/5434", title="巧克力500g", tutorial_text="下单：https://u.jd.com/oOELq90",
    )
    assert evaluate_quality_signals(rec)["has_unique_product_anchor"] is True
    assert ProductSummary(platform="jd", goods_id="1", name="P", image_url="u", price=1, original_price=2, deal_source="tehuicaicai", deal_source_name="特惠采采").to_dict()["deal_source_name"] == "特惠采采"
    _doc = {
        "platform": "jd",
        "product_id": "1",
        "deal_source": "tehuicaicai",
        "deal_source_name": "特惠采采",
        "deal_info": {
            "is_deal_tip": True,
            "quality_score": 90,
            "publish_time": "2026-11-18 12:00",
            "deal_price": 19.9,
            "source_site": "tehuicaicai",
            "source_site_name": "特惠采采",
            "source_channel": "特惠采采_首页精选",
            "provider_nickname": "特惠采采-专员3",
            "tutorial_steps": ["领券下单"],
            "coupon_links": [{"label": "5元券", "url": "https://u.jd.com/test"}],
        },
    }
    tip = ProductRepository._extract_deal_tip(_doc)
    assert tip["deal_price"] == 19.9 and "tips_timeline" not in tip

    # 2. touch_seen, expire_missing_from_full_sweep & reset_raw_collection
    raw_col = MagicMock()
    formal_col = MagicMock()
    raw_col.delete_many.return_value = SimpleNamespace(deleted_count=12)
    formal_col.delete_many.return_value = SimpleNamespace(deleted_count=8)
    formal_col.update_many.return_value = SimpleNamespace(modified_count=3)
    raw_col.bulk_write.return_value = SimpleNamespace(matched_count=2)

    repo = DealRawPoolRepository(db_instance=SimpleNamespace(get_collection=lambda n: formal_col if "product" in n else raw_col))
    repo._indexes_ready = True

    fixed_now = datetime.datetime(2026, 11, 20, 7, 0, 0, tzinfo=datetime.timezone.utc)
    assert repo.touch_seen("tehuicaicai", ["5513", "5514"], channel="特惠采采_首页精选", refresh_publish_time=True, max_age_days=7.0, at=fixed_now) == 2
    assert formal_col.update_many.call_count == 1
    active_filter, active_upd = formal_col.update_many.call_args_list[0][0]
    assert active_filter["deal_info.is_deal_tip"] is True
    active_set = active_upd["$set"]
    assert active_set["deal_info.publish_ts"] == fixed_now.timestamp()
    assert active_set["deal_info.last_seen_at"] == fixed_now.replace(tzinfo=None)
    assert "deal_info.updated_at" not in active_set
    assert "deal_info.publish_time" not in active_set

    formal_col.update_many.reset_mock()
    assert repo.touch_seen("guangdiu", ["9999"], channel="逛丢_首页实时流", refresh_publish_time=False, at=fixed_now) == 2
    assert formal_col.update_many.call_count == 0

    formal_col.update_many.reset_mock()
    raw_col.update_many.return_value = SimpleNamespace(modified_count=4)
    exp = repo.expire_missing_from_full_sweep(source_site="haodanku", channel="好单库_京东实时线报", sweep_start_time=datetime.datetime(2026, 11, 20, 8, 0, 0))
    # 全量巡视只收敛初步表待清洗任务，不在拉取阶段立即摘除正式表好价标（由维护线程统一按TTL超期失效）
    assert exp == {"raw_expired": 4, "formal_expired": 0}
    assert formal_col.update_many.call_count == 0

    formal_col.update_many.reset_mock()
    deleted_raw = repo.reset_raw_collection()
    assert deleted_raw == 12
    raw_col.delete_many.assert_called_once_with({})
    del_filter = formal_col.delete_many.call_args[0][0]
    assert {"source": "deal_pool"} in del_filter["$or"]
    upd_filter, upd_doc = formal_col.update_many.call_args[0]
    assert "deal_info" in upd_doc["$unset"] and "deal_source" in upd_doc["$unset"] and "last_clean_source" in upd_doc["$unset"]
    assert {"deal_info": {"$exists": True}} in upd_filter["$or"]


def test_ithome_lapin_strips_sitewide_redpacket_footer():
    from services.deal_sources.ithome_lapin import _clean_ithome_paragraph_html

    sample_html = (
        '<div id="paragraph">'
        '<p>京东【沃隆官方旗舰店】沃隆腰果 2 罐实付 29.9 元。</p>'
        '<p>先领 15 元券：<a href="https://coupon.m.jd.com/coupons/show.action?key=k1&amp;roleId=r1">点此领券</a></p>'
        '<p><a href="https://u.jd.com/5G43ieZ">直达链接</a></p>'
        '<p data-vmark="8b04"><span><strong>京东 11.11 无门槛红包</strong></span> 面额至高 26888 元：<a href="https://u.jd.com/FOYj5JY">点此抽红包</a></p>'
        '<p data-vmark="2828"><span><strong>淘宝 11.11 无门槛红包</strong></span> 面额至高 26888 元：<a href="https://s.click.taobao.com/7NGMyki">点此抽红包</a></p>'
        '<p>广告声明：文内含有的对外跳转链接...</p>'
        '</div>'
    )
    cleaned = _clean_ithome_paragraph_html(sample_html)
    assert "先领 15 元券" in cleaned
    assert "coupon.m.jd.com" in cleaned
    assert "u.jd.com/5G43ieZ" in cleaned
    assert "FOYj5JY" not in cleaned
    assert "7NGMyki" not in cleaned
    assert "无门槛红包" not in cleaned
    assert "广告声明：" not in cleaned


def test_filters_positive_link_overrides_mall_name_and_rejects_image_hash_only_shell():
    # 1. 虽商户标签属于品牌/餐饮名，只要携带淘宝/京东/拼多多正向购买锚点即绝不误杀
    assert is_confirmed_unsupported_deal(
        mall_name="肯德基",
        links=[{"url": "https://s.click.taobao.com/t?e=1"}],
    ) is False
    assert is_confirmed_unsupported_deal(
        mall_name="瑞幸",
        links=[{"url": "https://u.jd.com/abc"}],
    ) is False
    assert is_confirmed_unsupported_deal(mall_name="肯德基") is True

    # 2. 仅包含京东主图哈希 candidate_goods_id 但无任何外部电商链接/口令时，严格视为无效空壳
    hash_only_rec = {
        "has_full_detail": True,
        "candidate_goods_id": "jd_img_hash_0123456789abcdef",
        "tutorial_text": "实付19.9元京东自营包邮",
        "extracted_links": [],
        "extracted_tokens": [],
    }
    assert has_valid_detail_and_tutorial(hash_only_rec) is False


def test_token_ssot_and_publish_time_7digit_iso():
    from models.product import extract_all_tokens

    sample = (
        "苹果手机(iPhone16Pro)优惠：￥Ab12Cd34Ef5￥ "
        "！Ab12Cd34Ef56Gh！ "
        "长串：AbCdEfGhIjKlMnOpQrStUvWx-0123456789abcdef"
    )
    tokens = extract_all_tokens(sample)
    assert "￥Ab12Cd34Ef5￥" in tokens
    assert "！Ab12Cd34Ef56Gh！" in tokens
    assert "AbCdEfGhIjKlMnOpQrStUvWx-0123456789abcdef" in tokens
    assert not any("iPhone16Pro" in tk for tk in tokens)

    expected_ts = datetime.datetime(
        2026, 11, 20, 22, 53, 52, 450000,
        tzinfo=datetime.timezone(datetime.timedelta(hours=8)),
    ).timestamp()
    assert abs(parse_publish_time_epoch("2026-11-20T22:53:52.4500000+08:00") - expected_ts) < 1e-6


def test_guangdiu_network_error_not_rate_limited_and_cookie_guard(tmp_path):
    import os
    from services.deal_sources.guangdiu import (
        DEFAULT_GUANGDIU_COOKIE_FILE,
        GuangdiuSource,
        save_guangdiu_cookies,
    )

    sess_err = MagicMock()
    sess_err.get.side_effect = requests.exceptions.ConnectionError("dns failed")
    ch = ChannelConfig(
        name="逛丢_首页实时流",
        site_key="guangdiu",
        default_url="https://guangdiu.com/",
        params={"channel": "latest", "cookie_file": ""},
    )
    res = GuangdiuSource().fetch(FetchContext(channel=ch, session=sess_err)).to_dict()
    assert res["status"] == "error"
    assert res["rate_limited"] is False

    # WEB_LOG_DIR="-" 保护默认运行时 cookie 文件，同时允许显式写入 tmp_path
    s = requests.Session()
    s.cookies.set("gdhuman", "v1", domain="guangdiu.com", path="/")
    existed_before = os.path.exists(DEFAULT_GUANGDIU_COOKIE_FILE)
    save_guangdiu_cookies(s, DEFAULT_GUANGDIU_COOKIE_FILE)
    assert os.path.exists(DEFAULT_GUANGDIU_COOKIE_FILE) is existed_before

    tmp_cookie = tmp_path / "gd_cookies.json"
    save_guangdiu_cookies(s, str(tmp_cookie))
    assert tmp_cookie.exists()


def test_telegram_nested_div_in_message_text_preserved():
    now_ts = 1_760_000_000.0
    t_recent = datetime.datetime.fromtimestamp(now_ts - 120, tz=datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S+00:00")
    tg_html = f"""
    <section class="tgme_channel_history">
      <div class="tgme_widget_message_wrap" data-post="zzzdm/202">
        <div class="tgme_widget_message_text">
          <div class="nested-quote">优惠说明：领券立减30元</div>
          实付19.9元 <a href="https://u.jd.com/NEST202">立即购买</a>
        </div>
        <time datetime="{t_recent}"></time>
      </div>
    </section>
    """
    sess = MagicMock()
    sess.get.return_value = _mk_resp(200, tg_html)
    ch = ChannelConfig(
        name="TG_NESTED",
        site_key="telegram",
        default_url="https://t.me/s/zzzdm",
        params={"tg_channel": "zzzdm"},
        fetch_mode="time_window",
        lookback_seconds=3600,
        max_pages=1,
        network_mode="proxy",
    )
    res = TelegramChannelSource().fetch(FetchContext(channel=ch, session=sess, now_ts=now_ts)).to_dict()
    assert res["status"] == "ok"
    assert len(res["records"]) == 1
    assert any(lk["url"] == "https://u.jd.com/NEST202" for lk in res["records"][0]["extracted_links"])


def test_haodanku_preserves_prefixed_coupon_urls_for_llm_and_links():
    """好单库 coupon_url 带中文/序号前缀时不得被 startswith('http') 丢弃，须原文进 tutorial_text 并抽入 extracted_links。"""
    u1 = "https://coupon.m.jd.com/coupons/show.action?key=k111&roleId=r111"
    u2 = "https://coupon.m.jd.com/coupons/show.action?key=k222&roleId=r222"
    payload = {
        "code": 200,
        "msg": "SUCCESS",
        "min_id": 2,
        "data": [{
            "wire_id": "1659858",
            "platform": "2",
            "starttime": "1760000000",
            "images": ["https://img14.360buyimg.com/a.jpg"],
            "list": [
                {"content": "①先领优惠券②拍下9.9元"},
                {"item_id": "https://u.jd.com/orX999", "coupon_url": f"领 {u1}"},
                {"content": "备用券", "coupon_url": f"②{u2}"},
            ],
        }],
    }
    sess = MagicMock()
    sess.get.return_value = _mk_resp(200, json_data=payload)
    ch = ChannelConfig(
        name="好单库_京东实时线报",
        site_key="haodanku",
        default_url="https://www.haodanku.com/activity/tip_off",
        params={"label_id": 10004},
        fetch_mode="full_sweep",
        max_pages=1,
    )
    res = HaodankuSource().fetch(FetchContext(channel=ch, session=sess)).to_dict()
    assert res["status"] == "ok"
    rec = res["records"][0]
    assert f"领 {u1}" in rec["tutorial_text"]
    assert f"②{u2}" in rec["tutorial_text"]
    ext_urls = [lk["url"] for lk in rec["extracted_links"]]
    assert u1 in ext_urls
    assert u2 in ext_urls


def test_deal_pipeline_respects_allow_empty_ok_from_baicaio_hour_list(monkeypatch, tmp_path):
    """验证 ListDetailDealSource.allow_empty_ok 透传至 deal_pipeline：正常空榜不得记为 empty_warning。"""
    from services.deal_pipeline import run_fetch_stage
    from services.deal_sources import BaicaioSource, ChannelConfig

    _patch_pipeline_log_paths(monkeypatch, tmp_path)

    empty_hour_html = '<html><body><ul class="list mt-20"></ul></body></html>'
    sess = MagicMock()
    sess.get.return_value = _mk_resp(200, empty_hour_html)
    sess.close = MagicMock()

    ch_empty_ok = ChannelConfig(
        name="白菜哦_小时榜",
        site_key="baicaio",
        default_url="https://www.baicaio.com/hour/",
        params={"mode": "hour"},
        fetch_mode="full_sweep",
        max_pages=1,
        sleep_after=0.0,
    )
    repo = MagicMock()
    repo.col = MagicMock()
    repo.col.count_documents.return_value = 0
    repo.get_existing_detailed_ids.return_value = set()
    repo.save_batch.return_value = {"inserted": 0, "updated": 0}
    repo.touch_seen.return_value = None
    repo.generate_pool_summary.return_value = {"total_records": 0}

    tracker = {}
    res_ok = run_fetch_stage(
        repo=repo,
        channels=[ch_empty_ok],
        channel_last_run={},
        source_registry={"baicaio": BaicaioSource()},
        session_factory=lambda _c: sess,
        channel_health_tracker=tracker,
    )
    rep_ok = res_ok["tasks"][0]
    assert rep_ok["status"] == "success"
    assert rep_ok["consecutive_failures"] == 0

    # 对照：当 allow_empty_ok=False 且未报错（如其它插件 status="ok" 但 0 条记录）仍必须报 empty_warning；
    # 当模板失效导致 BaicaioSource allow_empty_ok=False 时，ListDetailDealSource 判 status="error" 且 consecutive_failures == 1
    broken_html = "<html><body><div>changed template</div></body></html>"
    sess_broken = MagicMock()
    sess_broken.get.return_value = _mk_resp(200, broken_html)
    sess_broken.close = MagicMock()
    tracker2 = {}
    res_broken = run_fetch_stage(
        repo=repo,
        channels=[ch_empty_ok],
        channel_last_run={},
        source_registry={"baicaio": BaicaioSource()},
        session_factory=lambda _c: sess_broken,
        channel_health_tracker=tracker2,
    )
    rep_broken = res_broken["tasks"][0]
    assert rep_broken["status"] == "error"
    assert rep_broken["consecutive_failures"] == 1

    class _OkEmptySource(BaseDealSource):
        site_key = "baicaio"

        def fetch(self, ctx: FetchContext) -> FetchResult:
            return FetchResult(
                status="ok",
                http_status=200,
                request_url=ctx.channel.default_url,
                elapsed_ms=1.0,
                raw_list_count=0,
                allow_empty_ok=False,
            )

    tracker3 = {}
    res_warn = run_fetch_stage(
        repo=repo,
        channels=[ch_empty_ok],
        channel_last_run={},
        source_registry={"baicaio": _OkEmptySource()},
        session_factory=lambda _c: sess_broken,
        channel_health_tracker=tracker3,
    )
    rep_warn = res_warn["tasks"][0]
    assert rep_warn["status"] == "empty_warning"
    assert rep_warn["consecutive_failures"] == 1


def test_deal_pipeline_and_repo_persist_reliability_score(monkeypatch, tmp_path):
    """验证 ChannelConfig.reliability_score 随 Stage 1 拉取与 save_batch 准确落盘至 deal_raw_tips。"""
    from repositories.deal_raw_pool_repo import DealRawPoolRepository
    from services.deal_pipeline import run_fetch_stage
    from services.deal_sources import BaseDealSource, ChannelConfig, FetchContext, FetchResult

    _patch_pipeline_log_paths(monkeypatch, tmp_path)

    class _DummySource(BaseDealSource):
        site_key = "dummy_rel"

        def fetch(self, ctx: FetchContext) -> FetchResult:
            return FetchResult(
                status="ok",
                http_status=200,
                request_url=ctx.channel.default_url,
                elapsed_ms=1.0,
                raw_list_count=1,
                records=[
                    {
                        "source_site": ctx.channel.site_key,
                        "source_item_id": f"{ctx.channel.name}_1",
                        "title": "维达抽纸 9.9元包邮",
                        "tutorial_text": "直接下单：https://u.jd.com/abc123",
                        "extracted_links": [{"url": "https://u.jd.com/abc123", "platform": "jd"}],
                        "has_full_detail": True,
                    }
                ],
            )

    raw_col = MagicMock()
    raw_col.bulk_write.return_value = SimpleNamespace(upserted_count=1, modified_count=0)
    raw_col.find.return_value.sort.return_value.limit.return_value = []
    formal_col = MagicMock()
    fake_db = SimpleNamespace(get_collection=lambda name: raw_col if name == "deal_raw_tips" else formal_col)
    repo = DealRawPoolRepository(db_instance=fake_db)
    repo._indexes_ready = True

    ch_reliable = ChannelConfig(
        name="高可靠频道",
        site_key="dummy_rel",
        default_url="https://rel.test",
        reliability_score=20,
        sleep_after=0.0,
    )
    ch_normal = ChannelConfig(
        name="普通频道",
        site_key="dummy_rel",
        default_url="https://norm.test",
        sleep_after=0.0,
    )

    sess = MagicMock()
    sess.close = MagicMock()
    run_fetch_stage(
        repo=repo,
        channels=[ch_reliable, ch_normal],
        channel_last_run={},
        source_registry={"dummy_rel": _DummySource()},
        session_factory=lambda _c: sess,
        channel_health_tracker={},
    )

    persisted_by_id = {}
    for call in raw_col.bulk_write.call_args_list:
        for op in call[0][0]:
            persisted_by_id[op._filter["source_item_id"]] = op._doc["$set"]["reliability_score"]

    assert persisted_by_id == {
        "高可靠频道_1": 20,
        "普通频道_1": 10,
    }


def test_pipeline_sweep_min_cards_guard_and_guangdiu_verify_isolation(monkeypatch, tmp_path):
    """验证全量下架下限在总调度层对所有站点统一生效，且逛丢自有列表验证不被公共抓取层截断。"""
    from services.deal_sources import GuangdiuSource

    _patch_pipeline_log_paths(monkeypatch, tmp_path)

    class _SweepCountSource(BaseDealSource):
        def __init__(self, site_key: str, raw_cnt: int):
            self.site_key = site_key
            self._raw_cnt = raw_cnt

        def fetch(self, ctx: FetchContext) -> FetchResult:
            return FetchResult(
                status="ok",
                http_status=200,
                request_url=ctx.channel.default_url,
                elapsed_ms=1.0,
                raw_list_count=self._raw_cnt,
                sweep_completed=True,
                records=[],
            )

    repo = MagicMock()
    repo.col = MagicMock()
    repo.col.count_documents.return_value = 0
    repo.get_existing_detailed_ids.return_value = set()
    repo.save_batch.return_value = {"inserted": 0, "updated": 0}
    repo.generate_pool_summary.return_value = {"total_records": 0}
    expire_calls = []
    repo.expire_missing_from_full_sweep.side_effect = lambda **kw: expire_calls.append(kw) or {"raw_expired": 0, "formal_expired": 0}

    ch_low = ChannelConfig(
        name="特惠采采_残缺测试",
        site_key="tehuicaicai",
        default_url="https://xhhcds.cn/",
        fetch_mode="full_sweep",
        expire_missing_on_sweep=True,
        sweep_min_cards=20,
        sleep_after=0.0,
    )
    ch_ok = ChannelConfig(
        name="好单库_完整测试",
        site_key="haodanku",
        default_url="https://www.haodanku.com/activity/tip_off",
        fetch_mode="full_sweep",
        expire_missing_on_sweep=True,
        sweep_min_cards=20,
        sleep_after=0.0,
    )
    out = dp_mod.run_fetch_stage(
        repo=repo,
        session=MagicMock(),
        cycle_num=1,
        channels=[ch_low, ch_ok],
        channel_last_run={},
        source_registry={
            "tehuicaicai": _SweepCountSource("tehuicaicai", raw_cnt=5),
            "haodanku": _SweepCountSource("haodanku", raw_cnt=25),
        },
        channel_health_tracker={},
    )
    assert [c["channel"] for c in expire_calls] == ["好单库_完整测试"]
    assert out["error_paths"] == []

    # 逛丢列表页返回短 verify.php（含“安全验证”）时，必须由逛丢自身处理并返回 CaptchaChallengeDetected + rate_limited=True
    short_verify_html = "<html><title>逛丢安全验证</title><body><div id='slidetrack'>请按住滑块</div></body></html>"
    sess_gd = MagicMock()
    sess_gd.get.return_value = _mk_resp(200, short_verify_html, url="https://guangdiu.com/verify.php")
    ch_gd = ChannelConfig(
        name="逛丢_热门榜",
        site_key="guangdiu",
        default_url="https://guangdiu.com/hots.php",
        params={"channel": "hots", "cookie_file": "", "enable_slider_solver": False},
        detail_delay_seconds=0.0,
    )
    res_gd = GuangdiuSource().fetch(FetchContext(channel=ch_gd, session=sess_gd)).to_dict()
    assert res_gd["status"] == "error"
    assert res_gd["rate_limited"] is True
    assert res_gd["detail_errors"][0]["error_type"] == "CaptchaChallengeDetected"


# ------------------------------------------------------------------------------
# 6. 强电商锚点纯协议门禁 & Dataoke / GuideOfShopping / XianbaoFun 回归测试
# ------------------------------------------------------------------------------
def test_strong_ecommerce_anchor_protocol_invariant():
    assert has_strong_ecommerce_anchor([{"url": "https://u.jd.com/abc123"}], []) is True
    assert has_strong_ecommerce_anchor([], ["￥wHsC6LFlLtQ￥"]) is True
    # 纯京东防身券默认拒绝，无淘京拼外链（如微信私域 c1s.cn、招行红包）拒绝
    assert has_strong_ecommerce_anchor([{"url": "https://coupon.m.jd.com/coupons/show.action?key=1"}], []) is False
    assert has_strong_ecommerce_anchor([{"url": "https://c1s.cn/hsmWY"}], []) is False
    assert has_strong_ecommerce_anchor([{"url": "https://market.cmbchina.com/a"}], []) is False


def test_dataoke_source_group_filter_and_time_window():
    ch_missing = ChannelConfig(name="大淘客_无群号", site_key="dataoke", default_url="https://www.dataoke.com/xp/xb")
    res_err = DataokeSource().fetch(FetchContext(channel=ch_missing, session=MagicMock()))
    assert res_err.status == "error"
    assert res_err.detail_errors[0]["error_type"] == "ConfigError"

    now_ts = time.time()
    recent_str = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now_ts - 60))
    old_str = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now_ts - 7200))
    payload = {
        "code": 1,
        "data": {
            "list": [
                {
                    "id": 1001,
                    "data_id": 5001,
                    "group_id": 154,
                    "group_name": "飘雪vip线报精选",
                    "title": "千仞岗女貉子大毛领羽绒服",
                    "price": 361,
                    "count": 3,
                    "content_type": ["服饰"],
                    "create_time": recent_str,
                    "pic": "https://img.alicdn.com/main.jpg",
                    "material_original": [
                        {"content": "千仞岗羽绒服 首单叠金币 💰361\n￥y9bl6LCEMul￥", "type": 1},
                        {"content": "❷凑单一件，拍完后退\n￥o8296LCEoEB￥", "type": 1},
                        {"content": "https://sr.ffquan.cn/real.jpg", "type": 2},
                    ],
                },
                {
                    "id": 1002,
                    "group_id": 154,
                    "group_name": "飘雪vip线报精选",
                    "title": "无锚点纯文字提醒",
                    "create_time": recent_str,
                    "material_original": [{"content": "群里通知大家等会儿有活动", "type": 1}],
                },
                {
                    "id": 1003,
                    "group_id": 999,
                    "group_name": "其他非目标群",
                    "title": "跨群隔离测试",
                    "create_time": recent_str,
                    "material_original": [{"content": "不应混入 💰9.9 ￥OHUr6LFJzFP￥", "type": 1}],
                },
                {
                    "id": 1004,
                    "group_id": 154,
                    "group_name": "飘雪vip线报精选",
                    "title": "超窗旧单",
                    "create_time": old_str,
                    "material_original": [{"content": "旧单 💰9.9 ￥old16LFJzFP￥", "type": 1}],
                },
            ]
        },
    }
    sess = MagicMock()
    sess.get.return_value = _mk_resp(200, json_data=payload)
    ch = ChannelConfig(
        name="大淘客_飘雪精选",
        site_key="dataoke",
        default_url="https://www.dataoke.com/xp/xb",
        params={"group_id": 154, "page_size": 25},
        fetch_mode="time_window",
        lookback_seconds=3600,
        detail_delay_seconds=0.0,
    )
    res = DataokeSource().fetch(FetchContext(channel=ch, session=sess, now_ts=now_ts))
    assert res.status == "ok"
    assert len(res.records) == 1
    rec = res.records[0]
    assert rec["source_item_id"] == "154_1001"
    assert rec["price"] == 361.0
    assert rec["image_url"] == "https://sr.ffquan.cn/real.jpg"
    assert res.skipped_no_detail == 1
    assert res.skipped_out_of_window == 1


def test_guideofshopping_source_raw_rank_302_and_detail():
    rank_json = {
        "code": 0,
        "data": {
            "items": [
                {
                    "id": "good1",
                    "path": "/deal/good1",
                    "title": "华为nova16Pro 256G",
                    "pic": "https://static.fenxianglife.com/1.jpg",
                    "platform": "京东",
                    "shop": "华为京东自营旗舰店",
                    "price": "¥3,017.05",
                    "originPrice": "¥3,699",
                    "priceTag": "收录以来最低",
                    "remark": "直降681",
                    "multiStep": False,
                    "publishTime": "2026-12-21T06:00:00",
                    "buyToken": "tok_good1",
                },
                {
                    "id": "good2_notag",
                    "path": "/deal/good2_notag",
                    "title": "得力航天联名刷题笔",
                    "pic": "https://static.fenxianglife.com/2.jpg",
                    "platform": "京东",
                    "shop": "得力京东自营旗舰店",
                    "price": "¥3.92",
                    "originPrice": "¥10.80",
                    "priceTag": None,
                    "buyToken": "tok_good2",
                },
                {
                    "id": "unsup_meituan",
                    "path": "/deal/unsup",
                    "title": "美团外卖券",
                    "platform": "美团",
                    "shop": "美团",
                    "price": "¥9.9",
                    "buyToken": "tok_mt",
                },
            ]
        },
    }
    detail_html_active = (
        "<html><body><main>粉象好价 › 京东好价 › "
        "<h1>华为nova16Pro 256G</h1>"
        "<img src='https://static.fenxianglife.com/1.jpg?x-oss-process=image/resize,m_lfit,w_600/quality,q_80/format,webp'>"
        "<p>省钱步骤：京东自营领券立减</p> 直接购买 › 扫码下载</main></body></html>"
    )
    detail_html_expired = (
        "<html><body><main>"
        "<div>发布已满 24 小时，当前价格未核实，价格可能已失效</div>"
        "<div>相似在售好价推荐 萨洛蒙户外羽绒服 ¥2,114 <img src='https://static.fenxianglife.com/other.jpg?x-oss-process=image/resize,m_lfit,w_240'></div>"
        "<h1>得力航天联名刷题笔</h1>"
        "<img src='https://gw.alicdn.com/imgextra/O1CN01Test_600x600q80.jpg_.webp'>"
        "<img src='https://gw.alicdn.com/imgextra/O1CN01Test_120x120q80.jpg_.webp'>"
        "<img src='https://gw.alicdn.com/imgextra/O1CN01Gallery2_120x120q80.jpg_.webp'>"
        "<p>历史好价，当前价格未核实。需叠券（消费券+金币）。</p> 查看当前价 › 扫码下载</main></body></html>"
    )

    def _fake_get(url, **kwargs):
        if "/api/rank" in url:
            return _mk_resp(200, json_data=rank_json, url=url)
        if "/api/go/link" in url:
            return _mk_resp(302, headers={"Location": "https://u.jd.com/gos123"}, url=url)
        if "good2_notag" in url:
            return _mk_resp(200, text=detail_html_expired, url=url)
        return _mk_resp(200, text=detail_html_active, url=url)

    sess = MagicMock()
    sess.get.side_effect = _fake_get
    ch = ChannelConfig(
        name="粉象好价_TOP50精选",
        site_key="guideofshopping",
        default_url="https://www.guideofshopping.com/rank",
        params={"fetch_detail": True},
        fetch_mode="full_sweep",
        detail_delay_seconds=0.0,
    )
    res = GuideOfShoppingSource().fetch(FetchContext(channel=ch, session=sess))
    assert res.status == "ok"
    assert [r["source_item_id"] for r in res.records] == ["good1", "good2_notag"]
    assert res.records[0]["extracted_links"][0]["url"] == "https://u.jd.com/gos123"
    assert "京东自营领券立减" in res.records[0]["tutorial_text"]
    assert "w_600" in res.records[0]["image_url"]
    # 验证 24h+ 历史页绝不把 <h1> 之前的「相似在售好价推荐（萨洛蒙）」串货进正文或图片！
    rec2 = res.records[1]
    assert "萨洛蒙" not in rec2["tutorial_text"]
    assert "相似在售好价推荐" not in rec2["tutorial_text"]
    assert "需叠券（消费券+金币）" in rec2["tutorial_text"]
    assert rec2["hot_metrics"]["price_unverified"] is True
    assert all("other.jpg" not in u for u in rec2["tutorial_images"])
    assert any("O1CN01Gallery2_600x600q80.jpg_.webp" in u for u in rec2["tutorial_images"])
    assert len([u for u in rec2["tutorial_images"] if "O1CN01Test" in u]) == 1
    assert res.skipped_unsupported == 1
    assert res.touch_ids == ["good1", "good2_notag"]

    # 连续 3 次返回 #go-fail 时自动熔断并标记 rate_limited=True，且不污染 touch_ids
    fail_rank = {
        "code": 0,
        "data": {
            "items": [
                {"id": f"f{i}", "path": f"/deal/f{i}", "title": f"商品{i}", "platform": "京东", "price": "¥19.9", "buyToken": f"t{i}"}
                for i in range(4)
            ]
        },
    }
    sess_fail = MagicMock()
    sess_fail.get.side_effect = lambda url, **kw: (
        _mk_resp(200, json_data=fail_rank, url=url)
        if "/api/rank" in url
        else _mk_resp(302, headers={"Location": "http://www.guideofshopping.com/deal/f0#go-fail"}, url=url)
    )
    res_fail = GuideOfShoppingSource().fetch(FetchContext(channel=ch, session=sess_fail))
    assert res_fail.status == "error"
    assert res_fail.rate_limited is True
    assert res_fail.detail_fetched == 3
    assert res_fail.touch_ids == []


def test_xianbaofun_source_strong_anchor_recency_and_author_whitelist():
    now_ts = time.time()
    feed_json = {
        "code": 0,
        "data": {
            "items": [
                {
                    "id": 9001,
                    "title": "好望水望山楂4罐 9.71元",
                    "url": "https://new.xianbao.fun/weibo/9001.html",
                    "author": "蘑菇小牙牙",
                    "price": 9.71,
                    "published_at": int(now_ts - 120),
                    "published_text": "2026-12-21 10:14",
                    "content_html": '<p>猫超下单 <a href="https://m.tb.cn/h.jyzFcba">直达</a></p>',
                },
                {
                    "id": 9003,
                    "title": "招行红包2000份!",
                    "url": "https://new.xianbao.fun/weibo/9003.html",
                    "author": "蘑菇小牙牙",
                    "published_at": int(now_ts - 60),
                    "content_html": '<p>招行速领 <a href="https://market.cmbchina.com/x">链接</a></p>',
                },
                {
                    "id": 9004,
                    "title": "2024挖坟旧帖",
                    "url": "https://new.xianbao.fun/weibo/9004.html",
                    "author": "蘑菇小牙牙",
                    "published_at": int(now_ts - 86400 * 30),
                    "content_html": '<p>旧帖 <a href="https://u.jd.com/old999">直达</a></p>',
                },
                {
                    "id": 9005,
                    "title": "非白名单博主好价",
                    "url": "https://new.xianbao.fun/weibo/9005.html",
                    "author": "拼夕夕零食bot",
                    "published_at": int(now_ts - 60),
                    "content_html": '<p>好价 <a href="https://u.jd.com/other1">直达</a></p>',
                },
            ]
        },
    }
    sess = MagicMock()
    sess.get.return_value = _mk_resp(200, json_data=feed_json)
    ch = ChannelConfig(
        name="线报酷_微博精选买手",
        site_key="xianbaofun",
        default_url="https://new.xianbao.fun/category-weibo/",
        params={
            "cate": "weibo",
            "author_whitelist": ["蘑菇小牙牙", "光芒呀shine"],
        },
        max_age_days=2.0,
    )
    res = XianbaoFunSource().fetch(FetchContext(channel=ch, session=sess, now_ts=now_ts))
    assert res.status == "ok"
    assert len(res.records) == 1
    assert res.records[0]["source_item_id"] == "weibo_9001"
    assert res.skipped_out_of_window == 1
    assert res.skipped_no_detail == 2


def test_unified_front_gate_on_demand_point_lookup_and_terminal_dedup(monkeypatch, tmp_path):
    """回归验证：全站前置双门禁(含上下文口令0误杀)、按需主键点查+短期拒收记忆、索引清理与终态零损失去重。"""
    from models.deal_constants import DEAL_RAW_TTL_DAYS, USER_SUBMIT_SITE
    from repositories.deal_raw_pool_repo import DealRawPoolRepository, _OBSOLETE_RAW_INDEX_NAMES
    from services.deal_cleaning.workers import commit_batch_results_to_db
    from services.deal_pipeline import BoundedSiteRejectCache, run_fetch_stage
    from services.deal_sources import has_record_strong_ecommerce_anchor

    monkeypatch.setattr("services.deal_pipeline.STATS_SNAPSHOT_PATH", str(tmp_path / "stats.json"), raising=False)
    monkeypatch.setattr("services.deal_pipeline.LATEST_OPS_REPORT_PATH", str(tmp_path / "ops.json"), raising=False)
    monkeypatch.setattr("services.deal_pipeline.OPS_REPORT_HISTORY_JSONL", str(tmp_path / "ops_hist.jsonl"), raising=False)

    # 1. 强电商锚点：保留原文 `/ Cb79` 分享码上下文，放行 4 连小写淘口令，拦截银行红包/微信短链/伪造路径/纯防身券
    assert has_record_strong_ecommerce_anchor({
        "title": "可比克零食大礼包25包",
        "tutorial_text": "1、加1件\n-（VTUp6LylsxJ)/ Cb79\n2、凑1件\n-（dlmu6LyPsoc)/ Cb79",
        "extracted_links": [],
        "extracted_tokens": ["（VTUp6LylsxJ)", "（dlmu6LyPsoc)"],
    }) is True
    assert has_record_strong_ecommerce_anchor({
        "title": "全红婵同款卫生巾",
        "tutorial_text": "-（vakz6mEa5FQ)/ Cb79",
        "extracted_links": [],
        "extracted_tokens": ["（vakz6mEa5FQ)"],
    }) is True
    assert has_record_strong_ecommerce_anchor({
        "title": "招行红包",
        "tutorial_text": "领2元红包 https://market.cmbchina.com/a/1 （非电商/测试！）",
        "extracted_links": [{"url": "https://market.cmbchina.com/a/1"}],
        "extracted_tokens": [],
    }) is False
    assert has_record_strong_ecommerce_anchor({
        "title": "假淘宝路径博客",
        "tutorial_text": "查看 https://example.com/taobao-guide/123",
        "extracted_links": [{"url": "https://example.com/taobao-guide/123"}],
        "extracted_tokens": [],
    }) is False

    # 2. save_batch：第1道门禁前置(零指纹查询)、不写 raw_payload、user_submit 豁免，14天 TTL 不变
    assert DEAL_RAW_TTL_DAYS == 14
    find_calls = []
    bulk_ops = []
    created_indexes = []
    dropped_indexes = []

    class _FakeCol:
        def create_index(self, keys, **kwargs):
            created_indexes.append((keys, kwargs))

        def drop_index(self, name):
            dropped_indexes.append(name)

        def find(self, query, proj=None):
            find_calls.append(query)
            if "source_item_id" in query and isinstance(query["source_item_id"], dict):
                return [{"source_item_id": "already_in_db"}]
            return []

        def update_many(self, flt, upd):
            return SimpleNamespace(modified_count=0)

        def bulk_write(self, ops, ordered=False):
            bulk_ops.extend(ops)
            return SimpleNamespace(upserted_count=len(ops), modified_count=0)

        def aggregate(self, pipeline):
            return []

        def count_documents(self, flt):
            return 0

    raw_col = _FakeCol()
    formal_col = _FakeCol()
    repo = DealRawPoolRepository(
        db_instance=SimpleNamespace(get_collection=lambda n: formal_col if "product" in n else raw_col)
    )
    _ = repo.col  # 触发 _ensure_indexes
    for ob in _OBSOLETE_RAW_INDEX_NAMES:
        assert ob in dropped_indexes
    assert any(
        keys == [
            ("clean_status", 1),
            ("source_site", 1),
            ("first_seen_at", -1),
            ("resolved_product_id", 1),
            ("resolved_platform", 1),
        ]
        for keys, _ in created_indexes
    )

    # 仅含无强链记录时，Gate 1 直接拦截且绝不触发指纹 DB 查询
    res_only_junk = repo.save_batch([
        {
            "source_site": "tuan0818",
            "source_item_id": "junk_1",
            "title": "支付宝口令红包",
            "tutorial_text": "速度领 https://c1s.cn/hsmWY",
            "extracted_links": [{"url": "https://c1s.cn/hsmWY"}],
            "extracted_tokens": [],
            "raw_payload": {"giant": "blob"},
            "has_full_detail": True,
        }
    ])
    assert res_only_junk["skipped_no_signal"] == 1
    assert res_only_junk["skipped_no_signal_ids"] == ["junk_1"]
    assert len(find_calls) == 0

    # 混合批：强链放行、同批复读被 Gate 2 拦截、user_submit 豁免、raw_payload 不落盘
    res_mix = repo.save_batch([
        {
            "source_site": "guangdiu",
            "source_item_id": "ok_1",
            "title": "维达抽纸24包",
            "tutorial_text": "下单 https://u.jd.com/abc111",
            "extracted_links": [{"url": "https://u.jd.com/abc111"}],
            "extracted_tokens": [],
            "raw_payload": {"raw_html": "should_not_be_persisted"},
            "has_full_detail": True,
        },
        {
            "source_site": "guangdiu",
            "source_item_id": "dup_2",
            "title": "维达抽纸24包",
            "tutorial_text": "下单 https://u.jd.com/abc111",
            "extracted_links": [{"url": "https://u.jd.com/abc111"}],
            "extracted_tokens": [],
            "has_full_detail": True,
        },
        {
            "source_site": USER_SUBMIT_SITE,
            "source_item_id": "us_1",
            "title": "用户手动投稿无外链",
            "tutorial_text": "线下实拍好价",
            "extracted_links": [],
            "extracted_tokens": [],
            "has_full_detail": True,
        },
    ])
    assert res_mix["inserted"] == 2
    assert res_mix["skipped_duplicate"] == 1
    assert all("raw_payload" not in op._doc["$set"] for op in bulk_ops)

    # 3. 按需主键点查 + 有界短期拒收记忆(FIFO上限)
    find_calls.clear()
    matched = repo.filter_existing_detailed_ids("guangdiu", ["already_in_db", "brand_new_1"])
    assert matched == {"already_in_db"}
    assert len(find_calls) == 1
    assert find_calls[0]["source_item_id"] == {"$in": ["already_in_db", "brand_new_1"]}

    cache = BoundedSiteRejectCache(max_per_site=2)
    cache.add_many("tuan0818", ["r1", "r2", "r3"])
    assert cache.contains("tuan0818", "r1") is False
    assert cache.contains("tuan0818", "r2") is True
    assert cache.contains("tuan0818", "r3") is True

    # run_fetch_stage 第1轮被 Gate 1 拒收的 ID 记入 reject_cache，第2轮直接跳过不重复抓详情
    fetched_detail_ids = []

    class _TwoStepSrc(BaseDealSource):
        site_key = "tuan0818"

        def fetch(self, ctx: FetchContext) -> FetchResult:
            page_ids = ["already_in_db", "junk_loop_1"]
            ctx.prefetch_known_ids(page_ids)
            recs = []
            for iid in page_ids:
                if iid in ctx.known_ids:
                    continue
                fetched_detail_ids.append(iid)
                recs.append({
                    "source_site": "tuan0818",
                    "source_item_id": iid,
                    "title": "微信红包活动",
                    "tutorial_text": "点击 https://c1s.cn/abc123 领红包",
                    "extracted_links": [{"url": "https://c1s.cn/abc123"}],
                    "extracted_tokens": [],
                    "has_full_detail": True,
                })
            return FetchResult(status="ok", http_status=200, request_url="https://0818tuan.com", elapsed_ms=1.0, raw_list_count=2, records=recs)

    ch_t = ChannelConfig(name="0818测试", site_key="tuan0818", default_url="https://0818tuan.com", interval_seconds=0, sleep_after=0.0)
    shared_reject_cache = BoundedSiteRejectCache(max_per_site=100)
    run_fetch_stage(
        repo=repo,
        session=MagicMock(),
        channels=[ch_t],
        channel_last_run={},
        source_registry={"tuan0818": _TwoStepSrc()},
        rejected_ids_cache=shared_reject_cache,
    )
    run_fetch_stage(
        repo=repo,
        session=MagicMock(),
        channels=[ch_t],
        channel_last_run={},
        source_registry={"tuan0818": _TwoStepSrc()},
        rejected_ids_cache=shared_reject_cache,
    )
    assert fetched_detail_ids == ["junk_loop_1"]

    # 4. 终态零损失去重：仅剥离非 user_submit 终态的 official_product 与 combined_raw_text，中间阶段与 user_submit 完整保留
    commit_ops = []

    class _CaptureCol:
        def bulk_write(self, ops, ordered=False):
            commit_ops.extend(ops)
            return SimpleNamespace(upserted_count=0, modified_count=len(ops))

    sample_s1 = {"main_tip_id": "t1", "deal_price": 19.9, "combined_raw_text": "冗余全文副本", "extracted_targets": [{"link_id": "L1"}]}
    sample_conv = [{
        "link_id": "L1",
        "convert_status": "product",
        "goods_id": "G1",
        "my_promo_link": "https://u.jd.com/my1",
        "official_product": {"title": "官方大块冗余副本", "price": 29.9},
    }]
    commit_batch_results_to_db(
        [
            {"source_site": "guangdiu", "source_item_id": "mid_s1", "stage_outcome": "advance_to_convert", "ai_stage1_result": sample_s1},
            {"source_site": "guangdiu", "source_item_id": "mid_s2", "stage_outcome": "advance_to_ai2", "converted_links": sample_conv},
            {
                "source_site": "guangdiu",
                "source_item_id": "done_ok",
                "status": "success",
                "platform": "jd",
                "product_id": "G1",
                "goods_sign": "GS1",
                "official_title": "维达抽纸",
                "product_doc": {"platform": "jd", "product_id": "G1"},
                "ai_stage1_result": sample_s1,
                "converted_links": sample_conv,
                "ai_stage2_result": {"is_valid_deal": True, "quality_score": 90},
            },
            {
                "source_site": USER_SUBMIT_SITE,
                "source_item_id": "done_user",
                "status": "success",
                "platform": "jd",
                "product_id": "G2",
                "goods_sign": "GS2",
                "official_title": "用户投稿商品",
                "product_doc": {"platform": "jd", "product_id": "G2"},
                "ai_stage1_result": sample_s1,
                "converted_links": sample_conv,
                "ai_stage2_result": {"is_valid_deal": True, "quality_score": 95},
            },
        ],
        raw_col=_CaptureCol(),
        formal_col=MagicMock(),
        cycle_num=1,
    )
    by_sid = {op._filter["source_item_id"]: op._doc["$set"] for op in commit_ops}
    assert "combined_raw_text" in by_sid["mid_s1"]["ai_stage1_result"]
    assert "official_product" in by_sid["mid_s2"]["converted_links"][0]
    # 非 user_submit 终态仅剥离两处完全重复块，其余分析诊断字段 100% 完整保留
    assert "combined_raw_text" not in by_sid["done_ok"]["ai_stage1_result"]
    assert by_sid["done_ok"]["ai_stage1_result"]["deal_price"] == 19.9
    assert by_sid["done_ok"]["ai_stage1_result"]["extracted_targets"] == [{"link_id": "L1"}]
    assert "official_product" not in by_sid["done_ok"]["converted_links"][0]
    assert by_sid["done_ok"]["converted_links"][0]["my_promo_link"] == "https://u.jd.com/my1"
    assert by_sid["done_ok"]["ai_stage2_result"]["quality_score"] == 90
    # user_submit 完整保留不剥离
    assert "combined_raw_text" in by_sid["done_user"]["ai_stage1_result"]
    assert "official_product" in by_sid["done_user"]["converted_links"][0]


def test_unified_stop_on_known_history_helper_and_incremental_sources():
    """验证统一公共「遇老即停」判定在好单库、逛丢、TG、大淘客、IT之家辣品上高内聚一致生效。"""
    from services.deal_sources.base import has_reached_known_history
    from services.deal_sources.guangdiu import GuangdiuSource
    from services.deal_sources.haodanku import HaodankuSource
    from services.deal_sources.ithome_lapin import IthomeLapinSource

    # 1. 公共判定函数边界：空集不早停；单条跨频道重合（非页尾）不早停；页尾已知或命中>=3条已知即停
    assert has_reached_known_history([], {"1"}) is False
    assert has_reached_known_history(["10", "9", "8", "7"], set()) is False
    assert has_reached_known_history(["10", "9", "8", "7"], {"9"}) is False
    assert has_reached_known_history(["10", "9", "8", "7"], {"7"}) is True
    assert has_reached_known_history(["10", "9", "8", "7"], {"10", "9", "8"}) is True

    # 2. 好单库增量模式：使用接口原始 starttime；第 1 页全满新货自动翻第 2 页，第 2 页撞见老编号即停（不翻第 3 页）
    hdk_calls = []

    def fake_hdk_get(url, **_kw):
        hdk_calls.append(url)
        if "min_id=1" in url:
            return _mk_resp(200, json_data={
                "code": 200,
                "min_id": 2,
                "data": [
                    {"wire_id": "2001", "platform": "1", "starttime": "1760000100", "list": [{"content": "新货A 19.9元"}, {"item_id": "https://u.jd.com/newA"}]},
                    {"wire_id": "2000", "platform": "1", "starttime": "1760000050", "list": [{"content": "新货B 29.9元"}, {"item_id": "https://u.jd.com/newB"}]},
                ],
            })
        if "min_id=2" in url:
            return _mk_resp(200, json_data={
                "code": 200,
                "min_id": 3,
                "data": [
                    {"wire_id": "1999", "platform": "1", "starttime": "1760000020", "list": [{"content": "新货C 9.9元"}, {"item_id": "https://u.jd.com/newC"}]},
                    {"wire_id": "1998", "platform": "1", "starttime": "1760000000", "list": [{"content": "老货D 5.9元"}, {"item_id": "https://u.jd.com/oldD"}]},
                ],
            })
        raise AssertionError(f"不应继续翻到第 3 页: {url}")

    hdk_sess = MagicMock()
    hdk_sess.get.side_effect = fake_hdk_get
    hdk_ch = ChannelConfig(
        name="好单库_淘宝实时线报",
        site_key="haodanku",
        default_url="https://www.haodanku.com/activity/tip_off",
        params={"label_id": 10003},
        fetch_mode="incremental",
        use_fetch_time_as_publish_time=False,
        expire_missing_on_sweep=False,
        max_pages=10,
    )
    hdk_res = HaodankuSource().fetch(FetchContext(channel=hdk_ch, session=hdk_sess, known_ids={"1998"}))
    assert hdk_res.status == "ok"
    assert hdk_res.pages_crawled == 2
    assert len(hdk_calls) == 2
    assert [r["source_item_id"] for r in hdk_res.records] == ["2001", "2000", "1999"]
    assert hdk_res.records[0]["publish_ts"] == 1760000100.0

    # 3. 逛丢首页增量模式：平峰第 1 页页尾已知 -> 仅抓 1 页；高峰第 1 页全满新货 -> 自动补翻第 2 页遇老即停
    gd_p1 = (
        '<div class="gooditem"><a class="goodname" href="detail.php?id=501">高峰新货1</a><a class="rightmallname">京东</a></div>'
        '<div class="gooditem"><a class="goodname" href="detail.php?id=500">高峰新货2</a><a class="rightmallname">京东</a></div>'
    )
    gd_p2 = (
        '<div class="gooditem"><a class="goodname" href="detail.php?id=499">挤出新货3</a><a class="rightmallname">京东</a></div>'
        '<div class="gooditem"><a class="goodname" href="detail.php?id=498">历史老货4</a><a class="rightmallname">京东</a></div>'
    )
    gd_det = '<div class="dabstract" id="dabstract">实付9.9元 <a href="https://u.jd.com/gdok">直达</a></div>'
    gd_urls = []

    def fake_gd_get(url, **_kw):
        gd_urls.append(url)
        if "detail.php" in url:
            return _mk_resp(200, gd_det, url=url)
        if "p=2" in url:
            return _mk_resp(200, gd_p2, url=url)
        if "p=3" in url:
            raise AssertionError("遇历史老货后不应继续翻第 3 页")
        return _mk_resp(200, gd_p1, url=url)

    gd_sess = MagicMock()
    gd_sess.get.side_effect = fake_gd_get
    gd_ch = ChannelConfig(
        name="逛丢_首页实时流",
        site_key="guangdiu",
        default_url="https://guangdiu.com/",
        params={"channel": "latest", "cookie_file": ""},
        fetch_mode="incremental",
        max_pages=5,
        max_details=10,
        detail_delay_seconds=0.0,
    )
    # 爆发：501/500 全新，498 已知 -> 翻 2 页捞回 501/500/499 后停手
    gd_res = GuangdiuSource().fetch(FetchContext(channel=gd_ch, session=gd_sess, known_ids={"498"}))
    assert gd_res.pages_crawled == 2
    assert [r["source_item_id"] for r in gd_res.records] == ["501", "500", "499"]
    # 平峰：第 1 页页尾 500 已知 -> 仅翻 1 页即停，不请求 ?p=2
    gd_urls.clear()
    gd_res_calm = GuangdiuSource().fetch(FetchContext(channel=gd_ch, session=gd_sess, known_ids={"500"}))
    assert gd_res_calm.pages_crawled == 1
    assert not any("p=2" in u for u in gd_urls)

    # 4. TG 遇老即停（网页顺序旧->新，倒序检查确保第 1 页已接上老编号就不翻第 2 页）
    now_ts = 1_760_000_000.0
    t_recent = datetime.datetime.fromtimestamp(now_ts - 120, tz=datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S+00:00")
    tg_p1 = f"""
    <section class="tgme_channel_history">
      <div class="tgme_widget_message_wrap" data-post="zzzdm/300">
        <div class="tgme_widget_message_text">老消息 <a href="https://u.jd.com/tg300">购买</a></div>
        <time datetime="{t_recent}"></time>
      </div>
      <div class="tgme_widget_message_wrap" data-post="zzzdm/301">
        <div class="tgme_widget_message_text">新消息 <a href="https://u.jd.com/tg301">购买</a></div>
        <time datetime="{t_recent}"></time>
      </div>
      <a href="/s/zzzdm?before=300">older</a>
    </section>
    """
    tg_sess = MagicMock()
    tg_sess.get.return_value = _mk_resp(200, tg_p1)
    tg_ch = ChannelConfig(
        name="TG_真正值得买", site_key="telegram", default_url="https://t.me/s/zzzdm",
        params={"tg_channel": "zzzdm"}, fetch_mode="time_window", lookback_seconds=3600, max_pages=12, detail_delay_seconds=0.0,
    )
    tg_res = TelegramChannelSource().fetch(FetchContext(channel=tg_ch, session=tg_sess, known_ids={"zzzdm_300"}, now_ts=now_ts))
    assert tg_res.pages_crawled == 1
    assert tg_sess.get.call_count == 1
    assert [r["source_item_id"] for r in tg_res.records] == ["zzzdm_301"]

    # 5. IT之家辣品遇老即停：即使仍在 48 小时窗口内，第 1 页页尾已知就不发 domainpage POST
    it_html = f"""
    <ul class="bl">
      <li><a class="title" href="https://digi.ithome.com/0/100/801.htm">新品</a><span data-ot="{time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(now_ts - 60))}"></span></li>
      <li><a class="title" href="https://digi.ithome.com/0/100/800.htm">老品</a><span data-ot="{time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(now_ts - 120))}"></span></li>
    </ul>
    """
    it_det = '<div id="paragraph"><p>好价 19.9元 <a href="https://u.jd.com/it801">直达</a></p></div>'
    it_sess = MagicMock()
    it_sess.get.side_effect = lambda url, **_kw: _mk_resp(200, it_det if "801.htm" in url else it_html)
    it_ch = ChannelConfig(
        name="IT之家辣品_好物", site_key="ithome_lapin", default_url="https://digi.ithome.com/lapin",
        fetch_mode="time_window", lookback_seconds=172800, max_pages=10, detail_delay_seconds=0.0,
    )
    it_res = IthomeLapinSource().fetch(FetchContext(channel=it_ch, session=it_sess, known_ids={"800"}, now_ts=now_ts))
    assert it_res.pages_crawled == 1
    assert it_sess.post.call_count == 0
    assert [r["source_item_id"] for r in it_res.records] == ["801"]


def test_list_detail_rejected_ids_cached_in_memory_blacklist_and_transient_errors_not_blacklisted():
    """验证两步抓取站点详情无链/非淘京拼拒收进入现有内存黑名单，下轮零重抓；网络/500异常绝不拉黑。"""
    from services.deal_pipeline import BoundedSiteRejectCache, run_fetch_stage
    from services.deal_sources.tuan0818 import Tuan0818Source

    list_html = (
        '<a href="/xbhd/901.html" title="纯聊水帖"><span>14:00</span>纯聊水帖</a>'
        '<a href="/xbhd/902.html" title="银行外链帖"><span>14:01</span>银行外链帖</a>'
        '<a href="/xbhd/903.html" title="偶发500商品"><span>14:02</span>偶发500商品</a>'
    )
    detail_hits = []
    attempt_903 = {"n": 0}

    def fake_get(url, **_kw):
        if "list-1-0.html" in url:
            return _mk_resp(200, list_html, url=url)
        detail_hits.append(url)
        if "901.html" in url:
            return _mk_resp(200, '<div id="xbcontent"><p>今年一分钱没赚到纯吐槽，无任何链接</p></div>', url=url)
        if "902.html" in url:
            return _mk_resp(200, '<div id="xbcontent"><p>去 <a href="https://click.meituan.com/abc">美团</a> 领券</p></div>', url=url)
        if "903.html" in url:
            attempt_903["n"] += 1
            if attempt_903["n"] == 1:
                return _mk_resp(500, "Server Error", url=url)
            return _mk_resp(200, '<div id="xbcontent"><p>恢复正常的京东好价 <a href="https://u.jd.com/ok903">直达</a></p></div>', url=url)
        return _mk_resp(404, "", url=url)

    ch = ChannelConfig(
        name="0818团_最新线报", site_key="0818tuan", default_url="http://www.0818tuan.com/list-1-0.html",
        fetch_mode="single_page", interval_seconds=10, max_details=10, detail_delay_seconds=0.0, sleep_after=0.0,
    )
    repo = MagicMock()
    repo.col.count_documents.return_value = 0
    repo.filter_existing_detailed_ids.return_value = set()
    repo.save_batch.side_effect = lambda recs, **_kw: {
        "inserted": len(recs), "updated": 0, "skipped_no_signal": 0, "skipped_duplicate": 0, "skipped_no_signal_ids": [], "total": len(recs)
    }

    reject_cache = BoundedSiteRejectCache()
    sess = MagicMock()
    sess.get.side_effect = fake_get

    # 第 1 轮：901（无链）、902（美团非淘京拼）被拒并写入内存黑名单；903 返回 500 绝不拉黑
    run_fetch_stage(
        repo=repo, session=sess, cycle_num=1, channels=[ch], channel_last_run={},
        source_registry={"0818tuan": Tuan0818Source()}, rejected_ids_cache=reject_cache,
    )
    assert reject_cache.contains("0818tuan", "901") is True
    assert reject_cache.contains("0818tuan", "902") is True
    assert reject_cache.contains("0818tuan", "903") is False
    assert len(detail_hits) == 3

    # 第 2 轮：901/902 直接从列表跳过零详情请求；仅重抓未拉黑的 903 并成功入库
    detail_hits.clear()
    res2 = run_fetch_stage(
        repo=repo, session=sess, cycle_num=2, channels=[ch], channel_last_run={},
        source_registry={"0818tuan": Tuan0818Source()}, rejected_ids_cache=reject_cache,
    )
    assert len(detail_hits) == 1 and "903.html" in detail_hits[0]
    assert res2["total_inserted"] == 1


def test_detect_candidate_platform_checks_hostname_not_query_tracking_params():
    """验证网址尾巴含 weibo.com/douyin.com 等跟踪参数时不再误判京东/淘宝主域名为非支持平台。"""
    from services.deal_cleaning.url_venue import detect_candidate_platform

    jd_with_weibo_utm = (
        "https://item.jd.com/100339992743.html?unionMediaTag=2_0_1&cu=true"
        "&utm_source=lianmeng__9__kong__shop.sc.weibo.com&utm_medium=tuiguang"
    )
    assert detect_candidate_platform(jd_with_weibo_utm, default_plat="unknown") == "jd"
    assert detect_candidate_platform("https://u.jd.com/abc123?from=weibo.com&ref=douyin.com") == "jd"
    assert detect_candidate_platform("https://m.tb.cn/h.abc123?utm_source=xiaohongshu.com") == "taobao"

    # 真正的非支持外站域名及带路径的 guangdiu.com/go.php 依然准确拦截
    assert detect_candidate_platform("https://weibo.com/123456/post", default_plat="jd") == "unsupported_other"
    assert detect_candidate_platform("https://shop.sc.weibo.com/xyz", default_plat="jd") == "unsupported_other"
    assert detect_candidate_platform("https://guangdiu.com/go.php?id=123", default_plat="jd") == "unsupported_other"
    assert detect_candidate_platform("https://click.meituan.com/t?a=1", default_plat="jd") == "unsupported_other"


# ------------------------------------------------------------------------------
# 7. 新增 6 大独立站点适配器（折淘客/慢慢买/鲸线报/缺书网/京推推/太平洋聚超值）与故障隔离验证
# ------------------------------------------------------------------------------
def test_zhetaoke_source_parsing_cutoff_known_and_ratelimit():
    now_ts = time.time()
    fresh_ts = datetime.datetime.fromtimestamp(now_ts - 300).strftime("%Y-%m-%d %H:%M:%S")
    old_ts = datetime.datetime.fromtimestamp(now_ts - 7200).strftime("%Y-%m-%d %H:%M:%S")
    html = f"""
    <table><tr><td><div class="sc-product">
      <div class="product-img"><img src="//img.alicdn.com/a.jpg"></div>
      <div class="product-tit1">维达抽纸24包 19.9元<br>https://s.click.taobao.com/abc123</div>
      <span data-id="9001">{fresh_ts}</span>
    </div></div></td></tr>
    <tr><td><div class="sc-product">
      <div class="product-img"><img src="https://img.alicdn.com/b.jpg"></div>
      <div class="product-tit1">已抓老品 9.9元<br>https://u.jd.com/old9002</div>
      <span data-id="9002">{fresh_ts}</span>
    </div></div></td></tr>
    <tr><td><div class="sc-product">
      <div class="product-img"><img src="https://img.alicdn.com/c.jpg"></div>
      <div class="product-tit1">超时旧品 8.8元<br>https://u.jd.com/exp9003</div>
      <span data-id="9003">{old_ts}</span>
    </div></div></td></tr></table>
    """
    sess = MagicMock()
    sess.get.return_value = _mk_resp(200, html)
    ch = ChannelConfig(
        name="折淘客_测试群", site_key="zhetaoke",
        default_url="https://www.zhetaoke.com/xianbao.aspx?id=10000110&page=1&q=&plat=",
        params={"group_id": "10000110"}, fetch_mode="time_window",
        lookback_seconds=3600, max_pages=3, detail_delay_seconds=0.0,
    )
    res = ZhetaokeSource().fetch(FetchContext(channel=ch, session=sess, known_ids={"10000110_9002"}, now_ts=now_ts))
    assert res.status == "ok"
    assert res.pages_crawled == 1  # 命中 cutoff_ts 早停，绝不翻第 2 页
    assert [r["source_item_id"] for r in res.records] == ["10000110_9001"]
    assert res.records[0]["image_url"] == "https://img.alicdn.com/a.jpg"
    assert res.skipped_known == 1
    assert res.skipped_out_of_window == 1

    # 429 限流透出
    sess_429 = MagicMock()
    sess_429.get.return_value = _mk_resp(429, "Too Many Requests")
    res_429 = ZhetaokeSource().fetch(FetchContext(channel=ch, session=sess_429, known_ids=set(), now_ts=now_ts))
    assert res_429.status == "error" and res_429.rate_limited is True


def test_manmanbuy_source_gb18030_and_302_redirect_unwrap():
    board_html = """
    <li>
      <img src="https://img14.360buyimg.com/good1.jpg" onerror="this.src='kong.gif'">
      <span>39 \ue627 5 \ue625 3 \ue626 0</span>
      <a href="/discuxiao_1001.aspx">1号牧场 京东自营纯牛奶 29.9元</a>
    </li>
    <li>
      <img src="https://img.vipstatic.com/vip.jpg">
      <a href="/discuxiao_1002.aspx">唯品会服饰特卖 99元</a>
    </li>
    """

    def fake_get(url, **_kw):
        if "Default.aspx" in url:
            return _mk_resp(200, board_html, headers={"Content-Type": "text/html; charset=gb2312"})
        if "goto_1001.aspx" in url:
            return _mk_resp(302, "", headers={"Location": "https://u.jd.com/mmb1001"})
        return _mk_resp(404, "")

    sess = MagicMock()
    sess.get.side_effect = fake_get
    ch = ChannelConfig(
        name="慢慢买_好价排行榜", site_key="manmanbuy",
        default_url="https://cu.manmanbuy.com/zhuanti/rank/Default.aspx?page=hjphb",
        params={"board": "hjphb"}, fetch_mode="full_sweep",
        use_fetch_time_as_publish_time=True, max_details=10, detail_delay_seconds=0.0,
    )
    res = ManmanbuySource().fetch(FetchContext(channel=ch, session=sess, known_ids=set()))
    assert res.status == "ok"
    assert [r["source_item_id"] for r in res.records] == ["1001"]
    assert res.records[0]["extracted_links"][0]["url"] == "https://u.jd.com/mmb1001"
    assert res.records[0]["image_url"] == "https://img14.360buyimg.com/good1.jpg"
    # PUA 图标字体与计数字样被剥离，但商品标题数字 "1号牧场" 完整保留
    assert "\ue627" not in res.records[0]["tutorial_text"]
    assert "39" not in res.records[0]["tutorial_text"]
    assert "1号牧场 京东自营纯牛奶 29.9元" in res.records[0]["tutorial_text"]
    assert res.skipped_unsupported == 1
    assert "1002" in res.rejected_ids


def test_manmanbuy_main_feed_item_isolation_real_time_and_title_fixes():
    main_html = """
    <div class="zhekou-rank-box"><ul>
      <li><a href="https://cu.manmanbuy.com/discuxiao_9999.aspx" title="顶部轮播榜单品_不应混入主信息流">顶部轮播</a></li>
    </ul></div>
    <ul class="main-feed">
      <li class="item">
        <div class="cover"><a href="discuxiao_2001.aspx" title="BEN &amp; JERRY'S 巧克力布朗尼冰淇淋 473mL"><img src="https://img14.360buyimg.com/bj.jpg"></a></div>
        <div class="content">
          <h2>
            <a class="itemTitle" href="discuxiao_2001.aspx">BEN &amp; JERRY'S 巧克力布朗尼冰淇淋 473mL</a>
            <a class="itemSubTitle highlight" href="discuxiao_2001.aspx">29.6元/件</a>
          </h2>
          <div class="frinf"><span class="time">12-24 20:57</span><span class="mall">京东自营</span><a href="discuxiao_2001.aspx">去看看</a></div>
        </div>
      </li>
      <li class="item">
        <div class="cover"><a href="discuxiao_2002.aspx" title="唯品会李宁专场 99元"><img src="https://img.vipstatic.com/vip2.jpg"></a></div>
        <div class="content">
          <h2><a class="itemTitle" href="discuxiao_2002.aspx">唯品会李宁专场</a><a class="itemSubTitle" href="discuxiao_2002.aspx">99元</a></h2>
          <div class="frinf"><span class="time">12-24 20:56</span><span class="mall">唯品会</span></div>
        </div>
      </li>
    </ul>
    <div class="sidebar"><ul><li><a href="https://cu.manmanbuy.com/discuxiao_8888.aspx">侧栏推荐_不应混入</a></li></ul></div>
    """
    rank_icon_html = """
    <li>
      <a href="/discuxiao_3001.aspx"><i class="mmb-iconfont">\ue627</i> 12</a>
      <a href="/discuxiao_3001.aspx" title="真维斯 四件套保暖组合 38.04元"><img src="https://img.alicdn.com/jws.jpg" alt="真维斯 四件套保暖组合 38.04元"></a>
      <p>闭眼买：真维斯 四件套保暖组合 38.04元</p>
    </li>
    """
    requested_urls = []

    def fake_get(url, **_kw):
        requested_urls.append(url)
        if url == "https://cu.manmanbuy.com/":
            return _mk_resp(200, main_html, headers={"Content-Type": "text/html; charset=gb2312"})
        if "Default.aspx" in url:
            return _mk_resp(200, rank_icon_html, headers={"Content-Type": "text/html; charset=gb2312"})
        if "goto_2001.aspx" in url:
            return _mk_resp(302, "", headers={"Location": "https://union-click.jd.com/jdc?e=2001"})
        if "goto_3001.aspx" in url:
            return _mk_resp(302, "", headers={"Location": "https://uland.taobao.com/coupon/edetail?e=3001"})
        return _mk_resp(404, "")

    sess = MagicMock()
    sess.get.side_effect = fake_get

    ch_main = ChannelConfig(
        name="慢慢买_精选折扣首页", site_key="manmanbuy",
        default_url="https://cu.manmanbuy.com/",
        params={"board": "main"}, fetch_mode="single_page",
        use_fetch_time_as_publish_time=False, max_details=20, detail_delay_seconds=0.0,
    )
    res_main = ManmanbuySource().fetch(FetchContext(channel=ch_main, session=sess, known_ids=set(), now_ts=1700000000.0))
    assert res_main.status == "ok"
    assert res_main.raw_list_count == 2  # 仅解析 <li class="item">，忽略 9999 顶部轮播与 8888 侧栏
    assert [r["source_item_id"] for r in res_main.records] == ["2001"]
    assert "BEN & JERRY'S" in res_main.records[0]["title"]  # 英文撇号不截断
    assert res_main.records[0]["mall_name"] == "京东自营"
    assert res_main.records[0]["publish_ts"] != 1700000000.0  # 使用真实 <span class="time"> 发布时间
    assert res_main.skipped_unsupported == 1 and "2002" in res_main.rejected_ids
    assert not any("goto_2002.aspx" in u for u in requested_urls)  # 唯品会 0 请求提前预筛

    ch_rank = ChannelConfig(
        name="慢慢买_好价排行榜", site_key="manmanbuy",
        default_url="https://cu.manmanbuy.com/zhuanti/rank/Default.aspx?page=hjphb",
        params={"board": "hjphb"}, fetch_mode="full_sweep",
        use_fetch_time_as_publish_time=True, max_details=10, detail_delay_seconds=0.0,
    )
    res_rank = ManmanbuySource().fetch(FetchContext(channel=ch_rank, session=sess, known_ids=set()))
    assert res_rank.status == "ok" and len(res_rank.records) == 1
    assert "\ue627" not in res_rank.records[0]["title"]
    assert "真维斯 四件套保暖组合" in res_rank.records[0]["title"]


def test_jingxianbao_source_sidebar_stripping_img_proxy_and_strong_anchor():
    now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    list_html = '<a href="/xianbao/detail/501">帖1</a><a href="/xianbao/detail/502">帖2</a>'
    det_501 = f"""
    <html><body>
      <h1>好价耳机 19.9元</h1>
      <article>
        <p>{now_str} 实测可拍 https://s.click.taobao.com/jxb501</p>
        <img src="/img-proxy?url=https%3A%2F%2Fimg.alicdn.com%2Freal501.jpg">
        <div>复制 每日 收藏 版权与来源 来源网址：<a href="https://weibo.com/589425/Rxp1">原帖</a> 免责声明：本站仅汇总公开线报 1000元免责</div>
        <div>相关推荐 https://u.jd.com/leaked_sidebar_item</div>
      </article>
      <aside><a href="https://u.jd.com/aside_leak">侧栏广告</a></aside>
    </body></html>
    """
    det_502 = f"<html><body><h1>纯讨论无链</h1><article><p>{now_str} 大家今天领到红包了吗</p></article></body></html>"

    sess = MagicMock()
    sess.get.side_effect = lambda url, **_kw: _mk_resp(
        200, det_501 if "501" in url else (det_502 if "502" in url else list_html)
    )
    ch = ChannelConfig(
        name="鲸线报_微博线报", site_key="jingxianbao", default_url="https://xianbao.icu/xianbao/wb",
        params={"path": "/xianbao/wb", "require_strong_anchor": True},
        fetch_mode="single_page", max_details=10, detail_delay_seconds=0.0,
    )
    res = JingxianbaoSource().fetch(FetchContext(channel=ch, session=sess, known_ids=set()))
    assert res.status == "ok"
    assert [r["source_item_id"] for r in res.records] == ["xianbao_501"]
    urls = [x["url"] for x in res.records[0]["extracted_links"]]
    assert urls == ["https://s.click.taobao.com/jxb501"]
    assert "免责声明" not in res.records[0]["tutorial_text"]
    assert "版权与来源" not in res.records[0]["tutorial_text"]
    assert "复制 每日 收藏" not in res.records[0]["tutorial_text"]
    assert res.records[0]["image_url"] == "https://img.alicdn.com/real501.jpg"
    assert res.skipped_no_detail == 1


def test_queshu_source_redirect_jd_vs_dangdang_rejection():
    now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M")
    list_html = f"""
    <div id="jianlou_book">
      <a href="/book/8002/"><strong>当当专享图书1</strong></a>
      <img class="img120" src="https://img3m2.ddimg.cn/b8002.jpg">
      <span>{now_str} 15.0元</span>
    </div>
    <div id="jianlou_book">
      <a href="/book/8001/"><strong>经典算法书</strong></a>
      <img class="img120" src="https://img14.360buyimg.com/b8001.jpg">
      <span>{now_str} 19.9元</span>
    </div>
    <div id="jianlou_book">
      <a href="/book/8003/"><strong>未知图床重定向当当书</strong></a>
      <img class="img120" src="https://www.queshu.com/images/default.jpg">
      <span>{now_str} 12.0元</span>
    </div>
    """
    requested_urls = []

    def fake_get(url, **_kw):
        requested_urls.append(url)
        if "/jianlou/" in url:
            return _mk_resp(200, list_html)
        if "/link/8001/" in url:
            return _mk_resp(302, "", headers={"Location": "https://union-click.jd.com/jdc?p=ok8001"})
        if "/link/8003/" in url:
            return _mk_resp(
                200,
                "<html><script>document.location='https://tb.jiuxinban.com/c?t=https://product.dangdang.com/298.html'</script></html>",
            )
        return _mk_resp(404, "")

    sess = MagicMock()
    sess.get.side_effect = fake_get
    # max_details=2：8002 为 ddimg.cn 零请求预筛且不消耗配额，8001 与 8003 均可正常走完跳转校验
    ch = ChannelConfig(
        name="缺书网_捡漏专区", site_key="queshu", default_url="https://www.queshu.com/jianlou/",
        fetch_mode="incremental", max_pages=1, max_details=2, detail_delay_seconds=0.0,
    )
    res = QueshuSource().fetch(FetchContext(channel=ch, session=sess, known_ids=set()))
    assert res.status == "ok"
    assert [r["source_item_id"] for r in res.records] == ["8001"]
    assert res.records[0]["extracted_links"][0]["url"] == "https://union-click.jd.com/jdc?p=ok8001"
    # 关键验证：当当封面 8002 在列表页直接跳过，从未发起 /link/8002/ 请求！
    assert not any("/link/8002/" in u for u in requested_urls)
    assert any("/link/8003/" in u for u in requested_urls)
    assert res.skipped_unsupported == 2
    assert {"8002", "8003"} <= set(res.rejected_ids)


def test_queshu_source_rejects_dangdang_mall_tag_even_with_jd_cover():
    """缺书网当当图书常借用京东封面图床，必须直接凭「捡漏价：X [ 当当 ]」零请求拦截，且不误伤译著国籍 [ 法 ]。"""
    now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M")
    list_html = f"""
    <div id="jianlou_book">
      <a href="/book/9001/"><strong>醉东方</strong></a>
      <img class="img120" src="http://img11.360buyimg.com/n3/g5/M02/02/07/fake_dd.jpg">
      <span>{now_str} 捡漏价： 118.6 [ 当当 ] 35折</span>
    </div>
    <div id="jianlou_book">
      <a href="/book/9002/"><strong>小王子</strong></a>
      <img class="img120" src="http://img11.360buyimg.com/n3/g5/M02/02/07/fake_jd.jpg">
      <span>[ 法 ] 圣埃克苏佩里 {now_str} 捡漏价： 22.1 [ 京东 ] 45折</span>
    </div>
    """
    requested_urls = []

    def fake_get(url, **_kw):
        requested_urls.append(url)
        if "/jianlou/" in url:
            return _mk_resp(200, list_html)
        if "/link/9002/" in url:
            return _mk_resp(302, "", headers={"Location": "https://union-click.jd.com/jdc?p=ok9002"})
        return _mk_resp(404, "")

    sess = MagicMock()
    sess.get.side_effect = fake_get
    ch = ChannelConfig(
        name="缺书网_捡漏专区", site_key="queshu", default_url="https://www.queshu.com/jianlou/",
        fetch_mode="incremental", max_pages=1, max_details=5, detail_delay_seconds=0.0,
    )
    res = QueshuSource().fetch(FetchContext(channel=ch, session=sess, known_ids=set()))
    assert res.status == "ok"
    assert [r["source_item_id"] for r in res.records] == ["9002"]
    assert res.records[0]["price"] == 22.1
    assert res.records[0]["price_text"] == "22.1元"
    assert res.records[0]["mall_name"] == "京东"
    # 9001 虽托管在 360buyimg.com 图床，仍须零请求直接拦截，严禁请求 /link/9001/ 错配京东链！
    assert not any("/link/9001/" in u for u in requested_urls)
    assert res.skipped_unsupported == 1
    assert "9001" in res.rejected_ids


def test_jingtuitui_source_intro_card_parsing_and_final_price():
    jtt_html = """
    <div class="intro word-break" id="intro_1">
      <img width="50" height="50" src="https://img14.360buyimg.com/pop/test1.jpg">
      <div>吟美护发精油栀子花白茶香氛150ml×2瓶</div>
      <div>京东价：29.9元</div>
      <div>到手价：9.9元</div>
      <div><span>领券：</span>https://coupon.m.jd.com/coupons/show.action?key=k1</div>
      <div><span>抢购：</span>http://item.jd.com/10223722555766.html</div>
    </div>
    """
    sess = MagicMock()
    sess.get.return_value = _mk_resp(200, jtt_html)
    ch = ChannelConfig(
        name="京推推_实时线报", site_key="jingtuitui", default_url="https://www.jingtuitui.com/real",
        fetch_mode="full_sweep", use_fetch_time_as_publish_time=True, max_details=0,
    )
    res = JingtuituiSource().fetch(FetchContext(channel=ch, session=sess, known_ids=set()))
    assert res.status == "ok"
    assert len(res.records) == 1
    rec = res.records[0]
    assert rec["source_item_id"] == "10223722555766"
    assert rec["title"] == "吟美护发精油栀子花白茶香氛150ml×2瓶"
    assert rec["price"] == 9.9
    assert "<" not in rec["title"]
    assert len(rec["extracted_links"]) == 2


def test_pconline_source_detail_links_and_load_jsp_fallback():
    now_str = datetime.datetime.now().strftime("%m-%d %H:%M")
    list_html = (
        '<a href="//best.pconline.com.cn/youhui/701.html">1</a>'
        '<a href="//best.pconline.com.cn/youhui/702.html">2</a>'
        '<a href="//best.pconline.com.cn/youhui/703.html">3</a>'
        '<a href="//best.pconline.com.cn/youhui/704.html">4</a>'
    )
    det_701 = f"""
    <html><head><title>海天酱油组合装多少钱-聚超值</title></head><body>
      <div class="art-txt">
        {now_str} 京东直降 12.9元
        <span class="store">购买店铺：<a href="https://union-click.jd.com/jdc?e=&p=STORE_HOMEPAGE_ONLY/">海天旗舰店</a></span>
        <a href="https://coupon.m.jd.com/coupons/show.action?linkKey=COUP701/">领劵购买</a>
      </div>
      <img src="//img14.360buyimg.com/pc701.jpg">
    </body></html>
    """
    det_702 = f"""
    <html><head><title>大米5kg多少钱-聚超值</title></head><body>
      <div class="art-txt">{now_str} 天猫超市特价 24.9元</div>
      <img src="//img.alicdn.com/pc702.jpg">
    </body></html>
    """
    det_703 = f"""
    <html><head><title>仅优惠券无商品主链多少钱-聚超值</title></head><body>
      <div class="art-txt">{now_str} 京东 <a href="https://coupon.m.jd.com/coupons/show.action?linkKey=ONLYCOUP/">领券</a></div>
      <img src="//img14.360buyimg.com/pc703.jpg">
    </body></html>
    """
    det_704 = f"""
    <html><head><title>跳转暂态超时商品多少钱-聚超值</title></head><body>
      <div class="art-txt">{now_str} 京东特价 39.9元</div>
      <img src="//img14.360buyimg.com/pc704.jpg">
    </body></html>
    """

    def fake_get(url, **_kw):
        if url.endswith("/youhui/"):
            return _mk_resp(200, list_html)
        if "701.html" in url:
            return _mk_resp(200, det_701)
        if "702.html" in url:
            return _mk_resp(200, det_702)
        if "703.html" in url:
            return _mk_resp(200, det_703)
        if "704.html" in url:
            return _mk_resp(200, det_704)
        if "load.jsp?topicId=701" in url:
            return _mk_resp(200, "<script>location.href='https://union-click.jd.com/jdc?e=&p=REAL_PROD_701'</script>")
        if "load.jsp?topicId=702" in url:
            return _mk_resp(302, "", headers={"Location": "https://s.click.taobao.com/pc702"})
        if "load.jsp?topicId=703" in url:
            return _mk_resp(200, "<html>no redirect</html>")
        if "load.jsp?topicId=704" in url:
            raise requests.exceptions.ReadTimeout("timeout")
        return _mk_resp(404, "")

    sess = MagicMock()
    sess.get.side_effect = fake_get
    ch = ChannelConfig(
        name="太平洋聚超值_优惠专区", site_key="pconline",
        default_url="https://best.pconline.com.cn/youhui/",
        params={"section": "youhui", "referer_tag": "YH"},
        fetch_mode="incremental", max_pages=1, max_details=10, detail_delay_seconds=0.0,
    )
    res = PconlineSource().fetch(FetchContext(channel=ch, session=sess, known_ids=set()))
    assert res.status == "ok"
    assert [r["source_item_id"] for r in res.records] == ["701", "702"]
    # 701: 店铺首页链被剔除，load.jsp 真商品链居首，且券链末尾斜杠已洗净
    urls_701 = [x["url"] for x in res.records[0]["extracted_links"]]
    assert urls_701 == [
        "https://union-click.jd.com/jdc?e=&p=REAL_PROD_701",
        "https://coupon.m.jd.com/coupons/show.action?linkKey=COUP701",
    ]
    assert "领券购买" in res.records[0]["tutorial_text"]
    assert res.records[1]["extracted_links"][0]["url"] == "https://s.click.taobao.com/pc702"
    # 703 仅含纯券无商品主链被 Fail-Closed 拦截进 rejected_ids；704 暂态超时仅记 detail_errors、绝不拉黑 rejected_ids！
    assert "703" in res.rejected_ids
    assert "704" not in res.rejected_ids
    assert any(e.get("item_id") == "704" for e in res.detail_errors)


def test_fault_isolation_channel_scope_consec_backoff_and_startup_staggering(monkeypatch, tmp_path):
    """验证单频道限流隔离、连续报错自动单频道退避、跨站故障零扩散，以及多群站点启动波次错峰。"""
    from services.deal_pipeline import run_fetch_stage, stagger_initial_channel_last_run

    _patch_pipeline_log_paths(monkeypatch, tmp_path)

    # 1. 启动错峰：12 群大站点保留前 6 群立即可抓，后 6 群平滑分散在未来窗口内；小站点全部立即可抓
    now_ts = 1_800_000_000.0
    big_chs = [
        ChannelConfig(name=f"BIG_{i}", site_key="bigsite", default_url="https://b.test", interval_seconds=1200)
        for i in range(12)
    ]
    small_chs = [
        ChannelConfig(name=f"SM_{i}", site_key="smallsite", default_url="https://s.test", interval_seconds=1200)
        for i in range(3)
    ]
    staggered = stagger_initial_channel_last_run(big_chs + small_chs, now_ts=now_ts, burst_threshold=8, immediate_wave=6)
    for i in range(6):
        assert f"BIG_{i}" not in staggered
    for i in range(6, 12):
        assert f"BIG_{i}" in staggered
        # 尚未到期（距到期剩余 > 0）
        assert (now_ts - staggered[f"BIG_{i}"]) < 1200
    for i in range(3):
        assert f"SM_{i}" not in staggered

    # 2. rate_limit_scope="channel"：仅冷却故障频道，绝不连坐同站健康频道
    class _Partial429Src(BaseDealSource):
        site_key = "multi"

        def fetch(self, ctx: FetchContext) -> FetchResult:
            if ctx.channel.name == "CH_BAD":
                return FetchResult(status="error", http_status=429, request_url="https://m.test/bad", elapsed_ms=1.0, rate_limited=True)
            return FetchResult(status="ok", http_status=200, request_url="https://m.test/ok", elapsed_ms=1.0, allow_empty_ok=True)

    repo = MagicMock()
    repo.col.count_documents.return_value = 0
    repo.get_existing_detailed_ids.return_value = set()
    repo.save_batch.return_value = {"inserted": 0, "updated": 0}
    repo.generate_pool_summary.return_value = {"total_records": 0}

    cooldown_map = {}
    chs = [
        ChannelConfig(name="CH_BAD", site_key="multi", default_url="https://m.test/bad", sleep_after=0.0, rate_limit_scope="channel"),
        ChannelConfig(name="CH_OK", site_key="multi", default_url="https://m.test/ok", sleep_after=0.0, rate_limit_scope="channel"),
    ]
    out = run_fetch_stage(
        repo=repo, session=MagicMock(), cycle_num=1, channels=chs,
        channel_last_run={}, site_cooldown_until=cooldown_map,
        source_registry={"multi": _Partial429Src()},
    )
    assert "multi" not in cooldown_map
    assert cooldown_map.get("CH_BAD", 0) > 0
    assert next(t for t in out["tasks"] if t["task_name"] == "CH_OK")["status"] == "success"

    # 3. 连续 3 轮非限流失败：自动单频道退避隔离，同站其他频道完全不受影响
    class _BrokenOneSrc(BaseDealSource):
        site_key = "iso"

        def fetch(self, ctx: FetchContext) -> FetchResult:
            if ctx.channel.name == "ISO_BROKEN":
                return FetchResult(status="error", http_status=500, request_url="https://i.test/b", elapsed_ms=1.0)
            return FetchResult(status="ok", http_status=200, request_url="https://i.test/ok", elapsed_ms=1.0, allow_empty_ok=True)

    tracker = {}
    cd2 = {}
    iso_chs = [
        ChannelConfig(name="ISO_BROKEN", site_key="iso", default_url="https://i.test/b", interval_seconds=10, sleep_after=0.0),
        ChannelConfig(name="ISO_GOOD", site_key="iso", default_url="https://i.test/ok", interval_seconds=10, sleep_after=0.0),
    ]
    for cyc in (1, 2, 3):
        run_fetch_stage(
            repo=repo, session=MagicMock(), cycle_num=cyc, channels=iso_chs,
            channel_health_tracker=tracker, channel_last_run={}, site_cooldown_until=cd2,
            source_registry={"iso": _BrokenOneSrc()},
        )
    assert "iso" not in cd2
    assert cd2.get("ISO_BROKEN", 0) > time.time()
    out4 = run_fetch_stage(
        repo=repo, session=MagicMock(), cycle_num=4, channels=iso_chs,
        channel_health_tracker=tracker, channel_last_run={}, site_cooldown_until=cd2,
        source_registry={"iso": _BrokenOneSrc()},
    )
    assert next(t for t in out4["tasks"] if t["task_name"] == "ISO_BROKEN")["status"] == "cooldown_skipped"
    assert next(t for t in out4["tasks"] if t["task_name"] == "ISO_GOOD")["status"] == "success"


def test_tb3_generic_shortlink_and_jr_jd_and_domain_boundary_isolation():
    """回归测试：
    1. tb3.cn 为第三方通用短链（实证跳转小红书/微信/银行/支付宝/百度网盘），绝不可再被判为淘宝或因 `3.cn` 子串误判为京东；
    2. 京东金融 `jr.jd.com` / `u.jr.jd.com`、小红书 `xhslink.com` / `xiaohongshu.com` 均在零 AI 门禁前被拦截；
    3. 真正的 `3.cn`、`u.jd.com`、`m.tb.cn`、`p.pinduoduo.com` 及混合帖中带真电商链的正常放行（零误杀）。
    """
    from models.product import (
        JD_DOMAINS,
        SUPPORTED_ECOMMERCE_DOMAINS,
        TAOBAO_DOMAINS,
        classify_user_input,
        detect_platform_signal,
        url_matches_domains,
    )
    from services.deal_sources.filters import (
        has_strong_ecommerce_anchor,
        is_confirmed_unsupported_deal,
    )

    assert "tb3.cn" not in TAOBAO_DOMAINS
    assert "tb3.cn" not in SUPPORTED_ECOMMERCE_DOMAINS

    # 1. 用户实测案例：百度网盘 + 梧桐姥姥小红书 tb3.cn 短链
    xhs_post = (
        "❶20点 百度网盘瓜分失败的\n现在记得去开哈 分的挺大的\n"
        "❷限江浙沪地区 梧桐姥姥xhs\n抽1k份饮品品鉴官 感兴趣看规则\n👉\nhttps://tb3.cn/AdITaz"
    )
    assert url_matches_domains("https://tb3.cn/AdITaz", SUPPORTED_ECOMMERCE_DOMAINS) is False
    assert url_matches_domains("https://tb3.cn/AdITaz", JD_DOMAINS) is False
    assert detect_platform_signal("https://tb3.cn/AdITaz") is None
    assert detect_platform_signal("tb3.cn/AdITaz") is None
    assert detect_platform_signal(xhs_post) is None
    assert classify_user_input("https://tb3.cn/AdITaz")["kind"] == "unsupported_url"
    assert has_strong_ecommerce_anchor([{"url": "https://tb3.cn/AdITaz"}], [], text=xhs_post) is False

    # 2. 京东金融 u.jr.jd.com & 小红书直链 xhslink.com / xiaohongshu.com
    jr_url = "https://u.jr.jd.com/uc-fe-wxgrowing/cloudgoose/index/?channelLv=abc"
    assert url_matches_domains(jr_url, JD_DOMAINS) is False
    assert url_matches_domains(jr_url, SUPPORTED_ECOMMERCE_DOMAINS) is False
    assert detect_platform_signal(jr_url) is None
    assert is_confirmed_unsupported_deal(links=[{"url": jr_url}]) is True
    assert has_strong_ecommerce_anchor([{"url": jr_url}], [], text=jr_url) is False

    xhs_url = "https://xhslink.com/o/2Ws3PFD6MOZ"
    assert is_confirmed_unsupported_deal(links=[{"url": xhs_url}]) is True
    assert has_strong_ecommerce_anchor([{"url": xhs_url}], [], text=xhs_url) is False

    # 3. 零误杀正向验证：真正的 3.cn / u.jd.com / m.tb.cn / p.pinduoduo.com 及含真商品链的混合帖必须正常放行
    assert url_matches_domains("https://3.cn/3hsA-5Vz", JD_DOMAINS) is True
    assert detect_platform_signal("https://3.cn/3hsA-5Vz") == "jd"
    assert detect_platform_signal("3.cn/3hsA-5Vz") == "jd"
    assert detect_platform_signal("https://m.tb.cn/h.jzIBkOG") == "taobao"
    assert has_strong_ecommerce_anchor([{"url": "https://3.cn/3hsA-5Vz"}], []) is True
    assert has_strong_ecommerce_anchor(
        [{"url": "https://tb3.cn/AdITaz"}, {"url": "https://u.jd.com/h6EbVpC"}],
        [],
    ) is True
    assert is_confirmed_unsupported_deal(
        links=[{"url": xhs_url}, {"url": "https://u.jd.com/h6EbVpC"}]
    ) is False


def test_baicaio_strips_empty_ghost_anchors_without_touching_visible_links():
    """回归测试：白菜哦富文本残留空体锚点（<a href="..."></a>，无字无图）必须在 tgo 解包前剥离，
    绝不把隐藏跨平台旧链带入 extracted_links 或 tutorial_text，也不浪费 tgo 请求；
    同时保留所有带文字或图片的合法可见链接。
    """
    bc_list = """
    <ul class="J_item">
      <li class="item"><a href="https://www.baicaio.com/item/1008375.html"><img src="https://img.test/1008375.jpg"></a><div class="title"><a>船歌鱼水饺 49.9元</a></div></li>
    </ul>
    """
    bc_det = """
    <h1>船歌鱼水饺 <span class="fc-red">49.9元</span></h1>
    <div class="mt-15 biaoqian"><a title="商城：京东商城">京东</a></div>
    <span>发表时间：2026-12-26 10:00</span>
    <a class="btn-3" href="/?m=item&a=tgo&to=REAL_JD">去购买</a>
    <!--正文start-->
    <p><a href="https://s.click.taobao.com/km8RN0u" rel="nofollow" target="_blank"></a></p>
    <p><a href="/?m=item&a=tgo&to=GHOST_OLD_COUPON" textvalue="历史模板残余"></a></p>
    <p><a href="/?m=item&a=tgo&to=GHOST_NBSP">&nbsp;</a></p>
    <p>先领<a href="/?m=item&a=tgo&to=REAL_COUPON">满99减50券</a>，再下单实付49.9元</p>
    <p><a href="/?m=item&a=tgo&to=REAL_IMG_LINK"><img src="https://img.test/detail.jpg"></a></p>
    <!--正文end-->
    """
    tgo_calls = []

    def fake_get(url, **kw):
        if "a=tgo" in url:
            tgo_calls.append(url)
            if "REAL_JD" in url:
                return _mk_resp(302, "", headers={"Location": "https://u.jd.com/JD_REAL_ITEM"})
            if "REAL_COUPON" in url:
                return _mk_resp(302, "", headers={"Location": "https://coupon.m.jd.com/coupons/show.action?key=1"})
            if "REAL_IMG_LINK" in url:
                return _mk_resp(302, "", headers={"Location": "https://u.jd.com/JD_IMG_TARGET"})
            return _mk_resp(302, "", headers={"Location": "https://s.click.taobao.com/SHOULD_NOT_CALL"})
        if "1008375.html" in url:
            return _mk_resp(200, bc_det)
        return _mk_resp(200, bc_list)

    sess = MagicMock()
    sess.get.side_effect = fake_get
    ch = ChannelConfig(
        name="白菜哦_编辑推荐",
        site_key="baicaio",
        default_url="https://www.baicaio.com/nice/",
        params={"mode": "nice"},
        max_details=10,
        detail_delay_seconds=0.0,
    )
    res = BaicaioSource().fetch(FetchContext(channel=ch, session=sess)).to_dict()
    assert res["status"] == "ok"
    assert len(res["records"]) == 1
    rec = res["records"][0]
    urls = [lk["url"] for lk in rec["extracted_links"]]
    assert "https://u.jd.com/JD_REAL_ITEM" in urls
    assert "https://coupon.m.jd.com/coupons/show.action?key=1" in urls
    assert "https://u.jd.com/JD_IMG_TARGET" in urls
    # 空壳淘宝旧链与空壳 tgo 均被彻底剥离且未发起无用 tgo 请求
    assert not any("s.click.taobao.com" in u for u in urls)
    assert "s.click.taobao.com" not in rec["tutorial_text"]
    assert not any("GHOST_" in call for call in tgo_calls)
    assert len(tgo_calls) == 3


def test_raw_url_extraction_stops_at_chinese_and_splits_glued_urls():
    """回归测试：parsing 统一复用 models.product.URL_RE，裸链遇到紧贴中文立即截断，
    防止吞入后续说明文字或把两条紧贴的 URL 粘连成一条失效坏链。
    """
    from services.deal_sources.parsing import extract_links_images_and_tokens

    text = (
        "领券：https://coupon.m.jd.com/coupons/show.action?key=abcJV6gw拍：https://u.jd.com/hgcFctj\n"
        "直播间：https://m.tb.cn/h.jBa8v1O领5元券加购一件\n"
        "拼单（https://file-link.pinduoduo.com/43DKfytrKq洗衣液多人拼单）\n"
        "凑单[https://u.jd.com/ha7daHl]"
    )
    links, _, _ = extract_links_images_and_tokens(text)
    urls = [lk["url"] for lk in links]
    assert urls == [
        "https://coupon.m.jd.com/coupons/show.action?key=abcJV6gw",
        "https://u.jd.com/hgcFctj",
        "https://m.tb.cn/h.jBa8v1O",
        "https://file-link.pinduoduo.com/43DKfytrKq",
        "https://u.jd.com/ha7daHl",
    ]


def test_round3_queshu_https_baicaio_spacer_xianbaofun_amp_and_zhetaoke_qq_reply():
    """第 3 轮单模块净化回归测试：
    1. 缺书网把 http://*.360buyimg.com 封面自动升级为 https://；
    2. parsing 过滤百度编辑器 1x1 占位图 spacer.gif（不区分大小写）且不影响真实商品图；
    3. 线报酷自动解开双重转义 `&amp;amp;` 还原干净查询参数；
    4. 折淘客剥离行首 QQ 回复元数据头 `[Reply,MsgID=...][@...]`，不污染正文与锚点。
    """
    from services.deal_sources.parsing import extract_links_images_and_tokens
    from services.deal_sources.queshu import parse_queshu_page

    # 1. 缺书网 http://*.360buyimg.com -> https://
    qs_html = """
    <div id="jianlou_book">
      <a href="/book/888001/"><img class="img120" src="http://img11.360buyimg.com/n1/book888.jpg"></a>
      <strong><a href="/book/888001/">三体全集精装典藏版</a></strong>
      <div>捡漏价：39.9 [ 京东 ] 2026-12-27 01:00</div>
      <a href="/link/888001/1/">去购买</a>
    </div>
    """
    qs_items = parse_queshu_page(qs_html)
    assert len(qs_items) == 1
    assert qs_items[0]["images"] == ["https://img11.360buyimg.com/n1/book888.jpg"]

    # 2. parsing 屏蔽 spacer.gif 占位图
    html_with_spacer = (
        '<img src="https://www.baicaio.com/static/ueditor/themes/default/images/spacer.gif">'
        '<img src="https://www.baicaio.com/images/SPACER.GIF">'
        '<img src="https://img.alicdn.com/real_photo.jpg">'
        '<a href="https://u.jd.com/h6EbVpC">去购买</a>'
    )
    _, imgs, _ = extract_links_images_and_tokens(html_with_spacer)
    assert imgs == ["https://img.alicdn.com/real_photo.jpg"]

    # 3. 线报酷双转义 &amp;amp; 还原
    xb_payload = {
        "code": 0,
        "data": {
            "items": [
                {
                    "id": 99001,
                    "title": "维达抽纸24包 19.9元",
                    "author": "发报员Y",
                    "published_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    "content_html": (
                        '<p>领券：<a href="https://coupon.m.jd.com/coupons/show.action?key=k1&amp;amp;roleId=r2">'
                        '满29减10</a> 下单：<a href="https://u.jd.com/h6EbVpC">直达</a></p>'
                    ),
                }
            ]
        },
    }
    sess_xb = MagicMock()
    sess_xb.get.return_value = _mk_resp(200, json_data=xb_payload)
    ch_xb = ChannelConfig(
        name="线报酷_好单线报_发报员Y",
        site_key="xianbaofun",
        default_url="https://new.xianbao.fun/category-haodan/",
        params={"cate": "haodan", "limit": 20, "author_whitelist": ["发报员Y"]},
    )
    res_xb = XianbaoFunSource().fetch(FetchContext(channel=ch_xb, session=sess_xb)).to_dict()
    assert res_xb["status"] == "ok" and len(res_xb["records"]) == 1
    xb_urls = [lk["url"] for lk in res_xb["records"][0]["extracted_links"]]
    assert "https://coupon.m.jd.com/coupons/show.action?key=k1&roleId=r2" in xb_urls
    assert all("&amp;" not in u for u in xb_urls)

    # 4. 折淘客剥离行首 QQ [Reply,...][@...] 头部元数据
    now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    ztk_html = f"""
    <td>
      <div class="sc-product">
        <a data-id="45225832"></a>
        <div class="product-tit1">
          [Reply,MsgID=1234567890,SendQQ=10086,Time=1766700000][@10086] 蒙牛特仑苏纯牛奶250ml*16盒<br>
          叠加券后36.9元<br>
          https://u.jd.com/h6EbVpC
        </div>
        <div><span>{now_str}</span></div>
      </div></div>
    </td>
    """
    sess_ztk = MagicMock()
    sess_ztk.get.return_value = _mk_resp(200, text=ztk_html)
    ch_ztk = ChannelConfig(
        name="折淘客_阿荣选品群",
        site_key="zhetaoke",
        default_url="https://www.zhetaoke.com/xianbao.aspx?id=10000156&page=1&q=&plat=",
        params={"group_id": "10000156", "lookback_hours": 2.0},
        max_pages=1,
        detail_delay_seconds=0.0,
    )
    res_ztk = ZhetaokeSource().fetch(FetchContext(channel=ch_ztk, session=sess_ztk)).to_dict()
    assert res_ztk["status"] == "ok" and len(res_ztk["records"]) == 1
    rec_ztk = res_ztk["records"][0]
    assert "[Reply," not in rec_ztk["title"]
    assert "[Reply," not in rec_ztk["tutorial_text"]
    assert "SendQQ=" not in rec_ztk["tutorial_text"]
    assert "蒙牛特仑苏纯牛奶" in rec_ztk["title"]
    assert [lk["url"] for lk in rec_ztk["extracted_links"]] == ["https://u.jd.com/h6EbVpC"]

