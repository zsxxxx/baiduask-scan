#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
图片内容"正向"判定模块。

目标：给定一张被随机旋转的验证码原图，判定要把内容转正需要旋转多少度
（输出 CSS rotate 语义的角度：正值=顺时针）。

原理（两个信息源融合）：
  1) 梯度方向场 → 精确的主轴角 g，模 90° 模糊（建筑横竖边缘对称）。
  2) 重力/天空先验 → 在 g 给出的 4 个候选中选出正确象限，打破 90°/180° 歧义：
     正立的图"天空在上、地面在下"——上方更蓝、更亮、纹理更少。

输出：need_rotate = (k*90 - g) mod 360，k 由天空先验选定；附置信度。
"""
import cv2
import numpy as np


def _mask(h, w, frac=0.9):
    yy, xx = np.mgrid[0:h, 0:w]
    return ((xx-w/2)**2 + (yy-h/2)**2) <= ((min(h, w)/2*frac)**2)


def gradient_main_angle(img):
    """梯度场主轴角 g∈[-45,45)：使主方向归零所需的旋转量（度，模90）。"""
    h, w = img.shape[:2]
    M = _mask(h, w)
    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY).astype(np.float32)
    gx = cv2.Sobel(gray, cv2.CV_64F, 1, 0, ksize=3)
    gy = cv2.Sobel(gray, cv2.CV_64F, 0, 1, ksize=3)
    mag = np.sqrt(gx*gx + gy*gy)
    sel = M & (mag > np.percentile(mag[M], 55))
    if not sel.any():
        return 0.0
    ang = np.degrees(np.arctan2(gy[sel], gx[sel]))
    wt = mag[sel]
    grid = ((ang + 45) % 90) - 45
    best, score = 0.0, -1.0
    for gg in np.arange(-45, 45.5, 0.5):
        sh = ((grid - gg + 45) % 90) - 45
        sc = float(np.sum(wt * np.exp(-(sh**2)/(2*8**2))))
        if sc > score:
            score, best = sc, gg
    return float(best)


def _sky_score(rot, mask):
    """当前朝向下'天空在上'的得分，越大越像正立。"""
    h, w = rot.shape[:2]
    gray = cv2.cvtColor(rot, cv2.COLOR_BGR2GRAY).astype(np.float32)
    b, g, r = cv2.split(rot.astype(np.float32))
    yy = np.indices((h, w))[0]
    top = (yy < h*0.42) & mask
    bot = (yy > h*0.58) & mask
    if not top.any() or not bot.any():
        return 0.0
    blur = cv2.GaussianBlur(gray, (0, 0), max(3, int(min(h, w)*0.03)|1))
    tex = cv2.absdiff(gray, blur)
    blue = b - (r+g)/2.0
    # 多尺度平滑降噪后再取色，避免小图加噪导致纹理/颜色跳变
    bs = cv2.GaussianBlur(blue, (0, 0), max(2, int(min(h, w)*0.02)|1))
    gs = cv2.GaussianBlur(gray, (0, 0), max(2, int(min(h, w)*0.02)|1))
    ts = cv2.GaussianBlur(tex, (0, 0), max(2, int(min(h, w)*0.02)|1))
    s = 1.4*(bs[top].mean()-bs[bot].mean()) \
        + 0.06*(gs[top].mean()-gs[bot].mean()) \
        - 0.20*(ts[top].mean()-ts[bot].mean())
    return float(s)


def _rotate(img, deg):
    """按 CSS 语义旋转：deg>0 顺时针。"""
    h, w = img.shape[:2]
    M = cv2.getRotationMatrix2D((w/2, h/2), -deg, 1.0)
    return cv2.warpAffine(img, M, (w, h), borderValue=(128, 128, 128))


def detect_up_angle(img):
    """
    返回 dict:
      angle: 使内容正立需顺时针旋转的角度 [0,360)
      g: 梯度主轴角
      candidates: 4个候选角
      scores: 各候选的天空得分
      confidence: 最高分与次高分之差
    """
    h, w = img.shape[:2]
    mask = _mask(h, w)
    g = gradient_main_angle(img)
    candidates = [(k*90 - g) % 360 for k in range(4)]
    scores = {}
    for r0 in candidates:
        rot = _rotate(img, r0)
        scores[r0] = _sky_score(rot, mask)
    best = max(scores, key=scores.get)
    vals = sorted(scores.values())
    conf = vals[-1]-vals[-2] if len(vals) > 1 else 0.0
    return {
        'angle': float(best), 'g': float(g),
        'candidates': [round(c, 1) for c in candidates],
        'scores': {round(k, 1): round(v, 2) for k, v in scores.items()},
        'confidence': float(conf),
    }


if __name__ == '__main__':
    import os
    p = os.path.join(os.environ.get('TEMP', '.'), 'bjh_captcha_dump', 'source', 'source_raw.png')
    if os.path.exists(p):
        img = cv2.imread(p)
        print(detect_up_angle(img))
