"""
雨云（RainYun）积分中心「每日签到」

脚本流程：
  1. 登录：页面内 fetch /user/login，Cookie 由浏览器自己接收。
  2. 签到：完全走 UI（点「去签到」→ 选奖励 → 点 Cap.js 复选框），不靠协议直提判定结果。
  3. 结果判定：读页面弹窗文本（今日已签到 / 失败提示 / 弹窗消失），而不是监听 POST 响应。
     Cap.js v2 含 4 个 hashwx PoW + instrumentation 行为证明，纯 HTTP 伪造不可行。
  4. 等待：点完 Cap 后独立轮询 70×2 秒（默认），不受前面等待 widget 的时间挤占。
  5. 会话失效：打开积分页被踢回 /auth/login 时自动重新登录并重试。

环境变量：
  rainyun_account  账号密码：手机号#密码，多个用换行 / & / ; 分隔；也支持 RAINYUN_ACCOUNT。
  RAINYUN_COOKIE   Cookie 登录（浏览器 F12 复制整段）；多账号用 & 或换行，支持 _1、_2 ...
  RAINYUN_API_KEY  仅协议探测用（无法登录网页端时兜底），支持 _1、_2 ...
  RAINYUN_REWARD   point（默认，500积分）或 ticket（抽奖券×1）
  RAINYUN_HEADLESS 默认 1=无头；设 0 切回有头（有显示环境下通过率更高）
  RAINYUN_CAP_TIMEOUT 签到结果轮询上限秒数，默认 140（70 次 × 2 秒）
  RAINYUN_CHROME   自定义 Chrome 可执行文件路径
  RAINYUN_DELAY    启动随机延迟分钟上限，默认 0

退出码：0 成功/今日已签到；1 失败。
"""

import json
import os
import random
import re
import sys
import time
import requests

sys.stdout.reconfigure(encoding="utf-8")

API = "https://api.v2.rainyun.com"
APP = "https://app.rainyun.com"
ORIGIN = APP
ME_PATH = "/user/"
TASKS_PATH = "/user/reward/tasks"
EARN_URL = APP + "/account/reward/earn"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
DAILY = "每日签到"
CODE_OK = (0, 200, 201, 204)
CODE_LOGIN = (30002, 30038)

# 前端权限表兜底：直接访问 /account/reward/earn 会被路由守卫踢回 /dashboard
PERM_INIT_JS = r"""
(() => {
  try {
    const ab = [];
    for (const subject of ["Base","Panel","Auth","Guest","Account","Reward"]) {
      for (const action of ["read","manage","create","update","delete"]) ab.push({action, subject});
    }
    localStorage.setItem("panel-user", JSON.stringify({ability: ab}));
  } catch (e) {}
})();
"""

# ── 页面内工具：读取签到卡片、弹窗、积分、Cap 控件 ────────────────────────
IN_MODAL_TEXT = r"""() => {
  const m = document.querySelector('.daily-check-in') || document.querySelector('.modal.show');
  return m ? (m.innerText || '').replace(/\s+/g, ' ').trim() : '';
}"""

IN_CARD_STATE = r"""() => {
  const all = Array.prototype.slice.call(document.querySelectorAll('div,li,tr,section'));
  const cards = all.filter(function (e) {
    const t = e.textContent || '';
    return t.indexOf('每日签到') >= 0 && t.length < 260;
  });
  cards.sort(function (a, b) { return (a.textContent || '').length - (b.textContent || '').length; });
  const card = cards[0];
  if (!card) return { found: false };
  const txt = (card.textContent || '').replace(/\s+/g, ' ').trim();
  return {
    found: true, text: txt.slice(0, 120),
    done: /已完成|已领取|明天再来/.test(txt),
    badge: (function () {
      const c = Array.prototype.slice.call(card.querySelectorAll('span,a,button'));
      for (let i = 0; i < c.length; i++) {
        const t = (c[i].textContent || '').trim();
        if (t === '去签到' || t === '签到' || t === '领取奖励' || t === '立即签到') {
          const r = c[i].getBoundingClientRect();
          if (r.width > 5 && r.height > 5) return [r.left + r.width / 2, r.top + r.height / 2, t];
        }
      }
      return null;
    })(),
  };
}"""

IN_REWARD_OPTION = r"""(kind) => {
  const btns = Array.prototype.slice.call(document.querySelectorAll('.daily-check-in__reward'));
  const want = kind === 'ticket' ? /抽奖券/ : /积分/;
  const el = btns.filter(function (b) { return want.test(b.textContent || ''); })[0] || btns[0];
  if (!el) return null;
  const r = el.getBoundingClientRect();
  return [r.left + r.width / 2, r.top + r.height / 2];
}"""

IN_CAP_WIDGET_BOX = r"""() => {
  const w = document.querySelector('cap-widget');
  if (!w) return null;
  const r = w.getBoundingClientRect();
  if (r.width < 5 || r.height < 5) return null;
  return [r.left + r.width / 2, r.top + r.height / 2];
}"""

IN_POINTS = r"""() => {
  const t = document.body.innerText || '';
  const m = t.match(/积分[\s\S]{0,20}?([\d,]{2,})\s*分/);
  return m ? Number(m[1].replace(/,/g, '')) : null;
}"""

IN_PATH = r"""() => location.pathname + location.hash"""
IN_BODY_TEXT = r"""() => document.body.innerText || ''"""
REMOVE_BACKDROP = r"""() => {
  document.querySelectorAll('.modal-backdrop').forEach(function (e) { e.remove(); });
  document.body.classList.remove('modal-open');
}"""

LOGIN_JS = r"""async (a) => {
  const resp = await fetch('https://api.v2.rainyun.com/user/login', {
    method: 'POST', credentials: 'include',
    headers: {'content-type': 'application/json'},
    body: JSON.stringify({field: a.user, password: a.pass}),
  });
  let body = {};
  try { body = await resp.json(); } catch (e) {}
  let me = 0;
  try {
    const m = await fetch('https://api.v2.rainyun.com/user/', {credentials: 'include'});
    me = m.status;
  } catch (e) {}
  return {status: resp.status, code: body && body.code, message: body && body.message, me: me};
}"""

FETCH_JS = r"""async (a) => {
  const h = {'accept': 'application/json, text/plain, */*', 'RYS': String(Date.now() / 1000)};
  if (a.csrf) h['X-CSRF-Token'] = a.csrf;
  const opt = {method: a.method, credentials: 'include', headers: h};
  if (a.body !== null && a.body !== undefined) {
    h['content-type'] = 'application/json';
    opt.body = JSON.stringify(a.body);
  }
  const r = await fetch(a.url, opt);
  let d = null;
  try { d = await r.json(); } catch (e) {}
  return {status: r.status, data: d};
}"""

CSRF_JS = r"""() => {
  const c = (document.cookie.split('; ').filter(function (x) {
    return x.indexOf('X-CSRF-Token=') === 0;
  })[0] || '');
  return c ? c.split('=')[1] : '';
}"""


def log(*args):
    print(*args, flush=True)


def debug():
    v = (os.getenv("rainyun_debug") or os.getenv("RY_DEBUG") or "").strip().lower()
    return v in ("1", "true", "yes", "force")


def dbg(*args):
    if debug():
        log("[dbg]", *args)


def warn(*args):
    log("⚠️ ", *args)


def mask(s):
    """11 位手机号中间 4 位打码。"""
    s = str(s or "")
    return re.sub(r"^(\d{3})\d{4}(\d{4})$", r"\1****\2", s)


# ---------------------------------------------------------------- 账号装配
def parse_cookie(raw):
    jar = {}
    for part in (raw or "").split(";"):
        part = part.strip()
        if part and "=" in part:
            k, v = part.split("=", 1)
            jar[k.strip()] = v.strip()
    return jar


def load_list(base, require_eq):
    out, misses = [], 0
    for raw in [os.getenv(base, "")]:
        for p in re.split(r"[&\n\r]+", raw or ""):
            p = p.strip()
            if p and (not require_eq or "=" in p):
                out.append(p)
    for i in range(1, 100):
        raw = os.getenv(f"{base}_{i}", "")
        got = [p.strip() for p in re.split(r"[&\n\r]+", raw or "")
               if p.strip() and (not require_eq or "=" in p)]
        if got:
            misses = 0
            out.extend(got)
        else:
            misses += 1
            if misses >= 3:
                break
    seen, uniq = set(), []
    for e in out:
        if e not in seen:
            seen.add(e)
            uniq.append(e)
    return uniq


def parse_accounts(raw):
    """解析 rainyun_account：手机号#密码，多条用换行 / & / ; 分隔。"""
    out = []
    for line in re.split(r"[\n&;]+", raw or ""):
        line = line.strip()
        if not line:
            continue
        if "#" in line:
            user, pw = line.split("#", 1)
            user, pw = user.strip(), pw.strip()
        else:
            user, pw = line, ""
        if user and pw:
            out.append({"user": user, "pass": pw})
    return out


def load_accounts():
    out = []
    for key in ("rainyun_account", "RAINYUN_ACCOUNT"):
        out.extend(parse_accounts(os.getenv(key, "")))
    seen, uniq = set(), []
    for a in out:
        k = (a["user"], a["pass"])
        if k not in seen:
            seen.add(k)
            uniq.append(a)
    return uniq


def pick_accounts():
    accounts = load_accounts()
    if accounts:
        return [{"cookie": "", "api_key": "", "user": a["user"], "pass": a["pass"]}
                for a in accounts]
    cookies = load_list("RAINYUN_COOKIE", True)
    keys = load_list("RAINYUN_API_KEY", False)
    accts = []
    for i in range(max(len(cookies), len(keys))):
        accts.append({
            "cookie": cookies[i] if i < len(cookies) else "",
            "api_key": keys[i] if i < len(keys) else "",
            "user": "", "pass": "",
        })
    return accts


# ---------------------------------------------------------------- HTTP 层（仅 API Key 兜底）
class Api:
    def __init__(self, cookie="", api_key=""):
        self.cookie = cookie
        self.api_key = api_key
        self.session = requests.Session()
        self.session.headers.update({
            "User-Agent": UA, "Content-Type": "application/json",
            "Origin": APP, "Referer": EARN_URL,
        })
        if api_key:
            self.session.headers["X-Api-Key"] = api_key
        if cookie:
            self.session.cookies.update(parse_cookie(cookie))
        self.csrf = ""
        self.name = ""

    def ensure_csrf(self):
        if not self.cookie or self.csrf:
            return ""
        d, _ = self._call("GET", "/user/csrf")
        if isinstance(d, dict) and isinstance(d.get("data"), str):
            self.csrf = d["data"]
            return ""
        return f"取 CSRF 失败: {json.dumps(d, ensure_ascii=False)[:120]}"

    def _call(self, method, path, body=None):
        h = {}
        if self.cookie:
            h["RYS"] = "5aabb7f9538a0db57bb6c767c34810fd" + str(round(time.time(), 3))
            if self.csrf:
                h["X-CSRF-Token"] = self.csrf
        kw = {"headers": h, "timeout": 20}
        if body is not None:
            kw["params" if method == "GET" else "json"] = body
        r = self.session.request(method, API + path, **kw)
        try:
            return r.json(), r.status_code
        except ValueError:
            return {"code": -1, "message": f"HTTP {r.status_code} 非 JSON: {r.text[:120]}"}, r.status_code

    def profile(self):
        d, _ = self._call("GET", "/user/", {"no_cache": True})
        if isinstance(d, dict) and isinstance(d.get("data"), dict):
            u = d["data"]
            self.name = str(u.get("Name") or "")
            return u
        return None

    def tasks(self):
        d, _ = self._call("GET", TASKS_PATH)
        if isinstance(d, dict) and isinstance(d.get("data"), list):
            return d["data"]
        return None

    def daily_status(self):
        for t in self.tasks() or []:
            if isinstance(t, dict) and t.get("Name") == DAILY:
                return t
        return None

    def submit_daily(self, reward):
        return self._call("POST", TASKS_PATH, {"task_name": DAILY, "reward": reward})


# ---------------------------------------------------------------- 浏览器会话
def find_chrome():
    """优先使用用户指定路径，其次常见安装位置。"""
    cands = [
        os.getenv("RAINYUN_CHROME", ""), os.getenv("YZ_CHROME", ""),
        os.getenv("CHROME_PATH", ""), os.getenv("PUPPETEER_EXECUTABLE_PATH", ""),
        "/ql/scripts/chrome/chrome-headless-shell-linux64/chrome-headless-shell",
        "/usr/bin/google-chrome", "/usr/bin/google-chrome-stable",
        "/usr/bin/chromium", "/usr/bin/chromium-browser",
        "C:/Program Files/Google/Chrome/Application/chrome.exe",
        "C:/Program Files (x86)/Google/Chrome/Application/chrome.exe",
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    ]
    for c in cands:
        if c:
            try:
                if os.path.isfile(c):
                    return c
            except Exception:
                pass
    return ""


def launch_browser(headless=False, chrome_path="", cookie=""):
    from playwright.sync_api import sync_playwright

    launch_kw = {
        "headless": bool(headless),
        "args": ["--no-sandbox", "--disable-setuid-sandbox", "--disable-dev-shm-usage",
                 "--disable-gpu", "--disable-background-timer-throttling",
                 "--disable-blink-features=AutomationControlled",
                 "--window-size=1366,900", "--lang=zh-CN"],
    }
    bin_path = chrome_path or find_chrome()
    if bin_path:
        launch_kw["executable_path"] = bin_path

    pw = sync_playwright().start()
    try:
        if bin_path:
            browser = pw.chromium.launch(**launch_kw)
        else:
            try:
                browser = pw.chromium.launch(channel="chrome", **launch_kw)
            except Exception:
                browser = pw.chromium.launch(**launch_kw)
    except Exception:
        launch_kw.pop("executable_path", None)
        browser = pw.chromium.launch(**launch_kw)

    ctx = browser.new_context(viewport={"width": 1366, "height": 900},
                              locale="zh-CN", timezone_id="Asia/Shanghai",
                              user_agent=UA)
    ctx.add_init_script(PERM_INIT_JS)
    if cookie:
        for name, value in parse_cookie(cookie).items():
            try:
                ctx.add_cookies([{"name": name, "value": value, "domain": ".rainyun.com",
                                  "path": "/", "secure": True, "sameSite": "Lax"}])
            except Exception:
                pass
    page = ctx.new_page()
    return {"pw": pw, "browser": browser, "ctx": ctx, "page": page}


def close_browser(session):
    if not session:
        return
    for key in ("ctx", "browser"):
        try:
            obj = session.get(key)
            if obj:
                obj.close()
        except Exception:
            pass
    try:
        session["pw"].stop()
    except Exception:
        pass


def browser_login(session, user, password):
    """页面内 fetch /user/login，让浏览器接收 Cookie，最多重试 3 次。"""
    page = session["page"]
    for i in range(1, 4):
        try:
            page.goto(ORIGIN + "/", wait_until="domcontentloaded", timeout=60000)
            page.wait_for_timeout(1200)
            r = page.evaluate(LOGIN_JS, {"user": user, "pass": password})
            dbg("页面内登录:", json.dumps(r, ensure_ascii=False))
            if str(r.get("code")) == "200" and str(r.get("me")) == "200":
                log("登录成功 " + mask(user))
                return True
            if str(r.get("code")) == "10004":
                warn("登录触发人机验证（IP 风控），稍后重试")
            page.wait_for_timeout(8000 + i * 4000)
        except Exception as e:
            dbg("登录异常:", e)
            page.wait_for_timeout(5000)
    return False


def page_call(session, method, path, body=None):
    """同一浏览器会话内调 API，自动带 Cookie / CSRF / RYS。"""
    page = session["page"]
    try:
        csrf = page.evaluate(CSRF_JS)
    except Exception:
        csrf = ""
    r = page.evaluate(FETCH_JS, {
        "method": method, "url": API + path, "body": body, "csrf": csrf,
    })
    data = r.get("data")
    if not isinstance(data, dict):
        data = {"code": -1, "message": f"HTTP {r.get('status')} 非 JSON"}
    return data, r.get("status")


def api_me(session):
    d, _ = page_call(session, "GET", "/user/")
    u = d.get("data")
    return u if isinstance(u, dict) else None


def api_tasks(session):
    d, _ = page_call(session, "GET", TASKS_PATH)
    return d.get("data") if isinstance(d.get("data"), list) else None


def daily_status(session):
    for t in api_tasks(session) or []:
        if isinstance(t, dict) and t.get("Name") == DAILY:
            return t
    return None


def in_page_points(page):
    try:
        return page.evaluate(IN_POINTS)
    except Exception:
        return None


# ---------------------------------------------------------------- 签到 UI
def browser_signin(session, reward, cap_timeout, acc=None):
    """点「去签到」→ 选奖励 → 点 Cap.js 复选框 → 读弹窗判定结果。

    返回 {"ok":bool, "already":bool, "msg":str, "points":..., "cap_token":str, "submit_bodies":list}
    """
    page = session["page"]
    submit_bodies = []

    def on_req(req):
        try:
            if req.method == "POST" and re.search(r"api\.v2\.rainyun\.com/user/reward/tasks", req.url):
                submit_bodies.append(str(req.post_data or ""))
        except Exception:
            pass

    page.on("request", on_req)
    try:
        # 打开积分页：最多 3 次，被踢回登录页则重登
        on_reward = False
        for i in range(3):
            try:
                page.goto(EARN_URL, wait_until="networkidle", timeout=60000)
            except Exception as e:
                dbg("打开积分页异常:", e)
            page.wait_for_timeout(5000 + i * 2000)
            pth = page.evaluate(IN_PATH)
            dbg("积分页路径:", pth)
            if "/auth/login" in str(pth):
                warn("打开积分页被踢回登录页，重新登录")
                if acc and acc.get("user") and acc.get("pass"):
                    if not browser_login(session, acc["user"], acc["pass"]):
                        return {"ok": False, "msg": "会话失效且重登失败"}
                elif acc and acc.get("cookie"):
                    # Cookie 账号：重建会话重新注入
                    return {"ok": False, "msg": "会话失效，Cookie 可能已过期"}
                continue
            body = page.evaluate(IN_BODY_TEXT)
            on_reward = ("/reward" in str(pth)) or (DAILY in str(body))
            if on_reward:
                break
        if not on_reward:
            return {"ok": False, "msg": "积分页打不开"}

        # 清掉可能挡住点击的遮罩
        try:
            page.evaluate(REMOVE_BACKDROP)
        except Exception:
            pass
        page.wait_for_timeout(600)

        # 签到卡片状态
        st = page.evaluate(IN_CARD_STATE) or {}
        dbg("签到卡片:", json.dumps(st, ensure_ascii=False))
        if not st.get("found"):
            return {"ok": False, "msg": "页面上找不到「每日签到」卡片", "points": in_page_points(page)}
        if st.get("done"):
            return {"ok": True, "already": True, "msg": str(st.get("text") or ""),
                    "points": in_page_points(page)}
        badge = st.get("badge")
        if not badge:
            return {"ok": False, "msg": "卡片存在但无可点按钮：" + str(st.get("text") or "")[:60],
                    "points": in_page_points(page)}

        dbg("点击「" + str(badge[2]) + "」")
        page.mouse.click(badge[0], badge[1])
        page.wait_for_timeout(3500)

        # 奖励选项（按文本匹配，不按固定下标）
        opt = page.evaluate(IN_REWARD_OPTION, reward)
        if not opt:
            modal = page.evaluate(IN_MODAL_TEXT)
            return {"ok": False, "msg": "未出现奖励选择弹窗：" + str(modal)[:60],
                    "points": in_page_points(page)}
        log("    选择奖励：" + ("抽奖券 ×1" if reward == "ticket" else "500 积分"))
        page.mouse.click(opt[0], opt[1])
        page.wait_for_timeout(2500)

        # Cap.js：等 widget 出现后点它的中心
        clicked = False
        for _ in range(14):
            box = page.evaluate(IN_CAP_WIDGET_BOX)
            if box:
                dbg("点击 cap-widget " + str([round(x) for x in box]))
                page.mouse.click(box[0], box[1])
                clicked = True
                break
            page.wait_for_timeout(700)
        if clicked:
            log("    已触发人机验证（Cap.js：4×hashwx + 指纹采集）")
        else:
            dbg("未出现 cap-widget（可能免交互直接提交）")

        # 独立轮询弹窗：默认最多 70 次 × 2 秒
        polls = max(1, min(70, cap_timeout // 2))
        cap_token = ""
        for b in submit_bodies:
            try:
                m = re.search(r'"cap_token"\s*:\s*"([^"]+)"', b)
                if m:
                    cap_token = m.group(1)
                    break
            except Exception:
                pass

        last = ""
        for i in range(polls):
            page.wait_for_timeout(2000)
            try:
                modal = page.evaluate(IN_MODAL_TEXT) or ""
            except Exception:
                modal = ""
            if modal and modal != last:
                dbg("弹窗:", str(modal)[:90])
                last = modal
            if re.search(r"今日已签到|已领取|明天再来", modal):
                return {"ok": True, "msg": modal, "already": False,
                        "points": in_page_points(page), "cap_token": cap_token,
                        "submit_bodies": submit_bodies}
            if re.search(r"失败|出错|错误|异常|请重试|过于频繁", modal):
                return {"ok": False, "msg": "UI 提示：" + str(modal)[:60],
                        "points": in_page_points(page), "cap_token": cap_token,
                        "submit_bodies": submit_bodies}
            if not modal and i > 3:
                return {"ok": True, "msg": "", "already": False,
                        "points": in_page_points(page), "cap_token": cap_token,
                        "submit_bodies": submit_bodies}
        return {"ok": False, "msg": "等待签到结果超时", "points": in_page_points(page),
                "cap_token": cap_token, "submit_bodies": submit_bodies}
    except Exception as e:
        return {"ok": False, "msg": f"浏览器流程异常: {e.__class__.__name__}: {e}"}
    finally:
        try:
            page.off("request", on_req)
        except Exception:
            pass


# ---------------------------------------------------------------- 单账号
def run_account(idx, acct, reward, headless, cap_timeout, chrome_path):
    use_account = bool(acct.get("user") and acct.get("pass"))
    use_cookie = bool(acct.get("cookie"))
    if use_account:
        label = f"账号{idx} {mask(acct['user'])}"
    elif use_cookie:
        label = f"账号{idx} cookie"
    else:
        label = f"账号{idx} api-key"
    log("━━━ " + label + " ━━━")

    session = None
    api = None
    try:
        # 网页端会话：账密登录 / Cookie 注入
        if use_account or use_cookie:
            session = launch_browser(headless, chrome_path, acct.get("cookie", ""))
            if use_account:
                if not browser_login(session, acct["user"], acct["pass"]):
                    return "登录失败"
            me = api_me(session)
            if not me:
                return "取用户信息失败"
            before = int(me.get("Points") or 0)
            log(f"  用户：{me.get('Name') or ''}，ID：{me.get('ID') or ''}，积分：{before}")
            tasks = api_tasks(session)
        else:
            # 无网页端会话：API Key 只能协议探测
            api = Api(acct.get("api_key", ""))
            u = api.profile()
            if not u:
                return "取用户信息失败"
            before = int(u.get("Points") or 0)
            log(f"  用户：{u.get('Name') or ''}，积分：{before}")
            tasks = api.tasks()

        task = None
        for t in tasks or []:
            if isinstance(t, dict) and (t.get("Name") == DAILY or t.get("TaskName") == DAILY):
                task = t
                break
        if task is None:
            for t in tasks or []:
                if isinstance(t, dict) and DAILY in str(t.get("Name") or t.get("TaskName") or ""):
                    task = t
                    break
        if task is None:
            return "未找到每日签到任务"

        force = debug() and (os.getenv("rainyun_debug") or "").strip().lower() == "force"
        if str(task.get("Status")) == "2" and not force:
            return "今日已签到"

        if session is None:
            # API Key 兜底：协议直提（站点基本必弹 10004）
            err = api.ensure_csrf()
            if err:
                warn(err)
            d, _ = api.submit_daily(reward)
            code = d.get("code") if isinstance(d, dict) else None
            log("  直提返回:", json.dumps(d, ensure_ascii=False)[:200])
            if code in CODE_OK:
                time.sleep(2)
                t2 = api.daily_status() or {}
                return "签到成功" if str(t2.get("Status")) == "2" else "提交成功但状态未变"
            if code in CODE_LOGIN:
                return "登录失效"
            return "签到失败: " + json.dumps(d, ensure_ascii=False)[:200]

        # 直接走 UI 签到
        log("进入签到流程（Cap.js 人机验证）")
        r = browser_signin(session, reward, cap_timeout, acct if use_account else None)
        dbg("UI 结果:", json.dumps({k: r.get(k) for k in ("ok", "already", "points", "msg")},
                                   ensure_ascii=False))
        if r.get("submit_bodies"):
            dbg("提交体:", str(r["submit_bodies"][0])[:240])

        # 回读确认（同一浏览器会话）
        time.sleep(2)
        me2 = api_me(session) or {}
        after = int(me2.get("Points") or before)
        t2 = daily_status(session) or {}
        st2 = str(t2.get("Status"))
        gained = after - before

        if r.get("already"):
            return f"今日已签到（页面确认），当前积分：{after}"
        if st2 == "2" or gained > 0:
            plus = f"（+{gained}分）" if gained > 0 else ""
            return f"签到成功{plus}，当前积分：{after}"
        if not r.get("ok"):
            return r.get("msg") or "签到未完成"
        return f"UI 已完成，积分未变化（可能选了抽奖券），当前积分：{after}"
    finally:
        close_browser(session)


def main():
    reward = (os.getenv("RAINYUN_REWARD") or "point").strip().lower()
    if reward not in ("point", "ticket"):
        reward = "point"
    headless = (os.getenv("RAINYUN_HEADLESS") or "1").strip() != "0"
    cap_timeout = int(os.getenv("RAINYUN_CAP_TIMEOUT") or "140")
    chrome_path = (os.getenv("RAINYUN_CHROME") or "").strip()

    delay = os.getenv("RAINYUN_DELAY", "0").strip()
    if delay.isdigit() and int(delay) > 0:
        sec = random.randint(0, int(delay) * 60)
        log(f"随机延迟 {sec // 60} 分 {sec % 60} 秒...")
        time.sleep(sec)

    accts = pick_accounts()
    if not accts:
        log("未配置 rainyun_account / RAINYUN_COOKIE / RAINYUN_API_KEY")
        return 1

    n_account = sum(1 for a in accts if a.get("user") and a.get("pass"))
    log(f"共 {len(accts)} 个账号（账密 {n_account}），奖励选择: {reward}，headless={headless}")
    results, ok_all = [], True
    for i, acct in enumerate(accts, 1):
        try:
            msg = run_account(i, acct, reward, headless, cap_timeout, chrome_path)
        except Exception as e:
            msg = f"执行异常: {e.__class__.__name__}: {e}"
        if "失败" in msg or "异常" in msg or "失效" in msg or "超时" in msg:
            ok_all = False
        results.append(f"账号{i}：{msg}")
        log(f"  结果：{msg}\n")
        if i < len(accts):
            time.sleep(random.randint(3, 12))

    log("\n".join(results))
    return 0 if ok_all else 1


if __name__ == "__main__":
    sys.exit(main())
