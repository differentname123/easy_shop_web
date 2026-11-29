# -*- coding: utf-8 -*-
"""
京东联盟推手平台 API 自检与验证程序 (极简精炼版 · 支持多 ZTK_APPKEY_LIST 自动轮询与故障切换)
基于折淘客 (折京客) 及京东官方网关协议，作为全项目京东功能的唯一基准实现。

================================================================================
【京东联盟 API 全链路实证基准规范：哪些可用 (✅) vs 哪些不可用 (❌)】
================================================================================
所有后续业务代码（jd_client.py / jd_adapter.py）必须严格以本文件实测结论为准，严禁发散猜测：

一、【功能 1：实时榜单选品 (`open_jd_union_open_goods_rank_query.ashx`)】
  - ✅ 可用：`sortType=1` (2小时实时热推榜)、`sortType=3` (24小时今日热销榜)，`rankId=200000`，
    返回京东联盟加密 `itemId`（如 `2JQkZkZ2nGOIkKHE8K75IkKfe6mXtQ_3SD7M7MGcugkXyuI4w`）。
  - ✅ 可用商品链接拼接格式：`https://jingfen.jd.com/detail/{itemId}.html`
    （实测既可在浏览器正常访问，也可直接传入转链接口完成转链）。
  - ❌ 严禁拼接格式：`https://item.jd.com/{itemId}.html`
    （加密 `itemId` 拼接到 `item.jd.com` 后浏览器无法打开 [404]，且传入转链接口必报 `2001104 商品不在推广中`）。
  - ❌ 严禁使用个人 `jd_app_key` 直连京东官方榜单：京东生成的加密 `itemId` 与调用方 `app_key` 强绑定，
    用个人 `jd_app_key` 拿到的榜单 `itemId` 传给折淘客转链接口会有 30%~40% 报 `2001104` 或 `2001917`。
  - ⚠️ 【2026-11-23 实测纠偏与补充】：
    * 个人 `jd_app_key` 直连 `jd.union.open.goods.rank.query` 实测连续 5 页均可用（146–170ms），返回字段与前 20 条商品与折淘客 `rank_query` 20/20 完全一致；
    * 本轮拿个人榜单前 20 个 `itemId` 传给折淘客 `goods_query`（20/20）、`byunionid_get`（10/10）、`api_detail`（5/5）均通过，但鉴于历史存在跨 `app_key` 不认风险且折淘客榜单不占 `1000` 池（54/54=100%），推荐以折淘客为主力、解除死锁后将官方直连榜单作为灾备兜底；
    * 个人 `myself_jd_app_key` 的 `jd.union.open.goods.query`、`jingfen.query`、`material.query`、`promotiongoodsinfo.query`、`bigfield.query` 即使过了零点且当日 0 调用（00:57 与 13:05 跨天实测）仍 100% 报 `code=2000: 已达接口调用上限，请0点后再试 (pin for api Limited, listId=533)`，证实基础账号查品/选品日配额为 0；`byunionid.get`、`bysubunionid.get` 与 `jd.union.open.coupon.query` 永久报 `403: 无访问权限`；`common.get` 报 `2001701: 不支持siteId用于此种方式推广`（未配独立媒体 `siteId`）；仅 `goods.rank.query` 与 `order.row.query` 100% 正常（隔夜订单 45/45 零错）。

二、【功能 2：全网关键词搜索 (`api_quanwang.ashx`)】
  - ✅ 可用：`type=2`, `youquan=1`, `sort="new"`，返回加密 `tao_id` 及 `item_url` (`https://jingfen.jd.com/detail/{tao_id}.html`)。
  - ⚠️ 【2026-11-23 实测更新】：早期短关键词（如 `"纸巾"`/`"可乐"`）曾被拒，2026-11-23 实测 2 字符 `"纸巾"` 已可直接返回结果；支持 `u.jd.com`、`jCommand`、加密 ID 查询；**不支持** `union-click.jd.com` 长链（报 `301: 关键词参数输入错误`）与纯数字 SKU；且当 ZTK `goods_query` 公共池拥堵触发 `1000` 时，`api_quanwang` 会同步退化返回假空结果 `301: 无符合条件的数据`。

三、【功能 3：单品详情查询 (`api_detail.ashx`) 与 `301: 对应宝贝已下架` 二义性裁决规范】
  - ✅ 【2026-11-23 实测：超预期全格式支持与高抗压】：
    传入 `tao_id` 参数，`type=1`，实测**直接支持以下 6 种格式**返回完整详情、轮播图 `small_images` 与 `https://jingfen.jd.com/detail/{tao_id}.html`：
    1. 50 位加密 `itemId` / `tao_id`（含跨 `app_key` 官方榜单解密 `itemId`）；
    2. 京粉详情页链接 `https://jingfen.jd.com/detail/{id}.html`；
    3. 推广短链 `https://u.jd.com/xxx`（**包括落地页是纯数字 SKU 的活跃推广短链如 `oO99YvK`**）；
    4. 联盟推广长链 `https://union-click.jd.com/jdc?...`；
    5. 完整京口令 (`jCommand`)；
    6. 精简京口令 (`jShortCommand`)。
    单把 `ZTK_APPKEY` 实测连续 80 次并发（50.9 QPS）零报错，且在夜间局部 `1000` 限流期间（23:18 实测）仍保持 57–68ms 稳定可用，因此底层的冷却锁仍保持独立隔离，不因局部 `goods_query` 限流误杀健康 `api_detail`。
  - 🚨 【2026-11-24 白天高峰全量日志与对照实测纠偏：`1001` 全局拥堵期 `api_detail` 与 `goods_query` 同步受波及】：
    * **全天潮汐规律（2026-11-25 连续 26h 实证纠偏）**：真正的 100% 无阻黄金畅通窗仅 **`00:00–08:30`**（昨晚 `23:59:50` 仍在熔断，过零点 2 分钟 `00:01:59` 立即 `重试=0` 全线放行）；**`08:30–23:59`**（含白天工作时段及 `16:00–23:59` 晚高峰，仅 `12:07`/`21:00` 等偶发短时波谷）折淘客 `:20000` 后端共享京东查询池均会周期性触发全网 **`1001` 拥堵**（甚至停发 4 分钟后仅发 4 个也立即报错）。
    * **伪装症状**：在 `1001` 全局拥堵期（区别于单 Key 局部 `1000`），`goods_query` 全部报 `status=301: ...1001`，而 **`api_detail` 会与 `goods_query` 同步瘫痪，并将所有在售合法商品统一伪装成 `301: 对应宝贝已下架`**（14:02 实测 3 Key 全部 0/15，而 13:55 与 14:21 波谷同一批商品立刻 20/20 返回 `200 OK`）。
    * 唯一在白天 `1001` 拥堵期全程保持 100% 稳定的仅 `byunionid_get`（1027/1027）、`rank_query`（80/80）与 `jingfen_query`。
  - ⚠️ 【2026-11-23 二次实证补全：突发突发脉冲 `301` 窗与 `union-click` 差异】：
    * **高频连续突发保护**：在真实脚本或并发清洗中若对单 Key 无间隔连续打 `api_detail.ashx`，会触发短时 IP/账户窗口全部 Key 同步返回 `301: 对应宝贝已下架`（`ztk_ambiguous_301=True`）；生产实测 3748 次 `301` 连打满 3 把 Key 并耗尽 `goods_query` 选品池配额。因此客户端必须对 `api_detail` 启用独立微节流（`0.35s/Key`）且遇 `301: 对应宝贝已下架` **第 1 把 Key 立即早停（绝不连打 3 把 Key 放大风控）**。
    * **`union-click.jd.com` 对 `api_detail` 兼容边界**：部分可转链的 `union-click.jd.com/jdc?...` 会令 `api_detail` 返回 `301`，因此不得凭 `api_detail(u.jd/union-click/京口令)` 返回 `301` 直接短路判为 `PRODUCT_OFF_PROMOTION`，仍需由 `goods_query -> HDK` 或 `byunionid_get` 生成新 `u.jd.com` 后补 1 次 `api_detail` 完成核验。
    * **可信重定向后缀**：JD 短链真实落地页除 `jd.com`、`3.cn` 外，已实测包含京东国际 `jd.hk` 与京东健康 `yiyaojd.com`（如 `npcitem.jd.hk` / `item.yiyaojd.com`），`_is_trusted_jd_redirect_url` 必须同步放行。
  - ❌ 不可用入参：
    1. 纯数字旧版 SKU ID（如 `"100012043978"`），接口直接报错 `{"status": 301, "content": "对应宝贝已下架"}`。
    2. 34 位主图指纹（如 `"6a0eae0eF1e13f63b_00833203205e8c7e"`）：2026-11-23 实测仍复现串货，误将 `"0083320320"` 当数字 SKU 返回无关商品 `"研华PCA-6114P12-0B"`，严禁传入 `api_detail.ashx`！
  - ⚠️ 【2026-11-23 重大二义性纠偏（旧假设已推翻）】：
    * **已证实旧裁决逻辑存在致命误判**：`jd_adapter.py` 原先用“`api_detail` 返回 `301: 对应宝贝已下架` 时调 `byunionid_get`，若转链成功就判定 `api_detail` 被限流并拉下全局冷却锁 `mark_catalog_rate_limited()`”。
    * **2026-11-23 跨天实测反例**：
      1. 凌晨对停推加密 ID `YRQafyCEaFDJag78gSKrJagzasiirQ_3bnREOlDJSyoYeHEIH` 实测：`api_detail` 返回 `301: 对应宝贝已下架`、`goods_query` 返回 `code=200, data=[]`，**但 `byunionid_get` 仍返回 `code=200` 并生成推广链**；至午间 13:15 商家重新恢复推广后，三方才同步重新出卡；
      2. 长期无卡/会场短链 `https://u.jd.com/o19hsre` 跨天复测（凌晨 & 13:05–13:15）始终呈现：`api_detail` 返回 `301: 对应宝贝已下架`、`goods_query` 返回 `code=200, totalCount=0`、好单库 `v3/jd_goods_search` 返回 `code=200, n=0`，**但 `byunionid_get` 依然稳定返回 `code=200`（`jCommand="12:/热门促销会场！！..."`）且 `tkl_piliang` 返回 `status=200, tao_id=""`**。
    * **新裁决铁律**：`byunionid_get == 200` 只能证明“能生链（含会场兜底链）”，**绝不能反推出 `api_detail` 被限流**，更严禁据此锁死全局冷却！注意 `api_detail.ashx` 必须传 `unionId`（缺省报 `301: unionId不能为空`）；多 Key 轮询全部 `301: 对应宝贝已下架` 后，应使用 `goods_query(itemIds=...)` 或好单库区分真实限流 vs `code=200, data=[]` 无卡/下架。
  - ❌ 严禁在转链时无条件预调 `api_detail.ashx`：`api_detail.ashx` 与 `api_quanwang.ashx` 在无需查卡的纯会场转链时不应额外浪费详情请求。

四、【功能 4：统一推广转链 (`open_jing_union_open_promotion_byunionid_get.ashx`)】
  - ✅ 可用 `materialId` 格式（以下 3 种格式实测均 100% 一步转链成功）：
    1. 直接传入裸加密 ID：`materialId = "2JQgZkZ2nGOIkKfYjWWTIkKfYjWWTQ_3SD7M7MGcugkXyuI4w"`
    2. 传入京粉详情页链接：`materialId = "https://jingfen.jd.com/detail/2JQgZkZ2nGOIkKfYjWWTIkKfYjWWTQ_3SD7M7MGcugkXyuI4w.html"`
    3. 传入联盟推广短链接：`materialId = "https://u.jd.com/xxx"`
  - ❌ 不可用 `materialId` 格式（严禁使用）：
    1. ❌ `https://item.jd.com/{encrypted_id}.html`：无法访问且无法转链，必报 `2001104 商品不在推广中`。
    2. ❌ 纯数字 SKU ID（如 `100012043978` 或 `https://item.jd.com/100012043978.html` 或 `https://jingfen.jd.com/detail/100012043978.html`）：
       接口直接报错 `{"status": 301, "content": "很抱歉！不支持数字id转链！"}`。
  - ✅ 可用 `positionId` (`promoter_id`)：传入任意纯数字（如站长默认 `3110104129` 或推手数字 ID `8899`），
    免去后台建位，成交后在订单 `positionId` 字段原封不动透出。

五、【功能 5：增量订单拉取 (`open_jing_union_openz_order_row_query.ashx` 二跳官方网关)】
  - ✅ 可用：折淘客使用 `jd_app_key` + `jd_app_secret` 签名并返回 `https://api.jd.com/routerjson?...`，
    本地直接请求京东官方网关获取真实订单行（或由个人 `jd_app_key` 直连官方 `jd.union.open.order.row.query`）。
  - ⚠️ 协议约束：查询时间窗跨度不得超过 1 小时 (`<= 3600s`)，推荐 `type=3` (按更新时间查询)。
  - ✅ 【2026-11-26 订单与商品库主图指纹闭环实证】：请求参数固定携带 `fields="goodsInfo,categoryInfo"` 时，京东官方订单行原生返回 `goodsInfo.imageUrl`（官方 `360buyimg.com/jfs/...` 主图）；实测线上真实订单经 `extract_jd_image_key(goodsInfo.imageUrl)` 提取主图指纹后与 `products.product_id` **5/5（100%）精准匹配**。`JdAdapter.normalize_order` 现同步保留 `goods_id`（原始数字 `skuId`，向后兼容）、`goods_thumbnail_url`（`goodsInfo.imageUrl`）与 `canonical_goods_id`（主图指纹），彻底打通京东爆料佣金归因与商品有效下单计数。
  - ✅ 【2026-11-29 礼金订单实盘契约验证】：实测真实礼金下单行（`orderId: 3697485011046555`, 订单状态 `validCode=16`, 计佣 `estimateCosPrice=9.8`, `estimateFee=1.85`, `actualFee=0.0`），京东官方 `jd.union.open.order.row.query` 原生返回 `giftCouponKey: "12dd13b395f6cfaf"` 与 `giftCouponOcsAmount: 2.0`（单位：元）；其中 `estimateFee`/`actualFee` 为扣除礼金成本前的毛佣金。`JdAdapter.normalize_order` 通过 `models/order.py::build_netted_commission_fields` 保留原始 `estimated_commission_yuan` / `settled_commission_yuan` / `gross_commission_yuan` 供对账，提取 `cash_gift_key` 与 `cash_gift_amount_yuan`，并将净佣金 `promotion_amount_yuan` 统一计算为 `max(0.0, gross - cash_gift_amount_yuan)`（上例实得 `0.0`，杜绝向推手/爆料人超额返佣）。

六、【功能 6：万能转链与详情反查 (`convert_and_resolve_universal_input` 第一性原理实现：直接原样透传折淘客，零模糊搜索兜底)】
  - ✅ 核心原则：直接将用户输入的原始文本 (`raw_text`) 原样透传给折淘客 `open_jing_union_open_promotion_byunionid_get.ashx` (`chainType=3`)，
    严禁在转链失败时提取商品标题调用 `api_quanwang.ashx` 模糊搜索取首条商品顶替（杜绝“指鹿为马”转错商品）。
  - ✅ 可用用户自带输入格式（均支持一步转链为当前推手 `positionId` 的推广短链/京口令，并反查商品详情，共 8 类全覆盖）：
    1. ✅ 京东联盟加密 `itemId` / `goods_sign`（裸加密 ID）
    2. ✅ 京粉落地页链接：`https://jingfen.jd.com/detail/{encrypted_id}.html`
    3. ✅ 已有推广短链接：`https://u.jd.com/xxx`（或包含该短链的混合分享文案）
    4. ✅ 联盟推广长链接：`https://union-click.jd.com/jdc?e=...`
    5. ✅ 京东完整口令文案：如 `3！LAHGh6yaj3H2SI21！ CA3576 「抢购...」` 或含 `猄`/`崠` 变形字口令
    6. ✅ 京东纯短口令 (`jShortCommand`)
    7. ✅ 本平台生成的完整推广口令文案 (`command_text`，多行含 `u.jd.com` 与短口令)
    8. ✅ 社群混排长促销文案（如 `★京东超级补贴★...[下单链接：https://u.jd.com/xxx]返红包...`，当 `u.jd.com` 短链后紧贴 `]` 或中文且无京口令时，自动剥离非 ASCII 尾缀重试一次折淘客转链）
  - ✅ 详情反查与极简 4 步直线链路（2026-11-23 全量线上日志实证简化）：
    - **已永久淘汰尾端冗余兜底**：生产全量样本统计 `tkl_piliang` 救活率仅 `0.06% (1/1788)` 且缺多图缺券链、`api_quanwang` 兜底救活率 `0.00% (0/468)`，两者均已永久移除；同时去除 `goods_query` 冷却锁对独立 `api_detail` 与 `byunionid_get`（`5212/5213 = 99.98%` 成功）的全局误杀门卫。
    - **统一查卡 4 步直线**：已知加密 ID / `jingfen` / `u.jd.com` / `union-click` / 京口令（`！...！`，严格排除无链接无口令纯文案）统一走 `api_detail`（独立池） -> `goods_query`（共享 `1000`/`1001` 选品池） -> 好单库 `v3/jd_goods_search` -> 0 配额轻解包（含 `jd.hk`/`yiyaojd.com`）；
    - **唯一转链出口 `byunionid_get`**：非裸京口令且已获卡直接 `byunionid_get -> HDK`；裸京口令或混排文案原样（优先提取嵌入官网 URL）透传 `byunionid_get -> HDK`，若新产出 `u.jd.com` 短链再补 1 次 `api_detail` 查卡，仍未出卡严格 Fail-Closed 标为 `degraded_product`。
  - ❌ 不可用输入：`https://item.jd.com/{数字SKU}.html` 或无链接/无口令的纯文本标题（直接拦截报错，绝不模糊搜索兜底）。

七、【频控与高可用唯一有效方案 (`ZTK_APPKEY_LIST` 自动故障切换 · 含池边界纠偏)】
  - ❌ 已证伪：同一 `appkey` 下用 `open_jing_union_open_goods_query.ashx` 给 `api_quanwang.ashx` / `api_detail.ashx` 兜底（共享同一 `1000` 限流计数器，救活率 0% 且双倍消耗配额）。
  - ⚠️ 【2026-11-24 白天实测边界纠偏】：多 `ZTK_APPKEY` 轮询仅对“单把 Key 自身 QPS 超频”有效；在**折淘客后端共享京东查询池触发全网 `1001` 拥堵**时完全无效，换绑另一个人的京东 `unionId` 申请第 4 把免费折淘客 Key 也依然受同一池限制！
    * **对照组实证（2026-11-24 14:02 拥堵期 vs 14:22 畅通期）**：使用未在折淘客授权的虚假 `unionId="1000000001"` 调用 `goods_query`，在 `14:02` 直接先被 `1001` 拦截（尚未进入 `unionId` 授权校验），仅在 `14:22` 池恢复后才走到 `请先进行京东授权`；虚假 `appkey` 则最先报 `appkey不正确`。
    * **密文池实证**：传入空 `unionId=""` 调 `rank_query` 与真实 `unionId` 产出的 `itemId` 属于同一加密池（同前缀/后缀），而同一真实 `unionId` 直连个人 `jd_app_key` 产出的 `itemId` 为完全不同密文；且 3 把 `ZTK_APPKEY` 查 `goods_query` 返回完全相同的 `callerItemId`。证明折淘客 `:20000` 使用的是折淘客服务端共享的企业级京东联盟应用池；真正独立方案只能是接入**另一家独立第三方平台**或升级自有 **有真实 `goods.query` 配额的京东官方 `app_key`**。

八、【商品唯一标识 (`product_id` / `goods_id`) 与动态调用令牌 (`goods_sign`) 职责解耦铁律（防重复入库核心基准）】
  - ❌ 为什么不能把京东加密 `itemId` / `tao_id` 直接作为数据库唯一主键 `product_id`？
    1. **跨时间窗口动态加盐**：同一接口（如榜单 `open_jd_union_open_goods_rank_query.ashx` 或搜索 `api_quanwang.ashx`）返回的 50 位加密串形如 `<30位前缀>_<19位后缀>`，其中前缀索引 `[14:20]` 与 `[23:29]` 为 6 位动态时间戳盐值（如 `2JQkZkZ2nGOIkK[HE8K75]IkK[fe6mXt]Q_3SD7M7MGcugkXyuI4w` -> 几分钟后变为 `2JQkZkZ2nGOIkK[fwpvzd]IkK[fwpvzd]Q_3SD7M7MGcugkXyuI4w`）。若直接将完整加密串存入 `product_id`，每次轮询都会因盐值刷新而绕过 `(platform, product_id)` 唯一索引重复入库（实测曾导致 223 个唯一商品裂变出 6444 条重复记录）。
    2. **跨接口密钥池差异**：实时榜单接口使用传入的站长 `unionId` 加密生成 `itemId`（如 `BWQ9383WurxZ8X..._3rtcLEOl4l98a1A8AG`），而全网搜索与单品详情接口使用折淘客底层账号池加密生成 `tao_id`（如 `H942Tfk1n9iTlR..._3Mqe07A69i2lWGNpGd`），同一商品在两个接口的加密串完全不同。
  - ✅ 第一性原理最佳唯一标识方案（主图 CDN 唯一指纹提取 + 脱敏密文兜底）：
    1. **主路径（100% 跨接口恒定）**：无论来自榜单 (`imageUrl`)、搜索 (`pict_url`)、详情 (`pict_url`) 还是万能转链反查，京东商品 100% 返回官方 `360buyimg.com` CDN 主图 URL（形如 `https://img14.360buyimg.com/pop/jfs/t1/550472/38/9362/180494/6ae3f40fF84b3cfef/0083320320005d73.jpg`）。提取其末尾两段内容哈希目录与文件名主干 `<parent_hash>_<file_stem>`（如 `"6ae3f40fF84b3cfef_0083320320005d73"`，34位纯字母数字下划线），作为全链路恒定唯一的 `goods_id`（即 MongoDB `product_id`）。
    2. **兜底路径（无主图纯 ID 入参时）**：剥离 50 位加密串前缀 `[14:]` 的动态盐值，取 `f"{prefix[:14]}_{suffix}"` 作为稳定标识。
    3. **职责彻底分离**：
       - `goods_id` / `product_id`：存主图唯一指纹 `<parent_hash>_<file_stem>`，专职负责 MongoDB `(platform, product_id)` 唯一索引去重与前端列表去重；
       - `goods_sign`：存完整 50 位动态加密 `itemId` / `tao_id`，并在每次上游返回新密文时就地刷新，专职用于调用 `api_detail.ashx` 与 `jingfen.jd.com` 转链。
    4. **严禁拿主图哈希 `goods_id` 直接请求 `api_detail.ashx`（防串货铁律）**：
       - 实测发现：若将 34 位十六进制主图指纹（如 `6ab9c932F86c506ae_0083320320b195ad`）误当作 `tao_id` 传给折淘客 `api_detail.ashx`，折淘客底层会将其下划线后的十进制数字段（如 `0083320320` -> SKU `83320320`）当作普通数字 SKU 解析，从而返回完全无关的工业品（如“西门子PLC”或“编码器”），导致严重的详情页串货与数据库污染！
       - 防护闭环：前端跳转必须同时透传真实的 `goods_id` 与 50 位 `goods_sign`；后端服务层遇到仅带 `goods_id`（或 `goods_sign == goods_id`）的请求时，必须先通过 `SIGN_BY_ID_CACHE` 或 MongoDB `product_id` 索引反查还原出 50 位真实 `goods_sign`；且 `jd_adapter._fetch_item` 必须硬性拦截 `is_jd_image_key(target_id)` 并校验返回主图指纹一致性。
    5. **【2026-11-26 无登录重定向提取数字 SKU 实证结案（终态主键坚持主图指纹）】**：
       - ❌ **转链后访问 `u.jd.com` 重定向方案证伪**：实测 15 款真实商品调用 `byunionid_get`（中位 `247ms`）+ 跟跳（中位 `394ms`）仅 **`6/15 (40%)`** 落地 `item.jd.com/{sku}.html`（且继续跟跳 `item.m.jd.com` 时 `6/6 = 100%` 触发 `cfe.m.jd.com/privatedomain/risk_handler/` 风控），其余 **`9/15 (60%)`** 路由至通天塔单品模板 `pro.m.jd.com/mall/active/...?sku=<加密串>`，无明文数字 SKU；
       - ❌ **直访 `jingfen.jd.com/detail/{goods_sign}.html` 首跳 302 不宜作全局主键**：仅读首跳 `Location` 虽可在 50 款串行达 `50/50`（中位 `40ms`，但出现 **`11,183ms`** 长尾尖刺）、100 款 8 线程并发达 `99/100`（中位 `115ms`），但全库 `8,174` 款中仍有 **`76` 条（`0.93%`）非 48/49/55 位跨源加密串 100% 被 302 踢回 `https://www.jd.com`**；且实测提取出的纯数字 SKU 调 `api_detail` / `goods_query` / `byunionid_get` **0/3 全线拒收**；
       - ✅ **终态定案**：`products.product_id` 维持 `0ms` 纯本地 `360buyimg.com` 主图指纹不变（虽实测 `9/20` 同名异指纹组系商家换主图导致，但全库占比极低且无外部 HTTP/风控雪崩风险）；订单归因与有效下单数统一复用官方 `order.row.query` 自带的 `goodsInfo.imageUrl` 主图指纹 `canonical_goods_id` 精准对齐。

九、【2026-11-23 实测补充：`goods_query` 20 批量对齐、`tkl_piliang` 格式边界、多 Key 共享池与好单库现状】
  1. **折淘客 `open_jing_union_open_goods_query.ashx`（全网实时查询与 20 批量查卡）**：
     - ✅ 仅支持 `GET`（实测 `POST` 报错 `301: appkey不能为空`）。
     - ✅ **`itemIds` 批量上限硬约束 = 20 个**（传 20 个 `340ms` 返回 `20/20`；传 30 个报 `code=400: 入参itemIds集合一次最多支持查询20个`；过长还可能触发 IIS `maxQueryString` 返回非 JSON）。
     - ✅ **批量对齐唯一真源 = `oriItemId`**：批量响应不保证顺序一致，且返回的 `itemId` 会被京东重加密加盐（实测 0/9 字节匹配输入），绝不能用 `itemId` 或位置下标对齐！必须使用官方原样回传的 `oriItemId` 对齐（实测 9/9 及跨 Key 20/20 实现 100% 精准对齐）。
     - ✅ **混入坏数据不连坐**：批量中夹带伪造 50 位假 ID、纯数字 SKU 或乱码字符串时，正常商品仍全部返回且 `code=200`。
     - ✅ **`keyword` 入参兼容**：除关键词外，直接传入 `u.jd.com` 短链（实测落地为纯数字 SKU 的活跃短链如 `oO99YvK` 命中率 ~85% [6/7]）、`union-click.jd.com`、`jCommand`、`jShortCommand`、加密 `itemId` 均可查询；纯数字 SKU 或其 `item.jd.com` 链接报 `301: 不支持数字id转链`。
  2. **折淘客 `open_gaoyongzhuanlian_tkl_piliang.ashx`（批量解析转链）**：
     - ✅ 支持链接格式：`jingfen.jd.com/detail/{id}.html`、`u.jd.com`、`union-click.jd.com`（同时返回短链、加密 `tao_id` 与价格佣金卡）。
     - ❌ 不支持格式：裸加密 `itemId`、`jCommand`、`jShortCommand`（直接报 `301: 很抱歉！转链失败！！！`）。
     - ⚠️ **空 `tao_id` 二义性陷阱**：会场/优惠券页、已下架/无推广短链（如 `u.jd.com/o19hsre`）、以及折淘客后端公共池拥堵期，均会返回 `status=200, tao_id="", quanhou_jiage="0"`，**严禁看到空 `tao_id` 就盲目触发全局限流冷却锁**！
  3. **多 `ZTK_APPKEY` 独立与共享池真实边界（2026-11-23 实测）**：
     - 京东 `:20000` 全部 6 个接口均**不需要 `sid`**，配置的所有 `ZTK_APPKEY` 全部独立可用；单 Key 正常时段实测 `goods_query` 265 次（~11–22 QPS）、`tkl_piliang` 45 次（17 QPS）、`api_detail` 80 次（50.9 QPS）均零限流。
     - 同一商品用 3 把 Key 查到的 `callerItemId` 前缀一致，表明 3 把 Key 在折淘客侧共用底层京东联盟应用池：单 Key 累计限流可切 Key 救活，但遇折淘客公共池拥堵时会**全 Key 同时报 `1000`**（且此时 `api_quanwang` 假空、`tkl_piliang` 丢商品卡），而 **`api_detail`、`byunionid_get`、`rank_query` 全程 100% 稳定存活**，因此严禁共享冷却锁互相连坐！
  4. **好单库京东可用性跨天核验（2026-11-23 13:05 重要纠偏：搜索接口过零点满血复活）**：
     - ❌ 永久不存在接口：`v2/v3/jd_item_detail`、`v2/v3/jd_goods_detail` 在好单库健康时段仍 100% 返回 404 (`not found uri`)。
     - ⚠️ `listId=533` 真正根因与纠偏：**2026-11-23 13:05 复测 `GET v3/jd_goods_search` 与 `v2/jd_goods_search` 双 Key 100% 恢复 `code=200`！**对照京东官方直连 `code=2000` 原文，昨晚 `open.jd.com listId=533` 实为**好单库后端共享京东池耗尽日配额（`pin for api Limited`）**，当时曾跨天重置恢复，并非永久封杀。`hdk_client.py` 的 300s `HDK_BLOCKED_533` 冷却与跨 Key 早停策略有效且必要。🚨 **【2026-11-25 02:01 跨零点推翻纠偏】**：本轮好单库 `v3/v2 jd_goods_search` 从 `11-24 14:44` 持续至 `11-25 01:32`（调度器 `0/75`）及 `02:01:53`（过零点 >2h 双 Key 实时探测）均**未在 `00:00` 重置恢复**，仍全报 `code=0: 数据异常 (listId=533)`（同期好单库 `jd_hot_rank` 与淘宝 `sales_list` 均正常），证实好单库京东搜索**不保证过零点必复活**，可能出现跨天长周期不可用。
     - ✅ `GET v3/jd_goods_search` 复活后全能力实测（2026-11-23 13:10–13:12）：
       1. 单品 (`keyword=`)：支持 `u.jd.com`、含 `u.jd.com` 长文案、`union-click.jd.com`、`jingfen.jd.com/detail/{enc_id}.html`、`jCommand`、裸加密 `itemId`（含传入折淘客加密 `itemId` 亦可命中 `n=1` 且原样保留该 `skuid`）；下架短链 `o19hsre` 与 `3.cn` 干净返回 `code=200, n=0`；纯数字 SKU / `item.jd.com` 返回 `code=0: 暂不支持该类型`。
       2. 批量 (`itemIds=`)：支持最多 **20 个**加密 ID（5/5、10/10、20/20；传 30 报 `code=200, n=0: 入参itemIds集合一次最多支持查询20个`），混入伪造假 ID **不连坐**（3 有效 + 1 假 ID 返回 3/3）。
       3. 🚨 **两大必避暗坑**：
          * **无 `oriItemId` 且跨源 ID 密钥池不同**：批量返回不保序且 `skuid` 重新加盐（`exact_match=0/20`）；同源好单库 ID 可用 `_后缀` 实现 `20/20` 对齐，但把折淘客加密 ID 传入好单库 `itemIds=` 时好单库会重写前缀与后缀，无法靠 ID 字符对齐（跨源请改用单品 `keyword=` 或主图 CDN 哈希对齐）。
          * **错参静默退化（极易指鹿为马）**：往 `keyword=` 传逗号拼接多 ID、未命中的加盐加密串，或误传参数名 `skuIds=` 时，好单库**不报错**而直接返回 `code=200` + 多条热销无关商品（如 Apple Mac / 美的空调 / 京鲜生鸡蛋）！调用方必须校验返回唯一性或主图指纹，严禁盲取 `data[0]`。
     - ✅ 稳定可用：`POST v3/get_jditems_link`（支持加密 ID / `jingfen` / `u.jd.com` / `union-click` / `jCommand` / 会场 URL，但不支持个人 `positionId` 与纯数字 SKU）、`GET v2/jd_hot_rank`（热销榜）、`v2/wire_report_new`（线报源）全程 100% 稳定。
  5. **非联盟官方领券短链 (`3.cn` / `coupon.m.jd.com`)**：
     - `byunionid_get` 与好单库 `get_jditems_link` 均报错 `2001927: 优惠券非联盟渠道券`，必须通过零配额 HTTP 重定向解包直接识别官方领券页。
  6. **【2026-11-23 下午全架构重构实证定版落地】**：
     - ✅ **官方会场 Host 优先级**：`u.jd.com/o19hsre` 等短链落地至 `pro.m.jd.com` / `prodev.m.jd.com` / `shop.m.jd.com` / `mall.jd.com` 时，即使 URL 携带纯数字 `?sku=100115132399`，`resolve_jd_short_url` 与 `resolve_product_from_link` 仍判为官方会场 (`is_venue=True`)；直连会场链无需 HTTP 解包，可直接通过 `byunionid_get` / HDK `get_jditems_link` 转出推广链。
     - ✅ **各接口最小搜索字符与离散分页硬约束**：
       * JD `goods_query` 与 HDK `v3/jd_goods_search` 均支持 1 字符（如 `"水"`）；
       * ZTK `api_quanwang.ashx` 至少需 **2 个字**（`"水"` 报 `301: 搜索词不能少于2个字`，`"可乐"` 返回 200）；因此 1 字词路由 `HDK` 优先、`>=2` 字保持 `ZTK` 优先；
       * HDK `v3/jd_goods_search` 的 `back` 参数仅接受离散枚举 **`(1, 2, 5, 10, 20, 30, 50)`**（已统一向上对齐后截断，禁用随意 `back=7`/`back=15`）。
     - ✅ **榜单与搜索配额清理**：解锁个人 `jd_official_rank`（`goods.rank.query`）作为榜单第 3 灾备源；永久移除日配额为 0 的个人 `jd.union.open.goods.query` (`listId=533`) 搜索/详情分支。
     - ✅ **故障域隔离与 20 批量标准化**：`api_detail.ashx` 启用独立冷却锁 `("jd", "ztk", "api_detail")`，彻底脱离 `goods_query` 选品库 1000 限流连坐，并在 `get_goods_detail` 中晋升为第 1 主力（50.9 QPS）；`JdAdapter.batch_get_goods_details` 固定以 `<=20` 批量调用 `goods_query(itemIds=...)`，靠 **`oriItemId`** 对齐并仅对缺席/坏项做独立单卡兜底确权。
     - 🚨 **2026-11-23 17:21 实测新坑（假/损坏 50 位加密 ID 防“指鹿为马”）**：
       * 对无法解密或伪造的 50 位加密串，`ZTK api_detail.ashx?tao_id=` 与 `HDK v3/jd_goods_search?keyword=` 均会退化为子串关键词匹配返回完全无关商品（且 HDK `?keyword=` 会把入参假 ID 原样回写进 `itemid`/`skuid`）；
       * 反之，`ZTK goods_query?itemIds=`（返回 `[]`）与 `HDK v3/jd_goods_search?itemIds=`（返回 `[]`）100% 诚实不造假；
       * 故已将 `HdkClient.get_goods_detail(50位加密ID)` 切换为 `itemIds=` 单项调用，并将 `JdAdapter._verified_jd_cipher_pair` 收紧为加密后缀 (`rsplit("_", 1)[1]`) 一致性校验，跨密钥池且主图变更须由 `goods_query(oriItemId)` 权威确证。
  7. **【2026-11-24 2小时线上实跑压测与终态补充】**：
     - ✅ **核心链路生产实证基线**：连续 2 小时真实业务运行，`api_detail` 3,349 次（0 限流、均耗 183ms），`goods_query` 766/766（100%、0 限流），`byunionid_get` 3,235 次（0 限流、均耗 154ms）；1,336 款 JD 商品（含 637 款有券商品）100% 带完整 `coupon_url`、0 缺失、0 坏图/零价。好单库 `v3/jd_goods_search` 偶有全时段 `listId=533` 限流（2 小时 17/17），因一二梯队高命中率被自动隔离消化。
     - ✅ **旧券短链 `2001917` 回退纯净 `jingfen` 重转**：部分旧 `u.jd.com` 短链（如 `o61KxfW`）内嵌已失效优惠券，`api_detail` 可正常查出完整商品卡与 `https://jingfen.jd.com/detail/{enc_id}.html`，但拿原短链调 `byunionid_get` 会报内层 `code=2001917（优惠券不可购买该商品）`；实测改用已查得的纯净 `jingfen.jd.com/detail/...html` 重转一次 `byunionid_get` 可 100% 成功出新短链。同时 `JdClient._get` 对 `PROMOTION_ROOT` 内层 JSON `code != 200` 严格如实记录监控状态，不再虚记 `success`。
     - ✅ **新增官方非单品活动域名 & PC 领券重组边界**：
       * 确认京东外卖 `hour.jd.com`、省钱卡 `mcard.jd.com`、PLUS `plus.m.jd.com`（外层常套 `plogin.m.jd.com`）、直播间 `lives.jd.com` 均属官方非单品活动域，`resolve_jd_short_url` 正向判为 `is_venue=True`；
       * 京东 PC 领券短链（如 `3.cn/3cuM-vUn` -> `coupon.jd.com/ilink/couponActiveFront/...` / `passport.jd.com?ReturnUrl=...`）可通过白名单 `key`+`roleId` 无损重组为移动端 `https://coupon.m.jd.com/coupons/show.action`；
       * 对落地为 `pro.m.jd.com/mall/active/...?sku=<非纯数字加密ID>` 的通天塔单品模板，**严禁**在白名单重组时剥离加密 `sku` 冒充无佣金纯会场（仅无 `sku` 或纯数字 `sku` 如 `o19hsre` 才属纯会场）。
  8. **【2026-11-24 14h 白天高峰全量运行实证与上层流控优化】**：
     - ✅ **全量数据零错零丢验证**：`08:00–14:02` 流入 1,403 条京东线报，1,257 条已在波谷窗口自动复活入库，仅 1 条因重试耗尽丢失（丢失率 `0.07%`），0 假卡/0 串货/0 误判纯券。
     - ⚠️ **上层阻塞实证**：白天 `1001` 拥堵期（如 `09:30–12:06`）若不加熔断，后台仍会持续打空转重试（2.5 小时共打出 20,059 次 JD 目标），将同一批待转链中的**淘宝/拼多多新线报等待延迟从正常的 `9.3s` 中位数拖慢至 `132.3s`（P95 达 `262.4s`，慢 ~14 倍）**；上层 `services/deal_cleaning/stages.py` 已接入“连续 3 条 JD 处于 `catalog_cooling` 降级态时快速熔断本批剩余京东目标（仍放行免费本地白名单与淘/拼并发）”保护。
     - ✅ **未编码 `plogin returnurl` 截断修复**：部分线报中的 `plogin.m.jd.com?...&returnurl=https://coupon.m.jd.com/coupons/show.action?key=...&roleId=...` 未对 `&roleId` 做百分号转义，`services/deal_cleaning/url_venue.py` 已兜底完整保留后缀并经白名单重建还原纯净领券链接。
  9. **【2026-11-24 15:00 实时 `1001` 宕机期全候选京东详情通道摸排与证伪清单（防后续重复踩坑）】**：
     - ❌ **已剔除旧通道与主力 `1001` 100% 同生共死（15:00:43–15:05:34 同秒实测，严禁加回）**：
       * `goods_query`（3 Key 全 `0/3`、`0/8`，报 `301: ...1001`）；
       * `api_quanwang`（`u.jd` `0/3`、`enc_id` `0/8`，伪装 `301: 无符合条件的数据`；且传未授权假 `unionId` 时与 `api_detail` 吐出一字不差的同一句拒绝提示，证实共池）；
       * `tkl_piliang`（`u.jd` `0/3`、`jingfen` `0/3`、库内真品 `0/8`，虽因 `byunionid_get` 存活而返回 `status=200` 与短链，但商品卡字段全空：`tao_id=""`、`quanhou_jiage=0`、`title=""`；且平时亦永久缺多图 `small_images` 与 `coupon_url`）。
     - ⚠️ **`api_detail.ashx` 在 `1001` 期间的“短时缓存假象”陷阱**：对几分钟内刚热过的少数加密 `itemId`，`api_detail` 偶发命中折淘客本地短缓存返回 `200`（且 `coupon_url` 缺失，如 `15:03->15:05` 刚查过的 2/10 命中），但所有未缓存加密 `itemId`（`0/8` 库内新商品 + `0/5` 未见 `jingfen` 商品 = `0/13`）及 `u.jd.com`（`0/3`）均回源撞 `1001` 伪装为 `301: 对应宝贝已下架`；排查 `1001` 时严禁拿刚热过的旧加密 ID 误判 `api_detail` 正常。
     - ❌ **折淘客其余文档/隐藏接口与备用域名证伪**：
       * `open_jing_goods_detail_get.ashx`（折京客文档“京东商品详情[简版]”）：官方已永久下架（全入参返回 `301: 很抱歉！该接口已经下架，暂时无法使用！`）；
       * `open_jd_union_open_goods_bigfield_query.ashx`（文档“京东商品详情[详情图版]”，`content=<加密ID或jingfen URL>&sceneId=1`）：**唯一在 `1001` 期保持 `200 OK`（`8/8`）的单品接口**，但仅返回图文详情 `baseBigFieldInfo.wdis`、轮播图、类目与 `skuName`，**无价格、无优惠券、无佣金**，且不认 `u.jd.com`/`union-click`（报 `code=441`），不可用于商品查卡；
       * `api_all.ashx` / `api_videos.ashx` / `open_jing_goods_list.ashx`：实测忽略 `tao_id`/`q` 入参，只返回固定精选列表（`0/3` 匹配），无法按任意商品反查；
       * 备用域名 `api.zhetaoke.cn:20000`：DNS 实测与 `api.zhetaoke.com` 解析到**完全相同的单个 IP (`111.198.53.170`)**，`15:00:43` 同步报 `1001`/假空/丢卡，无独立配额池。
     - ❌ **好单库其余京东接口与网页直抓证伪**：
       * 好单库 `v3/jd_ratesurl` 与 `v2/v3/jd_item_detail` 均 404 (`not found uri`)；`v2/v3/get_jditems_link` 仅返 `short_url`/`click_url` 无商品卡；`v3/jd_goods_search` 高峰期除 `listId=533` 外亦会出现 `code=0: 网络超时`（已在第 3 梯队带 300s 冷却自动候命）；
       * 网页直抓 `jingfen.jd.com/detail/{id}.html` 与 `item.m.jd.com/product/{sku}.html` 均直接 302 跳转至京东反爬风控页 `cfe.m.jd.com/privatedomain/risk_handler/`（`京东验证 / JDR_shields`），且无联盟佣金与券链，彻底不可行。
  10. **【2026-11-25 02:05 连续 26h 全周期与 `Stage 3` 熔断线上实证定论】**：
      - ✅ **Stage 3 JD 拥堵快速熔断线上成效（`15:45:31` 上线至 `23:59` 连续 8h）**：
        * `16:00–23:59` 晚高峰连续爆发 `1001` 期间累计触发 `107` 次快速熔断，精准延后 `2,639` 个 JD 目标，将 Stage 3 平均耗时从上线前的 **`58.3–114.0s`（峰值 `266.8s`）压降至 `7.0–12.0s`（峰值 `44.7s`，提速 6–10×）**，彻底消除对淘宝/拼多多的阻塞；
        * 截至 `02:04` 统计：`15:45` 后新入 `1,975` 条 JD 线报中 `1,753` 条成功入库（含 **`121` 条通过延后轮次自动复活**），`ERR_ADAPTER_CONVERT_FAILED` 仅 `11` 条——逐条深夜复测仅 **`1` 条（`oa5A0d5`，真实丢失率 `0.05%`）** 为可用商品超时丢单，其余 `10` 条均为失效/无卡/非推广链；
        * `products` 库内 `5,118` 款 JD 商品做到 **`0` 零价、`0` 缺图、`0` `plogin` 残留**，`2,584` 款有券商品 **100% 携带顶层 `coupon_url`（0 缺失）**（注意：`ZTK api_detail` 查出的单品其 `coupon_url` 统一存入文档顶层 `product_doc["coupon_url"]`，仅 `goods_query` 路径会同时写入嵌套 `coupon_info.coupon_url`，统计与消费时切勿只看嵌套 `coupon_info` 误判漏券）。
      - ⚠️ **好单库持续 `533` 期间的轻量副作用**：当好单库 `v3/jd_goods_search` 整天及过零点仍处 `listId=533`（`RATE_LIMIT`）冷却时，极少数本就停推的 `u.jd.com`（如 `oDeDNl5` -> 停推 SKU）或跳转搜索页的短链（如 `og554rO` -> `so.m.jd.com/ware/search.action`）因缺乏第三梯队交叉否定，会按 `degraded_product` 重试 3 轮后才以 `ERR_ADAPTER_CONVERT_FAILED` 退出（10h 仅 4 条，零误入库）。
  11. **【2026-11-25 `union-click` 喂好单库切片假 ID 引发“牛奶变 iPhone 17”串货根因实证与架构修复】**：
      - 🚨 **生产实证暗坑（双环连爆）**：
        1. 将 `union-click.jd.com/jdc?e=&p=...` 超长推广链直接传给好单库 `v3/jd_goods_search?keyword=` 时，好单库返回正确的商品图文价格，**但会在 `itemid`/`skuid` 字段从入参 `p=` 密文中截取一段含 `_` 的子串**（如 65 位 `FksWAG0K..._V1FCZ...`，生产库实查 74 条非标准 `goods_sign` 中 69 条为原文硬截子串）；而先经 `byunionid_get` 转成干净 `u.jd.com` 短链后再传好单库，实测 `6/6`（含牛奶/猫粮/生姜/鼠标/沐浴露/羊毛被）100% 返回标准官方加密 `itemid`；
        2. 后续详情刷新若将该 65 位截取串再传入 `HdkClient.get_goods_detail()`，旧逻辑因仅拦截 50 位标准密文而放行 65 位串落入 `keyword=` 搜索；好单库 `keyword=` 未命中时不仅吐出 Apple iPhone 17 / vivo / 红米等无关热销数码，还将入参的 65 位垃圾串原样回填进返回行的 `itemid`/`skuid`，骗过等值校验后进一步误触发 `mark_product_superseded()` 将牛奶软下架迁移到 iPhone 17。
      - ✅ **定型修复契约（零长度硬编码假设）**：
        1. `HdkClient.get_goods_detail()` 新增显式 `allow_keyword_search: bool = False`（Fail-Closed 默认）：所有非 URL 标识（不论长度）默认一律只走 `itemIds=`（实测传 65 位垃圾串干净返回 `0` 条 -> `NOT_FOUND`）；仅当调用方显式传 `allow_keyword_search=True`（或对 `http(s)://` URL 启用 `allow_single_url_match=True`）时才走 `keyword=`；
        2. `JdAdapter.resolve_product_from_link` 第 2c 步绝不把 `union-click.jd.com` 直接喂给好单库，改为仅吃干净 `u.jd.com` 短链；`resolve_and_convert_universal` 对非 `u.jd.com` 入口（如 `union-click`）在 `byunionid_get` 洗出干净 `u.jd.com` 短链后若仍缺卡，再调用好单库拿官方正卡及 `goods_sign`，若发现新官方 `coupon_url` 自动再补绑一次二合一券转链（实测牛奶 `union-click` 一步救回官方 `goods_sign`、`u.jd.com` 推广链及二合一 `coupon_url`）；
        3. `JdAdapter._normalize_verified_hdk_detail` 对 `get_goods_detail` / `batch_get_goods_details` 的好单库单品返回强制校验主图指纹一致性（对不上报 `PRODUCT_IDENTITY_MISMATCH`），且 `PRODUCT_IDENTITY_MISMATCH` 严禁在 `get_goods_detail` / `batch_get_goods_details` 中被转判为 `PRODUCT_OFF_PROMOTION` 误删商品。
================================================================================
"""

import os
import re
import sys
import json
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable, Dict, Any, List, Optional, Sequence, Union
from urllib.parse import urlsplit
import requests

_MOBILE_WEB_DIR = Path(__file__).resolve().parents[1]
if str(_MOBILE_WEB_DIR) not in sys.path:
    sys.path.insert(0, str(_MOBILE_WEB_DIR))

from infrastructure.http_utils import parse_appkey_list
from infrastructure.settings import load_settings

if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass

# ==================== 1. 核心有效配置（统一从 config.local.json / 环境变量读取，绝不硬编码私钥） ====================
try:
    _SETTINGS = load_settings(require_credentials=False)
except Exception:
    _SETTINGS = None

_env_keys = os.environ.get("ZTK_APPKEY_LIST") or os.environ.get("ZTK_APPKEY")
if _env_keys:
    ZTK_APPKEY_LIST: List[str] = list(parse_appkey_list(_env_keys))
elif _SETTINGS is not None:
    ZTK_APPKEY_LIST = list(_SETTINGS.ztk_appkey_list or ([] if not _SETTINGS.ztk_appkey else [_SETTINGS.ztk_appkey]))
else:
    ZTK_APPKEY_LIST = []

ZTK_APPKEY: str = ZTK_APPKEY_LIST[0] if ZTK_APPKEY_LIST else ""

JD_UNION_ID = os.environ.get("JD_UNION_ID") or (getattr(_SETTINGS, "jd_union_id", "") if _SETTINGS else "")
DEFAULT_POSITION_ID = os.environ.get("JD_POSITION_ID") or (getattr(_SETTINGS, "jd_position_id", "") if _SETTINGS else "")

JD_APP_KEY = os.environ.get("JD_APP_KEY") or (getattr(_SETTINGS, "jd_app_key", "") if _SETTINGS else "")
JD_APP_SECRET = os.environ.get("JD_APP_SECRET") or (getattr(_SETTINGS, "jd_app_secret", "") if _SETTINGS else "")

# 折淘客 API 网关
ZTK_API_BASE = "http://api.zhetaoke.com:20000/api"

# 当前健康可用的 appkey 游标索引（当某个 Key 触发限流切换到下一个 Key 成功后，自动更新游标避免重复命中限流 Key）
_CURRENT_KEY_INDEX: int = 0

# 京东订单状态映射
JD_ORDER_STATUS_MAP = {
    -1: "未知",
    2: "无效-拆单",
    3: "成交未结算",
    15: "待付款",
    16: "已付款",
    17: "已完成",
    18: "已结算",
    19: "已失效/锁定",
    20: "平台拦截",
    21: "数据异常",
    22: "白条拒绝",
    23: "拒收",
    24: "支付后取消",
    25: "未支付取消",
    27: "售后中",
    28: "售后退款"
}


def request_ztk_with_failover(
    endpoint: str,
    params: Dict[str, Any],
    is_success_fn: Callable[[Dict[str, Any]], bool],
    appkey_list: Optional[Sequence[str]] = None,
    timeout: int = 10,
) -> Dict[str, Any]:
    """
    基于 ZTK_APPKEY_LIST 的折淘客通用请求与自动故障转移（Failover）器：
    1. 默认从当前健康游标 `_CURRENT_KEY_INDEX` 对应的 appkey 开始请求；
    2. 若当前 appkey 触发折淘客频控限制（如返回 status=301）或网络异常，立即顺延尝试列表中的下一个 appkey；
    3. 一旦某个 appkey 成功通过 `is_success_fn` 校验，立即将 `_CURRENT_KEY_INDEX` 更新为该健康 key 并返回响应。
    """
    global _CURRENT_KEY_INDEX
    keys = parse_appkey_list(appkey_list) if appkey_list is not None else list(ZTK_APPKEY_LIST)
    if not keys:
        raise ValueError("ZTK_APPKEY_LIST 不能为空")

    url = f"{ZTK_API_BASE}/{endpoint.lstrip('/')}"
    total = len(keys)
    start_idx = _CURRENT_KEY_INDEX % total
    last_resp: Dict[str, Any] = {}
    last_exc: Optional[Exception] = None

    for offset in range(total):
        idx = (start_idx + offset) % total
        current_key = keys[idx]
        req_params = {"appkey": current_key, **params}
        try:
            resp = requests.get(url, params=req_params, timeout=timeout).json()
            if isinstance(resp, dict):
                last_resp = resp
                if is_success_fn(resp):
                    _CURRENT_KEY_INDEX = idx
                    return resp
        except Exception as exc:
            last_exc = exc

    if last_resp:
        return last_resp
    if last_exc is not None:
        raise last_exc
    return {}


def extract_jd_canonical_goods_id(raw_id_or_sign: str, image_url: str = "") -> str:
    """
    提取京东商品全链路恒定唯一标识 (goods_id / product_id)：
    1. 优先从京东官方 CDN 主图 URL (360buyimg.com / /jfs/) 提取 `<parent_hash>_<file_stem>`
       (如 https://img14.360buyimg.com/pop/jfs/t1/550472/38/9362/180494/6ae3f40fF84b3cfef/0083320320005d73.jpg
        -> "6ae3f40fF84b3cfef_0083320320005d73")，跨榜单/搜索/详情/转链 100% 恒定唯一；
    2. 若未提供主图 URL，则剥离 50 位加密 itemId 前缀 [14:] 的动态盐值，取 `f"{prefix[:14]}_{suffix}"` 兜底。
    """
    img = str(image_url or "").strip()
    if img:
        try:
            parsed = urlsplit("https:" + img if img.startswith("//") else img)
            host = (parsed.hostname or "").lower()
            parts = [p for p in (parsed.path or "").split("/") if p]
            if len(parts) >= 2 and ("360buyimg.com" in host or "jfs" in parts):
                parent = parts[-2].strip()
                stem = parts[-1].rsplit(".", 1)[0].strip()
                if (
                    len(parent) >= 8
                    and len(stem) >= 8
                    and re.match(r"^[A-Za-z0-9_-]+$", parent)
                    and re.match(r"^[A-Za-z0-9_-]+$", stem)
                ):
                    return f"{parent}_{stem}"
        except Exception:
            pass
    text = str(raw_id_or_sign or "").strip()
    if len(text) >= 35 and "_" in text:
        prefix, suffix = text.split("_", 1)
        if len(prefix) >= 24 and len(suffix) >= 12 and prefix.isalnum() and suffix.isalnum():
            return f"{prefix[:14]}_{suffix}"
    return text


def normalize_jd_material_url(raw_url: str, item_id: str = "") -> str:
    """
    规范化京东联盟物料链接（基线规则）：
    - 加密 itemId 严禁拼接为 https://item.jd.com/{encrypted_id}.html（转链必报 2001104）；
    - 若输入或已有 URL 为加密 itemId 构造的 item.jd.com 链接，统一规范化为 https://jingfen.jd.com/detail/{encrypted_id}.html；
    - 纯数字 SKU 则保留 https://item.jd.com/{sku}.html。
    """
    url = str(raw_url or "").strip()
    if url.startswith("//"):
        url = "https:" + url
    m_item = re.search(r"https?://item\.jd\.com/([^/?#.]+)\.html", url, re.IGNORECASE)
    if m_item:
        token = m_item.group(1).strip()
        if token and not token.isdigit():
            return f"https://jingfen.jd.com/detail/{token}.html"
    if url:
        return url
    clean_id = str(item_id or "").strip()
    if not clean_id:
        return ""
    if clean_id.isdigit():
        return f"https://item.jd.com/{clean_id}.html"
    return f"https://jingfen.jd.com/detail/{clean_id}.html"



# ==================== 2. 功能 1: 实时榜单选品 ====================
def get_rank_goods(
    sort_type: int = 1,
    page_size: int = 3,
    appkey_list: Optional[Sequence[str]] = None,
) -> List[Dict[str, Any]]:
    """
    拉取京东实时榜单
    :param sort_type: 1=2小时实时热推榜, 3=24小时今日热销榜
    :param page_size: 拉取条数
    :param appkey_list: 可选折淘客 appkey 列表，默认使用全局 ZTK_APPKEY_LIST
    """
    params = {
        "unionId": str(JD_UNION_ID),
        "sortType": sort_type,
        "rankId": 200000,
        "pageIndex": 1,
        "pageSize": page_size
    }

    def _check_rank(resp: Dict[str, Any]) -> bool:
        raw_res = resp.get("jd_union_open_goods_rank_query_responce", {}).get("queryResult")
        if not raw_res:
            return False
        parsed = json.loads(raw_res) if isinstance(raw_res, str) else raw_res
        return isinstance(parsed, dict) and parsed.get("code") == 200 and isinstance(parsed.get("data"), list)

    try:
        resp = request_ztk_with_failover(
            "open_jd_union_open_goods_rank_query.ashx", params, _check_rank, appkey_list=appkey_list
        )
        raw_res = resp.get("jd_union_open_goods_rank_query_responce", {}).get("queryResult", {})
        query_result = json.loads(raw_res) if isinstance(raw_res, str) else raw_res
        items = query_result.get("data", []) or []

        result = []
        for idx, it in enumerate(items[:page_size], 1):
            price = str(it.get("wlprice") or it.get("purchasePriceInfo", {}).get("price") or "0.00")
            item_id = str(it.get("itemId") or it.get("skuId") or "")
            img_url = str(it.get("imageUrl") or "")
            canonical_id = extract_jd_canonical_goods_id(item_id, img_url)
            result.append({
                "rank": idx,
                "item_id": item_id,
                "goods_id": canonical_id,
                "goods_sign": item_id,
                "title": it.get("skuName", ""),
                "price": price,
                "commission_rate": str(it.get("commissionShare") or "0"),
                "commission_amount": str(it.get("commission") or "0.00"),
                "image_url": img_url,
                # 【实证规范】加密 itemId 严禁拼接为 https://item.jd.com/{item_id}.html (无法访问且转链必报 2001104)；
                # 必须使用 https://jingfen.jd.com/detail/{item_id}.html 格式（可正常访问且支持直接转链）。
                "item_url": f"https://jingfen.jd.com/detail/{item_id}.html" if item_id else ""
            })
        return result
    except Exception as e:
        return [{"error": f"拉取榜单异常: {e}"}]


# ==================== 3. 功能 2: 全网关键词搜索 ====================
def search_goods(
    keyword: str,
    page: int = 1,
    page_size: int = 3,
    appkey_list: Optional[Sequence[str]] = None,
) -> List[Dict[str, Any]]:
    """
    全网搜索京东推广商品（当主 appkey 触发折淘客频控返回 status=301 时，自动切换备用 appkey 重试）
    """
    query = keyword.strip()
    # 【重要协议约束】折淘客全网搜索接口 (api_quanwang.ashx) 强制要求搜索词 q 的长度至少为 4 个字符；
    # 若少于 4 个字符（例如“纸巾”、“可乐”），折淘客上游会直接报错拒绝响应。
    # 因此此处必须对不足 4 个字符的关键词进行倍增补齐（如“纸巾” -> “纸巾纸巾”），切勿删除！
    while len(query) < 4:
        query += query

    params = {
        "unionId": str(JD_UNION_ID),
        "q": query,
        "page": page,
        "page_size": page_size,
        "sort": "new",
        "youquan": 1,
        "type": 2
    }

    def _check_search(resp: Dict[str, Any]) -> bool:
        return str(resp.get("status")) == "200" and isinstance(resp.get("content"), list)

    try:
        resp = request_ztk_with_failover(
            "api_quanwang.ashx", params, _check_search, appkey_list=appkey_list
        )
        if str(resp.get("status")) != "200" or not isinstance(resp.get("content"), list):
            return []

        result = []
        for raw in resp.get("content", []):
            raw_sign = str(raw.get("tao_id", ""))
            pict_url = str(raw.get("pict_url", ""))
            result.append({
                "item_id": raw_sign,
                "goods_id": extract_jd_canonical_goods_id(raw_sign, pict_url),
                "goods_sign": raw_sign,
                "title": raw.get("title") or raw.get("tao_title") or "",
                "final_price": str(raw.get("quanhou_jiage") or raw.get("size") or "0.00"),
                "origin_price": str(raw.get("size") or "0.00"),
                "commission_rate": str(raw.get("tkrate3") or "0"),
                "commission_amount": str(raw.get("tkfee3") or "0.00"),
                "is_self_operated": raw.get("user_type") == "1",
                "shop_title": raw.get("shop_title", ""),
                "item_url": raw.get("item_url", ""),
                "pict_url": pict_url
            })
        return result
    except Exception:
        return []


# ==================== 4. 功能 3: 官方商品详情展示 ====================
def get_goods_detail(
    item_id: str,
    appkey_list: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    """
    根据商品 ID / 物料 ID 查询完整商品详情（当主 appkey 触发折淘客频控返回 status=301 时，自动切换备用 appkey 重试）
    """
    params = {
        "unionId": str(JD_UNION_ID),
        "tao_id": item_id,
        "type": 1
    }

    def _check_detail(resp: Dict[str, Any]) -> bool:
        return str(resp.get("status")) == "200" and isinstance(resp.get("content"), list) and bool(resp.get("content"))

    try:
        resp = request_ztk_with_failover(
            "api_detail.ashx", params, _check_detail, appkey_list=appkey_list
        )
        if str(resp.get("status")) != "200" or not resp.get("content"):
            return {"error": f"未查询到详情: {resp}"}

        c = resp["content"][0]
        small_imgs = [img for img in (c.get("small_images") or "").split("|") if img]
        raw_sign = str(c.get("tao_id", ""))
        pict_url = str(c.get("pict_url", ""))
        return {
            "item_id": raw_sign,
            "goods_id": extract_jd_canonical_goods_id(raw_sign, pict_url),
            "goods_sign": raw_sign,
            "item_url": c.get("item_url", ""),
            "title": c.get("title") or c.get("tao_title") or "",
            "shop_title": c.get("shop_title", ""),
            "is_self_operated": c.get("user_type") == "1",
            "final_price": str(c.get("quanhou_jiage") or c.get("size") or "0.00"),
            "origin_price": str(c.get("size") or "0.00"),
            "commission_rate": str(c.get("tkrate3") or "0"),
            "commission_amount": str(c.get("tkfee3") or "0.00"),
            "coupon_amount": str(c.get("coupon_info_money") or "0"),
            "pict_url": c.get("pict_url", ""),
            "small_images": small_imgs
        }
    except Exception as e:
        return {"error": f"详情查询异常: {e}"}


# ==================== 5. 功能 4: 统一推广转链 (归因直通) ====================
def convert_promotion_link(
    material_url: str,
    promoter_id: Union[int, str] = DEFAULT_POSITION_ID,
    appkey_list: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    """
    统一推广转链函数 (open_jing_union_open_promotion_byunionid_get.ashx)

    【实证 materialId 入参规范（请严格遵守）】：
    - ✅ 可用格式 1 (裸加密 ID)：直接传入榜单 itemId 或搜索 tao_id，如 "2JQgZkZ2nGOIkKfYjWWTIkKfYjWWTQ_3SD7M7MGcugkXyuI4w"
    - ✅ 可用格式 2 (京粉详情页)："https://jingfen.jd.com/detail/2JQgZkZ2nGOIkKfYjWWTIkKfYjWWTQ_3SD7M7MGcugkXyuI4w.html"
    - ✅ 可用格式 3 (联盟短链接)："https://u.jd.com/xxx"
    - ❌ 严禁格式 A："https://item.jd.com/{encrypted_id}.html" -> 无法访问且必报 2001104 商品不在推广中
    - ❌ 严禁格式 B：纯数字 SKU ID (如 "100012043978") -> 必报 301 不支持数字id转链

    【核心归因机制与参数说明】：
    1. promoter_id 只要是纯数字即可（例如：推手在业务系统里的用户数字 ID 8899，或默认数字 3110104129）；
    2. 京东联盟完全不需要在后台预先创建推广位，转链传入任意纯数字，订单成交后都会在 positionId 中原封不动透出；
    3. 不再涉及任何 owner 特殊分支逻辑，所有推手与站长统一使用数字 ID 透传与归因。

    :param material_url: 加密商品 ID / 京粉商品链接 (https://jingfen.jd.com/detail/{id}.html) / 联盟短链
    :param promoter_id: 推广标识（必须为纯数字，如 8899 或 "8899"，未传入时默认使用 DEFAULT_POSITION_ID）
    :param appkey_list: 可选折淘客 appkey 列表，默认使用全局 ZTK_APPKEY_LIST
    """
    clean_id = str(promoter_id).strip()
    if not clean_id.isdigit():
        # 若传入非纯数字，回退到默认推广位数字
        clean_id = str(DEFAULT_POSITION_ID)

    params = {
        "unionId": str(JD_UNION_ID),
        "materialId": material_url,
        "chainType": "3",  # 返回长链 + 短链
        "positionId": clean_id
    }

    def _check_promotion(resp: Dict[str, Any]) -> bool:
        resp_obj = resp.get("jd_union_open_promotion_byunionid_get_response")
        if not isinstance(resp_obj, dict):
            return False
        raw_res = resp_obj.get("result", "{}")
        parsed = json.loads(raw_res) if isinstance(raw_res, str) else raw_res
        return isinstance(parsed, dict) and parsed.get("code") == 200

    try:
        resp = request_ztk_with_failover(
            "open_jing_union_open_promotion_byunionid_get.ashx", params, _check_promotion, appkey_list=appkey_list
        )
        resp_obj = resp.get("jd_union_open_promotion_byunionid_get_response", {})
        raw_res = resp_obj.get("result", "{}")
        result_data = json.loads(raw_res) if isinstance(raw_res, str) else raw_res

        if result_data.get("code") != 200:
            return {"error": f"转链未成功: {result_data.get('message') or resp}"}

        pdata = result_data.get("data", {})
        return {
            "success": True,
            "promoter_id": clean_id,
            "short_url": pdata.get("shortURL", ""),
            "click_url": pdata.get("clickURL", ""),
            "j_command": pdata.get("jCommand", ""),
            "j_short_command": pdata.get("jShortCommand", "")
        }
    except Exception as e:
        return {"error": f"转链异常: {e}"}


# ==================== 6. 功能 5: 增量订单拉取与关键信息打印 ====================
def fetch_orders(
    start_time: str,
    end_time: str,
    query_type: int = 1,
    page_index: int = 1,
    page_size: int = 50,
    appkey_list: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    """
    拉取京东真实订单行数据并提取核心业务字段（纯粹拉取，不擅自计算提成）
    :param start_time: 开始时间 yyyy-MM-dd HH:mm:ss (跨度不超过1小时)
    :param end_time: 结束时间 yyyy-MM-dd HH:mm:ss
    :param query_type: 1=按订单下单时间, 3=按订单最后更新时间 (推荐)
    :param appkey_list: 可选折淘客 appkey 列表，默认使用全局 ZTK_APPKEY_LIST
    """
    params = {
        "jd_app_key": JD_APP_KEY,
        "jd_app_secret": JD_APP_SECRET,
        "startTime": start_time,
        "endTime": end_time,
        "type": str(query_type),
        "pageIndex": str(page_index),
        "pageSize": str(page_size),
        "fields": "goodsInfo,categoryInfo"
    }

    def _check_order_relay(resp: Dict[str, Any]) -> bool:
        return str(resp.get("status")) == "200" and isinstance(resp.get("content"), str)

    try:
        # 折淘客中继计算签名并返回官方 URL（支持多 appkey 故障切换）
        resp = request_ztk_with_failover(
            "open_jing_union_openz_order_row_query.ashx", params, _check_order_relay,
            appkey_list=appkey_list, timeout=12
        )
        if str(resp.get("status")) != "200":
            return {"success": False, "orders": [], "error": f"签名中继返回错误: {resp.get('content') or resp}"}

        signed_gateway_url = resp.get("content")
        if not isinstance(signed_gateway_url, str) or not signed_gateway_url.startswith("https://"):
            return {"success": False, "orders": [], "error": f"无效签名URL: {signed_gateway_url}"}

        # 本地直接向京东官方网关发起请求
        jd_resp = requests.get(signed_gateway_url, timeout=10).json()

        # 官方网关错误处理
        if "error_response" in jd_resp:
            err = jd_resp["error_response"]
            return {"success": False, "orders": [], "error": f"京东网关返回错误 [code={err.get('code')}]: {err.get('zh_desc') or err.get('en_desc')}"}

        query_wrapper = jd_resp.get("jd_union_open_order_row_query_responce", {}).get("queryResult", {})
        query_res = json.loads(query_wrapper) if isinstance(query_wrapper, str) else query_wrapper

        if query_res.get("code") != 200:
            return {"success": False, "orders": [], "error": f"京东业务响应: [code={query_res.get('code')}] {query_res.get('message')}"}

        data_block = query_res.get("data")
        raw_rows = []
        if isinstance(data_block, list):
            raw_rows = data_block
        elif isinstance(data_block, dict):
            resp_data = data_block.get("orderRowResp", [])
            raw_rows = resp_data if isinstance(resp_data, list) else [resp_data] if resp_data else []
        elif not data_block:
            raw_rows = []

        parsed_orders = []
        for o in raw_rows:
            v_code = int(o.get("validCode") or 0)
            goods_info = o.get("goodsInfo") if isinstance(o.get("goodsInfo"), dict) else {}
            image_url = str(goods_info.get("imageUrl") or "").strip()
            if image_url.startswith("//"):
                image_url = "https:" + image_url
            canonical_goods_id = extract_jd_canonical_goods_id("", image_url) if image_url else ""
            parsed_orders.append({
                "order_id": str(o.get("orderId", "")),           # 订单号
                "row_id": str(o.get("id", "")),                  # 行单号
                "order_time": o.get("orderTime", ""),            # 下单时间
                "modify_time": o.get("modifyTime", ""),          # 更新时间
                "finish_time": o.get("finishTime", ""),          # 完成时间
                "valid_code": v_code,                            # 订单状态码
                "status_name": JD_ORDER_STATUS_MAP.get(v_code, f"状态{v_code}"),
                "sku_id": str(o.get("skuId", "")),               # 商品SKU
                "sku_name": o.get("skuName", ""),                # 商品名称
                "image_url": image_url,                          # 官方 goodsInfo.imageUrl 主图
                "canonical_goods_id": canonical_goods_id,        # 主图 CDN 指纹（对齐 products.product_id）
                "sku_num": int(o.get("skuNum") or 1),            # 商品数量
                "price": str(o.get("price") or "0.00"),          # 单价
                "estimate_cos_price": str(o.get("estimateCosPrice") or "0.00"), # 计佣/实付金额
                "commission_rate": str(o.get("commissionRate") or "0"),        # 佣金比例
                "estimate_fee": str(o.get("estimateFee") or "0.00"),           # 预估毛佣金金额
                "actual_fee": str(o.get("actualFee") or "0.00"),               # 实际毛佣金金额
                "gift_coupon_key": str(o.get("giftCouponKey") or ""),          # 京东礼金批次 Key（无礼金为空）
                "gift_coupon_ocs_amount": float(o.get("giftCouponOcsAmount") or 0.0),  # 订单实抵礼金金额（元）
                "net_commission_yuan": round(max(0.0, float((o.get("actualFee") if v_code == 18 else o.get("estimateFee")) or 0) - float(o.get("giftCouponOcsAmount") or 0)), 2),
                "sub_union_id": str(o.get("subUnionId", "")),    # 订单归属的推手标识 (如 'owner', 'user_8899')
                "position_id": str(o.get("positionId", ""))      # 订单归属的推广位ID
            })

        return {
            "success": True,
            "orders": parsed_orders,
            "count": len(parsed_orders),
            "has_more": query_res.get("hasMore") in (True, "true"),
            "raw_response": query_res
        }
    except Exception as e:
        return {"success": False, "orders": [], "error": f"订单查询请求异常: {e}"}


# ==================== 7. 功能 6: 万能转链与详情反查 (直接原样透传折淘客，零模糊搜索兜底) ====================
def convert_and_resolve_universal_input(
    raw_text: str,
    promoter_id: Optional[Union[str, int]] = None,
    appkey_list: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    """
    京东万能转链与商品详情解析基准实现（第一性原理：直接原样透传折淘客，严禁使用标题模糊搜索兜底顶替商品）：
    支持用户输入：
    1. 京东联盟加密 `itemId` / `goods_sign`（裸加密 ID）
    2. 京粉详情链接 (`https://jingfen.jd.com/detail/{encrypted_id}.html` 或夹带该链接的文案)
    3. 京东联盟短链 (`https://u.jd.com/xxx` 或包含该短链的推广文案)
    4. 京东联盟长链 (`https://union-click.jd.com/jdc?e=...` 或包含该长链的文案)
    5. 京口令 / 短口令 (`！LAHGh6yaj3H2SI21！ CA3576` 或完整京口令文案)
    6. 社群混排长促销文案（如 `★京东超级补贴★...[下单链接：https://u.jd.com/xxx]返红包...`）
    返回转换后的推广链接/京口令 + 反查出的商品详情字典。
    """
    import re
    text = (raw_text or "").strip()
    if not text:
        return {"success": False, "error": "输入内容不能为空"}

    def _query_quanwang_single(query_str: str) -> Optional[Dict[str, Any]]:
        q = query_str.strip()
        while len(q) < 4:
            q += q
        params = {
            "unionId": JD_UNION_ID,
            "q": q,
            "page": 1,
            "page_size": 5,
            "sort": "new",
            "youquan": 0,
            "type": 2,
        }
        resp = request_ztk_with_failover(
            "api_quanwang.ashx", params,
            lambda r: str(r.get("status")) == "200" and isinstance(r.get("content"), list) and len(r.get("content")) > 0,
            appkey_list=appkey_list,
        )
        items = resp.get("content") if isinstance(resp, dict) else None
        if isinstance(items, list) and items:
            it = items[0]
            tao_id = str(it.get("tao_id") or it.get("skuId") or "")
            return {
                "item_id": tao_id,
                "title": it.get("title") or it.get("tao_title") or "",
                "pict_url": it.get("pict_url") or "",
                "original_price": str(it.get("size") or "0.00"),
                "final_price": str(it.get("quanhou_jiage") or it.get("size") or "0.00"),
                "coupon_amount": str(it.get("coupon_info_money") or "0"),
                "commission_rate": str(it.get("tkrate3") or "0"),
                "commission_amount": str(it.get("tkfee3") or "0.00"),
                "shop_title": it.get("shop_title") or it.get("nick") or "",
                "sales_volume": str(it.get("volume") or "0"),
                "item_url": f"https://jingfen.jd.com/detail/{tao_id}.html" if tao_id else "",
            }
        return None

    # 识别输入类型与可能包含的京粉加密 ID（仅用于后续精准查详情，转链直接原样透传折淘客，不做前置数字ID拦截）
    m_jingfen = re.search(r"https?://jingfen\.jd\.com/detail/([A-Za-z0-9_]{25,})\.html", text)
    encrypted_id = m_jingfen.group(1) if m_jingfen else ""
    if not encrypted_id and len(text) >= 25 and "_" in text and all(c.isalnum() or c == "_" for c in text):
        encrypted_id = text

    if encrypted_id:
        input_type = "encrypted_item"
    elif "u.jd.com" in text:
        input_type = "u_jd_short_url"
    elif "union-click.jd.com" in text:
        input_type = "union_click_url"
    elif re.search(r"[！!][A-Za-z0-9]{6,24}[！!]", text) or re.search(r"\b(?:CA|MF|CZ|ZH)\d{3,5}\b", text):
        input_type = "j_command"
    else:
        input_type = "raw_passthrough"

    # 1. 直接将用户输入原样透传给折淘客 open_jing_union_open_promotion_byunionid_get.ashx
    conv = convert_promotion_link(text, promoter_id=promoter_id, appkey_list=appkey_list)
    piliang_product: Dict[str, Any] = {}
    if not conv.get("success") and "不支持数字id" not in str(conv.get("error") or "").lower():
        # 2. 当混排长促销文案（如 `[下单链接：https://u.jd.com/xxx]返2元`）导致单品接口报 4002512 时，
        #    直接原样透传给折淘客批量文案转链接口 open_gaoyongzhuanlian_tkl_piliang.ashx (signurl=5)
        clean_pos = str(promoter_id).strip() if promoter_id is not None else ""
        if not clean_pos.isdigit():
            clean_pos = str(DEFAULT_POSITION_ID)
        p_resp = request_ztk_with_failover(
            "open_gaoyongzhuanlian_tkl_piliang.ashx",
            {
                "unionId": str(JD_UNION_ID),
                "positionId": clean_pos,
                "tkl": text,
                "signurl": 5,
            },
            lambda r: str(r.get("status")) == "200" and bool(r.get("tao_id") or r.get("result_url")),
            appkey_list=appkey_list,
        )
        p_tao_id = str(p_resp.get("tao_id") or "").strip() if isinstance(p_resp, dict) else ""
        p_res_url = str(p_resp.get("result_url") or "").strip() if isinstance(p_resp, dict) else ""
        if isinstance(p_resp, dict) and str(p_resp.get("status")) == "200" and (p_tao_id or p_res_url):
            if p_tao_id and not encrypted_id:
                encrypted_id = p_tao_id
            piliang_product = {
                "item_id": p_tao_id,
                "title": p_resp.get("title") or p_resp.get("tao_title") or "",
                "pict_url": p_resp.get("pic") or p_resp.get("pict_url") or "",
                "original_price": str(p_resp.get("size") or "0.00"),
                "final_price": str(p_resp.get("quanhou_jiage") or p_resp.get("size") or "0.00"),
                "coupon_amount": str(p_resp.get("coupon_info_money") or "0"),
                "commission_rate": str(p_resp.get("tkrate3") or "0"),
                "commission_amount": str(p_resp.get("tkfee3") or "0.00"),
                "shop_title": p_resp.get("shop_title") or p_resp.get("nick") or "",
                "sales_volume": str(p_resp.get("volume") or "0"),
                "item_url": f"https://jingfen.jd.com/detail/{p_tao_id}.html" if p_tao_id else "",
            }
            target_for_cmd = p_res_url or (f"https://jingfen.jd.com/detail/{p_tao_id}.html" if p_tao_id else "")
            if target_for_cmd:
                conv = convert_promotion_link(target_for_cmd, promoter_id=promoter_id, appkey_list=appkey_list)
            if not conv.get("success") and p_res_url:
                conv = {
                    "success": True,
                    "promoter_id": clean_pos,
                    "short_url": p_res_url,
                    "click_url": p_res_url,
                    "j_command": "",
                    "j_short_command": "",
                }

    if not conv.get("success"):
        err_msg = str(conv.get("error") or "未能识别或转链该京东内容，请提供 u.jd.com 短链、京口令或 jingfen.jd.com 链接")
        err_code = "UNSUPPORTED_JD_NUMERIC_SKU" if "不支持数字id" in err_msg.lower() else "UPSTREAM_ERROR"
        return {
            "success": False,
            "input_type": input_type,
            "error_code": err_code,
            "error": err_msg,
        }

    # 3. 确定性反查商品详情（优先用京粉加密 ID 查 api_detail.ashx，其次使用 piliang.ashx 已返回的详情或专属 u.jd.com 短链反查）
    product: Dict[str, Any] = {}
    if encrypted_id:
        det = get_goods_detail(encrypted_id, appkey_list=appkey_list)
        if "error" not in det:
            product = det
    if not product and piliang_product.get("title"):
        product = piliang_product
    if not product and conv.get("short_url"):
        product = _query_quanwang_single(conv["short_url"]) or {}

    return {"success": True, "input_type": input_type, "promotion": conv, "product": product}


# ==================== 8. 主流程执行 ====================
if __name__ == "__main__":
    print("=" * 85)
    print("🚀 京东联盟 API 基础功能验证程序 (极简精炼版 · 多 ZTK_APPKEY_LIST 自动轮询)")
    print(f"👉 当前联盟ID: {JD_UNION_ID} | 站长默认推广位: {DEFAULT_POSITION_ID} | 可用 Key 数量: {len(ZTK_APPKEY_LIST)}")
    print("=" * 85)

    # 1. 榜单测试 (2小时榜 & 24小时今日热销榜)
    print("\n【1. 实时榜单拉取】")
    b2h = get_rank_goods(sort_type=1, page_size=2)
    print("  * 2小时实时热推榜 TOP 2:")
    for g in b2h:
        print(f"    - [{g.get('rank')}] {g.get('title', '')[:22]}... | 现价: ¥{g.get('price')} | 预估佣金: ¥{g.get('commission_amount')}")

    b24h = get_rank_goods(sort_type=3, page_size=2)
    print("  * 24小时今日热销榜 TOP 2:")
    for g in b24h:
        print(f"    - [{g.get('rank')}] {g.get('title', '')[:22]}... | 现价: ¥{g.get('price')} | 预估佣金: ¥{g.get('commission_amount')}")

    # 2. 关键词搜索测试
    print("\n【2. 全网关键词搜索】(搜索: '可乐')")
    s_items = search_goods("可乐", page=1, page_size=5)
    for idx, it in enumerate(s_items, 1):
        print(f"  * ({idx}) {it.get('title', '')[:22]}... | 券后: ¥{it.get('final_price')} | 佣金率: {it.get('commission_rate')}% (¥{it.get('commission_amount')})")

    sample_item = s_items[0] if s_items else (b2h[0] if b2h and "item_url" in b2h[0] else {})
    sample_url = sample_item.get("item_url") or "https://u.jd.com/egVs7wU"
    sample_sku = sample_item.get("item_id") or "6xXY8Ko5uwFbKV5W"
    sample_title = sample_item.get("title") or "可口可乐"

    # 3. 商品详情展示测试
    print(f"\n【3. 商品详情展示】(SKU: {sample_sku[:20]}...)")
    det = get_goods_detail(sample_sku)
    if "error" not in det:
        print(f"  * 店铺: {det.get('shop_title')} | 自营: {det.get('is_self_operated')} | 券后价: ¥{det.get('final_price')} | 佣金: ¥{det.get('commission_amount')}")
        print(f"  * 轮播图数: {len(det.get('small_images', []))} 张 | 主图: {det.get('pict_url', '')[:60]}...")
    else:
        print(f"  * 详情获取失败: {det.get('error')}")

    # 4. 统一转链逻辑测试 (验证京粉链接转链 + 裸加密 ID 直接转链 + 推手纯数字 ID 归因)
    print(f"\n【4. 统一推广转链测试】")
    link_default = convert_promotion_link(sample_url, promoter_id=DEFAULT_POSITION_ID)
    print(f"  👉 [示例 A: 京粉详情链接转链 ({sample_url[:55]}... | promoter_id={DEFAULT_POSITION_ID})]")
    print(f"     推广数字ID: {link_default.get('promoter_id')}")
    print(f"     短链接: {link_default.get('short_url')}")
    print(f"     京口令: {link_default.get('j_short_command') or link_default.get('j_command')}")

    link_raw_id = convert_promotion_link(sample_sku, promoter_id=8899)
    print(f"\n  👉 [示例 B: 裸加密ID直接转链 + 推手专属纯数字归因 (materialId={sample_sku[:28]}... | promoter_id=8899)]")
    print(f"     推手数字ID: {link_raw_id.get('promoter_id')}")
    print(f"     专属短链接: {link_raw_id.get('short_url')}")
    print(f"     专属精简口令: {link_raw_id.get('j_short_command')}")
    print(f"     专属完整口令: {link_raw_id.get('j_command')}")

    # 5. 万能转链与详情反查全格式矩阵测试 (自生自测 8 种真实生成格式 + 1 种负例拦截)
    print("\n【5. 万能转链与详情反查全矩阵验证 (8 种真实格式原样透传折淘客)】")
    jd_matrix = [
        ("5a. 裸加密 itemId", sample_sku),
        ("5b. 京粉详情链接 (jingfen.jd.com)", sample_url),
        ("5c. 联盟推广短链 (u.jd.com)", link_default.get("short_url", "")),
        ("5d. 联盟推广长链 (union-click.jd.com)", link_default.get("click_url", "")),
        ("5e. 完整京口令文案 (jCommand)", link_default.get("j_command", "")),
        ("5f. 精简京口令 (jShortCommand)", link_default.get("j_short_command", "")),
        (
            "5g. 平台自生成多行推广文案",
            f"【好物精选】{sample_title}\n【券后特惠】¥19.9\n【抢购口令】长按复制本段全部信息，打开【京东APP】立即领券下单！\n{link_default.get('short_url', '')}\n【平台口令】{link_default.get('j_short_command', '')}",
        ),
        (
            "5h. 社群混排长文案夹带[下单链接：u.jd.com]",
            f"★京东双11超级补贴★ {sample_title} 售价：19.9元[下单链接：{link_default.get('short_url', '')}]返2元红包[红包] 手慢无！",
        ),
    ]
    for label, text_in in jd_matrix:
        if not text_in:
            continue
        res = convert_and_resolve_universal_input(text_in, promoter_id=8899)
        prod = res.get("product") or {}
        promo = res.get("promotion") or {}
        print(
            f"  👉 [{label}]: success={res.get('success')} | type={res.get('input_type')} "
            f"| 新短链={promo.get('short_url')} | 反查商品={str(prod.get('title') or '')[:20]} (¥{prod.get('final_price')})"
        )
    neg_res = convert_and_resolve_universal_input("https://item.jd.com/100012043978.html", promoter_id=8899)
    print(f"  👉 [5i. 纯数字直链拦截验证 (零兜底)]: success={neg_res.get('success')} | error_code={neg_res.get('error_code')}")

    # 6. 增量订单拉取与核心字段打印 (无擅自分成计算)
    print("\n【6. 增量订单拉取与核心字段打印】")
    test_start = "2026-11-06 05:30:00"
    test_end = "2026-11-06 06:30:00"
    print(f"  查询窗口: {test_start} 至 {test_end} (type=1: 按下单时间)")
    order_res = fetch_orders(start_time=test_start, end_time=test_end, query_type=1)

    if order_res.get("success"):
        orders = order_res.get("orders", [])
        print(f"  * 订单接口调用成功，共拉取到 {len(orders)} 笔订单数据:")
        for o in orders:
            print("  -------------------------------------------------------------")
            print(f"  订单号: {o.get('order_id')} (行单号: {o.get('row_id')})")
            print(f"  下单时间: {o.get('order_time')} | 状态: {o.get('status_name')} (validCode={o.get('valid_code')})")
            print(f"  商品: [{o.get('sku_id')}] {o.get('sku_name')}")
            print(f"  付款金额: ¥{o.get('estimate_cos_price')} | 佣金比例: {o.get('commission_rate')}% | 联盟预估佣金: ¥{o.get('estimate_fee')}")
            print(f"  👉 归属推手/推广位数字ID(positionId): {o.get('position_id')}")
        if not orders:
            print("  ℹ️ 当前窗口拉取到 0 笔订单。")
    else:
        print(f"  * 订单接口返回提示: {order_res.get('error')}")

    print("=" * 85)
    print("自检流程完毕。")
    print("=" * 85)
