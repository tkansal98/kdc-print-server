"""
KDC Print Image
===============
Prints ordinary files (JPG, PNG, TIFF, BMP, PDF, DICOM ...) through the same
printing code as the DICOM print server, so they come out on the right paper
(13x17 or A4) instead of whatever the Epson driver defaults to.

    KDCPrintImage.exe photo.jpg scan.png          (default paper from config.ini)
    KDCPrintImage.exe --paper A4 report.png
    KDCPrintImage.exe --paper 13X17 --copies 2 xray.dcm

install.bat adds "KDC Print 13x17" and "KDC Print A4" to the right-click
Send To menu. You can also drag files onto KDCPrintImage.exe.
"""

import argparse
import os
import sys

import kdc_print_server as kps


def message(text, error=False):
    if sys.platform == "win32":
        import ctypes
        ctypes.windll.user32.MessageBoxW(0, text, "KDC Print Image", 0x10 if error else 0x40)
    else:
        print(text)


def expand(paths):
    for p in paths:
        if os.path.isdir(p):
            for name in sorted(os.listdir(p)):
                f = os.path.join(p, name)
                if os.path.isfile(f) and os.path.splitext(name)[1].lower() in kps.IMAGE_EXTS:
                    yield f
        else:
            yield p


def main():
    ap = argparse.ArgumentParser(description="Print image files on 13x17 / A4")
    ap.add_argument("files", nargs="*")
    ap.add_argument("--paper", help="13X17, A4, A3, ... (default: paper in config.ini)")
    ap.add_argument("--copies", type=int, default=1)
    ap.add_argument("--config", default=os.path.join(kps.APP_DIR, "config.ini"))
    ap.add_argument("--no-print", action="store_true", help="save the page only, do not print")
    args = ap.parse_args()

    kps.setup_logging("print_image.log")
    cfg = kps.load_config(args.config)
    files = list(expand(args.files))
    if not files:
        message("Drag image files onto KDCPrintImage.exe, or right-click them and choose "
                "Send to > KDC Print 13x17 / KDC Print A4.")
        return 1

    paper = kps.paper_size(cfg, args.paper)[0]
    copies = max(1, min(args.copies, cfg["printer"].getint("max_copies", 5)))
    worker = kps.PrintWorker(cfg, do_print=not args.no_print)
    failed = []
    n = 0
    for path in files:
        try:
            pages = kps.load_pages(path)
            kps.log.info("Printing %s (%d page%s) on %s, %d copies", path, len(pages),
                         "s" if len(pages) != 1 else "", paper, copies)
            for img in pages:
                n += 1
                worker.handle(kps.image_film(img, paper, cfg, "print image"), copies, n)
        except Exception as e:
            kps.log.exception("Could not print %s", path)
            failed.append(f"{os.path.basename(path)}: {e}")
    if failed:
        message("Could not print:\n\n" + "\n".join(failed), error=True)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
