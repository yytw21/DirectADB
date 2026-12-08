"""使用 Pillow 4x 超采样生成高颜值现代渐变圆角「无线ADB」图标 (.png + 多分辨率 .ico)。"""

from __future__ import annotations

import math
from pathlib import Path
from PIL import Image, ImageDraw, ImageFilter


def lerp_color(c1: tuple[int, int, int], c2: tuple[int, int, int], t: float) -> tuple[int, int, int]:
    return (
        int(c1[0] + (c2[0] - c1[0]) * t),
        int(c1[1] + (c2[1] - c1[1]) * t),
        int(c1[2] + (c2[2] - c1[2]) * t),
    )


def render_icon(size: int = 1024) -> Image.Image:
    # 1. 对角三色科技渐变背景（深靛蓝 -> 钴蓝 -> 翡翠青）
    grad = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    px = grad.load()
    c_start = (18, 28, 72)     # #121C48
    c_mid = (14, 116, 204)     # #0E74CC
    c_end = (16, 185, 165)     # #10B9A5

    denom = float((size - 1) * 2)
    for y in range(size):
        for x in range(size):
            t = (x + y) / denom
            if t < 0.52:
                col = lerp_color(c_start, c_mid, t / 0.52)
            else:
                col = lerp_color(c_mid, c_end, (t - 0.52) / 0.48)
            px[x, y] = (*col, 255)

    # 2. 圆角矩形遮罩（现代 Win11/macOS 比例）
    pad = int(size * 0.06)
    radius = int(size * 0.22)
    mask = Image.new("L", (size, size), 0)
    mdraw = ImageDraw.Draw(mask)
    mdraw.rounded_rectangle([pad, pad, size - pad, size - pad], radius=radius, fill=255)

    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    img.paste(grad, (0, 0), mask)

    # 3. 顶部柔和玻璃光晕
    glow = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    gdraw = ImageDraw.Draw(glow)
    gdraw.ellipse(
        [int(size * 0.05), int(-size * 0.25), int(size * 0.95), int(size * 0.50)],
        fill=(255, 255, 255, 36),
    )
    glow = glow.filter(ImageFilter.GaussianBlur(radius=int(size * 0.04)))
    img = Image.alpha_composite(img, Image.composite(glow, Image.new("RGBA", (size, size), (0, 0, 0, 0)), mask))

    # 4. 内描边微光
    border_layer = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    bdraw = ImageDraw.Draw(border_layer)
    bdraw.rounded_rectangle(
        [pad + 3, pad + 3, size - pad - 3, size - pad - 3],
        radius=radius - 2,
        outline=(255, 255, 255, 70),
        width=max(4, size // 180),
    )
    img = Image.alpha_composite(img, border_layer)

    # 5. 绘制主体：左侧偏下极简白色手机 + 右上方三层无线信号波
    fg = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(fg)

    # 手机机身阴影
    shadow = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    sdraw = ImageDraw.Draw(shadow)
    px0, py0 = int(size * 0.20), int(size * 0.30)
    px1, py1 = int(size * 0.58), int(size * 0.84)
    p_rad = int(size * 0.065)
    sdraw.rounded_rectangle([px0, py0 + 18, px1, py1 + 18], radius=p_rad, fill=(6, 16, 42, 110))
    shadow = shadow.filter(ImageFilter.GaussianBlur(radius=int(size * 0.028)))
    img = Image.alpha_composite(img, shadow)

    # 手机机身（纯白）
    draw.rounded_rectangle([px0, py0, px1, py1], radius=p_rad, fill=(255, 255, 255, 250))

    # 手机内屏（深蓝青底）
    bezel = int(size * 0.032)
    top_bezel = int(size * 0.055)
    bot_bezel = int(size * 0.065)
    sx0, sy0 = px0 + bezel, py0 + top_bezel
    sx1, sy1 = px1 - bezel, py1 - bot_bezel
    draw.rounded_rectangle([sx0, sy0, sx1, sy1], radius=int(size * 0.03), fill=(15, 32, 68, 255))

    # 手机顶部听筒 & 底部 Home 指示条
    cx_phone = (px0 + px1) // 2
    draw.rounded_rectangle(
        [cx_phone - int(size * 0.045), py0 + int(size * 0.022), cx_phone + int(size * 0.045), py0 + int(size * 0.035)],
        radius=8,
        fill=(180, 200, 225, 255),
    )
    draw.rounded_rectangle(
        [cx_phone - int(size * 0.055), py1 - int(size * 0.036), cx_phone + int(size * 0.055), py1 - int(size * 0.022)],
        radius=8,
        fill=(180, 200, 225, 255),
    )

    # 屏幕内绘制青绿色 ">_" ADB 终端调试符号
    term_color = (52, 238, 198, 255)
    stroke = max(12, int(size * 0.026))
    tx = sx0 + int((sx1 - sx0) * 0.18)
    ty = (sy0 + sy1) // 2
    arm = int(size * 0.052)
    draw.line([(tx, ty - arm), (tx + arm, ty), (tx, ty + arm)], fill=term_color, width=stroke, joint="curve")
    # 下划线 "_"
    ux0 = tx + arm + int(size * 0.03)
    ux1 = ux0 + int(size * 0.085)
    uy = ty + arm
    draw.line([(ux0, uy), (ux1, uy)], fill=(255, 255, 255, 235), width=stroke)

    # 6. 右上方发射的三层 Wi-Fi 无线电波弧线（中心在手机右上角附近）
    wx = int(size * 0.54)
    wy = int(size * 0.44)
    wave_width = max(14, int(size * 0.036))

    # 中心发射光点
    dot_r = int(size * 0.032)
    draw.ellipse([wx - dot_r, wy - dot_r, wx + dot_r, wy + dot_r], fill=(100, 255, 225, 255))

    # 三道平滑圆弧（右上 275° ~ 355°）
    radii = [int(size * 0.115), int(size * 0.205), int(size * 0.295)]
    alphas = [250, 225, 195]
    for r, alpha in zip(radii, alphas):
        bbox = [wx - r, wy - r, wx + r, wy + r]
        draw.arc(bbox, start=276, end=354, fill=(255, 255, 255, alpha), width=wave_width)
        # 圆弧两端补圆帽，视觉更精致
        for deg in (276, 354):
            rad = math.radians(deg)
            ex = wx + (r - wave_width / 2) * math.cos(rad)
            ey = wy + (r - wave_width / 2) * math.sin(rad)
            cr = wave_width / 2
            draw.ellipse([ex - cr, ey - cr, ex + cr, ey + cr], fill=(255, 255, 255, alpha))

    img = Image.alpha_composite(img, fg)
    return img


def main() -> None:
    targets = [
        Path(r"D:\DirectADB\assets"),
        Path(r"D:\AntigravityWorkspace\direct-adb\pc\assets"),
    ]
    icon_1024 = render_icon(1024)
    icon_512 = icon_1024.resize((512, 512), Image.Resampling.LANCZOS)

    for folder in targets:
        folder.mkdir(parents=True, exist_ok=True)
        png_path = folder / "wireless-adb.png"
        ico_path = folder / "wireless-adb.ico"
        icon_512.save(png_path, format="PNG")
        icon_1024.save(
            ico_path,
            format="ICO",
            sizes=[(256, 256), (128, 128), (64, 64), (48, 48), (32, 32), (16, 16)],
        )
        print(f"Generated: {ico_path}")


if __name__ == "__main__":
    main()
