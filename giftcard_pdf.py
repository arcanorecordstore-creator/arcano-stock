"""PDF de una gift card de Arcano (v6.72): una hoja horizontal con la marca, el monto,
a nombre de quien es, de parte de quien y el codigo para usar en la web.
Devuelve los bytes del PDF (se adjunta al mail o se descarga desde el admin)."""
import io

from reportlab.lib.pagesizes import landscape, A5
from reportlab.pdfgen import canvas

import marca_pdf as MARCA


def _pesos(valor):
    return "$ " + "{:,.0f}".format(float(valor or 0)).replace(",", ".")


def _texto_ajustado(c, texto, fuente, tam_max, ancho_max, tam_min=9):
    """Achica la letra hasta que el texto entre en el ancho."""
    tam = tam_max
    while tam > tam_min and c.stringWidth(texto, fuente, tam) > ancho_max:
        tam -= 1
    return tam


def generar_pdf(gc, sitio="arcanorecordstore.com"):
    """gc: GiftCard (o cualquier objeto con codigo, monto_inicial, para_nombre, de_parte)."""
    buf = io.BytesIO()
    w, h = landscape(A5)                     # 595 x 420 pt
    c = canvas.Canvas(buf, pagesize=(w, h))
    c.setTitle(f"Gift card Arcano {gc.codigo}")

    # Fondo marron de la marca + banda beige abajo
    c.setFillColor(MARCA.MARRON)
    c.rect(0, 0, w, h, stroke=0, fill=1)
    c.setFillColor(MARCA.BEIGE)
    c.rect(0, 0, w, 64, stroke=0, fill=1)

    m = 40
    # Logo (version para fondo oscuro)
    logo = MARCA.logo_path(sobre_oscuro=True)
    if logo:
        lw, lh = MARCA.logo_size(130)
        c.drawImage(logo, m, h - m - lh, width=lw, height=lh, mask="auto")
    # Rotulo
    c.setFillColor(MARCA.BEIGE)
    c.setFont(MARCA.FONT_M, 10)
    c.drawRightString(w - m, h - m - 14, "GIFT CARD")

    # Monto
    c.setFillColor(MARCA.CREMA)
    monto = _pesos(gc.monto_inicial)
    tam = _texto_ajustado(c, monto, MARCA.FONT_B, 64, w - 2 * m)
    c.setFont(MARCA.FONT_B, tam)
    c.drawString(m, h / 2 + 8, monto)

    # Para / de parte de
    y = h / 2 - 22
    if gc.para_nombre:
        c.setFont(MARCA.FONT, 10)
        c.setFillColor(MARCA.BEIGE)
        c.drawString(m, y, "PARA")
        c.setFont(MARCA.FONT_M, 16)
        c.setFillColor(MARCA.CREMA)
        t = gc.para_nombre[:60]
        c.setFont(MARCA.FONT_M, _texto_ajustado(c, t, MARCA.FONT_M, 16, w / 2 - m))
        c.drawString(m + 44, y, t)
        y -= 26
    if gc.de_parte:
        c.setFont(MARCA.FONT, 10)
        c.setFillColor(MARCA.BEIGE)
        c.drawString(m, y, "DE")
        t = gc.de_parte[:60]
        c.setFillColor(MARCA.CREMA)
        c.setFont(MARCA.FONT_M, _texto_ajustado(c, t, MARCA.FONT_M, 13, w / 2 - m))
        c.drawString(m + 44, y, t)

    # Codigo (a la derecha, grande)
    c.setFillColor(MARCA.BEIGE)
    c.setFont(MARCA.FONT, 10)
    c.drawRightString(w - m, h / 2 - 22, "CÓDIGO")
    c.setFillColor(MARCA.CREMA)
    c.setFont(MARCA.FONT_B, 22)
    c.drawRightString(w - m, h / 2 - 48, gc.codigo)

    # Banda: como se usa
    c.setFillColor(MARCA.MARRON)
    c.setFont(MARCA.FONT_M, 10)
    c.drawString(m, 38, f"Elegí tus discos en {sitio} y escribí el código al pagar.")
    c.setFont(MARCA.FONT, 9)
    c.drawString(m, 22, "No vence. Si sobra saldo, queda en el mismo código para la próxima compra.")

    c.showPage()
    c.save()
    return buf.getvalue()
