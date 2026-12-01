import os

from PIL import Image, ImageDraw
import pytest

from app import brother_raster as br


def label(mark: int) -> Image.Image:
    image = Image.new("L", br.LABEL_DOTS, 255)
    ImageDraw.Draw(image).rectangle((10 + mark, 10, 60 + mark, 60), fill=0)
    return image


def test_stack_of_twelve_is_one_job_with_one_cut_at_the_end():
    commands = br.describe(br.stack_job([label(n) for n in range(12)]))
    assert commands[:2] == ["invalidate 400", "initialize"]
    assert commands.count("initialize") == 1
    assert "auto cut on" not in commands and not any(c.startswith("cut every") for c in commands)
    assert commands.count("cut at end on") == 12 and commands.count("auto cut off") == 12
    ends = [c for c in commands if c.endswith(("more pages follow)", "then cut"))]
    assert ends == ["271 rows, print (more pages follow)"] * 11 + ["271 rows, print last page, then cut"]
    pages = [c for c in commands if c.startswith("page info")]
    assert pages[0].endswith("first page") and all(p.endswith("next page") for p in pages[1:])
    assert all("62x29mm rows=271" in p and "quality-priority" not in p for p in pages)


def test_single_piece_stack_is_one_last_page():
    commands = br.describe(br.stack_job([label(0)]))
    assert [c for c in commands if "rows," in c] == ["271 rows, print last page, then cut"]


@pytest.mark.parametrize("compress", [False, True])
def test_raster_rows_round_trip_mirrored_and_offset(compress):
    image = label(0)
    job = br.stack_job([image], compress=compress)
    mode = b"\x1bid\x00\x00" + (b"M\x02" if compress else b"M\x00")   # margin, then compression
    rows, i = [], job.index(mode) + len(mode)
    while job[i] != 0x1A:
        if job[i:i + 1] == b"Z":
            rows.append(bytes(90)); i += 1
        else:
            n = job[i + 2]; row = job[i + 3:i + 3 + n]
            rows.append(br.unpackbits(row) if compress else row); i += 3 + n
    assert len(rows) == 271 and all(len(r) == 90 for r in rows)
    printed = Image.frombytes("1", (720, 271), b"".join(rows))
    # Undo the printer's head order (mirror), black-is-1 (invert), and the 12-dot right offset.
    restored = Image.eval(printed.convert("L"), lambda v: 255 - v).transpose(Image.FLIP_LEFT_RIGHT)
    restored = restored.crop((720 - 696 - 12, 0, 720 - 12, 271))
    assert restored.tobytes() == image.point(lambda v: 255 if v >= 128 else 0).tobytes()


@pytest.mark.parametrize("row", [bytes(90), bytes([0xFF]) * 90, bytes(range(90)),
                                 bytes([1, 1, 2, 3, 3, 3]) * 15, os.urandom(90)])
def test_packbits_round_trips(row):
    assert br.unpackbits(br.packbits(row)) == row


def test_wrong_label_size_is_rejected():
    with pytest.raises(ValueError):
        br.stack_job([Image.new("L", (732, 341), 255)])


# ---------- the strict check every job passes before it is sent ----------

def good_job(count=3, compress=False):
    return br.stack_job([label(n) for n in range(count)], compress=compress)


@pytest.mark.parametrize("compress", [False, True])
def test_validate_returns_exactly_the_labels_encoded(compress):
    images = [label(n) for n in range(4)]
    decoded = br.validate(br.stack_job(images, compress=compress))
    assert [page.tobytes() for page in decoded] == \
        [image.point(lambda v: 255 if v >= 128 else 0).tobytes() for image in images]


def replace_once(job, old, new, nth=0):
    at = -1
    for _ in range(nth + 1):
        at = job.index(old, at + 1)
    return job[:at] + new + job[at + len(old):]


CORRUPTIONS = {
    "missing invalidate": lambda j: j[400:],
    "short invalidate": lambda j: j[1:],
    "extra invalidate": lambda j: b"\x00" + j,
    "auto cut on": lambda j: replace_once(j, b"\x1biM\x00", b"\x1biM\x40"),
    "cut at end off": lambda j: replace_once(j, b"\x1biK\x08", b"\x1biK\x00"),
    "600 dpi": lambda j: replace_once(j, b"\x1biK\x08", b"\x1biK\x48"),
    "two colour": lambda j: replace_once(j, b"\x1biK\x08", b"\x1biK\x09"),
    "cut every label": lambda j: replace_once(j, b"\x1biM\x00", b"\x1biM\x00\x1biA\x01"),
    "status request": lambda j: replace_once(j, b"\x1bia\x01", b"\x1biS\x1bia\x01"),
    "last page mid-stack": lambda j: replace_once(j, b"\x0c", b"\x1a"),
    "no last page": lambda j: j[:-1] + b"\x0c",
    "bytes after last page": lambda j: j + b"\x00",
    "second page marked first": lambda j: replace_once(j, b"\x0f\x01\x00\x00\x01\x00", b"\x0f\x01\x00\x00\x00\x00"),
    "first page marked next": lambda j: replace_once(j, b"\x0f\x01\x00\x00\x00\x00", b"\x0f\x01\x00\x00\x01\x00"),
    "wrong row count declared": lambda j: replace_once(j, b"\x0f\x01\x00\x00", b"\x0e\x01\x00\x00"),
    "row missing": lambda j: _drop_row(j),
    "wrong roll width": lambda j: replace_once(j, bytes([br.MEDIA_DIE_CUT, 62, 29]), bytes([br.MEDIA_DIE_CUT, 29, 90])),
    "continuous tape": lambda j: replace_once(j, bytes([br.MEDIA_DIE_CUT, 62, 29]), bytes([0x0A, 62, 0])),
    "media not checked": lambda j: replace_once(j, b"\x1biz" + bytes([br.VALID_FLAGS]), b"\x1biz\x80"),
    "margin": lambda j: replace_once(j, b"\x1bid\x00\x00", b"\x1bid\x23\x00"),
    "dot outside label": lambda j: _dot_outside(j),
    "short row": lambda j: replace_once(j, b"g\x00\x5a", b"g\x00\x59"),
}


def _drop_row(job):
    start = job.index(b"M\x00", job.index(b"\x1bid")) + 2
    return job[:start] + job[start + 93:]


def _dot_outside(job):
    start = job.index(b"M\x00", job.index(b"\x1bid")) + 2
    row = bytearray(job[start + 3:start + 93])
    row[0] |= 0x80                              # first dot of the head, left of the label after mirroring
    return job[:start + 3] + bytes(row) + job[start + 93:]


@pytest.mark.parametrize("name", sorted(CORRUPTIONS))
def test_validate_rejects_every_deviation_from_the_reference(name):
    job = good_job()
    broken = CORRUPTIONS[name](job)
    assert broken != job
    with pytest.raises(br.RasterError):
        br.validate(broken)


def test_validate_rejects_compressed_rows_that_do_not_unpack_to_90_bytes():
    job = good_job(compress=True)
    start = job.index(b"M\x02") + 2
    while job[start:start + 1] == b"Z":
        start += 1
    n = job[start + 2]
    broken = job[:start + 2] + bytes([n - 1]) + job[start + 3:start + 3 + n - 1] + job[start + 3 + n:]
    with pytest.raises(br.RasterError):
        br.validate(broken)


def test_random_corruption_is_always_caught():
    """Flip random bytes: the check either rejects the job, or the labels it decodes differ from the ones
    rendered (which verify_stack_job refuses). Nothing else may happen."""
    import random
    rng = random.Random(1209)
    for compress in (False, True):
        images = [label(n) for n in range(3)]
        job = br.stack_job(images, compress=compress)
        expected = [image.point(lambda v: 255 if v >= 128 else 0).tobytes() for image in images]
        for _ in range(1500):
            broken = bytearray(job)
            for _ in range(rng.choice([1, 1, 2, 5])):
                broken[rng.randrange(len(broken))] ^= 1 << rng.randrange(8)
            if bytes(broken) == job:
                continue
            try:
                decoded = br.validate(bytes(broken))
            except br.RasterError:
                continue
            assert [page.tobytes() for page in decoded] != expected
