#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
百度旋转验证码自动处理模块（v4：CSS rotate 精确定位 + 多象限重试）

经过真机实测逆向出的验证码机制：
  1. 背景图 .passMod_spin-background 的旋转由 CSS `rotate(Xdeg)` 实现，
     可直接读 style.transform 得到【精确的当前角度】，无需用图像猜。
  2. 滑块拖动距离与旋转角严格线性：rotate = 拖动px * 1.5，240px = 360°。
  3. 服务端下发的原图已经烘焙了一个随机预旋转角 θ，正确目标是 rotate = -θ (mod 360)。
  4. 原图可用页面内 fetch(src, credentials:'include') 拿到干净 350x350 图，
     用梯度方向场测出主方向 g，但 g 只有 mod90 信息。
  5. 因此 θ ∈ {g, g+90, g+180, g+270}，对应目标角 r = (k*90 - g) % 360。
     实测 k=2、k=3 均能通过，容差约 ±3°。多象限轮换重试即可稳定通过。

关键修复（相对 v3）：
  - 不再用"拖动中实时截图测角"这种在 90° 边界反复翻转的不可靠做法。
  - 每轮【重新定位】滑块/图片元素，换图后旧 locator 失效不再导致崩溃。
  - 通过判定改用 DOM class `.passMod_dialog-wrapper.passMod_show` 是否消失，
    而不是页面文字（文字在拖动过程中一直存在，无法判断通过）。
"""

import base64
import io
import os
import time

import cv2
import numpy as np

# 内容方向判定模块（v5：先判物体正向，再算拖动角）。缺失时降级到纯梯度场。
try:
    import orientation as _orientation
except Exception:
    _orientation = None

CAPTCHA_TEXTS = [
    "请完成下方验证后继续操作",
    "请完成下列验证后继续操作",
    "请完成下方验证",
    "按住滑块",
    "拖动滑块",
    "使图片转正",
    "拖动左侧滑块使图片为正",
    "请拖动滑块",
    "安全验证",
]

IMG_MARK = "data-bjh-captcha-img"
SLIDER_MARK = "data-bjh-captcha-slider"
LAST_INFO = {}

# 象限候选顺序（基于实测 k=2/k=3 命中率较高，轮换覆盖全部 4 个）
K_SEQUENCE = [2, 3, 1, 0]


def detect_captcha(page_or_frame):
    """检测页面上是否出现验证码（文字兜底 + 模态框 class 优先）。"""
    try:
        shown = page_or_frame.evaluate(
            "!!document.querySelector('.passMod_dialog-wrapper.passMod_show')")
        if shown:
            return True
    except Exception:
        pass
    try:
        body = page_or_frame.evaluate("document.body ? document.body.innerText : ''")
        for t in CAPTCHA_TEXTS:
            if t.strip() and t in body:
                return True
    except Exception:
        pass
    return False


def captcha_gone(target):
    """验证码模态框是否已消失（通过的可靠信号）。"""
    try:
        return not target.evaluate(
            "!!document.querySelector('.passMod_dialog-wrapper.passMod_show')")
    except Exception:
        return False


def read_css_rotate(target):
    """读背景图的 CSS rotate 角度（精确值），读不到返回 None。"""
    try:
        return target.evaluate(r"""() => {
          const e = document.querySelector('.passMod_spin-background');
          if (!e) return null;
          const t = e.style.transform || '';
          const m = t.match(/rotate\(([-\d.]+)deg\)/);
          if (m) return parseFloat(m[1]);
          const mm = t.match(/matrix\(([-\d.]+),\s*([-\d.]+)/);
          if (mm) return Math.atan2(parseFloat(mm[2]), parseFloat(mm[1])) * 180 / Math.PI;
          return 0;
        }""")
    except Exception:
        return None


# JS：智能定位验证卡片内的图片和滑块
LOCATE_JS = r"""() => {
  const keywords = ['请完成下方验证','请完成下列验证','按住滑块','拖动滑块','使图片转正','安全验证'];
  const clean = s => (s||'').replace(/\s+/g,' ').trim();
  const all = Array.from(document.querySelectorAll('div,section,form,body'));
  let card = null;
  for (const el of all) {
    const t = clean(el.innerText || '');
    if (!keywords.some(k => t.indexOf(k) !== -1)) continue;
    const r = el.getBoundingClientRect();
    if (r.width > 180 && r.height > 180 && r.height < 900 && r.width < 900) { card = el; }
  }
  if (!card) card = document.body;
  const imgCands = [];
  const nodes = Array.from(card.querySelectorAll('*'));
  for (const e of nodes) {
    const r = e.getBoundingClientRect();
    if (r.width < 80 || r.height < 80 || r.width > 500 || r.height > 500) continue;
    const tag = e.tagName.toLowerCase();
    const bg = (()=>{ try { return getComputedStyle(e).backgroundImage || ''; } catch(x){ return ''; } })();
    const isImg = tag === 'img' || tag === 'canvas' || bg.indexOf('url') !== -1;
    if (!isImg) continue;
    const sq = 1 - Math.abs(r.width - r.height) / Math.max(r.width, r.height);
    imgCands.push({el:e, area:r.width*r.height, sq:sq, w:r.width, h:r.height});
  }
  imgCands.sort((a,b) => (b.area*b.sq) - (a.area*a.sq));
  const img = imgCands.length ? imgCands[0].el : null;
  if (img) img.setAttribute('${IMG_MARK}', '1');
  const sliderCands = [];
  for (const e of nodes) {
    const r = e.getBoundingClientRect();
    if (r.width < 18 || r.width > 160 || r.height < 18 || r.height > 160) continue;
    if (img && (img === e || img.contains(e))) continue;
    let st; try { st = getComputedStyle(e); } catch(x){ continue; }
    const cls = (typeof e.className === 'string' ? e.className : '') + ' ' + (e.id||'');
    const kw = /slider|slide|drag|handler|btn|arrow|move|rotate|icon/i.test(cls);
    const pointer = st.cursor === 'pointer' || st.cursor === 'grab' || st.cursor === 'move';
    const radius = parseFloat(st.borderRadius||'0') || 0;
    const round = r.width > 0 && radius >= r.width*0.3;
    const belowImg = img ? (r.top > img.getBoundingClientRect().top) : true;
    if ((kw || pointer || round) && belowImg) {
      sliderCands.push({el:e, score:(kw?3:0)+(pointer?2:0)+(round?2:0), w:r.width, h:r.height,
                        top:r.top, cls:cls.slice(0,60)});
    }
  }
  sliderCands.sort((a,b) => (b.score - a.score) || (a.top - b.top));
  const slider = sliderCands.length ? sliderCands[0].el : null;
  if (slider) slider.setAttribute('${SLIDER_MARK}', '1');
  let trackW = 0;
  if (slider) {
    let p = slider.parentElement;
    for (let i=0; p && i<3; i++) {
      const pr = p.getBoundingClientRect();
      if (pr.width > trackW && pr.width < 600) trackW = pr.width;
      p = p.parentElement;
    }
  }
  return {
    found: !!img && !!slider,
    cardText: clean(card.innerText || '').slice(0,120),
    img: img ? {w:Math.round(img.getBoundingClientRect().width), h:Math.round(img.getBoundingClientRect().height)} : null,
    slider: slider ? {w:Math.round(slider.getBoundingClientRect().width), h:Math.round(slider.getBoundingClientRect().height), cls:sliderCands[0].cls} : null,
    trackW: Math.round(trackW),
    imgCandCount: imgCands.length, sliderCandCount: sliderCands.length
  };
}"""


def find_captcha_elements(target, log=print):
    """每轮重新定位图片和滑块（先清旧标记，避免换图后命中失效 locator）。"""
    try:
        target.evaluate(
            f"() => document.querySelectorAll('[{IMG_MARK}],[{SLIDER_MARK}]')"
            f".forEach(e => {{ e.removeAttribute('{IMG_MARK}'); e.removeAttribute('{SLIDER_MARK}'); }})")
    except Exception:
        pass
    try:
        js = LOCATE_JS.replace("${IMG_MARK}", IMG_MARK).replace("${SLIDER_MARK}", SLIDER_MARK)
        info = target.evaluate(js)
        log(f"验证码定位：{info}")
        global LAST_INFO
        LAST_INFO = info or {}
        if not info or not info.get("found"):
            return None, None
        img_loc = target.locator(f'[{IMG_MARK}="1"]')
        slider_loc = target.locator(f'[{SLIDER_MARK}="1"]')
        if img_loc.count() < 1 or slider_loc.count() < 1:
            return None, None
        return img_loc.first, slider_loc.first
    except Exception as e:
        log(f"验证码定位异常：{str(e)[:100]}")
        return None, None


def screenshot_to_cv(el):
    """元素截图转 OpenCV 图像（BGR）。"""
    try:
        png = el.screenshot()
        arr = np.frombuffer(png, dtype=np.uint8)
        return cv2.imdecode(arr, cv2.IMREAD_COLOR)
    except Exception:
        return None


def _gradient_main_angle(img):
    """梯度方向场测图片主方向（mod90，范围 [-45,45)）。返回使主方向归零的旋转角。"""
    if img is None:
        return None
    try:
        h, w = img.shape[:2]
        gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
        yy, xx = np.mgrid[0:h, 0:w]
        mask = ((xx - w/2)**2 + (yy - h/2)**2) <= (min(h, w)/2 * 0.85)**2
        gx = cv2.Sobel(gray, cv2.CV_64F, 1, 0, ksize=3)
        gy = cv2.Sobel(gray, cv2.CV_64F, 0, 1, ksize=3)
        mag = np.sqrt(gx*gx + gy*gy)
        sel = mask & (mag > np.percentile(mag[mask], 55) if mask.any() else mask)
        if not np.any(sel):
            sel = mask
        ang = np.degrees(np.arctan2(gy[sel], gx[sel]))
        wt = mag[sel]
        grid = ((ang + 45) % 90) - 45
        best, score = None, -1.0
        for g in range(-45, 46):
            shifted = ((grid - g + 45) % 90) - 45
            sc = float(np.sum(wt * np.exp(-(shifted**2) / (2.0 * 10.0**2))))
            if sc > score:
                score, best = sc, g
        return best
    except Exception:
        return None


def estimate_rotation_angle(img):
    """兼容旧接口：估算偏离角（供 dump/诊断使用）。"""
    return _gradient_main_angle(img)


def fetch_source_image(target):
    """页面内带凭据 fetch 服务端干净原图（350x350），返回 numpy BGR；失败 None。"""
    try:
        b64 = target.evaluate(r"""async () => {
          const img = document.querySelector('.passMod_spin-background');
          if (!img || !img.src) return null;
          try {
            const r = await fetch(img.src, {credentials: 'include'});
            const b = await r.arrayBuffer();
            const u = new Uint8Array(b);
            let s = '';
            for (let i = 0; i < u.length; i++) s += String.fromCharCode(u[i]);
            return btoa(s);
          } catch (e) { return null; }
        }""")
        if not b64:
            return None
        arr = np.frombuffer(base64.b64decode(b64), dtype=np.uint8)
        return cv2.imdecode(arr, cv2.IMREAD_COLOR)
    except Exception:
        return None


def detect_content_direction(img, log=print):
    """
    先判定图片内容的正向，再给出拖动目标角。

    返回 (primary, ordered, info):
      primary : 首选目标角（CSS rotate 度），由内容方向判定给出
      ordered : 按置信度排序的全部候选角 [首选, 次选, ...]（失败时下一轮用）
      info    : 诊断信息 dict
    """
    if img is None:
        return None, [], {}
    if _orientation is not None:
        try:
            res = _orientation.detect_up_angle(img)
            primary = res['angle']
            g = res['g']
            # 候选按天空得分降序排列（得分高的更像正立）
            cand_scores = res.get('scores', {})
            ordered = sorted(cand_scores.keys(), key=lambda a: cand_scores[a], reverse=True)
            info = dict(res)
            info['source'] = 'orientation'
            log(f"内容方向判定：需顺时针转 {primary:.0f}°，置信 {res['confidence']:.1f}，"
                f"候选={[round(a) for a in ordered]}")
            return primary, ordered, info
        except Exception as e:
            log(f"方向判定异常，降级梯度场：{str(e)[:80]}")
    # 降级：纯梯度场 g + 固定象限序列
    g = _gradient_main_angle(img)
    if g is None:
        return None, [], {}
    ordered = [(k * 90 - g) % 360 for k in K_SEQUENCE]
    return ordered[0], ordered, {'g': g, 'source': 'gradient-fallback'}


def _drag_to_angle(target, slider_el, target_rot, log):
    """把图片拖到目标 CSS 角度。返回实际读到的角度。"""
    mouse_page = target.page if hasattr(target, "page") else target
    m = mouse_page.mouse
    try:
        b = slider_el.bounding_box(timeout=2500)
    except Exception:
        return None
    if not b:
        return None
    cx, cy = b["x"] + b["width"]/2, b["y"] + b["height"]/2
    cur = read_css_rotate(target)
    cur = float(cur) if cur is not None else 0.0
    # 需要增加的角度（顺时针），换算像素（1.5°/px）
    delta = (target_rot - cur) % 360
    px = delta / 1.5
    steps = max(5, min(70, int(px/6)))
    m.move(cx, cy)
    m.down()
    m.move(cx + px, cy, steps=steps)
    m.up()
    time.sleep(0.25)
    return read_css_rotate(target)


def solve_rotation_captcha(page_or_frame, log=print, max_attempts=8, dump_dir=None):
    """
    自动处理旋转验证码。返回 True/False。

    v5 策略（先判内容方向，再一次旋转；失败下一轮）：
      每轮：重新定位元素 → fetch 服务端原图 → 判定内容正向得到唯一目标角 →
      一次拖到该角 → 松手判定。若未通过（图已更新），下一轮重新判定方向并
      改用次优候选角重试，直至通过。
    """
    if not detect_captcha(page_or_frame):
        return False

    mouse_page = (page_or_frame.page if hasattr(page_or_frame, "page") else page_or_frame)
    if not hasattr(mouse_page, "mouse"):
        log("无法获取鼠标操作对象（frame 无所属 page）")
        return False

    # 轮次间在【同一批候选】内推进；一旦检测到换图（原图变了）则重置判定
    last_img_hash = None
    candidate_idx = 0
    ordered = []

    for attempt in range(max_attempts):
        if captcha_gone(page_or_frame):
            log("验证码已通过")
            return True

        img_el, slider_el = find_captcha_elements(page_or_frame, log=lambda m: None)
        if img_el is None or slider_el is None:
            log(f"第{attempt+1}轮：滑块未定位，等待换图")
            if captcha_gone(page_or_frame):
                return True
            time.sleep(1.0)
            continue

        # 取服务端原图（干净），判内容方向
        src = fetch_source_image(page_or_frame)
        use_img = src if src is not None else screenshot_to_cv(img_el)
        if use_img is None:
            log(f"第{attempt+1}轮：取图失败，重试")
            time.sleep(0.8)
            continue

        img_hash = hash(use_img.tobytes())
        if img_hash != last_img_hash:
            # 新图（首次或已换图）→ 重新判定内容正向，候选重置
            primary, ordered, info = detect_content_direction(use_img, log)
            if primary is None:
                log(f"第{attempt+1}轮：方向判定失败，重试")
                time.sleep(0.8)
                continue
            candidate_idx = 0
            last_img_hash = img_hash
            if attempt == 0 and dump_dir:
                os.makedirs(dump_dir, exist_ok=True)
                cv2.imwrite(os.path.join(dump_dir, "captcha_crop.png"), use_img)
            log(f"第{attempt+1}轮：新图，内容判定首选 {primary:.0f}°（共{len(ordered)}个候选）")
        elif not ordered:
            log(f"第{attempt+1}轮：同图但无候选，跳过")
            continue

        # 本轮目标角：优先用判定首选；失败后顺次用次优候选
        if candidate_idx >= len(ordered):
            # 候选用完仍是同图，说明可能判定整体偏移，强制重新判定一次
            primary, ordered, info = detect_content_direction(use_img, log)
            candidate_idx = 0
            if not ordered:
                continue
        target_rot = ordered[candidate_idx]

        # 拖动前二次确认：验证码可能在上一步取图/判定期间已通过或已换图，
        # 此时旧的 slider locator 会失效，导致 bounding_box 超时。
        if captcha_gone(page_or_frame):
            log("拖动前检测到验证码已通过 ✅")
            return True
        # 重新定位滑块，避免使用取图阶段留下的旧 locator
        try:
            _fresh_img, slider_el = find_captcha_elements(page_or_frame, log=lambda m: None)
        except Exception:
            _fresh_img, slider_el = None, None
        if slider_el is None:
            log(f"第{attempt+1}轮：拖动前滑块已消失，下轮重新定位")
            continue

        try:
            actual = _drag_to_angle(page_or_frame, slider_el, target_rot, log)
        except Exception as e:
            log(f"第{attempt+1}轮拖动异常：{str(e)[:80]}")
            continue
        if actual is None:
            log(f"第{attempt+1}轮：滑块定位超时，下轮重试")
            continue

        time.sleep(1.5)
        if captcha_gone(page_or_frame):
            log(f"第{attempt+1}轮通过 ✅  目标={target_rot:.0f}° 实际={actual}° 候选#{candidate_idx}")
            return True

        # 未通过：判断是换图还是同图
        new_src = fetch_source_image(page_or_frame)
        use_new = new_src if new_src is not None else screenshot_to_cv(img_el)
        new_hash = hash(use_new.tobytes()) if use_new is not None else None
        if new_hash == img_hash:
            # 同图未过 → 下一轮试下一个候选角
            candidate_idx += 1
            log(f"第{attempt+1}轮未过：目标={target_rot:.0f}° 实际={actual}°，同图换下一候选")
        else:
            # 已换图 → 下一轮重新判定方向
            log(f"第{attempt+1}轮未过：目标={target_rot:.0f}° 实际={actual}°，图已更新，下轮重新判方向")

    log("多次尝试仍未通过，需人工处理")
    if dump_dir:
        dump_captcha(page_or_frame, dump_dir)
    return False


def dump_captcha(page_or_frame, dump_dir):
    """保存验证码页面截图和 DOM，便于继续适配。"""
    try:
        os.makedirs(dump_dir, exist_ok=True)
        page_or_frame.screenshot(path=os.path.join(dump_dir, "captcha_page.png"))
        html = page_or_frame.content()
        with open(os.path.join(dump_dir, "captcha_page.html"), "w", encoding="utf-8") as f:
            f.write(html)
    except Exception:
        pass


if __name__ == "__main__":
    print("这是验证码处理模块，由 baijiahao-grabber.py 调用。")
