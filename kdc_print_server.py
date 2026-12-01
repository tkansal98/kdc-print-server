"""
KDC DICOM Print Server
======================
Receives DICOM Print jobs (Basic Grayscale / Color Print Management) from a
CT/MRI console (e.g. GE BrightSpeed / ADW) and prints each film on an ordinary
Windows printer such as the Epson EcoTank L18050 (A3).

Run:  python kdc_print_server.py            (uses config.ini next to this file)
      python kdc_print_server.py --no-print (save images only, for testing)
"""

import argparse
import configparser
import datetime as dt
import logging
import os
import queue
import shutil
import sys
import threading
import time
from logging.handlers import RotatingFileHandler

import numpy as np
from PIL import Image, ImageDraw, ImageFont
from pydicom.dataset import Dataset
from pydicom.uid import generate_uid
from pynetdicom import AE, evt
from pynetdicom.sop_class import (
    BasicColorImageBox,
    BasicColorPrintManagementMeta,
    BasicFilmBox,
    BasicFilmSession,
    BasicGrayscaleImageBox,
    BasicGrayscalePrintManagementMeta,
    Printer,
    PrinterInstance,
    Verification,
)

APP_DIR = os.path.dirname(os.path.abspath(sys.executable if getattr(sys, "frozen", False) else __file__))
VERSION = "1.5"

# Paper sizes in mm (portrait) and the matching Windows DMPAPER_* code.
# None = no standard Windows code; sent to the driver as a custom (user-defined) size.
PAPERS = {
    # 13 in is 330.2 mm, but the Epson L18050 accepts at most 329 mm width (A3+),
    # and silently falls back to A4 width if asked for more.
    "13X17": ((329.0, 431.8), None),
    "14X17": ((355.6, 431.8), None),
    "A3": ((297.0, 420.0), 8),
    "A4": ((210.0, 297.0), 9),
    "A3+": ((329.0, 483.0), 8),       # printer driver may expose this as a custom size
    "11X17": ((279.4, 431.8), 3),
    "LETTER": ((215.9, 279.4), 1),
}

log = logging.getLogger("kdc-print")


# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------
DEFAULT_CONFIG = """
[dicom]
ae_title = EPSON_A3
port = 104
require_called_ae = no

[printer]
name =
paper = 13X17
paper_width_mm =
paper_height_mm =
set_paper_size = yes
orientation = auto
ask_paper = no
paper_choices = 13X17, A3, A4
ask_timeout = 20
ask_remember_seconds = 60
auto_print = yes
max_copies = 5

[windows_printers]
13X17 =
A4 =

[paper_by_ae]
EPSON_13X17 = 13X17
EPSON_A4 = A4

[paper_by_film_size]
14INX17IN = 13X17
A4 = A4
8INX10IN = A4
8_5INX11IN = A4
A3 = A3

[page]
dpi = 300
background = white
margin_mm = 1
gap_mm = 1.5
header_text = Kansal Diagnostic Centre, Amritsar
header_height_mm = 7
show_datetime = yes

[output]
folder = prints
save_png = yes
save_pdf = no
keep_days = 30

[image_print]
header = no

[hotfolder]
enabled = yes
folder = print_inbox

[http]
enabled = yes
port = 8765
token =
"""


def load_config(path):
    cfg = configparser.ConfigParser()
    cfg.read_string(DEFAULT_CONFIG)
    if os.path.exists(path):
        cfg.read(path, encoding="utf-8")
    else:
        with open(path, "w", encoding="utf-8") as f:
            f.write(DEFAULT_CONFIG.lstrip())
    return cfg


# --------------------------------------------------------------------------
# Image handling
# --------------------------------------------------------------------------
def dataset_to_image(item, polarity="NORMAL"):
    """Convert a Basic Grayscale/Color Image Sequence item to a PIL image."""
    rows, cols = int(item.Rows), int(item.Columns)
    spp = int(getattr(item, "SamplesPerPixel", 1))
    ba = int(getattr(item, "BitsAllocated", 8))
    bs = int(getattr(item, "BitsStored", ba))
    pi = str(getattr(item, "PhotometricInterpretation", "MONOCHROME2")).upper()
    raw = item.PixelData

    if spp == 3:
        arr = np.frombuffer(raw, dtype=np.uint8)[: rows * cols * 3]
        if int(getattr(item, "PlanarConfiguration", 0)) == 1:
            arr = arr.reshape(3, rows, cols).transpose(1, 2, 0)
        else:
            arr = arr.reshape(rows, cols, 3)
        img = Image.fromarray(np.ascontiguousarray(arr), "RGB")
    else:
        if ba == 16:
            arr = np.frombuffer(raw, dtype="<u2")[: rows * cols].reshape(rows, cols)
            maxval = (1 << bs) - 1
            arr = (arr & maxval).astype(np.float32) * (255.0 / maxval)
            arr = np.clip(arr + 0.5, 0, 255).astype(np.uint8)
        else:
            arr = np.frombuffer(raw, dtype=np.uint8)[: rows * cols].reshape(rows, cols)
        if pi == "MONOCHROME1":
            arr = 255 - arr
        img = Image.fromarray(np.ascontiguousarray(arr), "L")

    if str(polarity).upper() == "REVERSE":
        img = Image.eval(img, lambda v: 255 - v)
    return img


# --------------------------------------------------------------------------
# Ordinary image files (JPG, PNG, TIFF, BMP, DICOM ...)
# --------------------------------------------------------------------------
IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".tif", ".tiff", ".bmp", ".gif", ".webp", ".dcm", ".dicom", ".pdf"}
PDF_DPI = 400  # resolution PDF pages are rendered at before fitting to the sheet


def _dicom_file_to_image(path):
    import pydicom
    ds = pydicom.dcmread(path)
    arr = ds.pixel_array
    if arr.ndim == 4 or (arr.ndim == 3 and int(getattr(ds, "SamplesPerPixel", 1)) == 1):
        arr = arr[0]  # multi-frame: first frame
    if int(getattr(ds, "SamplesPerPixel", 1)) == 3:
        return Image.fromarray(np.ascontiguousarray(arr.astype(np.uint8)), "RGB")
    try:
        from pydicom.pixels import apply_modality_lut, apply_voi_lut
    except ImportError:
        from pydicom.pixel_data_handlers.util import apply_modality_lut, apply_voi_lut
    a = apply_modality_lut(arr, ds).astype(np.float32)
    if "WindowCenter" in ds or "VOILUTSequence" in ds:
        a = apply_voi_lut(a, ds).astype(np.float32)
    lo, hi = float(np.percentile(a, 0.5)), float(np.percentile(a, 99.5))
    if hi <= lo:
        lo, hi = float(a.min()), float(a.max()) + 1
    a = np.clip((a - lo) / (hi - lo) * 255.0, 0, 255).astype(np.uint8)
    if str(getattr(ds, "PhotometricInterpretation", "")).upper() == "MONOCHROME1":
        a = 255 - a
    return Image.fromarray(a, "L")


def load_image_file(path):
    """Open any image file as an RGB or L PIL image, upright."""
    from PIL import ImageOps
    ext = os.path.splitext(path)[1].lower()
    if ext in (".dcm", ".dicom"):
        return _dicom_file_to_image(path)
    try:
        img = Image.open(path)
        img.load()
    except Exception:
        if _is_dicom(path):  # DICOM files often have no extension
            return _dicom_file_to_image(path)
        raise ValueError("not a supported file type (use JPG, PNG, TIFF, BMP, PDF or DICOM)")
    img = ImageOps.exif_transpose(img)
    if img.mode in ("RGBA", "LA", "P"):
        img = img.convert("RGBA")
        bg = Image.new("RGB", img.size, (255, 255, 255))
        bg.paste(img, mask=img.split()[-1])
        return bg
    if img.mode.startswith("I"):  # 16-bit greyscale PNG/TIFF
        a = np.asarray(img, dtype=np.float32)
        a = (a - a.min()) * (255.0 / max(1.0, float(a.max() - a.min())))
        return Image.fromarray(a.astype(np.uint8), "L")
    if img.mode not in ("RGB", "L"):
        img = img.convert("RGB")
    return img


def _is_dicom(path):
    with open(path, "rb") as f:
        head = f.read(132)
    return head[128:132] == b"DICM"


def _pdf_pages(path):
    import pypdfium2 as pdfium
    pdf = pdfium.PdfDocument(path)
    try:
        for i in range(len(pdf)):
            page = pdf[i]
            bmp = page.render(scale=PDF_DPI / 72, fill_color=(255, 255, 255, 255))
            yield bmp.to_pil().convert("RGB")
            page.close()
    finally:
        pdf.close()


def load_pages(path):
    """All printable pages of a file: one for an image, one per page for a PDF."""
    if os.path.splitext(path)[1].lower() == ".pdf":
        return list(_pdf_pages(path))
    with open(path, "rb") as f:
        if f.read(5) == b"%PDF-":
            return list(_pdf_pages(path))
    return [load_image_file(path)]


def image_film(img, paper, cfg, source="file"):
    """Wrap one image as a 1x1 'film' so it goes through the normal print path."""
    attrs = Dataset()
    attrs.ImageDisplayFormat = "STANDARD\\1,1"
    attrs.FilmOrientation = "PORTRAIT"  # orientation=auto turns wide images landscape
    attrs.MagnificationType = "CUBIC"
    plain = not cfg["image_print"].getboolean("header", False)
    return {"attrs": attrs, "paper": paper, "plain": plain, "called": "FILE", "calling": source,
            "boxes": [{"pos": 1, "image": img, "mag": None}]}


def parse_display_format(fmt):
    """Return (kind, counts) for an Image Display Format.

    kind 'row': counts[i] = number of images in row i
    kind 'col': counts[i] = number of images in column i
    """
    fmt = (fmt or "STANDARD\\1,1").upper().replace(" ", "")
    parts = fmt.split("\\")
    kind, args = parts[0], parts[1] if len(parts) > 1 else ""
    try:
        if kind == "STANDARD":
            c, r = (int(x) for x in args.split(","))
            return "row", [c] * r
        if kind == "ROW":
            return "row", [int(x) for x in args.split(",")]
        if kind == "COL":
            return "col", [int(x) for x in args.split(",")]
    except ValueError:
        pass
    log.warning("Unsupported display format %r, using 1x1", fmt)
    return "row", [1]


def layout_cells(fmt, x0, y0, w, h, gap):
    """Return a list of (x, y, w, h) cells in Image Box Position order."""
    kind, counts = parse_display_format(fmt)
    cells = []
    n = len(counts)
    if kind == "row":
        rh = (h - gap * (n - 1)) / n
        for i, c in enumerate(counts):
            cw = (w - gap * (c - 1)) / c
            for j in range(c):
                cells.append((x0 + j * (cw + gap), y0 + i * (rh + gap), cw, rh))
    else:
        cw = (w - gap * (n - 1)) / n
        for j, r in enumerate(counts):
            rh = (h - gap * (r - 1)) / r
            for i in range(r):
                cells.append((x0 + j * (cw + gap), y0 + i * (rh + gap), cw, rh))
    return cells


def count_boxes(fmt):
    return sum(parse_display_format(fmt)[1])


RESAMPLE = {
    "REPLICATE": Image.NEAREST,
    "BILINEAR": Image.BILINEAR,
    "CUBIC": Image.BICUBIC,
    "NONE": Image.BICUBIC,
}


def _font(size):
    for name in ("arialbd.ttf", "arial.ttf", "DejaVuSans-Bold.ttf", "DejaVuSans.ttf"):
        try:
            return ImageFont.truetype(name, size)
        except OSError:
            continue
    return ImageFont.load_default()


def paper_size(cfg, name=None):
    """Return (name, (width_mm, height_mm), windows_code_or_None) in portrait."""
    pr = cfg["printer"]
    name = (name or pr.get("paper", "13X17")).strip().upper().replace(" ", "")
    w, h = pr.get("paper_width_mm", "").strip(), pr.get("paper_height_mm", "").strip()
    if name == "CUSTOM":
        try:
            w, h = float(w), float(h)
            return "CUSTOM", (min(w, h), max(w, h)), None
        except ValueError:
            log.warning("paper_width_mm / paper_height_mm are not numbers; using 13X17")
            name = "13X17"
    if name not in PAPERS:
        log.warning("Unknown paper %r; using 13X17", name)
        name = "13X17"
    dims, code = PAPERS[name]
    return name, dims, code


def choose_paper(cfg, called_ae, film_size_id):
    """Pick the paper for a film: by the AE title the CT sent it to, then by the
    CT's film size, then the default [printer] paper."""
    ae = (called_ae or "").strip().lower()
    if cfg.has_section("paper_by_ae") and ae and cfg["paper_by_ae"].get(ae, "").strip():
        return cfg["paper_by_ae"][ae].strip().upper(), f"AE title {called_ae.strip()}"
    size = (film_size_id or "").strip().lower()
    if cfg.has_section("paper_by_film_size") and size and cfg["paper_by_film_size"].get(size, "").strip():
        return cfg["paper_by_film_size"][size].strip().upper(), f"film size {film_size_id}"
    return paper_size(cfg)[0], "default"


def render_film(film, cfg, film_no=1, page_mm=None):
    """Compose one film box into a page-sized PIL image.
    page_mm = (width, height) portrait in mm; default is the chosen paper size."""
    pg = cfg["page"]
    if page_mm:
        pw_mm, ph_mm = page_mm
    else:
        _, (pw_mm, ph_mm), _ = paper_size(cfg, film.get("paper"))

    orient = cfg["printer"].get("orientation", "auto").lower()
    if orient == "auto":
        orient = str(film["attrs"].get("FilmOrientation", "PORTRAIT")).lower()
        # A single wide image (e.g. an X-ray taken landscape) fills the sheet
        # better on a landscape page, whatever the console asked for.
        imgs = [b["image"] for b in film["boxes"] if b.get("image") is not None]
        if len(film["boxes"]) == 1 and len(imgs) == 1:
            w, h = imgs[0].size
            orient = "landscape" if w > h * 1.05 else ("portrait" if h > w * 1.05 else orient)
    landscape = orient.startswith("land")
    if landscape:
        pw_mm, ph_mm = ph_mm, pw_mm

    dpi = pg.getint("dpi", 300)
    mm = dpi / 25.4
    W, H = int(pw_mm * mm), int(ph_mm * mm)
    dark = pg.get("background", "white").lower() != "white"
    bg, fg = (0, (235, 235, 235)) if dark else (255, (20, 20, 20))
    page = Image.new("RGB", (W, H), (bg, bg, bg))
    draw = ImageDraw.Draw(page)

    margin = pg.getfloat("margin_mm", 4) * mm
    gap = pg.getfloat("gap_mm", 1.5) * mm

    header = pg.get("header_text", "").strip()
    show_dt = pg.getboolean("show_datetime", True)
    if film.get("plain"):  # an ordinary image file, not a CT film
        header, show_dt = "", False
    hh = pg.getfloat("header_height_mm", 7) * mm if (header or show_dt) else 0
    if hh:
        font = _font(int(hh * 0.6))
        ty = margin + hh * 0.15
        if header:
            draw.text((margin, ty), header, fill=fg, font=font)
        if show_dt:
            stamp = dt.datetime.now().strftime("%d-%b-%Y %H:%M") + f"   Film {film_no}"
            tw = draw.textlength(stamp, font=font)
            draw.text((W - margin - tw, ty), stamp, fill=fg, font=font)

    area_y = margin + hh
    cells = layout_cells(film["attrs"].get("ImageDisplayFormat", "STANDARD\\1,1"),
                         margin, area_y, W - 2 * margin, H - area_y - margin, gap)
    film_mag = str(film["attrs"].get("MagnificationType", "CUBIC")).upper()

    for box in film["boxes"]:
        img = box.get("image")
        pos = box.get("pos")
        if img is None or not pos or pos > len(cells):
            continue
        x, y, cw, ch = cells[pos - 1]
        scale = min(cw / img.width, ch / img.height)
        nw, nh = max(1, int(img.width * scale)), max(1, int(img.height * scale))
        mag = str(box.get("mag") or film_mag).upper()
        im = img.resize((nw, nh), RESAMPLE.get(mag, Image.BICUBIC)).convert("RGB")
        page.paste(im, (int(x + (cw - nw) / 2), int(y + (ch - nh) / 2)))
    return page, landscape


# --------------------------------------------------------------------------
# Printing (Windows GDI) and saving
# --------------------------------------------------------------------------
def _user_devmode(win32print, h):
    """The printer settings this Windows user picked in Printing Preferences
    (falls back to the printer-wide defaults)."""
    for level in (9, 8, 2):
        try:
            dm = win32print.GetPrinter(h, level).get("pDevMode")
            if dm is not None:
                return dm, level
        except Exception:
            continue
    return None, 0


def _ensure_form(win32print, h, form_name, w_mm, h_mm):
    """Create (or correct) a Windows paper form such as '13x17'."""
    w, hgt = int(w_mm * 1000), int(h_mm * 1000)  # thousandths of a mm
    form = {"Flags": 0, "Name": form_name, "Size": {"cx": w, "cy": hgt},
            "ImageableArea": {"left": 0, "top": 0, "right": w, "bottom": hgt}}
    try:
        for f in win32print.EnumForms(h):
            if f["Name"].lower() == form_name.lower():
                size = f.get("Size", {})
                if abs(size.get("cx", 0) - w) > 500 or abs(size.get("cy", 0) - hgt) > 500:
                    form["Name"] = f["Name"]
                    win32print.SetForm(h, f["Name"], form)
                    log.info("Corrected Windows paper form '%s' to %.1f x %.1f mm", f["Name"], w_mm, h_mm)
                return f["Name"]
        win32print.AddForm(h, form)
        log.info("Created Windows paper form '%s' (%.1f x %.1f mm)", form_name, w_mm, h_mm)
        return form_name
    except Exception as e:
        log.warning("Could not create/update paper form '%s': %s", form_name, e)
        return None


def print_windows(film, cfg, copies, jobname, film_no):
    """Print one film. The page is built to fill the paper the driver actually
    reports, so it is never shrunk onto a smaller sheet. Returns the page image."""
    import win32con
    import win32gui
    import win32print
    import win32ui
    from PIL import ImageWin

    paper, (w_mm, h_mm), code = paper_size(cfg, film.get("paper"))
    mapped = ""
    if cfg.has_section("windows_printers"):
        mapped = cfg["windows_printers"].get(paper.lower(), "").strip()
    name = mapped or cfg["printer"].get("name", "").strip() or win32print.GetDefaultPrinter()
    # A printer set up just for this paper already has the right size as its
    # default, so we leave its settings alone.
    change_paper = not mapped and cfg["printer"].getboolean("set_paper_size", True)

    h = win32print.OpenPrinter(name)
    try:
        devmode, level = _user_devmode(win32print, h)
        if devmode is not None and change_paper:
            # Always ask for portrait; landscape films are rotated by us.
            devmode.Orientation = win32con.DMORIENT_PORTRAIT
            devmode.Fields |= win32con.DM_ORIENTATION
            if code:
                devmode.PaperSize = code
                devmode.Fields |= win32con.DM_PAPERSIZE
            else:
                form = f"{paper.lower()}" if paper != "CUSTOM" else f"{w_mm:.0f}x{h_mm:.0f}mm"
                form = _ensure_form(win32print, h, form, w_mm, h_mm)
                if form:
                    devmode.FormName = form
                    devmode.Fields |= win32con.DM_FORMNAME
                devmode.PaperSize = 256  # DMPAPER_USER
                devmode.PaperWidth = int(round(w_mm * 10))
                devmode.PaperLength = int(round(h_mm * 10))
                devmode.Fields |= (win32con.DM_PAPERSIZE | win32con.DM_PAPERWIDTH
                                   | win32con.DM_PAPERLENGTH)
            try:  # let the Epson driver merge/validate our changes
                win32print.DocumentProperties(0, h, name, devmode, devmode,
                                              win32con.DM_IN_BUFFER | win32con.DM_OUT_BUFFER)
            except Exception as e:
                log.debug("DocumentProperties: %s", e)
    finally:
        win32print.ClosePrinter(h)

    hdc = win32gui.CreateDC("WINSPOOL", name, devmode)
    dc = win32ui.CreateDCFromHandle(hdc)
    try:
        dpx, dpy = dc.GetDeviceCaps(win32con.LOGPIXELSX), dc.GetDeviceCaps(win32con.LOGPIXELSY)
        pw, ph = dc.GetDeviceCaps(win32con.HORZRES), dc.GetDeviceCaps(win32con.VERTRES)
        phys_w = dc.GetDeviceCaps(win32con.PHYSICALWIDTH) / dpx * 25.4
        phys_h = dc.GetDeviceCaps(win32con.PHYSICALHEIGHT) / dpy * 25.4
        area_w, area_h = pw / dpx * 25.4, ph / dpy * 25.4
        log.info("Driver page: %.0f x %.0f mm (printable %.0f x %.0f mm), wanted %s %.0f x %.0f mm",
                 phys_w, phys_h, area_w, area_h, paper, w_mm, h_mm)
        if abs(min(phys_w, phys_h) - w_mm) > 8 or abs(max(phys_w, phys_h) - h_mm) > 5:
            log.warning("The Epson driver gave a different paper size than %s. Load that size "
                        "or select it in Printing Preferences; printing to fill the driver's page.",
                        paper)

        # Build the page to exactly fill the printable area (portrait or landscape
        # as the film wants), then rotate if the driver page is the other way.
        page, landscape = render_film(film, cfg, film_no,
                                      page_mm=(min(area_w, area_h), max(area_w, area_h)))
        img = page
        if (img.width > img.height) != (pw > ph):
            img = img.rotate(90, expand=True)
        dib = ImageWin.Dib(img)
        dc.StartDoc(jobname)
        for _ in range(copies):
            dc.StartPage()
            dib.draw(dc.GetHandleOutput(), (0, 0, pw, ph))
            dc.EndPage()
        dc.EndDoc()
    finally:
        dc.DeleteDC()
    log.info("Sent to printer '%s' (%s, %s, %d copies, settings level %d)", name, paper,
             "landscape" if landscape else "portrait", copies, level)
    return page


class PaperAsker:
    """Small always-on-top window on the print PC that asks which paper to use.

    The suggested paper (from the AE title / film size) is highlighted and is
    used automatically if nobody answers within ask_timeout seconds. The answer
    is reused for further films from the same machine for ask_remember_seconds,
    so a 10-film CT series asks only once."""

    def __init__(self, cfg):
        pr = cfg["printer"]
        self.timeout = max(3, pr.getint("ask_timeout", 20))
        self.remember = pr.getint("ask_remember_seconds", 60)
        self.choices = [c.strip().upper() for c in pr.get("paper_choices", "13X17, A3, A4").split(",")
                        if c.strip()]
        self.q = queue.Queue()
        self.root = None
        self.last = {}  # (calling, called) -> (paper or None, time)
        self.enabled = pr.getboolean("ask_paper", False)
        if self.enabled:
            try:
                import tkinter  # noqa: F401
            except Exception:
                log.warning("No GUI available; paper will not be asked")
                self.enabled = False

    # ---- called from the print worker thread
    def ask(self, film, suggested, film_no):
        if not self.enabled or self.root is None:
            return suggested
        key = (film.get("calling", ""), film.get("called", ""))
        prev = self.last.get(key)
        if prev and time.time() - prev[1] < self.remember:
            self.last[key] = (prev[0], time.time())
            return prev[0]
        done, box = threading.Event(), {"paper": suggested}
        self.q.put((film, suggested, film_no, done, box))
        done.wait()
        self.last[key] = (box["paper"], time.time())
        return box["paper"]

    # ---- main thread
    def run(self):
        import tkinter as tk
        self.tk = tk
        self.root = tk.Tk()
        self.root.withdraw()
        self.root.after(200, self._poll)
        self.root.mainloop()

    def _poll(self):
        try:
            while True:
                self._dialog(*self.q.get_nowait())
        except queue.Empty:
            pass
        self.root.after(200, self._poll)

    def _dialog(self, film, suggested, film_no, done, box):
        tk = self.tk
        from PIL import ImageTk
        win = tk.Toplevel(self.root)
        win.title("KDC DICOM Print")
        win.attributes("-topmost", True)
        win.resizable(False, False)
        win.configure(padx=16, pady=12)
        finished = {"v": False}

        def finish(paper):
            if finished["v"]:
                return
            finished["v"] = True
            box["paper"] = paper
            log.info("Paper chosen for film #%d: %s", film_no, paper or "CANCELLED")
            win.destroy()
            done.set()

        n = len(film["boxes"])
        src = film.get("calling") or "scanner"
        tk.Label(win, text=f"Print film {film_no} from {src}", font=("Segoe UI", 13, "bold")).pack(anchor="w")
        tk.Label(win, text=f"{n} image{'s' if n != 1 else ''}  •  sent to {film.get('called', '')}",
                 font=("Segoe UI", 10)).pack(anchor="w", pady=(0, 8))
        try:
            thumb, _ = render_film(film, _thumb_cfg(self_cfg=film.get("_cfg")), film_no)
            thumb.thumbnail((220, 220))
            photo = ImageTk.PhotoImage(thumb)
            lbl = tk.Label(win, image=photo, bd=1, relief="solid")
            lbl.image = photo
            lbl.pack(pady=(0, 10))
        except Exception:
            pass

        tk.Label(win, text="Which paper is loaded?", font=("Segoe UI", 11)).pack(anchor="w")
        row = tk.Frame(win)
        row.pack(fill="x", pady=6)
        for paper in self.choices:
            is_sug = paper == suggested
            tk.Button(row, text=paper.replace("X", " x ") if paper[0].isdigit() else paper,
                      width=10, height=2,
                      font=("Segoe UI", 12, "bold" if is_sug else "normal"),
                      bg="#2b6cb0" if is_sug else "#e2e8f0", fg="white" if is_sug else "black",
                      command=lambda p=paper: finish(p)).pack(side="left", padx=4)
        tk.Button(row, text="Don't print", width=10, height=2,
                  command=lambda: finish(None)).pack(side="left", padx=(16, 4))
        countdown = tk.Label(win, font=("Segoe UI", 9), fg="#555")
        countdown.pack(anchor="w")
        win.protocol("WM_DELETE_WINDOW", lambda: finish(None))

        remaining = {"s": self.timeout}

        def tick():
            if finished["v"]:
                return
            if remaining["s"] <= 0:
                finish(suggested)
                return
            countdown.config(text=f"Printing on {suggested} in {remaining['s']} s if nothing is chosen")
            remaining["s"] -= 1
            win.after(1000, tick)

        tick()
        win.update_idletasks()
        x = (win.winfo_screenwidth() - win.winfo_width()) // 2
        y = (win.winfo_screenheight() - win.winfo_height()) // 3
        win.geometry(f"+{x}+{y}")
        win.lift()
        win.focus_force()


def _thumb_cfg(self_cfg=None):
    """A light config for drawing the small preview quickly."""
    c = configparser.ConfigParser()
    c.read_string(DEFAULT_CONFIG)
    c["page"]["dpi"] = "40"
    c["page"]["header_text"] = ""
    c["page"]["show_datetime"] = "no"
    return c


class PrintWorker(threading.Thread):
    def __init__(self, cfg, do_print, asker=None):
        super().__init__(daemon=True)
        self.cfg, self.do_print, self.asker = cfg, do_print, asker
        self.q = queue.Queue()
        self.out_root = cfg["output"].get("folder", "prints")
        if not os.path.isabs(self.out_root):
            self.out_root = os.path.join(APP_DIR, self.out_root)

    def submit(self, film, copies, film_no):
        self.q.put((film, copies, film_no))

    def run(self):
        while True:
            film, copies, film_no = self.q.get()
            try:
                self.handle(film, copies, film_no)
            except Exception:
                log.exception("Failed to render/print film")

    def handle(self, film, copies, film_no):
        if self.asker is not None and not film.get("no_ask"):
            paper = self.asker.ask(film, film.get("paper"), film_no)
            if paper is None:
                log.info("Film #%d not printed (cancelled on the print PC)", film_no)
                return
            film["paper"] = paper
        page = None
        if self.do_print and self.cfg["printer"].getboolean("auto_print", True):
            if sys.platform == "win32":
                page = print_windows(film, self.cfg, copies, f"DICOM film {film_no}", film_no)
            else:
                log.warning("Printing is only supported on Windows; image saved only")
        if page is None:
            page, _ = render_film(film, self.cfg, film_no)

        out = self.cfg["output"]
        day = os.path.join(self.out_root, dt.date.today().isoformat())
        os.makedirs(day, exist_ok=True)
        stem = os.path.join(day, dt.datetime.now().strftime("%H%M%S_%f")[:-3] + f"_film{film_no}")
        dpi = self.cfg["page"].getint("dpi", 300)
        if out.getboolean("save_png", True):
            page.save(stem + ".png", dpi=(dpi, dpi), optimize=False, compress_level=3)
            log.info("Saved %s.png", stem)
        if out.getboolean("save_pdf", False):
            page.save(stem + ".pdf", resolution=dpi)
            log.info("Saved %s.pdf", stem)

    def cleanup_old(self):
        keep = self.cfg["output"].getint("keep_days", 30)
        if keep <= 0 or not os.path.isdir(self.out_root):
            return
        cutoff = dt.date.today() - dt.timedelta(days=keep)
        for d in os.listdir(self.out_root):
            try:
                if dt.date.fromisoformat(d) < cutoff:
                    shutil.rmtree(os.path.join(self.out_root, d), ignore_errors=True)
            except ValueError:
                continue


class HotFolder(threading.Thread):
    """Prints image files dropped into print_inbox (default paper) or into
    print_inbox\\<PAPER>\\ (e.g. print_inbox\\A4). Printed files are moved to
    print_inbox\\printed\\<date>, unreadable ones to print_inbox\\failed."""

    def __init__(self, cfg, worker):
        super().__init__(daemon=True)
        self.cfg, self.worker = cfg, worker
        root = cfg["hotfolder"].get("folder", "print_inbox")
        self.root = root if os.path.isabs(root) else os.path.join(APP_DIR, root)
        choices = [c.strip().upper() for c in cfg["printer"].get("paper_choices", "13X17, A3, A4").split(",")]
        self.papers = [p for p in dict.fromkeys(choices + [paper_size(cfg)[0]]) if p]
        self.seen = {}  # path -> (size, mtime)
        self.counter = 0

    def run(self):
        for d in [self.root] + [os.path.join(self.root, p) for p in self.papers]:
            os.makedirs(d, exist_ok=True)
        log.info("Hot folder: drop images into %s (or its %s subfolders)",
                 self.root, ", ".join(self.papers))
        while True:
            try:
                self.scan()
            except Exception:
                log.exception("Hot folder scan failed")
            time.sleep(2)

    def scan(self):
        jobs = [(self.root, paper_size(self.cfg)[0])]
        jobs += [(os.path.join(self.root, p), p) for p in self.papers]
        current = set()
        for folder, paper in jobs:
            if not os.path.isdir(folder):
                continue
            for name in sorted(os.listdir(folder)):
                path = os.path.join(folder, name)
                if not os.path.isfile(path) or name.startswith(("~", ".")):
                    continue
                current.add(path)
                st = os.stat(path)
                sig = (st.st_size, st.st_mtime)
                if self.seen.get(path) != sig:  # still being copied; wait one more scan
                    self.seen[path] = sig
                    continue
                del self.seen[path]
                current.discard(path)
                self.take(path, paper, folder != self.root)
        for p in list(self.seen):
            if p not in current:
                del self.seen[p]

    def take(self, path, paper, folder_paper=False):
        sub = "printed"
        try:
            pages = load_pages(path)
            log.info("Hot folder: %s (%d page%s) -> paper %s", os.path.basename(path),
                     len(pages), "s" if len(pages) != 1 else "", paper)
            for img in pages:
                self.counter += 1
                film = image_film(img, paper, self.cfg, "hot folder")
                film["no_ask"] = folder_paper  # a paper subfolder already says which paper
                self.worker.submit(film, 1, self.counter)
        except Exception as e:
            log.warning("Hot folder: cannot print %s (%s)", os.path.basename(path), e)
            sub = "failed"
        dest = os.path.join(self.root, sub, dt.date.today().isoformat())
        os.makedirs(dest, exist_ok=True)
        target = os.path.join(dest, dt.datetime.now().strftime("%H%M%S_") + os.path.basename(path))
        try:
            shutil.move(path, target)
        except OSError:
            try:
                os.remove(path)
            except OSError:
                pass


class WebPrint(threading.Thread):
    """Small HTTP endpoint so other programs on the network (e.g. the RR Spine
    Labeller filmer in a browser) can print pages on the right paper.

      GET  /status                      -> {"ok": true, "papers": [...], ...}
      POST /print?paper=13X17&copies=1  body = one PNG/JPEG image or a PDF
    """

    def __init__(self, cfg, worker):
        super().__init__(daemon=True)
        self.cfg, self.worker = cfg, worker
        self.port = cfg["http"].getint("port", 8765)
        self.token = cfg["http"].get("token", "").strip()
        choices = [c.strip().upper() for c in cfg["printer"].get("paper_choices", "13X17, A3, A4").split(",")]
        self.papers = [p for p in dict.fromkeys(choices + [paper_size(cfg)[0]]) if p]
        self.counter = 0
        self.lock = threading.Lock()

    def run(self):
        import json
        import tempfile
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        from urllib.parse import parse_qs, urlparse
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                pass

            def _send(self, code, obj):
                body = json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self._cors()
                self.end_headers()
                self.wfile.write(body)

            def _cors(self):
                self.send_header("Access-Control-Allow-Origin", "*")
                self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
                self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Token")
                self.send_header("Access-Control-Allow-Private-Network", "true")

            def _authorised(self, q):
                tok = self.headers.get("X-Token") or (q.get("token") or [""])[0]
                return not outer.token or tok == outer.token

            def do_OPTIONS(self):
                self.send_response(204)
                self._cors()
                self.end_headers()

            def do_GET(self):
                u = urlparse(self.path)
                if u.path.rstrip("/") in ("", "/status"):
                    self._send(200, {"ok": True, "name": "KDC Print Server", "version": VERSION,
                                     "papers": outer.papers, "default": paper_size(outer.cfg)[0],
                                     "token": bool(outer.token)})
                else:
                    self._send(404, {"ok": False, "error": "not found"})

            def do_POST(self):
                u = urlparse(self.path)
                q = parse_qs(u.query)
                if u.path.rstrip("/") != "/print":
                    return self._send(404, {"ok": False, "error": "not found"})
                if not self._authorised(q):
                    return self._send(403, {"ok": False, "error": "wrong token"})
                n = int(self.headers.get("Content-Length") or 0)
                if n <= 0 or n > 200_000_000:
                    return self._send(400, {"ok": False, "error": "empty or too large"})
                data = self.rfile.read(n)
                paper = (q.get("paper") or [""])[0].strip().upper() or paper_size(outer.cfg)[0]
                if paper not in PAPERS and paper != "CUSTOM":
                    return self._send(400, {"ok": False, "error": f"unknown paper {paper}"})
                try:
                    copies = int((q.get("copies") or ["1"])[0])
                except ValueError:
                    copies = 1
                copies = max(1, min(copies, outer.cfg["printer"].getint("max_copies", 5)))
                name = (q.get("name") or ["page"])[0][:80]
                fd, tmp = tempfile.mkstemp(suffix=".pdf" if data[:5] == b"%PDF-" else ".img")
                try:
                    with os.fdopen(fd, "wb") as f:
                        f.write(data)
                    pages = load_pages(tmp)
                except Exception as e:
                    log.warning("Web print: cannot read %s from %s (%s)", name, self.client_address[0], e)
                    return self._send(400, {"ok": False, "error": str(e)})
                finally:
                    try:
                        os.remove(tmp)
                    except OSError:
                        pass
                for img in pages:
                    with outer.lock:
                        outer.counter += 1
                        no = outer.counter
                    film = image_film(img, paper, outer.cfg, "web " + self.client_address[0])
                    film["no_ask"] = True
                    outer.worker.submit(film, copies, no)
                log.info("Web print: %s from %s -> %d page(s) on %s, %d copies",
                         name, self.client_address[0], len(pages), paper, copies)
                self._send(200, {"ok": True, "pages": len(pages), "paper": paper, "copies": copies})

        class Server(ThreadingHTTPServer):
            # On Windows SO_REUSEADDR would let us share a port already in use
            allow_reuse_address = sys.platform != "win32"
            daemon_threads = True

        if self.port == self.cfg["dicom"].getint("port", 104):
            log.error("Web print: [http] port must differ from the DICOM port %d", self.port)
            return
        try:
            srv = Server(("0.0.0.0", self.port), H)
        except OSError as e:
            log.error("Web print: cannot open port %d: %s", self.port, e)
            return
        log.info("Web print listening on port %d (papers %s)", self.port, ", ".join(self.papers))
        srv.serve_forever()


# --------------------------------------------------------------------------
# DICOM Print SCP
# --------------------------------------------------------------------------
class PrintSCP:
    def __init__(self, cfg, worker):
        self.cfg, self.worker = cfg, worker
        self.lock = threading.Lock()
        self.sessions = {}   # uid -> {"attrs": Dataset, "films": [uid], "assoc": id}
        self.films = {}      # uid -> {"attrs": Dataset, "session": uid, "boxes": [box dict]}
        self.boxes = {}      # uid -> box dict {"film": uid, "pos": int, "image": PIL, "mag": str}
        self.film_counter = 0

    # ---- helpers
    def _is_color(self, event):
        return event.context.abstract_syntax == BasicColorPrintManagementMeta

    @staticmethod
    def _copy(ds):
        out = Dataset()
        if ds is not None:
            for elem in ds:
                out.add(elem)
        return out

    # ---- N-CREATE
    def on_create(self, event):
        req = event.request
        cls = req.AffectedSOPClassUID
        uid = req.AffectedSOPInstanceUID or generate_uid()
        attrs = event.attribute_list
        rsp = self._copy(attrs)
        if req.AffectedSOPInstanceUID is None:
            rsp.AffectedSOPInstanceUID = uid

        with self.lock:
            if cls == BasicFilmSession:
                self.sessions[uid] = {"attrs": self._copy(attrs), "films": [], "assoc": id(event.assoc)}
                log.info("Film session created (copies=%s, medium=%s)",
                         attrs.get("NumberOfCopies", 1), attrs.get("MediumType", "-"))
                return 0x0000, rsp

            if cls == BasicFilmBox:
                fmt = str(attrs.get("ImageDisplayFormat", "STANDARD\\1,1"))
                n = count_boxes(fmt)
                session_uid = None
                if "ReferencedFilmSessionSequence" in attrs and attrs.ReferencedFilmSessionSequence:
                    session_uid = attrs.ReferencedFilmSessionSequence[0].ReferencedSOPInstanceUID
                if session_uid not in self.sessions:
                    # Be tolerant: attach to the latest session of this association
                    mine = [k for k, v in self.sessions.items() if v["assoc"] == id(event.assoc)]
                    session_uid = mine[-1] if mine else None
                box_cls = BasicColorImageBox if self._is_color(event) else BasicGrayscaleImageBox
                paper, why = choose_paper(self.cfg, event.assoc.acceptor.ae_title,
                                          attrs.get("FilmSizeID", ""))
                film = {"attrs": self._copy(attrs), "session": session_uid, "boxes": [],
                        "paper": paper, "called": event.assoc.acceptor.ae_title.strip(),
                        "calling": event.assoc.requestor.ae_title.strip()}
                seq = []
                for pos in range(1, n + 1):
                    buid = generate_uid()
                    box = {"film": uid, "pos": pos, "image": None, "mag": None}
                    self.boxes[buid] = box
                    film["boxes"].append(box)
                    item = Dataset()
                    item.ReferencedSOPClassUID = box_cls
                    item.ReferencedSOPInstanceUID = buid
                    seq.append(item)
                self.films[uid] = film
                if session_uid:
                    self.sessions[session_uid]["films"].append(uid)
                rsp.ReferencedImageBoxSequence = seq
                log.info("Film box created: format=%s (%d images), orientation=%s, size=%s -> paper %s (%s)",
                         fmt, n, attrs.get("FilmOrientation", "-"), attrs.get("FilmSizeID", "-"),
                         paper, why)
                return 0x0000, rsp

        log.warning("N-CREATE for unsupported class %s", cls)
        return 0x0118, None

    # ---- N-SET
    def on_set(self, event):
        req = event.request
        cls, uid = req.RequestedSOPClassUID, req.RequestedSOPInstanceUID
        mods = event.modification_list
        with self.lock:
            if cls in (BasicGrayscaleImageBox, BasicColorImageBox):
                box = self.boxes.get(uid)
                if box is None:
                    return 0x0112, None  # No such SOP instance
                seq = mods.get("BasicGrayscaleImageSequence") or mods.get("BasicColorImageSequence")
                if "ImageBoxPosition" in mods:
                    box["pos"] = int(mods.ImageBoxPosition)
                if "MagnificationType" in mods and mods.MagnificationType:
                    box["mag"] = str(mods.MagnificationType)
                if seq:
                    try:
                        box["image"] = dataset_to_image(seq[0], mods.get("Polarity", "NORMAL"))
                    except Exception:
                        log.exception("Could not decode image for box %s", box["pos"])
                        return 0x0110, None
                return 0x0000, Dataset()
            if cls == BasicFilmBox and uid in self.films:
                for elem in mods:
                    self.films[uid]["attrs"].add(elem)
                return 0x0000, Dataset()
            if cls == BasicFilmSession and uid in self.sessions:
                for elem in mods:
                    self.sessions[uid]["attrs"].add(elem)
                return 0x0000, Dataset()
        return 0x0112, None

    # ---- N-ACTION (print)
    def on_action(self, event):
        req = event.request
        cls, uid = req.RequestedSOPClassUID, req.RequestedSOPInstanceUID
        with self.lock:
            if cls == BasicFilmBox and uid in self.films:
                film_uids = [uid]
                session = self.sessions.get(self.films[uid]["session"])
            elif cls == BasicFilmSession and uid in self.sessions:
                session = self.sessions[uid]
                film_uids = list(session["films"])
            else:
                return 0x0112, None
            copies = 1
            if session is not None:
                try:
                    copies = int(session["attrs"].get("NumberOfCopies", 1) or 1)
                except (TypeError, ValueError):
                    copies = 1
            copies = max(1, min(copies, self.cfg["printer"].getint("max_copies", 5)))
            for fuid in film_uids:
                film = self.films[fuid]
                filled = sum(1 for b in film["boxes"] if b["image"] is not None)
                self.film_counter += 1
                log.info("PRINT film #%d: %d/%d images, %d copies, paper %s",
                         self.film_counter, filled, len(film["boxes"]), copies, film["paper"])
                snapshot = {"attrs": film["attrs"], "paper": film["paper"],
                            "called": film.get("called", ""), "calling": film.get("calling", ""),
                            "boxes": [dict(b) for b in film["boxes"]]}
                self.worker.submit(snapshot, copies, self.film_counter)
        return 0x0000, None

    # ---- N-DELETE
    def on_delete(self, event):
        req = event.request
        cls, uid = req.RequestedSOPClassUID, req.RequestedSOPInstanceUID
        with self.lock:
            if cls == BasicFilmBox:
                self._drop_film(uid)
            elif cls == BasicFilmSession:
                sess = self.sessions.pop(uid, None)
                if sess:
                    for f in sess["films"]:
                        self._drop_film(f)
        return 0x0000

    def _drop_film(self, uid):
        film = self.films.pop(uid, None)
        if film:
            for k in [k for k, b in self.boxes.items() if b["film"] == uid]:
                del self.boxes[k]

    # ---- N-GET (printer status)
    def on_get(self, event):
        ds = Dataset()
        ds.PrinterStatus = "NORMAL"
        ds.PrinterStatusInfo = "NORMAL"
        ds.PrinterName = (self.cfg["printer"].get("name", "") or "Windows default printer")[:64]
        ds.Manufacturer = "KDC"
        ds.ManufacturerModelName = "KDC DICOM Print Server"
        ds.SoftwareVersions = VERSION
        return 0x0000, ds

    # ---- association bookkeeping
    def allowed_aets(self):
        names = {self.cfg["dicom"].get("ae_title", "EPSON_A3").strip().upper()}
        if self.cfg.has_section("paper_by_ae"):
            names |= {k.strip().upper() for k in self.cfg["paper_by_ae"]}
        return names

    def on_requested(self, event):
        """Answer as whichever of our AE titles the CT called."""
        a = event.assoc
        called = (a.requestor.primitive.called_ae_title or "").strip()
        if called.upper() in self.allowed_aets():
            a.acceptor.ae_title = called
        elif self.cfg["dicom"].getboolean("require_called_ae", False):
            log.warning("Rejected association to unknown AE title %r (allowed: %s)",
                        called, ", ".join(sorted(self.allowed_aets())))
            a.acse.send_reject(0x01, 0x01, 0x07)
        else:
            log.info("CT called AE title %r (not listed); accepting with default paper", called)
            a.acceptor.ae_title = called or a.acceptor.ae_title

    def on_conn(self, event):
        a = event.assoc
        log.info("Association from %s (%s:%s) to AE %s",
                 a.requestor.ae_title, a.requestor.address, a.requestor.port, a.acceptor.ae_title)

    def on_close(self, event):
        with self.lock:
            for uid in [k for k, v in self.sessions.items() if v["assoc"] == id(event.assoc)]:
                for f in self.sessions[uid]["films"]:
                    self._drop_film(f)
                del self.sessions[uid]


def setup_logging(filename="print_server.log"):
    log.setLevel(logging.INFO)
    fmt = logging.Formatter("%(asctime)s  %(levelname)-7s %(message)s", "%Y-%m-%d %H:%M:%S")
    if sys.stdout is not None:  # no console when built as a windowed .exe
        sh = logging.StreamHandler(sys.stdout)
        sh.setFormatter(fmt)
        log.addHandler(sh)
    fh = RotatingFileHandler(os.path.join(APP_DIR, filename),
                             maxBytes=2_000_000, backupCount=3, encoding="utf-8")
    fh.setFormatter(fmt)
    log.addHandler(fh)


def main():
    ap = argparse.ArgumentParser(description="KDC DICOM Print Server")
    ap.add_argument("--config", default=os.path.join(APP_DIR, "config.ini"))
    ap.add_argument("--no-print", action="store_true", help="save images only, do not print")
    args = ap.parse_args()

    setup_logging()
    cfg = load_config(args.config)
    ae_title = cfg["dicom"].get("ae_title", "EPSON_A3").strip()[:16]
    port = cfg["dicom"].getint("port", 104)

    asker = PaperAsker(cfg) if cfg["printer"].getboolean("ask_paper", False) else None
    if asker is not None and not asker.enabled:
        asker = None
    worker = PrintWorker(cfg, do_print=not args.no_print, asker=asker)
    worker.cleanup_old()
    worker.start()
    scp = PrintSCP(cfg, worker)
    if cfg["hotfolder"].getboolean("enabled", True):
        HotFolder(cfg, worker).start()
    if cfg["http"].getboolean("enabled", True):
        WebPrint(cfg, worker).start()

    ae = AE(ae_title=ae_title)
    ae.require_called_aet = False  # checked in PrintSCP.on_requested
    ae.maximum_pdu_size = 0  # unlimited
    ae.dimse_timeout = 120
    ae.network_timeout = 120
    for cx in (BasicGrayscalePrintManagementMeta, BasicColorPrintManagementMeta,
               Printer, Verification):
        ae.add_supported_context(cx)

    handlers = [
        (evt.EVT_N_CREATE, scp.on_create),
        (evt.EVT_N_SET, scp.on_set),
        (evt.EVT_N_ACTION, scp.on_action),
        (evt.EVT_N_DELETE, scp.on_delete),
        (evt.EVT_N_GET, scp.on_get),
        (evt.EVT_REQUESTED, scp.on_requested),
        (evt.EVT_ACCEPTED, scp.on_conn),
        (evt.EVT_RELEASED, scp.on_close),
        (evt.EVT_ABORTED, scp.on_close),
    ]
    log.info("KDC DICOM Print Server %s listening: AE=%s port=%d paper=%s printer=%s",
             VERSION, ", ".join(sorted(scp.allowed_aets())), port, paper_size(cfg)[0],
             cfg["printer"].get("name", "") or "(Windows default)")
    try:
        if asker is None:
            ae.start_server(("0.0.0.0", port), block=True, evt_handlers=handlers)
        else:
            ae.start_server(("0.0.0.0", port), block=False, evt_handlers=handlers)
            try:
                asker.run()  # GUI loop in the main thread
            except Exception:
                log.exception("Paper window failed; continuing without asking")
                asker.enabled = False
                while True:
                    time.sleep(3600)
    except OSError as e:
        log.error("Cannot open port %d: %s (is another program using it, or run as admin?)", port, e)
        time.sleep(10)
        sys.exit(1)


if __name__ == "__main__":
    main()
