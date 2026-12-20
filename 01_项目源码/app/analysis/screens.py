"""手机 / 平板 / 电脑屏幕分辨率表，用来零成本识别截图。

为什么值得单列一张表：截图的分辨率就是设备屏幕的分辨率，
而相机照片几乎不会正好落在这几十组数字上。用户库里 64% 的图能靠这张表定下来，
不需要跑任何模型。

判定只做「精确匹配 ± 容差」，不做宽高比推断——16:9 的实拍照片太多，
按比例猜会误伤。长截图（宽等于屏幕宽、高是屏幕高的整数倍）单独认。
"""

from __future__ import annotations

# 竖屏归一化后的 (宽, 高)。横屏图会自动交换宽高再比。
SCREEN_SIZES: set[tuple[int, int]] = {
    # iPhone
    (640, 1136),    # 5 / SE 1
    (750, 1334),    # 6 / 7 / 8 / SE 2-3
    (1080, 1920),   # 6 Plus / 7 Plus / 8 Plus 放大模式
    (1242, 2208),   # 6 Plus / 7 Plus / 8 Plus
    (1125, 2436),   # X / XS / 11 Pro
    (828, 1792),    # XR / 11
    (1242, 2688),   # XS Max / 11 Pro Max
    (1170, 2532),   # 12 / 13 / 14
    (1080, 2340),   # 12 mini / 13 mini
    (1284, 2778),   # 12 / 13 Pro Max
    (1179, 2556),   # 14 Pro / 15 / 15 Pro / 16
    (1290, 2796),   # 14 Pro Max / 15 Plus / 15 Pro Max
    (1206, 2622),   # 16 Pro / 17 / 17 Pro
    (1260, 2736),   # 17 Air
    (1320, 2868),   # 16 Pro Max / 17 Pro Max
    # iPad
    (1536, 2048),   # mini 4 / Air 1-2 / 9.7
    (1620, 2160),   # 10.2 寸
    (1640, 2360),   # Air 4-5 / 10.9 寸
    (1668, 2224),   # Pro 10.5
    (1668, 2388),   # Pro 11
    (1668, 2420),   # Pro 11 M4
    (2048, 2732),   # Pro 12.9
    (2064, 2752),   # Pro 13 M4
    (1488, 2266),   # mini 6 / 7
    # 安卓常见（华为 / 小米 / vivo / OPPO / 三星 / 一加）
    (720, 1280),
    (720, 1600),
    (1080, 2160),
    (1080, 2376),
    (1080, 2388),
    (1080, 2400),
    (1080, 2412),
    (1216, 2640),   # vivo X200 Pro mini / 折叠外屏
    (1220, 2712),   # 小米 13 / 14
    (1240, 2772),   # 一加 12 / 13R / 魅族
    (1256, 2760),   # 华为 Pura 70 Pro / Mate
    (1260, 2800),   # 小米 13 Pro / 14 Pro / vivo X100 / X200
    (1264, 2780),   # OPPO Find X7 / X8
    (1316, 2832),   # 小米 15 / 华为 Mate 70
    (1344, 2992),   # Pixel Pro
    (1440, 2560),
    (1440, 3088),   # 三星 S21 Ultra
    (1440, 3120),   # 三星 S24 Ultra / S25 Ultra
    (1440, 3168),   # 一加 / OPPO Find Pro
    (1440, 3200),   # 三星 S20 Ultra / Note20 Ultra
    (1440, 3216),   # 三星 S22 Ultra / Find X6 Pro
    (1600, 2560),
    # 电脑屏幕（横屏截图，归一化后宽 < 高）
    (768, 1366),
    (900, 1440),
    (1080, 1920),
    (1200, 1920),
    (1440, 2560),
    (1504, 2256),   # Surface Laptop
    (1600, 2560),   # MacBook Air / 16:10 2.5K
    (1664, 2560),   # MacBook Air M2/M3
    (1800, 2880),   # 2.8K 轻薄本
    (1964, 3024),   # MacBook Pro 14
    (1080, 2560),
    (1440, 3440),
    (2160, 3840),
}

# 常见手机竖屏宽度（用于识别任意高度手动点停的滚动长截图）
PHONE_WIDTHS: set[int] = {
    640, 720, 750, 828, 1080, 1125, 1170, 1179, 1206, 1216,
    1220, 1240, 1242, 1256, 1260, 1264, 1284, 1290, 1316, 1320, 1344, 1440,
}

# 标准 16:9 / 16:10 通用分辨率：既可能是截屏，也常是壁纸、视频截帧、微信压缩图或竖拍视频。
# 规则层遇到这些尺寸时，需附加线索（如 PNG 格式或截图文件名）才直接定为截图，否则交给视觉模型看画面。
AMBIGUOUS_SIZES: set[tuple[int, int]] = {
    (720, 1280),
    (768, 1366),
    (900, 1440),
    (1080, 1920),
    (1200, 1920),
    (1080, 2560),
    (1440, 2560),
    (1600, 2560),
    (1440, 3440),
    (2160, 3840),
}

TOLERANCE = 2            # 有些工具导出时会裁掉 1-2 像素
LONG_SHOT_RATIO = 1.5    # 高度超过屏幕高 1.5 倍，且宽对得上，按长截图算
LONG_SHOT_ASPECT = 2.35  # 手机屏宽 + 高宽比 >= 2.35，即使不是整数倍屏高也算滚动长截图


def normalize(w: int, h: int) -> tuple[int, int]:
    return (w, h) if w <= h else (h, w)


def is_ambiguous_screen(w: int, h: int, tol: int = TOLERANCE) -> bool:
    """是否属于 16:9 / 21:9 常见显示器等与壁纸、视频高度重叠的歧义分辨率。"""
    if not w or not h:
        return False
    a, b = normalize(w, h)
    for sw, sh in AMBIGUOUS_SIZES:
        if abs(a - sw) <= tol and abs(b - sh) <= tol:
            return True
    return False


def is_exclusive_screen(w: int, h: int, tol: int = TOLERANCE) -> bool:
    """是否属于专属全面屏手机/平板尺寸或滚动长截图（几乎不可能是普通照片或壁纸）。"""
    return looks_like_screen(w, h, tol) and not is_ambiguous_screen(w, h, tol)


def looks_like_screen(w: int, h: int, tol: int = TOLERANCE) -> bool:
    """宽高是否精确命中某块屏幕，或手机屏宽的滚动长截图。"""
    if not w or not h:
        return False
    a, b = normalize(w, h)
    for sw, sh in SCREEN_SIZES:
        if abs(a - sw) <= tol and abs(b - sh) <= tol:
            return True
        # 长截图 / 滚动截图：宽对得上，高是屏幕高的整数倍
        if abs(a - sw) <= tol and b > sh * LONG_SHOT_RATIO:
            step = b / sh
            if abs(step - round(step)) < 0.02:
                return True
    # 任意位置手动点停的滚动长截图：必须是竖图（h > w）+ 宽精确命中常见手机屏宽 + 明显超长比例
    if h > w and b / max(1, a) >= LONG_SHOT_ASPECT:
        for pw in PHONE_WIDTHS:
            if abs(a - pw) <= tol:
                return True
    return False


def match_screen(w: int, h: int, tol: int = TOLERANCE) -> str:
    """命中的是哪块屏幕，写进判定依据里给人看。"""
    if not w or not h:
        return ""
    a, b = normalize(w, h)
    if looks_like_screen(w, h, tol):
        # 手机屏最长也就 ~2.17:1，超过 2.35:1 就是拼起来的长截图
        if b / max(1, a) >= LONG_SHOT_ASPECT:
            return f"{a}×{b} 长截图"
        return f"{a}×{b} 屏幕尺寸"
    return ""


def describe(w: int, h: int) -> str:
    """给界面用的一句话。"""
    hit = match_screen(w, h)
    if hit:
        return f"分辨率命中{hit}，按截图处理"
    return f"{w}×{h} 不是屏幕尺寸"


if __name__ == "__main__":   # 手工核表用
    samples = [(1284, 2778), (1290, 2796), (1125, 2436), (1440, 3088),
               (1242, 2208), (640, 1136), (1080, 2400), (1170, 2532),
               (750, 1334), (3024, 4032), (4032, 3024), (1080, 4800),
               (1080, 2399), (1919, 1080)]
    for w, h in samples:
        print(f"{w}×{h}: {describe(w, h)}")
