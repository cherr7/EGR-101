"""Brother QL-800/810W/820NWB raster jobs for DK-1209 die-cut labels (62 x 29 mm).

Built from Brother's "Raster Command Reference QL-800/810W/820NWB" v1.01:
https://download.brother.com/welcome/docp100278/cv_ql800_eng_raster_101.pdf

One job is one stack: every piece's label on one strip, one cut after the last label.
  - Initialization (once per job, p.5): 400 x 00h invalidate, ESC @.
  - Per page (p.5-7): ESC i a 01h (raster mode), ESC i z (print information, starting-page flag
    0 on the first page and 1 after), ESC i M 00h (auto cut OFF), ESC i K 08h (cut at end ON),
    ESC i d 0 (die-cut labels take no margin), M 02h (TIFF/PackBits), raster rows.
  - Page end (p.31): 0Ch after every page except the last; 1Ah after the last page only.
With auto cut off, the printer cuts once: at the end of the job, after the 1Ah page.
"""
from __future__ import annotations

from PIL import Image, ImageOps

ROW_DOTS = 720                  # print head width: 90 bytes per raster row (QL-810W)
LABEL_DOTS = (696, 271)         # printable area of DK-1209 at 300 dpi (width across tape, length)
RIGHT_OFFSET_DOTS = 12          # 62 mm tape sits 12 dots in from the head's right end
MEDIA_DIE_CUT, WIDTH_MM, LENGTH_MM = 0x0B, 62, 29
VALID_FLAGS = 0x02 | 0x04 | 0x08 | 0x80   # media type, width, length, recovery
QUALITY_PRIORITY = 0x40                     # "priority given to print quality" (slower)


class RasterError(ValueError):
    """A job that does not follow the raster reference exactly. Never sent to the printer."""


def packbits(row: bytes) -> bytes:
    """TIFF PackBits, as the reference describes for 'M 02h' (p.33)."""
    out, i = bytearray(), 0
    while i < len(row):
        run = 1
        while i + run < len(row) and run < 128 and row[i + run] == row[i]:
            run += 1
        if run > 1:
            out += bytes([257 - run, row[i]])
            i += run
            continue
        start = i
        i += 1
        while i < len(row) and i - start < 128 and not (i + 1 < len(row) and row[i] == row[i + 1]):
            i += 1
        out += bytes([i - start - 1]) + row[start:i]
    return bytes(out)


def unpackbits(data: bytes) -> bytes:
    out, i = bytearray(), 0
    while i < len(data):
        n = data[i]
        if n == 128:
            raise RasterError("PackBits: 80h is not a valid run header")
        if n < 128:
            if i + 2 + n > len(data):
                raise RasterError("PackBits: literal run cut short")
            out += data[i + 1:i + 2 + n]
            i += 2 + n
        else:
            if i + 1 >= len(data):
                raise RasterError("PackBits: repeat run cut short")
            out += bytes([data[i + 1]]) * (257 - n)
            i += 2
    return bytes(out)


def _rows(label: Image.Image) -> list[bytes]:
    if label.size != LABEL_DOTS:
        raise ValueError(f"Label image must be {LABEL_DOTS[0]} x {LABEL_DOTS[1]} dots, got {label.size}.")
    page = Image.new("L", (ROW_DOTS, LABEL_DOTS[1]), 255)
    page.paste(label.convert("L"), (ROW_DOTS - LABEL_DOTS[0] - RIGHT_OFFSET_DOTS, 0))
    page = ImageOps.mirror(ImageOps.invert(page)).point(lambda value: 255 if value >= 128 else 0, mode="1")
    data, width = page.tobytes(), ROW_DOTS // 8
    return [data[start:start + width] for start in range(0, len(data), width)]


def stack_job(labels: list[Image.Image], *, compress: bool = False, quality_priority: bool = False) -> bytes:
    """One stack's labels as one job: printed back to back, cut once after the last label.

    Uncompressed by default: over USB the printer then starts printing while it is still
    receiving ('concurrent printing', reference p.4)."""
    if not labels:
        raise ValueError("A stack job needs at least one label.")
    job = bytearray(b"\x00" * 400 + b"\x1b@")
    for index, label in enumerate(labels):
        rows = _rows(label)
        job += b"\x1bia\x01"
        job += b"\x1biz" + bytes([VALID_FLAGS | (QUALITY_PRIORITY if quality_priority else 0), MEDIA_DIE_CUT, WIDTH_MM, LENGTH_MM]) \
            + len(rows).to_bytes(4, "little") + bytes([0 if index == 0 else 1, 0])
        job += b"\x1biM\x00" + b"\x1biK\x08" + b"\x1bid\x00\x00" + (b"M\x02" if compress else b"M\x00")
        for row in rows:
            if not compress:
                job += b"g\x00" + bytes([len(row)]) + row
            elif not any(row):
                job += b"Z"                       # zero raster line (valid with TIFF compression)
            else:
                packed = packbits(row)
                job += b"g\x00" + bytes([len(packed)]) + packed
        job += b"\x1a" if index == len(labels) - 1 else b"\x0c"
    return bytes(job)


def validate(job: bytes) -> list[Image.Image]:
    """Check a stack job byte by byte against the raster reference and return the labels it prints.

    Exactly: one invalidate (400 x 00h) and ESC @ at the start; then per page, in Brother's order (p.5),
    ESC i a 01h, ESC i z (media type/width/length checked by the printer, raster count equal to the
    rows that follow, starting-page flag), ESC i M 00h (auto cut off), ESC i K 08h (cut at end; no
    two-colour, no 600 dpi), ESC i d 0, M 00h/02h, exactly 271 rows of 90 bytes; 0Ch after every page
    but the last, 1Ah after the last, and nothing after it. No status requests, no cut-every count."""
    def expect(position: int, value: bytes, what: str) -> int:
        if job[position:position + len(value)] != value:
            raise RasterError(f"{what}: expected {value.hex(' ')} at byte {position}, "
                              f"found {job[position:position + len(value)].hex(' ')}")
        return position + len(value)

    i = expect(0, b"\x00" * 400 + b"\x1b@", "Invalidate and initialize")
    if job[i:i + 1] == b"\x00":
        raise RasterError("More than 400 invalidate bytes.")
    images, index = [], 0
    while True:
        i = expect(i, b"\x1bia\x01", f"Page {index + 1} raster mode")
        i = expect(i, b"\x1biz", f"Page {index + 1} print information")
        z = job[i:i + 10]
        i += 10
        if len(z) < 10 or z[0] & 0x0E != 0x0E or z[1:4] != bytes([MEDIA_DIE_CUT, WIDTH_MM, LENGTH_MM]):
            raise RasterError(f"Page {index + 1} print information must name 62 x 29 mm die-cut labels and "
                              f"have the printer check them: {z.hex(' ')}")
        rows_declared = int.from_bytes(z[4:8], "little")
        if rows_declared != LABEL_DOTS[1] or z[8] != (0 if index == 0 else 1) or z[9] != 0:
            raise RasterError(f"Page {index + 1} print information: rows {rows_declared}, page flag {z[8]}, n10 {z[9]}")
        i = expect(i, b"\x1biM\x00", f"Page {index + 1} auto cut off")
        i = expect(i, b"\x1biK\x08", f"Page {index + 1} cut at end only")
        i = expect(i, b"\x1bid\x00\x00", f"Page {index + 1} no margin (die-cut)")
        if job[i:i + 2] not in (b"M\x00", b"M\x02"):
            raise RasterError(f"Page {index + 1} compression mode: {job[i:i + 2].hex(' ')}")
        compressed = job[i + 1] == 2
        i += 2
        rows = []
        while job[i:i + 1] in (b"g", b"Z"):
            if job[i:i + 1] == b"Z":
                if not compressed:
                    raise RasterError(f"Page {index + 1}: zero-row command without compression (p.33)")
                rows.append(bytes(ROW_DOTS // 8)); i += 1
                continue
            if job[i + 1] != 0:
                raise RasterError(f"Page {index + 1}: raster row must be 'g 00 n'")
            n = job[i + 2]
            data = job[i + 3:i + 3 + n]
            row = unpackbits(data) if compressed else data
            if len(data) != n or len(row) != ROW_DOTS // 8:
                raise RasterError(f"Page {index + 1} row {len(rows) + 1}: {len(row)} bytes, expected {ROW_DOTS // 8}")
            rows.append(row); i += 3 + n
        if len(rows) != rows_declared:
            raise RasterError(f"Page {index + 1}: {len(rows)} rows sent, {rows_declared} declared")
        page = Image.frombytes("1", (ROW_DOTS, len(rows)), b"".join(rows))
        page = ImageOps.mirror(ImageOps.invert(page.convert("L")))
        left = ROW_DOTS - LABEL_DOTS[0] - RIGHT_OFFSET_DOTS
        if page.crop((0, 0, left, len(rows))).getextrema()[0] == 0 or \
                page.crop((left + LABEL_DOTS[0], 0, ROW_DOTS, len(rows))).getextrema()[0] == 0:
            raise RasterError(f"Page {index + 1}: dots printed outside the 62 mm label")
        images.append(page.crop((left, 0, left + LABEL_DOTS[0], len(rows))))
        index += 1
        if job[i:i + 1] == b"\x0c":
            i += 1
            continue
        i = expect(i, b"\x1a", f"Page {index} end")
        if i != len(job):
            raise RasterError(f"{len(job) - i} bytes after the last page")
        return images


def pages(job: bytes) -> list[Image.Image]:
    """The labels a job prints, decoded back to 696 x 271 images (black text on white), for tests and checks."""
    images, rows, i = [], [], 0
    compressed = False
    while i < len(job):
        if job[i] == 0:
            i += 1
        elif job[i:i + 2] == b"\x1b@":
            i += 2
        elif job[i:i + 3] in (b"\x1bia", b"\x1biM", b"\x1biA", b"\x1biK"):
            i += 4
        elif job[i:i + 3] == b"\x1biz":
            i += 13
        elif job[i:i + 3] == b"\x1bid":
            i += 5
        elif job[i:i + 1] == b"M":
            compressed = job[i + 1] == 2; i += 2
        elif job[i:i + 1] == b"g":
            n = job[i + 2]; row = job[i + 3:i + 3 + n]
            rows.append(unpackbits(row) if compressed else row); i += 3 + n
        elif job[i:i + 1] == b"Z":
            rows.append(bytes(ROW_DOTS // 8)); i += 1
        elif job[i] in (0x0C, 0x1A):
            page = Image.frombytes("1", (ROW_DOTS, len(rows)), b"".join(rows))
            page = ImageOps.mirror(ImageOps.invert(page.convert("L")))
            left = ROW_DOTS - LABEL_DOTS[0] - RIGHT_OFFSET_DOTS
            images.append(page.crop((left, 0, left + LABEL_DOTS[0], len(rows))))
            rows = []; i += 1
        else:
            raise ValueError(f"Unknown command at byte {i}: {job[i:i + 8].hex(' ')}")
    return images


def describe(job: bytes) -> list[str]:
    """Decode a job into readable commands; used by tests and to check a job before it is sent."""
    out, i, rows = [], 0, 0
    while i < len(job):
        three = job[i:i + 3]
        if job[i] == 0:
            end = i
            while end < len(job) and job[end] == 0:
                end += 1
            out.append(f"invalidate {end - i}")
            i = end
        elif job[i:i + 2] == b"\x1b@":
            out.append("initialize"); i += 2
        elif three == b"\x1bia":
            out.append(f"raster mode {job[i + 3]}"); i += 4
        elif three == b"\x1biz":
            z = job[i + 3:i + 13]
            out.append(f"page info {z[2]}x{z[3]}mm rows={int.from_bytes(z[4:8], 'little')} "
                       f"{'first page' if z[8] == 0 else 'next page'}"
                       f"{' quality-priority' if z[0] & QUALITY_PRIORITY else ''}"); i += 13
        elif three == b"\x1biM":
            out.append(f"auto cut {'on' if job[i + 3] & 0x40 else 'off'}"); i += 4
        elif three == b"\x1biA":
            out.append(f"cut every {job[i + 3]}"); i += 4
        elif three == b"\x1biK":
            out.append(f"cut at end {'on' if job[i + 3] & 0x08 else 'off'}"); i += 4
        elif three == b"\x1bid":
            out.append(f"margin {int.from_bytes(job[i + 3:i + 5], 'little')}"); i += 5
        elif job[i:i + 1] == b"M":
            out.append(f"compression {job[i + 1]}"); i += 2
        elif job[i:i + 1] == b"g":
            rows += 1; i += 3 + job[i + 2]
        elif job[i:i + 1] == b"Z":
            rows += 1; i += 1
        elif job[i] in (0x0C, 0x1A):
            out.append(f"{rows} rows, {'print (more pages follow)' if job[i] == 0x0C else 'print last page, then cut'}")
            rows = 0; i += 1
        else:
            raise ValueError(f"Unknown command at byte {i}: {job[i:i + 8].hex(' ')}")
    return out
