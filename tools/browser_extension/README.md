# 好价商品 · 比价算单价与隐藏券助手（MV3 浏览器扩展）

## 功能与合规特性
1. **纯本地单价计算与比价清单**：在淘宝/天猫/京东/拼多多商品详情页本地提取标题与展示价，自动折算每百抽/每升/每斤单价，并支持保存最多 10 款至本地对比清单（`chrome.storage.local`），满足 Edge 商店 Policy 1.1.1（独立实用价值）。
2. **零后端 API 暴露**：不调用网站后端转链/查券接口；仅当用户主动点击「去查隐藏券」时新开标签页打开 `https://www.shop.easyeverything.cn/?q=...`。
3. **透明隐私页**：[extension-privacy.html](https://www.shop.easyeverything.cn/guide/extension-privacy.html)。

## 打包与上架商店（同一套代码直接用）
1. 本地验证：打开 Edge / Chrome -> `扩展管理` -> 开启`开发人员模式` -> `加载解压缩的扩展`，选择 `tools/browser_extension/` 目录测试。
2. 打包 `.zip`：把 `tools/browser_extension/` 内除 `test_*.cjs`、`README.md` 外的文件（`manifest.json`、`popup.*`、`content.js`、`unit_price_core.js`、`icons/`）打成 `easyshop-extension.zip`。
3. 提交审核（主攻关键词：**比价、算单价、隐藏优惠券、拼多多多人团**）：
   - **Microsoft Edge 加载项商店**（免费、免翻墙）：`https://partner.microsoft.com/dashboard/microsoftedge`
   - **Chrome Web Store**（一次性 5 美元）：`https://chrome.google.com/webstore/devconsole`（过审后提交链接给极简插件 `chrome.zzzmh.cn` 与 Crx搜搜 `crxsoso.com`）
   - **Firefox Add-ons**（免费）：`https://addons.mozilla.org/developers/`
   - **360 极速浏览器扩展中心**（免费）：实测可用开发者提审后台 `https://creative.360.com/creative/apps/16/my`（老入口 `https://open.chrome.360.cn/` 会跳转至同系列开发者中心）。
