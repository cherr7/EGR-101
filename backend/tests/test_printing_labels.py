import io
import subprocess

from fastapi import HTTPException
from PIL import Image
from pypdf import PdfReader
import pytest
import zxingcpp

from app.barcodes import MAX_ID, code_id, datamatrix_image, label_code
from app import printing
from helpers import prep_sheet, request_id


def install_fake_cups(monkeypatch, *, timeout=False, alerts=None, waiting=()):
    calls = []
    monkeypatch.delenv("TRACKER_PRINTER_QUEUE", raising=False)
    monkeypatch.setattr(printing.shutil, "which", lambda command: "/usr/bin/" + command)

    def run(argv, **kwargs):
        calls.append(argv)
        assert not kwargs.get("shell")
        if argv[0].endswith("lpstat"):
            value = ("Brother_QL accepting requests since today\n" if "-a" in argv else
                     "printer Brother_QL is idle.  enabled since today\n\tAlerts: " + " ".join(alerts or ["none"]) + "\n" if "-l" in argv else
                     "".join(f"{job} staff 1024 today\n" for job in waiting) if "-o" in argv else
                     "system default destination: Brother_QL\n")
            return subprocess.CompletedProcess(argv, 0, value, "")
        if argv[0].endswith("ioreg"):           # USB device list: the QL is plugged in
            return subprocess.CompletedProcess(argv, 0, "+-o QL-810W@01100000\n", "")
        if timeout:
            raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
        assert argv[1:3] == ["-d", "Brother_QL_Raw" if "raw" in argv else "Brother_QL"]
        with open(argv[-1], "rb") as file:
            head = file.read(402)
        if "raw" in argv:                       # the QL's own raster commands, passed through untouched
            assert head == b"\x00" * 400 + b"\x1b@" and not any("media=" in arg for arg in argv)
        else:
            assert "media=Custom.62x29mm" in argv   # Brother DK-1209 die-cut label
            assert "print-scaling=none" in argv and "CutMedia=EndOfJob" in argv
            assert head[:4] == b"%PDF"
        return subprocess.CompletedProcess(argv, 0, f"request id is {argv[2]}-42 (1 file(s))\n", "")

    monkeypatch.setattr(printing.subprocess, "run", run)
    monkeypatch.setattr(printing.printer_network, "devices", lambda *args: dict(DEVICES))
    return calls


DEVICES = {"Brother_QL": "ippusb://Brother%20QL-810W._ipp._tcp.local./",   # macOS AirPrint-over-USB queue
           "Brother_QL_Raw": "usb://Brother/QL-810W?serial=000TEST"}          # app-only raw queue


def test_every_label_number_is_a_lossless_fixed_16_by_16_datamatrix():
    for identifier in [1, 9, 10, 572, 123456789, MAX_ID]:
        payload = label_code(identifier)
        assert payload.isdecimal() and code_id(payload) == identifier
        image = datamatrix_image(payload, module_pixels=8)
        assert image.size == (144, 144)  # Always 16 symbol modules + one quiet module each edge.
        decoded = zxingcpp.read_barcode(image)
        assert decoded.format == zxingcpp.BarcodeFormat.DataMatrix
        assert decoded.text == payload
        assert decoded.bytes == payload.encode("ascii")
    assert label_code(572) == "5724"  # Damm check digit reference value


def test_check_digit_rejects_typos_swaps_and_non_labels():
    payload = label_code(4815162342)
    for index in range(len(payload)):
        for digit in "0123456789":
            if digit != payload[index]:
                with pytest.raises(ValueError):
                    code_id(payload[:index] + digit + payload[index + 1:])
    for index in range(len(payload) - 1):
        if payload[index] != payload[index + 1]:
            with pytest.raises(ValueError):
                code_id(payload[:index] + payload[index + 1] + payload[index] + payload[index + 2:])
    for bad in ["", "7", label_code(MAX_ID)[:-1] + "x", str(MAX_ID + 1) + str(0), "UL1:P:12", "1" * 21]:
        with pytest.raises(ValueError):
            code_id(bad)


def test_printer_inventory_never_enables_default_without_configuration(monkeypatch):
    calls = install_fake_cups(monkeypatch)
    result = printing.printer_inventory()
    assert result["available"] and not result["enabled"]
    assert result["configured_queue"] is None
    assert result["printers"] == [{"name": "Brother_QL", "is_default": True, "label_printer": True, "state": "idle",
                                   "alerts": [], "waiting_jobs": 0, "warnings": []}]
    assert not any(call[0].endswith("/lp") for call in calls)
    monkeypatch.setenv("TRACKER_PRINTER_QUEUE", "Brother_QL")
    assert printing.printer_inventory()["enabled"]
    monkeypatch.setattr(printing.shutil, "which", lambda _: None)
    assert printing.printer_inventory()["available"] is False


def test_label_preview_and_pdf_codes_are_registered_ids(client, stack_factory):
    stack = stack_factory(count=3, project="00073-LAB")
    response = client.post("/api/labels/preview", json={"stack_ids": [stack["id"]]})
    assert response.is_success, response.text
    pdf = PdfReader(io.BytesIO(response.content))
    assert len(pdf.pages) == 3
    decoded_ids = []
    for page in pdf.pages:
        assert abs(float(page.mediabox.width) - 62 / 25.4 * 72) < .01
        assert abs(float(page.mediabox.height) - 29 / 25.4 * 72) < .01
        assert "00073-LAB" in page.extract_text()
        image = Image.open(io.BytesIO(list(page.images)[0].data))
        decoded_ids.append(code_id(zxingcpp.read_barcode(image).text))
    assert decoded_ids == [specimen["id"] for specimen in stack["specimens"]]
    after = client.get(f'/api/stacks/{stack["id"]}').json()
    assert [event["kind"] for event in after["events"]] == ["registration"]


def test_print_submission_idempotence_and_audit(client, stack_factory, monkeypatch):
    stack = stack_factory(count=2)
    calls = install_fake_cups(monkeypatch)
    body = {"request_id": request_id(client, "print"), "stack_ids": [stack["id"]], "printer_queue": "Brother_QL"}
    response = client.post("/api/print-jobs", json=body)
    assert response.is_success, response.text
    assert response.json()["status"] == "submitted"
    assert response.json()["cups_job_id"] == "Brother_QL_Raw-42"   # one CUPS job (one strip) per stack
    assert response.json()["physical_print_confirmed"] is False
    retry = client.post("/api/print-jobs", json=body)
    assert retry.is_success and retry.json()["request_id"] == body["request_id"]
    assert len([call for call in calls if call[0].endswith("/lp")]) == 1
    status = client.get(f'/api/print-jobs/{body["request_id"]}')
    assert status.json()["status"] == "submitted"
    assert client.post("/api/print-jobs", json={**body, "copies": 2}).status_code == 409
    after = client.get(f'/api/stacks/{stack["id"]}').json()
    events = [event for event in after["events"] if event["kind"] == "label_print"]
    assert len(events) == 1 and len(events[0]["specimen_ids"]) == 2
    assert events[0]["payload"]["status"] == "submitted"
    assert all(specimen["ENTRY"] is None for specimen in after["specimens"])


def test_print_timeout_is_unknown_and_same_request_id_never_resubmits(client, stack_factory, monkeypatch):
    stack = stack_factory(count=1)
    calls = install_fake_cups(monkeypatch, timeout=True)
    body = {"request_id": request_id(client, "print"), "stack_ids": [stack["id"]], "printer_queue": "Brother_QL"}
    first = client.post("/api/print-jobs", json=body)
    assert first.is_success, first.text
    assert first.json()["status"] == "unknown"
    second = client.post("/api/print-jobs", json=body)
    assert second.json()["status"] == "unknown"
    assert len([call for call in calls if call[0].endswith("/lp")]) == 1


def test_print_requires_available_explicit_queue_and_rejects_command_options(client, stack_factory, monkeypatch):
    stack = stack_factory(count=1)
    calls = install_fake_cups(monkeypatch)
    base = {"request_id": request_id(client, "print"), "stack_ids": [stack["id"]]}
    assert client.post("/api/print-jobs", json=base).status_code == 422
    assert client.post("/api/print-jobs", json={**base, "printer_queue": "-h attacker"}).status_code == 422
    assert client.post("/api/print-jobs", json={**base, "printer_queue": "Unknown"}).status_code == 409
    assert not any(call[0].endswith("/lp") for call in calls)


def test_printer_state_warns_about_offline_printer_and_waiting_jobs(monkeypatch):
    install_fake_cups(monkeypatch, alerts=["offline-report", "media-empty-error"], waiting=["Brother_QL-7", "Brother_QL-8"])
    printer = printing.printer_inventory()["printers"][0]
    assert printer["alerts"] == ["offline", "media-empty"] and printer["waiting_jobs"] == 2
    assert any("offline" in w for w in printer["warnings"]) and any("out of labels" in w for w in printer["warnings"])
    assert any("2 job(s) are already waiting" in w for w in printer["warnings"])


def test_print_status_reports_labels_still_waiting_in_the_mac_queue(client, stack_factory, monkeypatch):
    stack = stack_factory(count=1)
    install_fake_cups(monkeypatch, waiting=["Brother_QL_Raw-42"])
    body = {"request_id": request_id(client, "print"), "stack_ids": [stack["id"]], "printer_queue": "Brother_QL"}
    assert client.post("/api/print-jobs", json=body).json()["status"] == "submitted"
    status = client.get(f'/api/print-jobs/{body["request_id"]}').json()
    assert status["waiting_cups_jobs"] == 1 and "do not reprint" in status["message"]
    install_fake_cups(monkeypatch)
    assert client.get(f'/api/print-jobs/{body["request_id"]}').json()["waiting_cups_jobs"] == 0


def test_image_preview_shows_the_same_codes_as_the_printed_pdf(client, stack_factory):
    stack = stack_factory(count=14)
    response = client.post("/api/labels/preview.png", json={"stack_ids": [stack["id"]]})
    assert response.status_code == 200 and response.headers["content-type"] == "image/png"
    assert response.headers["x-label-count"] == "14"
    found = {code_id(result.text) for result in zxingcpp.read_barcodes(Image.open(io.BytesIO(response.content)))}
    assert found == {p["id"] for p in stack["specimens"][:12]}   # the first 12, decodable as drawn


def test_label_job_accepts_every_stack_of_a_large_registered_job():
    # A filled 1970 job prep sheet registers 120+ stacks; previewing them is one job.
    from app.printing import LabelPreviewBody
    assert len(LabelPreviewBody(stack_ids=list(range(1, 151))).stack_ids) == 150


def test_preferred_printer_is_saved_on_the_host_and_must_be_installed(client, monkeypatch, tmp_path):
    install_fake_cups(monkeypatch)
    monkeypatch.setenv("FABRIC_STATE_DIR", str(tmp_path))
    assert client.get("/api/printers").json()["preferred_queue"] is None
    assert client.put("/api/printers/preferred", json={"queue": "Office_Laser"}).status_code == 409
    assert client.put("/api/printers/preferred", json={"queue": "Brother_QL"}).json()["preferred_queue"] == "Brother_QL"
    assert client.get("/api/printers").json()["preferred_queue"] == "Brother_QL"
    assert client.put("/api/printers/preferred", json={"queue": None}).json()["preferred_queue"] is None
    (tmp_path / "printer.json").write_text("not json")
    assert client.get("/api/printers").json()["preferred_queue"] is None


def sent_jobs(calls):
    """Each lp call's document, read while the fake CUPS still has the temporary file."""
    return [call for call in calls if call[0].endswith("/lp")]


def capture_documents(monkeypatch):
    documents, original = [], printing.subprocess.run
    def run(argv, **kwargs):
        if argv[0].endswith("/lp"):
            with open(argv[-1], "rb") as file:
                documents.append((argv, file.read()))
        return original(argv, **kwargs)
    monkeypatch.setattr(printing.subprocess, "run", run)
    return documents


def test_brother_queue_gets_one_raw_raster_job_per_stack_cut_only_after_each_stack(client, stack_factory, monkeypatch):
    from app import brother_raster
    first, second = stack_factory(count=3), stack_factory(count=2)
    install_fake_cups(monkeypatch)
    documents = capture_documents(monkeypatch)
    body = {"request_id": request_id(client, "print"), "stack_ids": [first["id"], second["id"]], "printer_queue": "Brother_QL"}
    response = client.post("/api/print-jobs", json=body)
    assert response.is_success, response.text
    assert response.json()["options"]["label_format"] == "brother"
    assert len(documents) == 2                                   # one job per stack
    for (argv, job), stack in zip(documents, [first, second]):
        assert argv[argv.index("raw") - 1] == "-o"
        commands = brother_raster.describe(job)
        ends = [c for c in commands if "rows," in c]
        assert ends[-1].endswith("print last page, then cut") and all("more pages follow" in c for c in ends[:-1])
        assert len(ends) == len(stack["specimens"]) and "auto cut on" not in commands
        assert "compression 0" in commands                       # USB: uncompressed, printed as it arrives
        printed = [code_id(zxingcpp.read_barcode(page).text) for page in brother_raster.pages(job)]
        assert printed == [specimen["id"] for specimen in stack["specimens"]]


def test_without_a_raw_usb_queue_labels_go_by_airprint(client, stack_factory, monkeypatch):
    stack = stack_factory(count=1)
    install_fake_cups(monkeypatch)
    monkeypatch.setattr(printing.printer_network, "devices", lambda *args: {"Brother_QL": "ipp://192.0.2.10/ipp/print"})
    documents = capture_documents(monkeypatch)
    body = {"request_id": request_id(client, "print"), "stack_ids": [stack["id"]], "printer_queue": "Brother_QL"}
    response = client.post("/api/print-jobs", json=body)
    assert response.json()["options"]["label_format"] == "airprint"
    assert documents[0][1][:4] == b"%PDF" and documents[0][0][2] == "Brother_QL"


def test_a_stopped_raw_queue_falls_back_to_airprint(monkeypatch):
    install_fake_cups(monkeypatch)
    monkeypatch.setattr(printing, "queue_health", lambda lpstat, name: {"state": "stopped" if name.endswith("_Raw") else "idle"})
    assert printing.route("Brother_QL", 62) == ("Brother_QL", "airprint")
    monkeypatch.setattr(printing, "queue_health", lambda lpstat, name: {"state": "idle"})
    assert printing.route("Brother_QL", 62) == ("Brother_QL_Raw", "brother")


def test_raw_queue_is_never_offered_to_staff(monkeypatch):
    install_fake_cups(monkeypatch)
    original = printing.subprocess.run
    def with_raw(argv, **kwargs):
        if argv[0].endswith("lpstat") and "-a" in argv:
            return subprocess.CompletedProcess(argv, 0, "Brother_QL accepting requests since today\n"
                                               "Brother_QL_Raw accepting requests since today\n", "")
        return original(argv, **kwargs)
    monkeypatch.setattr(printing.subprocess, "run", with_raw)
    assert [item["name"] for item in printing.printer_inventory()["printers"]] == ["Brother_QL"]


def test_airprint_switch_sends_the_pdf_instead(client, stack_factory, monkeypatch):
    stack = stack_factory(count=2)
    install_fake_cups(monkeypatch)
    monkeypatch.setattr(printing.printer_network, "preferences", lambda: {"label_format": "airprint"})
    documents = capture_documents(monkeypatch)
    body = {"request_id": request_id(client, "print"), "stack_ids": [stack["id"]], "printer_queue": "Brother_QL"}
    response = client.post("/api/print-jobs", json=body)
    assert response.json()["options"]["label_format"] == "airprint"
    assert len(documents) == 1 and documents[0][1][:4] == b"%PDF" and "raw" not in documents[0][0]


# ---------- nothing is sent unless every label checks out ----------

def raster_detail(specimen_ids, **text):
    return {"id": 7, "project_number": text.get("project", "4900000001"), "material_ref": text.get("material", "Fabric"),
            "test_code": "D5034", "preconditioning_code": "AR", "is_demo": text.get("demo", False),
            "specimens": [{"id": identifier, "number": number} for number, identifier in enumerate(specimen_ids, 1)]}


def test_verify_stack_job_rejects_wrong_order_and_changed_labels():
    from app import brother_raster
    from app.exports import labels_raster
    detail = raster_detail([11, 12, 13])
    labels = labels_raster(detail)
    job = brother_raster.stack_job(labels)
    codes = [label_code(item["id"]) for item in detail["specimens"]]
    printing.verify_stack_job(job, labels, codes)
    with pytest.raises(printing.PrintRejected, match="should scan as"):
        printing.verify_stack_job(job, labels, list(reversed(codes)))
    with pytest.raises(printing.PrintRejected, match="pieces selected"):
        printing.verify_stack_job(job, labels, codes[:2])
    other = labels_raster(raster_detail([11, 12, 14]))
    with pytest.raises(printing.PrintRejected, match="changed when encoded"):
        printing.verify_stack_job(job, other, codes)
    with pytest.raises(printing.PrintRejected, match="failed its check"):
        printing.verify_stack_job(job[:-1], labels, codes)


def test_a_label_that_will_not_scan_stops_the_whole_request_before_anything_is_sent(client, stack_factory, monkeypatch):
    from PIL import ImageDraw
    from app.exports import labels_raster
    first, second = stack_factory(count=2), stack_factory(count=2)
    calls = install_fake_cups(monkeypatch)
    def damaged(detail):
        labels = labels_raster(detail)
        if detail["id"] == second["id"]:
            ImageDraw.Draw(labels[1]).rectangle((10, 10, 200, 200), fill=1)   # wipe piece 2's code
        return labels
    monkeypatch.setattr(printing, "labels_raster", damaged)
    body = {"request_id": request_id(client, "print"), "stack_ids": [first["id"], second["id"]], "printer_queue": "Brother_QL"}
    response = client.post("/api/print-jobs", json=body)
    assert response.is_success, response.text
    assert response.json()["status"] == "failed"
    assert "label 2 should scan as" in response.json()["error"]
    assert not [call for call in calls if call[0].endswith("/lp")]      # stack 1 was not sent either


@pytest.mark.parametrize("detail", [
    raster_detail([1]),                                                     # shortest code
    raster_detail([MAX_ID]),                                                # longest code
    raster_detail([123], project="P" * 60, material="Woven polyester/cotton twill " * 6),   # shrinks to fit
    raster_detail([456], material="crème brûlée · Ünïcode — 240 g/m²", demo=True),
])
def test_raster_labels_scan_and_keep_clear_of_the_edges(detail):
    from app.exports import labels_raster
    for image, specimen in zip(labels_raster(detail), detail["specimens"]):
        assert image.size == (696, 271) and image.mode == "1"
        assert [found.text for found in zxingcpp.read_barcodes(image.convert("L"))] == [label_code(specimen["id"])]
        border = 4   # dots of white kept on every side of the printable area
        grey = image.convert("L")
        for box in [(0, 0, 696, border), (0, 271 - border, 696, 271), (0, 0, border, 271), (696 - border, 0, 696, 271)]:
            assert grey.crop(box).getextrema()[0] == 255, f"ink within {border} dots of the edge at {box}"


def test_raster_layout_matches_the_airprint_pdf():
    """Same barcode position and text block as the PDF the AirPrint path prints, at the printer's 300 dpi."""
    pymupdf = pytest.importorskip("pymupdf")
    from app.exports import labels_pdf, labels_raster, PRINTABLE_LEFT_MM, PRINTABLE_TOP_MM, DOTS_PER_MM
    detail = raster_detail([4242], material="Woven polyester/cotton twill, navy")
    raster = labels_raster(detail)[0].convert("L")
    page = pymupdf.open(stream=labels_pdf(detail), filetype="pdf")[0]
    pix = page.get_pixmap(dpi=300, colorspace=pymupdf.csGRAY)
    pdf = Image.frombytes("L", (pix.width, pix.height), pix.samples)
    left, top = round(PRINTABLE_LEFT_MM * DOTS_PER_MM), round(PRINTABLE_TOP_MM * DOTS_PER_MM)
    pdf = pdf.crop((left, top, left + 696, top + 271))
    def ink_box(image, x0, x1):
        return image.crop((x0, 0, x1, 271)).point(lambda v: 255 if v < 128 else 0).getbbox()
    split = 260                                    # between the code (ends ~252) and the text (starts ~276)
    code_r, code_p = ink_box(raster, 0, split), ink_box(pdf, 0, split)
    text_r, text_p = ink_box(raster, split, 696), ink_box(pdf, split, 696)
    centre = lambda b: ((b[0] + b[2]) / 2, (b[1] + b[3]) / 2)
    assert all(abs(a - b) <= 4 for a, b in zip(centre(code_r), centre(code_p))), (code_r, code_p)
    assert all(abs(a - b) <= 3 for a, b in zip(text_r, text_p)), (text_r, text_p)
