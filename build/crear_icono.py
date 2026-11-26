"""Genera icono.ico: cuadrado redondeado en degradé celeste pastel con destellos amarillo pastel."""
from pathlib import Path
from PIL import Image, ImageDraw, ImageFilter

T = 512
fondo = Image.new("RGBA", (T, T))
d = ImageDraw.Draw(fondo)
a, b = (0x6F, 0xB4, 0xEA), (0xBF, 0xE4, 0xFB)   # celeste pastel
for y in range(T):
    for x in range(0, T, 4):
        t = (x + y) / (2 * T)
        c = tuple(int(a[i] + (b[i] - a[i]) * t) for i in range(3))
        d.line([(x, y), (x + 3, y)], fill=c + (255,))
mascara = Image.new("L", (T, T), 0)
ImageDraw.Draw(mascara).rounded_rectangle([16, 16, T - 16, T - 16], radius=120, fill=255)
icono = Image.new("RGBA", (T, T), (0, 0, 0, 0))
icono.paste(fondo, (0, 0), mascara)


AMARILLO = (0xFF, 0xF3, 0xC2)        # amarillo pastel
BRILLO = (0xFF, 0xFB, 0xE6)


def destello(cx, cy, r, alfa=255, color=AMARILLO):
    capa = Image.new("RGBA", (T, T), (0, 0, 0, 0))
    k = r * 0.16
    pts = [(cx, cy - r), (cx + k, cy - k), (cx + r, cy), (cx + k, cy + k),
           (cx, cy + r), (cx - k, cy + k), (cx - r, cy), (cx - k, cy - k)]
    ImageDraw.Draw(capa).polygon(pts, fill=color + (alfa,))
    return capa


sombra = destello(262, 270, 176, 90, (0x3E, 0x86, 0xC8)).filter(ImageFilter.GaussianBlur(10))   # para que resalte
icono = Image.alpha_composite(icono, sombra)
brillo = destello(256, 262, 190, 150, BRILLO).filter(ImageFilter.GaussianBlur(18))
icono = Image.alpha_composite(icono, brillo)
icono = Image.alpha_composite(icono, destello(256, 262, 170))
icono = Image.alpha_composite(icono, destello(392, 128, 44, 235))
salida = Path(__file__).resolve().parent / "icono.ico"
icono.save(salida, sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)])
icono.resize((128, 128), Image.LANCZOS).save(salida.with_suffix(".png"))
print(salida)
