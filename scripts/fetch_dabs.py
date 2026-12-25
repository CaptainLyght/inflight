#!/usr/bin/env python3
"""
fetch_dabs.py - Daily Swiss DABS fetcher for the iPhone flight map (InFlight / Flugkarte).

Primary source: official Skyguide "Daily Airspace Bulletin Switzerland" (DABS),
https://www.skybriefing.com/en/dabs (public, no login). The PDF is served through a
Vaadin session, so the download drives headless Chromium via Playwright.

Cross-check source: SHV/FSVL DABS archive https://airspace.shv-fsvl.ch/dabs-archive
(mirror of the Skyguide DABS PDFs). If the mirror offers the same version and the
bytes differ, or the mirror offers a newer version, the script fails.

Parsing is column-based (word coordinates from pdftotext -bbox-layout) on all text
pages and handles:
  * "!" change markers (new/changed rows versus the previous DABS version),
  * the NOTAM number printed on the second line of an LS-R / LS-D row,
  * additional UTC validity windows on continuation lines,
  * multi-line NOTAM item E text, page breaks (3-page DABS), "None" and
    "There are no planned activities for dd.mm.yyyy".
Every text line inside the tables must be accounted for, otherwise the script fails.

Safety behaviour: on ANY error nothing is written (exit code 2) and an existing
output file is left untouched. The output is written atomically.

Usage:
  python3 fetch_dabs.py                  # today (Europe/Zurich)
  python3 fetch_dabs.py --date 2026-12-22
  python3 fetch_dabs.py --pdf local.pdf  # parse a local DABS PDF
  options: --out PATH  --keep-pdf PATH  --no-crosscheck
"""
import argparse
import datetime as dt
import hashlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.request
from xml.etree import ElementTree as ET

try:
    from zoneinfo import ZoneInfo
    TZ = ZoneInfo("Europe/Zurich")
except Exception:  # pragma: no cover
    TZ = None

HERE = os.path.dirname(os.path.abspath(__file__))
DABS_PAGE = "https://www.skybriefing.com/en/dabs"
SOURCE_NAME = "Skyguide DABS (skybriefing.com)"
SHV_ARCHIVE = "https://airspace.shv-fsvl.ch/dabs-archive"
UA = "Mozilla/5.0 (X11; Linux x86_64) InFlight-DABS-check"

MIL_IDS = {
    "LSMM": ["LSMM_CTR", "LSMM_TMA"],
    "LSGS": ["LSGS_CTR", "LSGS_TMA"],
    "LSME": ["LSME_CTR"],
    "LSMA": ["LSMA_CTR"],
    "LSZC": ["LSZC_CTR"],
    "LSMP": ["LSMP_CTR"],
    "LSGR": ["LSGR_DABS"],
}
MIL_NAMES = {
    "LSMM": "MEIRINGEN", "LSGS": "SION", "LSME": "EMMEN", "LSMA": "ALPNACH",
    "LSZC": "BUOCHS", "LSMP": "PAYERNE", "LSGR": "REICHENBACH",
}


class DabsError(Exception):
    pass


def zurich_now():
    return dt.datetime.now(TZ) if TZ else dt.datetime.now()


# ---------------------------------------------------------------- download
DOWNLOAD_ATTEMPTS = 4
DOWNLOAD_BACKOFF_S = (60, 75, 90)  # wait before attempts 2, 3 and 4
# Cross-check conflicts (SHV mirror lists a newer version, or mirror copy differs) can be a
# short propagation lag between skybriefing and the SHV mirror. The whole fetch+validate
# cycle is repeated after a pause; if the conflict persists, the script still fails.
CYCLE_ATTEMPTS = 3
CYCLE_BACKOFF_S = (60, 90)


def download_dabs_pdf(target_date, out_pdf):
    """Download with up to DOWNLOAD_ATTEMPTS tries on transient skybriefing timeouts/network errors.

    If every attempt fails, the last error is re-raised so the caller can fall back to the
    SHV mirror; main() keeps its fail-safe behaviour (nothing written, exit code 2) if that
    fallback is not fully validated either.
    """
    for attempt in range(1, DOWNLOAD_ATTEMPTS + 1):
        try:
            return _download_dabs_pdf_once(target_date, out_pdf)
        except Exception as e:
            # Includes DabsError from an incomplete Vaadin page ("not offered") or a non-PDF
            # response: both can be transient while skybriefing is slow or redeploying.
            if attempt >= DOWNLOAD_ATTEMPTS:
                print("Skybriefing download failed on attempt %d/%d: %s: %s" % (attempt, DOWNLOAD_ATTEMPTS, type(e).__name__, e),
                      file=sys.stderr)
                raise
            wait = DOWNLOAD_BACKOFF_S[attempt - 1]
            print("Skybriefing download attempt %d/%d failed: %s: %s; retrying in %d s"
                  % (attempt, DOWNLOAD_ATTEMPTS, type(e).__name__, e, wait), file=sys.stderr)
            time.sleep(wait)


def _download_dabs_pdf_once(target_date, out_pdf):
    """Download the DABS PDF for target_date from skybriefing via headless Chromium."""
    from playwright.sync_api import sync_playwright

    want = "DABS-%04d/%02d/%02d" % (target_date.year, target_date.month, target_date.day)
    exe = None
    for cand in ("/usr/bin/google-chrome", "/usr/bin/google-chrome-stable",
                 "/usr/bin/chromium", "/usr/bin/chromium-browser"):
        if os.path.exists(cand):
            exe = cand
            break
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True, executable_path=exe) if exe else p.chromium.launch(headless=True)
        try:
            ctx = browser.new_context()
            page = ctx.new_page()
            states = []

            def on_resp(r):
                if "resource_id=APP" in r.url:
                    try:
                        states.append(r.text())
                    except Exception:
                        pass

            page.on("response", on_resp)
            # "commit" returns as soon as the response starts; the Vaadin app data is then
            # awaited below. Waiting for domcontentloaded hit the 60 s limit on slow loads.
            page.goto(DABS_PAGE, wait_until="commit", timeout=90000)
            links = {}
            for _ in range(120):
                page.wait_for_timeout(500)
                for txt in states:
                    for cap, path in re.findall(
                        r'"caption":"(DABS-\d{4}/\d{2}/\d{2})".*?"uRL":"app://([^"]+\.pdf)"', txt
                    ):
                        links[cap] = path
                if want in links:
                    break
            if want not in links:
                raise DabsError("DABS for %s not offered on %s (available: %s)" % (want, DABS_PAGE, sorted(links)))
            href = page.evaluate(
                """(cap) => { const a=[...document.querySelectorAll('a')].find(x=>x.textContent.trim()===cap); return a ? a.href : null; }""",
                want,
            )
            if not href:
                base = page.url.split("?")[0]
                href = (
                    base
                    + "?p_p_id=ch_skyguide_ibs_portal_dabs_DabsUI&p_p_lifecycle=2&p_p_state=normal&p_p_mode=view"
                    + "&p_p_resource_id=APP&p_p_cacheability=cacheLevelPage&_ch_skyguide_ibs_portal_dabs_DabsUI_v-resourcePath=%2F"
                    + links[want].replace("/", "%2F")
                )
            resp = ctx.request.get(href, timeout=60000)
            body = resp.body()
            status = resp.status
        finally:
            browser.close()
    if not body.startswith(b"%PDF"):
        raise DabsError("Download did not return a PDF (HTTP %s, %d bytes)" % (status, len(body)))
    with open(out_pdf, "wb") as f:
        f.write(body)
    return out_pdf


def _http_get(url, timeout=30):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.status, r.read()


def download_shv_mirror_pdf(target_date, out_pdf):
    """Fallback: newest SHV-archive copy of the official Skyguide DABS for target_date.

    Used only when skybriefing could not be downloaded. The PDF still goes through the full
    parse, date, chart and completeness validation in build().
    """
    ymd = target_date.strftime("%y%m%d")
    last = None
    for attempt in range(1, 4):
        try:
            st, page = _http_get(SHV_ARCHIVE)
            if st != 200:
                raise DabsError("SHV archive HTTP %s" % st)
            versions = sorted({int(v) for v in re.findall(r"dabs-archive/%s/(\d)" % ymd, page.decode("utf-8", "replace"))})
            if not versions:
                raise DabsError("no SHV archive entry for %s" % target_date.isoformat())
            v = max(versions)
            st, mirror = _http_get("%s/%s/%d" % (SHV_ARCHIVE, ymd, v))
            if st != 200 or not mirror.startswith(b"%PDF"):
                raise DabsError("SHV mirror PDF download failed (HTTP %s)" % st)
            with open(out_pdf, "wb") as f:
                f.write(mirror)
            return out_pdf, v
        except Exception as e:
            last = e
            if attempt < 3:
                print("SHV mirror attempt %d/3 failed: %s: %s; retrying in 30 s" % (attempt, type(e).__name__, e), file=sys.stderr)
                time.sleep(30)
    raise DabsError("SHV mirror fallback failed: %s" % last)


def crosscheck_shv(pdf_bytes, target_date, version):
    """Compare with the SHV DABS mirror. Returns a status string; raises DabsError on conflict."""
    ymd = target_date.strftime("%y%m%d")
    try:
        st, page = _http_get(SHV_ARCHIVE)
        if st != 200:
            return "unavailable (HTTP %s)" % st
    except Exception as e:
        return "unavailable (%s)" % e.__class__.__name__
    versions = sorted({int(v) for v in re.findall(r"dabs-archive/%s/(\d)" % ymd, page.decode("utf-8", "replace"))})
    if not versions:
        return "no entry for %s in SHV archive" % target_date.isoformat()
    if version is not None and max(versions) > version:
        raise DabsError("SHV mirror lists DABS version %d for %s, skybriefing delivered version %d"
                        % (max(versions), target_date.isoformat(), version))
    if version is None or version not in versions:
        return "version %s not (yet) in SHV archive (mirror has %s)" % (version, versions)
    try:
        st, mirror = _http_get("%s/%s/%d" % (SHV_ARCHIVE, ymd, version))
    except Exception as e:
        return "download failed (%s)" % e.__class__.__name__
    if st != 200 or not mirror.startswith(b"%PDF"):
        return "download failed (HTTP %s)" % st
    if hashlib.sha256(mirror).digest() != hashlib.sha256(pdf_bytes).digest():
        # compare text instead of bytes (metadata could differ); text must be identical
        a = subprocess.run(["pdftotext", "-layout", "-", "-"], input=mirror, capture_output=True).stdout
        b = subprocess.run(["pdftotext", "-layout", "-", "-"], input=pdf_bytes, capture_output=True).stdout
        if a != b or not a.strip():
            raise DabsError("SHV mirror copy of DABS %s V%s differs from skybriefing PDF" % (target_date.isoformat(), version))
        return "identical text (bytes differ)"
    return "identical (sha256)"


# ---------------------------------------------------------------- text extraction
MONTHS = {m: i for i, m in enumerate(
    ["JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"], 1)}


def pdf_pages_words(pdf_path):
    r = subprocess.run(["pdftotext", "-bbox-layout", pdf_path, "-"], capture_output=True, text=True)
    if r.returncode != 0 or "<page" not in r.stdout:
        raise DabsError("pdftotext failed: %s" % r.stderr.strip()[:300])
    xml = re.sub(r'\sxmlns="[^"]+"', "", r.stdout, count=1)
    root = ET.fromstring(xml)
    pages = []
    for p in root.iter("page"):
        ws = []
        for w in p.iter("word"):
            ws.append({"x0": float(w.get("xMin")), "x1": float(w.get("xMax")),
                       "y0": float(w.get("yMin")), "y1": float(w.get("yMax")), "t": w.text or ""})
        pages.append(ws)
    return pages


def group_lines(ws):
    lines = []
    for w in sorted(ws, key=lambda w: (w["y0"], w["x0"])):
        yc = (w["y0"] + w["y1"]) / 2.0
        for L in lines:
            if abs(L["yc"] - yc) < 3.0:
                L["ws"].append(w)
                break
        else:
            lines.append({"yc": yc, "ws": [w]})
    for L in lines:
        L["ws"].sort(key=lambda w: w["x0"])
        L["text"] = " ".join(w["t"] for w in L["ws"])
    lines.sort(key=lambda L: L["yc"])
    return lines


# Fixed column boundaries (PDF points, A4 landscape 842 pt) measured on the data rows
# of 100 official DABS PDFs (28.11.-23.12.2026): id x>=28.8, validity x>=77.6,
# lower x>=137.1, upper x>=208.0, centre x>=278.9, radius x>=358.2, item E x>=437.6.
BOUNDS = [27.5, 74.0, 132.0, 200.0, 272.0, 354.0, 432.0]


def line_cols(L, bounds=None):
    cols = {k: [] for k in ("mark", "id", "val", "low", "up", "ctr", "rad", "txt", "end")}
    b = BOUNDS
    for w in L["ws"]:
        x = w["x0"]
        if w["t"] == "!" and x > 810:
            cols["end"].append("!")
        elif x < b[0]:
            cols["mark"].append(w["t"])
        elif x < b[1]:
            cols["id"].append(w["t"])
        elif x < b[2]:
            cols["val"].append(w["t"])
        elif x < b[3]:
            cols["low"].append(w["t"])
        elif x < b[4]:
            cols["up"].append(w["t"])
        elif x < b[5]:
            cols["ctr"].append(w["t"])
        elif x < b[6]:
            cols["rad"].append(w["t"])
        else:
            cols["txt"].append(w["t"])
    return {k: " ".join(v).strip() for k, v in cols.items()}


def header_bounds(lines):
    for L in lines:
        txt = L["text"]
        if "Validity" in txt and "Lower" in txt and "Upper" in txt and "Center" in txt and "Radius" in txt:
            return BOUNDS
    return None


ID_RE = re.compile(r"^(LS[RDP]\s?\d+[A-Z]?|[A-Z]\d{4}/\d{2}|\d{4}/\d{2})$")
NOTAM_RE = re.compile(r"^[A-Z]\d{4}/\d{2}$")
AREA_RE = re.compile(r"^LS([RDP])\s?(\d+[A-Z]?)$")
VAL_RE = re.compile(r"^(\d{4})\s*-\s*(\d{4})$")
LAT_RE = re.compile(r"^(\d{6})N$")
LON_RE = re.compile(r"^(\d{7})E$")
RAD_RE = re.compile(r"^([\d.]+)\s*KM\s*/\s*([\d.]+)\s*NM$")
NONE_RE = re.compile(r"^(None|There are no planned activities for \d{2}\.\d{2}\.\d{4})$")


def dms_to_deg(s, n):
    return int(s[:n]) + int(s[n:n + 2]) / 60.0 + int(s[n + 2:n + 4]) / 3600.0


def utc_hhmm_to_local(hhmm, date):
    h, m = int(hhmm[:2]), int(hhmm[2:])
    t = dt.datetime(date.year, date.month, date.day, tzinfo=dt.timezone.utc) + dt.timedelta(hours=h, minutes=m)
    if TZ:
        t = t.astimezone(TZ)
    return t.strftime("%H:%M")


def parse_pdf(pdf_path):
    pages = pdf_pages_words(pdf_path)
    if len(pages) < 2:
        raise DabsError("DABS PDF has %d page(s), expected chart + table page" % len(pages))
    meta = {}
    sections = {"chart": [], "notShown": []}
    none_flag = {"chart": False, "notShown": False}
    seen_header = {"chart": False, "notShown": False}
    current = None
    finished = False
    problems = []
    bounds = None

    for pi, ws in enumerate(pages):
        if pi == 0:
            continue  # page 1 = chart (raster)
        lines = group_lines(ws)
        page_text = " ".join(L["text"] for L in lines)
        m = re.search(r"DABS Date:\s*(\d{4})\s+([A-Z]{3})\s+(\d{1,2})\b", page_text)
        if not m:
            raise DabsError("page %d: 'DABS Date' not found" % (pi + 1))
        d = "%s-%02d-%02d" % (m.group(1), MONTHS.get(m.group(2), 0), int(m.group(3)))
        if meta.setdefault("dabsDate", d) != d:
            raise DabsError("pages show different DABS dates")
        m = re.search(r"Version\s+(\d+)\s*-\s*generated:\s*(\d{2}\.\d{2}\.\d{4}\s+\d{2}:\d{2}\s+UTC)", page_text)
        if not m:
            raise DabsError("page %d: 'Version N - generated' not found" % (pi + 1))
        if meta.setdefault("version", int(m.group(1))) != int(m.group(1)):
            raise DabsError("pages show different DABS versions")
        meta["generatedUtc"] = m.group(2)
        hb = header_bounds(lines)
        if hb:
            bounds = hb
        if bounds is None:
            raise DabsError("page %d: table header not found" % (pi + 1))

        cont = pi > 1 and current is not None  # continuation page: table continues after repeated header
        started = False
        in_header = False
        last_row = sections[current][-1] if (started and sections[current]) else None
        for L in lines:
            t = L["text"].strip()
            if not started and cont:
                if "Firing-Nr" in t or t.startswith("NOTAM-Nr"):
                    started = True
                    in_header = True
                elif t.startswith("For detailed information regarding the DABS"):
                    finished = True
                    continue
                elif "Activities not shown on the DABS Chart Side" in t:
                    started = True
                    current = "notShown"
                    seen_header["notShown"] = True
                    in_header = True
                    last_row = None
                continue
            if not started:
                if "Firings / AIP-Areas / Warnings" in t:
                    started = True
                    current = "chart"
                    seen_header["chart"] = True
                    in_header = True
                continue
            if finished:
                if t.startswith("!") or t.startswith("Page ") or "MICAMS" in t:
                    continue
                problems.append("p%d unexpected text after end: %r" % (pi + 1, t[:80]))
                continue
            if t.startswith("Page ") and "MICAMS" in t:
                continue
            if "Firings / AIP-Areas / Warnings" in t:
                continue
            if "Activities not shown on the DABS Chart Side" in t:
                current = "notShown"
                seen_header["notShown"] = True
                in_header = True
                last_row = None
                continue
            if t.startswith("For detailed information regarding the DABS"):
                finished = True
                continue
            if in_header:
                if re.search(r"NOTAM-Nr|Firing-Nr|^AIP-Area|^UTC$|\(m/ft|^or FL\)( or FL\))?$", t):
                    continue
                in_header = False
            if NONE_RE.match(t):
                if sections[current]:
                    problems.append("p%d 'None' together with rows in %s" % (pi + 1, current))
                none_flag[current] = True
                continue
            c = line_cols(L, bounds)
            if c["mark"] and c["mark"] != "!":
                problems.append("p%d unexpected marker %r" % (pi + 1, c["mark"]))
            if c["end"] and c["end"] != "!":
                problems.append("p%d unexpected right-margin text %r" % (pi + 1, c["end"]))
            changed = c["mark"] == "!" or c["end"] == "!"
            ident = c["id"].replace(" ", "")
            is_new = bool(c["low"] or c["up"])
            if is_new:
                if not ID_RE.match(ident):
                    problems.append("p%d row with unrecognised id %r: %r" % (pi + 1, c["id"], t[:100]))
                    continue
                vm = VAL_RE.match(c["val"])
                if not vm:
                    problems.append("p%d row %s: bad validity %r" % (pi + 1, ident, c["val"]))
                    continue
                if not (c["low"] and c["up"]):
                    problems.append("p%d row %s: missing limit" % (pi + 1, ident))
                row = {
                    "notam": ident,
                    "areaId": None,
                    "validityUtc": vm.group(1) + "-" + vm.group(2),
                    "validityWindowsUtc": [vm.group(1) + "-" + vm.group(2)],
                    "lower": c["low"],
                    "upper": c["up"],
                    "center": None,
                    "radiusNm": None,
                    "text": c["txt"],
                    "changed": changed,
                    "section": current,
                }
                if AREA_RE.match(ident):
                    row["areaId"] = ident
                ctr = c["ctr"].split()
                if ctr:
                    if len(ctr) == 2 and LAT_RE.match(ctr[0]) and LON_RE.match(ctr[1]):
                        row["center"] = [round(dms_to_deg(ctr[0], 2), 6), round(dms_to_deg(ctr[1], 3), 6)]
                    else:
                        problems.append("p%d row %s: bad centre %r" % (pi + 1, ident, c["ctr"]))
                if c["rad"]:
                    rm = RAD_RE.match(c["rad"])
                    if rm:
                        row["radiusNm"] = float(rm.group(2))
                        row["radiusKm"] = float(rm.group(1))
                    else:
                        problems.append("p%d row %s: bad radius %r" % (pi + 1, ident, c["rad"]))
                if none_flag[current]:
                    problems.append("p%d row after 'None' in %s" % (pi + 1, current))
                sections[current].append(row)
                last_row = row
                continue
            # continuation line
            if last_row is None:
                problems.append("p%d continuation without row: %r" % (pi + 1, t[:100]))
                continue
            if c["low"] or c["up"] or c["ctr"] or c["rad"]:
                problems.append("p%d unexpected columns in continuation: %r" % (pi + 1, t[:100]))
            if ident:
                if NOTAM_RE.match(ident) and last_row["areaId"] and "notamNo" not in last_row:
                    last_row["notamNo"] = ident
                elif ID_RE.match(ident):
                    problems.append("p%d unexpected id line %r" % (pi + 1, t[:100]))
                else:
                    problems.append("p%d unrecognised id column %r" % (pi + 1, c["id"]))
            if c["val"]:
                vm = VAL_RE.match(c["val"])
                if vm:
                    last_row["validityWindowsUtc"].append(vm.group(1) + "-" + vm.group(2))
                else:
                    problems.append("p%d bad validity continuation %r" % (pi + 1, c["val"]))
            if c["txt"]:
                last_row["text"] = (last_row["text"] + " " + c["txt"]).strip()
            if changed:
                last_row["changed"] = True
        if pi == len(pages) - 1 and not finished:
            raise DabsError("end marker 'For detailed information regarding the DABS' not found")

    for s in ("chart", "notShown"):
        if not seen_header[s]:
            raise DabsError("section %s not found" % s)
        if not sections[s] and not none_flag[s]:
            raise DabsError("section %s is empty but not marked 'None'" % s)
    if problems:
        raise DabsError("unparsed/invalid DABS table content: " + " | ".join(problems[:12]))
    meta["noneOnChart"] = none_flag["chart"]
    return meta, sections


# ---------------------------------------------------------------- chart cross-check
def chart_red_clusters(pdf_path):
    """Count red markings on the chart that are larger than aerodrome symbols (active areas/labels)."""
    try:
        import pymupdf
        import numpy as np
        import cv2
        from PIL import Image
    except Exception as e:  # pragma: no cover
        return {"available": False, "error": "missing library: %s" % e}
    doc = pymupdf.open(pdf_path)
    page = doc[0]
    imgs = page.get_images(full=True)
    if not imgs:
        return {"available": False, "error": "no chart image"}
    xref = max(imgs, key=lambda im: im[2] * im[3])[0]
    info = doc.extract_image(xref)
    a = np.array(Image.open(io.BytesIO(info["image"])).convert("RGB"))
    H, W = a.shape[:2]
    red = ((a[:, :, 0] == 255) & (a[:, :, 1] == 0) & (a[:, :, 2] == 0)).astype(np.uint8)
    total = int(red.sum())
    mask = np.ones_like(red)
    mask[0:int(H * 0.12), 0:int(W * 0.14)] = 0   # legend
    mask[0:int(H * 0.035), int(W * 0.5):] = 0    # "Version N"
    red = red * mask
    sx = W / 4830.0
    k = np.ones((max(3, int(round(9 * sx))), max(3, int(round(25 * sx)))), np.uint8)
    dil = cv2.dilate(red, k)
    n, lab, st, _ = cv2.connectedComponentsWithStats(dil, connectivity=8)
    clusters = []
    for i in range(1, n):
        x, y, w, h = [int(v) for v in st[i, :4]]
        area = int(red[y:y + h, x:x + w].sum())
        if area > 400 * sx * sx:
            clusters.append({"redPx": area, "x": x, "y": y, "w": w, "h": h})
    clusters.sort(key=lambda c: -c["redPx"])
    return {"available": True, "redPixelsTotal": total, "activeRedClusters": len(clusters), "clusters": clusters[:20]}


# ---------------------------------------------------------------- classification
def classify(sections, date):
    active = []
    active_mil = set()
    mil_known = False
    notes = []
    problems = []
    for sect in ("chart", "notShown"):
        for row in sections[sect]:
            text = row["text"]
            up = text.upper()
            wins = row["validityWindowsUtc"]
            local = []
            for v in wins:
                a, b = v.split("-")
                local.append("%s–%s LT" % (utc_hhmm_to_local(a, date), utc_hhmm_to_local(b, date)))
            label = row.get("notamNo") or row["notam"]
            area = row["areaId"]
            typ = None
            name = None
            if area:
                m = AREA_RE.match(area)
                typ = "LS" + m.group(1)
                name = area
            else:
                m = re.search(r"\b(?:R|D|P)-AREA\s+(LS[RDP]\s?\d+[A-Z]?)\b", up)
                if m and ("TEMPO" in up or "ESTABLISHED" in up or " ACT" in up):
                    name = m.group(1).replace(" ", "")
                    typ = name[:3]
                elif re.search(r"\bTEMPO(?:RARY)?\s+(?:R|D|P)-AREA\b|\b(?:R|D)-AREA\b.*\bESTABLISHED\b", up):
                    m2 = re.search(r"\bTEMPO(?:RARY)?\s+(?:R|D|P)-AREA\s+([A-Z][A-Z\-/]+)", up)
                    name = ("TEMPO-" + m2.group(1)) if m2 else row["notam"]
                    typ = "TEMPO"
                elif re.search(r"\bLS[RDP]\s?\d+", up) and re.search(r"\bACT\b|ACTIV", up) and "NOT ACT" not in up:
                    problems.append("row %s mentions an LS area but could not be classified: %s" % (row["notam"], text[:120]))
            mil_hits = [code for code, nm in MIL_NAMES.items() if code in up or nm in up]
            if mil_hits and re.search(r"\bMIL\b", up) and not ("UPPER LIMIT" in up):
                mil_known = True
                if re.search(r"\bACT\b", up) and "MIL OFF" not in up:
                    for code in mil_hits:
                        for mid in MIL_IDS[code]:
                            active_mil.add(mid)
            if name and sect == "chart":
                for v, tw in zip(wins, local):
                    item = {
                        "id": "lsr-" + name.lower() + "-" + v.replace("-", ""),
                        "name": name,
                        "type": typ,
                        "active": True,
                        "lower": row["lower"],
                        "upper": row["upper"],
                        "timeWindow": tw,
                        "validityUtc": v,
                        "note": text,
                        "notam": label,
                    }
                    if row["areaId"]:
                        item["areaId"] = row["areaId"]
                    if row["center"] and row["radiusNm"]:
                        item["circle"] = {"lat": row["center"][0], "lon": row["center"][1], "radiusNm": row["radiusNm"]}
                    active.append(item)
            elif name and sect == "notShown":
                notes.append("%s (%s UTC, %s–%s): %s" % (label, ", ".join(wins), row["lower"], row["upper"], text))
            else:
                notes.append("%s (%s UTC, %s–%s): %s" % (label, ", ".join(wins), row["lower"], row["upper"], text))
    if problems:
        raise DabsError("classification: " + " | ".join(problems))
    return active, sorted(active_mil), mil_known, notes


def public_row(row):
    out = {
        "notam": row.get("notamNo") or row["notam"],
        "validityUtc": row["validityUtc"],
        "validityWindowsUtc": row["validityWindowsUtc"],
        "lower": row["lower"],
        "upper": row["upper"],
        "center": row["center"],
        "radiusNm": row["radiusNm"],
        "text": row["text"],
    }
    if row["areaId"]:
        out["areaId"] = row["areaId"]
    if row.get("changed"):
        out["changed"] = True
    return out


def build(pdf_path, target, crosscheck=True):
    with open(pdf_path, "rb") as f:
        pdf_bytes = f.read()
    if not pdf_bytes.startswith(b"%PDF"):
        raise DabsError("not a PDF")
    meta, sections = parse_pdf(pdf_path)
    if meta.get("dabsDate") != target.isoformat():
        raise DabsError("PDF DABS date %s != requested %s" % (meta.get("dabsDate"), target.isoformat()))
    active, active_mil, mil_known, notes = classify(sections, target)
    chart = chart_red_clusters(pdf_path)
    if not chart.get("available"):
        raise DabsError("chart cross-check unavailable: %s" % chart.get("error"))
    if not sections["chart"] and chart["activeRedClusters"] > 0:
        raise DabsError("chart table lists no activities, but the DABS chart shows %d red active marking(s)"
                        % chart["activeRedClusters"])
    if sections["chart"] and chart["activeRedClusters"] == 0:
        raise DabsError("chart table lists %d activities, but the DABS chart shows no red active markings"
                        % len(sections["chart"]))
    cross = "skipped"
    if crosscheck:
        cross = crosscheck_shv(pdf_bytes, target, meta.get("version"))
    n_chart = len(sections["chart"])
    summary = [
        "%d aktive LSR/LSD" % len({a["name"] for a in active}),
        "Firings/AIP-Areas/Warnings: %s" % ("None" if not n_chart else str(n_chart)),
        "rote Aktiv-Markierungen auf DABS-Karte: %d" % chart["activeRedClusters"],
    ]
    if not mil_known:
        summary.append("MIL CTR/TMA-Status nicht separat im DABS-Text ausgewiesen")
    now = zurich_now()
    return {
        "date": target.isoformat(),
        "generatedAt": now.isoformat(timespec="seconds"),
        "source": SOURCE_NAME,
        "sourceUrl": DABS_PAGE,
        "dabsVersion": meta.get("version"),
        "dabsGenerated": meta.get("generatedUtc"),
        "sha256": hashlib.sha256(pdf_bytes).hexdigest(),
        "crossCheckShv": cross,
        "validated": True,
        "activeMilIds": active_mil,
        "milStatusKnown": mil_known,
        "activeLsrs": active,
        "notamRows": {"chartSide": [public_row(r) for r in sections["chart"]],
                      "notShownOnChart": [public_row(r) for r in sections["notShown"]]},
        "chartAnalysis": chart,
        "notes": notes,
        "summary": " · ".join(summary),
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", help="YYYY-MM-DD (default: today Europe/Zurich)")
    ap.add_argument("--pdf", help="parse a local DABS PDF instead of downloading")
    ap.add_argument("--out", default=os.path.join(HERE, "dabs-today.json"))
    ap.add_argument("--keep-pdf", help="also save the downloaded PDF to this path")
    ap.add_argument("--no-crosscheck", action="store_true", help="skip SHV mirror cross-check")
    args = ap.parse_args()

    tmp = None
    try:
        target = dt.date.fromisoformat(args.date) if args.date else zurich_now().date()
        out = None
        last_err = None
        for cycle in range(1, CYCLE_ATTEMPTS + 1):
            try:
                pdf_path = args.pdf
                source_note = None
                if not pdf_path:
                    tmp = tempfile.NamedTemporaryFile(suffix=".pdf", delete=False)
                    tmp.close()
                    try:
                        pdf_path = download_dabs_pdf(target, tmp.name)
                    except Exception as sky_err:
                        if args.no_crosscheck:
                            raise
                        print("Skybriefing unavailable after %d attempts (%s: %s); trying SHV mirror of the official DABS"
                              % (DOWNLOAD_ATTEMPTS, type(sky_err).__name__, sky_err), file=sys.stderr)
                        pdf_path, mirror_v = download_shv_mirror_pdf(target, tmp.name)
                        source_note = "skybriefing unreachable; source SHV mirror of official Skyguide DABS V%d" % mirror_v
                if args.keep_pdf:
                    with open(pdf_path, "rb") as fi, open(args.keep_pdf, "wb") as fo:
                        fo.write(fi.read())
                do_cross = not args.no_crosscheck and not args.pdf and source_note is None
                out = build(pdf_path, target, crosscheck=do_cross)
                if source_note:
                    out["source"] = "Skyguide DABS (SHV mirror airspace.shv-fsvl.ch)"
                    out["crossCheckShv"] = source_note
                break
            except Exception as e:
                last_err = e
                out = None
                msg = str(e)
                lag = isinstance(e, DabsError) and (
                    "SHV mirror lists DABS version" in msg or "differs from skybriefing PDF" in msg
                    or "not offered on" in msg
                )
                if args.pdf or cycle >= CYCLE_ATTEMPTS or not lag:
                    raise
                wait = CYCLE_BACKOFF_S[cycle - 1]
                print("DABS cycle %d/%d not yet consistent: %s; retrying in %d s" % (cycle, CYCLE_ATTEMPTS, e, wait), file=sys.stderr)
                time.sleep(wait)
        if out is None:
            raise last_err or DabsError("no validated DABS")
    except Exception as e:
        print("DABS ERROR: %s" % e, file=sys.stderr)
        print("Nothing written; existing %s left unchanged." % args.out, file=sys.stderr)
        if tmp:
            try:
                os.unlink(tmp.name)
            except OSError:
                pass
        return 2
    if tmp:
        try:
            os.unlink(tmp.name)
        except OSError:
            pass
    data = json.dumps(out, ensure_ascii=False, indent=2) + "\n"
    json.loads(data)
    d = os.path.dirname(os.path.abspath(args.out))
    fd, tmpname = tempfile.mkstemp(prefix=".dabs-", suffix=".json", dir=d)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(data)
    os.replace(tmpname, args.out)
    print(json.dumps({k: out[k] for k in ("date", "dabsVersion", "dabsGenerated", "crossCheckShv", "activeMilIds",
                                          "milStatusKnown", "summary")}, ensure_ascii=False))
    print("activeLsrs entries:", len(out["activeLsrs"]), "| wrote", args.out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
