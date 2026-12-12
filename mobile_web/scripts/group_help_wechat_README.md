# 云端多人团口令 → 微信小程序「拉我拉我拼团」自动发布

两个脚本，一条链路：

1. `group_help_cloud_pull.py`：只读云端 `group_help` 公开接口，筛出**真人用户**的拼多多拼团口令，写成队列。
2. `group_help_wechat_publisher.py`：读取队列，在小程序「分享拼团」页逐条粘贴口令并点击「分享」，识别结果、记录状态。

**实际只需要一个入口**：`group_help_wechat_publisher.py` 会自动调用拉取逻辑，`group_help_cloud_pull.py` 不用手动运行。分成两个文件只是因为一边是纯网络请求、一边是桌面 UI 操作，出问题时能立刻分清是云端数据问题还是微信窗口问题；运行层面是一条命令。

## 环境准备

- Python 3.12（本机为 `C:\Users\zxh\AppData\Local\Programs\Python\Python312\python.exe`，PATH 里的 `python` 是另一个运行时，依赖不全）。
- 依赖：`uiautomation`、`pywin32`、`Pillow`、`requests`（已安装）。
- 微信已登录；小程序「拉我拉我拼团」已打开（停在拼团 feed 或首页都可以，脚本会自己进「分享我的拼团」）；窗口不要最小化。
- 脚本不会启动微信、不会登录，也不改后端数据。

## 用法（只有一条命令）

```bash
python group_help_wechat_publisher.py
```

这一条命令内部依次做三件事：**扫云端全量 → 按真人/口令/未满员/未过期过滤并排除处理过的 → 打开小程序逐条粘贴分享**。跑完打印三行汇总和本次结果。

可选参数只在需要时才加：

```bash
python group_help_wechat_publisher.py --dry-run          # 只拉取+过滤，打印待发清单，不碰微信
python group_help_wechat_publisher.py --status           # 只看历史状态
python group_help_wechat_publisher.py --limit 3          # 本次最多发 3 条（不影响云端扫描范围）
python group_help_wechat_publisher.py --no-pull          # 不连云端，只发现有队列
python group_help_wechat_publisher.py --link-map links.json --retry-failed   # 补商品链接后重试
python group_help_wechat_publisher.py --force            # 忽略状态强制重发
```

产物都在 `mobile_web/runtime/group_help_wechat/`：

- `queue.json`：待发布队列（按“快满员优先”排序）。
- `state.json`：每条口令的处理状态，默认已成功/重复的不会重发。
- `publisher.log`：每次运行追加的日志。

## 筛选用到的真人条件

`is_local_user=true`、`source ∈ {user_text,user_upload}`、`entry_type=token`、`parse_status=parsed`、`group_status=active`、`user_takedown=false`、`remain_people≥1`、剩余时间 > 120 秒，且有 `share_code` 或 `⇥...⇤`。

链接型记录（`share_text` 是 `https://file-link.pinduoduo.com/...`）不会被当作口令发布。

## 日志只有三行

每次 `--pull-cloud` 先打三行汇总，直接回答“云端多少、处理多少、还要处理多少”：

```
云端 1363 条：真人 25 条，其中口令型 14 条（其余 1338 条为 acdog/miaozhuli 等外部采集源）
口令型 14 条：不可发 8 条（已满员 8），可发 6 条
可发 6 条：已处理 4 条，还需处理 2 条（状态文件：duplicate 4、needs_product_link 3、success 2）
```

三行数字互相闭合：真人 + 外部源 = 云端总数；口令型 = 不可发 + 可发；可发 = 已处理 + 还需处理。
括号里的“不可发原因”和“状态文件分布”只是让人一眼确认是数据原因（满员/失效）还是脚本原因。

后面跟着 `[1/2] 发布 ...` 的逐条进度，跑完再打一行本次结果（成功/重复/需补链接/失败）。

## 状态含义

| 状态 | 含义 | 后续动作 |
| --- | --- | --- |
| `success` | 分享成功，页面自动关闭 | 不再重发 |
| `duplicate` | 该团之前已分享过 | 不再重发 |
| `invalid_token` | 口令无效（常见是切到了淘b/京东标签） | 自动切回「拼xx」并重试一次 |
| `needs_product_link` | 小程序要求补商品链接，队列里没有 | 用 `--link-map` 补链接，否则跳过 |
| `link_invalid` | 补的链接不被接受 | 检查链接格式 |
| `expired` | 团已结束/已满 | 跳过 |
| `transient` | 上游“系统繁忙/操作频繁”等 | 退避重试 |
| `failed` | 多次重试仍无结果 | 可 `--retry-failed` |

## 已处理的常见问题

- **点了没反应（关键）**：小程序是 125% 缩放下的 Chromium 窗口，Python 进程若不声明 DPI 感知，UIA 返回的是缩小 0.8 倍的逻辑坐标，而鼠标注入用物理像素，点击会整体偏移落空。脚本在导入 UIA 之前调用 `SetProcessDpiAwareness(2)`，之后所有坐标都是物理像素。
- **窗口被豆包/终端盖住**：每次点击前用 `AttachThreadInput + SetForegroundWindow + HWND_TOPMOST` 强制置前，运行结束恢复置顶状态。
- **toast 一闪而过**：整棵窗口树有 800+ 节点，逐节点遍历要数秒，会错过 2~3 秒的 toast；脚本只遍历 `AppIndex` 下与页面平级的浅层 toast 容器（约 0.02 秒），再配合“分享页是否关闭”判断成功。
- **要求补充商品链接**：口令确实是粘贴进去并点了「分享」的，点击后约 1 秒小程序会在页面里弹红字「请补充以下信息以继续分享」，要求再贴一条拼多多商品链接（已截图核实，不是脚本误判）。脚本识别到就停留 1 秒再点左上角返回，避免下一条口令被粘进链接框；同时把页面停在「请补充」态的情况也纳入判断，复用页面时不会串写。
- **补链接页被复用**：`ensure_share_page` 会先检查页面是否已是「请补充以下信息」态，是就先退回 feed 再重进，避免把口令粘进商品链接框。
- **小程序被重开**：HWND 变了会自动重新绑定一次。
- **剪贴板**：整次运行前保存用户剪贴板，结束后恢复；写入后读回校验，粘不进去会重试并报错。
- **重复/无效/网络失败**：分别按上表处理；每条之间有间隔和随机抖动，降低“操作频繁”。

## 注意

- 发布是对小程序公共 feed 的真实写入，会产生副作用；调试时先用 `--dry-run`，或只跑 1 条。
- 云端商品接口只返回 `item_code`，不返回拼多多商品链接，因此“要求补链接”的团无法自动补链，只能人工提供。
- 不要把链接型记录的 `https://file-link.pinduoduo.com/...` 或 `mobile.yangkeduo.com/group7.html?...` 贴进口令框，实测都会返回「无效的拼团口令」。

---

# 同一批口令 → 微信小程序「闪助力丨多多福袋组队拼团助手」

第二个发布口：把同一批云端真人口令，额外往「闪助力」发一份。拉取、真人判定、满员/过期过滤、三行日志口径全部复用 `group_help_cloud_pull.py`，区别只在最后那步 UI 操作。

## 用法（同样只有一条命令）

```bash
python group_help_shanzhuli_publisher.py
```

内部依次：**扫云端全量 → 过滤并排除已发过的 → 打开闪助力逐条粘贴口令并点「发布拼团」**。

可选项与拉我拼团一致：`--dry-run`、`--status`、`--limit N`（只限本次发布条数）、`--no-pull`、`--force`。

产物独立放在 `mobile_web/runtime/group_help_shanzhuli/`（`queue.json`、`state.json`、`shanzhuli.log`）。

**为什么要独立状态文件**：两个小程序的去重口径不同（拉我拼团会明确提示“已分享过”，闪助力是服务端静默去重、前端照样提示成功），如果共用一份 state，一个程序把口令标成 `duplicate`，另一个就再也不会发了。分开存，互不阻塞，各自只认自己的结果。

## 日志口径与拉我拼团完全一致

```
云端 1550 条：真人 29 条，其中口令型 21 条（其余 1521 条为 acdog/miaozhuli 等外部采集源）
口令型 21 条：不可发 19 条（拼团已结束/已下架 1，已满员 18），可发 2 条
可发 2 条：已处理 0 条，还需处理 2 条
```

没有任何待发口令时，只打这三行加一句「本次没有要发的口令（都已发过），不碰小程序窗口。」，不会去激活窗口。

## 闪助力实测行为（与拉我拼团不同，别按那边经验改）

1. 弹窗「分享我的拼团」里粘贴口令 + 点「发布拼团」，成功时弹窗关闭并弹绿 toast「已发布到多人团列表」。
2. **重复发同一条，提示依旧是成功，feed 里不会再出现第二条**（服务端静默去重）。所以判重只能靠本地 `state.json` 的 `success`，不能靠提示文案。
3. 无效口令：弹窗不关闭，页面出现红字「请到某夕夕拼团页重新复制口令或分享链接」，脚本记为 `invalid_token` 并点 × 关掉弹窗。
4. **输入框是两层**：`wx-dev-textarea` 外层是 `GroupControl`，真正承载文本的是里面的 `EditControl`。把 `Ctrl+V` 发给外层 Group 什么都不会发生（值读回来是空的），这是最初“口令没有成功粘贴”报错的真实原因；必须打到内层 `EditControl`，再点一下输入框中心让焦点落进去。
5. **弹窗里的「…可以粘贴分享链接并补填商品名」是常驻帮助文案，不是错误提示**。早期把它当判据，只要某次没在 0.4 秒内抓到成功 toast，就会被误判成 `needs_product_link` 并永久跳过——这是“明明发出去了却记成没发”的根源。现在改为看**发布按钮是否可点**：口令没被识别成有效拼团时按钮是灰的，点不动，脚本直接记 `invalid_token` 并把小程序那行红字原话写进日志（例如「未识别到拼团剩余名额，请到某夕夕重新取得完整分享内容」），不再白白重试。
6. **命令行里手抄的短口令会失败**：小程序的识别要求整段口令（含「…元拼团购买…，仅剩 N 个名额」），少一截就识别不出名额、按钮变灰。日志里现在打印完整口令和字数，不要再从截断的日志里复制。

## 状态含义

与拉我拼团共用同一套词（`success` / `invalid_token` / `failed`），另外多一个闪助力专有的 `unverified`：

| 状态 | 含义 | 后续 |
| --- | --- | --- |
| `success` | 抓到了「已发布到多人团列表」 | 永久跳过 |
| `invalid_token` | 小程序拒收该口令（无效 / 识别不出名额，按钮是灰的） | 永久跳过，换口令再来 |
| `unverified` | 弹窗自己关了，但没抓到成功提示 | 下一轮自动复核，最多 2 轮 |
| `failed` | 打不开弹窗、等不到任何结果 | 下一轮自动重试，最多 2 轮 |

`failed` / `unverified` 会自动重试，不用再手工加 `--retry-failed`；`--retry-failed` 只是无视「已重试 2 轮」的上限、立刻再跑一次。

## 发布列表里能查到多久

闪助力的列表只保留约 **21 小时**内的团，超时自动下架；同一商品再次发布时服务端会合并，列表里不会出现重复卡片。**所以“列表里看不到”不等于“没发出去”**：要核对某条是否发成功，看 `runtime/group_help_shanzhuli/state.json` 的 `success` 和当时的 `shanzhuli.log`，而不是翻小程序列表。

---
