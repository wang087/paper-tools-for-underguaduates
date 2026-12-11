# 无交互桌面的 CDP 点击兜底（`noinput_click_fallback.py`）

> 本文件是 `optional-cdp-fulltext/` 的补充说明，不改动源文件。
> 解决的现象：agent / 计划任务进程里宿主机点击链路整体失效
> （`GetForegroundWindow()=0`、`SendInput err=5`、BitBlt 全黑），
> 旧行为是 warn 后照点、失败才落盘 —— 白等一轮，原因只在 solver.log 里。

## 何时触发

下载器 `_run_host_solver()` 之前/之后探测桌面：

| 探测结果 | 含义 | 走哪条路 |
|---|---|---|
| `fg!=0` 且 SendInput 试注入成功 | 交互桌面可用 | 原路：`cf_host_solver.py`（OS 级点击） |
| `fg==0` 或 SendInput err=5/87 | **无输入桌面** | 本兜底：CDP `Input.dispatchMouseEvent` |
| 桌面可用但 CDP 也点不过 | 行为分析拒绝 | 转人工（既有 `--manual-wait` 链路） |

探测函数 `probe_desktop()` 会向光标当前位置注入一次「原地 MOVE」，
不产生可见动作，只读 SendInput 返回值 —— 这是区分「没有前台窗口」和
「真的不可注入」的唯一可靠办法。

## 两层兜底（全部不依赖交互桌面）

```
L1  Input.dispatchMouseEvent        视口坐标点复选框中心（带 mousemove 轨迹）
L2  Emulation.setDeviceMetricsOverride + dispatch
                                    窗口最小化/遮挡时视口不渲染 → 强制 1280×900 视口再点
```

- **键盘 Enter 层已删除**：焦点始终在跨源 iframe 之外，回车落不到复选框上，对所有挑战都无效。
- 坐标来源：Turnstile 的 iframe 是**跨源**
  （`challenges.cloudflare.com`），页面 JS 的 `contentDocument` 恒为 null；
  新版还把 iframe 放进 **closed shadow root**，页面里连 `iframe` 元素都查不到。
  因此定位改为 **CDP 原生**：
  `DOM.getFlattenedDocument(pierce=true)` 找到 IFRAME → `DOM.getBoxModel` 取框。
  控件内部的复选框 DOM **经常读不到**（嵌套/闭包帧，OOPIF 会话拿到的是导航前的空文档），
  此时用 `method="widget-offset"`：标准 300×65 小组件的复选框画在左侧约 **(30, 32)**。
  注意**不要**用视口百分比（旧版 42%/45%）：那会把点落到控件之外，必然无效。
- iframe 存在但尺寸为 0（未进入视口/未渲染）时先滚动并重试；仍为 0 则申报，**不盲点**。
- 通过判据：`cf-turnstile-response` 令牌长度 > 20；挂着控件而令牌为空一律判**未通过**
  （内嵌组件的页面标题本就不含挑战词，只看标题会“点一下任意位置就报 ok”）。
- 每层点击后轮询令牌/标题（≤30s）复核是否脱离挑战页，脱离即停。
- 约束沿用 §5.2：每篇最多 3 次点击；只点复选框本身。
- 点前核对目标标签页 `visibility=visible && hasFocus()==true`；CDP 点击不依赖 OS 焦点，
  所以先尝试 `bringToFront` + 焦点仿真再复核，仍不满足才用 `--allow-hidden` 走 L2。

## 能力边界（超出即 `out-of-scope`，不点击）

| 维度 | 支持 | 不支持（直接申报） |
|---|---|---|
| 厂商 | Turnstile（`challenges.cloudflare.com`） | hCaptcha / reCAPTCHA / GeeTest / 腾讯 / 易盾等 |
| 控件形态 | Standard（iframe 约 300×65，复选框在原点 +(30,32)） | Compact / Flexible / 自定义宽高（坐标不可套用） |
| 可见性 | 有可见复选框 | `appearance=interaction-only`、纯 invisible（无对象可点，等令牌即可） |
| 挑战类型 | 勾选复选框 | 滑块 / 点选 / 拼图 / 同源自绘验证码（本兜底不做图像识别） |
| 渲染状态 | iframe 有尺寸 | iframe 0×0（未渲染/未进入视口 → 滚动重试后仍为 0 则申报） |

`assess_boundary(c)` 返回 `{"supported", "reason", "detail"}`，调用方**先判边界再点**；
`click_challenge_via_cdp()` 内部也会复核一次，越界直接写 `out-of-scope:<reason>` 到报告。

## 用法

```bash
# 独立诊断/兜底（在流程目录）
uv run --with websocket-client python optional-cdp-fulltext/noinput_click_fallback.py --port=9222
uv run --with websocket-client python optional-cdp-fulltext/noinput_click_fallback.py --dry   # 只探测+边界+定位

# 在下载器里复用（建议接在 _run_host_solver 之前）
from noinput_click_fallback import assess_boundary, click_challenge_via_cdp, probe_desktop
if assess_boundary(c)["supported"] and not probe_desktop()["interactive_desktop"]:
    ok = click_challenge_via_cdp(c, out_dir, doi=doi)
```

## 退出码 / 报告

| 码 | 含义 |
|---|---|
| 0 | 通过（或 `--dry` 定位成功且控件已渲染） |
| 1 | 桌面确实不可用，两层点完仍在挑战页 → 转人工 |
| 2 | 无 CDP 端口 / connect 失败 |
| 3 | 复选框定位失败，或控件存在但**未渲染出复选框**（`widget-unrendered`） |
| 4 | 桌面本可交互却没点过 → 提示该走 `host_click`，别用本兜底 |
| 5 | 超出能力边界（`out-of-scope`：非 Turnstile / 非标准尺寸 / 无可见复选框 / 控件 0×0） |

报告落盘 `<out>/noinput_click_report.json`：desktop 探测、**boundary 判定**、checkbox 定位、
每层 sent/passed、点击预算消耗、最终 error（`out-of-scope:<reason>` / `click-cap-reached` /
`still-challenge-after-all-layers` / `target-tab-not-foreground`）。
按本模块既有规矩，**能力缺失必须可回查** —— 报告里照实申报。

## 使用红线（[STOP]）

- **不要用「关掉点击」代替排查**：禁止为了"先跑通"把 `UC_HOST_CLICK` 置 0，再把结果当结论。
  关闭点击的轮次只算诊断轮，其中的 `challenge` 失败不计入成功率，也不得据此判断站点或环境。
- **下结论前必须先点一次**：判定"验证过不去"之前，必须先真实执行一次点击（本脚本或宿主机路径）
  并核对令牌/标题；未点击的样本只能记为"未尝试"。
- **"控件未渲染"不是结论**：先取 Turnstile iframe 的框、按控件相对坐标点一次并用令牌复核；
  不要仅凭 iframe 内部 DOM 为空、或页面里查不到 iframe 就判定无法点击。
- **报告必须写明**本轮点击开关状态与定位方式（`cdp-dom` / `widget-offset` / `heuristic`）。

## 与相邻脚本的关系

| 脚本 | 桌面要求 | 关系 |
|---|---|---|
| `cf_click_watcher.py` | 交互桌面（人工双击启动） | 平级替代：人在场用 watcher，人不在用本兜底 |
| `turnstile_click.py` / `cf_host_solver.py` | 交互桌面 | 前置：它们失败 err=5 时切到本脚本 |
| `asset_pdf.py` | 交互桌面（§4.1 前提） | 资产 CDN 验证页同样适用：`capture_after_click` 里把 `T.click_turnstile` 换成 `click_challenge_via_cdp` 即可 |

## 已知限制

- L1/L2 的 CDP 事件 `trusted=true` 但无 OS 级悬停轨迹细节，Turnstile
  行为分可能低于真鼠标 —— 所以每篇只给 3 次预算，点不过就转人工，不硬磨。
- 跨源 iframe 拿不到内部 DOM 时，用 `widget-offset`（标准尺寸专用）；
  报告里 `checkbox.method` 会写明 `cdp-dom` / `widget-offset` / `heuristic`。
  控件存在但没渲染出复选框时返回 `widget-unrendered`，**不盲点**。
- 连续快速求解会触发 Turnstile 侧限速（widget 转为 `auto_timeout` / `auto_expire`），
  此时点击拿不到令牌；批量跑要留间隔，不要把限速当成"站点不可用"。
- **尚未接线**：README 早先声称「在 `download_all_fulltexts.py` 的
  `_run_host_solver` 失败分支复用」，但该下载器目前并未 import 本脚本。
  要启用需在 `_run_host_solver()` 里加：`probe_desktop()` 判定无交互桌面时
  改调 `click_challenge_via_cdp()`，并把返回值写进本轮报告。
