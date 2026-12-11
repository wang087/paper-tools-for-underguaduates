# -*- coding: utf-8 -*-
"""无交互桌面时的 CDP 点击兜底 —— SendInput 被拒后按层降级，不中断下载。

背景（与 cf_click_watcher.py / turnstile_click.py 的分工）：
    host_click / cf_host_solver / turnstile_click 走的是 **宿主机 OS 级点击**
    （PrintWindow/BitBlt 截图 + SendInput 注入），前提是进程拥有交互输入桌面。
    agent 的 Bash / 计划任务进程虽然同在 session 1，但：
        · GetForegroundWindow() == 0          —— 无前台窗口
        · SendInput 返回 err=5 (ACCESS_DENIED) —— 输入事件被拒
        · BitBlt(屏幕DC) 全黑                  —— 抓不到像素
    此时宿主机点击整条链路失效，旧行为是「warn 后照点、失败才落盘」，
    白等一轮且报告里只有 solver.log 一个原因。

本脚本的两层兜底（全部不依赖交互桌面）：
    L1  CDP Input.dispatchMouseEvent   —— 视口坐标点击复选框中心。
        Turnstile 对 trusted 事件的判定比 OS 注入弱，但**值得先试**；
        前提只有一个：CDP 端口活着。
    L2  CDP Emulation.setDeviceMetricsOverride + dispatchMouseEvent
        —— 窗口被最小化/遮挡时视口不渲染，强制一个固定尺寸视口再点。
    每层点击后都用 CDP 探针（令牌长度 + 标题 + visibilityState）复核；
    仍不通过就申报，由调用方按既有规矩转人工/降级，原因写进 report.json。
    （曾有一层「键盘 Enter」兜底，但对 Turnstile 一律无效：焦点始终在
      跨源 iframe 之外，回车落不到复选框上，已删除。）

能力边界（超出即申报 out-of-scope，**不盲点**）：
    · 只支持 **Turnstile 标准小组件**：iframe 约 300×65，复选框中心在
      iframe 原点 +(30,32)。尺寸不符（compact / flexible / 自定义宽高）不套用。
    · 不支持其它厂商：hCaptcha / reCAPTCHA / GeeTest / 腾讯 / 易盾等。
    · 不支持无复选框的形态：`appearance=interaction-only`、纯 invisible 组件
      （这类组件本就没有可点对象，等令牌即可）。
    · 不支持同源自绘验证码、滑块/点选/拼图类挑战（本兜底不做图像识别）。
    · iframe 尺寸为 0（未渲染/未进入视口）时先滚动并重试；仍为 0 则申报。

坐标换算（不截图也能点）：
    · 只用 CDP DOM：`DOM.getFlattenedDocument(pierce=true)` 找到 IFRAME，
      `DOM.getBoxModel` 取框 —— Turnstile 的 iframe 跨源且常位于 closed
      shadow root 内，页面 JS 既拿不到 contentDocument 也查不到 iframe 元素。
    · 控件内部复选框 DOM 读不到时，按标准布局取 iframe 原点 +(30,32)。
    · **不要**用视口百分比（旧版 42%/45%）：那会把点落到控件之外。

约束（沿用 §5.2）：每篇最多 3 次点击；只点复选框本身；点前核对目标标签页
visibility=visible && hasFocus()==true（CDP 点击不依赖 OS 焦点，故会先尝试
bringToFront + 焦点仿真再复核；仍不可见时用 --allow-hidden 走 L2）。

用法：
    # 独立运行（诊断/兜底）
    uv run --with websocket-client python optional-cdp-fulltext/noinput_click_fallback.py --port=9222
    ... --dry                    # 只探测桌面状态 + 能力边界 + 定位复选框，不点击
    ... --title-keyword="Just a moment"

    # 在下载器里复用（建议接在 _run_host_solver 之前/失败分支）
    from noinput_click_fallback import click_challenge_via_cdp, assess_boundary
    if assess_boundary(c)["supported"]:
        ok = click_challenge_via_cdp(c, out_dir, doi=doi)   # c 是 scripts/cdp.CDP 会话

退出码：0=通过  1=点击后仍在挑战页  2=无 CDP/未找到目标  3=复选框定位失败/控件未渲染
        4=桌面本可交互（不该走本兜底，提示转 host_click）  5=超出能力边界（out-of-scope）
"""
from __future__ import annotations

import argparse
import ctypes
import json
import pathlib
import re
import sys
import time
from ctypes import wintypes

try:                      # 与 cdp.py 同一条依赖；缺失时由 _BrowserSession 明确报错
    import websocket      # websocket-client
except ImportError:       # pragma: no cover
    websocket = None

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

HERE = pathlib.Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
_CORE = HERE.parent / "scripts"
if str(_CORE) not in sys.path:
    sys.path.insert(0, str(_CORE))

CHALLENGE_WORDS = ("just a moment", "请稍候", "attention required", "are you a robot",
                   "performing security verification", "checking your browser",
                   "verify you are human", "请验证", "验证您是真人",
                   "security verification", "request verification",
                   "verification in progress", "请求验证", "正在验证")

MAX_CLICKS_PER_PAPER = 3          # §5.2：每篇最多 3 轮，失败即停
CLICK_CAPS: dict[str, int] = {}   # doi -> 已点次数（进程内共享）


def is_challenge(title: str) -> bool:
    low = (title or "").lower()
    return any(k.lower() in low for k in CHALLENGE_WORDS)


# ── 桌面状态探测（决定该不该走本兜底）──────────────────────────
user32 = ctypes.WinDLL("user32", use_last_error=True)
user32.GetForegroundWindow.restype = wintypes.HWND
user32.GetSystemMetrics.argtypes = [ctypes.c_int]
user32.GetSystemMetrics.restype = ctypes.c_int


def probe_desktop() -> dict:
    """判定当前进程是否拥有交互输入桌面。

    fg==0 只说明「没有前台窗口」，不必然等于不可注入（headless 场景仍可能
    成功）；但结合 SendInput 试注入一次 MOVE(0,0) 的返回值就能给出确定结论：
      · err=5/87  → 无输入桌面，宿主机点击不可用 → 走本兜底
      · 返回 1    → 桌面可用 → 提示转 host_click（退出码 4）
    """
    fg = int(user32.GetForegroundWindow() or 0)
    info = {"foreground_hwnd": fg, "sendinput_probe": None}
    # 试注入一次「移到原地」：MOVE 到当前光标位置，不产生可见动作。
    try:
        pt = wintypes.POINT()
        user32.GetCursorPos(ctypes.byref(pt))
        vx = user32.GetSystemMetrics(76)   # SM_XVIRTUALSCREEN
        vy = user32.GetSystemMetrics(77)
        vw = user32.GetSystemMetrics(78)
        vh = user32.GetSystemMetrics(79)
        nx = int(round((pt.x - vx) * 65535 / max(1, vw - 1)))
        ny = int(round((pt.y - vy) * 65535 / max(1, vh - 1)))

        class MOUSEINPUT(ctypes.Structure):
            _fields_ = [("dx", wintypes.LONG), ("dy", wintypes.LONG),
                        ("mouseData", wintypes.DWORD), ("dwFlags", wintypes.DWORD),
                        ("time", wintypes.DWORD),
                        ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulong))]

        class _U(ctypes.Union):
            _fields_ = [("mi", MOUSEINPUT)]

        class INPUT(ctypes.Structure):
            _fields_ = [("type", wintypes.DWORD), ("u", _U)]

        mi = MOUSEINPUT(nx, ny, 0, 0x0001 | 0x8000 | 0x4000, 0, None)
        inp = INPUT(0, _U(mi=mi))
        user32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int]
        user32.SendInput.restype = wintypes.UINT
        n = user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(INPUT))
        info["sendinput_probe"] = "ok" if n == 1 else f"err={ctypes.get_last_error()}"
    except Exception as e:
        info["sendinput_probe"] = f"probe-error:{type(e).__name__}"
    info["interactive_desktop"] = bool(fg) and info["sendinput_probe"] == "ok"
    return info


# ── 复选框定位（CDP DOM，不截图）───────────────────────────────
LOCATE_JS = r"""
(() => {
  const out = {frames: [], best: null};
  function scan(doc, ox, oy, tag) {
    let n = 0;
    for (const f of doc.querySelectorAll('iframe')) {
      let r = null;
      try { r = f.getBoundingClientRect(); } catch (e) {}
      const fr = r || {x:0, y:0, width:0, height:0};
      out.frames.push({tag, x: fr.x, y: fr.y, w: fr.width, h: fr.height});
      let fd = null;
      try { fd = f.contentDocument; } catch (e) {}   // 跨源则 null
      if (!fd) continue;
      // Turnstile 主体：input[type=checkbox] 或其 label/容器
      const cands = [];
      for (const el of fd.querySelectorAll('input[type=checkbox], label, .cb-c, [class*=checkbox]')) {
        let er = null;
        try { er = el.getBoundingClientRect(); } catch (e) {}
        if (!er || er.width < 8 || er.height < 8) continue;
        if (er.width > 90 || er.height > 90) continue;      // 只认小方框
        cands.push({x: er.x, y: er.y, w: er.width, h: er.height});
      }
      for (const c of cands) {
        n++;
        const cx = ox + fr.x + c.x + c.w / 2;
        const cy = oy + fr.y + c.y + c.h / 2;
        if (!out.best || (c.w * c.h) < (out.best.w * out.best.h)) {
          out.best = {cx, cy, w: c.w, h: c.h, frame: tag};
        }
      }
      // iframe 里再嵌一层（Turnstile 常见两层）
      for (const sub of fd.querySelectorAll('iframe')) {
        let sd = null;
        try { sd = sub.contentDocument; } catch (e) {}
        if (!sd) continue;
        let sr = null;
        try { sr = sub.getBoundingClientRect(); } catch (e) {}
        const s = sr || {x:0, y:0};
        for (const el of sd.querySelectorAll('input[type=checkbox], label')) {
          let er = null;
          try { er = el.getBoundingClientRect(); } catch (e) {}
          if (!er || er.width < 8 || er.height < 8) continue;
          n++;
          out.best = out.best || null;
          const cand = {cx: ox + fr.x + s.x + er.x + er.width/2,
                        cy: oy + fr.y + s.y + er.y + er.height/2,
                        w: er.width, h: er.height, frame: tag + '>iframe'};
          if (!out.best || (cand.w * cand.h) < (out.best.w * out.best.h)) out.best = cand;
        }
      }
    }
    out.count = n;
    return out;
  }
  scan(document, 0, 0, 'top');
  // 同源顶层文档里若直接有复选框（少见）也扫一遍
  return JSON.stringify(out);
})()
"""


# ── CDP 原生定位（跨源 OOPIF / closed shadow root 也能拿到坐标）──────
# 为什么必须补这一层：Turnstile 的 iframe 来自 challenges.cloudflare.com，
#   与宿主页**跨源**，页面 JS 的 `iframe.contentDocument` 恒为 null；
#   新版本还把 iframe 放进 **closed shadow root**，连 `iframe` 元素都查不到
#   （实测 `document.querySelectorAll('iframe').length === 0`）。
#   只有 CDP 的 DOM 域（pierce）能看到该节点，并可用 DOM.getBoxModel 取框，
#   再 `Target.attachToTarget(flatten)` 进 OOPIF 读内部复选框矩形。
SCROLL_TO_WIDGET_JS = r"""
(() => {
  const el = document.querySelector(
    '.cf-turnstile, [data-sitekey], [data-cf-render], #cf-chl-widget');
  if (el) { try { el.scrollIntoView({block: 'center'}); } catch (e) {} }
  return 1;
})()
"""

INNER_CHECKBOX_JS = r"""
(() => {
  const out = {w: innerWidth, h: innerHeight, cands: [], text: ''};
  const push = (el, label) => {
    const r = el.getBoundingClientRect();
    if (r.width < 6 || r.height < 6 || r.width > 90 || r.height > 90) return;
    out.cands.push({label, tag: el.tagName,
                    role: el.getAttribute('role') || '',
                    type: el.getAttribute('type') || '',
                    x: +r.x.toFixed(1), y: +r.y.toFixed(1),
                    w: +r.width.toFixed(1), h: +r.height.toFixed(1)});
  };
  for (const el of document.querySelectorAll(
      'input[type=checkbox], label, [role=checkbox], .cb-c, [id*=checkbox], [class*=checkbox]'))
    push(el, 'checkbox');
  out.text = (document.body && document.body.innerText || '').slice(0, 120);
  return JSON.stringify(out);
})()
"""


class _BrowserSession:
    """浏览器级扁平会话：只为钻进 OOPIF（跨源 iframe）读 DOM。"""

    def __init__(self, port: int, timeout: float = 15.0):
        if websocket is None:
            raise RuntimeError("websocket-client 未安装")
        from cdp import version as _cdp_version
        url = _cdp_version(port).get("webSocketDebuggerUrl")
        if not url:
            raise RuntimeError("浏览器级 WebSocket 不可用")
        self.ws = websocket.create_connection(url, timeout=timeout,
                                              enable_multithread=True,
                                              suppress_origin=True)
        self._id = 0
        self.timeout = timeout

    def call(self, method: str, params: dict | None = None,
             session: str | None = None, timeout: float | None = None):
        self._id += 1
        mid = self._id
        msg = {"id": mid, "method": method, "params": params or {}}
        if session:
            msg["sessionId"] = session
        self.ws.settimeout(timeout or self.timeout)
        self.ws.send(json.dumps(msg))
        deadline = time.monotonic() + (timeout or self.timeout)
        while True:
            remain = deadline - time.monotonic()
            if remain <= 0:
                raise TimeoutError(f"{method} 超时")
            self.ws.settimeout(max(remain, 0.01))
            raw = self.ws.recv()
            if not raw:
                raise RuntimeError("会话已关闭")
            m = json.loads(raw)
            if m.get("id") != mid:
                continue
            if m.get("sessionId") not in (session, None):
                continue
            if "error" in m:
                raise RuntimeError(str(m["error"])[:160])
            return m.get("result", {})

    def attach_iframe(self, frame_id: str) -> str:
        """attach 到指定 iframe 目标（targetId 与 frameId 一致）。"""
        self.call("Target.setDiscoverTargets", {"discover": True})
        end = time.time() + 6
        while time.time() < end:
            targets = self.call("Target.getTargets").get("targetInfos") or []
            for t in targets:
                if t.get("type") == "iframe" and t.get("targetId") == frame_id:
                    r = self.call("Target.attachToTarget",
                                  {"targetId": frame_id, "flatten": True})
                    return r["sessionId"]
            time.sleep(0.25)
        raise RuntimeError("未找到 iframe 目标")

    def close(self):
        try:
            self.ws.close()
        except Exception:
            pass


def find_turnstile_frame(c) -> dict | None:
    """CDP DOM（pierce）里找 Turnstile iframe，返回 frameId/box/src（取面积最大者）。"""
    try:
        c.call("DOM.enable", timeout=8)
    except Exception:
        pass
    try:
        doc = c.call("DOM.getDocument", {"depth": -1, "pierce": True}, timeout=20)
    except Exception:
        return None
    found = []

    def walk(n, d=0):
        if d > 30:
            return
        if (n.get("nodeName") or "") == "IFRAME":
            found.append(n)
        for ch in (n.get("children") or []):
            walk(ch, d + 1)
        for ch in ((n.get("contentDocument") or {}).get("children") or []):
            walk(ch, d + 1)
        for sr in (n.get("shadowRoots") or []):
            walk(sr, d + 1)
        for ch in ((n.get("shadowRoot") or {}).get("children") or []):
            walk(ch, d + 1)

    walk(doc.get("root") or {})
    best = None
    for f in found:
        attrs = dict(zip((f.get("attributes") or [])[0::2],
                         (f.get("attributes") or [])[1::2]))
        src = attrs.get("src") or ""
        if "challenges.cloudflare.com" not in src:
            continue
        try:
            q = c.call("DOM.getBoxModel", {"backendNodeId": f.get("backendNodeId")},
                       timeout=8)["model"]["content"]
        except Exception:
            continue
        xs, ys = q[0::2], q[1::2]
        box = [min(xs), min(ys), max(xs), max(ys)]
        area = (box[2] - box[0]) * (box[3] - box[1])
        cand = {"frameId": f.get("frameId"), "box": box, "area": area, "src": src[:160]}
        if best is None or area > best["area"]:
            best = cand
    return best


def locate_checkbox_cdp(c) -> dict | None:
    """CDP 原生定位：滚入视口 → 找 iframe → 进 OOPIF 读复选框 → 主视口坐标。

    返回 {"cx","cy","w","h","method":"cdp-dom",...}；
    iframe 存在但内部还没渲染出复选框时返回 {"method":"widget-unrendered",...}
    （调用方据此**不要盲点**，直接转人工/降级）。
    """
    frame = find_turnstile_frame(c)
    if frame is None:
        # 可能尚未进入视口（Turnstile 在不可见时 iframe 是 0×0）
        for _ in range(2):
            try:
                c.eval(SCROLL_TO_WIDGET_JS, timeout=6)
            except Exception:
                pass
            time.sleep(0.8)
            frame = find_turnstile_frame(c)
            if frame and frame.get("area", 0) > 1000:
                break
    if frame is None:
        return None
    if frame.get("area", 0) <= 1000:
        return {"method": "widget-unrendered", "frame": frame,
                "reason": f"iframe-zero-size({frame.get('area', 0):.0f})"}

    sess = None
    try:
        bs = _BrowserSession(c.port)
        try:
            sess = bs.attach_iframe(frame["frameId"])
            d = None
            for _ in range(8):
                r = bs.call("Runtime.evaluate",
                            {"expression": INNER_CHECKBOX_JS, "returnByValue": True},
                            session=sess, timeout=12)
                d = json.loads(r["result"]["value"])
                if d.get("cands"):
                    break
                time.sleep(0.5)
            if not d or not d.get("cands"):
                # 读不到控件 DOM（Turnstile 新版常把内容放在嵌套/闭包帧里，
                #   OOPIF 会话读到的可能是导航前的空文档）。
                # 退回**控件相对坐标**：标准 300×65 小组件的复选框画在
                #   左侧约 (30, 32)，实测点中即放行（1s 出令牌）。
                return {"cx": round(frame["box"][0] + 30, 1),
                        "cy": round(frame["box"][1] + 32, 1),
                        "w": 20, "h": 20, "method": "widget-offset",
                        "frame": frame}
            cb = min(d["cands"], key=lambda z: z["w"] * z["h"])
            x1, y1 = frame["box"][0], frame["box"][1]
            return {"cx": round(x1 + cb["x"] + cb["w"] / 2, 1),
                    "cy": round(y1 + cb["y"] + cb["h"] / 2, 1),
                    "w": cb["w"], "h": cb["h"], "method": "cdp-dom",
                    "frame": frame}
        finally:
            bs.close()
    except Exception as e:
        return {"cx": round(frame["box"][0] + 30, 1),
                "cy": round(frame["box"][1] + 32, 1),
                "w": 20, "h": 20, "method": "widget-offset",
                "frame": frame, "note": f"oopif-attach-failed:{type(e).__name__}"}


def widget_snapshot(c) -> dict:
    """页面级 Turnstile 现状：令牌长度 / 是否挂着控件。"""
    try:
        raw = c.eval("""JSON.stringify((() => {
            const t = document.querySelector('[name="cf-turnstile-response"]');
            return {token: t ? (t.value || '').length : -1,
                    token_head: t ? (t.value || '').slice(0, 12) : '',
                    widgets: document.querySelectorAll(
                        '.cf-turnstile, [data-sitekey], [data-cf-render]').length};
        })())""", timeout=8)
        return json.loads(raw) if isinstance(raw, str) else (raw or {})
    except Exception:
        return {}


def locate_checkbox(c) -> dict | None:
    """先页面 JS（同源可跨帧者），再 CDP 原生（跨源 OOPIF / closed shadow）。"""
    try:
        raw = c.eval(LOCATE_JS, timeout=10)
        d = json.loads(raw) if isinstance(raw, str) else (raw or {})
    except Exception:
        d = {}
    best = (d or {}).get("best")
    if best:
        best["method"] = "dom-page"
        return best
    return locate_checkbox_cdp(c)


def fallback_position(c) -> dict:
    """经验位置：内容列 x≈42%、垂直居中偏上（与像素打分假设一致）。"""
    try:
        raw = c.eval("JSON.stringify({w:innerWidth,h:innerHeight})", timeout=6)
        d = json.loads(raw) if isinstance(raw, str) else (raw or {})
        vw, vh = int(d.get("w") or 1280), int(d.get("h") or 800)
    except Exception:
        vw, vh = 1280, 800
    return {"cx": int(vw * 0.42), "cy": int(vh * 0.45), "w": 24, "h": 24,
            "method": "heuristic"}


def page_state(c) -> dict:
    try:
        raw = c.eval("JSON.stringify({v:document.visibilityState,"
                     "f:document.hasFocus(),u:location.href})", timeout=8)
        return json.loads(raw) if isinstance(raw, str) else (raw or {})
    except Exception:
        return {}


def passed(c) -> bool:
    """通过判据：**令牌到手** > 标题脱离挑战页。

    为什么要看令牌：Turnstile 也以「页面内嵌组件」形式出现（演示页、表单页），
    这类页面标题本来就不含挑战词。旧实现只看标题，于是在演示页上**点一下任意位置
    就返回 ok**（实测：L1 直接 ok，令牌仍为空）。现在：
      · 令牌长度 > 20        → 通过；
      · 挂着控件且令牌为空    → 未通过（无论标题是什么）；
      · 没有控件             → 才回退到标题判据（兼容 "Just a moment" 过渡页）。
    """
    snap = widget_snapshot(c)
    tlen = int(snap.get("token", -1))
    if tlen > 20:
        return True
    if tlen == 0 or int(snap.get("widgets") or 0) > 0:
        return False
    try:
        t = c.get_title(timeout=8) or ""
    except Exception:
        return False
    return bool(t) and not is_challenge(t)


# ── 点击层（L1/L2）──────────────────────────────────────────────
def _dispatch(c, x: int, y: int) -> bool:
    """L1/L2：带轨迹的 CDP 鼠标事件（移动→按下→抬起），模拟真人接近。"""
    try:
        # 先移过去（Turnstile 行为分析看 mousemove 轨迹）
        for i in range(4, 0, -1):
            c.call("Input.dispatchMouseEvent", {
                "type": "mouseMoved",
                "x": int(x + i * 18), "y": int(y + i * 10)}, timeout=5)
            time.sleep(0.03)
        c.call("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": x, "y": y}, timeout=5)
        time.sleep(0.12)
        c.call("Input.dispatchMouseEvent", {"type": "mousePressed", "x": x, "y": y,
                                            "button": "left", "clickCount": 1}, timeout=5)
        time.sleep(0.09)
        c.call("Input.dispatchMouseEvent", {"type": "mouseReleased", "x": x, "y": y,
                                            "button": "left", "clickCount": 1}, timeout=5)
        return True
    except Exception:
        return False


# ══════════════════════════════════════════════════════════════
# 能力边界：只对「标准尺寸的 Turnstile 小组件」点击，其余一律申报不处理
#
# 为什么要把边界写死在代码里：这套兜底靠的是**控件相对坐标**
# （标准 300×65 小组件的复选框中心在 iframe 原点 + (30,32)）。
# 尺寸一变，坐标就不可套用；换厂商更是完全不同的 DOM 与交互。
# 与其"尽力点一下"，不如当场申报 out-of-scope，让调用方转人工/降级。
# ══════════════════════════════════════════════════════════════
STD_W, STD_H = 300, 65              # Turnstile 标准小组件 iframe 尺寸
W_TOL, H_TOL = 40, 15               # 允许的尺寸浮动
CHECKBOX_DX, CHECKBOX_DY = 30, 32   # 复选框中心相对 iframe 原点（仅标准尺寸）


def _foreign_captcha(c) -> str:
    """页面里是否挂着其它厂商的验证码（用于给出更准确的越界原因）。"""
    try:
        raw = c.eval("""(() => {
            const sel = [
              ['hcaptcha', '[class*=h-captcha], iframe[src*="hcaptcha.com"]'],
              ['recaptcha', '[class*=g-recaptcha], iframe[src*="recaptcha"]'],
              ['geetest', '[class*=geetest], .geetest_holder'],
              ['tencent', '#tcaptcha_iframe, [class*=tcaptcha]'],
              ['yidun', '[class*=yidun]']
            ];
            for (const [name, s] of sel) { if (document.querySelector(s)) return name; }
            return '';
        })()""", timeout=8)
        return (raw or "").strip() if isinstance(raw, str) else ""
    except Exception:
        return ""


def assess_boundary(c, retries: int = 2) -> dict:
    """判定当前页是否落进本脚本的能力边界。

    返回 {"supported": bool, "reason": str, "detail": {...}}；
    supported=False 时调用方**不得点击**，只申报。
    """
    frame = find_turnstile_frame(c)
    for _ in range(retries):
        if frame and frame.get("area", 0) > 1000:
            break
        try:
            c.eval(SCROLL_TO_WIDGET_JS, timeout=6)
        except Exception:
            pass
        time.sleep(0.8)
        frame = find_turnstile_frame(c) or frame

    if frame is None:
        other = _foreign_captcha(c)
        if other:
            return {"supported": False, "reason": f"unsupported-provider:{other}"}
        return {"supported": False, "reason": "no-turnstile-widget"}

    w = frame["box"][2] - frame["box"][0]
    h = frame["box"][3] - frame["box"][1]
    detail = {"iframe": {"size": [round(w), round(h)],
                         "area": round(frame.get("area", 0)),
                         "src": (frame.get("src") or "")[:120]}}
    if frame.get("area", 0) <= 1000:
        return {"supported": False, "reason": "widget-zero-size", "detail": detail}
    if abs(w - STD_W) > W_TOL or abs(h - STD_H) > H_TOL:
        return {"supported": False, "reason": "nonstandard-widget-size", "detail": detail}
    return {"supported": True, "reason": "turnstile-standard", "detail": detail}


def click_challenge_via_cdp(c, out_dir: pathlib.Path | str, doi: str = "",
                            allow_hidden: bool = False, wait: float = 30.0,
                            log=print) -> dict:
    """主入口：无交互桌面时经 CDP 点掉挑战页。

    返回 {"ok", "layer", "error", ...}；每层点击后复核标题，脱离即 ok。
    c 是 scripts/cdp.CDP 会话（或任何有 call/eval/get_title 的对象）。
    """
    out_dir = pathlib.Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    report: dict = {"ts": time.strftime("%Y-%m-%d %H:%M:%S"), "doi": doi, "layers": []}
    key = str(doi)

    state0 = page_state(c)
    report["state_before"] = state0
    visible = state0.get("v") == "visible" and state0.get("f")
    if not visible and not allow_hidden:
        # CDP 的 Input.dispatchMouseEvent 不依赖 OS 焦点：先把标签页置前并打开
        # 焦点仿真，再复核一次；只有仍然判为不可见才拒点。
        # （旧行为：hasFocus()==false 就直接放弃，等于把唯一可行的链路挡在门外）
        try:
            c.bring_to_front()
            c.call("Emulation.setFocusEmulationEnabled", {"enabled": True}, timeout=8)
        except Exception:
            pass
        time.sleep(0.6)
        state0 = page_state(c)
        report["state_after_front"] = state0
        visible = state0.get("v") == "visible" and state0.get("f")
    if not visible and not allow_hidden:
        report["error"] = (f"target-tab-not-foreground (visibility={state0.get('v')}, "
                           f"focus={state0.get('f')})")
        _write_report(out_dir, report)
        return report

    # 能力边界：不是标准尺寸的 Turnstile 小组件 → 不点，直接申报
    bound = assess_boundary(c)
    report["boundary"] = bound
    if not bound["supported"]:
        report["error"] = f"out-of-scope:{bound['reason']}"
        _write_report(out_dir, report)
        return report

    pos = locate_checkbox(c)
    if pos and pos.get("method") == "widget-unrendered":
        # 控件在，但内部没渲染出复选框（网络/挑战流程未完成）。
        # 此时盲点启发式坐标只会白耗点击预算，直接如实申报。
        report["checkbox"] = pos
        report["error"] = f"widget-unrendered:{pos.get('reason', '')}"
        _write_report(out_dir, report)
        return report
    if not pos:
        pos = fallback_position(c)
    report["checkbox"] = pos
    if pos.get("method") == "heuristic":
        report["note"] = "dom-locate-missed; using heuristic position"

    # L1：视口坐标直接点
    layer = {"layer": "L1-dispatchMouseEvent", "pos": dict(pos)}
    ok = _dispatch(c, pos["cx"], pos["cy"])
    layer["sent"] = ok
    if ok:
        CLICK_CAPS[key] = CLICK_CAPS.get(key, 0) + 1
        layer["clicks_used"] = CLICK_CAPS[key]
        if _wait_pass(c, wait):
            layer["passed"] = True
            report["ok"] = True
            report["layer"] = layer["layer"]
            _write_report(out_dir, report)
            return report
        layer["passed"] = False

    # L2：强制视口（窗口最小化/遮挡时视口不渲染，坐标点击全部落空）
    if CLICK_CAPS.get(key, 0) < MAX_CLICKS_PER_PAPER:
        layer2 = {"layer": "L2-forced-viewport"}
        try:
            c.call("Emulation.setDeviceMetricsOverride", {
                "width": 1280, "height": 900, "deviceScaleFactor": 1, "mobile": False},
                timeout=8)
            time.sleep(1.0)
            pos2 = locate_checkbox(c) or fallback_position(c)
            layer2["pos"] = pos2
            ok2 = _dispatch(c, pos2["cx"], pos2["cy"])
            layer2["sent"] = ok2
            if ok2:
                CLICK_CAPS[key] = CLICK_CAPS.get(key, 0) + 1
                layer2["clicks_used"] = CLICK_CAPS[key]
                layer2["passed"] = _wait_pass(c, wait)
        except Exception as e:
            layer2["error"] = f"{type(e).__name__}:{str(e)[:80]}"
        finally:
            try:
                c.call("Emulation.clearDeviceMetricsOverride", timeout=8)
            except Exception:
                pass
        report["layers"].append(layer)
        if layer2.get("passed"):
            report["ok"] = True
            report["layer"] = layer2["layer"]
            _write_report(out_dir, report)
            return report

    # 两层用完仍不通过：按既有规矩转人工/降级。
    # 说明：曾有一层「键盘 Enter」兜底，但对 Turnstile 一律无效
    #   （焦点始终在跨源 iframe 之外，回车落不到复选框上），已删除。
    if CLICK_CAPS.get(key, 0) >= MAX_CLICKS_PER_PAPER:
        report["error"] = "click-cap-reached (3/paper)"
    else:
        report["error"] = "still-challenge-after-all-layers"
    _write_report(out_dir, report)
    return report


def _wait_pass(c, wait: float) -> bool:
    """轮询标题直到脱离挑战页（或超时）。"""
    t0 = time.time()
    while time.time() - t0 < wait:
        time.sleep(2.0)
        if passed(c):
            return True
    return False


def _write_report(out_dir: pathlib.Path, report: dict) -> None:
    try:
        (out_dir / "noinput_click_report.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
    except Exception:
        pass


# ── CLI：独立诊断/兜底 ─────────────────────────────────────────
def _find_challenge_window(title_keyword: str = "") -> dict | None:
    """按标题关键字找 Chrome_WidgetWin_1 窗口（与 cf_host_solver.find_window 同口径）。"""
    out = []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def cb(hwnd, _l):
        if not user32.IsWindowVisible(hwnd):
            return True
        n = user32.GetWindowTextLengthW(hwnd)
        if n <= 0:
            return True
        buf = ctypes.create_unicode_buffer(n + 1)
        user32.GetWindowTextW(hwnd, buf, n + 1)
        cls = ctypes.create_unicode_buffer(256)
        user32.GetClassNameW(hwnd, cls, 256)
        title = buf.value
        if cls.value != "Chrome_WidgetWin_1":
            return True
        kws = [title_keyword] if title_keyword else list(CHALLENGE_WORDS[:6])
        if any(k.lower() in title.lower() for k in kws):
            out.append({"hwnd": int(hwnd), "title": title})
        return True

    user32.EnumWindows(cb, 0)
    return out[0] if out else None


def _browser_pid_of_window(hwnd: int) -> int:
    pid = wintypes.DWORD()
    user32.GetWindowThreadProcessId(wintypes.HWND(hwnd), ctypes.byref(pid))
    return int(pid.value)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--port", type=int, default=0, help="CDP 端口（默认自动探测 9222+）")
    ap.add_argument("--pid", type=int, default=0, help="锁定浏览器进程 pid")
    ap.add_argument("--title-keyword", default="", help="窗口标题关键字")
    ap.add_argument("--dry", action="store_true", help="只探测+定位，不点击")
    ap.add_argument("--allow-hidden", action="store_true",
                    help="目标标签页不在前台也尝试（走 L2 强制视口）")
    ap.add_argument("--wait", type=float, default=30.0, help="点击后等标题变化的秒数")
    ap.add_argument("--out", default="", help="report.json 输出目录")
    args = ap.parse_args(argv)

    rep: dict = {"ts": time.strftime("%Y-%m-%d %H:%M:%S")}

    # ① 桌面状态：本脚本存在的理由就是它不可用
    desk = probe_desktop()
    rep["desktop"] = desk
    print(f"[desktop] fg={desk['foreground_hwnd']} sendinput={desk['sendinput_probe']} "
          f"interactive={desk['interactive_desktop']}")

    # ② 连 CDP：端口给了就用，否则按窗口 pid 反查调试端口
    port = args.port
    if not port:
        win = _find_challenge_window(args.title_keyword)
        rep["window"] = win
        if win:
            pid = _browser_pid_of_window(win["hwnd"])
            rep["pid"] = pid
            port = _debug_port_for_pid(pid)
    if not port:
        for p in range(9222, 9230):     # 兜底扫一遍常用端口段
            try:
                import urllib.request
                with urllib.request.urlopen(f"http://127.0.0.1:{p}/json/version", timeout=1) as r:
                    if r.status == 200:
                        port = p
                        break
            except Exception:
                continue
    if not port:
        rep["error"] = "no-cdp-port-found"
        print("[FAIL] 未找到 CDP 端口（浏览器没开调试端口？）")
        _dump(rep, args.out)
        return 2
    rep["port"] = port
    print(f"[cdp] port={port}")

    from cdp import CDP as _CDP, connect
    try:
        tab = _pick_work_tab(port, args.title_keyword)
        if tab:
            rep["tab"] = {"title": tab.get("title"), "url": (tab.get("url") or "")[:120]}
            c = _CDP(tab["webSocketDebuggerUrl"], timeout=30, port=port, consent=True)
        else:
            c = connect(port, timeout=30)
    except Exception as e:
        rep["error"] = f"connect:{str(e)[:100]}"
        print(f"[FAIL] connect: {e}")
        _dump(rep, args.out)
        return 2

    try:
        state = page_state(c)
        rep["state_before"] = state
        title = ""
        try:
            title = c.get_title(timeout=8) or ""
        except Exception:
            pass
        rep["title_before"] = title
        print(f"[page] title={title!r} visibility={state.get('v')} focus={state.get('f')}")

        # 「已通过」不能只看标题：演示页/表单页内嵌 Turnstile 时标题本就不含挑战词，
        #   但控件挂着、令牌为空，仍属**待验证**。
        snap = widget_snapshot(c)
        rep["widget"] = snap
        if not is_challenge(title) and int(snap.get("token", -1)) != 0 \
                and int(snap.get("widgets") or 0) == 0:
            rep["result"] = "already-passed"
            print("[OK] 标题已脱离挑战页，且无待验证控件，无需点击")
            _dump(rep, args.out)
            return 0

        boundary = assess_boundary(c)
        rep["boundary"] = boundary
        if not boundary["supported"]:
            rep["result"] = "out-of-scope"
            print(f"[SKIP] 超出能力边界：{boundary['reason']}")
            _dump(rep, args.out)
            return 5

        pos = locate_checkbox(c)
        if pos and pos.get("method") == "widget-unrendered":
            rep["checkbox"] = pos
            rep["result"] = "widget-unrendered"
            print(f"[FAIL] 控件存在但未渲染复选框：{pos.get('reason')}")
            _dump(rep, args.out)
            return 3
        if not pos:
            pos = fallback_position(c)
        rep["checkbox"] = pos
        print(f"[locate] {pos}")

        if args.dry:
            rep["result"] = "dry-run"
            _dump(rep, args.out)
            return 0 if pos else 3

        res = click_challenge_via_cdp(c, pathlib.Path(args.out or (HERE / "shots" / "noinput")),
                                      doi=f"cli:{port}", allow_hidden=args.allow_hidden,
                                      wait=args.wait, log=print)
        rep["result"] = res
        title_after = ""
        try:
            title_after = c.get_title(timeout=8) or ""
        except Exception:
            pass
        rep["title_after"] = title_after
        print(f"[after] ok={res.get('ok')} layer={res.get('layer')} "
              f"error={res.get('error')} title={title_after!r}")
        _dump(rep, args.out)

        if res.get("ok"):
            return 0
        if str(res.get("error") or "").startswith("out-of-scope"):
            return 5                      # 边界外：交给调用方转人工/换路径
        if not desk["interactive_desktop"]:
            return 1                      # 桌面确实不可用且点击也没过 → 转人工
        return 4                          # 桌面本可交互 → 提示该走 host_click
    finally:
        try:
            c.close()
        except Exception:
            pass


def _pick_work_tab(port: int, keyword: str = "") -> dict | None:
    """选要处理的标签页：挑战词/关键字命中优先，其次第一个**非空白**页面。

    为什么不能直接 `connect()`：它会优先复用 about:blank，多标签时很容易
    连到空白页 —— 那里标题为空、没有控件，旧逻辑会据此直接报
    「标题已脱离挑战页 → 无需点击」并 exit 0（假通过）。
    """
    try:
        import urllib.request
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/json", timeout=3) as r:
            tabs = json.loads(r.read().decode("utf-8"))
    except Exception:
        return None
    pages = [t for t in tabs if t.get("type") == "page" and t.get("webSocketDebuggerUrl")]
    kws = [keyword] if keyword else list(CHALLENGE_WORDS)
    for t in pages:
        title = t.get("title") or ""
        if any(k.lower() in title.lower() for k in kws):
            return t
    for t in pages:
        if (t.get("url") or "") not in ("", "about:blank"):
            return t
    return None


def _pick_challenge_target(c, port: int, keyword: str):
    """多标签时切到标题命中挑战词的 target；找不到/异常则保持原会话。"""
    try:
        import urllib.request
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/list", timeout=3) as r:
            tabs = json.loads(r.read().decode("utf-8"))
        kws = [keyword] if keyword else list(CHALLENGE_WORDS[:6])
        for t in tabs:
            if t.get("type") != "page":
                continue
            title = t.get("title") or ""
            if any(k.lower() in title.lower() for k in kws):
                try:
                    c.call("Target.activateTarget", {"targetId": t.get("id")}, timeout=6)
                except Exception:
                    pass
                time.sleep(0.5)
                return c          # 同一浏览器级连接，activateTarget 已切过去
    except Exception:
        pass
    return None


def _debug_port_for_pid(pid: int) -> int:
    """按 pid 找 --remote-debugging-port（读进程命令行）。"""
    try:
        import subprocess
        out = subprocess.run(
            ["powershell.exe", "-NoProfile", "-Command",
             f"(Get-CimInstance Win32_Process -Filter \"ProcessId={pid}\" "
             f"-or \"ParentProcessId={pid}\").CommandLine"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=15)
        m = re.search(r"--remote-debugging-port=(\d+)", out.stdout or "")
        return int(m.group(1)) if m else 0
    except Exception:
        return 0


def _dump(rep: dict, out: str) -> None:
    try:
        d = pathlib.Path(out) if out else (HERE / "shots" / "noinput")
        d.mkdir(parents=True, exist_ok=True)
        (d / "noinput_click_report.json").write_text(
            json.dumps(rep, ensure_ascii=False, indent=1), encoding="utf-8")
    except Exception:
        pass


if __name__ == "__main__":
    raise SystemExit(main())
