import html
import io
import os
import sqlite3
import re
import zipfile
import xml.etree.ElementTree as ET
from xml.sax.saxutils import escape as xml_escape
from pathlib import Path
from datetime import datetime
import cv2
import fitz
import numpy as np
import qrcode
from PIL import Image, ImageDraw, ImageFont, ImageOps
from flask import Flask, jsonify, render_template, request, send_from_directory, url_for

# ============================================================
# ПАПКАЛАР
# ============================================================
BASE = Path(__file__).resolve().parent
TEMPLATE = BASE / "template.pdf"
WORD_TEMPLATE_CANDIDATES = [
    BASE / "Образец.docx",
    BASE / "word_template.docx",
    BASE / "template.docx",
]

def _find_word_template():
    for cand in WORD_TEMPLATE_CANDIDATES:
        if cand.exists():
            return cand
    return None
GENERATED = BASE / "generated"
GENERATED.mkdir(exist_ok=True)
DATABASE = BASE / "beneficiaries.db"

# ============================================================
# FLASK
# ============================================================
app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 50 * 1024 * 1024

# ============================================================
# SQLITE
# ============================================================
def get_db():
    conn = sqlite3.connect(str(DATABASE), timeout=10.0)
    conn.row_factory = sqlite3.Row
    return conn

def init_db():
    conn = get_db()
    try:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS beneficiaries (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                file_number TEXT NOT NULL UNIQUE,
                sponsor TEXT,
                beneficiary TEXT,
                beneficiary_number TEXT,
                internal_number TEXT,
                birth_date TEXT,
                gender TEXT,
                health TEXT,
                class_name TEXT,
                future_wish TEXT,
                impact TEXT,
                notes TEXT,
                link TEXT,
                pdf_filename TEXT,
                created_at TEXT NOT NULL
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS takrir_links (
                file_number TEXT PRIMARY KEY,
                link TEXT NOT NULL,
                person_name TEXT,
                curator TEXT,
                updated_at TEXT NOT NULL
            )
        """)
        conn.commit()
    finally:
        conn.close()

init_db()

# ============================================================
# АРИП ЖАНА SAKKAL MAJALLA / TIMES NEW ROMAN
# ============================================================
def _find_font_path():
    local_candidates = [
        BASE / "Sakkal Majalla Regular.ttf",
        BASE / "fonts" / "Sakkal Majalla Regular.ttf",
        BASE / "majalla.ttf",
        BASE / "NotoNaskhArabic-Regular.ttf",
        BASE / "fonts" / "NotoNaskhArabic-Regular.ttf",
    ]
    for path in local_candidates:
        if path.exists():
            return str(path)

    windir = os.environ.get("WINDIR", r"C:\Windows")
    fonts_dir = os.path.join(windir, "Fonts")
    candidates = [
        os.path.join(fonts_dir, "majalla.ttf"),
        os.path.join(fonts_dir, "times.ttf"),
        os.path.join(fonts_dir, "timesbd.ttf"),
        os.path.join(fonts_dir, "Times New Roman.ttf"),
        os.path.join(fonts_dir, "timesnewroman.ttf"),
        os.path.join(fonts_dir, "arial.ttf"),
        "/usr/share/fonts/truetype/noto/NotoNaskhArabic-Regular.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    ]
    for path in candidates:
        if os.path.exists(path):
            return path
    return None

def _value_font(size_px):
    font_path = _find_font_path()
    if font_path:
        try:
            return ImageFont.truetype(font_path, size_px)
        except Exception:
            pass
    return ImageFont.load_default()

def _has_arabic(text):
    return any(
        "\u0600" <= ch <= "\u06ff" or "\u0750" <= ch <= "\u077f" or "\u08a0" <= ch <= "\u08ff"
        for ch in str(text)
    )

def _format_text(text):
    text = str(text or "")
    if not text:
        return ""
    if _has_arabic(text):
        try:
            import arabic_reshaper
            from bidi.algorithm import get_display
            return get_display(arabic_reshaper.reshape(text))
        except Exception:
            return text
    return text

# ============================================================
# PDF FIELD NAMES
# ============================================================
TEXT = {
    "sponsor": (0, "Text1"),
    "beneficiary": (0, "Text2"),
    "beneficiary_number": (0, "Text3"),
    "internal_number": (1, "Text4"),
    "birth_date": (1, "Date2"),
    "gender": (1, "Dropdown3"),
    "health": (1, "Dropdown4"),
    "class_name": (1, "Text9"),
    "future_wish": (1, "Text5"),
    "impact": (1, "Text6"),
    "notes": (1, "Text7"),
}

COUNTRY_VALUE = "قيرغيزستان"
YEAR_VALUE = "2027"
YEAR_FIELD = "Dropdown6_year"

IMAGES = {
    "photo10": (0, "Image1"),
    "photo1": (2, "Image3"),
    "photo2": (2, "Image2"),
    "photo3": (2, "Image4"),
    "qr_code": (2, "Image5"),
    "link_area": (2, "Text8"),
}

# ============================================================
# ТЕКСТТИ PDF ТАЛААСЫНА ТАЗА ТЕКСТ (ВЕКТОРДУК) КАТАРЫ КОЮУ
# ============================================================
def _render_value(text, width_pt, height_pt, size_pt=18, align="right", top_align=False):
    if text is None:
        return None
    text = str(text).strip()
    if not text:
        return None

    scale = 4
    W = max(40, int(width_pt * scale))
    H = max(30, int(height_pt * scale))
    canvas = Image.new("RGBA", (W, H), (255, 255, 255, 0))
    draw = ImageDraw.Draw(canvas)

    font = _value_font(max(10, int(size_pt * scale)))
    padding_x = 12 * scale
    max_width = W - (padding_x * 2)

    words = text.split()
    lines = []
    if len(words) <= 1:
        lines = [text]
    else:
        current = ""
        for word in words:
            candidate = word if not current else current + " " + word
            try:
                box = draw.textbbox((0, 0), _format_text(candidate), font=font)
                line_width = box[2] - box[0]
            except Exception:
                line_width = len(candidate) * size_pt
            if line_width <= max_width or not current:
                current = candidate
            else:
                lines.append(current)
                current = word
        if current:
            lines.append(current)

    sample = _format_text("ابتAg0123456789")
    try:
        bbox = draw.textbbox((0, 0), sample, font=font)
        line_h = max(1, bbox[3] - bbox[1])
    except Exception:
        line_h = int(size_pt * scale)
    bbox = (0, 0, 0, line_h)

    spacing = max(2, int(size_pt * 0.20 * scale))
    total_h = len(lines) * line_h + max(0, len(lines) - 1) * spacing

    if top_align:
        y = 5 * scale
    else:
        y = max(0, int((H - total_h) / 2 - bbox[1]))

    for line in lines:
        processed_line = _format_text(line)
        try:
            line_box = draw.textbbox((0, 0), processed_line, font=font)
            line_w = line_box[2] - line_box[0]
        except Exception:
            line_w = len(processed_line) * (size_pt * scale * 0.5)

        if align == "right":
            x = W - padding_x - line_w
        elif align == "left":
            x = padding_x
        else:
            x = int((W - line_w) / 2)

        draw.text((x, y), processed_line, font=font, fill=(20, 20, 20, 255))
        y += line_h + spacing

    out = io.BytesIO()
    canvas.save(out, "PNG")
    return out.getvalue()

def _wrap_logical_lines(text, max_width_pt, size_pt, font_obj=None):
    wrapped = []
    for raw_line in str(text or "").splitlines():
        words = raw_line.split()
        if len(words) <= 1:
            wrapped.append(raw_line.strip())
            continue
        current = ""
        for word in words:
            candidate = word if not current else current + " " + word
            if font_obj is not None:
                try:
                    w_pt = font_obj.text_length(_format_text(candidate), fontsize=size_pt)
                except Exception:
                    w_pt = len(candidate) * size_pt * 0.52
            else:
                w_pt = len(candidate) * size_pt * 0.52
            if w_pt <= max_width_pt or not current:
                current = candidate
            else:
                wrapped.append(current)
                current = word
        if current:
            wrapped.append(current)
    return [ln for ln in wrapped if ln != ""] or [str(text).strip()]

def _insert_vector_text(page, rect, value, size=18, align="right", top_align=False):
    text = str(value or "").strip()
    if not text:
        return True

    font_path = _find_font_path()

    # Түз PDF текст операторлору (insert_textbox) — баардык талааларда бирдей шрифт колдонулат
    try:
        fontname = "helv"
        font_obj = None
        if font_path:
            fontname = "takrir_ar"
            try:
                page.insert_font(fontname=fontname, fontfile=font_path)
                font_obj = fitz.Font(fontfile=font_path)
            except Exception:
                fontname = "helv"
                font_obj = None

        pad_x = 10.0
        max_w = max(20.0, rect.width - pad_x * 2 - 4.0)
        align_map = {
            "right": getattr(fitz, "TEXT_ALIGN_RIGHT", 2),
            "left": getattr(fitz, "TEXT_ALIGN_LEFT", 0),
            "center": getattr(fitz, "TEXT_ALIGN_CENTER", 1),
        }
        align_code = align_map.get(align, 2)

        for try_size in range(int(size), 10, -1):
            logical_lines = _wrap_logical_lines(text, max_w, try_size, font_obj=font_obj)

            if top_align:
                line_step = try_size * 1.08
                top_start = rect.y0 + 6.0
                needed_h = 6.0 + max(0, len(logical_lines) - 1) * line_step + try_size * 1.4
                if needed_h > rect.height and try_size > 11:
                    continue

                all_ok = True
                for idx, ln in enumerate(logical_lines):
                    y_i = top_start + idx * line_step
                    line_rect = fitz.Rect(
                        rect.x0 + pad_x,
                        y_i,
                        rect.x1 - pad_x,
                        y_i + try_size * 2.5,
                    )
                    rc = page.insert_textbox(
                        line_rect,
                        _format_text(ln),
                        fontsize=try_size,
                        fontname=fontname,
                        color=(20 / 255, 20 / 255, 20 / 255),
                        align=align_code,
                        overlay=True,
                    )
                    if rc < 0:
                        all_ok = False
                        break
                if all_ok:
                    return True
            else:
                shaped = "\n".join(_format_text(ln) for ln in logical_lines)
                line_h = try_size * 1.25
                est_h = line_h * max(1, len(logical_lines))
                top_pad = (rect.height - est_h) / 2.0
                box_rect = fitz.Rect(
                    rect.x0 + pad_x,
                    rect.y0 + top_pad - 2.0,
                    rect.x1 - pad_x,
                    rect.y1 + 12.0,
                )

                rc = page.insert_textbox(
                    box_rect,
                    shaped,
                    fontsize=try_size,
                    fontname=fontname,
                    color=(20 / 255, 20 / 255, 20 / 255),
                    align=align_code,
                    overlay=True,
                )
                if rc >= 0:
                    return True
    except Exception:
        pass

    return False


def _insert_compact_paragraph(page, rect, value, size=19, align="right"):
    """Арабча узун тексттерди тыгыз, бирдей аралыктагы саптарга жайгаштырат."""
    text = str(value or "").strip()
    if not text:
        return True

    font_path = _find_font_path()
    fontname = "helv"
    font_obj = None

    if font_path:
        try:
            fontname = "takrir_ar"
            page.insert_font(fontname=fontname, fontfile=font_path)
            font_obj = fitz.Font(fontfile=font_path)
        except Exception:
            fontname = "helv"
            font_obj = None

    pad_x = 12.0
    pad_y = 7.0
    max_w = max(20.0, rect.width - pad_x * 2)
    box_rect = fitz.Rect(
        rect.x0 + pad_x,
        rect.y0 + pad_y,
        rect.x1 - pad_x,
        rect.y1 - pad_y
    )
    align_code = getattr(fitz, "TEXT_ALIGN_RIGHT", 2) if align == "right" else getattr(fitz, "TEXT_ALIGN_LEFT", 0)

    # Узун тексттер үчүн шрифт акырындык менен кичирейип, сап аралыгы тыгыз сакталат.
    for try_size in range(int(size), 13, -1):
        lines = _wrap_logical_lines(text, max_w, try_size, font_obj=font_obj)
        shaped = "\n".join(_format_text(line) for line in lines)
        try:
            rc = page.insert_textbox(
                box_rect,
                shaped,
                fontsize=try_size,
                fontname=fontname,
                color=(20 / 255, 20 / 255, 20 / 255),
                align=align_code,
                lineheight=1.18,
                overlay=True,
            )
            if rc >= 0:
                return True
        except Exception:
            continue

    return False


def put_text(page, field, value, size=18, align="right", top_align=False):
    try:
        for w in list(page.widgets() or []):
            if w.field_name == field:
                rect = fitz.Rect(w.rect)
                try:
                    page.delete_widget(w)
                except Exception:
                    pass
                if value:
                    # أثر الكفالة жана ملاحظات талаалары өзүнчө компакттуу абзац болуп чыгат.
                    if field in ("Text6", "Text7"):
                        ok = _insert_compact_paragraph(
                            page, rect, value, size=19, align=align
                        )
                    else:
                        ok = _insert_vector_text(
                            page, rect, value,
                            size=size, align=align, top_align=top_align
                        )
                    if not ok:
                        png = _render_value(
                            value, rect.width, rect.height,
                            size_pt=size, align=align, top_align=top_align
                        )
                        if png:
                            page.insert_image(rect, stream=png, keep_proportion=False, overlay=True)
                return True
    except Exception:
        pass
    return False

def put_automatic_fields(doc):
    try:
        put_text(doc[0], "Dropdown2", COUNTRY_VALUE, size=22, align="right")
        put_text(doc[0], YEAR_FIELD, YEAR_VALUE, size=22, align="right")
    except Exception:
        pass

# ============================================================
# FACE DETECTOR
# ============================================================
cascade_path = (cv2.data.haarcascades + "haarcascade_frontalface_default.xml")
if not os.path.exists(cascade_path):
    cascade_path = os.path.join(
        os.path.dirname(cv2.__file__), "data", "haarcascade_frontalface_default.xml"
    )
FACE_CASCADE = cv2.CascadeClassifier(cascade_path)

def prepare_photo10(data):
    try:
        original = Image.open(io.BytesIO(data)).convert("RGB")
        W, H = original.size
        target_ratio = 4 / 6

        # Render серверинде тез иштеши үчүн бетти кичирейтилген көчүрмөдөн издейбиз
        detect_scale = min(1.0, 1000.0 / max(W, H))
        if detect_scale < 1.0:
            small = original.resize(
                (max(1, int(W * detect_scale)), max(1, int(H * detect_scale))),
                Image.Resampling.BILINEAR,
            )
        else:
            small = original

        cv_image = cv2.cvtColor(np.array(small), cv2.COLOR_RGB2BGR)
        gray = cv2.cvtColor(cv_image, cv2.COLOR_BGR2GRAY)

        faces = ()
        if not FACE_CASCADE.empty():
            faces = FACE_CASCADE.detectMultiScale(
                gray, scaleFactor=1.1, minNeighbors=5, minSize=(40, 40)
            )

        if len(faces) > 0:
            faces_sorted = sorted(faces, key=lambda item: item[2] * item[3], reverse=True)
            sx, sy, sfw, sfh = faces_sorted[0]
            x = sx / detect_scale
            y = sy / detect_scale
            fw = sfw / detect_scale
            fh = sfh / detect_scale

            face_cx = x + fw / 2
            face_cy = y + fh / 2

            top_space = fh * 1.15
            bottom_space = fh * 2.35
            desired_h = top_space + fh + bottom_space
            desired_w = desired_h * target_ratio

            if desired_w > W:
                desired_w = W
                desired_h = desired_w / target_ratio
            if desired_h > H:
                desired_h = H
                desired_w = desired_h * target_ratio

            left = face_cx - desired_w / 2
            top = face_cy - fh * 0.95
            left = max(0, min(left, W - desired_w))
            top = max(0, min(top, H - desired_h))

            crop = original.crop((int(left), int(top), int(left + desired_w), int(top + desired_h)))
        else:
            current_ratio = W / H
            if current_ratio > target_ratio:
                new_w = int(H * target_ratio)
                left = (W - new_w) // 2
                crop = original.crop((left, 0, left + new_w, H))
            else:
                new_h = int(W / target_ratio)
                top = (H - new_h) // 2
                crop = original.crop((0, top, W, top + new_h))

        final = ImageOps.fit(crop, (800, 1200), method=Image.Resampling.LANCZOS, centering=(0.5, 0.5))
        out = io.BytesIO()
        final.save(out, "JPEG", quality=95, optimize=True)
        return out.getvalue()
    except Exception:
        return data

def put_image(page, field, data, photo10=False):
    try:
        rect = None
        for w in list(page.widgets() or []):
            if w.field_name == field:
                rect = fitz.Rect(w.rect)
                try:
                    page.delete_widget(w)
                except Exception:
                    pass
                break
        if rect is None:
            return False

        if photo10:
            data = prepare_photo10(data)

        im = Image.open(io.BytesIO(data)).convert("RGB")
        im = ImageOps.fit(
            im,
            (max(300, int(rect.width * 6)), max(300, int(rect.height * 6))),
            method=Image.Resampling.LANCZOS,
            centering=(0.5, 0.5),
        )
        b = io.BytesIO()
        im.save(b, "JPEG", quality=95)
        page.draw_rect(rect, color=(1, 1, 1), fill=(1, 1, 1), width=0, overlay=True)
        page.insert_image(rect, stream=b.getvalue(), keep_proportion=False, overlay=True)
        return True
    except Exception:
        return False

# ============================================================
# QR КОД ЖАНА ШИЛТЕМЕ
# ============================================================
def generate_qr_bytes(text):
    qr = qrcode.QRCode(version=1, error_correction=qrcode.constants.ERROR_CORRECT_M, box_size=10, border=2)
    qr.add_data(text)
    qr.make(fit=True)
    img = qr.make_image(fill_color="black", back_color="white").convert("RGB")
    b = io.BytesIO()
    img.save(b, "JPEG", quality=95)
    return b.getvalue()

def put_qr_code(page, field, link_text):
    try:
        rect = None
        for w in list(page.widgets() or []):
            if w.field_name == field:
                rect = fitz.Rect(w.rect)
                try:
                    page.delete_widget(w)
                except Exception:
                    pass
                break
        if rect is None or not link_text:
            return False

        qr_bytes = generate_qr_bytes(link_text)
        im = Image.open(io.BytesIO(qr_bytes)).convert("RGB")
        im = ImageOps.fit(
            im,
            (max(300, int(rect.width * 6)), max(300, int(rect.height * 6))),
            method=Image.Resampling.LANCZOS,
            centering=(0.5, 0.5),
        )
        b = io.BytesIO()
        im.save(b, "JPEG", quality=95)
        page.draw_rect(rect, color=(1, 1, 1), fill=(1, 1, 1), width=0, overlay=True)
        page.insert_image(rect, stream=b.getvalue(), keep_proportion=False, overlay=True)
        return True
    except Exception:
        return False

# ============================================================
# PDF BUILD
# ============================================================
def build(form, files):
    if not TEMPLATE.exists():
        raise FileNotFoundError("template.pdf табылган жок.")

    doc = fitz.open(str(TEMPLATE))
    form_dict = dict(form)

    if not (form_dict.get("class_name") or "").strip():
        form_dict["class_name"] = (form_dict.get("class") or "").strip()

    for k, (p, f) in TEXT.items():
        value = (form_dict.get(k) or "").strip()
        top_align = k in ("impact", "notes")
        size = 22

        if p < len(doc):
            put_text(doc[p], f, value, size=size, align="right", top_align=top_align)

    put_automatic_fields(doc)

    for k, (p, f) in IMAGES.items():
        if k in ("qr_code", "link_area"):
            continue
        if k in files and p < len(doc):
            put_image(doc[p], f, files[k], photo10=(k == "photo10"))

    link = (form_dict.get("link") or "").strip()
    if link and 2 < len(doc):
        put_qr_code(doc[2], IMAGES["qr_code"][1], link)

    file_number = (form_dict.get("file_number") or "NO_NUMBER").strip()
    safe_file_number = "".join(c for c in file_number if c.isalnum() or c in ("-", "_"))
    if not safe_file_number:
        safe_file_number = "NO_NUMBER"

    filename = f"{safe_file_number}.pdf"

    out = GENERATED / filename
    doc.save(str(out), deflate=True)
    doc.close()
    return out

# ============================================================
# WORD (.DOCX) BUILD — 100% EXACT REPLICA OF TEMPLATE.PDF
# ============================================================
EMU_PER_PT = 12700

def _pt_to_emu(val_pt):
    return int(round(float(val_pt) * EMU_PER_PT))

def _make_word_textbox_anchor_xml(doc_pr_id, x_pt, y_pt, w_pt, h_pt, text, size_pt=18, align="right", top_align=False, is_ltr=False):
    val = str(text or "").strip()
    if not val:
        return ""

    cx = max(127000, _pt_to_emu(w_pt))
    cy = max(127000, _pt_to_emu(h_pt))
    pos_x = _pt_to_emu(x_pt)
    pos_y = _pt_to_emu(y_pt)
    sz_half_pt = max(18, int(round(size_pt * 2)))
    jc = "center" if align == "center" else ("left" if align == "left" else "right")
    v_anchor = "t" if top_align else "ctr"
    rtl_xml = "" if is_ltr else "<w:rtl/>"
    bidi_xml = "" if is_ltr else "<w:bidi/>"

    paragraphs_xml = []
    for line in val.splitlines():
        paragraphs_xml.append(
            f'<w:p><w:pPr>{bidi_xml}<w:jc w:val="{jc}"/><w:spacing w:before="0" w:after="20"/></w:pPr>'
            f'<w:r><w:rPr><w:rFonts w:ascii="Sakkal Majalla" w:hAnsi="Sakkal Majalla" w:cs="Sakkal Majalla"/>'
            f'<w:sz w:val="{sz_half_pt}"/><w:szCs w:val="{sz_half_pt}"/><w:color w:val="141414"/>{rtl_xml}</w:rPr>'
            f'<w:t xml:space="preserve">{xml_escape(line)}</w:t></w:r></w:p>'
        )

    return (
        f'<w:r><mc:AlternateContent xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006">'
        f'<mc:Choice Requires="wps">'
        f'<w:drawing>'
        f'<wp:anchor distT="0" distB="0" distL="0" distR="0" simplePos="0" relativeHeight="{251680000 + doc_pr_id}" behindDoc="0" locked="0" layoutInCell="1" allowOverlap="1">'
        f'<wp:simplePos x="0" y="0"/>'
        f'<wp:positionH relativeFrom="page"><wp:posOffset>{pos_x}</wp:posOffset></wp:positionH>'
        f'<wp:positionV relativeFrom="page"><wp:posOffset>{pos_y}</wp:posOffset></wp:positionV>'
        f'<wp:extent cx="{cx}" cy="{cy}"/>'
        f'<wp:effectExtent l="0" t="0" r="0" b="0"/>'
        f'<wp:wrapNone/>'
        f'<wp:docPr id="{doc_pr_id}" name="FieldBox {doc_pr_id}"/>'
        f'<wp:cNvGraphicFramePr/>'
        f'<a:graphic xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">'
        f'<a:graphicData uri="http://schemas.microsoft.com/office/word/2010/wordprocessingShape">'
        f'<wps:wsp><wps:cNvSpPr txBox="1"/>'
        f'<wps:spPr><a:xfrm><a:off x="0" y="0"/><a:ext cx="{cx}" cy="{cy}"/></a:xfrm>'
        f'<a:prstGeom prst="rect"><a:avLst/></a:prstGeom><a:noFill/><a:ln><a:noFill/></a:ln></wps:spPr>'
        f'<wps:txbx><w:txbxContent>{"".join(paragraphs_xml)}</w:txbxContent></wps:txbx>'
        f'<wps:bodyPr rot="0" spcFirstLastPara="0" vertOverflow="overflow" horzOverflow="overflow" vert="horz" wrap="square" lIns="63500" tIns="25400" rIns="63500" bIns="25400" anchor="{v_anchor}"/>'
        f'</wps:wsp></a:graphicData></a:graphic></wp:anchor></w:drawing>'
        f'</mc:Choice></mc:AlternateContent></w:r>'
    )

def _make_word_image_anchor_xml(doc_pr_id, r_id, x_pt, y_pt, w_pt, h_pt):
    cx = max(127000, _pt_to_emu(w_pt))
    cy = max(127000, _pt_to_emu(h_pt))
    pos_x = _pt_to_emu(x_pt)
    pos_y = _pt_to_emu(y_pt)
    return (
        f'<w:r><w:drawing>'
        f'<wp:anchor distT="0" distB="0" distL="0" distR="0" simplePos="0" relativeHeight="{251670000 + doc_pr_id}" behindDoc="0" locked="0" layoutInCell="1" allowOverlap="1">'
        f'<wp:simplePos x="0" y="0"/>'
        f'<wp:positionH relativeFrom="page"><wp:posOffset>{pos_x}</wp:posOffset></wp:positionH>'
        f'<wp:positionV relativeFrom="page"><wp:posOffset>{pos_y}</wp:posOffset></wp:positionV>'
        f'<wp:extent cx="{cx}" cy="{cy}"/>'
        f'<wp:effectExtent l="0" t="0" r="0" b="0"/>'
        f'<wp:wrapNone/>'
        f'<wp:docPr id="{doc_pr_id}" name="ImageSlot {doc_pr_id}"/>'
        f'<wp:cNvGraphicFramePr><a:graphicFrameLocks xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" noChangeAspect="1"/></wp:cNvGraphicFramePr>'
        f'<a:graphic xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">'
        f'<a:graphicData uri="http://schemas.openxmlformats.org/drawingml/2006/picture">'
        f'<pic:pic xmlns:pic="http://schemas.openxmlformats.org/drawingml/2006/picture">'
        f'<pic:nvPicPr><pic:cNvPr id="{doc_pr_id}" name="ImageSlot {doc_pr_id}"/><pic:cNvPicPr/></pic:nvPicPr>'
        f'<pic:blipFill><a:blip r:embed="{r_id}"/><a:stretch><a:fillRect/></a:stretch></pic:blipFill>'
        f'<pic:spPr><a:xfrm><a:off x="0" y="0"/><a:ext cx="{cx}" cy="{cy}"/></a:xfrm>'
        f'<a:prstGeom prst="rect"><a:avLst/></a:prstGeom></pic:spPr>'
        f'</pic:pic></a:graphicData></a:graphic></wp:anchor></w:drawing></w:r>'
    )

def _collect_template_widget_rects():
    rects = {}
    if not TEMPLATE.exists():
        return rects
    doc = fitz.open(str(TEMPLATE))
    try:
        for pno in range(len(doc)):
            for w in list(doc[pno].widgets() or []):
                if w.field_name:
                    rects[(pno, w.field_name)] = fitz.Rect(w.rect)
    finally:
        doc.close()
    return rects

def _inject_runs_into_body_paragraph(doc_xml, p_index, runs_xml):
    if not runs_xml:
        return doc_xml
    body_start = doc_xml.find("<w:body>")
    if body_start == -1:
        return doc_xml
    pos = body_start + len("<w:body>")
    current_idx = 0
    while current_idx <= p_index:
        m_open = re.search(r"<w:p(?:\s[^>]*)?>", doc_xml[pos:])
        if not m_open:
            return doc_xml
        p_start = pos + m_open.start()
        # Find matching </w:p> accounting for nested <w:p> inside <w:txbxContent>
        depth = 0
        scan = p_start
        p_end = -1
        for tok in re.finditer(r"<(/?)w:p(?:\s[^>]*)?>", doc_xml[p_start:]):
            if tok.group(1) == "":
                depth += 1
            else:
                depth -= 1
                if depth == 0:
                    p_end = p_start + tok.start()
                    break
        if p_end == -1:
            return doc_xml
        if current_idx == p_index:
            return doc_xml[:p_end] + runs_xml + doc_xml[p_end:]
        pos = p_end + len("</w:p>")
        current_idx += 1
    return doc_xml

def build_word(form, files):
    word_tpl = _find_word_template()
    if not word_tpl:
        raise FileNotFoundError("Образец.docx (же word_template.docx) табылган жок.")

    widget_rects = _collect_template_widget_rects()
    form_dict = dict(form)
    if not (form_dict.get("class_name") or "").strip():
        form_dict["class_name"] = (form_dict.get("class") or "").strip()

    page_runs = {0: [], 1: [], 2: []}
    new_media = []
    new_rels = []

    with zipfile.ZipFile(str(word_tpl), "r") as zin:
        doc_xml = zin.read("word/document.xml").decode("utf-8")
        rels_xml = zin.read("word/_rels/document.xml.rels").decode("utf-8")
        ct_xml = zin.read("[Content_Types].xml").decode("utf-8")

        existing_rids = [int(x) for x in re.findall(r'Id="rId(\d+)"', rels_xml)]
        next_rid = (max(existing_rids) + 1) if existing_rids else 50
        existing_docprs = [int(x) for x in re.findall(r'<wp:docPr[^>]*\sid="(\d+)"', doc_xml)]
        next_docpr = (max(existing_docprs) + 1) if existing_docprs else 100

        # 1. Text fields (same TEXT mapping as build())
        for k, (p, f_name) in TEXT.items():
            value = (form_dict.get(k) or "").strip()
            rect = widget_rects.get((p, f_name))
            if not value or rect is None or p not in page_runs:
                continue
            top_align = k in ("impact", "notes")
            size_pt = 16 if k in ("impact", "notes") else 19
            page_runs[p].append(
                _make_word_textbox_anchor_xml(
                    next_docpr, rect.x0, rect.y0, rect.width, rect.height,
                    value, size_pt=size_pt, align="right", top_align=top_align
                )
            )
            next_docpr += 1

        # 2. Images (photo10, photo1, photo2, photo3)
        for k, (p, f_name) in IMAGES.items():
            if k in ("qr_code", "link_area"):
                continue
            rect = widget_rects.get((p, f_name))
            if k not in files or rect is None or p not in page_runs:
                continue
            img_bytes = files[k]
            if k == "photo10":
                img_bytes = prepare_photo10(img_bytes)
            im = Image.open(io.BytesIO(img_bytes)).convert("RGB")
            im = ImageOps.fit(
                im,
                (max(300, int(rect.width * 5)), max(300, int(rect.height * 5))),
                method=Image.Resampling.LANCZOS,
                centering=(0.5, 0.5),
            )
            buf = io.BytesIO()
            im.save(buf, "JPEG", quality=92)
            rid = f"rId{next_rid}"
            next_rid += 1
            media_name = f"media/word_slot_{k}.jpg"
            new_media.append((f"word/{media_name}", buf.getvalue()))
            new_rels.append(
                f'<Relationship Id="{rid}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image" Target="{media_name}"/>'
            )
            page_runs[p].append(
                _make_word_image_anchor_xml(next_docpr, rid, rect.x0, rect.y0, rect.width, rect.height)
            )
            next_docpr += 1

        # 3. QR code + Link text on Page 3 (p=2)
        link = (form_dict.get("link") or "").strip()
        if link:
            qr_rect = widget_rects.get((2, IMAGES["qr_code"][1]))
            if qr_rect is not None:
                qr_bytes = generate_qr_bytes(link)
                rid = f"rId{next_rid}"
                next_rid += 1
                media_name = "media/word_slot_qr.jpg"
                new_media.append((f"word/{media_name}", qr_bytes))
                new_rels.append(
                    f'<Relationship Id="{rid}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image" Target="{media_name}"/>'
                )
                page_runs[2].append(
                    _make_word_image_anchor_xml(next_docpr, rid, qr_rect.x0, qr_rect.y0, qr_rect.width, qr_rect.height)
                )
                next_docpr += 1

            link_rect = widget_rects.get((2, IMAGES["link_area"][1]))
            if link_rect is not None:
                page_runs[2].append(
                    _make_word_textbox_anchor_xml(
                        next_docpr, link_rect.x0, link_rect.y0, link_rect.width, link_rect.height,
                        link, size_pt=12, align="center", top_align=False, is_ltr=True
                    )
                )
                next_docpr += 1

        # Map PDF page index -> Body paragraph index in Образец.docx (0 -> 0, 1 -> 1, 2 -> 4)
        p_map = {0: 0, 1: 1, 2: 4}
        for pdf_p, body_p_idx in sorted(p_map.items(), key=lambda x: x[1], reverse=True):
            if page_runs[pdf_p]:
                doc_xml = _inject_runs_into_body_paragraph(doc_xml, body_p_idx, "".join(page_runs[pdf_p]))

        if new_rels:
            rels_xml = rels_xml.replace("</Relationships>", "".join(new_rels) + "</Relationships>")

        if 'Extension="jpg"' not in ct_xml and 'Extension="jpeg"' not in ct_xml:
            ct_xml = ct_xml.replace(
                "</Types>",
                '<Default Extension="jpg" ContentType="image/jpeg"/></Types>'
            )

        file_number = (form_dict.get("file_number") or "NO_NUMBER").strip()
        safe_file_number = "".join(c for c in file_number if c.isalnum() or c in ("-", "_")) or "NO_NUMBER"
        out = GENERATED / f"{safe_file_number}.docx"

        with zipfile.ZipFile(str(out), "w", zipfile.ZIP_DEFLATED) as zout:
            for item in zin.infolist():
                if item.filename == "word/document.xml":
                    zout.writestr(item, doc_xml.encode("utf-8"))
                elif item.filename == "word/_rels/document.xml.rels":
                    zout.writestr(item, rels_xml.encode("utf-8"))
                elif item.filename == "[Content_Types].xml":
                    zout.writestr(item, ct_xml.encode("utf-8"))
                else:
                    zout.writestr(item, zin.read(item.filename))
            for fname, fbytes in new_media:
                zout.writestr(fname, fbytes)

    return out

# ============================================================
# DATABASE SAVE
# ============================================================
def save_beneficiary(form_dict, pdf_filename):
    file_number = (form_dict.get("file_number") or "").strip()
    if not file_number:
        raise ValueError("Файл № киргизилиши керек.")

    conn = get_db()
    try:
        exists = conn.execute(
            "SELECT id FROM beneficiaries WHERE file_number = ?", (file_number,)
        ).fetchone()

        if exists:
            conn.execute("""
                UPDATE beneficiaries SET
                    sponsor = ?, beneficiary = ?, beneficiary_number = ?, internal_number = ?,
                    birth_date = ?, gender = ?, health = ?, class_name = ?, future_wish = ?,
                    impact = ?, notes = ?, link = ?, pdf_filename = ?, created_at = ?
                WHERE file_number = ?
            """, (
                form_dict.get("sponsor", ""),
                form_dict.get("beneficiary", ""),
                form_dict.get("beneficiary_number", ""),
                form_dict.get("internal_number", ""),
                form_dict.get("birth_date", ""),
                form_dict.get("gender", ""),
                form_dict.get("health", ""),
                form_dict.get("class_name", ""),
                form_dict.get("future_wish", ""),
                form_dict.get("impact", ""),
                form_dict.get("notes", ""),
                form_dict.get("link", ""),
                pdf_filename,
                datetime.now().isoformat(timespec="seconds"),
                file_number,
            ))
        else:
            conn.execute("""
                INSERT INTO beneficiaries (
                    file_number, sponsor, beneficiary, beneficiary_number, internal_number,
                    birth_date, gender, health, class_name, future_wish, impact, notes,
                    link, pdf_filename, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                file_number,
                form_dict.get("sponsor", ""),
                form_dict.get("beneficiary", ""),
                form_dict.get("beneficiary_number", ""),
                form_dict.get("internal_number", ""),
                form_dict.get("birth_date", ""),
                form_dict.get("gender", ""),
                form_dict.get("health", ""),
                form_dict.get("class_name", ""),
                form_dict.get("future_wish", ""),
                form_dict.get("impact", ""),
                form_dict.get("notes", ""),
                form_dict.get("link", ""),
                pdf_filename,
                datetime.now().isoformat(timespec="seconds"),
            ))
        conn.commit()
    finally:
        conn.close()

# ============================================================
# ROUTES
# ============================================================
@app.get("/")
def home():
    pdfs = sorted([p.name for p in GENERATED.glob("*.pdf")], reverse=True)
    return render_template("index.html", pdfs=pdfs)

@app.post("/api/takrir/save_link")
def takrir_save_link():
    data = request.get_json(silent=True) or {}
    file_number = str(data.get("file_number") or "").strip()
    link = str(data.get("link") or "").strip()
    person_name = str(data.get("person_name") or "").strip()
    curator = str(data.get("curator") or "").strip()
    if not file_number or not link:
        return jsonify(ok=False, error="Файл № же ссылка жок."), 400

    conn = get_db()
    try:
        conn.execute("""
            INSERT INTO takrir_links (file_number, link, person_name, curator, updated_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(file_number) DO UPDATE SET
                link = excluded.link,
                person_name = excluded.person_name,
                curator = excluded.curator,
                updated_at = excluded.updated_at
        """, (
            file_number,
            link,
            person_name,
            curator,
            datetime.now().isoformat(timespec="seconds"),
        ))
        conn.commit()
    finally:
        conn.close()
    return jsonify(ok=True)

@app.post("/api/takrir/sync_links")
def takrir_sync_links():
    data = request.get_json(silent=True) or {}
    items = data.get("items") or []
    conn = get_db()
    saved = 0
    try:
        now = datetime.now().isoformat(timespec="seconds")
        for item in items:
            fn = str(item.get("file_number") or "").strip()
            lk = str(item.get("link") or "").strip()
            if fn and lk:
                conn.execute("""
                    INSERT INTO takrir_links (file_number, link, person_name, curator, updated_at)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(file_number) DO UPDATE SET
                        link = excluded.link,
                        person_name = excluded.person_name,
                        curator = excluded.curator,
                        updated_at = excluded.updated_at
                """, (
                    fn,
                    lk,
                    str(item.get("person_name") or "").strip(),
                    str(item.get("curator") or "").strip(),
                    now,
                ))
                saved += 1
        conn.commit()
    finally:
        conn.close()
    return jsonify(ok=True, saved=saved)

@app.post("/api/takrir/delete_link")
def takrir_delete_link():
    data = request.get_json(silent=True) or {}
    file_number = str(data.get("file_number") or "").strip()
    if file_number:
        conn = get_db()
        try:
            conn.execute("DELETE FROM takrir_links WHERE file_number = ?", (file_number,))
            conn.commit()
        finally:
            conn.close()
    return jsonify(ok=True)

@app.get("/api/takrir/get_link")
def takrir_get_link():
    file_number = (request.args.get("file_number") or "").strip()
    if not file_number:
        return jsonify(ok=False)

    conn = get_db()
    try:
        row = conn.execute(
            "SELECT link, person_name, curator FROM takrir_links WHERE file_number = ?",
            (file_number,)
        ).fetchone()
        if not row:
            row = conn.execute(
                "SELECT link, beneficiary AS person_name, '' AS curator FROM beneficiaries WHERE file_number = ? AND link != ''",
                (file_number,)
            ).fetchone()
    finally:
        conn.close()

    if row and row["link"]:
        return jsonify(ok=True, link=row["link"], person_name=row["person_name"] or "")
    return jsonify(ok=False)

@app.post("/api/generate")
def generate():
    try:
        files = {}
        for k in ("photo10", "photo1", "photo2", "photo3"):
            f = request.files.get(k)
            if f and f.filename:
                files[k] = f.read()

        form_dict = dict(request.form)
        if not (form_dict.get("class_name") or "").strip():
            form_dict["class_name"] = (form_dict.get("class") or "").strip()

        file_number = (form_dict.get("file_number") or "").strip()
        if not file_number:
            return jsonify(ok=False, error="Файл № киргизиңиз."), 400

        out = build(request.form, files)
        try:
            save_beneficiary(form_dict, out.name)
        except Exception as e:
            out.unlink(missing_ok=True)
            return jsonify(ok=False, error=str(e)), 400

        return jsonify(
            ok=True,
            download=url_for("download", filename=out.name),
            file_number=file_number,
        )
    except Exception as e:
        return jsonify(ok=False, error=str(e)), 500

@app.post("/api/generate_word")
def generate_word():
    try:
        files = {}
        for k in ("photo10", "photo1", "photo2", "photo3"):
            f = request.files.get(k)
            if f and f.filename:
                files[k] = f.read()

        form_dict = dict(request.form)
        if not (form_dict.get("class_name") or "").strip():
            form_dict["class_name"] = (form_dict.get("class") or "").strip()

        file_number = (form_dict.get("file_number") or "").strip()
        if not file_number:
            return jsonify(ok=False, error="Файл № киргизиңиз."), 400

        out = build_word(request.form, files)
        return jsonify(
            ok=True,
            download=url_for("download", filename=out.name),
            file_number=file_number,
        )
    except Exception as e:
        return jsonify(ok=False, error=str(e)), 500

@app.get("/api/search")
def search():
    file_number = (request.args.get("file_number") or "").strip()
    if not file_number:
        return jsonify(ok=False, error="Файл № жазыңыз."), 400

    conn = get_db()
    row = conn.execute(
        "SELECT * FROM beneficiaries WHERE file_number = ?", (file_number,)
    ).fetchone()
    conn.close()

    if not row:
        return jsonify(ok=False, error=f"Файл № {file_number} табылган жок."), 404

    data = dict(row)
    if data.get("pdf_filename"):
        data["pdf_url"] = url_for("download", filename=data["pdf_filename"])

    return jsonify(ok=True, beneficiary=data)

@app.get("/download/<path:filename>")
def download(filename):
    return send_from_directory(GENERATED, filename, as_attachment=True)

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000, debug=True)
