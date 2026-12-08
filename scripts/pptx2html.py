"""Convierte una presentación de Canva (exportada a PPTX y a PDF) en una presentación HTML fiel.

Uso:
    python3 scripts/pptx2html.py <archivo.pptx> <dir_salida> --pdf <archivo.pdf> [--slides 1-48] [--title "..."]

Cada diapositiva se reconstruye elemento por elemento: formas como SVG y texto como HTML
con las fuentes que Canva incrusta en el PPTX, respetando posición y orden de capas.

La exportación a PPTX de Canva pierde información, así que se usa el PDF del mismo diseño
para completarla:
  - los conectores en codo salen en el PPTX con un trazado genérico (en "Z") que no es el
    real: se toma la geometría del PDF;
  - algunos efectos (p.ej. el fondo de color detrás de un texto) no salen en el PPTX: se
    toman del PDF los rellenos cuyo color no aparece en ninguna forma de la diapositiva.

Requiere: Pillow, y `pdftocairo` / `pdfinfo` (poppler) en el PATH.
"""
import argparse
import copy
import html
import io
import math
import os
import posixpath
import re
import shutil
import struct
import subprocess
import tempfile
import zipfile
import xml.etree.ElementTree as ET

from PIL import Image

NS = {
    "p": "http://schemas.openxmlformats.org/presentationml/2006/main",
    "a": "http://schemas.openxmlformats.org/drawingml/2006/main",
    "r": "http://schemas.openxmlformats.org/officeDocument/2006/relationships",
}
RID = "{%s}id" % NS["r"]
REMBED = "{%s}embed" % NS["r"]
SVGNS = "{http://www.w3.org/2000/svg}"
EMU_PX = 9525  # 96 dpi
PT_PX = 4 / 3


def q(tag):
    pre, name = tag.split(":")
    return "{%s}%s" % (NS[pre], name)


def px(v):
    return float(v) / EMU_PX


def f2(v):
    s = "%.2f" % v
    return s.rstrip("0").rstrip(".") if "." in s else s


def slug(name):
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")


# ---------------------------------------------------------------------------
# PDF: trazos y rellenos de una página (vía pdftocairo -svg)
# ---------------------------------------------------------------------------

def _mat(t):
    """Compone los matrix(...) de un atributo transform (pdftocairo solo emite matrix)."""
    m = (1, 0, 0, 1, 0, 0)
    for args in re.findall(r"matrix\(([^)]*)\)", t or ""):
        m = _mul(m, [float(v) for v in re.split(r"[ ,]+", args.strip())])
    return m


def _mul(m, n):
    a, b, c, d, e, f = m
    A, B, C, D, E, F = n
    return (a * A + c * B, b * A + d * B, a * C + c * D, b * C + d * D, a * E + c * F + e, b * E + d * F + f)


def _app(m, x, y):
    return (m[0] * x + m[2] * y + m[4], m[1] * x + m[3] * y + m[5])


def _hex(rgb):
    v = [float(x.strip().rstrip("%")) for x in rgb[4:-1].split(",")]
    return "#%02X%02X%02X" % tuple(round(x * 2.55) for x in v)


class PdfPage:
    KEEP = ("d", "fill", "fill-rule", "fill-opacity", "stroke", "stroke-width", "stroke-linecap",
            "stroke-linejoin", "stroke-opacity", "stroke-miterlimit", "stroke-dasharray", "stroke-dashoffset")

    def __init__(self, svg_path, fill_colors, scale, prefix):
        root = ET.parse(svg_path).getroot()
        self.k = scale  # pt -> px
        self.vb = root.get("viewBox")
        self.prefix = prefix  # los id de clipPath tienen que ser únicos en todo el HTML
        self.clips = {c.get("id"): c for c in root.iter(SVGNS + "clipPath")}
        flat = []

        def walk(el, m, clips):
            for ch in el:
                tag = ch.tag.replace(SVGNS, "")
                if tag == "defs":
                    continue
                mm = _mul(m, _mat(ch.get("transform")))
                cp = re.match(r"url\(#([^)]+)\)", ch.get("clip-path") or "")
                # Canva dibuja los bordes "hacia adentro": trazo del doble de ancho recortado
                # por la forma. Sin el clip, el borde sale el doble de grueso.
                cl = clips + [(cp.group(1), mm)] if cp and cp.group(1) in self.clips else clips
                if tag == "g":
                    walk(ch, mm, cl)
                elif tag == "path":
                    flat.append((ch, mm, cl))

        walk(root, (1, 0, 0, 1, 0, 0), [])

        # Grupos: cuerpo de línea (trazo, o contorno relleno si la línea es punteada)
        # seguido opcionalmente de su punta de flecha (relleno con stroke del mismo color).
        self.groups = []
        i = 0
        while i < len(flat):
            el, m, cl = flat[i]
            fill, stroke = el.get("fill", "black"), el.get("stroke", "none")
            if not (fill.startswith("rgb") or stroke.startswith("rgb")):
                i += 1
                continue
            g = dict(kind="stroke" if fill == "none" else "fill",
                     color=_hex(stroke if fill == "none" else fill), arrow=None, used=False)
            parts = [self.ser(el, m, cl)]
            bb = self.bbox(el, m)
            arrow_like = fill.startswith("rgb") and fill == stroke
            if (g["kind"] == "stroke" or not arrow_like) and i + 1 < len(flat):
                nx, nm, ncl = flat[i + 1]
                col = stroke if fill == "none" else fill
                if nx.get("fill") == col and nx.get("stroke") == col:
                    parts.append(self.ser(nx, nm, ncl))
                    g["arrow_svg"] = parts[-1]
                    ab = self.bbox(nx, nm)
                    g["arrow"] = ((ab[0] + ab[2]) / 2, (ab[1] + ab[3]) / 2)
                    bb = (min(bb[0], ab[0]), min(bb[1], ab[1]), max(bb[2], ab[2]), max(bb[3], ab[3]))
                    i += 1
            if g["kind"] == "stroke":
                st = re.match(r"\s*M\s*([-\d.]+)[ ,]+([-\d.]+)", el.get("d"))
                x, y = _app(m, float(st.group(1)), float(st.group(2)))
                g["start"] = (x * scale, y * scale)
            g["svg"], g["bbox"] = "".join(parts), bb
            g["extra"] = g["kind"] == "fill" and g["color"] not in fill_colors
            self.groups.append(g)
            i += 1

    def bbox(self, el, m):
        nums = [float(v) for v in re.findall(r"-?\d+(?:\.\d+)?(?:e-?\d+)?", el.get("d"))]
        pts = [_app(m, nums[j], nums[j + 1]) for j in range(0, len(nums) - 1, 2)]
        xs, ys = [p[0] * self.k for p in pts], [p[1] * self.k for p in pts]
        return (min(xs), min(ys), max(xs), max(ys))

    @staticmethod
    def _m(m):
        return "matrix(%s)" % ",".join("%.6g" % v for v in m)

    def ser(self, el, m, clips=()):
        attrs = " ".join('%s="%s"' % (k, html.escape(el.get(k))) for k in self.KEEP if el.get(k) is not None)
        out = '<path transform="%s" %s/>' % (self._m(m), attrs)
        for cid, cm in reversed(clips):
            # el clip va en un <g> sin transform, con su contenido llevado a coordenadas de página
            kids = []
            for c in self.clips[cid]:
                tag = c.tag.replace(SVGNS, "")
                a = {k: v for k, v in c.attrib.items() if k not in ("transform", "id")}
                a["transform"] = self._m(_mul(cm, _mat(c.get("transform"))))
                kids.append("<%s %s/>" % (tag, " ".join('%s="%s"' % (k, html.escape(v)) for k, v in a.items())))
            self.nclip = getattr(self, "nclip", 0) + 1
            uid = "%s-c%d" % (self.prefix, self.nclip)
            out = '<clipPath id="%s">%s</clipPath><g clip-path="url(#%s)">%s</g>' % (uid, "".join(kids), uid, out)
        return out

    def wrap(self, inner):
        return '<svg class="pv" viewBox="%s" preserveAspectRatio="none">%s</svg>' % (self.vb, inner)

    def match(self, color, start, end, has_tail, tol=25):
        """Trazo del PDF que corresponde a una línea del PPTX: por la punta de flecha si
        tiene, si no por el punto de inicio."""
        best, bd = None, tol
        for g in self.groups:
            if g["used"] or g["color"] != color:
                continue
            if has_tail and g["arrow"]:
                d = math.hypot(g["arrow"][0] - end[0], g["arrow"][1] - end[1])
            elif not has_tail and g["kind"] == "stroke" and not g["arrow"]:
                d = math.hypot(g["start"][0] - start[0], g["start"][1] - start[1])
            else:
                continue
            if d < bd:
                best, bd = g, d
        if best is not None:
            best["used"] = True
        return best

    def extras_before(self, box):
        X, Y, W, H = box
        out = []
        for g in self.groups:
            if g["used"] or not g["extra"]:
                continue
            x0, y0, x1, y1 = g["bbox"]
            if x0 < X + W and x1 > X and y0 < Y + H and y1 > Y:
                out.append(self.wrap(g["svg"]))
                g["used"] = True
        return out

    def rest(self):
        out = [self.wrap(g["svg"]) for g in self.groups if g["extra"] and not g["used"]]
        for g in self.groups:
            if g["extra"]:
                g["used"] = True
        return out

    def unmatched_lines(self):
        return sum(1 for g in self.groups if not g["used"] and (g["kind"] == "stroke" or g["arrow"]))


def pdf_lines(pdf, page, scale):
    """Líneas de texto de una página del PDF (pdftotext -bbox-layout): [(bbox_px, [palabras])]."""
    out = subprocess.run(["pdftotext", "-f", str(page), "-l", str(page), "-bbox-layout", pdf, "-"],
                         capture_output=True, text=True).stdout
    lines = []
    for m in re.finditer(r'<line xMin="([\d.]+)" yMin="([\d.]+)" xMax="([\d.]+)" yMax="([\d.]+)">(.*?)</line>',
                         out, re.S):
        words = [html.unescape(w) for w in re.findall(r"<word[^>]*>(.*?)</word>", m.group(5))]
        box = tuple(float(v) * scale for v in m.groups()[:4])
        lines.append((box, words))
    return lines


def _norm(w):
    return re.sub(r"[^\w]", "", w.lower())


# ---------------------------------------------------------------------------
# PPTX
# ---------------------------------------------------------------------------

class Converter:
    def __init__(self, pptx, out):
        self.z = zipfile.ZipFile(pptx)
        self.out = out
        self.uid = 0
        self.media = {}  # zip path -> published name
        self.pdf = None
        self.pdf_scale = 1
        self.dry = False
        self.matched = {}
        self.unmatched = 0
        self.lines = None
        os.makedirs(os.path.join(out, "img"), exist_ok=True)
        os.makedirs(os.path.join(out, "fonts"), exist_ok=True)

    # ---------- zip ----------
    def xml(self, path):
        return ET.fromstring(self.z.read(path))

    def rels(self, path):
        d, b = posixpath.split(path)
        rp = posixpath.join(d, "_rels", b + ".rels")
        out = {}
        if rp in self.z.namelist():
            for r in ET.fromstring(self.z.read(rp)):
                out[r.get("Id")] = posixpath.normpath(posixpath.join(d, r.get("Target")))
        return out

    # ---------- fuentes ----------
    def fonts(self):
        pres = self.xml("ppt/presentation.xml")
        rels = self.rels("ppt/presentation.xml")
        css = []
        for ef in pres.iter(q("p:embeddedFont")):
            face = ef.find(q("p:font")).get("typeface")
            for kind in ("regular", "bold", "italic", "boldItalic"):
                e = ef.find(q("p:" + kind))
                if e is None:
                    continue
                data = self.z.read(rels[e.get(RID)])
                eot_size, fd_size, _ver, flags = struct.unpack("<IIII", data[:16])
                assert flags == 0, "EOT comprimido/ofuscado no soportado"
                ttf = data[eot_size - fd_size:eot_size]
                fn = slug(face) + ("" if kind == "regular" else "-" + kind.lower()) + ".ttf"
                with open(os.path.join(self.out, "fonts", fn), "wb") as fh:
                    fh.write(ttf)
                weight = "bold" if "old" in kind else "normal"
                style = "italic" if "talic" in kind else "normal"
                css.append(
                    "@font-face{font-family:'%s';src:url('fonts/%s') format('truetype');"
                    "font-weight:%s;font-style:%s;font-display:block}" % (face, fn, weight, style)
                )
        return "\n".join(css)

    # ---------- imágenes ----------
    def image(self, zpath):
        if zpath in self.media:
            return self.media[zpath]
        data = self.z.read(zpath)
        base, ext = posixpath.splitext(posixpath.basename(zpath))
        name = base + ext
        if ext == ".png" and len(data) > 500_000:
            im = Image.open(io.BytesIO(data))
            opaque = im.mode not in ("RGBA", "LA") or im.getchannel("A").getextrema()[0] == 255
            if opaque:  # fotos: JPEG pesa ~10x menos sin pérdida visible
                name = base + ".jpg"
                im.convert("RGB").save(os.path.join(self.out, "img", name), quality=90, optimize=True)
                self.media[zpath] = "img/" + name
                return self.media[zpath]
        with open(os.path.join(self.out, "img", name), "wb") as fh:
            fh.write(data)
        self.media[zpath] = "img/" + name
        return self.media[zpath]

    # ---------- colores / rellenos ----------
    @staticmethod
    def color(el):
        c = el.find(q("a:srgbClr"))
        if c is None:
            return None, 1
        a = c.find(q("a:alpha"))
        return "#" + c.get("val"), (int(a.get("val")) / 100000 if a is not None else 1)

    def fill(self, sppr, defs, rels, w, h, clip_d):
        """(atributos de fill, elementos extra) para el SVG de la forma."""
        sf = sppr.find(q("a:solidFill"))
        gf = sppr.find(q("a:gradFill"))
        bf = sppr.find(q("a:blipFill"))
        if sf is not None:
            c, a = self.color(sf)
            return 'fill="%s"%s' % (c, ' fill-opacity="%s"' % f2(a) if a < 1 else ""), ""
        if gf is not None:
            self.uid += 1
            gid = "g%d" % self.uid
            lin = gf.find(q("a:lin"))
            ang = int(lin.get("ang", "0")) / 60000 if lin is not None else 0
            rad = math.radians(ang)
            x1, y1 = 0.5 - math.cos(rad) / 2, 0.5 - math.sin(rad) / 2
            x2, y2 = 0.5 + math.cos(rad) / 2, 0.5 + math.sin(rad) / 2
            stops = []
            for gs in gf.iter(q("a:gs")):
                c, a = self.color(gs)
                stops.append('<stop offset="%s" stop-color="%s"%s/>' % (
                    f2(int(gs.get("pos")) / 100000), c, ' stop-opacity="%s"' % f2(a) if a < 1 else ""))
            defs.append('<linearGradient id="%s" x1="%s" y1="%s" x2="%s" y2="%s">%s</linearGradient>'
                        % (gid, f2(x1), f2(y1), f2(x2), f2(y2), "".join(stops)))
            return 'fill="url(#%s)"' % gid, ""
        if bf is not None:
            href = self.image(rels[bf.find(q("a:blip")).get(REMBED)])
            fr = bf.find(".//" + q("a:fillRect"))
            l = t = r = b = 0
            if fr is not None:
                l, t, r, b = (int(fr.get(k, "0")) / 100000 for k in "ltrb")
            src = bf.find(q("a:srcRect"))
            ix, iy, iw, ih = l * w, t * h, w * (1 - l - r), h * (1 - t - b)
            if src is not None:  # recorte de la imagen fuente: se agranda y se desplaza
                sl, st_, sr, sb = (int(src.get(k, "0")) / 100000 for k in "ltrb")
                fw, fh_ = iw / (1 - sl - sr), ih / (1 - st_ - sb)
                ix, iy, iw, ih = ix - sl * fw, iy - st_ * fh_, fw, fh_
            self.uid += 1
            cid = "c%d" % self.uid
            defs.append('<clipPath id="%s"><path d="%s"/></clipPath>' % (cid, clip_d))
            img = ('<image href="%s" x="%s" y="%s" width="%s" height="%s" preserveAspectRatio="none" '
                   'clip-path="url(#%s)"/>' % (href, f2(ix), f2(iy), f2(iw), f2(ih), cid))
            return 'fill="none"', img
        return 'fill="none"', ""

    # ---------- geometría ----------
    @staticmethod
    def geometry(sppr, w, h):
        """Subpaths: (segmentos, ¿rellena?, ¿traza?). Segmento: ('M',p) ('L',p) ('C',p1,p2,p3) ('Z',)."""
        cg = sppr.find(q("a:custGeom"))
        if cg is not None:
            paths = []
            for path in cg.iter(q("a:path")):
                pw = float(path.get("w") or 0) / EMU_PX
                ph = float(path.get("h") or 0) / EMU_PX
                sx = w / pw if pw else 1
                sy = h / ph if ph else 1

                def pt(e):
                    return (px(e.get("x")) * sx, px(e.get("y")) * sy)

                segs = []
                for cmd in path:
                    tag = cmd.tag.split("}")[1]
                    pts = [pt(e) for e in cmd.findall(q("a:pt"))]
                    if tag == "moveTo":
                        segs.append(("M", pts[0]))
                    elif tag == "lnTo":
                        segs.append(("L", pts[0]))
                    elif tag == "cubicBezTo":
                        segs.append(("C",) + tuple(pts))
                    elif tag == "quadBezTo":
                        segs.append(("Q",) + tuple(pts))
                    elif tag == "close":
                        segs.append(("Z",))
                    else:
                        raise ValueError("comando de path no soportado: " + tag)
                if segs:
                    paths.append((segs, path.get("fill") != "none", path.get("stroke") not in ("false", "0")))
            return paths
        pg = sppr.find(q("a:prstGeom"))
        prst = pg.get("prst") if pg is not None else "rect"
        if prst == "line":
            return [([("M", (0, 0)), ("L", (w, h))], False, True)]
        if prst == "rect":
            return [([("M", (0, 0)), ("L", (w, 0)), ("L", (w, h)), ("L", (0, h)), ("Z",)], True, True)]
        if prst == "ellipse":
            k = 0.5523
            rx, ry = w / 2, h / 2
            return [([("M", (w, ry)),
                      ("C", (w, ry + k * ry), (rx + k * rx, h), (rx, h)),
                      ("C", (rx - k * rx, h), (0, ry + k * ry), (0, ry)),
                      ("C", (0, ry - k * ry), (rx - k * rx, 0), (rx, 0)),
                      ("C", (rx + k * rx, 0), (w, ry - k * ry), (w, ry)), ("Z",)], True, True)]
        raise ValueError("geometría preset no soportada: " + prst)

    @staticmethod
    def d(segs):
        out = []
        for s in segs:
            if s[0] == "Z":
                out.append("Z")
            else:
                out.append(s[0] + " ".join("%s,%s" % (f2(x), f2(y)) for x, y in s[1:]))
        return "".join(out)

    @staticmethod
    def place(p, W, H, rot, flipH, flipV):
        """Punto local de la forma -> coordenadas de su caja, aplicando flip y rotación."""
        x, y = p
        if flipH:
            x = W - x
        if flipV:
            y = H - y
        if rot:
            r_ = math.radians(rot)
            dx, dy = x - W / 2, y - H / 2
            x, y = W / 2 + dx * math.cos(r_) - dy * math.sin(r_), H / 2 + dx * math.sin(r_) + dy * math.cos(r_)
        return x, y

    # ---------- formas ----------
    def shape(self, sp, rels, xf, items):
        sppr = sp.find(q("p:spPr"))
        x = sppr.find(q("a:xfrm"))
        if x is None or x.find(q("a:off")) is None:
            return
        off, ext = x.find(q("a:off")), x.find(q("a:ext"))
        ox_, oy_, cw_, ch_ = int(off.get("x")), int(off.get("y")), int(ext.get("cx")), int(ext.get("cy"))
        chy = getattr(xf, "chy", None)
        is_tx = sp.find(q("p:txBody")) is not None and sppr.find(q("a:custGeom")) is None
        if is_tx and chy is not None and oy_ < chy:
            # Canva exporta el corrimiento negativo del cuadro de texto en EMU absolutos,
            # aunque esté dentro de un grupo escalado: no hay que escalarlo.
            X, Y, W, H = xf(ox_, chy, cw_, oy_ + ch_ - chy)
            Y -= px(chy - oy_)
            H += px(chy - oy_)
        else:
            X, Y, W, H = xf(ox_, oy_, cw_, ch_)
        rot = int(x.get("rot", "0") or 0) / 60000
        flipH = x.get("flipH") in ("1", "true")
        flipV = x.get("flipV") in ("1", "true")

        paths = self.geometry(sppr, W, H)
        pdf_svg = ""
        ln = sppr.find(q("a:ln"))
        if self.pdf is not None and ln is not None and ln.find(q("a:solidFill")) is not None and paths:
            if self.dry:
                segs = paths[0][0]
                (sx, sy) = self.place(segs[0][1], W, H, rot, flipH, flipV)
                (ex, ey) = self.place([sg for sg in segs if sg[0] != "Z"][-1][-1], W, H, rot, flipH, flipV)
                for c, r, fh, fv in reversed(getattr(xf, "rots", [])):
                    pts = []
                    for (x_, y_) in ((X + sx, Y + sy), (X + ex, Y + ey)):
                        dx, dy = x_ - c[0], y_ - c[1]
                        dx, dy = (-dx if fh else dx), (-dy if fv else dy)
                        a_ = math.radians(r)
                        pts.append((c[0] + dx * math.cos(a_) - dy * math.sin(a_) - X,
                                    c[1] + dx * math.sin(a_) + dy * math.cos(a_) - Y))
                    (sx, sy), (ex, ey) = pts
                color, _ = self.color(ln.find(q("a:solidFill")))
                tail = ln.find(q("a:tailEnd"))
                has_tail = tail is not None and tail.get("type", "none") != "none"
                g = self.pdf.match(color.upper(), (X + sx, Y + sy), (X + ex, Y + ey), has_tail)
                if g is not None:
                    if g["kind"] == "fill":
                        # línea punteada: el PDF la trae como un contorno por guion (muy pesado);
                        # se dibuja con la geometría del PPTX y el patrón de Canva, y la punta del PDF
                        self.matched[id(sp)] = ("dash", self.pdf.wrap(g.get("arrow_svg", "")))
                    else:
                        self.matched[id(sp)] = ("full", self.pdf.wrap(g["svg"]))
            elif id(sp) in self.matched:
                kind, pdf_svg = self.matched[id(sp)]
                sppr = copy.deepcopy(sppr)
                if kind == "full":
                    sppr.remove(sppr.find(q("a:ln")))
                else:
                    sppr.find(q("a:ln")).set("canva", "1")
        if self.dry:
            return

        tr = []
        if rot:
            tr.append("rotate(%sdeg)" % f2(rot))
        if flipH:
            tr.append("scaleX(-1)")
        if flipV:
            tr.append("scaleY(-1)")
        style = "left:%spx;top:%spx;width:%spx;height:%spx" % (f2(X), f2(Y), f2(W), f2(H))
        if tr:
            style += ";transform:" + " ".join(tr)

        svg = self.svg(sppr, rels, W, H, paths)
        tx = sp.find(q("p:txBody"))
        text = self.textbody(tx, self.breaks(tx, (X, Y, W, H))) if tx is not None else ""
        if text and self.pdf is not None:
            items.extend(self.pdf.extras_before((X, Y, W, H)))
        if svg or text:
            items.append('<div class="el" style="%s">%s%s</div>' % (style, svg, text))
        if pdf_svg:
            # el trazo va encima del relleno de la forma (si no, lo tapa)
            (self.top_items if getattr(xf, "rots", None) else items).append(pdf_svg)

    def svg(self, sppr, rels, W, H, paths):
        defs, body = [], []
        ln = sppr.find(q("a:ln"))
        stroke = None
        if ln is not None and ln.find(q("a:solidFill")) is not None:
            c, a = self.color(ln.find(q("a:solidFill")))
            dash = ln.find(q("a:prstDash"))
            tail, head = ln.find(q("a:tailEnd")), ln.find(q("a:headEnd"))
            stroke = dict(
                c=c, a=a, w=px(ln.get("w", "12700")),
                dash=dash.get("val") if dash is not None else "solid",
                cap={"rnd": "round", "sq": "square", "flat": "butt"}.get(ln.get("cap", "flat"), "butt"),
                canva=ln.get("canva") == "1",
                tail=tail if tail is not None and tail.get("type", "none") != "none" else None,
                head=head if head is not None and head.get("type", "none") != "none" else None)
        for segs, can_fill, can_stroke in paths:
            dd = self.d(segs)
            fattr, extra = self.fill(sppr, defs, rels, W, H, dd) if can_fill else ('fill="none"', "")
            if fattr != 'fill="none"':
                body.append('<path d="%s" %s/>' % (dd, fattr))
            body.append(extra)
            if stroke and can_stroke:
                body.append(self.stroke(segs, stroke))
        body = "".join(b for b in body if b)
        if not body:
            return ""
        # un <svg> de alto o ancho 0 no se dibuja (líneas horizontales/verticales)
        return '<svg width="%s" height="%s">%s%s</svg>' % (
            f2(max(W, 1)), f2(max(H, 1)), "<defs>%s</defs>" % "".join(defs) if defs else "", body)

    def stroke(self, segs, s):
        w = s["w"]
        segs = list(segs)
        if s["canva"]:
            # patrón de Canva (medido en el PDF): guiones 3w/1w y puntos cuadrados w/w, sin cap
            arr = {"sysDash": (3 * w, w), "sysDot": (w, w)}.get(s["dash"])
            if s["tail"] is not None:
                segs, _ = self.arrow(segs, w, at_end=True)
            attrs = 'fill="none" stroke="%s" stroke-width="%s" stroke-linejoin="round"' % (s["c"], f2(w))
            if arr:
                attrs += ' stroke-dasharray="%s %s"' % (f2(arr[0]), f2(arr[1]))
            return '<path d="%s" %s/>' % (self.d(segs), attrs)
        heads = []
        if s["tail"] is not None:
            segs, poly = self.arrow(segs, w, at_end=True)
            heads.append(poly)
        if s["head"] is not None:
            segs, poly = self.arrow(segs, w, at_end=False)
            heads.append(poly)
        attrs = 'fill="none" stroke="%s" stroke-width="%s" stroke-linecap="%s" stroke-linejoin="round"' % (
            s["c"], f2(w), s["cap"])
        if s["a"] < 1:
            attrs += ' stroke-opacity="%s"' % f2(s["a"])
        if s["dash"] == "sysDash":
            attrs += ' stroke-dasharray="%s %s"' % (f2(3 * w), f2(w))
        elif s["dash"] == "sysDot":
            attrs += ' stroke-dasharray="%s %s"' % ((f2(0.01), f2(2 * w)) if s["cap"] == "round" else (f2(w), f2(w)))
        elif s["dash"] == "dash":
            attrs += ' stroke-dasharray="%s %s"' % (f2(4 * w), f2(3 * w))
        out = '<path d="%s" %s/>' % (self.d(segs), attrs)
        for poly in heads:
            out += '<path d="%s" fill="%s" stroke="%s" stroke-width="%s" stroke-linejoin="round"%s/>' % (
                poly, s["c"], s["c"], f2(w), ' opacity="%s"' % f2(s["a"]) if s["a"] < 1 else "")
        return out

    def arrow(self, segs, w, at_end):
        """Punta estilo Canva (triángulo 2w x 3w con borde redondeado de ancho w): acorta el
        trazo y devuelve el polígono."""
        aw, al = 3 * w, 2 * w
        if not at_end:
            segs = self.reverse(segs)
        last = segs[-1]
        tip = last[-1]
        prev = last[-2] if last[0] == "C" else self.prev_point(segs)
        if prev == tip and last[0] == "C":
            prev = last[1] if last[1] != tip else self.prev_point(segs)
        dx, dy = tip[0] - prev[0], tip[1] - prev[1]
        n = math.hypot(dx, dy) or 1
        ux, uy = dx / n, dy / n
        tip = (tip[0] - ux * w / 2, tip[1] - uy * w / 2)
        base = (tip[0] - ux * al, tip[1] - uy * al)
        segs[-1] = last[:-1] + ((base[0] - ux * w / 2, base[1] - uy * w / 2),)
        nx_, ny_ = -uy * aw / 2, ux * aw / 2
        poly = "M%s,%sL%s,%sL%s,%sZ" % (f2(tip[0]), f2(tip[1]), f2(base[0] + nx_), f2(base[1] + ny_),
                                         f2(base[0] - nx_), f2(base[1] - ny_))
        if not at_end:
            segs = self.reverse(segs)
        return segs, poly

    @staticmethod
    def prev_point(segs):
        return segs[-2][-1] if len(segs) > 1 else segs[-1][-1]

    @staticmethod
    def reverse(segs):
        pts = [s for s in segs if s[0] != "Z"]
        out = [("M", pts[-1][-1])]
        for i in range(len(pts) - 1, 0, -1):
            s, start = pts[i], pts[i - 1][-1]
            out.append(("C", s[2], s[1], start) if s[0] == "C" else ("L", start))
        return out

    # ---------- texto ----------
    def breaks(self, tx, box):
        """Cortes de línea del PDF para este cuadro de texto: {(nº párrafo, offset en el texto)}.
        El navegador y Canva no cortan siempre en la misma palabra; si las palabras del PDF
        dentro del cuadro coinciden con las del PPTX, se fuerzan los mismos cortes."""
        if not self.lines:
            return None
        X, Y, W, H = box
        mine = [ln for ln in self.lines
                if X - 12 <= (ln[0][0] + ln[0][2]) / 2 <= X + W + 12 and Y - 12 <= (ln[0][1] + ln[0][3]) / 2 <= Y + H + 12]
        mine.sort(key=lambda ln: (round(ln[0][1]), ln[0][0]))
        # pdftotext parte en varias "líneas" un renglón con espacios grandes: unir las que
        # comparten la misma franja vertical
        rows = []
        for box_, words in mine:
            mid = (box_[1] + box_[3]) / 2
            if rows and rows[-1][0][1] <= mid <= rows[-1][0][3]:
                rows[-1][1].append((box_[0], words))
            else:
                rows.append((box_, [(box_[0], words)]))
        mine = [(b, [w for _, ws in sorted(parts) for w in ws]) for b, parts in rows]
        pdf_words = []  # (palabra normalizada, ¿es fin de línea?)
        for _, words in mine:
            ws = [w for w in (_norm(w) for w in words) if w]
            pdf_words += [(w, k == len(ws) - 1) for k, w in enumerate(ws)]
        ppt_words = []  # (palabra normalizada, nº párrafo, offset del espacio siguiente)
        for pi, p in enumerate(tx.findall(q("a:p"))):
            t = "".join((r.find(q("a:t")).text or "") for r in p.findall(q("a:r")))
            for m in re.finditer(r"\S+", t):
                w = _norm(m.group(0))
                if w:
                    ppt_words.append((w, pi, m.end()))
        if not ppt_words or len(ppt_words) != len(pdf_words):
            return None
        if any(a[0] != b[0] for a, b in zip(ppt_words, pdf_words)):
            return None
        out = set()
        for k, ((_, pi, end), (_, eol)) in enumerate(zip(ppt_words, pdf_words)):
            last_of_para = k + 1 == len(ppt_words) or ppt_words[k + 1][1] != pi
            if eol and not last_of_para:
                out.add((pi, end))
        return out

    def textbody(self, tx, breaks=None):
        bp = tx.find(q("a:bodyPr"))
        ins = {k: px(bp.get(k + "Ins", "91440" if k in "lr" else "45720")) for k in ("l", "t", "r", "b")}
        anchor = bp.get("anchor", "t")
        jc = {"t": "flex-start", "ctr": "center", "b": "flex-end"}.get(anchor, "flex-start")
        style = "padding:%spx %spx %spx %spx;justify-content:%s" % (
            f2(ins["t"]), f2(ins["r"]), f2(ins["b"]), f2(ins["l"]), jc)
        if bp.find(q("a:spAutoFit")) is not None and anchor == "t":
            style += ";height:auto"
        if breaks is not None:
            style += ";white-space:pre"  # cortes tomados del PDF: no dejar que el navegador corte otros
        return '<div class="tx" style="%s">%s</div>' % (style, "".join(self.paras(tx, breaks)))

    def paras(self, tx, breaks=None, in_table=False):
        """Párrafos de un txBody, numerando las listas automáticas (buAutoNum)."""
        out, num = [], None
        for pi, p in enumerate(tx.findall(q("a:p"))):
            an = p.find(q("a:pPr") + "/" + q("a:buAutoNum"))
            if an is not None:
                num = num + 1 if num is not None else int(an.get("startAt", "1"))
            else:
                num = None
            cuts = {off for (k, off) in breaks if k == pi} if breaks else set()
            out.append(self.para(p, num, an.get("type") if an is not None else None, cuts, in_table))
        return out

    # Canva ubica la línea base más abajo que CSS (que reparte el interlineado mitad arriba y
    # mitad abajo). Corrimiento medido contra el PDF en 55 cuadros de texto, en función del
    # tamaño s y del interlineado L (px): delta = a*s + b*L. Error típico ~1px.
    BASELINE = {"Agrandir": (-0.0295, 0.1992), "Roboto": (0.0, 0.0382)}

    AUTONUM = {"arabicPeriod": "%d.", "arabicParenR": "%d)", "arabicPlain": "%d"}

    def para(self, p, num=None, numtype=None, cuts=(), in_table=False):
        ppr = p.find(q("a:pPr"))
        runs = p.findall(q("a:r"))
        algn = {"l": "left", "ctr": "center", "r": "right", "just": "justify"}.get(
            ppr.get("algn", "l") if ppr is not None else "l", "left")
        sz = 1800
        for r in runs:
            rp = r.find(q("a:rPr"))
            if rp is not None and rp.get("sz"):
                sz = int(rp.get("sz"))
                break
        else:
            end = p.find(q("a:endParaRPr"))
            if end is not None and end.get("sz"):
                sz = int(end.get("sz"))
        style = ["text-align:%s" % algn]
        if algn == "center":
            # tolerancia: las métricas del navegador difieren por fracciones de px y
            # cortarían líneas centradas que en el original entran justas
            style.append("margin:0 -1px")
        if ppr is not None:
            ls = ppr.find(q("a:lnSpc"))
            if ls is not None:
                pts, pct = ls.find(q("a:spcPts")), ls.find(q("a:spcPct"))
                if pts is not None:
                    L = int(pts.get("val")) / 100 * PT_PX
                    style.append("line-height:%spx" % f2(L))
                    rp0 = runs[0].find(q("a:rPr")) if runs else None
                    lat = rp0.find(q("a:latin")) if rp0 is not None else None
                    fam = lat.get("typeface") if lat is not None else "Agrandir"
                    for k, (ca, cb) in ({} if in_table else self.BASELINE).items():
                        if fam.startswith(k):
                            style.append("top:%spx" % f2(ca * sz / 100 * PT_PX + cb * L))
                            break
                elif pct is not None:
                    style.append("line-height:%s" % f2(int(pct.get("val")) / 100000 * 1.2))
            for tag, prop in (("a:spcBef", "margin-top"), ("a:spcAft", "margin-bottom")):
                e = ppr.find(q(tag))
                if e is not None:
                    pts, pct = e.find(q("a:spcPts")), e.find(q("a:spcPct"))
                    if pts is not None:
                        style.append("%s:%spx" % (prop, f2(int(pts.get("val")) / 100 * PT_PX)))
                    elif pct is not None and int(pct.get("val")):
                        style.append("%s:%spx" % (prop, f2(int(pct.get("val")) / 100000 * sz / 100 * PT_PX * 1.2)))
        style.append("font-size:%spx" % f2(sz / 100 * PT_PX))
        bullet = ""
        # Canva pinta la viñeta del color del párrafo solo si todo el párrafo es de un color;
        # si mezcla colores, la viñeta queda negra (el color por defecto del cuadro)
        colors = {self.run_color(r) for r in runs if (r.find(q("a:t")).text or "").strip()}
        bu_color = colors.pop() if len(colors) == 1 else "#000"
        if ppr is not None:
            marL, indent = px(ppr.get("marL", "0")), px(ppr.get("indent", "0"))
            if marL:
                style.append("padding-left:%spx" % f2(marL))
            bc = ppr.find(q("a:buChar"))
            if num is not None:
                rp = runs[0].find(q("a:rPr")) if runs else None
                lat = rp.find(q("a:latin")) if rp is not None else None
                fam = "font-family:'%s';" % lat.get("typeface") if lat is not None else ""
                bullet = '<span class="bu" style="left:%spx;%scolor:%s">%s</span>' % (
                    f2(marL + indent), fam, bu_color, self.AUTONUM.get(numtype, "%d.") % num)
            elif bc is not None:
                bf = ppr.find(q("a:buFont"))
                fam = bf.get("typeface") if bf is not None else "Arial"
                bullet = '<span class="bu" style="left:%spx;font-family:\'%s\';color:%s">%s</span>' % (
                    f2(marL + indent), fam, bu_color, html.escape(bc.get("char")))
        pieces, pos = [], 0
        for r in runs:
            t = r.find(q("a:t")).text or ""
            # el espacio donde corta la línea se reemplaza por un salto
            t2 = "".join("\n" if (pos + k) in cuts and ch == " " else ch for k, ch in enumerate(t))
            pieces.append(self.run(r, t2))
            pos += len(t)
        body = "".join(pieces) or "&#8203;"
        return '<p style="%s">%s%s</p>' % (";".join(style), bullet, body)

    def run_color(self, r):
        rp = r.find(q("a:rPr"))
        sf = rp.find(q("a:solidFill")) if rp is not None else None
        return self.color(sf)[0] if sf is not None else "#000"

    def run(self, r, t=None):
        rp = r.find(q("a:rPr"))
        if t is None:
            t = r.find(q("a:t")).text or ""
        st = []
        if rp is not None:
            if rp.get("sz"):
                st.append("font-size:%spx" % f2(int(rp.get("sz")) / 100 * PT_PX))
            lat = rp.find(q("a:latin"))
            if lat is not None:
                st.append("font-family:'%s'" % lat.get("typeface"))
            sf, gf = rp.find(q("a:solidFill")), rp.find(q("a:gradFill"))
            if gf is not None:
                lin = gf.find(q("a:lin"))
                ang = int(lin.get("ang", "0")) / 60000 if lin is not None else 0
                stops = ", ".join("%s %s%%" % (self.color(gs)[0], f2(int(gs.get("pos")) / 1000))
                                  for gs in gf.iter(q("a:gs")))
                st.append("background:linear-gradient(%sdeg, %s);-webkit-background-clip:text;"
                          "background-clip:text;color:transparent" % (f2(90 + ang), stops))
            elif sf is not None:
                c, a = self.color(sf)
                st.append("color:%s" % c)
                if a < 1:
                    st.append("opacity:%s" % f2(a))
            if rp.get("spc"):
                st.append("letter-spacing:%spx" % f2(int(rp.get("spc")) / 100 * PT_PX))
            if rp.get("u") not in (None, "none"):
                st.append("text-decoration:underline")
        return '<span style="%s">%s</span>' % (";".join(st), html.escape(t))

    # ---------- árbol ----------
    def tree(self, node, rels, xf, items):
        for ch in node:
            tag = ch.tag.split("}")[1]
            if tag in ("sp", "cxnSp", "pic"):
                if tag == "pic" and ch.find(q("p:blipFill")) is not None:  # blipFill fuera de spPr
                    bf = ch.find(q("p:blipFill"))
                    ch.remove(bf)
                    bf.tag = q("a:blipFill")
                    ch.find(q("p:spPr")).append(bf)
                self.shape(ch, rels, xf, items)
            elif tag == "graphicFrame":
                if not self.dry:
                    self.table(ch, xf, items)
            elif tag == "grpSp":
                gx = ch.find(q("p:grpSpPr")).find(q("a:xfrm"))
                off, ext = gx.find(q("a:off")), gx.find(q("a:ext"))
                co, ce = gx.find(q("a:chOff")), gx.find(q("a:chExt"))
                ox, oy = int(off.get("x")), int(off.get("y"))
                ex, ey = int(ext.get("cx")), int(ext.get("cy"))
                cx, cy = int(co.get("x")), int(co.get("y"))
                cw, chh = int(ce.get("cx")), int(ce.get("cy"))
                sx = ex / cw if cw else 1
                sy = ey / chh if chh else 1

                def gxf(x, y, w, h, ox=ox, oy=oy, cx=cx, cy=cy, sx=sx, sy=sy, parent=xf):
                    return parent(ox + (x - cx) * sx, oy + (y - cy) * sy, w * sx, h * sy)

                gxf.chy = cy
                rot = int(gx.get("rot", "0") or 0) / 60000
                fh, fv = gx.get("flipH") in ("1", "true"), gx.get("flipV") in ("1", "true")
                gxf.rots = getattr(xf, "rots", [])
                if rot or fh or fv:
                    # los hijos se ubican sin rotar y el grupo entero gira alrededor de su centro
                    bx, by, bw, bh = xf(ox, oy, ex, ey)
                    c = (bx + bw / 2, by + bh / 2)
                    gxf.rots = gxf.rots + [(c, rot, fh, fv)]
                    sub = []
                    self.tree(ch, rels, gxf, sub)
                    tr = " ".join(t for t, on in (("rotate(%sdeg)" % f2(rot), rot), ("scaleX(-1)", fh),
                                                   ("scaleY(-1)", fv)) if on)
                    if sub:
                        items.append('<div class="grp" style="transform-origin:%spx %spx;transform:%s">%s</div>'
                                     % (f2(c[0]), f2(c[1]), tr, "".join(sub)))
                else:
                    self.tree(ch, rels, gxf, items)

    def table(self, gf, xf, items):
        tbl = gf.find(".//" + q("a:tbl"))
        if tbl is None:
            return
        x = gf.find(q("p:xfrm"))
        off, ext = x.find(q("a:off")), x.find(q("a:ext"))
        X, Y, W, H = xf(int(off.get("x")), int(off.get("y")), int(ext.get("cx")), int(ext.get("cy")))
        cols = "".join('<col style="width:%spx">' % f2(px(c.get("w"))) for c in tbl.find(q("a:tblGrid")))
        rows = []
        for tr in tbl.findall(q("a:tr")):
            cells = []
            for tc in tr.findall(q("a:tc")):
                pr = tc.find(q("a:tcPr"))
                st = []
                if pr is not None:
                    st.append("padding:%spx %spx %spx %spx" % tuple(
                        f2(px(pr.get(k, d))) for k, d in (("marT", "45720"), ("marR", "91440"),
                                                         ("marB", "45720"), ("marL", "91440"))))
                    st.append("vertical-align:%s" % {"ctr": "middle", "b": "bottom"}.get(pr.get("anchor", "t"), "top"))
                    for side, css in (("lnL", "left"), ("lnR", "right"), ("lnT", "top"), ("lnB", "bottom")):
                        ln = pr.find(q("a:" + side))
                        if ln is not None and ln.find(q("a:solidFill")) is not None:
                            st.append("border-%s:%spx solid %s" % (css, f2(px(ln.get("w", "12700"))),
                                                                   self.color(ln.find(q("a:solidFill")))[0]))
                    sf = pr.find(q("a:solidFill"))
                    if sf is not None:
                        st.append("background:%s" % self.color(sf)[0])
                span = ""
                if tc.get("gridSpan"):
                    span += ' colspan="%s"' % tc.get("gridSpan")
                if tc.get("rowSpan"):
                    span += ' rowspan="%s"' % tc.get("rowSpan")
                if tc.get("hMerge") or tc.get("vMerge"):
                    continue
                tx = tc.find(q("a:txBody"))
                body = "".join(self.paras(tx, in_table=True)) if tx is not None else ""
                cells.append('<td%s style="%s">%s</td>' % (span, ";".join(st), body))
            rows.append('<tr style="height:%spx">%s</tr>' % (f2(px(tr.get("h"))), "".join(cells)))
        items.append('<div class="el tb" style="left:%spx;top:%spx;width:%spx;height:%spx"><table>'
                     '<colgroup>%s</colgroup>%s</table></div>' % (f2(X), f2(Y), f2(W), f2(H), cols, "".join(rows)))

    @staticmethod
    def fill_colors(root):
        """Colores de relleno de formas y de texto: los rellenos del PDF de otro color son
        efectos que el PPTX perdió."""
        cols = {"#FFFFFF"}
        for sppr in root.iter(q("p:spPr")):
            for sf in sppr.findall(q("a:solidFill")):
                cols.add("#" + sf.find(q("a:srgbClr")).get("val").upper())
            for gs in sppr.iter(q("a:gs")):
                cols.add("#" + gs.find(q("a:srgbClr")).get("val").upper())
        for rpr in root.iter(q("a:rPr")):  # el PDF dibuja algunas viñetas como círculos
            for c in rpr.iter(q("a:srgbClr")):
                cols.add("#" + c.get("val").upper())
        for bg in root.iter(q("p:bg")):
            for c in bg.iter(q("a:srgbClr")):
                cols.add("#" + c.get("val").upper())
        return cols

    @staticmethod
    def transition(root):
        """Transición de entrada de la diapositiva -> (tipo, dirección, duración en ms)."""
        t = root.find(q("p:transition"))
        if t is None:
            return None
        ms = int(t.get("dur") or {"fast": 500, "med": 750, "slow": 1000}.get(t.get("spd", "med"), 750))
        for kind in ("fade", "wipe", "push", "cover", "pull", "circle", "zoom"):
            e = t.find(q("p:" + kind))
            if e is not None:
                return kind, e.get("dir", "l" if kind != "circle" else ""), ms
        return None

    def slide(self, path, pdf_svg=None, lines=None):
        root = self.xml(path)
        self.lines = lines
        self.last_transition = self.transition(root)
        rels = self.rels(path)
        self.slide_no = getattr(self, "slide_no", 0) + 1
        self.pdf = (PdfPage(pdf_svg, self.fill_colors(root), self.pdf_scale, "p%d" % self.slide_no)
                    if pdf_svg else None)
        bg = root.find(".//" + q("p:bg"))
        bgc = "#fff"
        if bg is not None and bg.find(".//" + q("a:solidFill")) is not None:
            bgc, _ = self.color(bg.find(".//" + q("a:solidFill")))
        items = []
        base = lambda x, y, w, h: (px(x), px(y), px(w), px(h))
        tree = root.find(".//" + q("p:spTree"))
        if self.pdf is not None:  # 1ª pasada: emparejar líneas con el PDF
            self.dry, self.matched = True, {}
            self.tree(tree, rels, base, [])
            self.dry = False
        self.top_items = []
        self.tree(tree, rels, base, items)
        items.extend(self.top_items)
        if self.pdf is not None:
            items.extend(self.pdf.rest())
            self.unmatched += self.pdf.unmatched_lines()
        return bgc, items


TEMPLATE = """<!doctype html>
<html lang="es">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>__TITLE__</title>
<style>
__FONTS__
:root{--sw:__W__px;--sh:__H__px}
*{box-sizing:border-box;margin:0;padding:0}
html,body{height:100%;background:#111;overflow:hidden}
#deck{position:fixed;inset:0;display:flex;align-items:center;justify-content:center}
.slide{position:absolute;width:var(--sw);height:var(--sh);overflow:hidden;display:none;transform-origin:center center;
  font-synthesis:none;-webkit-font-smoothing:antialiased;text-rendering:geometricPrecision}
.slide.on{display:block}
.el{position:absolute;transform-origin:center center}
.el>svg{position:absolute;left:0;top:0;overflow:visible}
.grp{position:absolute;left:0;top:0;width:100%;height:100%}
.pv{position:absolute;left:0;top:0;width:100%;height:100%;overflow:visible;pointer-events:none}
.tx{position:absolute;inset:0;display:flex;flex-direction:column;white-space:pre-wrap;overflow-wrap:normal}
.tx p{position:relative;font-family:'Agrandir';color:#000}
.tx .bu{position:absolute;top:0}
.tb table{border-collapse:collapse;table-layout:fixed;width:100%;height:100%}
.tb td{position:relative;white-space:pre-wrap;overflow-wrap:normal}
.tb td p{position:relative;font-family:'Agrandir';color:#000}
.tb .bu{position:absolute;top:0}
.slide.prev{display:block}
#hud{position:fixed;right:14px;bottom:10px;font:12px system-ui,sans-serif;color:#bbb;background:rgba(0,0,0,.55);
  padding:4px 9px;border-radius:6px;opacity:0;transition:opacity .3s;pointer-events:none}
body.hud #hud{opacity:1}
@media print{
  @page{size:__W__px __H__px;margin:0}
  html,body{height:auto;overflow:visible;background:none}
  #deck{position:static;display:block}
  .slide{display:block!important;position:relative;transform:none!important;page-break-after:always;break-after:page}
  #hud{display:none}
}
</style>
</head>
<body>
<div id="deck">
__SLIDES__
</div>
<div id="hud"></div>
<script>
(() => {
  const slides = [...document.querySelectorAll('.slide')];
  const W = __W__, H = __H__;
  let i = 0, hudT;
  const fit = () => {
    const s = Math.min(innerWidth / W, innerHeight / H);
    slides.forEach(el => el.style.transform = `scale(${s})`);
  };
  // Transiciones de Canva al avanzar (al retroceder o saltar, el cambio es directo)
  const KF = {
    fade: () => [{opacity: 0}, {opacity: 1}],
    wipe: d => {
      const from = {l: 'inset(0 100% 0 0)', r: 'inset(0 0 0 100%)', u: 'inset(0 0 100% 0)', d: 'inset(100% 0 0 0)'}[d];
      return [{clipPath: from}, {clipPath: 'inset(0 0 0 0)'}];
    },
    circle: () => [{clipPath: 'circle(0% at 50% 50%)'}, {clipPath: 'circle(75% at 50% 50%)'}],
    zoom: () => [{opacity: 0, scale: .6}, {opacity: 1, scale: 1}],
    cover: d => [{translate: off(d)}, {translate: '0 0'}],
    push: d => [{translate: off(d)}, {translate: '0 0'}],
    pull: () => [{opacity: 0}, {opacity: 1}],
  };
  // dir = hacia dónde se mueve la diapositiva entrante: entra desde el lado opuesto
  const off = d => ({l: '100% 0', r: '-100% 0', u: '0 100%', d: '0 -100%'}[d] || '100% 0');
  const away = d => ({l: '-100% 0', r: '100% 0', u: '0 -100%', d: '0 100%'}[d] || '-100% 0');
  let anims = [];
  const animate = (cur, prev) => {
    const kind = cur.dataset.tr, dir = cur.dataset.dir, ms = +cur.dataset.ms;
    if (!kind || !KF[kind] || matchMedia('(prefers-reduced-motion: reduce)').matches) return;
    const opts = {duration: ms, easing: 'ease-in-out'};
    prev.classList.add('prev');
    prev.style.zIndex = 0; cur.style.zIndex = 1;
    const a = cur.animate(KF[kind](dir), opts);
    anims.push(a);
    if (kind === 'push') anims.push(prev.animate([{translate: '0 0'}, {translate: away(dir)}], opts));
    a.onfinish = a.oncancel = () => { prev.classList.remove('prev'); prev.style.zIndex = cur.style.zIndex = ''; };
  };
  const show = (n, fromHash) => {
    const prev = i;
    i = Math.max(0, Math.min(slides.length - 1, n));
    anims.forEach(a => a.finish()); anims = [];
    slides.forEach((el, k) => el.classList.toggle('on', k === i));
    if (!fromHash && i === prev + 1) animate(slides[i], slides[prev]);
    if (!fromHash) history.replaceState(null, '', '#' + (i + 1));
    const hud = document.getElementById('hud');
    hud.textContent = (i + 1) + ' / ' + slides.length;
    document.body.classList.add('hud');
    clearTimeout(hudT); hudT = setTimeout(() => document.body.classList.remove('hud'), 1200);
  };
  const fromHash = () => show((parseInt(location.hash.slice(1), 10) || 1) - 1, true);
  if (new URLSearchParams(location.search).has('notr')) Object.keys(KF).forEach(k => delete KF[k]);
  addEventListener('resize', fit);
  addEventListener('hashchange', fromHash);
  addEventListener('keydown', e => {
    if (['ArrowRight', 'ArrowDown', 'PageDown', ' ', 'Enter'].includes(e.key)) { show(i + 1); e.preventDefault(); }
    else if (['ArrowLeft', 'ArrowUp', 'PageUp', 'Backspace'].includes(e.key)) { show(i - 1); e.preventDefault(); }
    else if (e.key === 'Home') show(0);
    else if (e.key === 'End') show(slides.length - 1);
    else if (e.key === 'f' || e.key === 'F') {
      document.fullscreenElement ? document.exitFullscreen() : document.documentElement.requestFullscreen();
    }
  });
  addEventListener('click', e => show(e.clientX < innerWidth / 3 ? i - 1 : i + 1));
  fit(); fromHash();
})();
</script>
</body>
</html>
"""


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("pptx")
    ap.add_argument("out")
    ap.add_argument("--pdf", help="PDF exportado del mismo diseño: aporta la geometría real de los conectores")
    ap.add_argument("--slides", help="rango a incluir, p.ej. 1-48")
    ap.add_argument("--title", default="Presentación")
    args = ap.parse_args()

    if os.path.isdir(args.out):
        shutil.rmtree(args.out)
    c = Converter(args.pptx, args.out)
    pres = c.xml("ppt/presentation.xml")
    prels = c.rels("ppt/presentation.xml")
    sz = pres.find(q("p:sldSz"))
    W, H = round(px(sz.get("cx"))), round(px(sz.get("cy")))
    order = [prels[s.get(RID)] for s in pres.find(q("p:sldIdLst"))]
    first = 1
    if args.slides:
        a, b = (int(v) for v in args.slides.split("-"))
        order, first = order[a - 1:b], a

    svgdir = None
    if args.pdf:
        svgdir = tempfile.mkdtemp()
        info = subprocess.run(["pdfinfo", args.pdf], capture_output=True, text=True).stdout
        c.pdf_scale = W / float(re.search(r"Page size:\s+([\d.]+)", info).group(1))
        for k in range(len(order)):
            pg = first + k
            subprocess.run(["pdftocairo", "-svg", "-f", str(pg), "-l", str(pg), args.pdf,
                            os.path.join(svgdir, "p%d.svg" % pg)], check=True)

    parts = []
    for n, path in enumerate(order, 1):
        pg = first + n - 1
        bg, items = c.slide(path, os.path.join(svgdir, "p%d.svg" % pg) if svgdir else None,
                            pdf_lines(args.pdf, pg, c.pdf_scale) if args.pdf else None)
        tr = c.last_transition
        attrs = ' data-tr="%s" data-dir="%s" data-ms="%d"' % tr if tr else ""
        parts.append('<section class="slide" id="s%d"%s style="background:%s">\n%s\n</section>'
                     % (n, attrs, bg, "\n".join(items)))
    if svgdir:
        shutil.rmtree(svgdir)

    page = (TEMPLATE.replace("__TITLE__", html.escape(args.title))
            .replace("__FONTS__", c.fonts())
            .replace("__W__", str(W)).replace("__H__", str(H))
            .replace("__SLIDES__", "\n".join(parts)))
    with open(os.path.join(args.out, "index.html"), "w", encoding="utf-8") as fh:
        fh.write(page)
    print("ok:", len(order), "diapositivas,", W, "x", H, "| líneas del PDF sin emparejar:", c.unmatched)


if __name__ == "__main__":
    main()
