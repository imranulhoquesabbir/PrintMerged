"""Save PDF without turning untouched PDF pages into pictures (text stays selectable and sharp).
Sizes here are in PDF points. Call every function with server.LOCK held (fitz is not thread safe)."""
import fitz

MM = 72.0 / 25.4   # points per mm


class Sources:
    """Source PDFs of one save job. Comments and filled form fields are fixed into the page first."""
    def __init__(self):
        self.docs = {}

    def page(self, path, idx):
        if path not in self.docs:
            d = fitz.open(path)
            d.bake()
            self.docs[path] = d
        one = fitz.open()
        one.insert_pdf(self.docs[path], from_page=idx, to_page=idx)
        if one[0].rotation:
            one[0].remove_rotation()   # show_pdf_page ignores /Rotate
        return one

    def close(self):
        for d in self.docs.values():
            d.close()


def _show(page, rect, src, deg):
    try:
        page.show_pdf_page(rect, src, 0, rotate=-deg)   # deg = clockwise
    except ValueError as e:
        if "nothing to show" not in str(e):   # an empty source page stays blank
            raise


def area_page(src, W, H, mode, pct, turn, rotate, should_turn):
    """One source page placed on a sheet of the printable area's size (same rules as compose()).
    Whatever sticks out of the sheet is clipped when the sheet is put on the paper."""
    pw, ph = src[0].rect.width, src[0].rect.height
    real = 1.0 if mode == "actual" else pct / 100.0 if mode == "custom" else None
    deg = turn if turn is not None else (270 if rotate and should_turn(pw, ph, W, H, real) else 0)
    fw, fh = (ph, pw) if deg in (90, 270) else (pw, ph)
    s = real if real else (max if mode == "fill" else min)(W / fw, H / fh)
    out = fitz.open()
    pg = out.new_page(width=W, height=H)
    x, y = (W - fw * s) / 2, (H - fh * s) / 2
    _show(pg, fitz.Rect(x, y, x + fw * s, y + fh * s), src, deg)
    return out


def stamp(page, num):
    """Page number as real text, Times."""
    font = fitz.Font("tibo" if num["bold"] else "tiro")
    size, m = num["size"], num["margin"] * MM
    W, H = page.rect.width, page.rect.height
    tw = font.text_length(num["text"], fontsize=size)
    x = m if num["align"] == "left" else W - m - tw if num["align"] == "right" else (W - tw) / 2
    y = m + 0.67 * size if num["pos"] == "top" else H - m
    t = fitz.TextWriter(page.rect)
    t.append((x, y), num["text"], font=font, fontsize=size)
    t.write_text(page)


def put(page, rect, sheet, deg=0):
    _show(page, rect, sheet, deg)
