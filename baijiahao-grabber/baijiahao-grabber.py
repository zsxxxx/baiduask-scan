#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
百家号「咨询抢单」自动刷新 + 自动抢题 —— 一键运行版（单文件）

双击 一键运行.bat 即可；或命令行：python baijiahao-grabber.py

工作流程：
  1. 自动找到 Chrome / Edge，用独立配置目录 + 调试端口启动
  2. 打开百家号，等待你登录并进入「咨询中心 → 咨询抢单」
  3. 自动把控制面板 + 自动刷新/抢单逻辑注入页面并开始运行
  4. Ctrl+C 退出（面板逻辑留在页面里，仍可用热键控制）

无需安装 Tampermonkey；只需 pip install playwright。
"""

import argparse
import json
import os
import re
import subprocess
import sys
import time
import threading
import urllib.request
from datetime import datetime

# ============================================================
#  版本号规则：V-0.0.1 为初始化版本，之后每次提交 +0.0.1
#  发布新版本请用同目录的 发布新版本.py，它会同步更新此处并打 git tag。
# ============================================================
VERSION = "0.0.32"

# 让日志实时输出，避免被缓冲导致「看起来卡住」
try:
    sys.stdout.reconfigure(line_buffering=True)
except Exception:
    pass

# 让本进程 DPI 感知，GetSystemMetrics 返回物理像素（如 1366×768），
# 否则 Windows 会做 DPI 虚拟化，Chrome 只拿到逻辑尺寸（1280×720），右侧留白。
try:
    import ctypes as _ctypes
    try:
        _ctypes.windll.shcore.SetProcessDpiAwareness(2)  # PER_MONITOR_AWARE
    except Exception:
        try:
            _ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass
except Exception:
    pass

# 清除 HTTP 代理：CDP 是本机连接，若环境设置了代理会被劫持导致连接失败/502。
# 必须在导入 playwright 之前清除，且同时清大小写两种形式。
for _k in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY",
           "http_proxy", "https_proxy", "all_proxy"):
    os.environ.pop(_k, None)

try:
    from playwright.sync_api import sync_playwright
except ImportError:
    sys.exit("缺少依赖，请先执行：pip install playwright（或双击 一键运行.bat 自动安装）")

# 验证码处理模块（旋转验证码自动转正）；依赖 opencv/pillow/numpy。
# 缺失时先自动 pip 安装再重试，避免"用错 Python 导致功能静默失效"。
def _ensure_captcha_deps():
    """缺 opencv/numpy/pillow 时自动安装（用当前解释器），返回是否可用。"""
    missing = []
    for mod in ("cv2", "numpy", "PIL"):
        try:
            __import__(mod)
        except Exception:
            missing.append(mod)
    if not missing:
        return True
    print(f"[自动修复] 验证码依赖缺失：{', '.join(missing)}，正在自动安装…", flush=True)
    pkg = {"cv2": "opencv-python-headless", "numpy": "numpy", "PIL": "pillow"}
    try:
        r = subprocess.run(
            [sys.executable, "-m", "pip", "install",
             *sorted(set(pkg[m] for m in missing)), "--disable-pip-version-check"],
            capture_output=True, text=True, timeout=300)
        if r.returncode != 0:
            print(f"[自动修复] pip 安装失败：{(r.stderr or r.stdout)[-300:]}", flush=True)
            return False
        print("[自动修复] 依赖安装完成", flush=True)
        return True
    except Exception as e:
        print(f"[自动修复] 安装异常：{str(e)[:120]}", flush=True)
        return False

captcha_solver = None
try:
    import captcha_solver
except Exception as _ce:
    # 缺依赖 → 自动装 → 重载模块
    if _ensure_captcha_deps():
        try:
            import importlib
            captcha_solver = importlib.import_module("captcha_solver")
            print("[自动修复] 验证码模块已恢复可用", flush=True)
        except Exception as _ce2:
            captcha_solver = None
            print(f"[警告] 安装依赖后仍无法加载验证码模块：{_ce2}", flush=True)
    else:
        print("[警告] 验证码模块不可用，旋转验证码将不会被自动处理！", flush=True)
        print("[警告] 请手动执行：python -m pip install opencv-python-headless pillow numpy", flush=True)

# 红线过滤器 + 自动答题引擎（缺失时降级：不抢红线题、不自动答题）
try:
    import redline_filter
except Exception:
    redline_filter = None
try:
    import auto_reply
except Exception:
    auto_reply = None

# 注入到前端 JS 的红线关键词（用于抢单前拦截题目卡片）
def _build_redline_keywords():
    kws = set()
    if redline_filter and hasattr(redline_filter, "KEYWORDS"):
        for words in redline_filter.KEYWORDS.values():
            for w in words:
                w = str(w).strip()
                if w and not w.startswith("-"):
                    kws.add(w)
    # 兜底关键词（模块缺失时仍拦截最核心的红线）
    for w in ["杀人", "赌博", "诈骗", "自杀", "色情", "卖淫", "贩毒", "买枪", "爆炸物", "台独", "法轮功"]:
        kws.add(w)
    return sorted(kws)

REDLINE_KEYWORDS = _build_redline_keywords()


# ============================================================
#  注入页面的完整前端逻辑（原油猴脚本已合并进这里）
# ============================================================
JS_CORE = r"""
(() => {
  if (window.__BJH_GRABBER_RUNNING__) return;
  window.__BJH_GRABBER_RUNNING__ = true;

  // 配置由 Python 启动时注入；用户在面板上的改动存到 localStorage，
  // 这样 iframe 刷新导致脚本重新注入后，勾选状态不会被重置回默认值。
  const CFG_KEY = '__BJH_GRABBER_CFG__';
  // V-0.0.7 反爬：v3 存过被激进刷新的间隔（100~2000ms，1 秒刷好几次），
  // 这是触发平台反爬封禁的直接原因。升级到 v4 丢弃旧间隔，强制重建为反爬安全值。
  // V-0.0.32：用户明确要求可自行调小间隔（知情同意封号风险）→ 升 v5 丢弃被旧下限
  //   夹成 5000 的间隔值，重建为默认 5000~9000；下限本身降到 1000（防0值卡死底线）。
  const CFG_VER = 5;
  let saved = {};
  try { saved = JSON.parse(localStorage.getItem(CFG_KEY) || '{}') || {}; } catch (e) {}
  if (saved._v !== CFG_VER) {
    // 旧版配置：丢弃其中被钳制过的激进刷新间隔（改回反爬默认值），
    // 但保留用户勾选偏好（enabled/autoGrab/sound/voice），避免"勾选又被取消"。
    const kept = {};
    ['enabled', 'autoGrab', 'sound', 'voice'].forEach(k => { if (k in saved) kept[k] = saved[k]; });
    saved = kept;
    try { localStorage.setItem(CFG_KEY, JSON.stringify(Object.assign({_v: CFG_VER}, saved))); } catch (e) {}
  }
  const cfg = Object.assign({
    enabled: true,
    // V-0.0.7 反爬：默认间隔增大（原 100~2000ms 1 秒刷多次 → 触发封禁）。
    refreshMinMs: 5000,
    refreshMaxMs: 9000,
    // ★ 反爬节流策略（V-0.0.7 建立，V-0.0.32 按用户要求放宽下限）
    // ① antiCrawlEnabled：总开关；开启后下面策略全部生效
    // ② refreshFloorMs：刷新间隔硬下限——V-0.0.32 由 5000 降到 1000ms。
    //    V-0.0.32 用户明确选择"放开到可改更小"并知情同意封号风险，
    //    故只保留 1000ms 防 0 值卡死底线，其余大小由用户自行决定；
    //    默认间隔仍是 5000~9000（不主动填就不会跑高频）。
    // ③ restEveryN：每刷 N 次进入一次长休息
    // ④ restMinMs/restMaxMs：长休息随机区间（默认 2~5 分钟）
    // ⑤ pauseMinMs/pauseMaxMs：每次刷新后的随机停顿（秒级，叠加在间隔上）
    antiCrawlEnabled: true,
    refreshFloorMs: 1000,   // V-0.0.32：5000→1000（用户知情同意后放开）
    restEveryN: 10,
    restMinMs: 120000,
    restMaxMs: 300000,
    pauseMinMs: 1000,
    pauseMaxMs: 4000,
    restVoiceText: '已进入反爬保护休息，几分钟后自动恢复抢单，请稍候。',
    resumeVoiceText: '休息结束，已恢复自动抢单。',
    // ★ V-0.0.9 自适应降速（识别异常 → 分级降速 → 平滑恢复，防封禁）
    // adaptiveEnabled：总开关，开启后异常信号会按等级拉大刷新间隔/停顿。
    // degradeLevelMs：每升一级，在基础间隔上额外叠加的毫秒数（L1/L2/L3）。
    //   实际间隔 = 基础间隔(5~9s) + 每次停顿(1~4s) + 当前等级额外延迟。
    // recoverAfterN：连续 N 次"干净刷新"没有新异常信号 → 自动降一级（平滑恢复）。
    // signalCooldownMs：同类异常信号的冷却，避免一次异常被反复计数打满等级。
    // riskEscalateTo：Python 上报的强风控词（封禁/访问频繁）直接跳到该等级。
    adaptiveEnabled: true,
    degradeLevelMs: [0, 4000, 9000, 18000],
    recoverAfterN: 8,
    signalCooldownMs: 60000,
    riskEscalateTo: 3,
    // 空状态低频探测：默认关闭（用户要求一直刷新抢单，不降频）。
    // 如需恢复降频避免风控，可把 probeEnabled 设为 true。
    probeEnabled: false,
    probeMinMs: 20000,
    probeMaxMs: 35000,
    probeAfterMs: 60000,
    autoGrab: true,
    // V-0.0.55 抢单提速：扫描 250→160ms、点击延迟 100→30ms、冷却 1200→600ms。
    // 秒杀场景下这三项直接决定"发现单到点下去"的端到端延迟，压缩后抢单命中率更高。
    grabScanMs: 160,
    grabDelayMs: 30,
    postGrabCooldownMs: 600,
    sound: true,
    // 语音播报（浏览器 Web Speech API，无需额外依赖）
    // 两类提醒：①抢到新单 ②会话里有人发消息但一直没回复
    // 节奏：每 announceGapMs（10 秒）播一次，连续播 announceDurationMs（1 分钟）后自动停；
    // 期间检测到"已处理"（已回复/人工介入）立即停止。
    voice: true,
    // 播报文案（基础句，程序会在前面自动加账号类型前缀，如「教育账号」「情感账号」）
    announceText: '抢到新订单，请及时处理。',
    announceMsgText: '有未回复消息，请及时处理。',
    // 账号类型（'教育' / '情感'），由 Python 按账号注入；空串则不播前缀
    accountType: '',
    announceGapMs: 10000,
    announceDurationMs: 60000,
    refreshKeywords: ['刷新'],
    grabKeywords: ['立即抢单', '马上抢单', '抢单', '立即抢', '马上抢', '抢题', '接单', '领取题目', '领取'],
    excludeKeywords: ['抢光', '已抢', '刷新', '重置', '规则', '说明', '次数', '咨询抢单', '咨询抢答', '咨询中心'],
    maxTextLen: 24,
    redlineKeywords: [],
    // 历史抢单优先策略：{ '数学·解答题': 成功次数, ... }，由 Python 从 profile 的
    // grab_types.json 注入。只调整候选点击顺序，绝不过滤任何候选，避免漏单。
    typePriority: {}
  }, __CONFIG__, saved);
  // 刷新间隔的优先级（V-0.0.52）：
  //   ① 命令行显式指定（--interval-min/--interval-max）→ 最高，程序说了算
  //   ② 面板上次填写值（localStorage）→ 次之，用户明确要求"填多少显示多少"
  //   ③ 程序内置默认值 4000~8000ms → 兜底
  // 之前只有 ②③，且 ② 会静默覆盖程序的命令行默认值，用户看到"程序填的是 4000~8000
  // 却跑得飞快"却找不到原因——现在 ① 可显式覆盖，启动日志也会打印实际生效值。
  if (__CONFIG__ && __CONFIG__.intervalExplicit) {
    cfg.refreshMinMs = __CONFIG__.refreshMinMs;
    cfg.refreshMaxMs = __CONFIG__.refreshMaxMs;
  }
  // ★ V-0.0.7 反爬硬下限：教育账号曾因 100~2000ms 高频刷新被封禁一天。
  // 开启反爬后，无论配置来自命令行/面板/默认，实际刷新间隔不得低于 refreshFloorMs，
  // 且面板填写值超限时自动回弹到下限（面板 UI 同步显示实际值，避免"填多少跑更快"错觉）。
  // 抽成函数：初始化、面板 syncCfg、顶层 setCfg 三条路径都要钳制，
  // 否则用户/旧配置填了小间隔会从面板路径绕过硬下限重新触发封禁。
  function clampAntiCrawl() {
    if (!cfg.antiCrawlEnabled) return false;
    const floor = Math.max(1000, Number(cfg.refreshFloorMs) || 1000);  // V-0.0.32: 兜底 5000→1000
    const oldMin = Number(cfg.refreshMinMs), oldMax = Number(cfg.refreshMaxMs);
    if (oldMin < floor) cfg.refreshMinMs = floor;
    if (oldMax < floor) cfg.refreshMaxMs = floor;
    return (cfg.refreshMinMs !== oldMin || cfg.refreshMaxMs !== oldMax);
  }
  clampAntiCrawl();
  // 暴露给 Python（启动时打印实际生效间隔 / 诊断用）
  window.__BJH_CFG__ = cfg;

  const norm = (s) => (s || '').replace(/\s+/g, ' ').trim();

  function isVisible(el) {
    if (!el || el.nodeType !== 1) return false;
    const r = el.getBoundingClientRect();
    if (r.width < 1 || r.height < 1) return false;
    const st = getComputedStyle(el);
    return st.display !== 'none' && st.visibility !== 'hidden' && parseFloat(st.opacity || '1') > 0.05;
  }

  function elementsByText(keywords, exclude, maxLen) {
    const found = [];
    const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT, {
      acceptNode(node) {
        // 关键：排除抢单助手面板自身，避免把面板里的“立即抢单”按钮、
        // 标题“抢单助手”以及日志“已点击抢单”误识别为页面抢单按钮而自点击
        const pe = node.parentElement;
        if (pe && pe.closest && pe.closest('#bjh-grabber-panel')) return NodeFilter.FILTER_REJECT;
        const t = norm(node.nodeValue);
        if (!t || (maxLen && t.length > maxLen)) return NodeFilter.FILTER_REJECT;
        if (!keywords.some(k => t.indexOf(k) !== -1)) return NodeFilter.FILTER_REJECT;
        if ((exclude || []).some(x => t.indexOf(x) !== -1)) return NodeFilter.FILTER_REJECT;
        return NodeFilter.FILTER_ACCEPT;
      }
    });
    let node;
    while ((node = walker.nextNode())) {
      let el = node.parentElement;
      if (!el) continue;
      let cur = el;
      for (let i = 0; i < 4 && cur && cur !== document.body; i++) {
        if (cur.matches('button,a,[role="button"],[class*="btn"],[class*="Btn"],[class*="button"]')) {
          el = cur; break;
        }
        cur = cur.parentElement;
      }
      if (isVisible(el)) found.push(el);
    }
    const unique = Array.from(new Set(found)).filter(el => {
      // 二次防御：任何落在助手面板内的元素都不参与刷新/抢单
      return !(el.closest && el.closest('#bjh-grabber-panel'));
    });
    return unique.filter(el => !unique.some(o => o !== el && el.contains(o)));
  }

  function findRefreshButton() {
    const els = elementsByText(cfg.refreshKeywords, [], 12);
    return els.find(el => norm(el.textContent).length <= 12) || els[0] || null;
  }
  // 付费试卷/文档卡片不是咨询抢单订单：百度知道里这类卡片常带「去抢单」按钮
  // （意思是抢购文档），点开会新开"下载内容"标签而不是咨询会话页。
  // 用户实测误判：卡片「天津市红桥区...期末地理考试卷子 ￥1.01 74问币 去抢单」
  // 被当成抢到单并触发语音播报。必须在卡片文字层面排除。
  const PAID_DOC_RE = /(￥|¥|问币|金币|付费|购买|下载|试卷|卷子|题库|文档|\d+\s*元)/;
  let lastPaidSkipLogAt = 0;
  function isPaidDocument(el) {
    try { return PAID_DOC_RE.test(cardText(el) || ''); } catch (e) { return false; }
  }
  function findGrabButtons() {
    const list = elementsByText(cfg.grabKeywords, cfg.excludeKeywords, cfg.maxTextLen).filter(el => {
      const t = norm(el.textContent);
      if (!t || t.length > cfg.maxTextLen) return false;
      if (cfg.refreshKeywords.some(k => t.indexOf(k) !== -1)) return false;
      // 排除页面标题/面包屑等非操作元素：
      // 抢单 iframe 顶部有 <span class="header-title">咨询抢单</span>，
      // 它含"抢单"字样但只是标题，绝不能被当成抢单按钮点击。
      if (el.closest && el.closest('.header-title, .container-title, h1, h2, h3, [class*="header-title"], [class*="page-title"]')) return false;
      if (t === '咨询抢单' || t === '咨询抢答' || t === '咨询中心') return false;
      // 付费试卷/文档卡片：点开是下载页，不是咨询单，绝不能计为抢到、更不能播报
      if (isPaidDocument(el)) {
        if (Date.now() - lastPaidSkipLogAt > 30000) {
          lastPaidSkipLogAt = Date.now();
          log('⏭ 跳过付费试卷/文档卡片（不是咨询订单，不会语音播报）', 'idle');
        }
        return false;
      }
      // V-0.0.56：elementsByText 内部已对每个候选调用 isVisible 过滤，
      // 这里无需再查一次（getBoundingClientRect + getComputedStyle 会强制 reflow）。
      return true;
    });
    // 优先策略：历史确认成功率高的题型排前面（只调顺序，不过滤任何候选）。
    // Array.prototype.sort 在现代内核稳定，同分候选维持原 DOM 顺序。
    if (list.length > 1) {
      list.sort((a, b) => {
        const ca = cachedClassify(a), cb = cachedClassify(b);
        return priorityScore(cb.subject, cb.qtype) - priorityScore(ca.subject, ca.qtype);
      });
    }
    return list;
  }
  // 取抢单按钮所在"题目卡片"的文字，用于红线检测。
  // 逐级向上找包含足够文字的容器（卡片通常带 class 含 card/item/task/list 等）。
  // V-0.0.55 性能：cardText 在一次扫描里被 isPaidDocument / hitRedline /
  // cachedClassify / featuresOf 重复调用，每次都向上遍历 6 层 DOM + 读 innerText
  // （innerText 会触发 reflow，是最贵的操作之一）。用 WeakMap 按元素缓存，
  // 同一 DOM 节点只算一次；节点被页面销毁后弱引用自动回收，不会泄漏。
  const cardTextCache = new WeakMap();
  function cardText(el) {
    if (!el) return '';
    const cached = cardTextCache.get(el);
    if (cached !== undefined) return cached;
    let cur = el, best = '';
    for (let i = 0; i < 6 && cur && cur !== document.body; i++) {
      const t = norm(cur.innerText || cur.textContent || '');
      if (t.length > best.length && t.length < 600) best = t;
      const cls = (typeof cur.className === 'string') ? cur.className : '';
      if (/card|item|task|question|list|order|题目|列表/i.test(cls) && t.length > 8) {
        cardTextCache.set(el, t);   // 命中卡片容器，直接返回并缓存
        return t;
      }
      cur = cur.parentElement;
    }
    cardTextCache.set(el, best);
    return best;
  }
  function hitRedline(el) {
    const text = cardText(el);
    const kws = cfg.redlineKeywords || [];
    for (const k of kws) {
      if (k && text.indexOf(k) !== -1) return k;
    }
    return null;
  }

  /* ---------- 抢到题目类型自动识别（学科 + 题型 + 内容特征） ----------
     识别结果只用于「统计报表 + 优先策略」，绝不参与是否抢单/是否播报的判定：
     是否抢到一律以「是否打开了咨询会话页」为准（见 Python 侧确认逻辑）。 */
  const SUBJECT_RULES = [
    ['数学', /数学|函数|方程|几何|三角形|导数|概率|向量|不等式|加减乘除|应用题|求解|证明题|作图题/],
    ['语文', /语文|作文|古诗|文言|阅读|病句|成语|记叙文|拼音|字词|句子|修辞/],
    ['英语', /英语|单词|语法|时态|从句|完形|翻译.*英语|英语.*翻译/i],
    ['物理', /物理|电场|磁场|电路|欧姆|牛顿|动量|光学|电压|电流|重力|摩擦/],
    ['化学', /化学|元素|化合物|酸碱|氧化还原|原子|分子|化学方程式|溶解度/],
    ['生物', /生物|细胞|遗传|基因|生态|光合|呼吸作用|染色体|DNA/],
    ['历史', /历史|朝代|战争|革命|条约|秦始皇|唐朝|明朝|清朝/],
    ['地理', /地理|气候|地形|经纬|地图|省份|气温|降水|河流|山脉/],
    ['政治', /政治|道德与法治|法律|宪法|公民|权利|义务/]
  ];
  const QTYPE_RULES = [
    ['选择题', /选择题|单选|多选|下列选项中|下面哪个|以下哪项|下列说法正确的是/],
    ['判断题', /判断题|是否正确|对错|正确吗|说法.*(对|错)/],
    ['填空题', /填空题|填空|在括号里|横线上填/],
    ['证明题', /证明|求证/],
    ['作图题', /作图|画图|画出|画一个|画.*图/],
    ['材料分析题', /材料|分析题|阅读材料|结合材料/],
    ['实验探究题', /实验|探究|操作步骤/],
    ['作文题', /作文|写一篇|习作/],
    ['翻译题', /翻译|译成/],
    ['解答题', /解答题|求解|计算|应用题|求[^，。]{0,10}(值|大小|多少|几|长度|面积|角度|解|电流|电压|速度|质量|结果)/]
  ];
  function classifyQuestion(text, feats) {
    const t = String(text || '');
    let subject = '其他';
    for (const pair of SUBJECT_RULES) { if (pair[1].test(t)) { subject = pair[0]; break; } }
    let qtype = '其他';
    for (const pair of QTYPE_RULES) { if (pair[1].test(t)) { qtype = pair[0]; break; } }
    return {
      subject: subject, qtype: qtype,
      hasImage: !!(feats && feats.hasImage),
      textLen: t.length,
      hasPrice: !!(feats && feats.hasPrice),
      cardCls: (feats && feats.cardCls) || '',
      btnText: (feats && feats.btnText) || ''
    };
  }
  function featuresOf(el) {
    let hasImage = false, cardCls = '';
    let cur = el;
    for (let i = 0; i < 6 && cur && cur !== document.body; i++) {
      try { if (cur.querySelector && cur.querySelector('img')) hasImage = true; } catch (e) {}
      const cls = (typeof cur.className === 'string') ? cur.className : '';
      if (!cardCls && cls && /card|item|task|question|list|order/i.test(cls)) cardCls = cls.slice(0, 60);
      cur = cur.parentElement;
    }
    const txt = cardText(el) || '';
    return {
      hasImage: hasImage,
      hasPrice: /(￥|¥|\d+\s*元|问币)/.test(txt),
      cardCls: cardCls,
      btnText: norm(el.textContent || '').slice(0, 24)
    };
  }
  const clsCache = new WeakMap();
  function cachedClassify(el) {
    let c = clsCache.get(el);
    if (!c) { c = classifyQuestion(cardText(el), featuresOf(el)); clsCache.set(el, c); }
    return c;
  }
  function priorityScore(subject, qtype) {
    const p = cfg.typePriority || {};
    return Number(p[subject + '·' + qtype] || 0);
  }

  function clickEl(el) {
    if (!el) return false;
    // 硬性保护：绝不点击助手面板内的任何元素（按钮/标签/复选框），
    // 否则会把"自动抢单"这种 label 当成抢单目标点掉，导致勾选被自动取消。
    if (el.closest && el.closest('#bjh-grabber-panel')) return false;
    const tag = (el.tagName || '').toLowerCase();
    if (tag === 'input' || tag === 'label' || tag === 'select' || tag === 'textarea') return false;
    try {
      const t = el.closest('button,a,[role="button"],[class*="btn"],[class*="Btn"]') || el;
      if (t && t.closest && t.closest('#bjh-grabber-panel')) return false;
      const tt = (t.tagName || '').toLowerCase();
      if (tt === 'input' || tt === 'label') return false;
      t.scrollIntoView({ block: 'center', inline: 'nearest' });
      t.click();
      return true;
    } catch (e) { return false; }
  }
  // V-0.0.56 性能：AudioContext 单例复用。原每次发现按钮都 new AudioContext()，
  // 创建/销毁音频上下文是重量级操作（还会累积到浏览器上下文数量上限触发警告）；
  // 复用一个实例，每次只建轻量 oscillator。
  let _audioCtx = null;
  function beep() {
    if (!cfg.sound) return;
    try {
      if (!_audioCtx) {
        const AC = window.AudioContext || window.webkitAudioContext;
        if (!AC) return;
        _audioCtx = new AC();
      }
      // 浏览器自动播放策略可能让上下文处于 suspended，用户交互后需 resume
      if (_audioCtx.state === 'suspended') _audioCtx.resume().catch(() => {});
      const ctx = _audioCtx;
      const o = ctx.createOscillator(), g = ctx.createGain();
      o.connect(g); g.connect(ctx.destination);
      o.type = 'square';
      o.frequency.setValueAtTime(880, ctx.currentTime);
      o.frequency.setValueAtTime(1180, ctx.currentTime + 0.08);
      g.gain.setValueAtTime(0.0001, ctx.currentTime);
      g.gain.exponentialRampToValueAtTime(0.12, ctx.currentTime + 0.01);
      g.gain.exponentialRampToValueAtTime(0.0001, ctx.currentTime + 0.18);
      o.start(); o.stop(ctx.currentTime + 0.2);
      o.onended = () => { try { o.disconnect(); g.disconnect(); } catch (e) {} };
    } catch (e) {}
  }

  /* ---------- 抢到新单语音播报（iframe 侧只发事件，真正播放在顶层页面） ---------- */
  // 顶层页面才是面板所在处：iframe 在刷新时会被重建，播报调度交给顶层才不会被刷新打断。
  // 顶层不可用时（跨域等）降级为本 frame 内播报，保证不漏播。

  // 账号类型前缀（用户要求）：先播「教育账号」/「情感账号」，再播事件本身。
  // 例：教育账号抢到新订单，请及时处理。 / 情感账号有未回复消息，请及时处理。
  // 前缀只在最外层统一加一次，避免多处拼接造成「教育账号教育账号…」重复。
  function accPrefix() {
    const t = String(cfg.accountType || '').trim();
    return t ? (t + '账号') : '';
  }
  // 给基础文案加账号类型前缀（若已带前缀则不重复加）
  function withAccPrefix(text) {
    const s = String(text || '');
    const p = accPrefix();
    if (!p) return s;
    if (s.indexOf(p) === 0) return s;    // 已带前缀，原样返回
    return p + s;
  }

  function speakLocal(text) {
    try {
      const SS = window.speechSynthesis;
      if (!SS || typeof SpeechSynthesisUtterance !== 'function') { beep(); return; }
      const u = new SpeechSynthesisUtterance(text);
      u.lang = 'zh-CN'; u.rate = 1; u.volume = 1;
      SS.speak(u);
    } catch (e) { beep(); }
  }
  function announceNewOrder(seq, title) {
    const gapMs = cfg.announceGapMs || 10000;
    const durationMs = cfg.announceDurationMs || 60000;
    const order = {
      kind: 'newOrder',
      seq: seq, title: title || '', at: Date.now(),
      enabled: !!cfg.voice,
      stopOnInteract: true,     // 抢单提醒：人工一介入（点击/输入）就停
      text: withAccPrefix(cfg.announceText || '抢到新订单，请及时处理。'),
      gapMs: gapMs,
      durationMs: durationMs
    };
    if (!cfg.voice) return;
    log('📣 语音播报：' + order.text
        + `（每 ${Math.round(gapMs / 1000)} 秒一次，持续 ${Math.round(durationMs / 1000)} 秒，`
        + '人工处理即停止）', 'ok');
    let sentToPanel = false;
    try {
      window.top.postMessage({ __bjhSource: 'grabber-frame', __bjhNewOrder: order }, '*');
      sentToPanel = true;
    } catch (e) { sentToPanel = false; }
    // 顶层页面里没有面板（脚本被注入到子 frame / 顶层跨域）→ 自己在当前 frame 播一次兜底
    if (sentToPanel) {
      let hasPanel = false;
      try {
        hasPanel = !!(window.top.document
          && window.top.document.getElementById('bjh-grabber-panel'));
      } catch (e) { hasPanel = false; }
      sentToPanel = hasPanel || window.top === window;
    }
    if (!sentToPanel) speakLocal(order.text);
  }

  // V-0.0.7 反爬：单次语音提示（休息开始/结束），发给顶层面板播一次即停。
  // 与"抢到单/未回复消息"的循环播报通道分开，避免互相覆盖、也不需要人工介入停止。
  function announceNotice(text) {
    if (!cfg.voice) return;
    const msg = withAccPrefix(text || '');
    log('📢 ' + msg, 'info');
    let sent = false;
    try {
      window.top.postMessage({
        __bjhSource: 'grabber-frame', __bjhNotice: { text: msg, at: Date.now() }
      }, '*');
      sent = true;
    } catch (e) { sent = false; }
    if (sent) {
      try { sent = !!(window.top.document && window.top.document.getElementById('bjh-grabber-panel'))
                    || window.top === window; } catch (e) { sent = false; }
    }
    if (!sent) speakLocal(msg);   // 顶层无面板时本地播一次兜底
  }

  const state = {
    // V-0.0.16：面板运行态与刷新调度权解耦。
    //   panelOn  = 用户意图/面板显示态（只有用户主动点"结束"才 false）。
    //             所有标签页的面板都据此显示"运行中"，并持续同步统计信息。
    //   running  = 本实例是否持有调度权并在执行刷新/扫描（owner 为 true）。
    //             让位(yieldSched)只置 running=false 停任务，绝不改 panelOn。
    panelOn: true,
    running: false, refreshTimer: null, scanTimer: null, grabDebounce: null,
    refreshScanTimer: null,  // V-0.0.55：刷新落地后的即时补扫 timer
    // V-0.0.7 反爬：连续刷新计数（用于每 N 次长休息）+ 休息状态
    refreshStreak: 0,        // 自上次长休息以来已刷新的次数
    resting: false,          // 是否处于长休息中
    restUntil: 0,            // 本次长休息结束时刻（Date.now() 毫秒）
    // V-0.0.9 自适应降速：异常等级 0~3 + 平滑恢复计数 + 信号冷却表
    degradeLevel: 0,         // 当前降速等级 0=正常 1=轻度 2=中度 3=重度
    cleanStreak: 0,          // 连续"干净刷新"次数（达到 recoverAfterN 降一级）
    noBtnStreak: 0,          // V-0.0.29：连续"找不到刷新按钮"次数（过渡态首次不降速）
    lastSignalAt: {},        // {信号类型: 时间戳}，同类信号冷却用
    lastDegradeLog: 0,       // 等级变化日志节流
    // attempts=点击过多少次抢单按钮；grabs=经会话页确认后真正抢到的单数
    stats: { refresh: 0, found: 0, attempts: 0, grabs: 0, scan: 0, startAt: 0 },
    logs: [], lastGrabAt: 0, busy: false, seen: new Map(),
    // 已抢到的题目（最新在前，最多保留 5 条，面板展示最近 3 条）
    grabbed: [],
    // 已确认题目的类型统计 { '数学·解答题': 3, ... }，供面板展示。
    // 启动时从 Python 注入的历史记录恢复，面板一打开就能看到历史分布。
    typeStats: (function () {
      const out = {};
      try {
        const tp = cfg.typePriority || {};
        Object.keys(tp).forEach(k => { out[k] = Math.round(Number(tp[k]) || 0); });
      } catch (e) {}
      return out;
    })(),
    // 空状态探测：lastRealGrabSeenAt = 最近一次看到真实（非面板/非标题）抢单按钮的时间
    lastRealGrabSeenAt: 0, probeMode: false,
    // 抢单扫描进度日志：数量变化立即记，数量不变每 15 秒最多记一条，避免刷屏
    lastScanCount: -1, lastScanLogAt: 0,
    // 下次刷新的预定时刻（毫秒时间戳）：扫描调度据此在刷新落地时补扫一次
    nextRefreshAt: 0,
    // 上一次真实刷新时刻（本 frame 内）+ 节流提示时间戳
    lastRefreshAt: 0, lastThrottleLog: 0,
    // 本 frame 的注入序号：Python 侧诊断"抢单逻辑是否还活着"用
    injectCount: 0,
    // 是否已把调度权让给更新的实例（多实例并存时旧实例自动退位）
    yielded: false
  };
  // 注入序号：每次真正注入（脚本未运行才执行）自增
  window.__BJH_INJECT_COUNT__ = (Number(window.__BJH_INJECT_COUNT__) || 0) + 1;
  state.injectCount = window.__BJH_INJECT_COUNT__;

  /* ---------- 统计持久化：frame 重建 / 重新注入后计数不归零 ---------- */
  // 背景：验证码通过、页面刷新都会重建抢单 frame（新的 document），旧 JS 被销毁，
  // Python 重新注入后 state 是全新的 → "刷新/扫描/已抢"全部清零，用户看到面板
  // 数字突然归零会以为程序重开了。这里把统计落到 localStorage，重注入时按
  // 本次运行的 runId 恢复（跨程序重启不恢复，避免上一次运行的数字污染）。
  const STATE_KEY = '__BJH_STATE_PERSIST__';
  const LAST_REFRESH_KEY = '__BJH_LAST_REFRESH__';
  // V-0.0.16：跨标签页面板状态广播键。owner（真正刷新的实例）把面板运行态 +
  // 统计快照写到这里；人工介入的非抢单标签页没有抢单 iframe，收不到 postMessage，
  // 通过 localStorage 的 storage 事件读这个快照，保持"运行中"并同步统计信息。
  const PANEL_SYNC_KEY = '__BJH_PANEL_SYNC__';
  // V-0.0.18：助手启用态持久标记（无超时）。面板"运行中/已停止"只认它——
  // 助手启停是用户意图，绝不能被"快照过期/owner 切换"等技术性事件覆盖。
  // 只要用户没点"结束"，这里恒为 '1'，所有标签页面板一律显示"运行中"。
  const ASSISTANT_ON_KEY = '__BJH_ASSISTANT_ON__';
  let _lastSaveAt = 0;
  function saveState() {
    try {
      localStorage.setItem(STATE_KEY, JSON.stringify({
        runId: cfg.runId || '', stats: state.stats, grabbed: state.grabbed,
        typeStats: state.typeStats, lastRefreshAt: state.lastRefreshAt,
        at: Date.now()
      }));
    } catch (e) {}
  }
  function saveStateThrottled() {
    const now = Date.now();
    if (now - _lastSaveAt < 2000) return;
    _lastSaveAt = now;
    saveState();
  }
  function restoreState() {
    let d = null;
    try { d = JSON.parse(localStorage.getItem(STATE_KEY) || 'null'); } catch (e) { d = null; }
    if (!d || !d.stats) return false;
    // 只恢复"同一次运行"的统计：runId 不同说明是上一次程序运行的残留，不恢复
    if (String(d.runId || '') !== String(cfg.runId || '')) return false;
    try {
      Object.assign(state.stats, d.stats || {});
      if (Array.isArray(d.grabbed)) state.grabbed = d.grabbed.slice(0, 5);
      if (d.typeStats && typeof d.typeStats === 'object') state.typeStats = d.typeStats;
      state.lastRefreshAt = Number(d.lastRefreshAt) || 0;
      return true;
    } catch (e) { return false; }
  }
  // 跨 frame / 跨标签页共享的"上次真实刷新"时刻（同源同一份 localStorage）：
  // 刷新频率硬闸门的判定基准，杜绝多个调度器叠加导致的超频刷新。
  function sharedLastRefresh() {
    try { return Number(localStorage.getItem(LAST_REFRESH_KEY)) || 0; } catch (e) { return 0; }
  }
  function markSharedRefresh(at) {
    try { localStorage.setItem(LAST_REFRESH_KEY, String(at)); } catch (e) {}
  }
  restoreState();

  /* ---------- 调度器唯一化：同一时刻只允许一个实例在跑 ---------- */
  // 根因（V-0.0.52）：页面里可能同时存在多个抢单实例——百度重建抢单 frame 后，
  // 旧 frame 的 setTimeout 没被清掉、Python 又注入了新实例，旧实例照旧每 4~8 秒
  // 刷一次、新实例也刷一次 → 一次刷新被记成两次，"刷新数"翻倍、"扫描数"更是
  // 按两倍速度涨，用户看到两个数字完全对不上。
  // 办法：每次注入生成一个唯一 token 写到 localStorage（同源共享），
  // 后注入的实例夺走调度权，旧实例在下一拍发现自己不是 owner 就自动让位。
  const TOK_KEY = '__BJH_SCHED_TOKEN__';
  // V-0.0.12：调度 token 增加「心跳 + 复辟」。
  // 旧逻辑是一次性永久让位：新 tab 抢走 token 后，旧 tab 的 yieldSched() 把
  // state.running 设 false 就再也不恢复。一旦持有 token 的那个 tab 被人工导航
  // 到会话页/被关闭，token 成了「死令牌」，没有任何实例再刷新 → 抢单彻底中断。
  // 现在 owner 每 5 秒写一次心跳时间戳；任何实例发现心跳超过 20 秒没更新，就
  // 判定持有者已失效并夺权复辟，保证「人工介入后抢单始终不中断」。
  const TOK_TS_KEY = '__BJH_SCHED_TS__';
  const TOK_STALE_MS = 20000;
  const myToken = 't' + Date.now().toString(36) + Math.random().toString(36).slice(2, 8);
  function claimSched() {
    try {
      localStorage.setItem(TOK_KEY, myToken);
      localStorage.setItem(TOK_TS_KEY, String(Date.now()));
    } catch (e) {}
  }
  function beatSched() {
    try {
      if ((localStorage.getItem(TOK_KEY) || '') === myToken)
        localStorage.setItem(TOK_TS_KEY, String(Date.now()));
    } catch (e) {}
  }
  function isSchedOwner() {
    try {
      const cur = localStorage.getItem(TOK_KEY) || '';
      if (!cur) return true;
      if (cur === myToken) return true;
      // token 属于别的实例，但它的心跳已停 → 持有者 tab 已失效，夺权复辟
      const ts = Number(localStorage.getItem(TOK_TS_KEY) || 0);
      if (ts && Date.now() - ts > TOK_STALE_MS) {
        claimSched();
        return true;
      }
      return false;
    } catch (e) { return true; }
  }
  // 独立心跳：与刷新调度解耦，长休息期间也持续报活，
  // 避免其他 tab 误判 owner 已死而重复夺权。
  setInterval(() => { if (!state.yielded) beatSched(); }, 5000);
  function yieldSched() {
    if (state.yielded) return;
    state.yielded = true;
    clearTimeout(state.refreshTimer);
    clearTimeout(state.scanTimer);
    clearTimeout(state.refreshScanTimer);
    clearTimeout(state.grabDebounce);
    // V-0.0.16：让出【刷新调度权】≠ 停止【助手面板】。
    // 旧逻辑这里把 state.running=false，导致人工介入的非抢单页面板显示"已停止"
    // ——但其实助手一直在，只是刷新任务由另一个抢单 tab 承担。
    // 现在只置 yielded=true 停掉本实例的刷新/扫描；面板运行态(panelOn)不变，
    // 面板继续显示"运行中"并同步 owner 的统计。running 仅供本地调度闸门使用。
    state.running = false;
    log('本页已让出刷新调度（其它抢单标签页继续执行），助手保持运行并同步信息', 'info');
    renderState();
    // V-0.0.12：让位后保留看门狗。若持有 token 的 tab 被导航/关闭（心跳停止），
    // 本实例夺权并恢复调度——这是「抢单不中断」的关键兜底。
    if (!state.schedWatchdog) {
      state.schedWatchdog = setInterval(() => {
        if (!state.yielded) { clearInterval(state.schedWatchdog); state.schedWatchdog = null; return; }
        if (isSchedOwner()) {
          state.yielded = false;
          clearInterval(state.schedWatchdog);
          state.schedWatchdog = null;
          log('原抢单标签页已失效，本标签页接管抢单调度（保证不中断）', 'info');
          start();
        }
      }, 3000);
    }
  }

  // V-0.0.56 性能：日志 DOM 渲染节流。原 log() 每次都 renderLog() 重建最多 80 条
  // innerHTML；高频刷新（100ms 级）时每秒重建十几次，主线程开销明显。
  // 日志数据仍实时写入 state.logs 并实时同步后台；只有面板 DOM 合并到 150ms 一刷。
  let _logRenderTimer = null;
  function scheduleRenderLog() {
    if (_logRenderTimer) return;
    _logRenderTimer = setTimeout(() => { _logRenderTimer = null; renderLog(); }, 150);
  }
  function log(msg, type) {
    const time = new Date().toLocaleTimeString('zh-CN', { hour12: false });
    state.logs.unshift({ time, msg, type: type || '' });
    if (state.logs.length > 80) state.logs.pop();
    console.log('[抢单助手]', time, msg);
    scheduleRenderLog();
    // 实时同步到后台输出日志（带面板时间）：后台与面板看到同一条日志源，
    // 这样每次刷新的确切时间都会打印在控制台，不再需要每 15 秒汇总一次。
    try {
      if (typeof window.__bjhPanelLog === 'function') window.__bjhPanelLog(time, msg, type || '');
    } catch (e) {}
  }
  function signature(el) {
    const r = el.getBoundingClientRect();
    return norm(el.textContent) + '|' + Math.round(r.top) + '|' + Math.round(r.left);
  }

  // 验证码弹窗是否正在显示。验证码期间刷新按钮被遮罩挡住，点不到还会触发新验证码，
  // 所以此时应静默跳过刷新，等验证码处理完再继续（避免"刷新↔验证码"恶性循环）。
  function captchaActive() {
    try {
      if (document.querySelector('.passMod_dialog-wrapper.passMod_show')) return true;
      const t = document.body ? (document.body.innerText || '') : '';
      if (t.indexOf('请完成下方验证') !== -1 || t.indexOf('拖动左侧滑块') !== -1
          || t.indexOf('使图片为正') !== -1) return true;
    } catch (e) {}
    return false;
  }

  function doRefresh(manual) {
    // 验证码处理期间暂停自动刷新（手动刷新仍允许，便于用户强制操作）
    if (!manual && captchaActive()) {
      if (!state.lastCaptchaPauseLog || Date.now() - state.lastCaptchaPauseLog > 30000) {
        state.lastCaptchaPauseLog = Date.now();
        log('验证码处理中，刷新已暂停（通过后自动继续）', 'info');
      }
      // V-0.0.9：验证码是平台明确的"人机挑战"信号 → 轻度降速，
      // 通过后靠连续干净刷新平滑恢复。
      signalAnomaly('captcha', 1);
      return;
    }
    // ★ 刷新频率硬闸门（V-0.0.52）
    // 真实点击刷新的频率永远不超过用户设定的最小间隔。判定基准是"上一次真实刷新
    // 时刻"，写在 localStorage —— 同源下所有 frame、所有标签页共享同一个基准。
    // 这样即使页面上意外存在多个调度器（frame 重建导致旧调度器残留、或新旧注入
    // 并存），刷新也不会叠加成"每秒一次"（实测 Firefox 曾跑到 1.18 秒/次，
    // 而用户填的是 1000~2000ms，属于多个调度器叠加所致）。
    // 注意：这里只保证"不小于最小间隔"，不会额外拖慢——正常单调度器下永不触发。
    if (!manual) {
      const minMs = Math.max(1, Number(effectiveInterval().min) || 0);
      const last = Math.max(state.lastRefreshAt, sharedLastRefresh());
      const gap = last ? (Date.now() - last) : 999999;
      if (last && minMs && gap < minMs) {
        if (!state.lastThrottleLog || Date.now() - state.lastThrottleLog > 30000) {
          state.lastThrottleLog = Date.now();
          log('⏱ 刷新已按最小间隔节流（距上次真实刷新 ' + Math.round(gap) + 'ms < '
              + minMs + 'ms，检测到并发刷新请求）', 'info');
        }
        // V-0.0.9：并发刷新=多个调度器叠加的平台异常信号 → 轻度降速
        signalAnomaly('burst', 1);
        return;
      }
    }
    // 刷新间隔严格按用户填写值随机：真实点击是异步的（Python binding 扫描所有 frame
    // + 真实鼠标点击可能耗时数秒），绝不能用 busy 阻塞下一次调度，否则实际间隔会被
    // 点击耗时拖慢成固定几秒（V-0.0.33 实测填 100~1000ms 却 4 秒一次）。
    // 计数在发起时就 +1，反映真实调度频率；点击异步执行、不等待返回。
    // _prevLast/_prevShared 备份刷新时刻：万一被 Python 侧兜底节流（本次并没有真的
    // 点击刷新按钮），要把计数和时刻一起回退，保证"刷新次数"= 真实点击次数。
    const _prevLast = state.lastRefreshAt;
    const _prevShared = sharedLastRefresh();
    state.stats.refresh++;
    state.lastRefreshAt = Date.now();
    markSharedRefresh(state.lastRefreshAt);
    saveStateThrottled();
    log(manual ? '手动刷新 ✔' : '自动刷新 ✔', 'ok');
    renderStats();
    // 优先走 Python binding：扫描顶层 + 所有 iframe 定位「刷新」按钮并真实鼠标点击。
    // React 组件不响应 JS .click()，所以尽量不用 iframe 内的 clickEl。
    let bindingTried = false;
    try {
      if (typeof window.__bjhTopRefresh === 'function') {
        bindingTried = true;
        const r = window.__bjhTopRefresh(!!manual, effectiveInterval().min);
        if (r && typeof r.then === 'function') {
          r.then(ok => {
            if (ok === 'throttled') {
              // Python 侧兜底节流：本次未真实点击，计数与时刻回退
              state.stats.refresh = Math.max(0, state.stats.refresh - 1);
              state.lastRefreshAt = _prevLast;
              markSharedRefresh(_prevShared);
              renderStats();
              return;
            }
            if (ok === true) {
              // V-0.0.55 核心提速：刷新真实落地后立刻唤醒一次扫描，
              // 不再等下一拍固定轮询。React 渲染新题目需约 120ms，
              // tryGrab 靠 signature 去重防重复点击，多扫不误抢。
              scheduleScanAfterRefresh();
              // V-0.0.9：真实刷新成功 = 一次"干净刷新"，累积到阈值自动降速等级 -1
              noteCleanRefresh();
              // V-0.0.29：刷新成功 → 清零"找不到按钮"连击计数（过渡态判定）
              state.noBtnStreak = 0;
            }
            if (!ok && (!state.lastTopRefreshWarn || Date.now() - state.lastTopRefreshWarn > 30000)) {
              state.lastTopRefreshWarn = Date.now();
              log('未找到「刷新」按钮，请检查页面', 'warn');
            }
            // V-0.0.29：过渡态宽限——连续 2 次找不到才降速，刚成功刷新的 3 秒内不降速
            if (ok === false) noteNoRefreshBtn();
          }).catch(() => {});
        }
        return;
      }
    } catch (e) {}
    // 降级：binding 不可用才用 iframe 内的 JS 点击
    const btn = findRefreshButton();
    if (btn) {
      clickEl(btn);
      noteCleanRefresh();   // V-0.0.9：降级路径点击成功也算一次干净刷新
      state.noBtnStreak = 0;  // V-0.0.29：成功即清零找不到按钮计数
    } else if (!bindingTried && (!state.lastTopRefreshWarn || Date.now() - state.lastTopRefreshWarn > 30000)) {
      state.lastTopRefreshWarn = Date.now();
      log('未找到「刷新」按钮，请检查关键词配置', 'warn');
    }
    if (!btn) noteNoRefreshBtn();   // V-0.0.29：过渡态宽限，连续2次才降速
  }

  function tryGrab(manual) {
    if (!cfg.autoGrab && !manual) return;
    if (Date.now() - state.lastGrabAt < cfg.postGrabCooldownMs && !manual) return;
    state.stats.scan++;
    const targets = findGrabButtons();
    // 抢单进度日志（用户要求：方便看进度）：
    // 可抢按钮数量变化时立即记录；数量不变则每 15 秒最多记一条心跳，避免刷屏。
    const tCount = targets.length;
    if (tCount !== state.lastScanCount) {
      state.lastScanCount = tCount;
      state.lastScanLogAt = Date.now();
      if (tCount > 0) {
        log(`🔍 抢单扫描：当前可抢 ${tCount} 题`, 'ok');
      } else {
        log(`🔍 抢单扫描：当前无可抢题目（已扫描 ${state.stats.scan} 次，自动刷新继续）`, 'idle');
      }
      renderStats();
    } else if (Date.now() - (state.lastScanLogAt || 0) >= 15000) {
      state.lastScanLogAt = Date.now();
      log(`🔍 抢单扫描中 · 第 ${state.stats.scan} 次 · 可抢 ${tCount} 题`, 'idle');
      renderStats();
    }
    if (!targets.length) return;
    // 看到真实可抢按钮 → 记录活跃时间，用于退出低频探测模式
    state.lastRealGrabSeenAt = Date.now();
    const now = Date.now();
    for (const t of targets) {
      const sig = signature(t);
      const last = state.seen.get(sig) || 0;
      if (now - last < 10000) continue;
      state.seen.set(sig, now);
      // 红线闸门：题目卡片含政治/色情/暴力/赌博/诈骗等关键词 → 跳过，绝不抢
      const hit = hitRedline(t);
      if (hit) {
        log('⛔ 检测到红线题（' + hit + '），跳过抢单', 'warn');
        continue;   // 看下一个目标
      }
      // 兜底：点击前再判一次付费试卷/文档卡片，绝不让"假抢单"计入统计和播报
      if (isPaidDocument(t)) {
        log('⏭ 跳过付费试卷/文档卡片（点开是下载页，不是咨询单）', 'idle');
        continue;
      }
      state.stats.found++;
      beep();
      log('发现抢单按钮：' + norm(t.textContent), 'hit');
      (function (target) {
        setTimeout(() => {
          if (clickEl(target)) {
            // 二次兜底：以真实点开的卡片文字再判一次，防止点击过程中 DOM 变化漏判
            if (isPaidDocument(target)) {
              log('⏭ 已点开的是付费试卷/文档卡片，不计入抢单、不播报', 'idle');
              return;
            }
            state.lastGrabAt = Date.now();
            state.stats.attempts++;
            // 不再"点击成功即算抢到"：无论按钮是否带￥、无论卡片/文字/图片，
            // 一律等 Python 守护循环确认「咨询会话页真的打开了」才计入统计并播报。
            // 这里只写一笔 pending 账本（同源 localStorage，跨 iframe / 跨 tab 可读）。
            const fullText = (cardText(target) || '').replace(/\s+/g, ' ').trim();
            const gtitle = fullText.slice(0, 50) || ('待确认第 ' + state.stats.attempts + ' 题');
            const cls = cachedClassify(target);
            const pending = {
              at: Date.now(),
              seq: state.stats.attempts,
              title: gtitle,
              fullText: fullText.slice(0, 600),
              subject: cls.subject, qtype: cls.qtype,
              hasImage: cls.hasImage, textLen: cls.textLen,
              hasPrice: cls.hasPrice, cardCls: cls.cardCls, btnText: cls.btnText
            };
            try { localStorage.setItem('__BJH_PENDING_GRAB__', JSON.stringify(pending)); } catch (e) {}
            // 记录各类型点击尝试次数：与确认次数一起算成功率，供优先策略使用
            try {
              const attempts = JSON.parse(localStorage.getItem('__BJH_GRAB_ATTEMPTS__') || '{}');
              const akey = cls.subject + '·' + cls.qtype;
              attempts[akey] = (attempts[akey] || 0) + 1;
              localStorage.setItem('__BJH_GRAB_ATTEMPTS__', JSON.stringify(attempts));
            } catch (e) {}
            log('🖱 已点击抢单按钮，等待会话页确认…（' + gtitle + '）', 'info');
            renderStats();
          }
        }, manual ? 0 : cfg.grabDelayMs);
      })(t);
      break;
    }
    renderStats();
  }

  // 真实生效的刷新间隔：完全按用户填写值调度，不再叠加任何下限
  // 显示层直接用 cfg 原值，因此输入框 / 面板显示 / 实际调度三者一致
  function effectiveInterval() {
    if (state.probeMode) return { min: cfg.probeMinMs || 20000, max: cfg.probeMaxMs || 35000 };
    const min = cfg.refreshMinMs;
    const max = Math.max(min, cfg.refreshMaxMs);
    return { min, max };
  }

  /* ===== V-0.0.9 自适应降速：异常信号 → 分级降速 → 平滑恢复 =====
   * 设计目标：宁可慢一点，也不把账号刷进封禁名单。
   *   signalAnomaly(kind, level)  上报一次异常，按等级拉大间隔
   *   noteCleanRefresh()          一次"干净刷新"，连续 N 次自动降一级恢复
   *   同类信号有冷却，避免一次异常被反复计数瞬间打满等级。
   */
  function _degradeExtraMs() {
    if (!cfg.adaptiveEnabled) return 0;
    const arr = Array.isArray(cfg.degradeLevelMs) ? cfg.degradeLevelMs : [0, 4000, 9000, 18000];
    const lv = Math.max(0, Math.min(state.degradeLevel || 0, arr.length - 1));
    return Math.max(0, Number(arr[lv]) || 0);
  }
  function signalAnomaly(kind, level) {
    if (!cfg.adaptiveEnabled || !state.running) return;
    const now = Date.now();
    const cd = Math.max(0, Number(cfg.signalCooldownMs) || 60000);
    const last = state.lastSignalAt[kind] || 0;
    // 同类异常冷却期内不重复升级（强风控 risk 不走这里，直接 escalate）
    if (kind !== 'risk' && last && now - last < cd) return;
    state.lastSignalAt[kind] = now;
    const want = Math.max(1, Math.min(3, Number(level) || 1));
    const prev = state.degradeLevel || 0;
    state.degradeLevel = Math.min(3, Math.max(prev, want));
    state.cleanStreak = 0;   // 有新异常 → 恢复进度清零
    if (state.degradeLevel !== prev) {
      const extra = _degradeExtraMs();
      log(`⚠ 检测到异常「${kind}」，自动降速 L${state.degradeLevel}`
          + `（刷新间隔额外 +${Math.round(extra / 1000)} 秒，异常消失后会逐步恢复）`, 'warn');
      renderStats();
    }
  }
  // V-0.0.29：真实取证发现——新抢单 tab 刚打开的 1~3 秒过渡期，刷新按钮还没渲染，
  // __bjhTopRefresh 返回 false 会被当成"页面结构异常/风控"立即降速 L2（+9秒），
  // 白白拖慢抢单。这是页面加载过渡态，不是真异常。修复：连续 2 次都找不到才降速；
  // 距上次成功刷新 <3 秒内的首次找不到（刚恢复/刚导航）直接跳过；任一次成功即清零。
  function noteNoRefreshBtn() {
    const now = Date.now();
    // 刚成功刷新过（<3s）→ 认定为页面过渡态，只清计数不降速
    if (state.lastRefreshAt && now - state.lastRefreshAt < 3000) {
      state.noBtnStreak = 0;
      return;
    }
    state.noBtnStreak = (state.noBtnStreak || 0) + 1;
    if (state.noBtnStreak >= 2) signalAnomaly('no-refresh-btn', 2);
  }
  // Python 侧上报信号：kind=具体信号名，level=等级（1轻度/2中度/3重度）。
  // 强风控词(soft-risk)用 3；验证码(captcha-py)用 1。不传 level 时默认按重度。
  window.__bjhSignalRisk = (kind, level) => {
    if (!state.running) return false;
    const lv = (kind === 'captcha-py') ? 1
      : Math.max(1, Math.min(3, Number(level) || Number(cfg.riskEscalateTo) || 3));
    signalAnomaly(kind || 'risk', lv);
    return true;
  };
  function noteCleanRefresh() {
    if (!cfg.adaptiveEnabled || !state.degradeLevel) return;
    state.cleanStreak = (state.cleanStreak || 0) + 1;
    const need = Math.max(1, Number(cfg.recoverAfterN) || 8);
    if (state.cleanStreak >= need) {
      const prev = state.degradeLevel;
      state.degradeLevel = Math.max(0, prev - 1);
      state.cleanStreak = 0;
      log(`✅ 连续 ${need} 次刷新正常，降速等级 L${prev} → L${state.degradeLevel}`
          + (state.degradeLevel === 0 ? '（已恢复正常间隔）' : '（继续观察）'), 'ok');
      renderStats();
    }
  }
  // ★ V-0.0.7 反爬：进入一次长休息（连续刷新达到 restEveryN 次后调用）。
  function beginRest(reason) {
    const rMin = Math.max(1000, Number(cfg.restMinMs) || 120000);
    const rMax = Math.max(rMin, Number(cfg.restMaxMs) || 300000);
    const restMs = rMin + Math.random() * (rMax - rMin);
    state.resting = true;
    state.restUntil = Date.now() + restMs;
    state.refreshStreak = 0;
    state.lastRestLog = 0;
    state.restReason = reason || '';
    log('🛡 反爬保护：' + (reason || '连续刷新达到阈值')
        + '，进入长休息 ' + Math.round(restMs / 1000) + ' 秒（期间不刷新）', 'warn');
    announceNotice(cfg.restVoiceText || '已进入反爬保护休息，几分钟后自动恢复抢单，请稍候。');
    renderStats();
  }
  // 供 Python 侧诊断调用：检测到平台风控/封禁提示时强制进入长休息
  window.__bjhRiskRest = (reason) => {
    if (!state.running || state.resting) return false;
    beginRest(reason || '检测到平台风控提示');
    if (state.refreshTimer) { clearTimeout(state.refreshTimer); }
    scheduleRefresh();
    return true;
  };
  function scheduleRefresh() {
    clearTimeout(state.refreshTimer);
    if (!state.running || !cfg.enabled) return;

    // ★ V-0.0.7 反爬：长休息期间完全停止自动刷新，只做倒计时；到点后语音提示并恢复。
    if (state.resting) {
      const left = Math.max(0, state.restUntil - Date.now());
      if (left > 0) {
        state.nextRefreshAt = Date.now() + left;
        // 面板剩余时间每秒刷新；日志每 30 秒一条，避免刷屏
        if (!state.lastRestLog || Date.now() - state.lastRestLog >= 30000) {
          state.lastRestLog = Date.now();
          log('🛡 反爬休息中，剩余约 ' + Math.ceil(left / 1000) + ' 秒（不刷新）', 'info');
        }
        renderStats();
        state.refreshTimer = setTimeout(() => scheduleRefresh(), Math.min(1000, left));
        return;
      }
      // 休息结束：清状态、重置连续计数、播报恢复提示
      state.resting = false;
      state.restUntil = 0;
      state.refreshStreak = 0;
      state.lastRestLog = 0;
      state.restReason = '';
      // V-0.0.9：长休息是"强制冷静期"，结束后降速等级清零、从头观察，
      // 避免休息前的高等级带进新一轮导致长期慢速。
      state.degradeLevel = 0;
      state.cleanStreak = 0;
      log('✅ 反爬休息结束，已恢复自动刷新', 'ok');
      announceNotice(cfg.resumeVoiceText || '休息结束，已恢复自动抢单。');
    }

    // 空状态降频：超过 probeAfterMs 没看到真实抢单按钮，说明当前页面大概率
    // 无单 / 已抢光 / 被风控简化，此时高频刷新毫无意义且会越刷越受限。
    const seenAt = state.lastRealGrabSeenAt || state.stats.startAt || Date.now();
    const idle = Date.now() - seenAt;
    // 默认不降频：用户要求一直刷新抢单。只有显式开启 probeEnabled 才按空状态降频。
    const probing = !!cfg.probeEnabled && idle > (cfg.probeAfterMs || 60000);
    if (probing !== state.probeMode) {
      state.probeMode = probing;
      if (probing) {
        // 正常业务状态：页面当前无单，降低刷新频率等待新单，不是异常，不用红色告警
        log('当前无单，已进入低频探测（约20~35秒一次，有新单会自动恢复）', 'idle');
      } else {
        log('✅ 发现可抢订单，恢复正常刷新频率', 'ok');
      }
      renderStats();
    }
    // ★ V-0.0.7 反爬调度：基础随机间隔（已被硬下限抬到 >= refreshFloorMs）
    //   + 每次刷新后的随机停顿（pauseMinMs~pauseMaxMs，秒级）。
    //   实际间隔 = 基础间隔 + 停顿，默认约 6~13 秒，远低于触发封禁的高频刷新。
    const eff = effectiveInterval();
    const min = eff.min, max = eff.max;
    const span = Math.max(0, max - min);
    let delay = min + Math.random() * span;
    if (cfg.antiCrawlEnabled) {
      const pMin = Math.max(0, Number(cfg.pauseMinMs) || 0);
      const pMax = Math.max(pMin, Number(cfg.pauseMaxMs) || pMin);
      delay += pMin + Math.random() * Math.max(0, pMax - pMin);
    }
    // ★ V-0.0.9：叠加自适应降速等级额外延迟 + 该等级的随机抖动（避免机械式节奏）
    const _extra = _degradeExtraMs();
    if (_extra > 0) {
      delay += _extra * (0.8 + Math.random() * 0.4);
    }
    // 记录下次刷新的预定时刻：抢单扫描调度据此在刷新落地瞬间补一次扫描，
    // 这样「刷新次数」与「扫描节奏」的关系明确可解释（刷新N次≈至少N次有效扫描）。
    state.nextRefreshAt = Date.now() + delay;
    state.refreshTimer = setTimeout(() => {
      if (!state.running) return;
      if (!isSchedOwner()) { yieldSched(); return; }
      const before = state.stats.refresh;
      doRefresh(false);
      // ★ V-0.0.7 反爬：只有真实发起刷新（计数增加）才计入连续刷新。
      //   每 restEveryN 次进入一次长休息，避免长时间高频请求触发平台封禁。
      if (cfg.antiCrawlEnabled && !state.resting && state.stats.refresh > before) {
        state.refreshStreak++;
        const everyN = Math.max(1, Number(cfg.restEveryN) || 10);
        if (state.refreshStreak >= everyN) {
          beginRest('连续刷新 ' + everyN + ' 次');
        }
      }
      scheduleRefresh();
    }, delay);
  }
  function scheduleScanSoon() {
    // 保留给外部（如面板）手动唤醒用；常规路径统一走 scheduleScan 单一调度器
    clearTimeout(state.grabDebounce);
    state.grabDebounce = setTimeout(() => tryGrab(false), 60);
  }
  // V-0.0.55：刷新落地后立即补一次扫描。用独立 timer 避免与 scheduleScanSoon
  // 的 60ms 唤醒互相清掉；等 React 渲染新题目 110ms 后触发。
  // signature 去重保证同一按钮 10 秒内不会被重复点击，因此这次补扫只会更快
  // 发现新单，不会造成重复抢单或重复计数。
  function scheduleScanAfterRefresh() {
    if (!state.running || !isSchedOwner()) return;
    clearTimeout(state.refreshScanTimer);
    state.refreshScanTimer = setTimeout(() => {
      if (state.running && isSchedOwner()) tryGrab(false);
    }, 110);
  }
  function start() {
    // V-0.0.16：闸门改用 panelOn（用户启停意图）。让位实例 running=false 但
    // panelOn=true，看门狗复辟/用户主动开始时都能正常重新接管调度。
    if (state.panelOn && state.running && isSchedOwner()) return;
    state.panelOn = true;
    state.running = true;
    state.yielded = false;
    // V-0.0.18：写持久启用标记，所有标签页面板据此显示"运行中"（无超时）
    try { localStorage.setItem(ASSISTANT_ON_KEY, '1'); } catch (e) {}
    // 夺取调度权（同源只允许一个实例刷新/扫描）
    claimSched();
    // 已恢复的历史统计（同一 runId）保留原 startAt，"已运行 N 分钟"不因重注入归零
    if (!state.stats.startAt) state.stats.startAt = Date.now();
    clearTimeout(state.scanTimer);
    // 单一调度器（V-0.0.50）：此前用 setInterval(250ms) + MutationObserver 双触发，
    // 页面刷新时 DOM 大量重建 → MutationObserver 疯狂触发 → 2 分钟扫了 785 次，
    // 「刷新26 / 扫描785」两个数字完全对不上，用户无法理解。
    // 现在只有一条调度链：递归 setTimeout，间隔 = min(扫描周期, 距下次刷新剩余时间)，
    // 保证「每次刷新后立刻扫一次」，其余时间按用户设定的扫描周期稳定轮询。
    scheduleScan(0);
    scheduleRefresh();
    log('▶ 已启动', 'ok');
    renderState();
  }
  function stop() {
    // V-0.0.16：只有用户主动点"结束"才停整个助手（panelOn=false）。
    if (!state.panelOn && !state.running) return;
    state.panelOn = false;
    state.running = false;
    // V-0.0.18：写持久停用标记，所有标签页面板立即显示"已停止"
    try { localStorage.setItem(ASSISTANT_ON_KEY, '0'); } catch (e) {}
    clearTimeout(state.refreshTimer);
    clearTimeout(state.scanTimer);
    clearTimeout(state.grabDebounce);
    clearTimeout(state.refreshScanTimer);
    state.scanTimer = null;
    log('■ 已停止');
    renderState();
    // 主动停止要立刻广播给其它标签页，避免非抢单页面板仍显示"运行中"。
    try { localStorage.removeItem(PANEL_SYNC_KEY); } catch (e) {}
  }
  function toggle() { state.panelOn ? stop() : start(); }

  // 抢单扫描调度：递归 setTimeout，单一触发源
  function scheduleScan(delay) {
    clearTimeout(state.scanTimer);
    if (!state.running || !cfg.enabled) return;
    state.scanTimer = setTimeout(() => {
      if (!state.running) return;
      if (!isSchedOwner()) { yieldSched(); return; }
      tryGrab(false);
      // 下次调度：扫描周期与「距下次刷新剩余时间」取小者，
      // 保证刷新落地的瞬间就有一次扫描（不等满整个扫描周期）。
      const now = Date.now();
      let gap = Math.max(50, Number(cfg.grabScanMs) || 250);
      if (state.nextRefreshAt) {
        const left = state.nextRefreshAt - now;
        if (left > 0 && left < gap) gap = Math.max(30, left);
      }
      scheduleScan(gap);
    }, Math.max(0, delay || 0));
  }

  /* ---------- 控制面板 ---------- */
  const CSS = `
  /* 位置由 JS 设置：默认顶部正中间，可拖拽，位置持久化到 localStorage */
  #bjh-grabber-panel{position:fixed;width:268px;z-index:2147483647;
    font:12px/1.5 -apple-system,"Microsoft YaHei",sans-serif;color:#e8e8e8;
    background:rgba(22,24,32,.94);border:1px solid #3a3f4d;border-radius:10px;
    box-shadow:0 8px 30px rgba(0,0,0,.35);overflow:hidden;user-select:none;}
  #bjh-grabber-panel *{box-sizing:border-box;}
  .bjh-g-head{display:flex;align-items:center;gap:6px;padding:9px 11px;cursor:move;
    background:linear-gradient(90deg,#2b6cf5,#4a8cff);color:#fff;}
  .bjh-g-head:active{cursor:grabbing;}
  .bjh-g-head b{font-size:13px;flex:1;}
  .bjh-g-dot{width:7px;height:7px;border-radius:50%;background:#ff5f5f;box-shadow:0 0 6px #ff5f5f;}
  .bjh-g-dot.on{background:#4ade80;box-shadow:0 0 6px #4ade80;}
  .bjh-g-state{font-size:11px;opacity:.9;}
  .bjh-g-min{font-size:14px;opacity:.8;}
  .bjh-g-body{padding:10px 11px 11px;}
  .bjh-g-body.hide{display:none;}
  .bjh-g-row{display:flex;align-items:center;justify-content:space-between;gap:8px;margin-bottom:8px;}
  .bjh-g-row>span:first-child{color:#b9c0cc;white-space:nowrap;}
  .bjh-g-row input[type=number]{width:68px;background:#2a2e38;border:1px solid #454b59;color:#fff;
    border-radius:4px;padding:3px 5px;font-size:11px;text-align:center;}
  .bjh-g-row input[type=checkbox]{accent-color:#4a8cff;width:15px;height:15px;}
  .bjh-g-stats{background:#20242e;border-radius:6px;padding:7px 8px;margin:6px 0 8px;
    font-size:11px;color:#9fe0b0;line-height:1.7;}
  .bjh-g-types{display:block;max-width:100%;overflow:hidden;text-overflow:ellipsis;
    white-space:nowrap;color:#9db8d8;}
  .bjh-g-grabbed{background:#1b2733;border:1px solid #2b3d4f;border-radius:6px;padding:6px 8px;
    margin:0 0 8px;font-size:10px;color:#cfe3ff;line-height:1.65;}
  .bjh-g-grabbed b{color:#7ee2a8;}
  .bjh-g-grabbed .row{white-space:nowrap;overflow:hidden;text-overflow:ellipsis;color:#a9c4de;}
  .bjh-g-grabbed .empty{color:#7f8896;}
  .bjh-g-btns{display:flex;gap:6px;margin-bottom:8px;}
  .bjh-g-btns button{flex:1;border:0;border-radius:5px;padding:6px 0;cursor:pointer;
    font-size:11px;font-weight:600;}
  #bjhGRefresh{background:#313747;color:#dfe4ee;}
  #bjhGGrab{background:#e5484d;color:#fff;}
  .bjh-g-ctrl{margin-bottom:6px;}
  #bjhGStart{background:#2f9e5e;color:#fff;}
  #bjhGPause{background:#c9912f;color:#fff;}
  #bjhGEnd{background:#5a6472;color:#fff;}
  #bjhGQuit{background:#b23b3b;color:#fff;}
  /* V-0.0.32：高频刷新封号风险提示（间隔<5000ms时显示） */
  .bjh-g-risk{background:#3a2410;border:1px solid #8a5a1f;color:#ffb35c;
    border-radius:5px;padding:5px 7px;margin:-3px 0 8px;font-size:10px;line-height:1.5;}
  /* V-0.0.31：标题栏常驻退出按钮——面板默认折叠时也能一键退出，不必先展开 */
  #bjhGQuitTop{background:#b23b3b;color:#fff;border:0;border-radius:4px;
    font-size:11px;font-weight:700;padding:2px 6px;cursor:pointer;margin-left:2px;}
  .bjh-g-log{height:96px;overflow:auto;background:#171a21;border:1px solid #303541;border-radius:6px;
    padding:5px 7px;font-size:10px;line-height:1.6;color:#98a1b0;}
  .bjh-g-log div{white-space:nowrap;overflow:hidden;text-overflow:ellipsis;}
  .bjh-g-log .ok{color:#5ddc8c}.bjh-g-log .hit{color:#ffd166}.bjh-g-log .warn{color:#ff8a8a}
  .bjh-g-log .info{color:#8fb8e8}.bjh-g-log .idle{color:#9aa4b2}
  .bjh-g-foot{margin-top:6px;font-size:10px;color:#6f7787;text-align:center;}
  `;

  function buildPanel() {
    const style = document.createElement('style');
    style.id = 'bjh-grabber-style';
    style.textContent = CSS;
    document.head.appendChild(style);

    const p = document.createElement('div');
    p.id = 'bjh-grabber-panel';
    p.innerHTML = `
      <div class="bjh-g-head" id="bjhGHead">
        <span class="bjh-g-dot" id="bjhGDot"></span>
        <b>抢单助手</b>
        <span class="bjh-g-state" id="bjhGState">已停止</span>
        <span class="bjh-g-min" id="bjhGMin">－</span>
      </div>
      <div class="bjh-g-body" id="bjhGBody">
        <label class="bjh-g-row"><span>自动运行</span><input type="checkbox" id="bjhGEnabled"></label>
        <div class="bjh-g-row"><span>刷新间隔(ms)</span><span>
          <input type="number" id="bjhGMinMs" min="1" step="100"> ~
          <input type="number" id="bjhGMaxMs" min="1" step="100">
        </span></div>
        <label class="bjh-g-row"><span>自动抢单</span><input type="checkbox" id="bjhGAutoGrab"></label>
        <label class="bjh-g-row"><span>提示音</span><input type="checkbox" id="bjhGSound"></label>
        <label class="bjh-g-row"><span>语音播报</span><input type="checkbox" id="bjhGVoice"></label>
        <div class="bjh-g-stats" id="bjhGStats"></div>
        <div class="bjh-g-grabbed" id="bjhGGrabbed"></div>
        <div class="bjh-g-btns bjh-g-ctrl">
          <button id="bjhGStart">▶ 开始</button>
          <button id="bjhGPause">⏸ 暂停</button>
          <button id="bjhGEnd">⏹ 结束</button>
        </div>
        <div class="bjh-g-btns">
          <button id="bjhGRefresh">立即刷新</button>
          <button id="bjhGGrab">立即抢单</button>
        </div>
        <div class="bjh-g-log" id="bjhGLog"></div>
        <div class="bjh-g-foot">Alt+S 启停 · Alt+R 刷新 · Alt+G 抢单</div>
      </div>`;
    // 面板 UI 已移到顶层页面（避免 iframe 边界导致无法拖到屏幕最顶端）。
    // 这里的 DOM 仅作为逻辑载体保持存在，真正可视面板由顶层 PANEL_JS 渲染。
    p.style.display = 'none';
    document.body.appendChild(p);

    const $ = (id) => document.getElementById(id);

    /* ---------- 面板定位：默认左侧吸顶+折叠（V-0.0.26 用户明确要求），可拖拽，位置持久化 ---------- */
    // 换 key V4 让旧版本的右侧/居中坐标失效；用户后续拖动仍保存新位置。
    const POS_KEY = '__BJH_GRABBER_POS_V4__';
    const FOLD_KEY = '__BJH_GRABBER_FOLD_V4__';
    function applyPos() {
      let pos = null;
      try { pos = JSON.parse(localStorage.getItem(POS_KEY) || 'null'); } catch (e) {}
      const pw = p.offsetWidth || 268;
      const ph = p.offsetHeight || 300;
      const left = (pos && Number.isFinite(pos.left))
        ? Math.max(0, Math.min(pos.left, window.innerWidth - pw))
        : 4;  // V-0.0.26 默认左侧吸顶（折叠态仅一条标题栏，不遮挡菜单主体）
      const top = (pos && Number.isFinite(pos.top))
        ? Math.max(0, Math.min(pos.top, window.innerHeight - 40))
        : 4;  // 屏幕最顶端
      p.style.left = left + 'px';
      p.style.top = top + 'px';
      p.style.right = 'auto';
    }
    applyPos();

    // 折叠状态持久化：V-0.0.26 默认折叠（只有一条标题栏，避免遮挡左侧菜单/底部发送区）。
    // 只有用户主动点开（存 '0'=展开）才展开；'1' 或缺失都视为折叠。
    try {
      if (localStorage.getItem(FOLD_KEY) !== '0') {
        $('bjhGBody').classList.add('hide');
        $('bjhGMin').textContent = '+';
      }
    } catch (e) {}

    // 拖拽移动面板；拖动超过阈值则不算点击，避免误触折叠
    (function makeDraggable() {
      const head = $('bjhGHead');
      let dragging = false, moved = false, startX = 0, startY = 0, baseLeft = 0, baseTop = 0;
      head.addEventListener('mousedown', (e) => {
        if (e.button !== 0) return;
        dragging = true; moved = false;
        startX = e.clientX; startY = e.clientY;
        baseLeft = parseFloat(p.style.left) || 0;
        baseTop = parseFloat(p.style.top) || 0;
        e.preventDefault();
      });
      document.addEventListener('mousemove', (e) => {
        if (!dragging) return;
        const dx = e.clientX - startX, dy = e.clientY - startY;
        if (Math.abs(dx) > 3 || Math.abs(dy) > 3) moved = true;
        if (!moved) return;
        const pw = p.offsetWidth || 268;
        p.style.left = Math.max(0, Math.min(baseLeft + dx, window.innerWidth - pw)) + 'px';
        p.style.top = Math.max(0, Math.min(baseTop + dy, window.innerHeight - 40)) + 'px';
      });
      function endDrag() {
        if (!dragging) return;
        dragging = false;
        if (moved) {
          try { localStorage.setItem(POS_KEY, JSON.stringify({
            left: parseFloat(p.style.left), top: parseFloat(p.style.top)
          })); } catch (e) {}
        }
      }
      document.addEventListener('mouseup', endDrag);
      // 鼠标移出 iframe/窗口也结束拖拽，避免卡在拖动状态
      document.addEventListener('mouseleave', endDrag);
      window.addEventListener('blur', endDrag);
      head.addEventListener('click', () => {
        if (moved) { moved = false; return; }  // 刚拖动过，不算折叠点击
        const hidden = $('bjhGBody').classList.toggle('hide');
        $('bjhGMin').textContent = hidden ? '+' : '－';
        try { localStorage.setItem(FOLD_KEY, hidden ? '1' : '0'); } catch (e) {}
        applyPos();  // 折叠后尺寸变化，重新校准边界
      });
      // 窗口尺寸变化时把面板拉回可视区
      window.addEventListener('resize', applyPos);
    })();

    $('bjhGEnabled').checked = cfg.enabled;
    $('bjhGMinMs').value = cfg.refreshMinMs;
    $('bjhGMaxMs').value = cfg.refreshMaxMs;
    $('bjhGAutoGrab').checked = cfg.autoGrab;
    $('bjhGSound').checked = cfg.sound;
    if ($('bjhGVoice')) $('bjhGVoice').checked = !!cfg.voice;

    function syncCfg() {
      cfg.enabled = $('bjhGEnabled').checked;
      // V-0.0.32：清空兜底 4000/8000 → 1000/1000（与放开后的下限一致）
      cfg.refreshMinMs = Math.max(1, Number($('bjhGMinMs').value) || 1000);
      cfg.refreshMaxMs = Math.max(cfg.refreshMinMs, Number($('bjhGMaxMs').value) || 1000);
      // V-0.0.7 反爬：面板填太小也强制回弹到下限，并把回弹后的真实值写回输入框，
      // 否则用户看到"填 100 却在跑 5000"的错觉（历史 bug）。
      if (clampAntiCrawl()) {
        $('bjhGMinMs').value = cfg.refreshMinMs;
        $('bjhGMaxMs').value = cfg.refreshMaxMs;
        log('🛡 反爬保护：间隔被强制提升到 ' + cfg.refreshMinMs + '~' + cfg.refreshMaxMs + 'ms（防封禁）', 'warn');
      }
      cfg.autoGrab = $('bjhGAutoGrab').checked;
      cfg.sound = $('bjhGSound').checked;
      if ($('bjhGVoice')) cfg.voice = $('bjhGVoice').checked;
      // 持久化用户勾选，避免 iframe 重新注入后被默认值覆盖（"自动抢单勾选又被取消"）
      try { localStorage.setItem(CFG_KEY, JSON.stringify({
        _v: CFG_VER,
        enabled: cfg.enabled, refreshMinMs: cfg.refreshMinMs, refreshMaxMs: cfg.refreshMaxMs,
        autoGrab: cfg.autoGrab, sound: cfg.sound, voice: cfg.voice
      })); } catch (e) {}
      // V-0.0.16：用户勾选"自动运行"= 开/关整个助手(panelOn)，不再被让位状态误判。
      if (cfg.enabled && !state.panelOn) start();
      else if (!cfg.enabled && state.panelOn) stop();
      else if (state.panelOn && state.running && isSchedOwner()) scheduleRefresh();
    }
    ['bjhGEnabled', 'bjhGMinMs', 'bjhGMaxMs', 'bjhGAutoGrab', 'bjhGSound', 'bjhGVoice'].forEach(id => {
      const el = $(id);
      if (el) el.addEventListener('change', syncCfg);
    });
    $('bjhGRefresh').addEventListener('click', () => doRefresh(true));
    $('bjhGGrab').addEventListener('click', () => tryGrab(true));

    renderState(); renderStats(); renderLog();
  }

  // iframe 内的面板 DOM 仅作为逻辑载体（保持原有渲染可供自检），
  // 真正的可视面板在顶层页面，这里把状态推送给顶层，由顶层渲染。
  function pushState() {
    try {
      // 供 Python 侧只读诊断直接读取当前状态（不改变任何抢单行为）
      window.__BJH_STATE_SNAP__ = {
        running: state.running,
        stats: { refresh: state.stats.refresh, found: state.stats.found,
                 attempts: state.stats.attempts, grabs: state.stats.grabs,
                 scan: state.stats.scan, startAt: state.stats.startAt },
        probeMode: state.probeMode,
        lastRealGrabSeenAt: state.lastRealGrabSeenAt,
        grabbed: state.grabbed.slice(0, 5),
        typeStats: state.typeStats,
        bodyLen: (document.body && document.body.innerText || '').length,
        logs: state.logs.slice(0, 80),
        // ★ 存活与节奏诊断（V-0.0.52）
        alive: !!window.__BJH_GRABBER_RUNNING__,
        injectCount: state.injectCount,
        lastRefreshAt: state.lastRefreshAt,
        lastRefreshAgo: state.lastRefreshAt ? (Date.now() - state.lastRefreshAt) : -1,
        effMinMs: effectiveInterval().min,
        effMaxMs: effectiveInterval().max
      };
    } catch (e) {}
    saveStateThrottled();

    // V-0.0.16：只有持有调度权的抢单实例(panelOn && !yielded && isSchedOwner)
    // 才把"面板运行态 + 统计"广播到同源 localStorage。人工介入的非抢单页没有
    // 抢单 iframe，收不到本 frame 的 postMessage，靠 storage 事件读这里保持
    // "运行中"并同步统计；非 owner 实例不写，避免用旧/空状态覆盖 owner 快照。
    if (!state.yielded && isSchedOwner()) {
      try {
        const _st = window.__BJH_STATE_SNAP__ || {};
        localStorage.setItem(PANEL_SYNC_KEY, JSON.stringify({
          at: Date.now(),
          runId: cfg.runId || '',
          accountType: cfg.accountType || '',
          // 面板显示态：始终"助手已启用"；只有用户主动点"结束"才 false。
          panelActive: state.panelOn,
          // 刷新任务执行态（仅供诊断/副标签，不决定面板主状态）。
          refreshActive: state.running,
          stats: _st.stats || {},
          probeMode: state.probeMode,
          grabbed: _st.grabbed || [],
          typeStats: _st.typeStats || {},
          bodyLen: _st.bodyLen || 0,
          logs: _st.logs || [],
          lastRefreshAgo: _st.lastRefreshAgo,
          effMinMs: _st.effMinMs, effMaxMs: _st.effMaxMs,
          cfg: { enabled: cfg.enabled, refreshMinMs: cfg.refreshMinMs, refreshMaxMs: cfg.refreshMaxMs,
                 autoGrab: cfg.autoGrab, sound: cfg.sound, voice: cfg.voice, grabScanMs: cfg.grabScanMs,
                 announceGapMs: cfg.announceGapMs, announceDurationMs: cfg.announceDurationMs,
                 announceMsgText: cfg.announceMsgText, accountType: cfg.accountType,
                 effMinMs: effectiveInterval().min, effMaxMs: effectiveInterval().max,
                 antiCrawlEnabled: !!cfg.antiCrawlEnabled, restEveryN: cfg.restEveryN,
                 refreshFloorMs: cfg.refreshFloorMs },
          antiCrawl: { enabled: !!cfg.antiCrawlEnabled, resting: !!state.resting,
                       restUntil: state.restUntil || 0,
                       restLeftMs: state.resting ? Math.max(0, state.restUntil - Date.now()) : 0,
                       streak: state.refreshStreak || 0,
                       everyN: Math.max(1, Number(cfg.restEveryN) || 10),
                       degradeLevel: state.degradeLevel || 0,
                       cleanStreak: state.cleanStreak || 0,
                       recoverAfterN: Math.max(1, Number(cfg.recoverAfterN) || 8) }
        }));
      } catch (e) {}
    }

    try {
      window.top.postMessage({
        __bjhSource: 'grabber-frame',
        __bjhState: {
          panelActive: state.panelOn,
          running: state.running,
          stats: { refresh: state.stats.refresh, found: state.stats.found,
                   attempts: state.stats.attempts, grabs: state.stats.grabs,
                   scan: state.stats.scan, startAt: state.stats.startAt },
          probeMode: state.probeMode,
          lastRealGrabSeenAt: state.lastRealGrabSeenAt,
          grabbed: state.grabbed.slice(0, 5),
          typeStats: state.typeStats,
          logs: state.logs.slice(0, 80),
          // ★ 上次真实刷新距今毫秒数 + 注入序号：面板可见，避免"数字对不上"的困惑
          lastRefreshAgo: state.lastRefreshAt ? (Date.now() - state.lastRefreshAt) : -1,
          injectCount: state.injectCount,
          cfg: { enabled: cfg.enabled, refreshMinMs: cfg.refreshMinMs,
                 refreshMaxMs: cfg.refreshMaxMs, autoGrab: cfg.autoGrab, sound: cfg.sound,
                 voice: cfg.voice, grabScanMs: cfg.grabScanMs,
                 announceGapMs: cfg.announceGapMs, announceDurationMs: cfg.announceDurationMs,
                 announceMsgText: cfg.announceMsgText, accountType: cfg.accountType,
                 effMinMs: effectiveInterval().min, effMaxMs: effectiveInterval().max,
                 antiCrawlEnabled: !!cfg.antiCrawlEnabled, restEveryN: cfg.restEveryN,
                 refreshFloorMs: cfg.refreshFloorMs },
          // ★ V-0.0.7 反爬：休息状态推送给顶层面板显示
          antiCrawl: { enabled: !!cfg.antiCrawlEnabled, resting: !!state.resting,
                       restUntil: state.restUntil || 0,
                       restLeftMs: state.resting ? Math.max(0, state.restUntil - Date.now()) : 0,
                       streak: state.refreshStreak || 0,
                       everyN: Math.max(1, Number(cfg.restEveryN) || 10),
                       // V-0.0.9 自适应降速等级
                       degradeLevel: state.degradeLevel || 0,
                       cleanStreak: state.cleanStreak || 0,
                       recoverAfterN: Math.max(1, Number(cfg.recoverAfterN) || 8) }
        }
      }, '*');
    } catch (e) {}
  }
  function renderState() {
    const s = document.getElementById('bjhGState');
    const d = document.getElementById('bjhGDot');
    if (s && d) {
      // V-0.0.16：面板主状态看 panelOn（助手启用态），不受"让出刷新调度权"影响。
      s.textContent = state.panelOn ? '运行中' : '已停止';
      d.classList.toggle('on', state.panelOn);
    }
    pushState();
  }
  function renderStats() {
    const el = document.getElementById('bjhGStats');
    const mins = state.stats.startAt ? Math.floor((Date.now() - state.stats.startAt) / 60000) : 0;
    if (el) {
      // 显示用户填写的间隔值，与输入框保持一致（填多少显示多少）
      const iv = state.probeMode
        ? `${cfg.probeMinMs}~${cfg.probeMaxMs}ms（低频探测）`
        : `${cfg.refreshMinMs}~${cfg.refreshMaxMs}ms`;
      const annIv = cfg.voice
        ? `播报 <b>${cfg.accountType ? (cfg.accountType + '账号') : '本账号'}</b> · <b>${Math.round((cfg.announceGapMs || 10000) / 1000)}</b> 秒/次 · 持续 <b>${Math.round((cfg.announceDurationMs || 60000) / 1000)}</b> 秒`
        : '播报 <b>已关闭</b>';
      // V-0.0.7 反爬状态：休息中显示倒计时，否则显示距下次长休息还差几次刷新
      const everyN = Math.max(1, Number(cfg.restEveryN) || 10);
      // V-0.0.9：降速等级（L0 正常 / L1~L3 降速中，附恢复进度）
      const lv = state.degradeLevel || 0;
      const lvTxt = lv === 0 ? '正常'
        : `L${lv} 降速中(${Math.round(_degradeExtraMs() / 1000)}s) · 恢复 ${state.cleanStreak || 0}/${cfg.recoverAfterN || 8}`;
      const antiIv = !cfg.antiCrawlEnabled ? ''
        : state.resting
          ? `🛡 <b style="color:#e67e22">反爬休息中</b> · 剩余 <b>${Math.ceil(Math.max(0, state.restUntil - Date.now()) / 1000)}</b> 秒 · 期间不刷新`
          : `🛡 反爬保护 · 已刷 <b>${state.refreshStreak || 0}/${everyN}</b> 次 · 状态 <b style="color:${lv ? '#e67e22' : '#2e7d32'}">${lvTxt}</b>`;
      // 扫描频率（次/秒）：比累计次数更能说明"扫得密不密"。
      // 累计「扫描」数与「刷新」数本来就不是同一量纲（刷新=重新拉列表，
      // 扫描=在当前列表里找抢单按钮），直接并列会让人误以为两个数该相等。
      const elapsed = state.stats.startAt ? (Date.now() - state.stats.startAt) / 1000 : 0;
      const scanRate = elapsed > 1 ? (state.stats.scan / elapsed) : 0;
      const typeTop = Object.keys(state.typeStats || {})
        .sort((a, b) => (state.typeStats[b] || 0) - (state.typeStats[a] || 0)).slice(0, 2)
        .map(k => k + ' ' + state.typeStats[k]).join(' · ') || '暂无';
      const ago = state.lastRefreshAt ? (Date.now() - state.lastRefreshAt) : -1;
      const agoTxt = (ago >= 0) ? (ago < 1000 ? '刚刚' : Math.round(ago / 1000) + ' 秒前') : '—';
      const scanIv = Math.round((cfg.grabScanMs || 250));
      el.innerHTML =
        `<span title="刷新=真实点击刷新按钮的次数（间隔 ${cfg.refreshMinMs}~${cfg.refreshMaxMs}ms）">刷新 <b>${state.stats.refresh}</b></span> · `
        + `<span title="扫描=每 ${scanIv}ms 在当前列表里找一次可抢订单（${scanRate.toFixed(1)} 次/秒），比刷新密得多，属正常">扫描 <b>${scanRate.toFixed(1)}</b>次/秒</span> · `
        + `<span title="发现=识别到可点击抢单按钮的次数">发现 <b>${state.stats.found}</b></span><br>`
        + `已抢到 <b>${state.stats.grabs}</b> 题 · 点击 <b>${state.stats.attempts || 0}</b> 次 · 已运行 <b>${mins}</b> 分钟<br>间隔 ${iv} · 上次刷新 ${agoTxt}<br>${annIv}`
        + (antiIv ? `<br>${antiIv}` : '')
        + `<br><span class="bjh-g-types" title="按历史确认次数统计的题目类型">类型 ${String(typeTop).replace(/</g, '&lt;')}</span>`;
    }
    // V-0.0.57 性能：renderStats 每次刷新（快至 100ms）都会调用，
    // 而 pushState 要构造大状态对象 + 跨 frame postMessage 给顶层面板。
    // 这里节流到 300ms 一次，显示延迟不超过 0.3 秒用户无感；
    // 抢单确认 / ping 等需要实时性的路径仍直接调 pushState()，不受影响。
    pushStateThrottled();
  }
  let _pushTimer = null;
  function pushStateThrottled() {
    if (_pushTimer) return;
    _pushTimer = setTimeout(() => { _pushTimer = null; pushState(); }, 300);
  }
  // 已抢到题目列表：显示最近 3 条（题目摘要 + 时间），方便确认抢到了什么
  function renderGrabbed() {
    const el = document.getElementById('bjhGGrabbed');
    if (!el) return;
    const list = state.grabbed || [];
    if (!list.length) {
      el.innerHTML = `已抢到题目 <b>${state.stats.grabs}</b> 道 <span class="empty">· 暂无</span>`;
      return;
    }
    el.innerHTML = `已抢到题目 <b>${state.stats.grabs}</b> 道` +
      list.slice(0, 3).map(g =>
        `<div class="row">${g.time} ${String(g.title).replace(/</g, '&lt;')}</div>`).join('');
  }
  function renderLog() {
    const el = document.getElementById('bjhGLog');
    if (el) {
      el.innerHTML = state.logs.map(x =>
        `<div class="${x.type}">${x.time} ${x.msg.replace(/</g, '&lt;')}</div>`).join('');
      el.scrollTop = 0;
    }
    pushState();
  }

  // 接收顶层面板的指令：启停 / 刷新 / 抢单 / 改配置
  window.addEventListener('message', (e) => {
    const d = e.data;
    if (!d || d.__bjhSource !== 'grabber-panel') return;
    const c = d.cfg || {};
    switch (d.__bjhCmd) {
      case 'ping': pushState(); break;
      case 'toggle': toggle(); break;
      case 'start': if (!state.panelOn) start(); break;
      case 'stop': if (state.panelOn) stop(); break;
      case 'refresh': doRefresh(true); break;
      case 'grab': tryGrab(true); break;
      case 'setCfg':
        cfg.enabled = !!c.enabled;
        // V-0.0.32：清空兜底 4000/8000 → 1000/1000（与放开后的下限一致）
        cfg.refreshMinMs = Math.max(1, Number(c.refreshMinMs) || 1000);
        cfg.refreshMaxMs = Math.max(cfg.refreshMinMs, Number(c.refreshMaxMs) || 1000);
        // V-0.0.7 反爬：顶层面板 setCfg 同样强制回弹到硬下限
        clampAntiCrawl();
        cfg.autoGrab = !!c.autoGrab;
        cfg.sound = !!c.sound;
        if ('voice' in c) cfg.voice = !!c.voice;
        try { localStorage.setItem(CFG_KEY, JSON.stringify({
          _v: CFG_VER,
          enabled: cfg.enabled, refreshMinMs: cfg.refreshMinMs, refreshMaxMs: cfg.refreshMaxMs,
          autoGrab: cfg.autoGrab, sound: cfg.sound, voice: cfg.voice
        })); } catch (e2) {}
        // V-0.0.16：统一按 panelOn（助手启停意图）判断，让位状态不误触发。
        if (cfg.enabled && !state.panelOn) start();
        else if (!cfg.enabled && state.panelOn) stop();
        else if (state.panelOn && state.running && isSchedOwner()) scheduleRefresh();
        break;
    }
    pushState();
  });

  document.addEventListener('keydown', (e) => {
    if (!e.altKey || e.ctrlKey || e.metaKey) return;
    const k = (e.key || '').toLowerCase();
    if (k === 's') { e.preventDefault(); toggle(); }
    else if (k === 'r') { e.preventDefault(); doRefresh(true); }
    else if (k === 'g') { e.preventDefault(); tryGrab(true); }
  });

  setInterval(renderStats, 3000);
  buildPanel();
  log('已注入并启动。Alt+S 启停，Alt+R 刷新，Alt+G 抢单。');
  start();

  // Python 守护循环确认「咨询会话页已打开」后调用：只有这里才真正计入抢到。
  // 播报由会话页写 localStorage 信号、顶层面板接收完成（跨 tab 也不漏）。
  window.__bjhConfirmStats = (payload) => {
    const d = payload || {};
    state.stats.grabs++;
    state.lastGrabAt = Date.now();
    state.grabbed.unshift({
      time: new Date().toLocaleTimeString('zh-CN', { hour12: false }),
      title: String(d.title || '').slice(0, 50),
      subject: d.subject || '', qtype: d.qtype || ''
    });
    if (state.grabbed.length > 5) state.grabbed.pop();
    if (d.typeStats && typeof d.typeStats === 'object') state.typeStats = d.typeStats;
    log('✅ 会话页已打开，确认抢到第 ' + state.stats.grabs + ' 单 ✔ ' + (d.title || ''), 'ok');
    renderStats(); renderGrabbed(); pushState();
    try { localStorage.removeItem('__BJH_PENDING_GRAB__'); } catch (e) {}
    return { ok: true, grabs: state.stats.grabs };
  };

  // 暴露给 Python 读取状态（也便于自检红线关键词是否注入）
  window.__BJH_GRABBER_STATS__ = () => JSON.stringify(state.stats);
  window.__BJH_REDLINE_KWS__ = cfg.redlineKeywords || [];

  // V-0.0.17：人工切回抢单页时，Python 守护检测到本 frame 存活但处于让位态
  // (yielded)就调用本方法，主动夺回调度权、恢复本页刷新。
  // 幂等：已持有调度权且正常刷新时返回 false，不做任何打断。
  // 只在用户主动切回该抢单页、且该 page 有焦点时才由 Python 调用，避免多 tab
  // 反复夺权抖动。
  window.__bjhReclaim = () => {
    if (!state.panelOn) return false;                 // 用户已主动结束，不复活
    if (!state.yielded && state.running && isSchedOwner()) return false; // 已在正常刷新
    state.yielded = false;
    if (state.schedWatchdog) { clearInterval(state.schedWatchdog); state.schedWatchdog = null; }
    log('人工已切回本抢单页，助手恢复刷新任务', 'ok');
    start();
    return true;
  };
})()
"""

# ============================================================
#  顶层可视面板（注入到主页面，而非跨域 iframe）
#  抢单 iframe 里的 DOM 只作为逻辑载体并隐藏；真正给用户看的面板在这里。
#  两者通过 window.postMessage 通信：
#   - 面板 → iframe：{__bjhSource:'grabber-panel', __bjhCmd:'toggle'|'refresh'|...}
#   - iframe → 面板：{__bjhSource:'grabber-frame', __bjhState:{...}}
#  因为面板在顶层页面，top:0 就是浏览器内容区最顶端，可拖到任意位置。
# ============================================================
TOP_PANEL_JS = r"""
(() => {
  if (window.__BJH_TOP_PANEL__) return;
  window.__BJH_TOP_PANEL__ = true;

  const POS_KEY = '__BJH_GRABBER_POS_V4__';
  const FOLD_KEY = '__BJH_GRABBER_FOLD_V4__';

  /* V-0.0.31：记录人工最后交互的标签页（真实 pointerdown/keydown 事件）。
     不用 document.hasFocus()/visibilityState——多 tab 下二者恒为 True/visible，判据失效。
     服务开新抢单 tab 会被浏览器自动激活；开完后读取本标记把人工最后看的 tab 归位，
     实现"人工介入停留在哪就默认在哪个页面"。只在开新 tab 时归位一次，日常刷新绝不调用。
     V-0.0.31 关键修复：写入每个 tab 独有的 sessionStorage id（__BJH_TAB_UID__），
     Python 归位时按 uid 精确匹配【唯一】tab，杜绝多个相似 URL 造成归位错 tab/来回跳。 */
  try {
    let _tabUid = null;
    try {
      _tabUid = sessionStorage.getItem('__BJH_TAB_UID__');
      if (!_tabUid) {
        _tabUid = String(Date.now()) + '-' + String(Math.random()).slice(2, 10);
        sessionStorage.setItem('__BJH_TAB_UID__', _tabUid);
      }
    } catch (e) {}
    const markHuman = () => {
      try {
        localStorage.setItem('__BJH_HUMAN_LAST_TAB__',
          JSON.stringify({ url: location.href, ts: Date.now(), uid: _tabUid }));
      } catch (e) {}
    };
    document.addEventListener('pointerdown', markHuman, true);
    document.addEventListener('keydown', markHuman, true);
  } catch (e) {}

  const CSS = `
  #bjh-grabber-panel{position:fixed;width:268px;z-index:2147483646;
    font:12px/1.5 -apple-system,"Microsoft YaHei",sans-serif;color:#e8e8e8;
    background:rgba(22,24,32,.94);border:1px solid #3a3f4d;border-radius:10px;
    box-shadow:0 8px 30px rgba(0,0,0,.4);overflow:hidden;user-select:none;}
  #bjh-grabber-panel *{box-sizing:border-box;}
  .bjh-g-head{display:flex;align-items:center;gap:6px;padding:9px 11px;cursor:move;
    background:linear-gradient(90deg,#2b6cf5,#4a8cff);color:#fff;}
  .bjh-g-head:active{cursor:grabbing;}
  .bjh-g-head b{font-size:13px;flex:1;}
  .bjh-g-dot{width:7px;height:7px;border-radius:50%;background:#ff5f5f;box-shadow:0 0 6px #ff5f5f;}
  .bjh-g-dot.on{background:#4ade80;box-shadow:0 0 6px #4ade80;}
  .bjh-g-state{font-size:11px;opacity:.9;}
  .bjh-g-min{font-size:14px;opacity:.8;min-width:14px;text-align:center;}
  .bjh-g-body{padding:10px 11px 11px;}
  .bjh-g-body.hide{display:none;}
  .bjh-g-row{display:flex;align-items:center;justify-content:space-between;gap:8px;margin-bottom:8px;}
  .bjh-g-row>span:first-child{color:#b9c0cc;white-space:nowrap;}
  .bjh-g-row input[type=number]{width:68px;background:#2a2e38;border:1px solid #454b59;color:#fff;
    border-radius:4px;padding:3px 5px;font-size:11px;text-align:center;}
  .bjh-g-row input[type=checkbox]{accent-color:#4a8cff;width:15px;height:15px;}
  .bjh-g-stats{background:#20242e;border-radius:6px;padding:7px 8px;margin:6px 0 8px;
    font-size:11px;color:#9fe0b0;line-height:1.7;}
  .bjh-g-types{display:block;max-width:100%;overflow:hidden;text-overflow:ellipsis;
    white-space:nowrap;color:#9db8d8;}
  .bjh-g-grabbed{background:#1b2733;border:1px solid #2b3d4f;border-radius:6px;padding:6px 8px;
    margin:0 0 8px;font-size:10px;color:#cfe3ff;line-height:1.65;}
  .bjh-g-grabbed b{color:#7ee2a8;}
  .bjh-g-grabbed .row{white-space:nowrap;overflow:hidden;text-overflow:ellipsis;color:#a9c4de;}
  .bjh-g-grabbed .empty{color:#7f8896;}
  .bjh-g-btns{display:flex;gap:6px;margin-bottom:8px;}
  .bjh-g-btns button{flex:1;border:0;border-radius:5px;padding:6px 0;cursor:pointer;
    font-size:11px;font-weight:600;}
  #bjhGRefresh{background:#313747;color:#dfe4ee;}
  #bjhGGrab{background:#e5484d;color:#fff;}
  .bjh-g-ctrl{margin-bottom:6px;}
  #bjhGStart{background:#2f9e5e;color:#fff;}
  #bjhGPause{background:#c9912f;color:#fff;}
  #bjhGEnd{background:#5a6472;color:#fff;}
  #bjhGQuit{background:#b23b3b;color:#fff;}
  /* V-0.0.32：高频刷新封号风险提示（间隔<5000ms时显示） */
  .bjh-g-risk{background:#3a2410;border:1px solid #8a5a1f;color:#ffb35c;
    border-radius:5px;padding:5px 7px;margin:-3px 0 8px;font-size:10px;line-height:1.5;}
  /* V-0.0.31：标题栏常驻退出按钮——面板默认折叠时也能一键退出，不必先展开 */
  #bjhGQuitTop{background:#b23b3b;color:#fff;border:0;border-radius:4px;
    font-size:11px;font-weight:700;padding:2px 6px;cursor:pointer;margin-left:2px;}
  .bjh-g-log{height:96px;overflow:auto;background:#171a21;border:1px solid #303541;border-radius:6px;
    padding:5px 7px;font-size:10px;line-height:1.6;color:#98a1b0;}
  .bjh-g-log div{white-space:nowrap;overflow:hidden;text-overflow:ellipsis;}
  .bjh-g-log .ok{color:#5ddc8c}.bjh-g-log .hit{color:#ffd166}.bjh-g-log .warn{color:#ff8a8a}
  .bjh-g-log .info{color:#8fb8e8}.bjh-g-log .idle{color:#9aa4b2}
  .bjh-g-foot{margin-top:6px;font-size:10px;color:#6f7787;text-align:center;}
  `;

  // 注入样式（避免重复）
  let style = document.getElementById('bjh-grabber-style-top');
  if (!style) {
    style = document.createElement('style');
    style.id = 'bjh-grabber-style-top';
    style.textContent = CSS;
    document.head.appendChild(style);
  }

  const p = document.createElement('div');
  p.id = 'bjh-grabber-panel';
  p.innerHTML = `
    <div class="bjh-g-head" id="bjhGHead">
      <span class="bjh-g-dot" id="bjhGDot"></span>
      <b>抢单助手</b>
      <span class="bjh-g-state" id="bjhGState">已停止</span>
      <button id="bjhGQuitTop" title="退出本账号抢单服务">退出</button>
      <span class="bjh-g-min" id="bjhGMin">－</span>
    </div>
    <div class="bjh-g-body" id="bjhGBody">
      <label class="bjh-g-row"><span>自动运行</span><input type="checkbox" id="bjhGEnabled"></label>
      <div class="bjh-g-row"><span>刷新间隔(ms)</span><span>
        <input type="number" id="bjhGMinMs" min="1000" step="100"> ~
        <input type="number" id="bjhGMaxMs" min="1000" step="100">
      </span></div>
      <div class="bjh-g-risk" id="bjhGRisk" style="display:none">⚠ 间隔低于 5000ms 属高频刷新，有被平台风控封禁的风险（历史教育账号曾被封一天），请谨慎</div>
      <label class="bjh-g-row"><span>自动抢单</span><input type="checkbox" id="bjhGAutoGrab"></label>
      <label class="bjh-g-row"><span>提示音</span><input type="checkbox" id="bjhGSound"></label>
      <label class="bjh-g-row"><span>语音播报</span><input type="checkbox" id="bjhGVoice"></label>
      <div class="bjh-g-stats" id="bjhGStats"></div>
      <div class="bjh-g-grabbed" id="bjhGGrabbed"></div>
      <div class="bjh-g-btns bjh-g-ctrl">
        <button id="bjhGStart">▶ 开始</button>
        <button id="bjhGPause">⏸ 暂停</button>
        <button id="bjhGEnd">⏹ 结束</button>
      </div>
      <div class="bjh-g-btns">
        <button id="bjhGRefresh">立即刷新</button>
        <button id="bjhGGrab">立即抢单</button>
      </div>
      <div class="bjh-g-btns">
        <button id="bjhGQuit">退出本账号</button>
      </div>
      <div class="bjh-g-log" id="bjhGLog"></div>
      <div class="bjh-g-foot">Alt+S 启停 · Alt+R 刷新 · Alt+G 抢单</div>
    </div>`;
  document.body.appendChild(p);

  const $ = (id) => document.getElementById(id);

  /* V-0.0.31：退出本账号——去掉原生 confirm（会弹窗、时序卡住导致"点了没退出"）。
     改为 3 秒内连续点两次确认：第一次按钮变"再点一次确认退出"，第二次真正退出。
     纯界面交互、无弹窗，两个退出入口（标题栏 + 折叠区）共用。 */
  let _quitArmedAt = 0;
  function doQuit() {
    const now = Date.now();
    if (now - _quitArmedAt > 3000) {
      _quitArmedAt = now;
      const btns = [$('bjhGQuit'), $('bjhGQuitTop')].filter(Boolean);
      btns.forEach(b => { b.textContent = '再点一次确认'; b.style.background = '#ff8a3d'; });
      try { annStop('3 秒内再点一次退出以确认'); } catch (e) {}
      setTimeout(() => {
        if (Date.now() - _quitArmedAt >= 3000) {
          btns.forEach(b => {
            if (b.id === 'bjhGQuit') b.textContent = '退出本账号';
            else b.textContent = '退出';
            b.style.background = '#b23b3b';
          });
        }
      }, 3100);
      return;
    }
    _quitArmedAt = 0;
    try { annStop('本账号服务正在退出…'); } catch (e) {}
    try { if (window.__bjhQuit) window.__bjhQuit(); } catch (e) {}
  }

  /* ---------- 定位：默认左侧吸顶+折叠（V-0.0.26 用户明确要求），可拖拽，位置持久化 ---------- */
  function applyPos() {
    let pos = null;
    try { pos = JSON.parse(localStorage.getItem(POS_KEY) || 'null'); } catch (e) {}
    const pw = p.offsetWidth || 268;
    const ph = p.offsetHeight || 300;
    const left = (pos && Number.isFinite(pos.left))
      ? Math.max(0, Math.min(pos.left, window.innerWidth - pw))
      : 4;  // V-0.0.26 默认左侧吸顶（折叠态仅一条标题栏，不遮挡菜单主体）
    const top = (pos && Number.isFinite(pos.top))
      ? Math.max(0, Math.min(pos.top, window.innerHeight - 40))
      : 4;  // 屏幕最顶端（浏览器内容区顶部）
    p.style.left = left + 'px';
    p.style.top = top + 'px';
  }
  applyPos();

  // V-0.0.26 默认折叠：只有一条 34px 标题栏，不遮挡左侧菜单主体/底部发送区。
  // 只有用户主动点开（存 '0'=展开）才展开；'1' 或缺失都视为折叠。
  try {
    if (localStorage.getItem(FOLD_KEY) !== '0') {
      $('bjhGBody').classList.add('hide');
      $('bjhGMin').textContent = '+';
    }
  } catch (e) {}

  (function makeDraggable() {
    const head = $('bjhGHead');
    const foldBtn = $('bjhGMin');
    const quitTop = $('bjhGQuitTop');
    let dragging = false, sx = 0, sy = 0, bl = 0, bt = 0;

    function toggleFold() {
      const hidden = $('bjhGBody').classList.toggle('hide');
      foldBtn.textContent = hidden ? '+' : '－';
      try { localStorage.setItem(FOLD_KEY, hidden ? '1' : '0'); } catch (e) {}
      applyPos();
    }

    // 双保险 1：+/－ 符号独立点击，完全不受拖拽逻辑影响
    foldBtn.addEventListener('mousedown', (e) => e.stopPropagation());
    foldBtn.addEventListener('click', (e) => { e.stopPropagation(); toggleFold(); });
    // V-0.0.31：标题栏退出按钮独立点击，不触发拖拽（与折叠按钮同款双保险）
    if (quitTop) {
      quitTop.addEventListener('mousedown', (e) => e.stopPropagation());
      quitTop.addEventListener('click', (e) => { e.stopPropagation(); doQuit(); });
    }

    head.addEventListener('mousedown', (e) => {
      if (e.button !== 0) return;
      dragging = true;
      sx = e.clientX; sy = e.clientY;
      bl = parseFloat(p.style.left) || 0;
      bt = parseFloat(p.style.top) || 0;
      e.preventDefault();
    });
    document.addEventListener('mousemove', (e) => {
      if (!dragging) return;
      const dx = e.clientX - sx, dy = e.clientY - sy;
      if (Math.abs(dx) < 3 && Math.abs(dy) < 3) return;
      const pw = p.offsetWidth || 268;
      p.style.left = Math.max(0, Math.min(bl + dx, window.innerWidth - pw)) + 'px';
      p.style.top = Math.max(0, Math.min(bt + dy, window.innerHeight - 40)) + 'px';
    });
    // 双保险 2：用 mousedown→mouseup 的位移判断点击 vs 拖动，不依赖 click 事件
    function finishDrag(e) {
      if (!dragging) return;
      dragging = false;
      if (!e || !Number.isFinite(e.clientX)) return;  // blur 放弃
      const dx = Math.abs(e.clientX - sx), dy = Math.abs(e.clientY - sy);
      if (dx < 4 && dy < 4) {
        toggleFold();   // 位移很小 = 点击标题栏 = 折叠/展开
      } else {
        try { localStorage.setItem(POS_KEY, JSON.stringify({
          left: parseFloat(p.style.left), top: parseFloat(p.style.top)
        })); } catch (e2) {}
      }
    }
    document.addEventListener('mouseup', finishDrag);
    window.addEventListener('blur', (e) => { if (dragging) { dragging = false; } });
    window.addEventListener('resize', applyPos);
  })();

  /* ---------- 与抢单 iframe 通信 ---------- */
  // 向所有 frame 广播指令（抢单 iframe 会响应，其它 frame 忽略）
  function send(cmd, cfg) {
    const msg = { __bjhSource: 'grabber-panel', __bjhCmd: cmd };
    if (cfg) msg.cfg = cfg;
    try {
      window.postMessage(msg, '*');  // 顶层自身
      for (let i = 0; i < frames.length; i++) {
        try { frames[i].postMessage(msg, '*'); } catch (e) {}
      }
    } catch (e) {}
  }

  /* ---------- 语音播报（Web Speech API，无需额外依赖） ---------- */
  // 两类提醒（用户要求）：
  //   ① newOrder  抢到新单 → 「教育账号抢到新订单，请及时处理。」
  //   ② newMessage 会话里有人发消息但一直没回复 → 「教育账号有未回复消息，请及时处理。」
  // 账号类型前缀在【顶层】统一加一次（annStart），下层事件只传基础文案，
  // 避免多处拼接造成「教育账号教育账号…」重复前缀。
  // 节奏：每 10 秒播一次，连续播 1 分钟（=6 次）后自动停；
  // 期间"已处理"立即停止：抢单提醒遇人工介入即停，消息提醒必须真发出回复才停。
  // 播报放在顶层页面：iframe 刷新会重建，调度放这里才不会被刷新打断。
  const ANN_GAP = 10000, ANN_DURATION = 60000;
  const ANN_TEXT_ORDER = '抢到新订单，请及时处理。';
  const ANN_TEXT_MSG = '有未回复消息，请及时处理。';
  const ann = { active: false, kind: '', seq: 0, step: 0, max: 6, gapMs: ANN_GAP, durMs: ANN_DURATION,
                deadline: 0, stopOnInteract: true, cfgGap: ANN_GAP, cfgDur: ANN_DURATION,
                cfgMsgText: ANN_TEXT_MSG, cfgAccountType: '', text: ANN_TEXT_ORDER, timer: null, guard: null };
  window.__BJH_ANN_LOG__ = [];

  // 取账号类型：优先 iframe 推来的 cfg → 同源 localStorage（跨标签页共享）→ 无
  function accType() {
    let t = '';
    try { t = String(ann.cfgAccountType || '').trim(); } catch (e) {}
    if (!t) {
      try { t = String(localStorage.getItem('__BJH_ACCOUNT_TYPE__') || '').trim(); } catch (e) {}
    }
    return t;
  }
  // 加账号类型前缀；已带前缀则不重复加（幂等）
  function withAccPrefix(text) {
    const s = String(text || '');
    const t = accType();
    if (!t) return s;
    const p = t + '账号';
    if (s.indexOf(p) === 0) return s;
    return p + s;
  }

  function annLog(msg) {
    const t = new Date().toLocaleTimeString('zh-CN', { hour12: false });
    window.__BJH_ANN_LOG__.unshift({ time: t, msg: String(msg) });
    if (window.__BJH_ANN_LOG__.length > 4) window.__BJH_ANN_LOG__.pop();
    const el = $('bjhGLog');
    if (el) {
      const d = document.createElement('div');
      d.className = 'ok';
      d.textContent = t + ' ' + msg;
      el.insertBefore(d, el.firstChild);
      while (el.children.length > 80) el.removeChild(el.lastChild);
    }
    // 顶层页面同一 context 内也有 __bjhPanelLog 绑定 → 播报日志同样进后台输出日志
    try {
      if (typeof window.__bjhPanelLog === 'function') window.__bjhPanelLog(t, msg, 'ok');
    } catch (e) {}
    console.log('[抢单助手·播报]', t, msg);
  }

  // 中文语音优先（Chrome 首次 getVoices() 可能为空，等 voiceschanged 后自然取到）
  function annPickVoice() {
    try {
      const SS = window.speechSynthesis;
      if (!SS) return null;
      const vs = SS.getVoices() || [];
      return vs.find(v => /^zh[-_]?(CN|Hans)/i.test(v.lang || ''))
          || vs.find(v => /chinese|中文|普通话|xiaoxiao|huihui|yaoyao|tingting/i
                          .test((v.name || '') + ' ' + (v.lang || '')))
          || null;
    } catch (e) { return null; }
  }

  // 没有可用语音合成时的兜底：两短一长蜂鸣，保证"听得见"
  function annFallbackBeep() {
    try {
      const AC = window.AudioContext || window.webkitAudioContext;
      if (!AC) return;
      const ctx = new AC();
      [[880, 0.00], [880, 0.28], [1320, 0.56]].forEach(([f, at]) => {
        const o = ctx.createOscillator(), g = ctx.createGain();
        o.connect(g); g.connect(ctx.destination);
        o.type = 'sine'; o.frequency.setValueAtTime(f, ctx.currentTime + at);
        const dur = at > 0.5 ? 0.36 : 0.16;
        g.gain.setValueAtTime(0.0001, ctx.currentTime + at);
        g.gain.exponentialRampToValueAtTime(0.18, ctx.currentTime + at + 0.02);
        g.gain.exponentialRampToValueAtTime(0.0001, ctx.currentTime + at + dur);
        o.start(ctx.currentTime + at); o.stop(ctx.currentTime + at + dur + 0.02);
      });
      setTimeout(() => { try { ctx.close(); } catch (e) {} }, 1400);
    } catch (e) {}
  }

  // 播一次，done 在"说完 / 失败 / 超时"后回调（保证调度不会卡死）
  function annSpeak(text, done) {
    let finished = false;
    const fin = () => {
      if (finished) return;
      finished = true;
      if (ann.guard) { clearTimeout(ann.guard); ann.guard = null; }
      if (done) done();
    };
    let spoke = false;
    try {
      const SS = window.speechSynthesis;
      if (SS && typeof SpeechSynthesisUtterance === 'function') {
        try { SS.cancel(); } catch (e) {}
        const u = new SpeechSynthesisUtterance(text);
        u.lang = 'zh-CN'; u.rate = 1; u.pitch = 1; u.volume = 1;
        // voice 只接受原生 SpeechSynthesisVoice：赋值失败要保持 lang 兜底，不能因此整段播报失败
        try { const v = annPickVoice(); if (v) u.voice = v; } catch (e) {}
        u.onend = fin;
        u.onerror = fin;
        SS.speak(u);
        spoke = true;
      }
    } catch (e) { spoke = false; }
    if (!spoke) { annFallbackBeep(); setTimeout(fin, 900); return; }
    // 兜底：个别内核不触发 onend，按文本长度估时后继续，避免卡住不再重播
    ann.guard = setTimeout(fin, Math.max(6000, String(text).length * 500));
  }

  function annStop(reason, silent) {
    const wasActive = ann.active;
    ann.active = false;
    if (ann.timer) { clearTimeout(ann.timer); ann.timer = null; }
    try { if (window.speechSynthesis) window.speechSynthesis.cancel(); } catch (e) {}
    if (wasActive && !silent) {
      annLog('🔇 已停止播报' + (reason ? '：' + reason : ''));
    }
  }

  function annFinish(reason) {
    ann.active = false;
    if (ann.timer) { clearTimeout(ann.timer); ann.timer = null; }
    annLog('✅ ' + reason + '（本次共播报 ' + ann.step + ' 次）');
  }

  function annStep() {
    if (!ann.active) return;
    // 时长闸门：到点（默认 60 秒）就收，避免无限催
    if (Date.now() >= ann.deadline) { annFinish('已播满 ' + Math.round(ann.durMs / 1000) + ' 秒，自动停止提醒'); return; }
    if (ann.step >= ann.max) { annFinish('已播满 ' + ann.max + ' 次，自动停止提醒'); return; }
    ann.step++;
    const n = ann.step;
    const left = Math.max(0, Math.round((ann.deadline - Date.now()) / 1000));
    annLog('🔊 第 ' + n + '/' + ann.max + ' 次播报（剩余 ' + left + ' 秒）：' + ann.text);
    annSpeak(ann.text, () => {
      if (!ann.active) return;
      if (Date.now() >= ann.deadline) { annFinish('已播满 ' + Math.round(ann.durMs / 1000) + ' 秒，自动停止提醒'); return; }
      if (ann.step >= ann.max) { annFinish('已播满 ' + ann.max + ' 次，自动停止提醒'); return; }
      if (ann.timer) clearTimeout(ann.timer);
      ann.timer = setTimeout(annStep, ann.gapMs);   // 每 10 秒一次
    });
  }

  function annStart(order) {
    const o = order || {};
    ann.kind = o.kind || 'newOrder';
    // 节奏来源：事件自带 > 面板配置（iframe 推送的 cfg）> 默认 10s/60s
    ann.gapMs = Math.max(1000, Number(o.gapMs) || ann.cfgGap || ANN_GAP);
    const dur = Math.max(ann.gapMs, Number(o.durationMs) || ann.cfgDur || ANN_DURATION);
    ann.max = Math.max(1, Math.floor(dur / ann.gapMs));   // 60s / 10s = 6 次
    ann.stopOnInteract = (o.stopOnInteract === undefined)
      ? (ann.kind === 'newOrder') : !!o.stopOnInteract;
    ann.text = withAccPrefix(o.text || (ann.kind === 'newOrder' ? ANN_TEXT_ORDER : ANN_TEXT_MSG));
    ann.seq = Number(o.seq) || (ann.seq + 1);
    ann.step = 0;
    ann.active = true;
    ann.deadline = Date.now() + dur;
    ann.durMs = dur;
    if (ann.timer) { clearTimeout(ann.timer); ann.timer = null; }
    // 记录"最近一次抢到单"的时刻：会话页据此避免刚抢到单就重复发"有新消息"提醒
    if (ann.kind === 'newOrder') {
      try { localStorage.setItem('__BJH_LAST_GRAB__', String(Date.now())); } catch (e) {}
    }
    const head = ann.kind === 'newOrder'
      ? ('📣 抢到第 ' + ann.seq + ' 单')
      : '📣 有新消息未回复';
    annLog(head + (o.title ? '：' + String(o.title).slice(0, 24) : '')
           + '（每 ' + Math.round(ann.gapMs / 1000) + ' 秒一次，持续 '
           + Math.round(dur / 1000) + ' 秒，共 ' + ann.max + ' 次）');
    annStep();
  }

  // 面板配置里带下来的播报节奏（iframe 每次推状态都会带，实时生效）
  function annApplyCfg(c) {
    if (!c) return;
    if (c.announceGapMs) ann.cfgGap = Number(c.announceGapMs) || ANN_GAP;
    if (c.announceDurationMs) ann.cfgDur = Number(c.announceDurationMs) || ANN_DURATION;
    if (c.announceMsgText) ann.cfgMsgText = String(c.announceMsgText);
    if (c.accountType) ann.cfgAccountType = String(c.accountType);
  }

  // iframe 抢到新单 → 开始播报
  window.addEventListener('message', (e) => {
    const d = e.data;
    if (!d || d.__bjhSource !== 'grabber-frame') return;
    if (d.__bjhState && d.__bjhState.cfg) annApplyCfg(d.__bjhState.cfg);
    // V-0.0.7 反爬：休息开始/结束的单次语音提示，播一遍即停，不进入循环播报。
    // 文本在 iframe 侧已用 withAccPrefix 加过账号前缀，这里直接播。
    // 不调用 annStop：若恰好有抢单循环播报，只打断当前一句，ann.timer 下一拍照常续播，
    // 避免休息提示把"抢到单"的持续提醒整个掐掉导致漏处理。
    if (d.__bjhNotice) {
      const txt = String(d.__bjhNotice.text || '');
      if (txt) annSpeak(txt, () => {});
      return;
    }
    if (!d.__bjhNewOrder) return;
    if (d.__bjhNewOrder.enabled === false) { annStop('已关闭语音播报', true); return; }
    annStart(d.__bjhNewOrder);
  });

  // 跨 tab 信号（同源 localStorage）：
  //   __BJH_ORDER_HANDLED__  人工已介入/已回复 → 按类型决定停不停
  //   __BJH_NEW_MSG__        会话页发现"有人发消息且未回复" → 开始消息提醒
  window.addEventListener('storage', (e) => {
    if (!e || !e.key) return;
    if (e.key.indexOf('__BJH_ORDER_HANDLED__') === 0) {
      // 值格式：时间戳|原因（click/keydown/paste/auto_replied…）
      const reason = String(e.newValue || '').split('|')[1] || '';
      const replied = /replied/.test(reason);   // 真正发出回复
      if (!ann.active) return;
      if (replied) annStop('已回复，停止播报');
      else if (ann.stopOnInteract) annStop('人工已介入（' + reason + '）');
      return;
    }
    if (e.key.indexOf('__BJH_NEW_MSG__') === 0) {
      let p = {};
      try { p = JSON.parse(e.newValue || '{}') || {}; } catch (err) { p = {}; }
      if (Date.now() - (Number(p.at) || 0) > 20000) return;   // 过期信号忽略
      annStart({
        kind: 'newMessage', seq: 0, title: p.question || '', at: p.at || Date.now(),
        text: p.text || ann.cfgMsgText || ANN_TEXT_MSG, gapMs: ann.cfgGap, durationMs: ann.cfgDur,
        stopOnInteract: false       // 只有真回复才算处理，点一下不算
      });
      // 回执：告诉会话页"助手已接管播报"，避免它再本地播一遍（跨域时才会走本地播）
      try { localStorage.setItem('__BJH_ANN_ACK__', String(Date.now())); } catch (err) {}
    }
    // 会话页确认「真的抢到了」→ 此时才播报 + 记类型统计
    if (e.key.indexOf('__BJH_NEW_ORDER_CONFIRMED__') === 0) {
      let p = {};
      try { p = JSON.parse(e.newValue || '{}') || {}; } catch (err) { p = {}; }
      if (Date.now() - (Number(p.at) || 0) > 30000) return;   // 过期信号忽略
      onConfirmed(p);
    }
  });
  // 同一确认可能既走 storage 事件又被 Python 直接调用，用 at 去重避免播两遍
  let lastConfirmedAt = 0;
  function onConfirmed(p) {
    const d = p || {};
    const at = Number(d.at) || 0;
    if (!at || at === lastConfirmedAt) return;
    lastConfirmedAt = at;
    if (d.typeStats && typeof d.typeStats === 'object') window.__BJH_TYPE_STATS__ = d.typeStats;
    annStart({
      kind: 'newOrder', seq: d.seq || 0, title: d.title || '', at: at,
      text: d.text || ANN_TEXT_ORDER, gapMs: d.gapMs || ann.cfgGap,
      durationMs: d.durationMs || ann.cfgDur, stopOnInteract: true
    });
  }
  // Python 在同标签页场景直接调用（storage 事件不会在本标签触发，故留此入口兜底）
  window.__bjhPanelConfirm = (p) => onConfirmed(p);
  // 供 Python 侧或其它脚本手动停止 / 查询
  window.__bjhAnnounceStop = (why) => annStop(why || '外部指令');
  window.__bjhAnnounceState = () => ({ active: ann.active, step: ann.step, max: ann.max,
                                       seq: ann.seq, kind: ann.kind,
                                       leftSec: Math.max(0, Math.round((ann.deadline - Date.now()) / 1000)) });

  // V-0.0.16：把面板渲染抽成独立函数，供 iframe 实时推送 + 跨标签页共享快照共用。
  // V-0.0.18：助手启用态唯一权威来源 = 持久标记（无超时）。
  // '0' = 用户主动点过"结束" → 已停止；其余（'1' 或不存在）→ 运行中。
  // 这样非抢单页面板即使快照过期/缺失，也绝不误报"已停止"。
  const ASSISTANT_ON_KEY = '__BJH_ASSISTANT_ON__';
  function assistantOn() {
    try { return localStorage.getItem(ASSISTANT_ON_KEY) !== '0'; } catch (e) { return true; }
  }

  function renderPanelState(st) {
    const s = $('bjhGState'), dot = $('bjhGDot');
    // V-0.0.19 根本性修复：面板"运行中/已停止"【唯一】由本地持久标记决定，
    // 彻底不再与快照 panelActive/running 做 AND。
    // 血泪教训（V-0.0.16/17/18 三轮无效的真因）：此前 on && snapActive，
    // 人工介入非抢单页后，残留抢单 iframe 持续 postMessage 推 panelActive=false
    // （让位实例/旧实例），snapActive=false → 面板误显示"已停止"；且这些持续
    // message 不断刷新 __bjhFrameStateAt，使 renderFromShared() 被 6 秒保护永远
    // 跳过，无法纠正。真实浏览器竞态取证已复现（标记=1+快照正确+推false→已停止）。
    // 现在：只有用户主动点"结束"（标记='0'）才显示已停止；其余一律运行中。
    // 快照/消息里的 panelActive/running 只代表【某 tab 的调度权】，不是助手启停意图，
    // 绝不能决定面板状态 —— 否则必然出现"抢单页正常、人工页已停止"的分裂。
    const panelActive = assistantOn();
    s.textContent = panelActive ? '运行中' : '已停止';
    if (st.panelFromShared) s.title = '助手运行中，本页为人工操作页；刷新任务由抢单标签页执行，统计信息实时同步';
    else s.removeAttribute('title');
    dot.classList.toggle('on', panelActive);
    // 控制按钮高亮：运行中标绿"开始"，停止中标灰"结束"（"暂停"始终可用）
    const bs = $('bjhGStart'), be = $('bjhGEnd');
    if (bs) bs.style.opacity = panelActive ? '1' : '0.5';
    if (be) be.style.opacity = panelActive ? '0.5' : '1';
    const mins = st.stats && st.stats.startAt
      ? Math.floor((Date.now() - st.stats.startAt) / 60000) : 0;
    const ss = st.stats || {};
    // 显示用户填写的间隔值，与输入框保持一致（填多少显示多少）
    const cfgNow = st.cfg || {};
    annApplyCfg(cfgNow);
    // 播报行带上账号类型（教育账号/情感账号），让用户一眼知道现在播的是哪个账号
    const accTypeNow = String(cfgNow.accountType || accType() || '').trim();
    const accLabel = accTypeNow ? (accTypeNow + '账号') : '';
    const annIv = cfgNow.voice
      ? `播报 <b>${accLabel || '本账号'}</b> · <b>${Math.round((cfgNow.announceGapMs || 10000) / 1000)}</b> 秒/次 · 持续 <b>${Math.round((cfgNow.announceDurationMs || 60000) / 1000)}</b> 秒`
      : '播报 <b>已关闭</b>';
    const typeStats = window.__BJH_TYPE_STATS__ || st.typeStats || {};
    const typeTop = Object.keys(typeStats)
      .sort((a, b) => (typeStats[b] || 0) - (typeStats[a] || 0)).slice(0, 2)
      .map(k => k + ' ' + typeStats[k]).join(' · ') || '暂无';
    // 扫描频率（次/秒）：「刷新」是重新拉取订单列表的次数，「扫描」是在当前列表里
    // 找抢单按钮的密度，两者量纲不同。显示频率比显示累计次数更能让用户看懂
    // 「扫得密不密」，也避免出现"刷新26 / 扫描785"这种看似矛盾的数字。
    const elapsedSec = ss.startAt ? (Date.now() - ss.startAt) / 1000 : 0;
    const scanRate = elapsedSec > 1 ? ((ss.scan || 0) / elapsedSec) : 0;
    const scanIv2 = Math.round((cfgNow.grabScanMs || 250));
    // 上次真实刷新距今（秒）：把"刷新"这个数字和真实节奏同时呈现，
    // 用户一眼就能看出刷新频率是否等于自己填写的间隔（解决"刷新数与扫描数对不上"的困惑）
    const ago = Number(st.lastRefreshAgo);
    const agoTxt = (ago >= 0) ? (ago < 1000 ? '刚刚' : Math.round(ago / 1000) + ' 秒前') : '—';
    // V-0.0.7 反爬状态：休息中显示倒计时，否则显示距下次长休息还差几次刷新
    const ac = st.antiCrawl || {};
    const acEveryN = Math.max(1, Number(ac.everyN) || 10);
    const acLv = Number(ac.degradeLevel) || 0;
    const acLvTxt = acLv === 0 ? '正常'
      : `L${acLv} 降速中 · 恢复 ${Number(ac.cleanStreak) || 0}/${Number(ac.recoverAfterN) || 8}`;
    const antiIvTop = !ac.enabled ? ''
      : ac.resting
        ? `🛡 <b style="color:#e67e22">反爬休息中</b> · 剩余 <b>${Math.ceil((Number(ac.restLeftMs) || 0) / 1000)}</b> 秒 · 期间不刷新`
        : `🛡 反爬保护 · 已刷 <b>${Number(ac.streak) || 0}/${acEveryN}</b> 次 · <b style="color:${acLv ? '#e67e22' : '#2e7d32'}">${acLvTxt}</b>`;
    $('bjhGStats').innerHTML =
      `<span title="刷新=真实点击刷新按钮的次数（间隔 ${cfgNow.refreshMinMs||4000}~${cfgNow.refreshMaxMs||8000}ms）">刷新 <b>${ss.refresh || 0}</b></span> · `
      + `<span title="扫描=每 ${scanIv2}ms 在当前列表里找一次可抢订单（${scanRate.toFixed(1)} 次/秒），比刷新密得多，属正常">扫描 <b>${scanRate.toFixed(1)}</b>次/秒</span> · `
      + `<span title="发现=识别到可点击抢单按钮的次数">发现 <b>${ss.found || 0}</b></span><br>`
      + `已抢到 <b>${ss.grabs || 0}</b> 题 · 点击 <b>${ss.attempts || 0}</b> 次 · 已运行 <b>${mins}</b> 分钟<br>`
      + `间隔 ${cfgNow.refreshMinMs||4000}~${cfgNow.refreshMaxMs||8000}ms · 上次刷新 ${agoTxt}<br>` +
      annIv + (antiIvTop ? `<br>${antiIvTop}` : '')
      + `<br><span class="bjh-g-types" title="按历史确认次数统计的题目类型">类型 ${String(typeTop).replace(/</g,'&lt;')}</span>`;
    const gg = $('bjhGGrabbed');
    if (gg) {
      const gl = st.grabbed || [];
      gg.innerHTML = `已抢到题目 <b>${ss.grabs || 0}</b> 道` +
        (gl.length
          ? gl.slice(0, 3).map(g =>
              `<div class="row">${g.time} ${String(g.title).replace(/</g,'&lt;')}</div>`).join('')
          : ' <span class="empty">· 暂无</span>');
    }
    // 播报日志（本地产生）与 iframe 日志合并显示：播报行置顶，不会被状态推送刷掉
    const annLines = (window.__BJH_ANN_LOG__ || []).map(x =>
      `<div class="ok">${x.time} ${String(x.msg).replace(/</g,'&lt;')}</div>`).join('');
    $('bjhGLog').innerHTML = annLines + (st.logs || []).map(x =>
      `<div class="${x.type||''}">${x.time} ${String(x.msg).replace(/</g,'&lt;')}</div>`).join('');

    // 只在用户未改动时同步配置显示（用一个标志记录用户是否动过控件）
    if (!window.__bjhCfgTouched && st.cfg) {
      const c = st.cfg;
      $('bjhGEnabled').checked = !!c.enabled;
      $('bjhGMinMs').value = c.refreshMinMs;
      $('bjhGMaxMs').value = c.refreshMaxMs;
      // V-0.0.32：从 cfg 回填时也同步风险提示
      const _riskEl2 = $('bjhGRisk');
      if (_riskEl2) _riskEl2.style.display = (Number(c.refreshMinMs) < 5000) ? '' : 'none';
      $('bjhGAutoGrab').checked = !!c.autoGrab;
      $('bjhGSound').checked = !!c.sound;
      if ($('bjhGVoice')) $('bjhGVoice').checked = !!c.voice;
    }
    // V-0.0.7 反爬：缓存 iframe 侧实际生效的下限，供本地 syncCfg 回弹输入框
    if (st.cfg) {
      // V-0.0.32：floor 兜底 5000→1000，与放开后的下限一致
      window.__bjhFloor = Math.max(1000, Number(st.cfg.refreshFloorMs) || 1000);
      window.__bjhAntiOn = !!st.cfg.antiCrawlEnabled;
    }
  }

  // V-0.0.16 跨标签页同步核心：
  // 抢单 iframe 的实时状态 → 渲染 + 记录时间戳；
  // 非抢单页（无抢单 iframe）→ 读 owner 写进 localStorage 的快照渲染。
  // 用时间戳优先级保证：本页有实时状态时永远以实时为准，不被共享快照覆盖。
  const PANEL_SYNC_KEY = '__BJH_PANEL_SYNC__';
  window.__bjhFrameStateAt = 0;

  window.addEventListener('message', (e) => {
    const d = e.data;
    if (!d || d.__bjhSource !== 'grabber-frame' || !d.__bjhState) return;
    window.__bjhFrameStateAt = Date.now();
    renderPanelState(d.__bjhState);
  });

  function renderFromShared() {
    // 本页抢单 iframe 最近 6 秒有实时推送 → 它是抢单页，不要被共享快照覆盖
    if (Date.now() - window.__bjhFrameStateAt < 6000) return;
    let snap = null;
    try { snap = JSON.parse(localStorage.getItem(PANEL_SYNC_KEY) || 'null'); } catch (e) { snap = null; }
    // V-0.0.18 关键修复：快照缺失/过期【不再】导致面板显示"已停止"。
    // 面板运行态只认持久标记 assistantOn()（用户没点结束=运行中）。
    // 快照仅提供统计数字；陈旧快照统计保留上次值，但绝不触发"已停止"。
    const stale = !snap || (typeof snap.at !== 'number') || (Date.now() - snap.at > 30000);
    const accNow = accType();
    const crossAccount = snap && snap.accountType && accNow && String(snap.accountType) !== String(accNow);
    if (!snap || crossAccount) {
      // 无快照/串台：只按持久标记刷新状态显示，统计保持原样。
      renderPanelState({ panelActive: assistantOn(), stats: {}, cfg: {}, antiCrawl: {},
                         panelFromShared: true });
      return;
    }
    // 快照在（哪怕过期）：panelActive 恒取持久标记，统计用快照（过期也显示，总比归零好）
    renderPanelState(Object.assign({}, snap, { panelFromShared: true,
      panelActive: assistantOn(), running: assistantOn(), stale: stale }));
  }

  // 本标签页不写 PANEL_SYNC_KEY（写入只在抢单 frame 里），所以 storage 事件
  // 只会在别的抢单标签页写入时触发；定时轮询兜底覆盖事件丢失/初始化时序。
  window.addEventListener('storage', (e) => {
    if (!e) return;
    // V-0.0.18：用户点"结束/开始"写的持久标记变化 → 立即刷新面板状态
    if (e.key === ASSISTANT_ON_KEY) {
      const on = e.newValue !== '0';
      const s = $('bjhGState'), dot = $('bjhGDot');
      if (s) s.textContent = on ? '运行中' : '已停止';
      if (dot) dot.classList.toggle('on', on);
      const bs = $('bjhGStart'), be = $('bjhGEnd');
      if (bs) bs.style.opacity = on ? '1' : '0.5';
      if (be) be.style.opacity = on ? '0.5' : '1';
      return;
    }
    if (e.key === PANEL_SYNC_KEY) renderFromShared();
  });
  setInterval(renderFromShared, 2000);
  setTimeout(renderFromShared, 400);
  // V-0.0.19：注入即刻按持久标记刷一次状态，消除面板 HTML 默认"已停止"到
  // renderFromShared 400ms 之间的闪烁；此后由 storage 事件 + message 持续保证。
  renderPanelState({ panelFromShared: true });

  // 控件变化 → 通知 iframe；标记用户已改动，避免被状态回推覆盖
  function syncCfg() {
    window.__bjhCfgTouched = true;
    // V-0.0.32：清空兜底 4000/8000 → 1000/1000（与放开后的下限一致）
    let minMs = Math.max(1, Number($('bjhGMinMs').value) || 1000);
    let maxMs = Math.max(minMs, Number($('bjhGMaxMs').value) || 1000);
    // V-0.0.7 反爬：顶层本地也按 iframe 下限回弹，保证输入框显示 = 实际生效值
    // V-0.0.32：floor 兜底 5000→1000（用户知情同意放开下限）
    if (window.__bjhAntiOn !== false) {
      const floor = Math.max(1000, Number(window.__bjhFloor) || 1000);
      if (minMs < floor) minMs = floor;
      if (maxMs < floor) maxMs = floor;
      if (String($('bjhGMinMs').value) !== String(minMs)) $('bjhGMinMs').value = minMs;
      if (String($('bjhGMaxMs').value) !== String(maxMs)) $('bjhGMaxMs').value = maxMs;
    }
    // V-0.0.32：间隔 <5000ms 显示高频封号风险提示
    const _riskEl = $('bjhGRisk');
    if (_riskEl) _riskEl.style.display = (minMs < 5000) ? '' : 'none';
    send('setCfg', {
      enabled: $('bjhGEnabled').checked,
      refreshMinMs: minMs,
      refreshMaxMs: maxMs,
      autoGrab: $('bjhGAutoGrab').checked,
      sound: $('bjhGSound').checked,
      voice: $('bjhGVoice') ? $('bjhGVoice').checked : true
    });
  }
  ['bjhGEnabled','bjhGMinMs','bjhGMaxMs','bjhGAutoGrab','bjhGSound','bjhGVoice'].forEach(id => {
    const el = $(id);
    if (el) el.addEventListener('change', syncCfg);
  });
  $('bjhGRefresh').addEventListener('click', () => send('refresh'));
  $('bjhGGrab').addEventListener('click', () => send('grab'));
  // 开始/暂停/结束：同时控制刷新与抢单（start/stop 会一起清除两个调度器）。
  // 开始 → 勾选自动运行 + start；暂停 → stop（保留勾选，可随时开始恢复）；
  // 结束 → 取消勾选 + stop（彻底停止，下次启动程序不会因旧配置自动跑）。
  $('bjhGStart').addEventListener('click', () => {
    $('bjhGEnabled').checked = true;
    syncCfg();          // setCfg(enabled=true) 会触发 start
    send('start');      // 兜底：确保启动
  });
  $('bjhGPause').addEventListener('click', () => {
    annStop('已暂停抢单');
    send('stop');       // 同时停止刷新+抢单，保留配置与统计
  });
  $('bjhGEnd').addEventListener('click', () => {
    annStop('已结束抢单');
    $('bjhGEnabled').checked = false;
    syncCfg();          // setCfg(enabled=false) 会触发 stop
    send('stop');       // 兜底：确保停止
  });
  // V-0.0.31：退出本账号服务——只终止当前账号线程，另一账号不受影响。
  // 去掉原生 confirm（弹窗导致"点了没退出"），改用 doQuit 的双击确认。
  // 空值保护：旧版本面板 DOM 残留时按钮可能不存在，绝不能让整个脚本中断。
  const _quitBtn = $('bjhGQuit');
  if (_quitBtn) _quitBtn.addEventListener('click', doQuit);

  // 热键（顶层页面焦点时）
  document.addEventListener('keydown', (e) => {
    if (!e.altKey || e.ctrlKey || e.metaKey) return;
    const k = (e.key || '').toLowerCase();
    if (k === 's') { e.preventDefault(); send('toggle'); }
    else if (k === 'r') { e.preventDefault(); send('refresh'); }
    else if (k === 'g') { e.preventDefault(); send('grab'); }
  });

  // 请求 iframe 立即推送一次当前状态
  send('ping');
})()
"""

# ============================================================
#  已抢单订单的自动对话/答题逻辑（注入到聊天页 frame）
#  说明：真实抢单后才会出现聊天输入区；此处用「可见输入框 + 问题文本」的通用
#  启发式识别，不依赖固定 class（百度前端 class 带哈希且会变）。检测到新问题
#  时通过 Python 暴露的 __bjhAnswer(question) 同步拿到 AI 回复，再填入并发送。
# ============================================================
CHAT_REPLY_JS = r"""
(() => {
  if (window.__BJH_CHAT_WATCHER__) return;
  window.__BJH_CHAT_WATCHER__ = true;
  const seen = new Set();

  function log(m) { console.log('[抢单助手·答题]', m); }

  /* ---------- 人工已介入信号（用于停止语音播报） ---------- */
  // 抢到单后百度会新开 tab 到会话页，播报在抢单页顶层执行、看不到这个 tab 的操作。
  // 两个页面同源，所以这里把"用户开始处理"写进 localStorage，抢单页收到 storage
  // 事件即认定该单已处理，立即停止后续播报。
  // 注意：抢单页本身也会被注入本脚本，必须排除，否则刷新点击会被误判成"已处理"。
  const HREF_NOW = location.href || '';
  const IS_GRAB_PAGE = HREF_NOW.indexOf('grabbing-orders') !== -1
    || !!document.getElementById('bjh-grabber-panel');
  const HANDLED_KEY = '__BJH_ORDER_HANDLED__';
  const NEW_MSG_KEY = '__BJH_NEW_MSG__';
  const ACK_KEY = '__BJH_ANN_ACK__';
  const MSG_TEXT_BASE = '有未回复消息，请及时处理。';
  // 账号类型前缀：会话页与抢单页同源，账号类型由抢单页写入 localStorage 共享。
  // 本地兜底播报（抢单页没接管时）也必须带前缀，否则两处播报文案不一致。
  function accPrefix() {
    let t = '';
    try { t = String(localStorage.getItem('__BJH_ACCOUNT_TYPE__') || '').trim(); } catch (e) {}
    return t ? (t + '账号') : '';
  }
  function withAccPrefix(text) {
    const s = String(text || '');
    const p = accPrefix();
    if (!p) return s;
    if (s.indexOf(p) === 0) return s;
    return p + s;
  }
  // ⚠️ 动态求值（不能用 const 一次性算好）：会话页可能先于抢单页写入
  //    __BJH_ACCOUNT_TYPE__，注入那一刻 localStorage 里还没有账号类型。
  function MSG_TEXT() { return withAccPrefix(MSG_TEXT_BASE); }
  let handledAt = 0;        // 最近一次人工操作时间（点击/按键/粘贴）
  let lastSelfSendAt = 0;   // 最近一次"我们发出去回复"的时间
  function markHandled(why) {
    if (IS_GRAB_PAGE) return;
    const now = Date.now();
    if (now - handledAt < 1000) return;   // 节流：避免每次移动都写一次
    handledAt = now;
    try { localStorage.setItem(HANDLED_KEY, now + '|' + (why || '')); } catch (e) {}
  }
  if (!IS_GRAB_PAGE) {
    // 真实用户操作（点击/键盘/粘贴）都算"已介入处理"；Playwright 的真实点击也会触发，
    // 红线题自动回复同样算已处理，因此不会对着已自动回复的单反复播报。
    document.addEventListener('mousedown', () => markHandled('click'), true);
    document.addEventListener('keydown', () => markHandled('keydown'), true);
    document.addEventListener('paste', () => markHandled('paste'), true);
  }

  /* ---------- 有人发消息但未回复 → 通知助手端语音提醒 ---------- */
  // 判定：tick 里发现"新的客户问题"（且不是红线自动回复掉的那种）就走这里。
  // 跨 tab：写同源 localStorage，抢单页顶层收到 storage 事件后用 speechSynthesis 播报
  // 「有新的咨询消息，请尽快回复」，每 10 秒一次、连续 1 分钟，真发出回复才算处理。
  function notifyNewMessage(question) {
    if (IS_GRAB_PAGE) return;
    // 刚自己发过（≤4 秒）说明刚回复完，别把自己的回复当成客户新消息
    if (Date.now() - lastSelfSendAt < 4000) return;
    // 人正在打字（15 秒内有键鼠操作）就别催，避免和人工回复打架
    if (Date.now() - handledAt < 15000) return;
    // 刚抢到单时，助手已经在播「抢到新单了…」，不必再来一条"有新消息"
    let lastGrab = 0;
    try { lastGrab = Number(localStorage.getItem('__BJH_LAST_GRAB__') || 0); } catch (e) { lastGrab = 0; }
    if (Date.now() - lastGrab < 20000) return;
    const payload = { at: Date.now(), text: MSG_TEXT(),
                      question: String(question || '').replace(/\s+/g, ' ').slice(0, 60) };
    try { localStorage.setItem(NEW_MSG_KEY, JSON.stringify(payload)); } catch (e) { return; }
    log('🔔 有新消息未回复，已通知助手语音提醒');
    // 兜底：抢单页没接管（没开抢单页 / 不同源）→ 本页自己播一次，保证不漏
    setTimeout(() => {
      let ack = 0;
      try { ack = Number(localStorage.getItem(ACK_KEY) || 0); } catch (e) { ack = 0; }
      if (ack >= payload.at) return;      // 助手已接管，不再重复播
      try {
        const SS = window.speechSynthesis;
        if (SS && typeof SpeechSynthesisUtterance === 'function') {
          const u = new SpeechSynthesisUtterance(MSG_TEXT());
          u.lang = 'zh-CN'; u.rate = 1; u.volume = 1;
          SS.speak(u);
          log('🔊 助手页未接管，已在本页直接播报');
        }
      } catch (e) {}
    }, 1500);
  }

  // 界面噪声文案：按钮、状态、时间戳、价格、评价提示等，绝不能当成用户问题。
  // 典型误报：[已完成] 08/02、果依丝vA 图文咨询、服务已结束、今天 22:49、￥49.9…
  const NOISE_RE = /(?:\[已完成\]|\[已结束\]|图文咨询|图文服务|服务已结束|咨询已结束|会话已结束|订单已完成|服务已完成|今天\s*\d{1,2}:\d{2}|昨天\s*\d{1,2}:\d{2}|\d{1,2}\/\d{2}|已帮助\s*\d+|五星好评|左下角|评价哦|欢迎向我发起新的咨询|为您推荐|咨询消息|咨询状态|用户类型|只看收藏|未解决|退款|隐私保障|小时｜|拍一拍|^\d+\/\d+|发送$|^\s*￥|\d+\.\d+已帮助)/;

  function isNoise(t) {
    const s = (t || '').replace(/\s+/g, ' ').trim();
    if (s.length < 8 || s.length > 220) return true;
    if (!/[\u4e00-\u9fa5]/.test(s)) return true;
    return NOISE_RE.test(s);
  }

  // 已完成/已结束的订单不再做任何检测（用户要求）。
  // 判定范围限定在输入框所在的聊天容器内，避免会话列表里旧订单的"已完成"误伤当前会话。
  function sessionEnded(input) {
    try {
      if (!input) return true;
      if (input.disabled || input.readOnly) return true;
      const ph = (input.getAttribute && (input.getAttribute('placeholder') || '')) || '';
      if (/已结束|已完成|无法回复|服务已结束/.test(ph)) return true;
      let box = input, best = null;
      for (let i = 0; i < 5 && box && box !== document.body; i++) {
        box = box.parentElement;
        if (box && box !== document.body) best = box;
      }
      const scope = best || input.parentElement || document.body;
      const txt = (scope && scope.innerText) || '';
      if (/服务已结束|咨询已结束|会话已结束|订单已完成|服务已完成|本次服务已结束/.test(txt)) return true;
      return false;
    } catch (e) { return false; }
  }

  // 找聊天输入框：textarea 或 contenteditable，且可见、面积足够
  function findInput() {
    const els = Array.from(document.querySelectorAll('textarea,[contenteditable="true"],[contenteditable="plaintext-only"]'));
    for (const e of els) {
      const r = e.getBoundingClientRect();
      const st = getComputedStyle(e);
      if (r.width > 120 && r.height > 24 && st.display !== 'none' && st.visibility !== 'hidden') {
        // 排除助手面板自己的日志区（如果用户展开）
        if (e.closest && e.closest('#bjh-grabber-panel')) continue;
        return e;
      }
    }
    return null;
  }

  // 找最近一条用户问题文本：优先输入框上方、对话气泡里最多的中文文本块
  function findQuestion(input) {
    let container = input;
    for (let i = 0; i < 5 && container && container !== document.body; i++) container = container.parentElement;
    if (!container || container === document.body) container = document.body;
    const cands = Array.from(container.querySelectorAll('div,p,span')).map(e => {
      const t = (e.innerText || '').replace(/\s+/g, ' ').trim();
      return { e, t };
    }).filter(x => x.t.length >= 6 && x.t.length <= 500 && /[\u4e00-\u9fa5]/.test(x.t)
                  && !isNoise(x.t));
    // 取最靠后（最新）且不是把整段都包住的短文本
    cands.sort((a, b) => {
      const ra = a.e.getBoundingClientRect(), rb = b.e.getBoundingClientRect();
      return rb.top - ra.top || a.t.length - b.t.length;
    });
    for (const c of cands) {
      if (seen.has(c.t)) continue;
      return c.t;
    }
    return null;
  }

  function setInputValue(el, text) {
    try {
      const tag = el.tagName.toLowerCase();
      if (tag === 'textarea' || tag === 'input') {
        const setter = Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value') ||
                       Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value');
        if (setter) setter.set.call(el, text); else el.value = text;
        el.dispatchEvent(new Event('input', { bubbles: true }));
      } else {
        el.focus();
        el.textContent = text;
        el.dispatchEvent(new InputEvent('input', { bubbles: true, data: text }));
      }
      return true;
    } catch (e) { return false; }
  }

  // 找发送按钮：输入框附近、文字含"发送/提交/回复/send"的按钮
  function findSendButton(input) {
    let container = input;
    for (let i = 0; i < 5 && container && container !== document.body; i++) container = container.parentElement;
    const btns = Array.from((container || document).querySelectorAll(
      'button,[role="button"],div[class*="send"],span[class*="send"],div[class*="Send"]'));
    const cands = [];
    for (const b of btns) {
      const t = (b.textContent || '').replace(/\s+/g, ' ').trim();
      const r = b.getBoundingClientRect(), st = getComputedStyle(b);
      if (r.width < 1 || r.height < 1) continue;
      if (st.display === 'none' || st.visibility === 'hidden') continue;
      if (/发送|提交|回复|^send$/i.test(t) && t.length <= 8) cands.push(b);
    }
    cands.sort((a, b) => (a.textContent || '').trim().length - (b.textContent || '').trim().length);
    return cands[0] || null;
  }

  async function tick() {
    const input = findInput();
    if (!input) return;
    // 已完成 / 服务已结束的订单：不再做任何检测（用户要求，避免反复刷"检测到咨询问题"）
    if (sessionEnded(input)) {
      if (!window.__BJH_CHAT_ENDED_LOGGED__) {
        window.__BJH_CHAT_ENDED_LOGGED__ = true;
        log('该会话已完成/服务已结束，停止检测');
      }
      return;
    }
    window.__BJH_CHAT_ENDED_LOGGED__ = false;
    const question = findQuestion(input);
    if (!question) return;
    if (seen.has(question)) return;
    seen.add(question);
    log('检测到新问题：' + question.slice(0, 60));
    try {
      let answerJson = '{}';
      if (typeof window.__bjhAnswer === 'function') {
        answerJson = await window.__bjhAnswer(question);
      }
      let ans;
      try { ans = JSON.parse(answerJson); } catch (e) { ans = { reply: String(answerJson) }; }
      // 人工介入模式：非红线题不自动填入、不自动发送，只提示人工处理。
      if (ans && ans.source === 'manual_human') {
        log('📝 新咨询待人工回复：' + (ans.question || question).slice(0, 60));
        notifyNewMessage(ans.question || question);   // 有人发消息未回复 → 语音提醒
        return;
      }
      if (!ans || !ans.reply) {
        log('未拿到回复，跳过（请人工处理）');
        notifyNewMessage(question);                   // 拿不到自动回复 = 同样需要人工
        return;
      }
      log('回复来源：' + (ans.source || '?') + (ans.redline ? '（红线固定回复）' : ''));
      if (setInputValue(input, ans.reply)) {
        log('已填入回复文本，等待按钮激活…');
        await new Promise(r => setTimeout(r, 350));  // 等 React 根据输入内容把发送按钮从置灰变亮
        let sent = false;
        // 优先用 Python binding 的真实鼠标点击（React 组件不响应 JS .click()）
        if (typeof window.__bjhChatSend === 'function') {
          try {
            const ok = await window.__bjhChatSend();
            if (ok) { sent = true; log('已自动发送回复 ✔（真实点击）'); }
          } catch (e) { log('发送点击异常：' + e); }
        }
        // 降级：binding 不可用才用 JS 点击（对 React 可能无效）
        if (!sent) {
          const btn = findSendButton(input);
          if (btn) {
            btn.click();
            log('已尝试 JS 点击发送（若 React 未响应请手动点）');
          } else {
            log('发送按钮为灰色不可用（会话可能已结束或需先有输入），已填入回复，请手动确认');
          }
        }
        if (sent) {
          lastSelfSendAt = Date.now();   // 刚自己发过 → 短时间内别把这条回复当"客户新消息"
          markHandled('auto_replied');   // 已回复 → 停止语音播报
        }
      }
    } catch (e) {
      log('答题异常：' + e);
    }
  }

  setInterval(() => { tick().catch(() => {}); }, 2500);
  log('答题监听已启动（等待已抢单订单的聊天输入区）');
})()
"""

# ============================================================
#  会话页确认脚本（所有页面幂等注入，不依赖自动答题开关）
#  用户核心要求：无论按钮是否带￥、无论卡片/文字题目/图片，一律在「自动抢到
#  题目之后」才播报。唯一判定信号 = 咨询会话页真的打开了。
#  Python 守护循环检测到新会话页 → 调用 window.__bjhConfirmGrab()：
#  核对 pending 账本 → 识别学科/题型/特征 → 写统计 → 发跨 tab 播报信号。
# ============================================================
SESSION_CONFIRM_JS = r"""
(() => {
  if (window.__BJH_SESSION_CONFIRM__) return;
  window.__BJH_SESSION_CONFIRM__ = true;
  const SUBJECT_RULES = [
    ['数学', /数学|函数|方程|几何|三角形|导数|概率|向量|不等式|加减乘除|应用题|求解|证明题|作图题/],
    ['语文', /语文|作文|古诗|文言|阅读|病句|成语|记叙文|拼音|字词|句子|修辞/],
    ['英语', /英语|单词|语法|时态|从句|完形|翻译.*英语|英语.*翻译/i],
    ['物理', /物理|电场|磁场|电路|欧姆|牛顿|动量|光学|电压|电流|重力|摩擦/],
    ['化学', /化学|元素|化合物|酸碱|氧化还原|原子|分子|化学方程式|溶解度/],
    ['生物', /生物|细胞|遗传|基因|生态|光合|呼吸作用|染色体|DNA/],
    ['历史', /历史|朝代|战争|革命|条约|秦始皇|唐朝|明朝|清朝/],
    ['地理', /地理|气候|地形|经纬|地图|省份|气温|降水|河流|山脉/],
    ['政治', /政治|道德与法治|法律|宪法|公民|权利|义务/]
  ];
  const QTYPE_RULES = [
    ['选择题', /选择题|单选|多选|下列选项中|下面哪个|以下哪项|下列说法正确的是/],
    ['判断题', /判断题|是否正确|对错|正确吗|说法.*(对|错)/],
    ['填空题', /填空题|填空|在括号里|横线上填/],
    ['证明题', /证明|求证/],
    ['作图题', /作图|画图|画出|画一个|画.*图/],
    ['材料分析题', /材料|分析题|阅读材料|结合材料/],
    ['实验探究题', /实验|探究|操作步骤/],
    ['作文题', /作文|写一篇|习作/],
    ['翻译题', /翻译|译成/],
    ['解答题', /解答题|求解|计算|应用题|求[^，。]{0,10}(值|大小|多少|几|长度|面积|角度|解|电流|电压|速度|质量|结果)/]
  ];
  const NOISE_RE = /(?:\[已完成\]|\[已结束\]|图文咨询|服务已结束|咨询已结束|会话已结束|订单已完成|欢迎向我发起新的咨询|为您推荐|咨询消息|今天\s*\d{1,2}:\d{2}|昨天\s*\d{1,2}:\d{2}|^\s*￥|发送$)/;
  function isSessionUrl(u) {
    const s = String(u || location.href || '');
    if (!/(zhidao|baijiahao)\.baidu\.com/i.test(s)) return false;
    // ⚠️ V-0.0.53：consult-desk（咨询中台/工作台）是 PC 抢单流程的【入口页】，
    // 不是会话页。若把它算作会话页，它会抢在真正的「咨询消息」页之前
    // 吞掉 __BJH_PENDING_GRAB__，导致真实会话页确认不到、抢单不计数不播报。
    return /consult-management|consult-orders|consultknowledge|webim|\/chat|\/message/i.test(s);
  }
  function classify(text) {
    const t = String(text || '');
    let subject = '其他';
    for (const pair of SUBJECT_RULES) { if (pair[1].test(t)) { subject = pair[0]; break; } }
    let qtype = '其他';
    for (const pair of QTYPE_RULES) { if (pair[1].test(t)) { qtype = pair[0]; break; } }
    return { subject, qtype };
  }
  // 从会话页补充"客户的真实问题文本"：找可见输入框，向上 5 层取最新的中文长文本块
  function latestQuestion() {
    try {
      const inputs = Array.from(document.querySelectorAll(
        'textarea,[contenteditable="true"],[contenteditable="plaintext-only"]'));
      let box = null;
      for (const el of inputs) {
        const r = el.getBoundingClientRect();
        if (r.width > 120 && r.height > 24) { box = el; break; }
      }
      if (!box) return '';
      for (let i = 0; i < 5 && box && box !== document.body; i++) box = box.parentElement;
      const scope = box || document.body;
      const cands = Array.from(scope.querySelectorAll('div,p,span')).map(e =>
        (e.innerText || '').replace(/\s+/g, ' ').trim()).filter(t =>
          t.length >= 8 && t.length <= 300 && /[\u4e00-\u9fa5]/.test(t) && !NOISE_RE.test(t));
      return cands.length ? cands[cands.length - 1] : '';
    } catch (e) { return ''; }
  }
  // Python 侧唯一入口：确认"这个会话页就是刚点的那单"
  window.__bjhConfirmGrab = () => {
    if (!isSessionUrl(location.href)) return { ok: false, reason: 'not_session_page' };
    let pending = null;
    try { pending = JSON.parse(localStorage.getItem('__BJH_PENDING_GRAB__') || 'null'); } catch (e) {}
    if (!pending) return { ok: false, reason: 'no_pending' };
    // 只认 90 秒内的点击，避免把用户手动打开的旧会话页误算成刚抢到的单
    if (Date.now() - (Number(pending.at) || 0) > 90000) {
      return { ok: false, reason: 'pending_expired' };
    }
    const pageQuestion = latestQuestion();
    const fullText = String(pending.fullText || pending.title || '') + ' ' + pageQuestion;
    const cls = classify(fullText);
    const feats = {
      hasImage: !!pending.hasImage || !!document.querySelector('img'),
      textLen: fullText.replace(/\s+/g, '').length,
      hasPrice: !!pending.hasPrice,
      cardCls: pending.cardCls || '', btnText: pending.btnText || ''
    };
    const key = cls.subject + '·' + cls.qtype;
    let typeStats = {};
    try { typeStats = JSON.parse(localStorage.getItem('__BJH_GRAB_TYPES__') || '{}') || {}; } catch (e) {}
    typeStats[key] = (Number(typeStats[key]) || 0) + 1;
    try { localStorage.setItem('__BJH_GRAB_TYPES__', JSON.stringify(typeStats)); } catch (e) {}
    let records = [];
    try { records = JSON.parse(localStorage.getItem('__BJH_GRAB_RECORDS__') || '[]') || []; } catch (e) {}
    const rec = {
      at: pending.at, confirmedAt: Date.now(), seq: pending.seq,
      title: pending.title, question: pageQuestion.slice(0, 120),
      subject: cls.subject, qtype: cls.qtype, features: feats,
      sessionUrl: String(location.href || '').slice(0, 200)
    };
    records.unshift(rec);
    if (records.length > 200) records.length = 200;
    try { localStorage.setItem('__BJH_GRAB_RECORDS__', JSON.stringify(records)); } catch (e) {}
    // 跨 tab 通知抢单页顶层面板：此时才播报；节奏沿用面板配置（不在此写死）
    // 文案只放基础句，账号类型前缀（「教育账号」「情感账号」）由顶层面板统一加，
    // 避免多层各加一次导致前缀重复。
    const order = {
      at: Date.now(), seq: pending.seq, title: pending.title,
      text: '抢到新订单，请及时处理。', typeStats
    };
    try { localStorage.setItem('__BJH_NEW_ORDER_CONFIRMED__', JSON.stringify(order)); } catch (e) {}
    try { localStorage.setItem('__BJH_LAST_GRAB__', String(Date.now())); } catch (e) {}
    try { localStorage.removeItem('__BJH_PENDING_GRAB__'); } catch (e) {}
    return { ok: true, seq: pending.seq, title: pending.title,
             subject: cls.subject, qtype: cls.qtype,
             features: feats, typeStats, record: rec };
  };
})()
"""


# 探测当前页面是否是抢单页：必须同时有「咨询抢单」标题和独立的「刷新」按钮，
# 避免首页侧边栏也有「咨询抢单」字样时误判
CHECK_JS = r"""() => {
  if (!document.body) return false;
  const href = location.href || '';
  const t = document.body.innerText || '';
  // 抢到单后百度会新开 tab 到会话页。会话页左侧菜单也有「咨询抢单」、页面也有
  // 「刷新」字样，旧兜底规则会把它误判成抢单页，注入后找不到刷新按钮且卡死。
  // 会话页 URL 明确不是 grabbing-orders → 一律排除，先于任何文本兜底。
  if (/consult-management|consult-desk|consult-orders|consultknowledge|webim|\/chat|\/message/i.test(href)) return false;
  // 最高可信：url 明确是抢单页
  if (href.indexOf('grabbing-orders') !== -1 && t.indexOf('刷新') !== -1) return true;
  // 排除百家号顶层主壳页（左侧有「发布作品 / 内容管理」主导航）
  if (t.indexOf('发布作品') !== -1 || t.indexOf('内容管理') !== -1) return false;
  // 会话页特征：会话列表含「服务已结束 / 已完成 / 推荐服务」，一律不算抢单页
  if (t.indexOf('服务已结束') !== -1 || t.indexOf('推荐服务') !== -1) return false;
  // 兜底：有「咨询抢单」标题且有「刷新」
  if (t.indexOf('咨询抢单') !== -1 && t.indexOf('刷新') !== -1) return true;
  return false;
}"""

# 登录态检测：返回多种信号，便于排查
LOGIN_CHECK_JS = r"""(accountName) => {
  const url = location.href;
  const txt = (document.body && document.body.innerText) || '';
  if (url.indexOf('/login') !== -1) return {logged:false, reason:'当前在登录页'};
  const avatars = document.querySelectorAll(
    'img[class*="avatar"],[class*="avatar"],[class*="user-info"],[class*="account"],[class*="header-user"]');
  const nameHit = !!(accountName && txt.indexOf(accountName) !== -1);
  const loginWord = (txt.match(/登\s*录/g) || []).length;
  const logged = nameHit || (avatars.length > 0 && loginWord === 0);
  return {logged, reason: nameHit ? '页面出现账号名' : (avatars.length ? '发现头像' : '未发现登录标识'),
          avatars: avatars.length, loginWord, url};
}"""

# 展开左侧「咨询中心」菜单，返回匹配到的元素数
EXPAND_MENU_JS = r"""(kw) => {
  const w = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT, {
    acceptNode(n) {
      const t = (n.nodeValue || '').replace(/\s+/g,' ').trim();
      if (!t || t.length > 20 || t.indexOf(kw) === -1) return NodeFilter.FILTER_REJECT;
      return NodeFilter.FILTER_ACCEPT;
    }
  });
  let n; const out = [];
  while ((n = w.nextNode())) {
    const el = n.parentElement;
    if (!el) continue;
    const r = el.getBoundingClientRect();
    if (r.width > 0 && r.height > 0) out.push(el);
  }
  const u = [...new Set(out)];
  if (u.length) { u[u.length - 1].click(); return u.length; }
  return 0;
}"""

# PC 三步流程：在页面内找到文本精确匹配的可点击元素，打标记供 locator 真实点击。
# React 组件不响应 JS .click()，故这里只负责定位+打标，真实点击交给 Python。
NAV_CLICK_JS = r"""(o) => {
  const kw = o.kw, loose = !!o.loose;
  if (!document.body) return false;
  document.querySelectorAll('[data-bjh-nav]').forEach(e=>e.removeAttribute('data-bjh-nav'));
  const w = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT, {
    acceptNode(n){
      const p = n.parentElement;
      if (p && p.closest && p.closest('#bjh-grabber-panel')) return NodeFilter.FILTER_REJECT;
      const t = (n.nodeValue||'').replace(/\s+/g,' ').trim();
      if (!t) return NodeFilter.FILTER_REJECT;
      if (loose) {
        // 宽松模式：文本以关键词开头且长度接近（容忍"咨询抢单 (3)"这类带计数）
        if (t.indexOf(kw) !== 0 || t.length > kw.length + 6) return NodeFilter.FILTER_REJECT;
      } else {
        // 精确匹配，避免"去抢单啦"等误命中
        if (t !== kw) return NodeFilter.FILTER_REJECT;
      }
      return NodeFilter.FILTER_ACCEPT;
    }
  });
  let n; const cands = [];
  while ((n = w.nextNode())) {
    let el = n.parentElement, cur = el;
    for (let i=0;i<5 && cur && cur!==document.body;i++){
      if (cur.matches('button,a,[role="button"],[class*="btn"],[class*="Btn"],[class*="button"],[class*="tab"],li')) { el=cur; break; }
      cur=cur.parentElement;
    }
    // 排除纯标题元素：抢单 iframe 顶部有 <span class="header-title">咨询抢单</span>，
    // 它含"抢单"字样但只是标题，点击它毫无意义。
    if (el.closest && el.closest('.header-title,.container-title,h1,h2,h3,[class*="header-title"],[class*="page-title"]')) continue;
    const r = el.getBoundingClientRect();
    const st = getComputedStyle(el);
    if (r.width>6 && r.height>6 && r.top>=0 && r.top<window.innerHeight
        && st.display!=='none' && st.visibility!=='hidden') {
      // 优先禁用"咨询中心"这类菜单父项：文本精确匹配已经过滤，按面积小的更像按钮
      cands.push({el, area:r.width*r.height});
    }
  }
  if (!cands.length) return false;
  cands.sort((a,b)=>a.area-b.area);
  cands[0].el.setAttribute('data-bjh-nav', '1');
  return true;
}"""


# 等待页面出现关键词（条件等待）。比固定 sleep 快得多：元素一出现立刻继续。
NAV_WAIT_JS = r"""(kws) => {
  if (!document.body) return false;
  const t = (document.body.innerText || '').replace(/\s+/g, ' ');
  for (let i = 0; i < kws.length; i++) if (t.indexOf(kws[i]) !== -1) return true;
  return false;
}"""


# ============================================================
#  账号配置
# ============================================================
HOME_URL = "https://baijiahao.baidu.com/"
# 旧版抢单页（百家号壳页）：只作历史兼容兜底，不再作为默认入口。
# 实测该页面只有外壳、刷新按钮藏在跨域 iframe 里、体验差，
# 且与百度知道的咨询工作台不是同一套页面。
GRAB_URL = "https://baijiahao.baidu.com/builder/rc/consult/consultorders"
# PC 端标准抢单流程入口：咨询中台 →（点）咨询抢单 →（点）去抢单 → 答题
CONSULT_DESK_URL = "https://zhidao.baidu.com/pages/consult/index/consult-desk?role=consultor"
# 百度知道「咨询抢单」直达地址（打开即是抢单列表 + 刷新按钮）
GRAB_ORDERS_URL = "https://zhidao.baidu.com/pages/consult/index/grabbing-orders?role=consultor&"
LOGIN_URL = "https://baijiahao.baidu.com/builder/theme/bjh/login"

ACCOUNTS = {
    "chrome": {
        "key": "chrome",
        "label": "Chrome / 我爱雪小宝",
        "account": "我爱雪小宝",
        # 账号类型（用户要求）：语音播报时先播「教育账号抢到新订单，请及时处理。」
        "accountType": "教育",
        "browser": "chrome",
        # Chrome 改用百度知道的抢单页（顶层直达，不再是百家号壳页+跨域 iframe）
        "grab_url": os.environ.get("BJH_CHROME_GRAB_URL", "") or GRAB_ORDERS_URL,
        # 复用真实 Chrome 用户数据目录（含已保存的百家号登录态/密码/历史）
        "profile": os.environ.get("BJH_CHROME_PROFILE", "") or os.path.join(
            os.environ.get("LOCALAPPDATA", "C:\\"), "Google", "Chrome", "User Data"),
        "color": "\033[96m",  # 青
    },
    "firefox": {
        "key": "firefox",
        "label": "Firefox / 我叫小宝嘟嘟",
        "account": "我叫小宝嘟嘟",
        # 账号类型（用户要求）：语音播报时先播「情感账号抢到新订单，请及时处理。」
        "accountType": "情感",
        "browser": "firefox",
        # Firefox 与 Chrome 保持一致：走百度知道的 PC 端流程
        # 【咨询中台】→（点）【咨询抢单】→（点）【去抢单】→ 抢单刷新页。
        # 不再用旧百家号壳页（baijiahao.baidu.com/builder/rc/consult/consultorders）：
        # 那只是外壳页、刷新按钮藏在跨域 iframe 里，且与百度知道咨询工作台不是一套页面。
        "grab_url": os.environ.get("BJH_FIREFOX_GRAB_URL", "") or CONSULT_DESK_URL,
        # 专用独立 profile（不是系统 Firefox 的 Profiles 目录）。
        # 原因：系统 Firefox 161 创建的 profile，Playwright 内置内核(159)打不开；
        # 系统官方 Firefox 又不支持 Playwright 的 juggler 协议，会卡在空白页。
        # 用程序专用目录 + 内置内核，首次需手动登录一次百度，登录态会持久保存。
        "profile": os.environ.get("BJH_FIREFOX_PROFILE", "") or os.path.join(
            os.path.dirname(os.path.abspath(__file__)), "_firefox_profile"),
        "color": "\033[95m",  # 洋红
    },
}

RESET = "\033[0m"


def ts():
    return datetime.now().strftime("%H:%M:%S")


def log(acc, msg):
    """带账号标识的线程安全日志"""
    print(f"[{ts()}] [{acc['label']}] {msg}", flush=True)


# 常见 Chromium 系浏览器安装路径（Chrome 优先，Edge 作为回退）
CHROME_CANDIDATES = [
    r"C:\Users\Administrator\AppData\Local\Google\Chrome\Bin\chrome.exe",  # 本机实际安装位置
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    os.path.expandvars(r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe"),
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
]


def find_chrome_exe():
    # 用户指定的实际安装位置（优先）
    custom = os.environ.get("BJH_CHROME_EXE", "")
    if custom and os.path.exists(custom):
        return custom
    for p in CHROME_CANDIDATES:
        if "chrome.exe" in p.lower() and os.path.exists(p):
            return p
    return None


def find_edge_exe():
    for p in CHROME_CANDIDATES:
        if "msedge.exe" in p.lower() and os.path.exists(p):
            return p
    return None


FIREFOX_CANDIDATES = [
    os.environ.get("BJH_FIREFOX_EXE", ""),                       # 用户显式指定优先
    r"C:\Program Files\Mozilla Firefox\firefox.exe",
    r"C:\Program Files (x86)\Mozilla Firefox\firefox.exe",
    os.path.expandvars(r"%LOCALAPPDATA%\Mozilla Firefox\firefox.exe"),
    r"C:\Program Files\Mozilla Firefox ESR\firefox.exe",
]


def find_firefox_exe():
    """查找本机已安装的 Firefox 程序（不再强制依赖 Playwright 内置内核）。"""
    for p in FIREFOX_CANDIDATES:
        if p and os.path.isfile(p):
            return p
    return None


def resolve_firefox_profile(profiles_root):
    """Firefox 的 user_data_dir 要指向具体的 profiles/<xxx>.default 目录，
    而不是 Profiles 根目录。自动挑一个可用的。"""
    if not os.path.isdir(profiles_root):
        return profiles_root
    env_p = os.environ.get("BJH_FIREFOX_PROFILE_DIR", "")
    if env_p and os.path.isdir(env_p):
        return env_p
    # 找 *.default* 目录，优先含 logins.json 的（有保存密码）
    candidates = []
    for d in os.listdir(profiles_root):
        p = os.path.join(profiles_root, d)
        if os.path.isdir(p) and ("default" in d.lower() or d.endswith(".default-release")):
            score = 1 if os.path.exists(os.path.join(p, "logins.json")) else 0
            candidates.append((score, p))
    if candidates:
        candidates.sort(reverse=True)
        return candidates[0][1]
    return profiles_root


def clear_chrome_crashed(profile):
    """彻底清掉 Chrome 的崩溃恢复痕迹，避免弹「要恢复页面吗？Chrome 未正确关闭」气泡。

    气泡由两个东西共同触发：
      1) Default/Preferences 里 profile.exit_type = "Crashed"
      2) Default/Sessions/ 下的会话文件（Tabs_* / Session_*）
    只改 Preferences 不够——只要 Sessions 文件还在，Chrome 仍会弹气泡。
    这里两者都清。必须在 Chrome 未运行时调用。失败不影响主流程。"""
    try:
        default_dir = os.path.join(profile, "Default")
        pref = os.path.join(default_dir, "Preferences")
        if os.path.isfile(pref):
            with open(pref, encoding="utf-8") as f:
                d = json.load(f)
            prof_node = d.setdefault("profile", {})
            changed = False
            if prof_node.get("exit_type") != "Normal":
                prof_node["exit_type"] = "Normal"
                changed = True
            if prof_node.get("exited_cleanly") is not True:
                prof_node["exited_cleanly"] = True
                changed = True
            if changed:
                tmp = pref + ".tmp"
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(d, f, ensure_ascii=False)
                os.replace(tmp, pref)
    except Exception:
        pass
    # 关键：删除会话恢复文件，这是气泡的直接来源
    try:
        sessions = os.path.join(default_dir, "Sessions")
        if os.path.isdir(sessions):
            for name in os.listdir(sessions):
                fp = os.path.join(sessions, name)
                if os.path.isfile(fp):
                    try:
                        os.remove(fp)
                    except Exception:
                        pass
    except Exception:
        pass
    # 另外清掉"上次会话"快捷方式（部分版本用这两个键触发气泡）
    try:
        pref = os.path.join(default_dir, "Preferences")
        if os.path.isfile(pref):
            with open(pref, encoding="utf-8") as f:
                d = json.load(f)
            sess = d.get("session", {})
            if sess.get("restore_on_startup") == 1 or sess.get("startup_urls"):
                sess["restore_on_startup"] = 5  # 打开新标签页，不恢复
                sess.pop("startup_urls", None)
                tmp = pref + ".tmp"
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(d, f, ensure_ascii=False)
                os.replace(tmp, pref)
    except Exception:
        pass


def get_screen_size():
    """返回物理屏幕像素尺寸 (宽, 高)。进程已设 DPI 感知，这里拿到的是真实分辨率。"""
    try:
        import ctypes
        u = ctypes.windll.user32
        w, h = u.GetSystemMetrics(0), u.GetSystemMetrics(1)
        if w > 0 and h > 0:
            return w, h
    except Exception:
        pass
    return 1366, 768


def get_work_area():
    """Windows 真正的工作区（已扣任务栏/停靠栏），返回 (left, top, right, bottom)。

    不能信 JS 的 screen.availHeight：Chrome 的 DPI 虚拟化、书签栏显隐、
    CDP 接管时的窗口状态都会让它与实际可用高度差 10~40px，
    咨询消息页底部固定输入栏正好被这几十像素裁到屏幕外。
    """
    try:
        import ctypes
        from ctypes import wintypes

        class RECT(ctypes.Structure):
            _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long),
                        ("right", ctypes.c_long), ("bottom", ctypes.c_long)]

        rect = RECT()
        ok = ctypes.windll.user32.SystemParametersInfoW(0x0030, 0, ctypes.byref(rect), 0)
        if ok and rect.bottom > rect.top and rect.right > rect.left:
            return (int(rect.left), int(rect.top), int(rect.right), int(rect.bottom))
    except Exception:
        pass
    sw, sh = get_screen_size()
    return (0, 0, sw, sh - 40)


def default_viewport_size():
    """没有实测数据时的兜底视口：工作区高减去浏览器 chrome 估值。"""
    wa = get_work_area()
    w = max(800, wa[2] - wa[0])
    h = max(400, (wa[3] - wa[1]) - 96)
    return (w, h)


def launch_context(pw, acc, headless=False):
    """按账号启动浏览器上下文，复用真实用户数据目录里的登录态"""
    browser = acc["browser"]
    prof = acc["profile"]
    # 标记浏览器类型：maximize_and_fullscreen 靠它决定走 CDP 还是 Win32 最大化。
    # 缺失时默认按 chrome 处理会让 Firefox 误走 CDP 分支（Firefox 无 CDP session，
    # 静默失败）→ 窗口不最大化、右侧留白、底部被任务栏裁切。
    acc["_browser"] = browser
    if browser == "chrome":
        clear_chrome_crashed(prof)
    # viewport=None：窗口自适应屏幕，不固定尺寸；配合启动参数实现最大化 + 100% 缩放
    common = dict(headless=headless, viewport=None)
    if browser == "firefox":
        # 用 Playwright 内置内核 + 程序专用 profile。
        # 不再用系统已安装的 firefox.exe：系统 Firefox 161 不支持 Playwright 的
        # juggler 协议，窗口能开但连不上，卡在空白页；且系统 profile 版本比内置
        # 内核(159)新，内置内核也打不开。专用目录避开这两点，登录态首次登录后持久保存。
        os.makedirs(prof, exist_ok=True)
        log(acc, f"Firefox 配置目录（专用）：{prof}")
        for lk in ("parent.lock", ".lock"):
            lp = os.path.join(prof, lk)
            if os.path.isfile(lp):
                try:
                    os.remove(lp)
                    log(acc, f"已清理 Firefox 残留锁：{lk}")
                except Exception:
                    pass
        kw = dict(common)
        # 语音播报：允许无手势自动播放，否则 speechSynthesis 可能静默不播
        kw["firefox_user_prefs"] = {
            "media.autoplay.default": 0,
            "media.autoplay.blocking_policy": 0,
            "media.autoplay.block-webaudio": False,
            # V-0.0.10：让 window.open('_blank') 在【同一窗口的新标签页】打开，
            # 而不是新开一个浏览器窗口。Playwright Firefox 的 ctx.new_page()
            # 会新开独立窗口（已知行为差异，GitHub #4123），所以恢复抢单时
            # 改用 window.open + expect_page；这些偏好是让 _blank 走 tab 的关键。
            # 3 = 新标签页；restriction=0 = 不对 window.open 强制改回新窗口。
            "browser.link.open_newwindow": 3,
            "browser.link.open_newwindow.restriction": 0,
        }
        c = pw.firefox.launch_persistent_context(prof, **kw)
        log(acc, "✔ 已用 Playwright 内置 Firefox 内核启动（专用 profile）")
        # Firefox 同样需要最大化铺满工作区，否则右侧留白、底部被任务栏裁切
        maximize_and_fullscreen(c, acc)
        return c
    # Chrome：使用真实 Chrome User Data
    os.makedirs(prof, exist_ok=True)
    chrome = os.environ.get("BJH_CHROME_EXE", "") or find_chrome_exe()
    kwargs = dict(common)
    # 启用 Chrome 沙箱，避免命令行出现 --no-sandbox 而弹出"不受支持的命令行标记"提示条
    kwargs["chromium_sandbox"] = True
    # 全屏最大化启动、界面缩放锁定 100%、隐藏信息栏
    # 获取物理屏幕分辨率（进程已 DPI 感知），显式设置窗口大小
    sw, sh = get_screen_size()
    size_arg = f"--window-size={sw},{sh}"
    kwargs["args"] = [
        "--start-maximized",              # 启动时窗口最大化
        size_arg,                         # 显式匹配屏幕分辨率
        "--force-device-scale-factor=1",  # 界面缩放固定 100%
        "--disable-features=TranslateUI",
        "--disable-infobars",             # 隐藏信息栏
        "--disable-session-crashed-bubble",  # 不弹"Chrome 未正确关闭，要恢复页面吗"
        "--no-first-run",
        "--no-default-browser-check",
        # 语音播报：绕过自动播放策略，否则没有"用户手势"时 speechSynthesis 可能不出声
        "--autoplay-policy=no-user-gesture-required",
    ]
    # 取证开关（默认关，仅排障用）：BJH_DEBUG_PORT=9223 时给 Chrome 加调试端口，
    # 便于用 CDP 连真实百度页面取证 tab/窗口/面板状态。正常运行不设此变量即可。
    _dbg_port = os.environ.get("BJH_DEBUG_PORT", "").strip()
    if _dbg_port.isdigit():
        kwargs["args"].append(f"--remote-debugging-port={_dbg_port}")
        log(acc, f"⚙ 取证模式：Chrome 调试端口 {_dbg_port} 已开启")
    if chrome and os.path.exists(chrome):
        kwargs["executable_path"] = chrome
        log(acc, f"Chrome 程序：{chrome}")
    else:
        # 没指定/找不到 exe 时，交给系统默认 Chrome（channel 要求已安装）
        kwargs["channel"] = "chrome"
        log(acc, "使用系统默认 Chrome（未找到自定义 exe 路径）")
    log(acc, f"Chrome 配置目录：{prof}")
    def _do_launch():
        c = pw.chromium.launch_persistent_context(prof, **kwargs)
        maximize_and_fullscreen(c, acc)
        return c

    def _looks_like_occupied(err):
        low = str(err).lower()
        return ("in use" in low or "lock" in low or "profile" in low
                or "occupied" in low or "正在使用" in str(err)
                or "user data dir" in low)

    try:
        return _do_launch()
    except Exception as e:
        if not _looks_like_occupied(e):
            raise
        # 预检可能漏判（尤其用户已手动开着 Chrome）。这里兜底：强制关闭占用进程后重试一次。
        log(acc, "启动发现用户数据目录被占用，尝试自动关闭占用进程后重启…")
        owners = profile_owner_pids(acc)
        for pid in owners:
            try:
                subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                               capture_output=True, timeout=10)
            except Exception:
                pass
        # 再兜底：若 CIM 没查到但确实占用，按进程名强制关闭。
        # 本机 Chrome 进程名是「Google Chrome.exe」（带空格），只杀 chrome.exe 查不到。
        leftover = profile_owner_pids(acc)
        if leftover:
            log(acc, f"仍有 {len(leftover)} 个占用进程，按进程名强制关闭 Chrome")
        else:
            log(acc, "占用进程枚举为空，按进程名强制关闭 Chrome 后重试")
        for proc_name in ("Google Chrome.exe", "chrome.exe"):
            try:
                subprocess.run(["taskkill", "/IM", proc_name, "/T", "/F"],
                               capture_output=True, timeout=15)
            except Exception:
                pass
        for _ in range(8):
            if not profile_owner_pids(acc):
                break
            time.sleep(1)
        try:
            c = _do_launch()
            log(acc, "已自动接管浏览器，启动成功 ✅")
            return c
        except Exception as e2:
            raise RuntimeError(
                f"用户数据目录被占用且自动接管失败：{str(e2)[:150]}。请手动关闭该浏览器全部窗口后重试。"
            )


# ============ 直接接管已打开浏览器（CDP，不关闭不重启）============
# 普通方式打开的 Chrome 没有调试端口，Playwright 无法附着；同一 User Data
# 又只允许一个进程，所以旧逻辑只能先杀掉再启动。若用户用「预打开浏览器.bat」
# 带 --remote-debugging-port 启动 Chrome，这里可直接连上去接管原标签页。
CDP_PORT = int(os.environ.get("BJH_CDP_PORT", "9222") or 9222)

# 命令行是否显式指定了刷新间隔（--interval-min/--interval-max）。
# 显式指定 → 命令行优先；未指定 → 面板上次填写值优先（用户要求"填多少显示多少"）。
interval_explicit = False


def cdp_alive(port=None):
    """检测本机 Chrome 调试端口是否可用"""
    p = port or CDP_PORT
    try:
        with urllib.request.urlopen(
                f"http://127.0.0.1:{p}/json/version", timeout=2) as r:
            data = json.loads(r.read().decode("utf-8", "replace"))
            return bool(data.get("Browser"))
    except Exception:
        return False


def connect_context(pw, acc, headless=False):
    """通过调试端口连接已打开的浏览器，返回其默认 context（浏览器不会被关闭）"""
    browser = pw.chromium.connect_over_cdp(f"http://127.0.0.1:{CDP_PORT}")
    ctx = browser.contexts[0] if browser.contexts else browser.new_context()
    acc["_cdp_mode"] = True
    log(acc, f"✔ 已通过调试端口 {CDP_PORT} 接管已打开的浏览器（不关闭、不重启）")
    maximize_and_fullscreen(ctx, acc)
    return ctx


def open_context(pw, acc, headless=False):
    """优先 CDP 接管已打开浏览器；不可用再回退到原来的启动流程"""
    if acc.get("browser") == "chrome" and cdp_alive():
        try:
            return connect_context(pw, acc, headless)
        except Exception as e:
            log(acc, f"调试端口连接失败（{str(e)[:90]}），回退到启动新浏览器")
    return launch_context(pw, acc, headless)


def close_context(ctx, acc=None):
    """CDP 模式下只断开连接，绝不关闭用户正在用的浏览器"""
    if acc and acc.get("_cdp_mode"):
        return
    try:
        ctx.close()
    except Exception:
        pass


def maximize_and_fullscreen(ctx, acc):
    """窗口最大化铺满工作区 + 视口高度实测校准，保证底部输入栏/发送按钮完整可见。

    历史坑：V-0.0.32 用 `screen.availHeight - (outerHeight-innerHeight)` 算视口高度，
    但 Chrome 的 DPI 虚拟化、书签栏显隐、CDP 接管时的窗口状态都会让这两个值偏差
    10~40px，页面底部固定栏被压到任务栏下面（用户截图：发送按钮只露出上半截）。
    修法：以 Windows SPI_GETWORKAREA 的真实工作区为准，设置视口后回读
    `window.screenY + chromeH + innerHeight` 与工作区底边比较，超了就再收，最多 3 轮。
    """
    try:
        import ctypes
        from ctypes import wintypes
        import time as _time
        u = ctypes.windll.user32
        EnumWindowsProc = ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)
        hwnds = []

        # 工作区几何要在 do_maximize 之前取好：MoveWindow 强制铺满要用到
        wa_l, wa_t, wa_r, wa_b = get_work_area()

        def cb(hwnd, lparam):
            if u.IsWindowVisible(hwnd):
                n = u.GetWindowTextLengthW(hwnd)
                if n > 0:
                    buf = ctypes.create_unicode_buffer(n + 1)
                    u.GetWindowTextW(hwnd, buf, n + 1)
                    title = buf.value
                    # 窗口标题匹配（实测得出）：
                    #   Chrome → "咨询接单 - Google Chrome"
                    #   Firefox 内核 → "咨询接单 — Nightly"（不含 "Firefox" 字样！）
                    # 之前只匹配 Chrome 关键字，Firefox 一个都不命中 →
                    # Win32 兜底最大化从未执行 → 右侧留白 + 底部被任务栏裁切。
                    low = title.lower()
                    if ("chrome" in low or "firefox" in low or "nightly" in low
                            or "百度" in title or "百家号" in title
                            or "咨询抢单" in title or "咨询接单" in title
                            or "咨询中台" in title or "抢单" in title):
                        hwnds.append(hwnd)
            return True

        # 必须真正执行一次枚举：只定义回调不调用 → hwnds 永远为空 →
        # 所有 Win32 兜底（最大化 / MoveWindow 铺满）都不会执行，
        # 症状就是「右侧留白 + 底部被任务栏裁切」。
        try:
            u.EnumWindows(EnumWindowsProc(cb), 0)
        except Exception:
            pass

        def move_to_workarea():
            """用 Win32 MoveWindow 把窗口精确铺满工作区。
            实测：Playwright 内核 innerWidth 恒锁 1280，只有显式 set_viewport_size(1366)
            才能让内容铺满；而 set_viewport_size 会取消最大化，必须再用 MoveWindow
            把窗口矩形摆到工作区（0,0,1366,720），两者配合才是真正的"全屏展示"。"""
            # 每次都重新枚举：浏览器窗口标题要等页面加载后才变成「咨询抢单 - Google Chrome」
            # /「咨询接单 — Nightly」，首次枚举时可能还是 about:blank 匹配不到。
            hwnds.clear()
            try:
                u.EnumWindows(EnumWindowsProc(cb), 0)
            except Exception:
                pass
            if not hwnds:
                return
            for h in hwnds:
                try:
                    # V-0.0.26 问题4：跳过用户主动最小化的窗口，否则 MoveWindow
                    # 会把最小化窗口强行摆回屏幕、变相取消最小化。
                    if u.IsIconic(h):
                        continue
                    u.MoveWindow(h, wa_l, wa_t, wa_r - wa_l, wa_b - wa_t, True)
                except Exception:
                    pass
            _time.sleep(0.35)

        def do_maximize():
            # 方式1（最可靠）：CDP 直接把目标窗口状态设为 maximized。
            # Win32 标题匹配在窗口标题是「咨询抢单 - Google Chrome」等场景下
            # 可能枚举不到/置位失败，导致浏览器停在"还原"状态（用户截图实况）。
            # 每次最大化前重新枚举：窗口标题要等页面加载后才变成可匹配的标题。
            hwnds.clear()
            try:
                u.EnumWindows(EnumWindowsProc(cb), 0)
            except Exception:
                pass
            cdp_done = False
            try:
                if acc.get("_browser", "chrome") != "firefox":
                    seen_windows = set()
                    for pg in ctx.pages:
                        try:
                            ses = ctx.new_cdp_session(pg)
                            # 不传 targetId：CDP 会用当前 session 自身的目标，避免
                            # Playwright 的 page.guid 与 CDP targetId 不一致导致查不到窗口
                            info = ses.send("Browser.getWindowForTarget")
                            wid = info.get("windowId") if isinstance(info, dict) else None
                            if not wid or wid in seen_windows:
                                continue
                            seen_windows.add(wid)
                            # V-0.0.26 问题4：用户主动最小化的窗口一律尊重，绝不拉回。
                            bds = ses.send("Browser.getWindowBounds", {"windowId": wid})
                            if (bds.get("bounds") or {}).get("windowState") == "minimized":
                                continue
                            ses.send("Browser.setWindowBounds", {
                                "windowId": wid,
                                "bounds": {"windowState": "maximized"}
                            })
                            cdp_done = True
                        except Exception:
                            continue
            except Exception:
                pass
            # 方式2：Win32 SW_MAXIMIZE + MoveWindow 强制铺满工作区（Firefox / CDP 不可用时）
            # MoveWindow 直接指定窗口矩形，是"真正铺满"最可靠的兜底：
            # 最大化在多显示器/任务栏自动隐藏/DPI 缩放下可能只铺到 90%，
            # 导致右侧留白、底部被任务栏裁切。
            for h in hwnds:
                try:
                    # V-0.0.26 问题4：用户主动最小化(IsIconic)的窗口必须尊重，不拉回。
                    if u.IsIconic(h):
                        continue
                    u.ShowWindow(h, 3)   # SW_MAXIMIZE
                    u.SetForegroundWindow(h)
                except Exception:
                    pass
            if cdp_done or hwnds:
                _time.sleep(0.3)        # 等最大化动画结束，否则量到的是旧几何
            # 方式3：兜底强制铺满工作区（放到最大化之后，覆盖最大化不彻底的情况）
            if hwnds:
                move_to_workarea()

        def geom(pg):
            try:
                return pg.evaluate("""() => ({
                    screenY: window.screenY || 0,
                    chromeH: Math.max(0, (window.outerHeight || 0) - (window.innerHeight || 0)),
                    innerH: window.innerHeight || 0,
                    innerW: window.innerWidth || 0
                })""")
            except Exception:
                return {}

        work_h = max(400, wa_b - wa_t)
        sw, sh = get_screen_size()
        # 宽度锁到物理屏宽：Chrome 受 DPI 虚拟化影响，JS 里 screen.availWidth 只报
        # 1280，但窗口内容区实际 1366——取 1280 右侧就会空出 86px 留白。
        target_w = max(sw, wa_r - wa_l)
        target_h = 0
        final_note = ""

        # 第 1 步：先最大化并量「最大化状态下」的 chrome 高度。
        # 必须在设视口前量：一旦 set_viewport_size，窗口会退出最大化，chrome 从 68px
        # 变成 134px，用 134 去算会让视口白矮 60+px（不是底部裁切，而是铺不满）。
        do_maximize()
        first = geom(ctx.pages[0]) if ctx.pages else {}
        chrome_max = int(first.get("chromeH") or 68)
        top_off = max(0, int(first.get("screenY") or 0) - wa_t)

        # 第 2 步：按真实工作区算视口高度并写入。
        # 关键（实测）：Playwright 内核的 innerWidth 恒定锁在 1280（DPI 虚拟化上限），
        # 光靠窗口最大化/CDP bounds 都拉不满——必须显式 set_viewport_size(1366)。
        # 但 set_viewport_size 会取消最大化，所以之后用 Win32 MoveWindow 精确铺满工作区，
        # 而不是再"最大化"（最大化会又把 inner 拉回 1280 并让底边越界）。
        target_h = max(400, work_h - top_off - chrome_max)
        for pg in ctx.pages:
            try:
                pg.set_viewport_size({"width": target_w, "height": target_h})
            except Exception:
                pass
            try:
                pg.evaluate("document.body.style.zoom = '1'; document.documentElement.style.zoom = '1';")
            except Exception:
                pass
        _time.sleep(0.4)
        # 用 MoveWindow 把窗口精确铺到工作区（实测有效：outer=1366x720 / inner=1366x652）
        move_to_workarea()
        final_note = f"视口 {target_w}×{target_h} · 工作区高 {work_h}"

        # 第 3 步：回读校验。依旧越界或没铺满宽就按差值再收一点（最多 2 轮）。
        for attempt in range(2):
            after = geom(ctx.pages[0]) if ctx.pages else {}
            if not after:
                break
            real_bottom = (int(after.get("screenY") or 0)
                           + int(after.get("chromeH") or chrome_max)
                           + int(after.get("innerH") or target_h))
            inner_w = int(after.get("innerW") or 0)
            overflow = real_bottom - wa_b
            width_gap = (wa_r - wa_l) - inner_w
            if overflow <= 2 and width_gap <= 8:
                final_note = (f"视口 {target_w}×{target_h} · 工作区高 {work_h} · "
                              f"视口底边 {real_bottom}/{wa_b} · 内容宽 {inner_w}/{wa_r - wa_l}")
                break
            if overflow > 2:
                target_h = max(400, target_h - overflow)
            for pg in ctx.pages:
                try:
                    pg.set_viewport_size({"width": target_w, "height": target_h})
                except Exception:
                    pass
            _time.sleep(0.3)
            move_to_workarea()
            final_note = (f"视口 {target_w}×{target_h} · 工作区高 {work_h} · "
                          f"校准 溢出{overflow}px 宽差{width_gap}px 后重设")
        try:
            acc["_viewport"] = (target_w, target_h)
        except Exception:
            pass
        # 回读窗口真实几何：内容宽度(innerW)不足工作区宽 = 右侧留白；
        # 窗口底边越界 = 底部被任务栏裁切。两者都留在日志里，方便定位。
        real_w = 0
        inner_w_now = 0
        bot_now = 0
        try:
            g = ctx.pages[0].evaluate("""() => ({
                w: window.outerWidth || 0, iw: window.innerWidth || 0,
                sy: window.screenY || 0, oh: window.outerHeight || 0
            })""") if ctx.pages else {}
            real_w = int(g.get("w") or 0)
            inner_w_now = int(g.get("iw") or 0)
            bot_now = int(g.get("sy") or 0) + int(g.get("oh") or 0)
        except Exception:
            pass
        warns = []
        if inner_w_now and inner_w_now < wa_r - wa_l - 8:
            warns.append(f"内容宽 {inner_w_now} < 工作区宽 {wa_r - wa_l}（右侧留白）")
        if bot_now and bot_now > wa_b + 2:
            warns.append(f"窗口底边 {bot_now} > 工作区底边 {wa_b}（底部被任务栏遮挡）")
        fit = ("  ⚠ " + "；".join(warns)) if warns else ""
        log(acc, f"窗口已铺满工作区（匹配 {len(hwnds)} 个窗口），{final_note}（缩放 100%）{fit}")
    except Exception as e:
        log(acc, f"最大化设置（可忽略）：{str(e)[:80]}")


def _cdp_maximize_all(ctx, acc, u, hwnds):
    """V-0.0.20：把所有 Chrome 窗口真正设为 maximized（不抢焦点），
    覆盖 normal(还原) / minimized(最小化) / fullscreen 三种导致"缩小"的状态。

    ★ 决定性取证（verify_minimized.py）：窗口被最小化后，直接
      CDP setWindowBounds({windowState:'maximized'}) 会报错
      「To maximize a minimized or fullscreen window, first restore it」，
      必须先设 normal 再设 maximized 才能恢复。V-0.0.19 只判 IsZoomed，
      最小化窗口也会被判为"未最大化"→直接 maximized→报错被吞→永远救不回，
      这正是用户第 4 次反馈"缩小最小化且不能立马恢复"的真因。

    CDP 的 windowState 可能滞后于 Win32 实际状态，所以：
      · 用 Win32 IsIconic/IsZoomed 判真实状态决定是否需要处理；
      · 处理时读 CDP windowState，若为 minimized/fullscreen 先 normal 再 maximized；
      · 逐窗口独立处理，一个失败不影响其它；
    返回是否至少成功处理了一个窗口。
    """
    done = False
    if acc.get("_browser", "chrome") == "firefox":
        return False
    # ★ V-0.0.26 决定性修复（真实浏览器取证 v26_forensics.py ②b 复现的 FAIL）：
    #   CDP 的 windowState【滞后于】Win32 IsIconic——窗口被用户点最小化后，
    #   CDP getWindowBounds 仍报 normal/maximized，于是下面 cur 不是 "minimized"，
    #   会执行 setWindowBounds(maximized) 把最小化窗口强行拉回 → 用户"无法最小化"。
    #   V-0.0.24 只判 CDP cur=="minimized" 根本拦不住这个滞后窗口。
    #   修复：以 Win32 IsIconic 为权威——只要本账号存在被用户最小化的窗口，
    #   本轮对所有窗口一律零动作（程序从不主动最小化，这必是用户意图，必须尊重）。
    #   代价仅是本轮不校准其它窗口，用户还原后下一拍 watchdog 立即恢复最大化。
    try:
        if any(u.IsIconic(h) for h in hwnds):
            return False
    except Exception:
        pass
    seen = set()
    try:
        for pg in ctx.pages:
            try:
                if pg.is_closed():
                    continue
                ses = ctx.new_cdp_session(pg)
                info = ses.send("Browser.getWindowForTarget")
                wid = info.get("windowId") if isinstance(info, dict) else None
                if not wid or wid in seen:
                    continue
                seen.add(wid)
                bounds = ses.send("Browser.getWindowBounds", {"windowId": wid})
                cur = (bounds.get("bounds") or {}).get("windowState")
                # ★ V-0.0.24 尊重用户最小化（用户第4类问题：点最小化又被拉回）：
                #   程序从不主动最小化窗口，windowState='minimized' 一定是用户手动点
                #   了最小化按钮 → 必须尊重、绝不拉回，抢单在后台继续静默刷新。
                #   之前 V-0.0.20 把 minimized 也当"要恢复的缩小态"强制 normal→maximized，
                #   导致用户一最小化就被 watchdog(每1s)立刻拉回，表现为"无法最小化"。
                if cur == "minimized":
                    continue
                # V-0.0.21 防抖：已 maximized 零动作；fullscreen 先 normal 再 maximized。
                if cur == "maximized":
                    continue
                if cur == "fullscreen":
                    ses.send("Browser.setWindowBounds", {
                        "windowId": wid, "bounds": {"windowState": "normal"}})
                # cur == normal（还原态，如新 tab/程序操作导致缩小）→ 恢复 maximized
                ses.send("Browser.setWindowBounds", {
                    "windowId": wid, "bounds": {"windowState": "maximized"}})
                done = True
            except Exception:
                continue
    except Exception:
        pass
    return done


def enforce_fullscreen_watchdog(ctx, acc, force=False, quiet=False, activate=True):
    """V-0.0.13 幂等守护：保证【所有浏览器窗口 + 所有 tab】始终全屏铺满工作区。

    为什么需要它（用户 2026-12-06 反馈）：
      maximize_and_fullscreen() 只在启动早期跑一次，那时页面多为 about:blank，
      窗口标题/几何未稳定；之后无论「人工点开咨询消息新 tab」「抢单恢复新建 tab」
      还是「点击菜单改变布局」，都没有再校准——表现为新 tab 没最大化、底部被
      任务栏遮盖、咨询消息页看不到发送按钮。
    本函数与 maximize_and_fullscreen 用同一套已验证有效的策略
      （set_viewport_size 让 innerWidth 铺满 + Win32 MoveWindow 精确铺满工作区），
      但做成【幂等】：几何已正确时不做任何动作，不抢焦点、不打断人工回复。
      · force=True：启动时强制校准一次；
      · 守护循环里每 3 秒调用：只在偏离工作区时才动手。
    """
    try:
        import ctypes
        from ctypes import wintypes
        u = ctypes.windll.user32
        EnumWindowsProc = ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)
        wa_l, wa_t, wa_r, wa_b = get_work_area()
        sw, sh = get_screen_size()
        target_w = max(sw, wa_r - wa_l)

        # ① 枚举本账号所有浏览器窗口（标题关键词与 maximize_and_fullscreen 一致）
        hwnds = []

        def cb(h, lparam):
            if u.IsWindowVisible(h):
                n = u.GetWindowTextLengthW(h)
                if n > 0:
                    buf = ctypes.create_unicode_buffer(n + 1)
                    u.GetWindowTextW(h, buf, n + 1)
                    t = buf.value
                    low = t.lower()
                    if ("chrome" in low or "firefox" in low or "nightly" in low
                            or "百度" in t or "百家号" in t
                            or "咨询" in t or "抢单" in t or "接单" in t):
                        hwnds.append(h)
            return True

        try:
            u.EnumWindows(EnumWindowsProc(cb), 0)
        except Exception:
            pass

        # ★ V-0.0.26 问题4决定性修复（真实浏览器取证 ②b 复现）：
        #   用户主动最小化窗口后，CDP windowState 滞后 + 步骤③ set_viewport_size 的
        #   Playwright 副作用（会自动还原并最大化窗口）都会把最小化窗口强行拉回，
        #   逐步骤加 IsIconic 守卫仍会漏（page 与 hwnd 映射不可靠）。
        #   最可靠：只要本账号【任一窗口处于最小化 IsIconic】，整个 watchdog 本轮
        #   一律零动作、直接返回 0——程序从不主动最小化，这必是用户意图，必须完全尊重。
        #   抢单不受影响：Playwright 在后台最小化窗口照常静默点击/刷新；用户还原后
        #   下一拍 watchdog 立即恢复最大化（②c 已验证还原态恢复路径）。
        try:
            if any(u.IsIconic(h) for h in hwnds):
                return 0
        except Exception:
            pass

        changed = 0

        # V-0.0.20：CDP 最大化所有窗口（Chrome），统一走 _cdp_maximize_all——
        # 覆盖还原态 / 最小化 / 全屏三种"缩小"状态（最小化必须先 normal 再 maximized，
        # V-0.0.19 直接 maximized 会被 CDP 拒绝且被吞异常，救不回最小化窗口）。
        cdp_max_done = _cdp_maximize_all(ctx, acc, u, hwnds)
        if cdp_max_done:
            changed += 1

        # ② 窗口几何（幂等关键）：
        #   真正最大化的窗口，GetWindowRect 会含 ±8px 阴影边框（如 -8,-8,1374,728），
        #   若拿它和工作区逐像素比会永远判成"偏离"→ 每轮反复 MoveWindow → 窗口抖动。
        #   所以：IsZoomed=True 的窗口直接跳过（真最大化本身已铺满工作区）；
        #   只有【未最大化且明显偏离】才 ShowWindow(SW_MAXIMIZE) 铺满。
        #   V-0.0.18：CDP 已把 Chrome 窗口设最大化后，Win32 这边通常 IsZoomed=True
        #   会跳过；Firefox 无 CDP，仍在下面用 ShowWindow(SW_MAXIMIZE) 真最大化。
        for h in hwnds:
            try:
                # ★ V-0.0.24：用户主动最小化(IsIconic=True)必须尊重，绝不动它——
                # 程序从不主动最小化，这一定是用户点的最小化按钮。守护期每1秒都跑，
                # 若这里 ShowWindow 恢复，用户就"无法最小化"（第4类问题真因）。
                # 最小化不影响抢单：Playwright 点击/刷新在后台窗口照常执行。
                if u.IsIconic(h):
                    continue
                if u.IsZoomed(h):
                    continue   # 已真正最大化 = 已铺满，零动作
                r = wintypes.RECT()
                u.GetWindowRect(h, ctypes.byref(r))
                off = (abs(r.left - wa_l) > 12 or abs(r.top - wa_t) > 12
                       or abs(r.right - wa_r) > 12 or abs(r.bottom - wa_b) > 12)
                if force or off:
                    if activate or acc.get("_browser", "chrome") == "firefox":
                        # 启动 force / Firefox 无 CDP：直接 ShowWindow 真最大化。
                        # V-0.0.19：Firefox 守护期也走这里（它没有 CDP 路），
                        # ShowWindow(SW_MAXIMIZE) 会置前，随后由调用方焦点保护归位。
                        u.ShowWindow(h, 3)
                    elif not cdp_max_done:
                        # V-0.0.19：Chrome 守护期 CDP 最大化失败兜底。
                        # 不再用 SetWindowPos 铺几何——那只会让窗口停在"还原态样式"
                        # （边框/标题栏是还原态，用户看到"缩小"）；必须用 SW_MAXIMIZE
                        # 设成真最大化。会置前，但这是 CDP 失效时的罕见兜底。
                        u.ShowWindow(h, 3)
                    # Chrome 且 CDP 已成功：步骤①已真最大化，这里零动作（不铺几何，
                    # 避免把已最大化窗口又 SetWindowPos 成还原态）。
                    changed += 1
            except Exception:
                pass

        # ③ 视口：所有 page 铺满工作区（目标视口取启动时校准值 acc["_viewport"]）
        vp = acc.get("_viewport") or (target_w, max(400, (wa_b - wa_t) - 80))
        target_h = int(vp[1])
        viewport_touched = False
        for pg in list(ctx.pages):
            try:
                if pg.is_closed():
                    continue
                g = pg.evaluate(
                    "() => ({w: window.innerWidth||0, h: window.innerHeight||0})")
                if (abs(int(g.get("w") or 0) - target_w) > 12
                        or abs(int(g.get("h") or 0) - target_h) > 12):
                    pg.set_viewport_size({"width": target_w, "height": target_h})
                    changed += 1
                    viewport_touched = True
                # 锁定 100% 缩放（幂等）
                pg.evaluate(
                    "document.body.style.zoom='1';document.documentElement.style.zoom='1';")
            except Exception:
                pass

        # ④ set_viewport_size 会取消窗口 maximization → 重新铺满恢复。
        #   V-0.0.18：Chrome 用 CDP 恢复 maximized（不抢焦点）；Firefox 用
        #   ShowWindow(SW_MAXIMIZE) 真最大化；都不行才 SetWindowPos 铺几何兜底。
        if viewport_touched and hwnds:
            restored = False
            if acc.get("_browser", "chrome") != "firefox":
                # V-0.0.20：统一走 _cdp_maximize_all（含 minimized 先 normal 的逻辑）。
                # 注意：set_viewport_size 后窗口是被还原态(normal)，IsZoomed=False，
                # 这里必然触发，重设 maximized 幂等无副作用。
                restored = _cdp_maximize_all(ctx, acc, u, hwnds)
            if not restored:
                for h in hwnds:
                    try:
                        # ★ V-0.0.26 问题4残留真因：_cdp_maximize_all 对 minimized 窗口
                        #   continue 后返回 False，被这里误判为"CDP失败"，于是 ShowWindow/
                        #   SetWindowPos 兜底把用户主动最小化的窗口强行恢复显示（无法最小化）。
                        #   必须在兜底前再判一次 IsIconic：用户最小化的窗口一律不动。
                        if u.IsIconic(h):
                            continue
                        if u.IsZoomed(h):
                            continue   # 已真最大化，零动作
                        if activate or acc.get("_browser", "chrome") == "firefox":
                            u.ShowWindow(h, 3)
                        else:
                            u.SetWindowPos(h, 0, wa_l, wa_t, wa_r - wa_l, wa_b - wa_t, 0x0014)
                    except Exception:
                        pass

        if changed and not quiet:
            log(acc, f"🖥 已校准 {changed} 处窗口/视口为全屏铺满"
                     f"（工作区 {wa_r - wa_l}×{wa_b - wa_t}，所有 tab 生效）")
        return changed
    except Exception as e:
        log(acc, f"全屏守护（可忽略）：{str(e)[:80]}")
        return 0


def nav_click_text(ctx, kw, acc, exclude_hint=None, scope=None):
    """在所有 page/frame 中找文本为 kw 的可点击元素，用真实鼠标点击。
    返回是否点中。exclude_hint 用于日志区分是第几步。
    scope 非空时只在该页面列表（含其 iframe）内查找——恢复抢单时必须限定范围，
    否则可能点到用户其它标签页里的同名菜单。

    V-0.0.53：精确匹配失败后再放宽一次（前缀匹配，容忍"咨询抢单 (3)"这类带计数）。
    百度知道的菜单项常带角标/箭头子元素，纯精确匹配会漏点。
    """
    targets = []
    try:
        if scope is not None:
            for t in scope:
                targets.append(t)
                try:
                    targets.extend([fr for fr in t.frames])
                except Exception:
                    pass
        else:
            targets = list(ctx.pages) + [fr for pg in ctx.pages for fr in pg.frames]
    except Exception:
        return False
    for loose in (False, True):
        for t in targets:
            try:
                # ⚠️ Playwright 的 evaluate 只接受【一个】参数，必须打包成对象传，
                #    直接传 (kw, loose) 会抛 TypeError。
                if t.evaluate(NAV_CLICK_JS, {"kw": kw, "loose": loose}):
                    btn = t.locator('[data-bjh-nav="1"]').first
                    if btn.count() > 0:
                        btn.scroll_into_view_if_needed(timeout=2000)
                        btn.click(timeout=4000)
                        log(acc, f"✔ 导航点击{kw if not exclude_hint else exclude_hint}成功"
                                 + ("（宽松匹配）" if loose else ""))
                        return True
            except Exception:
                continue
    return False


def wait_text_any(ctx, kws, timeout=10, poll_ms=400, scope=None):
    """条件等待：页面出现任一关键词即返回 True（超时返回 False）。
    scope 为 None 时搜索全部页面/frame，否则只搜指定页面。
    这是 V-0.0.53 的主要性能优化点：把固定 sleep 换成条件等待。"""
    deadline = time.time() + timeout
    while True:
        try:
            if scope is not None:
                targets = []
                for t in scope:
                    targets.append(t)
                    try:
                        targets.extend([fr for fr in t.frames])
                    except Exception:
                        pass
            else:
                targets = list(ctx.pages) + [fr for pg in ctx.pages for fr in pg.frames]
            for t in targets:
                try:
                    if t.evaluate(NAV_WAIT_JS, kws):
                        return True
                except Exception:
                    continue
        except Exception:
            pass
        if time.time() >= deadline:
            return False
        time.sleep(poll_ms / 1000.0)


def grab_frame_now(ctx):
    """立即在所有标签页里找抢单 frame（不等待）。返回 (page, frame) 或 (None, None)。"""
    try:
        return find_grab_page(ctx, 0)
    except Exception:
        return None, None


def wait_grab_frame(ctx, timeout=20, poll_ms=500, scope_page=None):
    """轮询等待抢单 frame 出现。返回 (page, frame)；超时返回 (None, None)。

    V-0.0.12：scope_page 【优先】在目标 tab 内找 frame，避免恢复时把别处已有的
    抢单 tab 误当成「新 tab 已就绪」、导致刚开的中台 tab 没人接管。
    但 Firefox 的 PC 流程里「去抢单」本身可能新开 tab，所以保留全局兜底：
    find_grab_page/grab_frame_of 内部已排除会话页与空白页，绝不会误拿人工 tab。"""
    deadline = time.time() + timeout
    while True:
        if scope_page is not None:
            try:
                fr = grab_frame_of(scope_page) if not scope_page.is_closed() else None
            except Exception:
                fr = None
            if fr is not None:
                return scope_page, fr
        pg, fr = grab_frame_now(ctx)
        if fr is not None:
            return pg, fr
        if time.time() >= deadline:
            return None, None
        time.sleep(poll_ms / 1000.0)


def grab_url_is_direct(u):
    """直达型抢单地址（含 grabbing-orders）→ 打开即是抢单页，不需要点击流程。"""
    return bool(u) and 'grabbing-orders' in u


def pick_blank_or_new_page(ctx, retries=3, browser_type=None, acc=None):
    """只复用空白标签页；没有就在【同一窗口】新建一个 tab。
    恢复抢单时【绝不能】复用用户正在看的页面（会话页/中台页/其它业务页），
    否则会把用户正在浏览的标签导航走——这正是用户反馈的问题。

    V-0.0.54 修复：
      ① 旧代码在 ctx.new_page() 失败时 return pages[0]，可能把用户正在看的
         会话页当"新标签页"返回，随后被导航走（正是用户反复反馈的现象）；
      ② 现在只新建、绝不回退复用普通页面，并对 new_page 做短重试；
      ③ 全部失败返回 None，由调用方退避下轮重试，不中断抢单守护。

    V-0.0.10 修复（Firefox 新开【独立窗口】而非并列 tab）：
      Playwright 的 context.new_page() 在 Firefox persistent context 下会
      新开一个独立的浏览器窗口（已知行为差异，GitHub playwright#4123），
      而 Chrome 下是同一窗口新 tab。用户明确要求与 Chrome 一致：
      人工点开咨询消息后，抢单恢复要在【同一窗口新开并列 tab】。
      因此 Firefox 改用 window.open('about:blank','_blank') 从现有页面打开
      新 tab，再用 ctx.expect_page() 捕获；配合 firefox_user_prefs 的
      browser.link.open_newwindow=3 确保 _blank 走 tab 而非新窗口。
    """
    try:
        pages = [p for p in ctx.pages if not p.is_closed()]
    except Exception:
        pages = []
    for pg in pages:
        try:
            if is_blank_page(pg):
                return pg
        except Exception:
            continue

    # V-0.0.10：Firefox 用 window.open 从现有页面开同窗口新 tab
    is_ff = (browser_type == "firefox") or (acc and acc.get("browser") == "firefox")
    if is_ff:
        # 找一个可作为触发源的现有页面：优先普通百度页（会话页也算，只要没关），
        # window.open 本身不改变源页面 URL，不会把用户看的会话页导航走。
        source = None
        for pg in pages:
            try:
                if is_blank_page(pg):
                    continue
                u = pg_url(pg)
                if u and u.startswith("http"):
                    source = pg
                    break
            except Exception:
                continue
        if source is not None:
            for i in range(max(1, int(retries))):
                try:
                    with ctx.expect_page(timeout=8000) as pinfo:
                        source.evaluate("() => window.open('about:blank', '_blank')")
                    np = pinfo.value
                    if acc:
                        log(acc, "已在同窗口新开标签页恢复抢单（与咨询消息页并列）")
                    return np
                except Exception:
                    if i < int(retries) - 1:
                        time.sleep(0.4 * (i + 1))
        # window.open 全部失败才退回 new_page（可能新窗口，但至少能恢复抢单，不中断守护）
        if acc:
            log(acc, "window.open 开新标签页失败，回退 new_page（可能出现独立窗口）", "warn")

    # 只新建，绝不回退复用 pages[0]（那可能是用户正在看的会话页）
    for i in range(max(1, int(retries))):
        try:
            return ctx.new_page()
        except Exception:
            if i < int(retries) - 1:
                time.sleep(0.3 * (i + 1))
    return None


def pg_url(pg):
    """安全取标签页 URL（页面关闭/跨域时不抛异常）"""
    try:
        return (pg.url or "") if not pg.is_closed() else ""
    except Exception:
        return ""


def is_blank_page(pg):
    """是否是无内容的空白标签页（about:blank / 新标签页）"""
    u = pg_url(pg)
    return (not u or u.startswith("about:blank") or u.startswith("chrome://newtab")
            or u == "about:newtab")


def is_session_page(pg):
    """是否是抢到单后百度新开的【咨询消息】会话页（必须排除，否则误判卡死）。
    必须限定百度域名：否则 chat.deepseek.com 这类无关页面会因 '/chat' 被误判成会话页。

    ⚠️ V-0.0.53：consult-desk（咨询中台/工作台）已【移出】会话页判定。
    原因：Firefox 的 PC 抢单流程入口就是 consult-desk，若把它当会话页：
      ① grab_frame_of 会跳过该标签页 → 找不到内嵌的抢单 iframe；
      ② 守护循环会把它当"新开的会话页"，抢在真正的咨询消息页之前
         吞掉 __BJH_PENDING_GRAB__ → 真实会话页反而确认不到、抢单不计数不播报。
    真正的会话页是 consult-management（咨询消息）/ webim / chat / message。
    """
    u = pg_url(pg)
    if not re.search(r'(zhidao|baijiahao)\.baidu\.com', u, re.I):
        return False
    return bool(re.search(
        r'consult-management|consult-orders|consultknowledge|webim|/chat|/message',
        u, re.I))


GRAB_TYPES_FILE = "grab_types.json"


def load_grab_types(acc):
    """读取该账号历史抢到的题目类型统计与明细（持久化在浏览器 profile 目录）。"""
    path = os.path.join(acc["profile"], GRAB_TYPES_FILE)
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            return {"records": data.get("records") or [], "stats": data.get("stats") or {}}
    except Exception:
        pass
    return {"records": [], "stats": {}}


def save_grab_types(acc, data):
    path = os.path.join(acc["profile"], GRAB_TYPES_FILE)
    try:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except Exception as e:
        log(acc, f"写入题目类型记录失败：{str(e)[:60]}")


def type_priority(data):
    """历史「成功率 × 样本量」→ 优先分数。
    只调整扫描时的点击顺序，绝不过滤任何候选，避免漏单。
    成功率 = 确认数 / (点击尝试数 + 1)；再乘样本量加权，防止只成功 1 次的小样本
    排在长期稳定抢到的题型前面。"""
    stats = (data or {}).get("stats") or {}
    attempts = (data or {}).get("attempts") or {}
    out = {}
    for k, v in stats.items():
        try:
            confirms = float(v)
            tried = float(attempts.get(k, 0) or 0)
            out[str(k)] = (confirms / (tried + 1.0)) * (1.0 + min(confirms, 10.0) / 10.0)
        except Exception:
            pass
    return out


def grab_frame_of(pg):
    """在单个标签页内找抢单 frame；不是抢单页返回 None。
    先按 URL 精确定位 grabbing-orders，再走 CHECK_JS 文本兜底（排除会话页/主壳页）。"""
    try:
        if pg.is_closed() or is_blank_page(pg) or is_session_page(pg):
            return None
        frames = list(pg.frames)
    except Exception:
        return None
    # V-0.0.56 性能：fr.evaluate(CHECK_JS) 是跨进程往返，守护循环每轮都会调用。
    # 先用 URL 快速筛掉明显无关的 frame（about:blank / 静态资源 / 无关域名），
    # 只对 URL 可能承载抢单页的 frame 才做昂贵的文本检查。
    def _plausible(f):
        try:
            u = f.url or ''
        except Exception:
            return False
        if not u or u.startswith('about:') or u.startswith('chrome://'):
            return False
        # 抢单页一定在 zhidao/baijiahao 域；会话页已在上面排除
        return bool(re.search(r'(zhidao|baijiahao)\.baidu\.com', u, re.I))
    # 第一轮：URL 含 grabbing-orders 的最高优先，直接精确检查
    for fr in frames:
        try:
            if 'grabbing-orders' in (fr.url or '') and fr.evaluate(CHECK_JS):
                return fr
        except Exception:
            pass
    # 第二轮兜底：仅对"可能是百度业务页"的 frame 做文本检查，跳过无关页面
    for fr in frames:
        try:
            if _plausible(fr) and fr.evaluate(CHECK_JS):
                return fr
        except Exception:
            pass
    return None


def find_grab_page(ctx, max_wait_ms=0):
    """扫描全部标签页，找已经打开的咨询抢单刷新页。
    返回 (page, frame)；都没有则返回 (None, None)。
    max_wait_ms 用于启动时给异步加载的 iframe 留出就绪时间。"""
    deadline = time.time() + max(0, max_wait_ms) / 1000.0
    while True:
        pages = []
        try:
            pages = [p for p in ctx.pages if not p.is_closed()]
        except Exception:
            pass
        for pg in pages:
            fr = grab_frame_of(pg)
            if fr is not None:
                return pg, fr
        if time.time() >= deadline:
            return None, None
        try:
            pages[0].wait_for_timeout(300) if pages else time.sleep(0.3)
        except Exception:
            time.sleep(0.3)


def pick_working_page(ctx):
    """挑一个可用标签页：优先非空白页 → 复用空白页 → 最后才新建。
    避免每次启动/恢复都 ctx.new_page() 堆出一堆 about:blank。"""
    pages = []
    try:
        pages = [p for p in ctx.pages if not p.is_closed()]
    except Exception:
        pass
    for pg in pages:
        if not is_blank_page(pg) and not is_session_page(pg):
            return pg
    for pg in pages:
        if is_blank_page(pg):
            return pg
    return ctx.new_page()


def close_blank_tabs(ctx, keep, acc=None):
    """清理启动/导航过程残留的 about:blank 标签页，保留正在用的抢单页和其它真实页面。"""
    n = 0
    try:
        pages = list(ctx.pages)
    except Exception:
        return 0
    for pg in pages:
        try:
            if pg == keep or pg.is_closed() or not is_blank_page(pg):
                continue
            pg.close()
            n += 1
        except Exception:
            pass
    if n and acc:
        log(acc, f"已清理 {n} 个残留空白标签页")
    return n


def remember_grab_url(acc, pg):
    """记住本次实际接管的抢单页地址，下次启动可直达同一页面（避免三步流程新建标签）。"""
    try:
        u = pg_url(pg)
        if u.startswith("http") and 'grabbing-orders' in u:
            path = os.path.join(acc["profile"], "_last_grab_url.txt")
            with open(path, "w", encoding="utf-8") as f:
                f.write(u.split("#")[0])
    except Exception:
        pass


def last_grab_url(acc):
    """读取上次实际使用的抢单页地址；没有则返回空串。"""
    try:
        path = os.path.join(acc["profile"], "_last_grab_url.txt")
        if os.path.isfile(path):
            u = open(path, encoding="utf-8").read().strip()
            if u.startswith("http"):
                return u
    except Exception:
        pass
    return ""


def navigate_grab_flow(ctx, page, acc, flow_url=None, scope=None):
    """PC 端标准抢单流程：咨询中台 →【咨询抢单】→【去抢单】→ 抢单/答题页。

    入口：CONSULT_DESK_URL（可传 flow_url 覆盖）。逐步点击，尽量容错。

    性能优化（V-0.0.53）：
    - 原来三段固定 sleep（2500 + 1800 + 2500 ≈ 6.8 秒）全改成"条件等待"：
      关键词一出现就继续，整段流程平均快 4~5 秒，网络慢时也更稳；
    - 每一步点击后先判断"是不是已经在抢单视图"，已经在就不再点【去抢单】，
      避免多点一次把页面带离抢单列表；
    - scope 限定点击范围：恢复抢单时只在自己的新标签页里点，
      不会误点用户其它标签页里的同名菜单。

    定位兜底（V-0.0.53 真机验证）：百度知道的 PC 端有两种布局——
      A) 左侧菜单里有「咨询抢单」条目 → 点击它进抢单列表；
      B) 中台首页是卡片式入口，菜单里没有独立「咨询抢单」按钮，
         但卡片区有「去抢单」按钮 → 直接点它。
    因此每一步失败都会换一种方式再试一次，绝不因为一步没点到就放弃整条流程。
    """
    url = flow_url or CONSULT_DESK_URL
    sc = list(scope) if scope else None
    log(acc, f"PC 流程：打开咨询中台 {url}")
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=60000)
    except Exception as e:
        log(acc, f"打开咨询中台异常：{str(e)[:90]}")

    # ① 等中台渲染出来（出现「咨询抢单」或「去抢单」即止）
    wait_text_any(ctx, ["咨询抢单", "去抢单"], timeout=10, scope=sc)

    # ② 点【咨询抢单】；如果已经在抢单视图就不用点
    # V-0.0.12：只在目标 tab 内判断，避免全局命中别处抢单 tab 而跳过本 tab 的点击
    _fr = grab_frame_of(page)
    if _fr is None:
        if not nav_click_text(ctx, "咨询抢单", acc, exclude_hint="「咨询抢单」", scope=sc):
            log(acc, "未找到独立的「咨询抢单」按钮（可能已在抢单视图，继续下一步）")
        wait_text_any(ctx, ["去抢单", "刷新"], timeout=8, scope=sc)

    # ③ 还没到抢单视图才点【去抢单】
    _fr = grab_frame_of(page)
    if _fr is None:
        if not nav_click_text(ctx, "去抢单", acc, exclude_hint="「去抢单」", scope=sc):
            log(acc, "未找到「去抢单」按钮——可能页面结构不同或需要登录，继续检测")
        wait_text_any(ctx, ["刷新", "太火爆", "抢光", "暂无"], timeout=12, scope=sc)

    # ④ 兜底：前两步都没落到抢单视图时，再等一次抢单 frame（列表可能是异步渲染的）
    _fr = grab_frame_of(page)
    if _fr is None:
        wait_grab_frame(ctx, timeout=8, poll_ms=400, scope_page=page)

    # 打印当前所有标签页 URL，便于诊断流程落点
    try:
        urls = [p.url[:80] for p in ctx.pages]
        log(acc, "流程后页面：" + " | ".join(urls))
    except Exception:
        pass


def enter_grab_view(ctx, page, acc, grab_url, timeout=25):
    """把 page 带到「咨询抢单」刷新页，返回 (page, frame)；失败返回 (None, None)。

    统一入口（V-0.0.53）：Chrome 与 Firefox 走同一条逻辑，只是入口地址不同。
    - 直达型地址（grabbing-orders）：打开即是抢单列表 + 刷新按钮；
    - 中台型地址（consult-desk）：按 PC 端流程点【咨询抢单】→【去抢单】。
    Firefox 用的是后者（用户明确要求走 PC 流程，不再回到旧百家号壳页）。
    """
    url = grab_url or GRAB_ORDERS_URL
    if grab_url_is_direct(url):
        log(acc, f"直达抢单页：{url[:100]}")
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=60000)
        except Exception as e:
            log(acc, f"打开抢单页异常：{str(e)[:90]}")
    else:
        navigate_grab_flow(ctx, page, acc, flow_url=url, scope=[page])
    # 等抢单 frame 出现（条件等待，最长 timeout 秒）
    # V-0.0.12：目标 tab 优先，避免恢复时误认别处的抢单 tab（全局兜底仍保留，
    # 供 Firefox「去抢单」新开 tab 的场景使用，且已排除人工会话页）
    pg, fr = wait_grab_frame(ctx, timeout=timeout, scope_page=page)
    if fr is not None and pg is not None:
        return pg, fr
    return None, None


def expand_sidebar(page, acc):
    """展开左侧菜单，只保留"咨询中心"及其子菜单可见。
    实测结论（probe_sidebar.py）：React 组件对 JS 的 .click() 无响应，
    必须用真实鼠标事件（page.mouse.click）点击底部 transit 控件才能展开。
    展开后 aside 宽度 72px → 182px；因为当前页就是"咨询抢单"，应用会自动
    把"咨询中心"设为 active 组并只展开它的子菜单，其余组保持收起——这正好
    符合"只展开咨询中心菜单和子菜单"的要求，不需要（也不应该）去点其它菜单，
    否则会跳离抢单页。"""
    try:
        state_js = """() => {
          const a = document.querySelector('[class*="-aside"]');
          if (!a) return {w: 0, fold: true};
          const cls = (typeof a.className === 'string') ? a.className : '';
          return {w: Math.round(a.getBoundingClientRect().width), fold: cls.indexOf('-fold') !== -1};
        }"""
        st = page.evaluate(state_js)
        if st["w"] >= 140 and not st["fold"]:
            log(acc, f"左侧菜单已是展开态（{st['w']}px）")
            return
        # 找底部居中、可见的 transit 控件（就是那个 "»" 展开按钮）
        center_js = """() => {
          const es = Array.from(document.querySelectorAll('[class*="transit"]'));
          const vis = es.filter(e => {
            const r = e.getBoundingClientRect();
            return r.width >= 1 && r.height >= 1 && r.height < 120;  // 底部小条目，不是大遮罩
          });
          const e = vis[0] || es[0];
          if (!e) return null;
          const r = e.getBoundingClientRect();
          return {x: r.left + r.width / 2, y: r.top + r.height / 2};
        }"""
        pt = page.evaluate(center_js)
        if not pt:
            log(acc, "未找到左侧菜单展开控件，跳过")
            return
        page.mouse.click(pt["x"], pt["y"])   # 关键：真实鼠标事件，React 才会响应
        page.wait_for_timeout(1200)
        st2 = page.evaluate(state_js)
        ok = st2["w"] >= 140
        log(acc, f"左侧菜单展开：{st['w']}px → {st2['w']}px（{'成功' if ok else '未生效，可手动点击左下角 »'}）")

        # 验证「咨询中心」及其子菜单（咨询抢单等）可见，其余组保持收起
        try:
            vis = page.evaluate("""() => {
              const show = id => {
                const e = document.getElementById('asideMenuItem-' + id);
                if (!e) return false;
                const r = e.getBoundingClientRect();
                return r.width > 0 && r.height > 0 && r.left >= 0 && r.top >= 0
                       && getComputedStyle(e).display !== 'none';
              };
              return {
                zx: show('咨询中心'), qd: show('咨询抢单'),
                home: show('首页'), content: show('内容管理')
              };
            }""")
            log(acc, f"菜单可见性：咨询中心={'✔' if vis['zx'] else '✘'} 咨询抢单={'✔' if vis['qd'] else '✘'} "
                     f"（其余组按需收起）")
        except Exception:
            pass
    except Exception as e:
        log(acc, f"展开左侧菜单失败（可忽略）：{str(e)[:80]}")


def ctx_alive(pid):
    """判断 PID 是否仍在运行。

    ⚠️ 必守：不能用 tasklist 的「子串匹配」（str(pid) in out）。
    tasklist CSV 里有内存占用、窗口名等字段，其它进程的数字里出现
    同样的位数就会误报存活 → 陈旧锁永久阻塞启动（曾出现「抢单程序已在
    进程 9164 中运行」而该 PID 早已不存在）。
    改用 kernel32.OpenProcess + GetExitCodeProcess 精确判定；
    失败时再回退到 tasklist，但做「第二列精确比较」。
    """
    try:
        pid = int(pid)
    except Exception:
        return False
    if pid <= 0:
        return False
    try:
        import ctypes
        from ctypes import wintypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        h = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not h:
            err = ctypes.get_last_error()
            # 5=拒绝访问 → 进程大概率存在（属于别的用户/提权）
            return err == 5
        code = wintypes.DWORD()
        try:
            ok = k32.GetExitCodeProcess(h, ctypes.byref(code))
            return bool(ok) and int(code.value) == 259   # STILL_ACTIVE
        finally:
            try:
                k32.CloseHandle(h)
            except Exception:
                pass
    except Exception:
        pass
    # 兜底：tasklist 精确比较 PID 列
    try:
        import subprocess as sp
        r = sp.run(["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
                   capture_output=True, timeout=5)
        out = r.stdout.decode("gbk", "replace")   # 中文 Windows 的 tasklist 输出是 GBK
        for line in out.splitlines():
            cols = [c.strip().strip('"') for c in line.split('","')]
            if len(cols) >= 2 and cols[1].strip('"').strip() == str(pid):
                return True
        return False
    except Exception:
        return False


def _browser_processes(browser):
    """列出本机正在运行的浏览器进程 [(pid, commandline), ...]。
    用 PowerShell 的 CIM 查询读取命令行，不依赖 wmic（新版 Windows 已移除）。
    注意：本机 Chrome 进程名是「Google Chrome.exe」（带空格），精确过滤
    name='chrome.exe' 会查到 0 个 → 预检误判无占用 → 启动必然失败。
    用 WQL 尾匹配 LIKE '%chrome.exe'，同时兼容 chrome.exe / Google Chrome.exe。"""
    name = "chrome.exe" if browser == "chrome" else "firefox.exe"
    ps = (
        "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "
        "Get-CimInstance Win32_Process -Filter \"Name LIKE '%%%s'\" | "
        "ForEach-Object { \"$($_.ProcessId)|$($_.CommandLine)\" }" % name
    )
    try:
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        r = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
            capture_output=True, timeout=15, encoding="utf-8",
            errors="replace", creationflags=flags,
        )
        out = []
        for line in (r.stdout or "").splitlines():
            line = line.strip()
            pid_s, sep, cmd = line.partition("|")
            if not sep:
                continue
            try:
                out.append((int(pid_s.strip()), cmd))
            except ValueError:
                pass
        return out
    except Exception:
        return []


def profile_owner_pids(acc):
    """找出正在占用该账号用户数据目录的浏览器进程 PID。
    Chrome 是单实例：一旦有进程占用同一 User Data，Playwright 启动的实例
    会把请求转交给旧进程后立刻退出，表现为「浏览器窗口已关闭」。"""
    prof = os.path.realpath(acc["profile"])
    owners = []
    for pid, cmd in _browser_processes(acc["browser"]):
        if acc["browser"] == "chrome":
            # 路径含空格时 Chrome 会用引号包住（如 "...\Chrome\User Data"），
            # 必须优先匹配引号内完整路径，否则会在空格处截断导致漏判。
            m = re.search(r'--user-data-dir[=:]\s*(?:"([^"]+)"|(\S+))', cmd, re.I)
            if m:
                raw = (m.group(1) or m.group(2) or "").strip()
                used = os.path.normcase(os.path.realpath(raw))
                prof_n = os.path.normcase(prof)
                # 兜底：未加引号且路径被空格截断时，只要捕获值是目标路径的前缀也算占用
                if (used == prof_n or
                        (len(used) >= 10 and prof_n.startswith(used))):
                    owners.append(pid)
            elif os.path.normcase(prof).endswith(
                    os.path.normcase(os.path.join("google", "chrome", "user data"))):
                # 没有显式 --user-data-dir 的 Chrome 进程用的是默认 User Data
                owners.append(pid)
        else:
            # Firefox 也是单实例：任何 firefox.exe 都可能锁住默认 profile
            if "firefox" in prof.lower():
                owners.append(pid)
    return sorted(set(owners))


def preflight_check(acc, auto_close=True):
    """启动前预检：确认目标用户数据目录没被已打开的浏览器占用。
    默认 auto_close=True：自动关闭占用进程再启动（登录态存在 profile 里不会丢）。
    返回 True=可以继续启动；False=本账号应停止。"""
    owners = profile_owner_pids(acc)
    if not owners:
        return True

    # 若锁文件显示抢单程序本身还在运行，给出更准确的提示
    lock = os.path.join(acc["profile"], "_grabber.lock")
    if os.path.exists(lock):
        try:
            parts = open(lock, encoding="utf-8").read().strip().split("|")
            old_pid = int(parts[0])
            if ctx_alive(old_pid):
                log(acc, f"抢单程序已在进程 {old_pid} 中运行，本次不再重复启动。")
                return False
        except Exception:
            pass

    shown = ", ".join(str(p) for p in owners[:8])
    log(acc, f"检测到 {len(owners)} 个浏览器进程占用同一用户数据目录（PID: {shown}）")
    if auto_close:
        log(acc, "将自动关闭这些浏览器窗口后由程序接管（登录态保存在用户数据目录，不会丢失；"
                 "程序会重新打开抢单页）。")
        killed = []
        for pid in owners:
            try:
                r = subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                                   capture_output=True, timeout=10)
                if r.returncode == 0:
                    killed.append(pid)
            except Exception:
                pass
        log(acc, f"已关闭占用进程 {len(killed)} 个，等待浏览器退出…")
        # Chrome 子进程退出有延迟，最多等 8 秒、每 1 秒复查一次
        left = profile_owner_pids(acc)
        for _ in range(8):
            if not left:
                break
            time.sleep(1)
            left = profile_owner_pids(acc)
        if left:
            log(acc, f"仍有 {len(left)} 个进程占用（PID: {', '.join(str(p) for p in left[:8])}），"
                     f"无法启动。请手动退出浏览器后重试。")
            return False
        log(acc, "占用已释放，程序接管并继续启动。")
        return True

    log(acc, f"占用目录：{acc['profile']}")
    log(acc, "请先完全退出该浏览器的所有窗口（含后台进程），再重新运行本程序；")
    log(acc, "或去掉 --no-close-browser 参数（默认会自动关闭占用进程并接管）。")
    return False


def check_lock(acc):
    """检查该账号是否已在另一个进程里运行，避免重复启动同一 profile。
    锁文件写入 PID + 账号 key + 启动时间戳，防止 PID 复用导致的误判。

    返回：None=可以启动；>0=该账号已在运行（返回其 PID）"""
    lock = os.path.join(acc["profile"], "_grabber.lock")
    now = time.time()
    if os.path.exists(lock):
        try:
            parts = open(lock, encoding="utf-8").read().strip().split("|")
            old_pid = int(parts[0])
            old_key = parts[1] if len(parts) > 1 else ""
            old_ts = float(parts[2]) if len(parts) > 2 else 0
            # 只认「同账号 + PID 存活 + 锁在 24 小时内写入」的记录
            if (old_key == acc["key"] and ctx_alive(old_pid)
                    and now - old_ts < 86400):
                return old_pid
            # 否则视为陈旧锁（进程已被强杀，finally 未执行）→ 直接覆盖
            log(acc, f"发现陈旧锁（PID {old_pid} 已不存在或超过 24 小时），已自动清理并重新占用")
        except Exception:
            pass
    os.makedirs(acc["profile"], exist_ok=True)
    with open(lock, "w", encoding="utf-8") as f:
        f.write(f"{os.getpid()}|{acc['key']}|{now}")
    return None


def clear_lock(acc):
    try:
        os.remove(os.path.join(acc["profile"], "_grabber.lock"))
    except Exception:
        pass


def goto_grab_page(ctx, acc, timeout=90):
    """在已登录的上下文里进入 咨询中心 → 咨询抢单"""
    page = pick_working_page(ctx)
    try:
        page.goto(HOME_URL, wait_until="domcontentloaded", timeout=60000)
    except Exception as e:
        log(acc, f"打开首页异常（可忽略）：{str(e)[:80]}")

    deadline = time.time() + timeout
    # 先尝试自动点击左侧菜单：咨询中心 → 咨询抢单
    for kw in ("咨询中心", "咨询抢单"):
        try:
            n = page.evaluate(EXPAND_MENU_JS, kw)
            log(acc, f"点击菜单「{kw}」，命中 {n} 个元素")
        except Exception as e:
            log(acc, f"点击菜单「{kw}」失败：{str(e)[:80]}")
        page.wait_for_timeout(1200)

    # 在所有标签页里找抢单页
    while time.time() < deadline:
        for pg in ctx.pages:
            try:
                if pg.evaluate(CHECK_JS):
                    log(acc, f"已进入抢单页：{pg.url}")
                    return pg
            except Exception:
                pass
        page.wait_for_timeout(2000)
    return None


def wait_login(acc, ctx, page, timeout=300, reopen=None, max_reopen=3, stop_event=None):
    """未登录时打开登录页，等待用户手动登录（支持扫码/密码）。

    返回 (logged, page)：
      - logged=True  登录成功
      - logged=False 超时/放弃
    健壮性（双账号并发关键）：
      1) 每一步都包 try，等待期间页面被关闭/导航不会冒泡成「浏览器窗口已关闭」误判；
      2) 动态从 ctx.pages 取回可用页面，登录页跳转/新开标签也能继续检测；
      3) 若浏览器窗口真的意外关闭且传入 reopen 回调，自动清理残留进程 → 重启
         浏览器 → 重新绑定 → 回到登录页继续等（最多 max_reopen 次）。
    """
    attempts = 0
    while True:
        # 确保有一个可用页面并停在登录页
        try:
            if page.is_closed():
                page = pick_working_page(ctx)
            page.goto(LOGIN_URL, wait_until="domcontentloaded", timeout=60000)
        except Exception as e:
            log(acc, f"打开登录页异常：{str(e)[:100]}")

        if stop_event is not None and stop_event.is_set():
            return False, page
        log(acc, "请在弹出的浏览器窗口中登录账号，登录后程序会自动继续（最长等待 5 分钟）")
        deadline = time.time() + timeout
        last_report = 0
        closed = False
        while time.time() < deadline:
            if stop_event is not None and stop_event.is_set():
                return False, page
            try:
                page.wait_for_timeout(2000)
            except Exception:
                closed = True
                break
            # 页面可能在中途被关闭/导航替换，动态取回可用页面
            try:
                if page.is_closed():
                    alive = [p for p in ctx.pages if not p.is_closed()]
                    if not alive:
                        closed = True
                        break
                    page = alive[0]
            except Exception:
                closed = True
                break
            try:
                st = page.evaluate(LOGIN_CHECK_JS, acc["account"])
            except Exception as e:
                low = str(e).lower()
                if ("closed" in low or "crash" in low or "target closed" in low):
                    closed = True
                    break
                continue
            if st.get("logged"):
                log(acc, f"登录成功（{st.get('reason')}）")
                try:
                    page.wait_for_timeout(1500)
                except Exception:
                    pass
                return True, page
            if time.time() - last_report > 30:
                last_report = time.time()
                remain = int(deadline - time.time())
                log(acc, f"等待登录中… 剩余 {remain} 秒（{st.get('reason')}）")

        if not closed:
            log(acc, "登录等待超时，跳过该账号")
            return False, page

        # 窗口意外关闭：自动重开继续等，而不是直接结束线程
        if reopen is None or attempts >= max_reopen:
            log(acc, "浏览器窗口已关闭，多次重开失败，本账号停止。")
            return False, page
        attempts += 1
        log(acc, f"等待登录期间浏览器窗口意外关闭，自动重开登录页（第 {attempts}/{max_reopen} 次）…")
        try:
            ctx, page = reopen()
            log(acc, "浏览器已重新打开，请继续登录")
        except Exception as e:
            log(acc, f"自动重开失败：{str(e)[:120]}")
            return False, page
    return False, page


def run_account(key, cfg, stop_event, headless=False):
    """单账号工作线程：检测登录 → 进入抢单页 → 注入逻辑 → 保活"""
    acc = ACCOUNTS[key]
    running_pid = check_lock(acc)
    if running_pid:
        log(acc, f"该账号已在进程 {running_pid} 中运行，本次跳过")
        return
    try:
        # 每个线程拥有独立的 Playwright 实例，互不干扰
        log(acc, "正在启动浏览器…")
        with sync_playwright() as pw:
            ctx = open_context(pw, acc, headless)
            log(acc, "浏览器已就绪，正在检查已打开的标签页…")
            try:
                _urls = [(pg_url(p) or "about:blank")[:90] for p in ctx.pages]
                log(acc, "启动时标签页：" + (" | ".join(_urls) if _urls else "（无）"))
            except Exception:
                pass
            # 关键修复（V-0.0.36）：不能盲目 pages[0]——用户提前打开浏览器时，
            # ctx.pages[0] 往往是 about:blank 或 DeepSeek 等无关页。先在全部标签页里
            # 找真正的抢单刷新页，找到就直接接管，绝不在错误页面上执行导航流程。
            page, existing_grab_frame = find_grab_page(ctx, max_wait_ms=2500)
            if existing_grab_frame is not None:
                log(acc, f"✔ 已接管浏览器中已打开的咨询抢单刷新页：{pg_url(page)[:100]}")
                log(acc, "跳过重复导航，直接在原标签页继续刷新抢题")
                close_blank_tabs(ctx, page, acc)
            else:
                page = pick_working_page(ctx)
                log(acc, f"未发现已打开的抢单页，使用标签页：{pg_url(page)[:90] or 'about:blank'}")

            # 暴露答题函数给页面 JS 调用：同步返回 JSON 字符串 {redline, reply, source}
            # 人工介入模式（用户要求）：普通题不自动生成/发送回复，由人工填写；
            # 仅红线题按固定文本自动回复后立即提醒人工。
            def _answer(question):
                q = str(question or "")
                try:
                    if auto_reply:
                        # 先用轻量红线判定：只有红线题才调用 prepare 取固定回复，
                        # 普通题完全不触发云模型调用（省额度、也确保不自动作答）。
                        is_rl = False
                        if redline_filter:
                            is_rl = bool(redline_filter.is_redline(q))
                        elif hasattr(auto_reply, "is_redline"):
                            is_rl = bool(auto_reply.is_redline(q))
                        if is_rl:
                            r = auto_reply.prepare(q)
                            return json.dumps(r, ensure_ascii=False)
                        # 普通题：不自动回复，交人工。仅记录到日志提醒。
                        log(acc, f"📝 检测到咨询问题（非红线），已暂停自动回复，请人工介入：{q[:60]}")
                        return json.dumps({
                            "redline": False, "reply": "", "source": "manual_human",
                            "question": q[:200],
                        }, ensure_ascii=False)
                except Exception as e:
                    log(acc, f"答题调用异常：{str(e)[:100]}")
                return json.dumps({"redline": False, "reply": "", "source": "unavailable"}, ensure_ascii=False)

            # 顶层页面刷新按钮点击：刷新按钮在顶层壳页，抢单逻辑在跨域 iframe，
            # iframe 扫描不到顶层按钮。用 Playwright 真实鼠标点击（React 不响应 JS click）。
            # 在单个 frame/target 内定位「刷新」按钮：排除面板、排除"请再次刷新试试"等长文案，
            # 命中后给按钮打临时标记，便于用 locator 做真实点击（React 不响应 JS click）。
            REFRESH_FIND_JS = r"""() => {
              if (!document.body) return false;
              document.querySelectorAll('[data-bjh-refresh]').forEach(e=>e.removeAttribute('data-bjh-refresh'));
              const w = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT, {
                acceptNode(n){
                  const p = n.parentElement;
                  if (p && p.closest && p.closest('#bjh-grabber-panel')) return NodeFilter.FILTER_REJECT;
                  const t = (n.nodeValue||'').replace(/\s+/g,' ').trim();
                  if (t.indexOf('刷新') === -1) return NodeFilter.FILTER_REJECT;
                  if (t.length > 10) return NodeFilter.FILTER_REJECT;  // 排除"请再次刷新试试"长文案
                  return NodeFilter.FILTER_ACCEPT;
                }
              });
              let n; const candidates = [];
              while ((n = w.nextNode())) {
                let el = n.parentElement, cur = el;
                for (let i=0;i<4 && cur && cur!==document.body;i++){
                  if (cur.matches('button,a,[role="button"],[class*="btn"],[class*="Btn"],[class*="button"],[class*="refresh"],[class*="Refresh"]')) { el=cur; break; }
                  cur=cur.parentElement;
                }
                const r = el.getBoundingClientRect();
                const st = getComputedStyle(el);
                if (r.width>6 && r.height>6 && r.top>=0 && r.top<window.innerHeight
                    && st.display!=='none' && st.visibility!=='hidden') {
                  const t = (n.nodeValue||'').trim();
                  candidates.push({el, len:t.length, right:r.left});
                }
              }
              if (!candidates.length) return false;
              // 文本越短越像按钮（"刷新"优先于"⟳ 刷新"），其次靠右
              candidates.sort((a,b) => (a.len - b.len) || (b.right - a.right));
              candidates[0].el.setAttribute('data-bjh-refresh', '1');
              return true;
            }"""

            # 诊断：列出页面内所有含"刷新"字样的可见元素，便于排查定位失败
            DIAG_REFRESH_JS = r"""() => {
              const out = [];
              if (!document.body) return out;
              const els = Array.from(document.querySelectorAll('button,a,[role="button"],div,span,li'));
              for (const el of els) {
                const t = (el.textContent||'').replace(/\s+/g,' ').trim();
                if (!t || t.indexOf('刷新') === -1 || t.length > 40) continue;
                if (el.closest && el.closest('#bjh-grabber-panel')) continue;
                const r = el.getBoundingClientRect(), st = getComputedStyle(el);
                if (st.display === 'none' || st.visibility === 'hidden') continue;
                out.push({tag:el.tagName,
                          cls:(typeof el.className==='string'?el.className:'').slice(0,36),
                          txt:t.slice(0,26), w:Math.round(r.width), h:Math.round(r.height),
                          top:Math.round(r.top), left:Math.round(r.left)});
              }
              // 只留最像按钮的前 8 个（按面积从小到大，排除整页容器）
              out.sort((a,b)=>(a.w*a.h)-(b.w*b.h));
              return out.slice(0,8);
            }"""

            # V-0.0.23：提前声明抢单专属 tab 引用，供 _top_refresh 闭包安全读取
            # （原在 find_grab_frame 段才定义，早期 binding 回调可能先触发）。
            grab_page_ref = None

            def _click_refresh_in(target):
                """在给定 page/frame 内定位并用真实鼠标点击刷新按钮。
                优先用 Playwright 原生精确定位（get_by_role/get_by_text exact），
                它比自定义 JS 的文本节点匹配稳定得多；失败再退回打标记方案。"""
                # 方式1：Playwright 原生精确定位（exact 精确匹配"刷新"，不会误中"再次刷新试试"）
                try:
                    candidates = [
                        target.get_by_role("button", name="刷新", exact=True),
                        target.get_by_role("link", name="刷新", exact=True),
                        target.get_by_text("刷新", exact=True),
                    ]
                    for loc in candidates:
                        try:
                            first = loc.first
                            if first.count() == 0:
                                continue
                            first.click(timeout=3000)
                            return True
                        except Exception:
                            continue
                except Exception:
                    pass
                # 方式2：自定义 JS 打标记后真实点击
                try:
                    marked = target.evaluate(REFRESH_FIND_JS)
                    if marked:
                        btn = target.locator('[data-bjh-refresh="1"]').first
                        if btn.count() > 0:
                            btn.click(timeout=4000)
                            return True
                except Exception:
                    pass
                # 方式3：V-0.0.23 安全重写——【彻底移除裸坐标点击】。
                # 旧代码从 DIAG_REFRESH_JS 拿 getBoundingClientRect() 坐标（相对 iframe），
                # 却用 page.mouse.click(x,y)（顶层 page 坐标系）点击。iframe 一旦有偏移
                # （不在 0,0），坐标就错位 → 点到问题卡片/链接 → 从抢单页跳到咨询详情页。
                # 这正是用户第2类问题"点开刷新tab却跳到咨询详情页"的真凶。
                # 现在改用 locator + Playwright 原生 click（内部自动做 frame 坐标转换），
                # 用 XPath contains 兼容带图标按钮（如"⟳ 刷新"），绝不裸坐标点击。
                try:
                    xpath = ("//button[contains(normalize-space(.),'刷新') or contains(@aria-label,'刷新')]"
                             " | //a[contains(normalize-space(.),'刷新')]"
                             " | //*[@role='button' and contains(normalize-space(.),'刷新')]")
                    loc = target.locator(xpath)
                    n = loc.count()
                    for i in range(min(n, 8)):
                        el = loc.nth(i)
                        try:
                            txt = (el.inner_text(timeout=1500) or '').strip()
                            if '刷新' not in txt or len(txt) > 8:
                                continue
                            if not el.is_visible(timeout=1000):
                                continue
                            el.click(timeout=3000)   # Playwright 内部转换 iframe 坐标，安全
                            return True
                        except Exception:
                            continue
                except Exception:
                    pass
                return False

            # ★ 刷新频率硬闸门（Python 侧兜底，V-0.0.52）
            # 前端已用 localStorage 做了同源共享的节流，这里再加一道进程级兜底：
            # 无论页面上有多少调度器、多少 frame 在跑，真实点击"刷新"的频率
            # 都不会超过用户设定的最小间隔。manual=True（面板"立即刷新"）不节流。
            _refresh_gate = {"at": 0.0, "warned": 0.0}
            # V-0.0.55 刷新定位缓存：记住上次成功点中的 target（frame/page 引用）。
            # 抢单页 DOM 稳定，刷新按钮位置不变，下次直接对同一 target 定位点击，
            # 省去"遍历所有 frame × 3 种 locator × count()+click()"的十几次跨进程往返。
            # frame 若被页面重建/关闭，click 会抛异常 → 自动失效并回退全量扫描。
            _refresh_target_cache = {"target": None, "fails": 0}

            # V-0.0.7 反爬：Python 侧兜底硬下限（防旧 frame 绕过前端夹紧）。
            # 教育账号曾因 100~2000ms 高频刷新被封禁一天，原下限 5000ms。
            # V-0.0.32：用户明确选择"放开到可改更小"并知情同意封号风险，
            #   下限由 5000 → 1000ms（仅防 0 值卡死），其余由用户自行决定。
            _ANTI_CRAWL_FLOOR_MS = 1000

            # ★ V-0.0.28 决定性修复：服务【绝不主动切换前台 tab】。
            # ── 真实浏览器取证（连接真实登录态 Chrome + CDP，非模拟）决定性发现 ──
            # ① 日常刷新根本不走 Python：前端面板 JS 自己用 element.click() 每 5~9s
            #    刷新，不经过下面的 _top_refresh，也【从不 bring_to_front】。20 秒被动
            #    监听 rAF：抢单 tab 恒为后台(1~2fps)、咨询消息页恒为前台(7~38fps)，
            #    零次"抢单被激活"。所以"日常刷新抢焦点"这个 V-0.0.15 的基本假设不成立。
            # ② document.hasFocus() 在 Chrome 多 tab 下【全部返回 True】（实测 3 个 tab
            #    同时 True，含被服务自身 CDP 连接/bring_to_front 污染的页面）。据此
            #    判断"人工 tab"完全失效——_capture_human_tab 捕获的常常就是抢单页自己。
            # ③ 被捕获的假"人工 tab"再经 _give_focus_back() 的 bring_to_front() 切回去，
            #    正是用户反复反馈"从抢单页来回跳转到咨询详情页"的真正元凶。
            # ── V-0.0.28 新策略 ──
            #   · "人工点详情停留详情"：人工点击由浏览器天然置前，服务日常刷新不切前台；
            #   · "不来回跳转"：服务日常刷新全程零 bring_to_front，杜绝程序发起的 tab 跳转。
            # ── V-0.0.30 规则变更（用户明确取消"默认停留抢单页"）──
            #   · 旧：新开/恢复抢单 tab 后新 tab 自然前台（=默认停留抢单页）——已废弃；
            #   · 新：人工介入停留在哪就默认在哪。开新 tab 这一个低频瞬间，用前端真实交互
            #     标记 __BJH_HUMAN_LAST_TAB__ 把人工最后看的 tab 归位（_restore_human_tab）；
            #     日常刷新仍零主动切 tab，绝不回到 V-0.0.15 每次刷新都抢焦点的老路。
            # 保留 _give_focus_back 空实现，兼容刷新路径的既有调用点，避免大范围改动引入回归。
            _focus_guard = {"human": None}

            def _capture_human_tab():
                """V-0.0.28 起为 no-op：hasFocus 判据失效，不再捕获人工 tab。"""
                return None

            def _give_focus_back():
                """V-0.0.28 起为 no-op：服务绝不主动 bring_to_front 切前台 tab。"""
                return

            def _restore_human_tab():
                """V-0.0.30：开新抢单 tab 后，把【人工最后交互的 tab】归位前台。
                ── 与 V-0.0.15 的本质区别 ──
                V-0.0.15 用不可靠的 hasFocus 猜测 + 【日常刷新每次】bring_to_front，
                导致来回跳转（已证伪）。本函数：
                  ① 信号源换成前端 pointerdown/keydown 真实交互（__BJH_HUMAN_LAST_TAB__）；
                  ② 只在【开新抢单 tab】这一个低频瞬间调用一次，日常刷新绝不调用；
                  ③ 只归位非抢单页（grabbing-orders 除外），且标记 5 分钟内才生效。
                满足用户最新规则：取消"默认停留抢单页"，人工停留在哪就默认在哪。"""
                try:
                    _mark = None
                    for _pg in ctx.pages:
                        if _pg.is_closed():
                            continue
                        try:
                            _raw = _pg.evaluate(
                                "() => localStorage.getItem('__BJH_HUMAN_LAST_TAB__')")
                            if _raw:
                                _mark = json.loads(_raw)
                                break
                        except Exception:
                            continue
                    if not _mark:
                        return False
                    _ts = float(_mark.get("ts", 0) or 0)
                    if _ts <= 0 or (time.time() * 1000 - _ts) > 300000:
                        return False
                    _url = str(_mark.get("url") or "").strip()
                    _uid = str(_mark.get("uid") or "").strip()
                    # ① V-0.0.31 首选：按 tab 唯一 uid 精确匹配（sessionStorage），
                    #    多个相似 URL 的 tab 也不会归位错，杜绝来回跳。
                    if _uid:
                        for _pg in ctx.pages:
                            if _pg.is_closed():
                                continue
                            _pu = pg_url(_pg)
                            if not _pu or 'grabbing-orders' in _pu:
                                continue
                            try:
                                _puid = _pg.evaluate(
                                    "() => { try { return sessionStorage.getItem('__BJH_TAB_UID__'); } catch(e){ return null; } }")
                            except Exception:
                                _puid = None
                            if _puid and str(_puid) == _uid:
                                _pg.bring_to_front()
                                log(acc, f"↩ 已按 tab 唯一标识归位人工最后查看的页面"
                                         f"（{_pu[:50]}），不在 tab 间来回跳转")
                                return True
                    # ② 回退：无 uid（旧页面）时用 URL 严格相等，不再用双向包含
                    #    （V-0.0.30 的 `_url in _pu or _pu in _url` 会误配相似 URL 的 tab）
                    if _url:
                        for _pg in ctx.pages:
                            if _pg.is_closed():
                                continue
                            _pu = pg_url(_pg)
                            if not _pu or 'grabbing-orders' in _pu:
                                continue
                            if _pu == _url:
                                _pg.bring_to_front()
                                log(acc, f"↩ 已按 URL 归位人工最后查看的页面（{_pu[:50]}）")
                                return True
                except Exception:
                    pass
                return False

            def _top_refresh(manual=False, min_ms=None):
                # V-0.0.15：每次刷新前先记住人工 tab，点击成功后把焦点还回去
                _capture_human_tab()
                # ① 频率闸门。min_ms 由前端传入"面板实际生效的最小间隔"，
                #    前端已按反爬下限夹紧（>=5000ms）；这里再兜一道，防止
                #    旧的残留 frame 传入异常小值绕过夹紧、重新触发封禁。
                try:
                    _min_ms = float(min_ms if min_ms is not None
                                     else (cfg.get("refreshMinMs") or 0))
                except Exception:
                    _min_ms = 0.0
                if not manual and _min_ms < _ANTI_CRAWL_FLOOR_MS:
                    _min_ms = _ANTI_CRAWL_FLOOR_MS
                _now = time.time()
                if not manual and _min_ms > 0 and _refresh_gate["at"]:
                    _gap_ms = (_now - _refresh_gate["at"]) * 1000.0
                    if _gap_ms < _min_ms:
                        if _now - _refresh_gate["warned"] > 30:
                            _refresh_gate["warned"] = _now
                            log(acc, f"⏱ 刷新已节流（距上次真实刷新 {int(_gap_ms)}ms "
                                     f"< 最小间隔 {int(_min_ms)}ms）")
                        return "throttled"
                # V-0.0.55 快路径：先直接点上次成功的 target，命中即返回（1 次定位）。
                # frame 被重建/关闭时 click 抛异常，自动清缓存走下面的全量扫描。
                _cached = _refresh_target_cache.get("target")
                if _cached is not None:
                    # V-0.0.26：缓存目标若已不在抢单页（人工导航到详情页/会话页），
                    # 立刻清掉，绝不复用它点击——否则在详情页上点"刷新"触发跳转。
                    try:
                        _cu = (_cached.url or '') if hasattr(_cached, 'url') else ''
                        if _cu and 'grabbing-orders' not in _cu:
                            _refresh_target_cache["target"] = None
                            _cached = None
                    except Exception:
                        pass
                if _cached is not None:
                    try:
                        if _click_refresh_in(_cached):
                            _refresh_gate["at"] = time.time()
                            _give_focus_back()   # V-0.0.15 焦点归位
                            return True
                    except Exception:
                        pass
                    _refresh_target_cache["target"] = None
                # 刷新按钮可能在顶层主壳页，也可能在抢单 iframe 内（两种百度页面结构都存在）。
                # V-0.0.23 关键修复：扫描范围【严格限定在抢单专属 tab】——
                # 旧代码 frames = [fr for pg in ctx.pages for fr in pg.frames] 扫描了
                # 【所有 tab】的 frame，包括人工打开的咨询消息页/问题详情页。当抢单页
                # 刷新按钮暂时找不到（反爬休息/页面卡顿/DOM变化）时，扫描会继续到人工
                # 详情页，点到那里的"刷新"元素或问题卡片 → 触发跳转/干扰人工操作。
                # 这正是用户第2类问题"切回刷新tab却跳到咨询详情页"的第二个真凶。
                # 现在只扫：抢单专属 tab(grab_page_ref) 的 frame → 顶层 page；
                # 绝不碰其它 tab 的 frame。
                scope_pages = []
                try:
                    # grab_page_ref 在 find_grab_frame 段(主循环)才赋值，page 加载早期
                    # JS 就可能经 binding 调到这里 → 未定义时 NameError，安全跳过。
                    if grab_page_ref is not None and not grab_page_ref.is_closed():
                        scope_pages.append(grab_page_ref)
                except NameError:
                    pass
                except Exception:
                    pass
                if page not in scope_pages:
                    scope_pages.append(page)
                frames = [fr for pg in scope_pages for fr in pg.frames]

                # ★ V-0.0.27 真实浏览器取证修正 V-0.0.26 的【过度收窄回归】：
                #   真实百度抢单页刷新按钮在【顶层 page】而非 iframe！真实测量 child_frame
                #   只有 about:blank，页面 URL 就是 grabbing-orders。V-0.0.26 把候选限定为
                #   "含 grabbing-orders 的 frame"→ 一个都找不到 → 抢单彻底失效（真实日志
                #   "未找到刷新按钮, 已扫描: 空" + 降速L2）。
                #   正确修复：候选 = 【URL 明确是 grabbing-orders 的 page 或 frame】。
                #   · 顶层抢单页(page.url 含 grabbing-orders) → 纳入（真实百度结构）；
                #   · 抢单 iframe(frame.url 含 grabbing-orders) → 纳入（另一种结构）；
                #   · 人工咨询详情页(consult-management/webim/chat/message，URL 不含
                #     grabbing-orders) → 绝不纳入，杜绝在详情页乱点跳页。
                #   这样既恢复抢单，又不会点人工页。
                ordered = []
                for t in ([pg for pg in scope_pages] + frames):
                    try:
                        if 'grabbing-orders' in ((t.url or '') if hasattr(t, 'url') else ''):
                            if t not in ordered:
                                ordered.append(t)
                    except Exception:
                        pass
                tried = []
                for t in ordered:
                    if _click_refresh_in(t):
                        # 只有真的点到了才算一次"真实刷新"，节流基准才准确
                        _refresh_gate["at"] = time.time()
                        _refresh_target_cache["target"] = t   # 记住命中位置供下次快路径用
                        _give_focus_back()   # V-0.0.15 焦点归位
                        return True
                    try:
                        tried.append((t.url or '')[:40])
                    except Exception:
                        pass
                log(acc, "未找到可点击的「刷新」按钮（已扫描：" + " | ".join(tried[:6]) + "）")
                # 诊断：打印每个 target 内所有含"刷新"的可见元素，定位为何匹配失败
                try:
                    for t in ordered[:3]:
                        try:
                            items = t.evaluate(DIAG_REFRESH_JS)
                        except Exception:
                            items = []
                        if items:
                            lines = [f"[{it['tag']}.{it['cls']} '{it['txt']}' {it['w']}x{it['h']}@{it['top']},{it['left']}]"
                                     for it in items[:5]]
                            log(acc, "  ↳ 刷新候选：" + " ".join(lines))
                except Exception:
                    pass
                return False

            # 自动答题的"发送"按钮点击：用 Playwright 真实鼠标点击（React 不响应 JS click）。
            # 发送按钮与聊天输入框同处一个 frame，扫描所有 frame 找可见、非禁用的"发送"按钮。
            SEND_FIND_JS = r"""() => {
              if (!document.body) return false;
              document.querySelectorAll('[data-bjh-send]').forEach(e=>e.removeAttribute('data-bjh-send'));
              const els = Array.from(document.querySelectorAll('button,[role="button"],div,span,a'));
              const cands = [];
              for (const el of els) {
                const t = (el.textContent||'').replace(/\s+/g,' ').trim();
                if (!t || t.length > 6) continue;
                if (!/发送|提交|回复|send/i.test(t)) continue;
                if (el.closest && el.closest('#bjh-grabber-panel')) continue;
                const r = el.getBoundingClientRect(), st = getComputedStyle(el);
                if (r.width < 20 || r.height < 14) continue;
                if (st.display === 'none' || st.visibility === 'hidden') continue;
                // 跳过禁用态（输入框为空或会话已结束时发送按钮置灰）
                if (el.disabled === true || (el.getAttribute && el.getAttribute('aria-disabled') === 'true')) continue;
                const dis = /disabled/i.test(el.className || '');
                if (dis) continue;
                cands.push({el, len:t.length, top:r.top});
              }
              if (!cands.length) return false;
              cands.sort((a,b) => a.len - b.len || b.top - a.top);
              cands[0].el.setAttribute('data-bjh-send', '1');
              return true;
            }"""

            def _chat_send():
                for pg in ctx.pages:
                    for fr in pg.frames:
                        try:
                            if fr.evaluate(SEND_FIND_JS):
                                btn = fr.locator('[data-bjh-send="1"]').first
                                if btn.count() > 0:
                                    btn.click(timeout=4000)
                                    return True
                        except Exception:
                            pass
                return False

            def _bind_buttons(c):
                """把答题/刷新/发送回调绑定到指定 context（重开浏览器后需重新绑定）。"""
                try:
                    c.expose_binding("__bjhAnswer", lambda source, q: _answer(q))
                    c.expose_binding("__bjhTopRefresh",
                                     lambda source, manual=False, min_ms=None:
                                     _top_refresh(manual, min_ms))
                    c.expose_binding("__bjhChatSend", lambda source: _chat_send())
                    # V-0.0.30：面板"退出本账号"按钮——只设置本账号的 stop_event，
                    # 另一个账号有自己独立的事件，绝不被误伤。
                    def _quit_account():
                        try:
                            log(acc, "🛑 面板点击【退出本账号】：正在停止本账号抢单服务"
                                     "（另一账号不受影响）")
                            stop_event.set()
                        except Exception:
                            pass
                    c.expose_binding("__bjhQuit", lambda source: _quit_account())
                    # 面板日志实时同步到后台：每条面板日志（含刷新/发现/抢单）连同
                    # JS 端生成的时刻一起打到后台控制台，带 [面板] 前缀便于区分。
                    def _panel_log(time_s, msg, typ):
                        try:
                            log(acc, f"[面板 {time_s}] {msg}")
                        except Exception:
                            pass
                    c.expose_binding("__bjhPanelLog",
                                     lambda source, time_s, msg, typ: _panel_log(time_s, msg, typ))
                    if auto_reply:
                        log(acc, "答题监听已就绪：普通题不自动回复（人工介入），红线题自动固定回复；"
                                 "红线过滤已启用")
                except Exception as e:
                    log(acc, f"答题绑定失败（可忽略）：{str(e)[:80]}")

            def _reopen_browser():
                """等待登录期间浏览器意外关闭时：清残留进程 → 重启 → 重新绑定 → 返回新(ctx,page)。
                供 wait_login 的 reopen 回调使用；nonlocal 更新外层 ctx/page，
                使后续 find_grab_frame / 守护循环都作用在新实例上。"""
                nonlocal ctx, page
                close_context(ctx, acc)
                try:
                    owners = profile_owner_pids(acc)
                    for pid in owners:
                        subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                                       capture_output=True, timeout=10)
                    for _ in range(8):
                        if not profile_owner_pids(acc):
                            break
                        time.sleep(1)
                    log(acc, f"已清理 {len(owners)} 个残留浏览器进程")
                except Exception:
                    pass
                nc = open_context(pw, acc, headless)
                _bind_buttons(nc)
                np, _nfr = find_grab_page(nc, max_wait_ms=1500)
                if np is None:
                    np = pick_working_page(nc)
                ctx, page = nc, np
                return ctx, page

            _bind_buttons(ctx)

            grab_url = acc.get("grab_url") or GRAB_ORDERS_URL
            saved_url = last_grab_url(acc)
            # 入口分两类（V-0.0.53 统一）：
            #   直达型（grabbing-orders）→ 打开即是抢单列表，可用 saved_url 直达，最快；
            #   中台型（consult-desk）→ 必须走 PC 三步流程：咨询中台→咨询抢单→去抢单。
            # Firefox 用中台型（用户明确要求走 PC 流程，不再回旧百家号壳页）。
            _need_flow = not grab_url_is_direct(grab_url)
            log(acc, f"抢单页入口：{grab_url}"
                     + ("（PC 流程：咨询中台 → 咨询抢单 → 去抢单）" if _need_flow else "（直达）"))
            # 已接管现有抢单页：重新确认一次（绑定按钮期间页面可能被关闭/跳转），
            # 确认仍在就直接跳过 PC 三步流程。三步流程会在错误页上打开咨询中台、
            # 点击「去抢单」又新开标签，正是截图里「多个空白页、原抢单页没接管」的来源。
            if existing_grab_frame is not None:
                _pg, _fr = find_grab_page(ctx, 0)
                if _fr is not None:
                    page, existing_grab_frame = _pg, _fr
                    log(acc, "✔ 现有抢单页确认可用，跳过导航流程（不新建标签页）")
                else:
                    log(acc, "原抢单页已失效，改为重新进入抢单页")
                    existing_grab_frame = None
            if existing_grab_frame is None:
                if saved_url and not _need_flow:
                    # 直达型入口：浏览器重启后没有恢复原标签时，直接回到上次实际使用的
                    # 抢单页。不经过三步流程，就不会在错误标签上导航、不会堆空白页。
                    log(acc, f"直达上次打开的抢单页（不新建标签页）：{saved_url[:100]}")
                    try:
                        page.goto(saved_url, wait_until="domcontentloaded", timeout=60000)
                    except Exception as e:
                        log(acc, f"直达上次抢单页异常：{str(e)[:90]}")
                else:
                    # PC 端标准流程：咨询中台 →【咨询抢单】→【去抢单】→ 抢单刷新页
                    _gp, _gf = enter_grab_view(ctx, page, acc, grab_url, timeout=25)
                    if _gf is not None:
                        page = _gp

            # 检测登录态
            try:
                st = page.evaluate(LOGIN_CHECK_JS, acc["account"])
            except Exception:
                st = {"logged": False, "reason": "检测异常"}

            # V-0.0.12：抢单专属标签页强绑定。
            # 旧逻辑每轮守护都全局扫描 ctx.pages 找抢单 frame，并用 nonlocal page
            # 把 page 切到命中那个 tab。人工打开咨询消息会话页后，一旦扫描命中
            # 别的 tab，page 就漂移：面板被注入到人工 tab、抢单 tab 反而没人管，
            # 表现为「两个 tab 互相干扰 / 抢单中断」。现在改为：
            #   ① 专属 tab 还活着 → 只扫它自己，绝不碰人工会话 tab；
            #   ② 专属 tab 失效（被导航到会话页/关闭）→ 才全局扫描一次重新绑定；
            #   ③ 全局结果若是会话页一律拒绝，防止把人工 tab 误绑成抢单 tab。
            grab_page_ref = None

            def find_grab_frame():
                nonlocal page, grab_page_ref
                targets = []
                if grab_page_ref is not None:
                    try:
                        if not grab_page_ref.is_closed():
                            targets.append(grab_page_ref)
                    except Exception:
                        pass
                for p in targets:
                    fr = grab_frame_of(p)
                    if fr is not None:
                        return fr
                # 专属 tab 失效：全局扫描一次，重新绑定真正的抢单 tab
                _pg, _fr = find_grab_page(ctx, 0)
                if _fr is not None and _pg is not None and not is_session_page(_pg):
                    if _pg != page:
                        log(acc, f"抢单页位于另一标签页，已重新绑定：{pg_url(_pg)[:90]}")
                    page = _pg
                    grab_page_ref = _pg
                    return _fr
                return None

            # iframe 是异步加载的，先等一小会儿让它出现
            frame = find_grab_frame()
            if not frame:
                deadline = time.time() + 12
                while time.time() < deadline and not frame:
                    page.wait_for_timeout(1500)
                    frame = find_grab_frame()

            # 未落到抢单页 → 重走一次入口流程（首次加载慢 / 页面结构差异）
            if not frame:
                log(acc, "未进入抢单页，重走一次入口流程（咨询中台 → 咨询抢单 → 去抢单）")
                _gp, _gf = enter_grab_view(ctx, page, acc, grab_url, timeout=25)
                if _gf is not None:
                    page = _gp
                    frame = _gf

            # 仍未落到抢单页 → 最后回退直达抢单地址（流程失败时的兜底）
            if not frame:
                log(acc, f"入口流程未进入抢单页，回退直达：{GRAB_ORDERS_URL[:80]}")
                try:
                    page.goto(GRAB_ORDERS_URL, wait_until="domcontentloaded", timeout=60000)
                except Exception as e:
                    log(acc, f"直达兜底异常：{str(e)[:90]}")
                deadline = time.time() + 12
                while time.time() < deadline and not frame:
                    page.wait_for_timeout(1200)
                    frame = find_grab_frame()

            # 只展开左侧「咨询中心」菜单及其子菜单（在抢单页就位后再做，避免点空）
            # 注意：viewport 已在 launch_context 里设好并保持最大化，此处不要再
            # set_viewport_size，否则会把窗口从最大化状态取消掉导致右侧被截断。
            try:
                expand_sidebar(page, acc)
            except Exception:
                pass

            if not frame:
                # 没有抢单界面：优先判断是不是未登录（登录页没有"刷新"字样）。
                # 未登录时明确停在登录页等人登录，登录态会写入真实 profile 供以后复用。
                try:
                    st = page.evaluate(LOGIN_CHECK_JS, acc["account"])
                except Exception:
                    st = {"logged": False, "reason": "检测异常"}
                log(acc, f"抢单界面未出现，需要先登录（{st.get('reason')}）。"
                         f"请在浏览器窗口完成登录，之后会自动进入抢单页（最长等 5 分钟）")
                logged, page = wait_login(acc, ctx, page, reopen=_reopen_browser,
                                          stop_event=stop_event)
                if not logged:
                    log(acc, "未完成登录，本账号停止（下次重跑可继续）")
                    close_context(ctx, acc)
                    return
                # 登录成功后重新打开抢单页并重新找 frame
                try:
                    page.goto(grab_url, wait_until="domcontentloaded", timeout=60000)
                except Exception:
                    pass
                deadline = time.time() + 30
                while time.time() < deadline and not frame:
                    page.wait_for_timeout(1500)
                    frame = find_grab_frame()
                if not frame:
                    log(acc, "登录后仍未出现抢单界面，放弃")
                    close_context(ctx, acc)
                    return
                log(acc, "登录成功，抢单界面已就绪")

            log(acc, f"抢单界面已就绪（{frame.url[:70]}），开始抢单")
            remember_grab_url(acc, page)  # 下次启动可直接回到这个标签页
            # 导航/新开标签过程常留下 about:blank，抢单页确定后统一清理，
            # 只保留正在用的抢单标签和用户的真实页面（如咨询消息会话页）。
            close_blank_tabs(ctx, page, acc)

            # 在顶层页面注入可视面板（可拖到屏幕最顶端，不受 iframe 边界限制）
            try:
                # 每次启动清掉面板【位置 + 折叠态】，恢复默认左侧吸顶+折叠（V-0.0.27）。
                # ★ 真实取证：若保留上次展开态(FOLD_V4='0')，重启后面板展开高几百 px，
                #   从 y=4 覆盖到 y=300+ 正好压住左侧菜单（菜单从 y=265 起）→ 用户
                #   "左侧栏菜单被遮挡"。用户明确要求默认折叠，故每次启动强制折叠。
                #   折叠态仅 41px 标题栏(y=4~45)，与菜单(y=265 起)完全不重叠。
                page.evaluate("() => { try { ['__BJH_GRABBER_POS__','__BJH_GRABBER_POS_V2__','__BJH_GRABBER_POS_V3__','__BJH_GRABBER_POS_V4__','__BJH_GRABBER_FOLD__','__BJH_GRABBER_FOLD_V4__'].forEach(k=>localStorage.removeItem(k)); } catch(e){} }")
                # 写入账号类型到同源 localStorage：抢单页顶层、抢单 iframe、
                # 抢到单后新开的会话页三者同源共享，语音播报的前缀（「教育账号」
                # 「情感账号」）都能读到，跨标签页也不会丢。
                _acc_type = str(acc.get("accountType") or "").strip()
                if _acc_type:
                    page.evaluate(
                        "(t) => { try { localStorage.setItem('__BJH_ACCOUNT_TYPE__', t); } catch(e){} }",
                        _acc_type)
                page.evaluate(TOP_PANEL_JS)
                log(acc, f"✔ 顶层抢单面板已就绪（默认左侧吸顶+折叠成标题栏，不遮挡菜单/发送区，可拖动/折叠）"
                         + (f" · 播报账号类型：{_acc_type}账号" if _acc_type else ""))
            except Exception as e:
                log(acc, f"顶层面板注入失败：{str(e)[:80]}")

            # 每个账号独立读取自己的历史题型记录，注入"优先策略"（只调候选顺序，
            # 不过滤任何题目）。cfg 是两账号共享对象，必须拷贝后再改，避免互相污染。
            type_data = load_grab_types(acc)
            cfg_local = dict(cfg)
            cfg_local["typePriority"] = type_priority(type_data)
            # 本次运行的唯一标识：统计持久化只在同一个 runId 下恢复，
            # 保证"frame 重建后计数不归零"但"程序重启后从 0 开始"。
            cfg_local["runId"] = f"{acc['key']}-{int(time.time() * 1000)}"
            # 命令行是否显式指定了刷新间隔：显式指定时命令行优先于面板上次填写值
            cfg_local["intervalExplicit"] = bool(globals().get("interval_explicit", False))
            # 账号类型：语音播报前缀（教育账号 / 情感账号），由账号配置注入
            cfg_local["accountType"] = str(acc.get("accountType") or "").strip()
            js = JS_CORE.replace("__CONFIG__", json.dumps(cfg_local, ensure_ascii=False))
            if type_data.get("stats"):
                log(acc, "📊 已加载历史题型优先策略：" + str(type_data["stats"]))
            injected_frame = None
            try:
                frame.evaluate(js)
                injected_frame = frame
            except Exception as e:
                log(acc, f"注入失败：{e}")

            if not injected_frame:
                log(acc, "无法注入抢单逻辑，放弃")
                close_context(ctx, acc)
                return
            # ★ 打印实际生效的刷新间隔（V-0.0.52）
            # 之前"程序命令行默认 4000~8000ms"会被浏览器 localStorage 里面板上次
            # 填写值静默覆盖，用户看到程序跑得比设定快却找不到原因。这里把真正
            # 生效的值打印出来，一眼可查。
            try:
                _eff = injected_frame.evaluate(
                    "() => window.__BJH_CFG__ ? {min: window.__BJH_CFG__.refreshMinMs, "
                    "max: window.__BJH_CFG__.refreshMaxMs, scan: window.__BJH_CFG__.grabScanMs} : null")
                if _eff:
                    _pmn = cfg.get("refreshMinMs")
                    _pmx = cfg.get("refreshMaxMs")
                    _same = (_eff.get('min') == _pmn and _eff.get('max') == _pmx)
                    _src = "" if _same else f"（程序默认 {_pmn}~{_pmx}ms，" \
                                           f"以面板填写值为准）"
                    log(acc, f"ℹ 实际生效刷新间隔 {_eff.get('min')}~{_eff.get('max')}ms"
                             f" · 扫描周期 {_eff.get('scan')}ms{_src}")
                    # V-0.0.7 反爬：明确打印反爬策略已启用，便于确认防封禁生效
                    _anti = injected_frame.evaluate(
                        "() => window.__BJH_CFG__ ? {on: window.__BJH_CFG__.antiCrawlEnabled, "
                        "floor: window.__BJH_CFG__.refreshFloorMs, n: window.__BJH_CFG__.restEveryN, "
                        "r0: window.__BJH_CFG__.restMinMs, r1: window.__BJH_CFG__.restMaxMs, "
                        "p0: window.__BJH_CFG__.pauseMinMs, p1: window.__BJH_CFG__.pauseMaxMs} : null")
                    if _anti and _anti.get('on'):
                        log(acc, f"🛡 反爬保护已启用：间隔下限 {_anti.get('floor')}ms · "
                                 f"每次刷新后停顿 {_anti.get('p0')}~{_anti.get('p1')}ms · "
                                 f"每 {_anti.get('n')} 次休息 "
                                 f"{round((_anti.get('r0') or 0)/1000)}~{round((_anti.get('r1') or 0)/1000)} 秒")
            except Exception:
                pass
            log(acc, "✔ 已启动自动刷新抢单；抢单面板在页面内，Alt+S 启停 / Alt+R 刷新 / Alt+G 抢单")
            # V-0.0.13：抢单页就绪后强制校准一次全屏（启动时 about:blank 阶段的
            # maximize_and_fullscreen 偏早，页面加载后窗口几何可能已变化）。
            enforce_fullscreen_watchdog(ctx, acc, force=True)

            # 守护循环：iframe 重建则重新注入；检测并处理滑块验证码；给聊天页注入答题监听
            last_url = frame.url
            last_captcha_check = 0
            last_chat_inject = 0
            last_panel_check = 0
            last_stats_check = 0
            last_stats_signature = None
            last_no_order_log = 0
            last_risk_rest_at = 0    # V-0.0.7 反爬：上次因风控强制休息的时刻（冷却用）
            grab_missing_since = 0   # 抢单页丢失起始时间（抢到单后跳到会话页时用）
            grab_restore_fail = 0    # 恢复抢单连续失败次数（退避用，避免疯狂开标签）
            last_fs_check = 0        # V-0.0.13 全屏守护节流（每 3 秒校准所有窗口/tab）
            # V-0.0.17：人工切回抢单页接管检测节流（每 3 秒扫一次其它 tab）
            last_manual_grab_check = 0
            # 会话页确认：启动时已存在的会话页记为"已知"，避免把历史会话误算成刚抢到
            known_sessions = set()
            try:
                for _pg in ctx.pages:
                    if is_session_page(_pg):
                        known_sessions.add(pg_url(_pg) + '|' + str(getattr(_pg, "guid", id(_pg))))
            except Exception:
                pass
            while not stop_event.is_set():
                # V-0.0.55：2 秒 → 1 秒。抢到单后百度把当前 tab 跳到会话页，
                # 循环越快发现抢单页丢失、越快另开 tab 恢复，抢单空窗越短越不漏单。
                # 各重检测项（面板4s/答题6s/诊断15s/验证码4s）仍有独立节流，
                # 不会因主循环加快而成倍增加开销。
                time.sleep(1)

                # V-0.0.13：每 3 秒守护一次「所有浏览器窗口/tab 全屏铺满」。
                # 覆盖：新弹出的会话页、抢单恢复的新 tab、点击菜单后布局变化、
                # 以及启动时校准偏早（about:blank）导致未真正铺满的情形。
                # 幂等：几何已正确时零动作，不抢焦点、不打扰人工回复。
                # V-0.0.20：节流 3s→1s——用户要求新 tab"立马"全屏；最小化/还原后
                # 最多 1 秒即可恢复。watchdog 已幂等（已最大化零动作），每秒开销极小。
                if time.time() - last_fs_check >= 1:
                    last_fs_check = time.time()
                    # V-0.0.15：守护期绝不激活窗口（activate=False），
                    # 否则会把抢单 tab 置前、抢走人工咨询消息 tab 的焦点
                    enforce_fullscreen_watchdog(ctx, acc, activate=False)

                # ── V-0.0.17 人工切回抢单页 → 让该页接管刷新任务 ──
                # 场景链：启动 tab A 抢单 → 人工在 A 点菜单进非抢单页 → 程序另开
                # tab B 抢单（grab_page_ref=B）→ 人工又在 A 点「咨询抢单」回到抢单页。
                # 此时 A 有抢单 frame 但脚本未注入，面板靠共享快照显示"运行中"却不刷新。
                # 修复：每 3 秒扫一遍所有 tab，找"有抢单 frame 但脚本未注入/已失效"
                # 的那一个，给它补面板 + 注入 JS_CORE。新实例 start()→claimSched 夺权
                # 成为 owner 开始刷新；旧 owner 下一拍 yield（V-0.0.16 面板保持运行中）。
                # 约束：
                #   ① 严格排除会话页/空白页，绝不把人工回复的咨询消息页当抢单页；
                #   ② 只处理"非当前绑定页"的抢单 frame：当前 grab_page_ref 是正在
                #      刷新的 owner，一律不动（避免每轮重复注入、多实例夺权抖动）；
                #   ③ 对候选页分两种：脚本未注入→补面板+注入；脚本存活但已让位
                #      (running=false)→调 __bjhReclaim 主动夺权恢复刷新；
                #   ④ 接管后立即把 grab_page_ref 切过去，同一时刻只有一个绑定目标。
                if time.time() - last_manual_grab_check >= 3:
                    last_manual_grab_check = time.time()
                    try:
                        for _pg in ctx.pages:
                            if _pg is grab_page_ref or _pg.is_closed():
                                continue
                            if is_blank_page(_pg) or is_session_page(_pg):
                                continue
                            _fr = grab_frame_of(_pg)
                            if _fr is None:
                                continue
                            # 候选抢单页存在。读它的脚本状态：
                            #   None        = 未注入/脚本失效 → 补注入
                            #   {'running':bool} = 已注入 → running=false 表示已让位
                            _st = None
                            try:
                                _st = _fr.evaluate(r"""() => {
                                  if (!window.__BJH_GRABBER_RUNNING__ || !window.__BJH_STATE_SNAP__) return null;
                                  return { running: !!window.__BJH_STATE_SNAP__.running };
                                }""")
                            except Exception:
                                _st = None
                            _took = False
                            if _st is None:
                                # 抢单 frame 在、但脚本未注入/已失效 → 补面板 + 注入
                                try:
                                    _pg.evaluate(TOP_PANEL_JS)
                                except Exception:
                                    pass
                                try:
                                    _fr.evaluate(js)
                                    _took = True
                                except Exception:
                                    pass
                            elif not _st.get('running'):
                                # 脚本存活但处于让位态（人工切回的旧抢单页）→ 主动夺权
                                try:
                                    _took = bool(_fr.evaluate("() => !!(window.__bjhReclaim && window.__bjhReclaim())"))
                                except Exception:
                                    _took = False
                            if _took:
                                page = _pg
                                grab_page_ref = _pg
                                injected_frame = _fr
                                last_url = _fr.url
                                log(acc, "人工已切回抢单页，助手接管该页刷新任务"
                                         "（原抢单页自动让位，面板保持运行中）")
                            break
                    except Exception:
                        pass

                # V-0.0.56 性能：会话确认脚本只需注入【会话页】——它不是给抢单页用的。
                # 原逻辑每轮对所有非空白页（含抢单页/中台页）evaluate，等于每秒若干次
                # 无用的跨进程往返；现在只对会话页（通常 0~2 个）注入。
                # 保留每轮注入（不缓存"已注入"）：用户手动刷新会话页会重建 document
                # 使 __bjhConfirmGrab 消失，每轮幂等重注入才能保证确认不漏。
                try:
                    for _pg in ctx.pages:
                        if is_blank_page(_pg) or not is_session_page(_pg):
                            continue
                        try:
                            _pg.evaluate(SESSION_CONFIRM_JS)
                        except Exception:
                            pass
                except Exception:
                    pass

                # 新开的咨询会话页 = 唯一"真的抢到了"信号。
                # 用户明确：无论按钮是否带￥、无论卡片/文字题目/图片，都以会话页为准。
                try:
                    for pg in ctx.pages:
                        if not is_session_page(pg):
                            continue
                        sig = pg_url(pg) + '|' + str(getattr(pg, "guid", id(pg)))
                        if sig in known_sessions:
                            continue
                        # ★ V-0.0.27 真实取证决定性修复（问题2/3共同根因）：
                        #   真实百度页面测量：咨询消息页输入框在 y=780、视口仅 652，
                        #   必须滚动 333px 才可见。原代码每次人工点开会话页都
                        #   enforce_fullscreen_watchdog(force=True)——force 会无条件
                        #   set_viewport_size → 页面重排 → 用户刚滚到位的聊天内容/输入框
                        #   被弹回视口外，正是"下部被遮挡 + 服务自动操作来回跳转"的真凶。
                        #   修复：会话页打开时【绝不 force】，改用普通幂等守护（几何已正确
                        #   就零动作、不 set_viewport_size），绝不打乱人工正在看的滚动位置。
                        #   activate=False 保持不抢焦点。
                        enforce_fullscreen_watchdog(ctx, acc, force=False, quiet=True, activate=False)
                        confirmed = None
                        for _retry in range(4):
                            try:
                                confirmed = pg.evaluate(
                                    "() => window.__bjhConfirmGrab ? window.__bjhConfirmGrab() : null")
                            except Exception:
                                confirmed = None
                            if confirmed and confirmed.get("ok"):
                                break
                            # 明确无关联 pending / 已过期：这个会话页不是刚点的那单，
                            # 不计数不播报，也不必再重试（避免用户手动开会话页被误判）。
                            if confirmed and confirmed.get("reason") in (
                                    "no_pending", "pending_expired", "not_session_page"):
                                break
                            time.sleep(0.5)   # 页面刚开、脚本/DOM 未就绪，下轮再试
                        if not confirmed or not confirmed.get("ok"):
                            if confirmed and confirmed.get("reason") in ("no_pending", "pending_expired"):
                                known_sessions.add(sig)
                                log(acc, f"会话页打开但未关联到刚点击的抢单（{confirmed['reason']}），"
                                         "不计数、不播报")
                            continue
                        known_sessions.add(sig)
                        # ① 抢单 frame 里确认统计（面板"已抢到 N 题"才上涨）
                        try:
                            _cf = find_grab_frame()
                            if _cf:
                                _cf.evaluate(
                                    "(p) => window.__bjhConfirmStats && window.__bjhConfirmStats(p)",
                                    confirmed)
                        except Exception:
                            pass
                        # ② 抢单页顶层面板确认播报（storage 事件已触发时靠 at 去重）
                        try:
                            page.evaluate(
                                "(p) => window.__bjhPanelConfirm && window.__bjhPanelConfirm(p)",
                                confirmed)
                        except Exception:
                            pass
                        # ③ 持久化题型统计与明细
                        _rec = confirmed.get("record") or {}
                        type_data.setdefault("records", []).insert(0, _rec)
                        type_data["records"] = type_data["records"][:200]
                        type_data["stats"] = confirmed.get("typeStats") or type_data.get("stats") or {}
                        try:
                            _att = pg.evaluate(
                                "() => localStorage.getItem('__BJH_GRAB_ATTEMPTS__')")
                            if _att:
                                type_data["attempts"] = json.loads(_att)
                        except Exception:
                            pass
                        save_grab_types(acc, type_data)
                        _feats = confirmed.get("features") or {}
                        log(acc, f"✅ 会话页已打开，确认抢到第 {confirmed.get('seq')} 单："
                                 f"{confirmed.get('title')}")
                        log(acc, f"📊 题型 {confirmed.get('subject')}·{confirmed.get('qtype')} "
                                 f"| 图片={'有' if _feats.get('hasImage') else '无'} "
                                 f"· 文字{_feats.get('textLen')}字 | 历史 {type_data['stats']}")
                except Exception:
                    pass

                # 每 4 秒检查顶层面板是否还在（页面导航会重建 DOM），丢失则重新注入。
                # ★ V-0.0.26 问题1真因：旧代码【只检查 page(单一抢单 tab)】。人工介入的
                #   咨询消息/详情页是【另一个 tab】，它的面板是导航前注入的残留；页面导航
                #   重建 DOM 后 __BJH_TOP_PANEL__ 标记与面板一起消失，但守护从不给它补注入，
                #   于是那个 tab 上要么没面板、要么停留在初始 HTML 硬编码的"已停止"
                #   （TOP_PANEL_JS 里 id=bjhGState 初始文本就是"已停止"）——用户看到
                #   "抢单页正常、人工页已停止"的分裂。修复：遍历所有百度业务 tab，
                #   缺面板的都补注入；面板状态由 TOP_PANEL_JS 立即按 localStorage
                #   __BJH_ASSISTANT_ON__ 刷新为"运行中"，与抢单页一致。
                if time.time() - last_panel_check >= 4:
                    last_panel_check = time.time()
                    _acc_type3 = str(acc.get("accountType") or "").strip()
                    _panel_targets = []
                    for _pg in ctx.pages:
                        try:
                            if _pg.is_closed() or is_blank_page(_pg):
                                continue
                            _u = pg_url(_pg)
                            # 只给百度业务 tab（抢单页/咨询中台/咨询消息会话页）补面板，
                            # 不碰无关页面。
                            if not re.search(r'(zhidao|baijiahao)\.baidu\.com', _u, re.I):
                                continue
                            _panel_targets.append(_pg)
                        except Exception:
                            pass
                    for _pg in _panel_targets:
                        try:
                            has_panel = _pg.evaluate(
                                "!!document.getElementById('bjh-grabber-panel')")
                            if not has_panel:
                                if _acc_type3:
                                    try:
                                        _pg.evaluate(
                                            "(t) => { try { localStorage.setItem('__BJH_ACCOUNT_TYPE__', t); } catch(e){} }",
                                            _acc_type3)
                                    except Exception:
                                        pass
                                _pg.evaluate(TOP_PANEL_JS)
                        except Exception:
                            pass

                # V-0.0.57 性能：答题监听只注入【会话页】（聊天发生的唯一场所），
                # 不再对抢单页/中台页及其所有 frame 反复 evaluate。
                # 脚本自带 __BJH_CHAT_WATCHER__ 幂等保护，每轮重注入保证会话页
                # 被用户刷新后仍能恢复监听；间隔 6 秒 → 8 秒，进一步降低跨进程往返。
                if auto_reply and time.time() - last_chat_inject >= 8:
                    last_chat_inject = time.time()
                    try:
                        for pg in ctx.pages:
                            if is_blank_page(pg) or not is_session_page(pg):
                                continue
                            try:
                                pg.evaluate(CHAT_REPLY_JS)
                                for fr in pg.frames:
                                    try:
                                        fr.evaluate(CHAT_REPLY_JS)
                                    except Exception:
                                        pass
                            except Exception:
                                pass
                    except Exception:
                        pass

                # 每 15 秒上报一次抢单统计 + DOM 探测（诊断"没抢到题"用，只读不影响抢单）
                if time.time() - last_stats_check >= 15:
                    last_stats_check = time.time()
                    try:
                        cur_fr = find_grab_frame()
                        if cur_fr is not None:
                            diag = cur_fr.evaluate(r"""() => {
                              const s = (window.__BJH_STATE_SNAP__ || {});
                              const out = {stats: s.stats || null, recent: (s.logs||[]).slice(0,6).map(l=>l.msg),
                                           probeMode: !!s.probeMode};
                              // ★ 存活与节奏诊断（V-0.0.52）
                              // alive=false 说明抢单脚本已被页面重建销毁（正在重新注入）；
                              // lastRefreshAgo 用来核对"实际刷新节奏"是否等于设定间隔。
                              out.alive = !!window.__BJH_GRABBER_RUNNING__;
                              out.injectCount = window.__BJH_INJECT_COUNT__ || 0;
                              out.lastRefreshAgo = (typeof s.lastRefreshAgo === 'number') ? s.lastRefreshAgo : -1;
                              out.effMinMs = s.effMinMs; out.effMaxMs = s.effMaxMs;
                              const bodyText = (document.body && document.body.innerText || '')
                                                 .replace(/\s+/g,' ').trim();
                              out.bodyLen = bodyText.length;
                              out.bodyText = bodyText.slice(0, 90);
                              out.hasRefresh = bodyText.indexOf('刷新') !== -1;
                              // 空状态关键词：确认到底是无单 / 已抢光 / 风控 / 还在加载
                              const idleWords = ['暂无','抢光','太火爆','没有更多','暂时没有','已抢完',
                                                 '加载中','请稍候','系统繁忙','访问频繁','操作频繁','验证','登录'];
                              out.idleHits = idleWords.filter(k => bodyText.indexOf(k) !== -1);
                              // 探测页面上真实可见、且不在助手面板内的抢单按钮
                              const kws = ['抢单','领取','接单','抢题','马上抢','立即抢'];
                              const exclude = ['咨询抢单','咨询抢答','咨询中心','抢单助手','自动抢单','抢光','已抢'];
                              const hits = [];
                              const w = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT, {
                                acceptNode(n){
                                  const pe = n.parentElement;
                                  if (pe && pe.closest && pe.closest('#bjh-grabber-panel')) return NodeFilter.FILTER_REJECT;
                                  const t=(n.nodeValue||'').replace(/\s+/g,' ').trim();
                                  if(!t || t.length>24) return NodeFilter.FILTER_REJECT;
                                  if(!kws.some(k=>t.indexOf(k)!==-1)) return NodeFilter.FILTER_REJECT;
                                  if(exclude.some(k=>t.indexOf(k)!==-1)) return NodeFilter.FILTER_REJECT;
                                  return NodeFilter.FILTER_ACCEPT;
                                }
                              });
                              let n;
                              while((n=w.nextNode()) && hits.length<12){
                                let el=n.parentElement, cur=el;
                                for(let i=0;i<4&&cur&&cur!==document.body;i++){
                                  if(cur.matches('button,a,[role="button"],[class*="btn"],[class*="Btn"],[class*="button"]')){el=cur;break;}
                                  cur=cur.parentElement;
                                }
                                if (el.closest && el.closest('#bjh-grabber-panel')) continue;
                                if (el.closest && el.closest('.header-title,[class*="header-title"],h1,h2,h3')) continue;
                                const r=el.getBoundingClientRect();
                                const st=getComputedStyle(el);
                                const vis = r.width>1&&r.height>1&&st.display!=='none'&&st.visibility!=='hidden';
                                if (!vis) continue;
                                hits.push({t:(n.nodeValue||'').trim().slice(0,24),
                                  cls:(typeof el.className==='string'?el.className:'').slice(0,40),
                                  vis:vis,
                                  inPanel:false});
                              }
                              out.hits = hits;
                              return out;
                            }""")
                            # 签名只取刷新/发现/已抢：若把 scan 也算进去，扫描每 250ms 变化一次，
                            # 后台诊断日志会每 250ms 刷一条（scan 只用于展示，不触发诊断）。
                            # alive / injectCount 必须进签名：脚本被页面重建销毁、或重新注入，
                            # 都要立刻报出来（否则"程序在跑但已经不抢单"会被静默掩盖）。
                            _st = diag.get('stats') or {}
                            # ★ 有几个抢单实例同时在跑（多 frame / 多标签页）？
                            # 大于 1 说明存在重复调度器，会让"刷新数/扫描数"翻倍。
                            _run = 0
                            _run_where = []
                            try:
                                for _pg in ctx.pages:
                                    for _fr in _pg.frames:
                                        try:
                                            # V-0.0.12：只统计「真正持有调度权且在跑」的实例。
                                            # 旧口径只看 __BJH_GRABBER_RUNNING__（注入标志），
                                            # 已让位的 tab 也计入，导致常年报「运行实例2个」误报。
                                            if _fr.evaluate(
                                                    "() => !!window.__BJH_GRABBER_RUNNING__ && "
                                                    "!!(window.__BJH_STATE_SNAP__||{}).running"):
                                                _run += 1
                                                _run_where.append((_fr.url or '')[-24:])
                                        except Exception:
                                            pass
                            except Exception:
                                pass
                            _ago = diag.get('lastRefreshAgo', -1)
                            _agoBucket = (_ago // 10000) if isinstance(_ago, int) and _ago >= 0 else -1
                            sig = (f"{_st.get('refresh')}|{_st.get('found')}|{_st.get('grabs')}|"
                                   + str([h.get('t') for h in diag.get('hits',[])])
                                   + '|' + str(diag.get('bodyText',''))[:60] + '|' + str(diag.get('probeMode'))
                                   + '|' + str(diag.get('alive')) + '|' + str(diag.get('injectCount'))
                                   + '|' + str(_agoBucket) + '|' + str(_run))
                            if sig != last_stats_signature:
                                last_stats_signature = sig
                                st = diag.get('stats') or {}
                                idle = diag.get('idleHits') or []
                                _aliveTxt = "存活" if diag.get('alive') else "已失效(正在重注入)"
                                _agoTxt = (f"{round(_ago / 1000)}秒前" if isinstance(_ago, int) and _ago >= 0
                                           else "尚未刷新")
                                log(acc, f"[诊断] 刷新{st.get('refresh',0)} 扫描{st.get('scan',0)} 发现{st.get('found',0)} 已抢{st.get('grabs',0)} "
                                         f"| 页面文字{ diag.get('bodyLen',0) }字 有刷新={diag.get('hasRefresh')} "
                                         f"| 真实抢单按钮{len(diag.get('hits',[]))}个 "
                                         f"| 探测模式={diag.get('probeMode')} "
                                         f"| 脚本{_aliveTxt}(注入{diag.get('injectCount',0)}次) "
                                         f"运行实例{_run}个 上次刷新{_agoTxt}")
                                if diag.get('bodyText'):
                                    log(acc, f"    页面文字: {diag['bodyText']}")
                                if idle:
                                    log(acc, "    空状态线索: " + " / ".join(idle))
                                # 明确提示"当前无单"：页面显示题目已被抢光/暂无，属真实空状态，
                                # 程序会按用户要求持续刷新抢单（不降频），而不是卡死或识别失败。
                                no_order = any(k in idle for k in ('抢光', '太火爆', '暂无', '已抢完', '没有更多'))
                                if no_order and st.get('found', 0) == 0 and time.time() - last_no_order_log >= 90:
                                    last_no_order_log = time.time()
                                    log(acc, "ℹ 当前咨询抢单页显示「题目已被抢光 / 暂无订单」，"
                                             "属于真实无单状态（非程序故障）。程序正按你的要求持续刷新抢单，"
                                             "一旦有新题目会立即抢单。")
                                # ★ V-0.0.9 风控词分级（V-0.0.7 长休息的细化）：
                                #   强词（封禁/黑名单/已被限制）→ 强制长休息 2~5 分钟 + 语音
                                #   中词（访问频繁/系统繁忙…）→ 自动降速到 L3，异常消失后平滑恢复
                                # 都不把"暂无/抢光"当风控（那是真实无单）。强词冷却 5 分钟。
                                _hard_words = ('已被限制', '封禁', '黑名单', '账号异常')
                                _soft_words = ('访问频繁', '操作频繁', '请求频繁', '过于频繁',
                                               '系统繁忙', '请稍后再试')
                                _hard_hit = [k for k in _hard_words if k in idle]
                                _soft_hit = [k for k in _soft_words if k in idle]
                                if _hard_hit and time.time() - last_risk_rest_at >= 300:
                                    try:
                                        _forced = cur_fr.evaluate(
                                            "() => window.__bjhRiskRest ? window.__bjhRiskRest('平台风控提示') : false")
                                    except Exception:
                                        _forced = False
                                    if _forced:
                                        last_risk_rest_at = time.time()
                                        log(acc, "🛡 检测到平台强风控/封禁提示（" + "/".join(_hard_hit)
                                                 + "），已强制进入反爬长休息并语音提示")
                                elif _soft_hit:
                                    # 中等风控词 → 降速 L3（JS 侧有 60 秒同类信号冷却，不会反复打满）
                                    try:
                                        cur_fr.evaluate("() => { if (window.__bjhSignalRisk) window.__bjhSignalRisk('soft-risk'); }")
                                        log(acc, "⚠ 检测到平台限流提示（" + "/".join(_soft_hit)
                                                 + "），已自动降速到重度等级，观察正常后逐步恢复")
                                    except Exception:
                                        pass
                                for h in diag.get('hits', [])[:6]:
                                    log(acc, f"    候选: '{h.get('t')}' cls={h.get('cls')} 可见={h.get('vis')}")
                                # 面板日志已通过 __bjhPanelLog 实时同步到后台（带时刻），
                                # 这里不再每 15 秒重复汇总「近期JS日志」，避免刷屏。
                    except Exception:
                        pass

                # V-0.0.57 性能：验证码只出现在【抢单页/主壳页】，无需每 4 秒对
                # 所有标签页（含会话页、无关页）及其 frame 逐个 detect_captcha。
                # 收窄到：抢单页 frame + 非会话页的顶层 page；跳过会话页及其 iframe。
                # 间隔 4 秒 → 5 秒（验证码本身有 30 秒+ 处理窗口，5 秒足够及时）。
                if captcha_solver and time.time() - last_captcha_check >= 5:
                    last_captcha_check = time.time()
                    try:
                        targets_to_check = []
                        for pg in ctx.pages:
                            if is_blank_page(pg) or is_session_page(pg):
                                continue
                            targets_to_check.append(pg)
                            for fr in pg.frames:
                                try:
                                    if (fr.url or '').startswith('about:'):
                                        continue
                                    targets_to_check.append(fr)
                                except Exception:
                                    pass
                        handled = False
                        for t in targets_to_check:
                            try:
                                if captcha_solver.detect_captcha(t):
                                    log(acc, "检测到滑块验证码，尝试自动旋转通过…")
                                    # V-0.0.9：验证码=平台人机挑战 → 上报轻度降速信号（双保险，
                                    # JS 侧 captchaActive 也会报，同类信号 60 秒冷却不会叠加）
                                    try:
                                        t.evaluate("() => { if (window.__bjhSignalRisk) window.__bjhSignalRisk('captcha-py'); }")
                                    except Exception:
                                        pass
                                    dump_dir = os.path.join(
                                        os.environ.get("TEMP", "."), "bjh_captcha_dump", acc["key"])
                                    if captcha_solver.solve_rotation_captcha(
                                            t, log=lambda m: log(acc, m), dump_dir=dump_dir):
                                        log(acc, "验证码已自动处理，继续抢单")
                                    else:
                                        log(acc, f"验证码需人工处理，截图已存：{dump_dir}")
                                    handled = True
                                    break
                            except Exception:
                                continue
                        # 若验证码出现在主页面，处理后需重新找 frame
                        if handled:
                            time.sleep(2)
                    except Exception:
                        pass
                try:
                    cur = find_grab_frame()
                    if cur:
                        grab_missing_since = 0   # 抢单页在，清零丢失计时
                        # ★ 存活检测（V-0.0.52）
                        # 旧逻辑只看 "URL 变了才重新注入"，但验证码通过、页面刷新都会
                        # 重建抢单 frame（新的 document，URL 不变）→ 旧 JS 被销毁，
                        # 而 URL 没变 → 永远不会重新注入 → 抢单逻辑静默死掉。
                        # 实测 Chrome：验证码处理后面板日志全无、发现数恒为 0，
                        # 程序看起来"在跑"其实已经不抢单了。
                        # 现在改为"URL 变了 或 脚本不在了"都重新注入。
                        _alive = True
                        try:
                            _alive = bool(cur.evaluate(
                                "() => !!(window.__BJH_GRABBER_RUNNING__ && window.__BJH_STATE_SNAP__)"))
                        except Exception:
                            _alive = False
                        _url_changed = (cur.url != last_url)
                        if (not _alive) or _url_changed:
                            _why = "抢单界面已刷新" if _url_changed else "抢单脚本已失效（页面重建）"
                            try:
                                cur.evaluate(js)
                                injected_frame = cur
                                last_url = cur.url
                                log(acc, f"✔ {_why}，抢单逻辑已重新注入（统计已保留）")
                            except Exception as e:
                                log(acc, f"抢单逻辑重新注入失败：{str(e)[:80]}")
                    else:
                        # 抢单页丢失：抢到单后百度会把当前 tab 跳到咨询消息会话页，
                        # 抢单 frame 随之消失，若不处理，刷新抢单就彻底停了。
                        # 恢复策略（V-0.0.53 重点修复）：
                        #  ① 【另开一个独立标签页】恢复抢单——绝不占用用户正在看
                        #     咨询消息的那个标签页（之前用 pick_working_page 会复用
                        #     用户正在看的普通页面，把用户的页面导航走）；
                        #  ② 新标签页走与账号配置一致的入口：Firefox 走 PC 端流程
                        #     【咨询中台】→【咨询抢单】→【去抢单】，Chrome 直达，
                        #     绝不再退回旧百家号壳页；
                        #  ③ 恢复延迟 V-0.0.55 再压到 1.5 秒（原 3 秒），
                        #     配合主循环 1 秒节拍，抢单空窗从约 5 秒降到约 3 秒。
                        if not grab_missing_since:
                            grab_missing_since = time.time()
                        elif time.time() - grab_missing_since >= (
                                1.5 if grab_restore_fail == 0 else min(24, 4 * grab_restore_fail)):
                            grab_missing_since = 0
                            # 先确认没有别的 tab 还停在抢单页，避免重复开
                            other_grab = False
                            for pg2 in ctx.pages:
                                for fr2 in pg2.frames:
                                    try:
                                        if 'grabbing-orders' in (fr2.url or '') and fr2.evaluate(CHECK_JS):
                                            other_grab = True
                                            break
                                    except Exception:
                                        pass
                                if other_grab:
                                    break
                            if not other_grab:
                                log(acc, "抢到单后当前页跳到咨询消息会话页，正在新标签页恢复抢单"
                                         "（会话页保留供人工回复，抢单不停）")
                                newpage = None
                                try:
                                    # 不再写死 (1366,652)：屏幕/任务栏/chrome 高度变化时，
                                    # 写死值正是"发送按钮被裁在屏幕外"的根因。
                                    vpv = acc.get("_viewport") or default_viewport_size()
                                    # V-0.0.15：开新 tab 前先记住人工正在看的咨询消息页
                                    # （window.open/new_page 会自动激活新 tab，抢走焦点）。
                                    _capture_human_tab()
                                    # 只复用空白标签页，没有就新建一个——
                                    # 绝不复用用户正在看的页面，否则会把用户页面导航走。
                                    newpage = pick_blank_or_new_page(ctx, acc=acc)
                                    if newpage is None:
                                        # V-0.0.54：浏览器刚忙 / 窗口重建时 new_page 会偶发失败。
                                        # 绝不抛异常中断守护，也绝不回退复用用户会话页；
                                        # 会话页保持不动，退避下轮再试。
                                        log(acc, "暂时无法新建抢单标签页（浏览器可能正忙），"
                                                 "会话页保持不动，下轮重试")
                                        grab_restore_fail = min(6, grab_restore_fail + 1)
                                        grab_missing_since = 0
                                    else:
                                        try:
                                            newpage.set_viewport_size({"width": vpv[0], "height": vpv[1]})
                                        except Exception:
                                            pass
                                        # V-0.0.20：新 tab 一创建就【立马】全屏最大化，不等 3s
                                        # 守护周期（用户明确要求"无论首次/后续都立马最大化"）。
                                        # set_viewport_size 刚取消最大化 → 这里立即恢复。
                                        # activate=False 不抢焦点（人工会话 tab 保持前台）。
                                        try:
                                            enforce_fullscreen_watchdog(
                                                ctx, acc, force=True, quiet=True, activate=False)
                                        except Exception:
                                            pass
                                        # 进入抢单页：Firefox 走 PC 三步流程，Chrome 直达
                                        _gp, _gf = enter_grab_view(ctx, newpage, acc, grab_url, timeout=25)
                                        if _gf is not None:
                                            # 面板恢复默认左侧吸顶+折叠（清 FOLD，强制折叠不压左侧菜单）
                                            try:
                                                _gp.evaluate(
                                                    "() => { try { ['__BJH_GRABBER_POS__','__BJH_GRABBER_POS_V2__','__BJH_GRABBER_POS_V3__','__BJH_GRABBER_POS_V4__','__BJH_GRABBER_FOLD__','__BJH_GRABBER_FOLD_V4__'].forEach(k=>localStorage.removeItem(k)); } catch(e){} }")
                                                # 账号类型同样写入新标签页，保证恢复后的播报前缀不丢
                                                _acc_type2 = str(acc.get("accountType") or "").strip()
                                                if _acc_type2:
                                                    _gp.evaluate(
                                                        "(t) => { try { localStorage.setItem('__BJH_ACCOUNT_TYPE__', t); } catch(e){} }",
                                                        _acc_type2)
                                                _gp.evaluate(TOP_PANEL_JS)
                                            except Exception:
                                                pass
                                            _gf.evaluate(js)
                                            injected_frame = _gf
                                            last_url = _gf.url
                                            page = _gp
                                            # V-0.0.12：立即把抢单专属绑定切到新 tab，
                                            # 后续守护只扫它，绝不碰人工打开的咨询消息页。
                                            grab_page_ref = _gp
                                            # 流程若另开了标签页承载抢单页，关掉临时的中台页，避免标签堆积
                                            if _gp is not newpage:
                                                try:
                                                    newpage.close()
                                                except Exception:
                                                    pass
                                            # V-0.0.13：新 tab 强制全屏铺满（新建窗口默认非最大化）
                                            # V-0.0.30：activate=False——恢复抢单不主动激活窗口
                                            enforce_fullscreen_watchdog(ctx, acc, force=True, quiet=True, activate=False)
                                            # V-0.0.30：取消"默认停留抢单页"。开新 tab 会被浏览器
                                            # 自动激活 → 用【人工真实交互标记】归位原来停留的页面，
                                            # 人工在哪个页面就停留在哪个页面，不在 tab 间来回跳转。
                                            _restore_human_tab()
                                            log(acc, f"✔ 新抢单标签页已就绪（{pg_url(_gp)[:70]}），"
                                                     "继续一轮一轮刷新抢题；人工咨询消息页保持独立，"
                                                     "可正常回复不受影响")
                                            grab_restore_fail = 0
                                        else:
                                            log(acc, "新抢单标签页未就绪，下轮重试")
                                            grab_restore_fail = min(6, grab_restore_fail + 1)
                                            try:
                                                newpage.close()
                                            except Exception:
                                                pass
                                except Exception as e:
                                    log(acc, f"恢复抢单标签页异常：{str(e)[:80]}")
                                    try:
                                        if newpage is not None:
                                            newpage.close()
                                    except Exception:
                                        pass
                except Exception:
                    pass
            close_context(ctx, acc)
            log(acc, "已停止")
    except Exception as e:
        emsg = str(e)
        low = emsg.lower()
        if ("占用" in emsg or "in use" in low or "lock" in low or "user data" in low):
            log(acc, "浏览器用户数据目录被占用，启动失败。请先退出该浏览器的全部窗口；"
                     "或在启动时加 --close-browser 让程序自动关闭占用进程。")
        elif ("has been closed" in low or "target closed" in low
              or "browser closed" in low or "crashed" in low):
            log(acc, "浏览器窗口已关闭，本账号停止。")
            log(acc, "常见原因：①手动关闭了窗口 ②同一用户数据目录被日常浏览器占用 ③安全软件拦截。")
            log(acc, "建议：完全退出该浏览器后重试，或使用 --close-browser 参数启动。")
        else:
            log(acc, f"线程异常：{emsg[:200]}")
    finally:
        clear_lock(acc)
        log(acc, "线程已结束")


def build_cfg(ns):
    cfg = {
        "enabled": True,
        "refreshMinMs": ns.interval_min,
        "refreshMaxMs": ns.interval_max,
        "autoGrab": not ns.no_grab,
        "grabScanMs": ns.scan,
        "grabDelayMs": ns.grab_delay,
        "postGrabCooldownMs": ns.cooldown,
        "sound": not ns.no_sound,
        # 抢到新单语音播报（默认开；--no-voice 可关）
        "voice": not getattr(ns, "no_voice", False),
        "redlineKeywords": REDLINE_KEYWORDS,
    }
    if ns.refresh_keywords:
        cfg["refreshKeywords"] = [x.strip() for x in ns.refresh_keywords.split(",") if x.strip()]
    if ns.grab_keywords:
        cfg["grabKeywords"] = [x.strip() for x in ns.grab_keywords.split(",") if x.strip()]
    return cfg


def choose_accounts(ns):
    if ns.all:
        return ["chrome", "firefox"]
    if ns.account:
        return [ns.account]
    print("\n请选择要运行的账号：")
    print("  1) Chrome   —— 我爱雪小宝")
    print("  2) Firefox  —— 我叫小宝嘟嘟")
    print("  3) 两个账号同时运行")
    while True:
        c = input("输入 1/2/3（回车默认 3）：").strip()
        if c == "":
            return ["chrome", "firefox"]
        if c == "1":
            return ["chrome"]
        if c == "2":
            return ["firefox"]
        if c == "3":
            return ["chrome", "firefox"]
        print("无效输入，请重新输入。")


def main():
    global CDP_PORT
    ap = argparse.ArgumentParser(description="百家号咨询抢单：双账号异步多线程一键运行")
    sel = ap.add_mutually_exclusive_group()
    sel.add_argument("--all", action="store_true", help="同时运行两个账号")
    sel.add_argument("--account", choices=["chrome", "firefox"], help="只运行指定账号")
    ap.add_argument("--chrome-exe", default="", help="Chrome 程序完整路径（如 D:\\Chrome\\chrome.exe）")
    ap.add_argument("--headless", action="store_true", help="无界面运行（首次登录不可用）")
    ap.add_argument("--cdp-port", type=int, default=CDP_PORT,
                    help=f"调试端口（默认 {CDP_PORT}）；Chrome 带此端口启动可直接接管不关闭")
    ap.add_argument("--close-browser", action="store_true",
                    help="兼容旧参数：默认已会自动关闭占用进程，无需再加")
    ap.add_argument("--no-close-browser", action="store_true",
                    help="不自动关闭已打开的浏览器（默认会关闭占用进程并接管，登录态不丢失）")
    # 刷新间隔：不显式指定时用程序默认值（面板上次填写值优先级更高，见 JS 侧合并顺序）；
    # 显式指定（--interval-min/--interval-max）则以命令行为准，避免"程序跑得比设定快"。
    ap.add_argument("--interval-min", type=int, default=None,
                    help="刷新最小间隔 ms（不填则用面板上次填写值，兜底 5000；V-0.0.32 下限放宽到 1000，填更小有封号风险）")
    ap.add_argument("--interval-max", type=int, default=None,
                    help="刷新最大间隔 ms（不填则用面板上次填写值，兜底 9000；V-0.0.32 下限放宽到 1000）")
    ap.add_argument("--scan", type=int, default=160, help="抢单扫描周期 ms（V-0.0.55 由 250 收紧）")
    ap.add_argument("--cooldown", type=int, default=600, help="抢单冷却 ms（V-0.0.55 由 1200 收紧）")
    ap.add_argument("--grab-delay", type=int, default=30, help="发现后延迟点击 ms（V-0.0.55 由 100 收紧）")
    ap.add_argument("--no-grab", action="store_true", help="只刷新不抢单")
    ap.add_argument("--no-sound", action="store_true", help="关闭提示音")
    ap.add_argument("--no-voice", action="store_true", help="关闭抢到新单的语音播报")
    ap.add_argument("--refresh-keywords", default="", help="覆盖刷新关键词，逗号分隔")
    ap.add_argument("--grab-keywords", default="", help="覆盖抢单关键词，逗号分隔")
    ns = ap.parse_args()

    # 是否显式指定了刷新间隔：显式指定时命令行优先于"面板上次填写值"
    global interval_explicit
    interval_explicit = (ns.interval_min is not None) or (ns.interval_max is not None)
    # V-0.0.7 反爬：兜底值抬到 5000~9000ms（与 JS 默认值一致），
    # 即便 localStorage 被清空也不会退回会触发封禁的高频刷新。
    if ns.interval_min is None:
        ns.interval_min = 5000
    if ns.interval_max is None:
        ns.interval_max = 9000
    if ns.interval_max < ns.interval_min:
        ns.interval_max = ns.interval_min

    CDP_PORT = ns.cdp_port

    if ns.chrome_exe:
        os.environ["BJH_CHROME_EXE"] = ns.chrome_exe

    keys = choose_accounts(ns)
    cfg = build_cfg(ns)
    # V-0.0.30：每个账号独立的停止事件。面板"退出本账号"只 set 自己那一个，
    # 不再误伤另一个账号；Ctrl+C 仍统一 set 全部。
    stop_events = {k: threading.Event() for k in keys}

    print(f"\n[{ts()}] 当前版本：V-{VERSION}")
    print(f"[{ts()}] Python 环境：{sys.executable}")
    deps = [f"验证码={'OK' if captcha_solver else '缺失'}",
            f"答题={'OK' if auto_reply else '缺失'}",
            f"红线={'OK' if redline_filter else '缺失'}"]
    print(f"[{ts()}] 依赖状态：{' | '.join(deps)}")
    print(f"[{ts()}] 准备启动：{', '.join(ACCOUNTS[k]['label'] for k in keys)}")
    print(f"[{ts()}] 按 Ctrl+C 停止全部账号。\n")

    # 启动前预检：若 Chrome 已带调试端口打开（用「预打开浏览器.bat」），
    # 直接 CDP 接管，绝不关闭用户已有窗口；否则才走原来的"关掉再启动"流程。
    ready = []
    for k in keys:
        if ACCOUNTS[k].get("browser") == "chrome" and cdp_alive():
            print(f"[{ts()}] 检测到 Chrome 调试端口 {CDP_PORT} 可用，将直接接管已打开的浏览器，"
                  f"不会关闭任何窗口或标签页。")
            ready.append(k)
        elif preflight_check(ACCOUNTS[k], not ns.no_close_browser):
            ready.append(k)
    if not ready:
        print(f"\n[{ts()}] 没有可启动的账号，程序退出。请按上方提示处理后重试。")
        return
    keys = ready

    threads = []
    for k in keys:
        t = threading.Thread(target=run_account,
                             args=(k, cfg, stop_events[k], ns.headless),
                             name=f"grabber-{k}", daemon=True)
        t.start()
        threads.append(t)

    try:
        while any(t.is_alive() for t in threads):
            time.sleep(1)
        # 所有账号线程都自然结束了（例如浏览器被关闭、登录超时、
        # 或某个账号在面板点了"退出本账号"后该线程干净退出）
        print(f"\n[{ts()}] 所有账号线程已结束，程序即将退出。若非你主动停止，请查看上方账号日志了解原因。")
    except KeyboardInterrupt:
        print(f"\n[{ts()}] 收到停止信号，正在关闭所有账号…")
        for ev in stop_events.values():
            ev.set()
        for t in threads:
            t.join(timeout=8)
        print(f"[{ts()}] 全部账号已停止。")


if __name__ == "__main__":
    main()
