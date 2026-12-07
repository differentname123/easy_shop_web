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
