#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
验证码「内容正向判定」100 遍验证脚本。

用途：客观验证 orientation.detect_up_angle 能否稳定判定图片被旋转的角度，
从而支持「先判内容方向 → 一次旋转成功」的策略。

方法（不依赖任何人工主观标注，真值数学精确）：
  1. 定义算法对原始图的输出为基准 base。
  2. 把原图施加已知旋转 a，得到"模拟验证码下发图"。
  3. 算法对该图应输出 (base - a) mod 360；偏差即为判定误差。
  4. 统计 ±3°（百度实测容差）内的成功率、误差分布、加噪鲁棒性。

运行： E:\\python.exe verify_orientation.py
"""
import os
import sys
import cv2
import numpy as np

sys.stdout.reconfigure(line_buffering=True)
from orientation import detect_up_angle, _rotate

TEMP = os.environ.get("TEMP", ".")
TOL = 3.0  # 百度旋转验证码实测容差约 ±3°
N = 100


def sample_images():
    out = []
    paths = [
        os.path.join(TEMP, "bjh_captcha_dump", "source", "source_raw.png"),
        os.path.join(TEMP, "bjh_captcha_dump", "run_once", "captcha_crop.png"),
    ]
    for p in paths:
        if os.path.exists(p):
            im = cv2.imread(p)
            if im is not None:
                out.append((os.path.basename(os.path.dirname(p)), im))
    return out


def add_noise(img, sigma, seed):
    n = np.random.RandomState(seed).normal(0, sigma, img.shape).astype(np.float32)
    return np.clip(img.astype(np.float32) + n, 0, 255).astype(np.uint8)


def trial(orig, base, rng, noise=0):
    a = rng.randint(0, 360)
    rot = _rotate(orig, a)
    if noise > 0:
        rot = add_noise(rot, noise, a)
    pred = detect_up_angle(rot)["angle"]
    expect = (base - a) % 360
    d = (pred - expect) % 360
    if d > 180:
        d = 360 - d
    return d


def main():
    samples = sample_images()
    if not samples:
        print("未找到样本图。请先运行主程序触发验证码，或用网络图片替换。")
        print(f"期望样本位置：{os.path.join(TEMP, 'bjh_captcha_dump', 'source', 'source_raw.png')}")
        return

    print("=" * 70)
    print(f"验证码内容方向判定 —— {N} 遍验证（容差 ±{TOL:.0f}°）")
    print("=" * 70)
    summary = []
    for name, orig in samples:
        base = detect_up_angle(orig)["angle"]
        rng = np.random.RandomState(2026)
        errs_clean = np.array([trial(orig, base, rng, 0) for _ in range(N)])
        errs_noisy = np.array([trial(orig, base, rng, 12) for _ in range(N)])
        c_ok = int((errs_clean <= TOL).sum())
        n_ok = int((errs_noisy <= TOL).sum())
        print(f"\n[{name}] {orig.shape[1]}x{orig.shape[0]}  基准 base={base:.0f}°")
        print(f"  干净图  容差内 {c_ok}/{N}={c_ok}%   中位误差 {np.median(errs_clean):.2f}°  P95 {np.percentile(errs_clean, 95):.2f}°")
        print(f"  加噪图  容差内 {n_ok}/{N}={n_ok}%   中位误差 {np.median(errs_noisy):.2f}°  P95 {np.percentile(errs_noisy, 95):.2f}°")
        summary.append((c_ok, n_ok))

    print("\n" + "=" * 70)
    print(f"总览：干净图平均容差内 {np.mean([s[0] for s in summary]):.0f}%  "
          f"加噪图 {np.mean([s[1] for s in summary]):.0f}%")
    print("说明：实际运行 fetch 的是服务端 350x350 原图（对应干净图场景）；")
    print("失败下一轮会重新判定方向并依次尝试次优候选角，具备收敛兜底。")


if __name__ == "__main__":
    main()
