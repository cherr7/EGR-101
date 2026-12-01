# Printer setup and labels

## Who talks to the printer

Only the **Mac** talks to the printer. When anyone presses Print in the staff app, the browser asks the Mac, and the Mac sends the job to its own macOS printer queue. Staff computers don't need printer drivers, and **the Pis never need the printer.**

```
staff browser ──▶ Mac (port 8120) ──▶ macOS printer queue ──USB or Wi-Fi──▶ QL-810W
```

So the only requirement is: **the Mac must be able to reach the printer**, either by a USB cable or because both are on the same network.

## What to plug in

| Cable | Needed? |
| --- | --- |
| Printer power (AC adapter to wall) | **Always.** There's no battery built in. Brother sells an optional PA-BT-4000LI battery, which is why the panel has a battery light; without it, ignore that light. |
| USB from printer to Mac | Only if you connect by USB. The printer has a USB-B port and the MacBook Neo has USB-C, so use a USB-C to USB-B cable or an adapter. Not needed for Wi-Fi. |
| Network cable | No. The QL-810W has no Ethernet port; it's USB or Wi-Fi. |

**Turn Editor Lite off.** If the green Editor Lite light is on, the printer shows up on the Mac as a USB drive instead of a printer. Hold the Editor Lite button until the green light goes off.

## Option A: USB (simplest, recommended if the printer sits next to the Mac)

1. Plug in printer power, turn it on, make sure Editor Lite is off.
2. Connect the USB cable to the Mac.
3. On the Mac: **System Settings → Printers & Scanners → Add Printer, Scanner or Fax…**
4. Select **Brother QL-810W** (Kind: USB). Under **Use**, AirPrint is fine to start (see "AirPrint or Brother driver" below). Click Add.
5. Check it worked; see "Check the Mac can print" below.

## Fast printing over USB (Brother's own format)

With the printer on USB, the app sends each stack in Brother's own raster format instead of AirPrint: one job per stack, every piece's label on one strip, **one cut after the stack's last label**. Over USB the QL prints while the data is still arriving ([raster reference](https://download.brother.com/welcome/docp100278/cv_ql800_eng_raster_101.pdf) p.4), so a 12-piece stack takes about 6 s instead of about 28 s by AirPrint.

| Same 12-piece stack, one cut (Dec 1, 2026) | Time |
| --- | --- |
| AirPrint (PDF, Wi-Fi) | 27.4 s |
| Brother raster, Wi-Fi port 9100 | 12.9–14.3 s, uneven: the printer takes the data in batches |
| **Brother raster, USB** | **5.8–6.1 s**, steady (about 0.5 s per pair of labels) |

**Set up once** (printer on USB, Editor Lite off): `bash scripts/setup-raw-label-queue.sh` on the Mac. It adds `Brother_QL_810W_Raw` on the printer's plain `usb://` address. macOS 27 refuses "raw" queues, so the script gives the queue a minimal PPD instead; the app submits with `lp -o raw`, which skips every filter, so Brother's bytes reach the printer untouched (lpadmin warns that printer drivers are deprecated; it still works). Staff never see this queue; the Print panel still shows `Brother_QL_810W`.

From the app on the lab Neo (v2026.12.01-1): a 12-piece stack was checked and submitted in 0.42 s and had left the Mac for the printer 4.64 s after Print was pressed.

**Which path a print takes:**
- USB printer connected and `Brother_QL_810W_Raw` present → Brother raster to the raw queue.
- USB unplugged → the Wi-Fi queue, by AirPrint (PDF), exactly as before.
- No raw queue, the raw queue stopped, or `"label_format": "airprint"` in `printer.json` → AirPrint.

**Checked before anything is sent.** The app renders the labels straight onto the printer's 300 dpi dots (Data Matrix modules exactly 13 dots), builds the job, then checks the bytes it is about to send against the raster reference: one invalidate and initialize, Brother's command order on every page, 62 × 29 mm die-cut media for the printer to check against the loaded roll, auto cut off and cut at end on, exactly 271 rows of 90 bytes, `0Ch` between pages and `1Ah` only after the last. It decodes the job back into labels, requires them to be pixel-identical to what it rendered, and reads every label's Data Matrix back as that piece's code, in piece order. If any stack fails, nothing in the request is sent and the print is recorded as failed with the reason.

## Option B: Wi-Fi

**The app needs Local Network access** on macOS to reach a Wi-Fi printer itself (System health, and finding the printer when its address changes). Without it, System health shows the label printer as not connected even when it prints. Allow it in **System Settings → Privacy & Security → Local Network** (Python). CUPS printing itself doesn't need this.

Wi-Fi only helps if the printer needs to sit away from the Mac. The printer and Mac must be on the **same network** (same Wi-Fi/subnet) for the Mac to find it automatically. Staff computers and Pis don't need to reach it.

**Join the printer to Wi-Fi.** Pick whichever your network allows:

- **WPS (home-style router with a WPS button):** press WPS on the router, then within two minutes hold the printer's **Wi-Fi** button for about five seconds until the Wi-Fi light starts flashing. When it stays lit, it's connected.
- **No WPS (most campus/office networks):** connect the printer to the Mac by USB first, then use Brother's wireless setup tool for the QL-810W from [Brother's download page](https://support.brother.com/) (choose QL-810W and your macOS version) to enter the network name and password. Then unplug the USB cable.
- **Enterprise Wi-Fi (username + password logins such as eduroam) or a network with a sign-in web page:** the printer usually can't join these. Use USB (Option A), or ask IT for a device network and a reserved address for the printer.

**Add it on the Mac:**

1. **System Settings → Printers & Scanners → Add Printer, Scanner or Fax…**
2. It should appear as **Brother QL-810W** (Kind: Bonjour). Select it and click Add.
3. If it doesn't appear but the printer is on the network (for example on a different subnet), use the **IP** tab: enter the printer's IP address, Protocol **IPP**, then Add. Ask IT for a reserved address so it doesn't change.

### What worked on DukeOpen (Nov 12, 2026)

1. Register the printer's MAC address on DukeReg. The MAC is on the printer's Network Status page, or on its settings report (hold Cut for about a second). Then wait about an hour.
2. Join the network: open the printer's own web page over USB (`http://localhost:<port>/` on the Mac; the port shows in its Bonjour record). Log in with the "Pwd" password from the printer's label. Under **Network → Wireless → Wireless (Personal)**, click **Browse**, choose `DukeOpen`, keep Open System / None, and Submit. Restart the printer. The Wi-Fi light goes steady, and **TCP/IP (Wireless)** shows a 10.194.x.x address.
3. Add it by IP on the Mac. DukeOpen doesn't pass the printer's Bonjour name, so it won't appear on its own:
   `lpadmin -p Brother_QL_810W_WiFi -E -v ipp://<printer-ip>/ipp/print -m everywhere`
4. In the app's Print panel, pick the Wi-Fi printer and tick **Default for everyone**. The Mac saves that choice, and every staff browser starts on that printer. `TRACKER_PRINTER_QUEUE`, if set, overrides it.

Keep both queues. **If the USB printer isn't plugged in and the Wi-Fi queue answers, a print job goes to Wi-Fi** for that job only, and the Print panel says so. The default stays USB. The pair is found by name (`Brother_QL_810W` and `Brother_QL_810W_WiFi`); set `"fallback_queue"` in `printer.json` in the data folder to name another.

**If the printer gets a new address**, the Mac finds it: every 10 minutes, if the Wi-Fi queue doesn't answer, it looks for the printer by Bonjour, matching the UUID the printer reports over USB, then in the Mac's ARP table, and points the Wi-Fi queue at the new address. If macOS doesn't allow the change, System health shows "Wi-Fi printer is now at <address>". A reserved address from OIT (and later UL IT) makes this unnecessary.

### Can I just use AirPrint if they're on the same Wi-Fi?

Yes, to get started. Brother lists the QL-810W as AirPrint-capable, so macOS can add it without installing anything, by USB or Wi-Fi. The app prints by sending each label to the Mac queue with these options:

```
lp -d <queue> -o media=Custom.62x29mm -o CutMedia=EndOfJob …   # one job per stack: one strip, one cut
```

On the host MacBook Neo (macOS 27.2), plugging the printer in by USB created the queue `Brother_QL_810W` automatically. It is an AirPrint queue over USB (`ippusb://…`, driver "Brother QL-810W-AirPrint"), and it was set as the default printer. That queue offers `CutMedia` = None / **EndOfPage** (default) / EndOfJob, and accepts `Custom.WIDTHxHEIGHT` page sizes, so the app's options are recognised. No Brother software is installed. Whether the printer actually cuts and sizes 62 × 29 mm correctly is confirmed only by the first physical print. If labels come out the wrong size, scaled, or uncut, install Brother's **CUPS driver** for the QL-810W from Brother's download page, remove the queue, add the printer again, and under **Use** pick the Brother QL-810W driver instead of AirPrint.

## Printer lights

| Light | Meaning |
| --- | --- |
| Status green, steady | Ready. |
| Status red, blinking | No usable roll: none loaded, not seated, cover open, roll finished, or a feed error. The Mac's queue shows `media-empty` / `media-needed`. Reseat or replace the roll and close the cover; a waiting job then prints. |
| Status orange, blinking | Print head cooling. Wait. |
| Editor Lite green | Editor Lite is on; turn it off (see above). |
| Battery light | Only used with the optional battery. |

## Check the Mac can print

1. In Terminal: `lpstat -p` should list the queue (for example `Brother_QL_810W`) as idle/enabled.
2. Start the app and open **http://127.0.0.1:8120/api/printers**. The queue should be listed. The same list appears in the app's Print dialog.
3. Print one label from the app (see "Label rolls" below for which roll), then scan it with the Eyoyo into a blank text editor. You should get exactly the digits printed after "No." plus Enter.

If the app says CUPS is unavailable, the Mac has no printer queue yet. PDF preview and download still work.

## Label rolls

The app's labels are laid out for **DK-1209: 62 mm wide × 29 mm long die-cut**, one label per page, with a cut after each one.

| Roll | Works with the app? | Use it for |
| --- | --- | --- |
| **DK-1209** 62 × 29 mm die-cut | Yes, this is the target roll. | Real use. |
| **DK-2251** 62 mm continuous, red/black | Yes, for testing. Same 62 mm width, so app labels print at the real layout and the cutter cuts every 29 mm instead of at die-cut gaps. The app prints black only. | **Testing now**, before DK-1209 arrives. Each label uses about 29 mm of tape (roughly 34 per metre), so print 1–3 at a time if the roll is nearly empty. |
| **DK-1201** 29 × 90 mm die-cut address labels | No. It's 29 mm wide, not 62 mm, so the app's 62 × 29 mm page doesn't fit. Expect a size error or a clipped label. | A plain "can the Mac reach the printer" check only: print the macOS queue's test page or a small TextEdit note with the paper size set to the 29 × 90 mm label. |

Swapping rolls: open the top cover, lift out the roll with its spool, drop the new one in so the guide sits in the slot, feed the end to the cutter, close the cover. The printer reads the roll type itself.

**Test order with what you have now:** add the queue (USB or Wi-Fi) → check `lpstat -p` and `/api/printers` → load the DK-2251 and print one label from the app → scan it. When DK-1209 arrives, repeat once and run the physical checklist at the bottom.

The QL-810W is direct thermal: no ink or ribbon. Labels can fade with heat and light, and their adhesion to fabric through laundering or heat has not been tested.

## What the label contains

PostgreSQL numbers every stack and every piece sequentially when a reviewed prep row is registered. A label carries one thing: the **specimen's label code**, its number followed by one [Damm](https://en.wikipedia.org/wiki/Damm_algorithm) check digit. Specimen 12345 is `123459`. The check digit catches every single wrong digit and every swap of two neighbouring digits, so a code typed from a damaged label can't land on another real specimen. Codes are 2 to 20 digits and contain no URL, project, prefix or Enter. Stacks have no labels of their own; scanning any piece finds its stack.

The symbol is a standard **ECC200 Data Matrix**, always **16 × 16 modules** plus a one-module quiet zone, whatever the code length. Digits only, because a USB keyboard scanner can mangle punctuation through keyboard layouts and Caps Lock. Reprinting reuses the same number and doesn't create another specimen.

**Layout:** 3 mm margin on all four sides (Brother's minimum is 1.5 mm at the sides and 3 mm at each end). The 19.4 mm Data Matrix is on the left. The right side shows project, material, test, treatment, "Piece n / N", and the code as "No.". Text that won't fit at 7 pt shrinks (down to 4 pt) instead of making the label longer. Reference: [Brother QL-800/810W/820NWB Raster Command Reference](https://download.brother.com/welcome/docp100278/cv_ql800_eng_raster_101.pdf).

## Scanner check

The Eyoyo EYH2 acts as a USB keyboard: a scan types the digits, then Enter. `python3 scripts/barcode-test-sheet.py` writes `output/qa/barcode-test-sheet.pdf`. Page 1 has real label codes at the 19.4 mm size, shortest to longest; page 2 has Code 128, Code 39, EAN-13, QR and Data Matrix checks. Scan into a blank text editor and confirm exactly the digits, one Enter, no extra prefix/suffix or substitutions.

## Print status

Each submission has a durable print-request ID (`print-<n>`, reserved from the Mac). Retrying the same request returns its recorded state instead of sending a duplicate job. **Submitted** means CUPS accepted the job; it doesn't prove a label came out, cut correctly or went on the right specimen.

The print dialog shows each printer's CUPS state (offline, out of labels, jam, cover open, paused) and any jobs already waiting. After printing, it keeps checking until the labels have left the Mac's queue; while they wait, don't reprint. macOS holds jobs for an offline printer and prints them when it comes back. The dialog never picks the Mac's default office printer for you. The full review is in [PRINTING_REVIEW.md](PRINTING_REVIEW.md). A registered job can preview or print up to 1,000 stacks or 5,000 labels at once.

## Physical acceptance checklist (on DK-1209)

- Roll, page size, cutter behaviour, orientation and scale are right.
- Text is readable and the Data Matrix quiet zone is clear.
- First, middle and last labels of a few stacks scan to the right specimen.
- Reprints refer to the same specimen.
- Labels stay on and stay readable through the lab's handling.
- First-read rate and final-Enter-to-green time on the Pi/Eyoyo/printed stock.

Software tests decode the rendered labels and mock CUPS; they don't replace these checks.
