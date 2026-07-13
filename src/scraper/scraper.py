"""
src/scraper/scraper.py

Async Playwright scraper that mirrors the reference bot's process_user() exactly:

Login flow
──────────
1. Inject saved session cookies (if any) → navigate to SCHEDULE_URL
2. Detect login page by '#txtTaiKhoan' selector or '/DangNhap' in URL
3. If login needed:
   a. POST to /DangNhap/SaveToken  (Role=0, UserName, Password, X-Requested-With header)
   b. Navigate to INFO_URL and verify student_id appears in content
   c. Fallback: fill #txtTaiKhoan / #txtMatKhau and submit
4. Save updated session cookies to DB after successful auth

Data extraction (extract_grade_data)
──────────────────────────────────────
- overall_info: pairs .NoiDungHoSo labels with their .NoiDungHoSo.label siblings
- filters: year/semester selects → text lists + active selection
- learned_subjects: main grade table parsed to dicts with "subject"/"grade" normalized keys
- certificates: "chứng chỉ" table → {name, completed}
- unlearned_subjects: "chưa học" table → list of row dicts

Resource blocking: images / fonts / css / media are aborted.
"""

import asyncio
import hashlib
import json
import logging
import re
from datetime import date, datetime, timedelta, timezone

from playwright.async_api import (
    async_playwright,
    Page,
    BrowserContext,
    TimeoutError as PWTimeout,
    Route,
)

log = logging.getLogger(__name__)

BASE_URL      = "https://sinhvien.ufl.udn.vn"
LOGIN_API_URL = f"{BASE_URL}/DangNhap/SaveToken"
INFO_URL      = f"{BASE_URL}/SinhVien/ThongTinSinhVien"
GRADE_URL     = f"{BASE_URL}/TraCuuDiemSV/Index"
TRAINING_URL  = f"{BASE_URL}/TraCuuDiemSV/DiemRenLuyen"
EXAM_URL      = f"{BASE_URL}/TraCuuLichThi/Index"
SCHEDULE_URL  = f"{BASE_URL}/TraCuuLichHoc/Index"

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)

_BLOCKED_TYPES = {"image", "media", "font", "stylesheet"}
_BLOCKED_EXTS  = (".png", ".jpg", ".jpeg", ".gif", ".svg",
                  ".woff", ".woff2", ".ttf", ".eot", ".ico")


async def _intercept(route: Route, request) -> None:
    if request.resource_type in _BLOCKED_TYPES:
        await route.abort()
        return
    if any(request.url.lower().endswith(e) for e in _BLOCKED_EXTS):
        await route.abort()
        return
    await route.continue_()


# ── Cookie helpers ─────────────────────────────────────────────────────────────

async def _inject_cookies(context: BrowserContext, raw: str) -> None:
    if not raw or not raw.strip():
        return
    try:
        cookies = json.loads(raw)
        sanitized = [{**c, "url": BASE_URL} for c in cookies]
        await context.add_cookies(sanitized)
    except Exception as e:
        log.warning("Cookie inject failed: %s", e)


# ── Login ──────────────────────────────────────────────────────────────────────

async def _login(page: Page, student_id: str, password: str) -> bool:
    """
    Attempts login using the reference bot's exact two-strategy approach.
    Returns True if student_id appears in page content after login.
    """
    # Strategy 1: POST to SaveToken API (same browser context = cookies are set)
    log.info("[%s] Trying API login (SaveToken)", student_id)
    try:
        resp = await page.context.request.post(
            LOGIN_API_URL,
            form={"Role": "0", "UserName": student_id, "Password": password},
            headers={"X-Requested-With": "XMLHttpRequest"},
        )
        log.info("[%s] SaveToken response status: %s", student_id, resp.status)
    except Exception as e:
        log.warning("[%s] SaveToken request failed: %s", student_id, e)

    # Check if API login worked
    await page.goto(INFO_URL, timeout=30_000)
    await page.wait_for_load_state("networkidle", timeout=20_000)

    if student_id in await page.content():
        log.info("[%s] API login verified", student_id)
        return True

    # Strategy 2: UI form login with the exact field names from the portal
    log.info("[%s] API login insufficient — trying UI form login", student_id)

    if not await page.query_selector("#txtTaiKhoan"):
        await page.goto(f"{BASE_URL}/DangNhap", timeout=20_000)
        await page.wait_for_load_state("networkidle", timeout=15_000)

    username_sel = (
        'input[name="txtTaiKhoan"]'
        if await page.query_selector('input[name="txtTaiKhoan"]')
        else "#txtTaiKhoan"
    )
    password_sel = (
        'input[name="txtMatKhau"]'
        if await page.query_selector('input[name="txtMatKhau"]')
        else "#txtMatKhau"
    )

    try:
        await page.fill(username_sel, student_id)
        await page.fill(password_sel, password)

        submit = await page.query_selector('input[type="submit"]')
        if submit:
            await submit.click()
        else:
            await page.keyboard.press("Enter")

        await page.wait_for_load_state("networkidle", timeout=20_000)
        await page.goto(INFO_URL, timeout=20_000)
        await page.wait_for_load_state("networkidle", timeout=20_000)
    except Exception as e:
        log.error("[%s] UI form login error: %s", student_id, e)
        return False

    verified = student_id in await page.content()
    log.info("[%s] UI login %s", student_id, "verified" if verified else "FAILED")
    return verified


# ── BeautifulSoup HTML parser — precision extraction per spec ──────────────────
# All four sections use strict text anchors + relative DOM traversal.
# Called with the raw page HTML string — no Playwright dependency in parsing logic.

from bs4 import BeautifulSoup


def _clean(text: str) -> str:
    """Strip all whitespace variants from a string."""
    return re.sub(r"[\n\r\t]+", " ", text or "").strip()


def _to_float(val: str) -> float | None:
    try:
        return float(val.strip().replace(",", "."))
    except (ValueError, AttributeError):
        return None


def _to_int(val: str) -> int | None:
    try:
        return int(val.strip())
    except (ValueError, AttributeError):
        return None


def _find_section_table(soup: BeautifulSoup, anchor_text: str):
    """
    Find the <table> immediately following the element whose text
    contains anchor_text. Uses strict text anchoring per spec.
    """
    target = soup.find(string=re.compile(re.escape(anchor_text), re.I))
    if not target:
        return None
    # Walk up to a block element, then find the next sibling table
    node = target.parent
    for _ in range(6):          # climb at most 6 levels
        if node is None:
            break
        sibling = node.find_next_sibling("table")
        if sibling:
            return sibling
        # also check children of parent
        candidate = node.find_next("table")
        if candidate:
            return candidate
        node = node.parent
    return None


# ── Section 1: Student Summary ─────────────────────────────────────────────────

def parse_student_summary(soup: BeautifulSoup) -> dict:
    """
    Extracts the student overview block.
    Uses .NoiDungHoSo label → sibling .NoiDungHoSo.label pairs
    plus special handling for name/class and credit fraction.
    """
    summary: dict = {
        "name": None,
        "class": None,
        "student_id": None,
        "academic_standing_he4": None,
        "gpa_he4": None,
        "gpa_accum_he4": None,
        "gpa_accum_he10": None,
        "credits_passed": None,
        "credits_attempted": None,
    }

    # ── Name + class from profile header ──────────────────────────────────────
    # Usually rendered as "Nguyễn Kim Hoàng 23CNA13" in a heading or strong tag
    for tag in soup.find_all(["h3", "h4", "h5", "strong", "b", "p"]):
        text = _clean(tag.get_text())
        # Pattern: words + Vietnamese chars then whitespace then alphanumeric class code
        m = re.match(r"^([\w\s\u00C0-\u024F\u1E00-\u1EFF]+?)\s+(\d{2}[A-Z]{2,}\d+)\s*$", text)
        if m:
            summary["name"]  = _clean(m.group(1))
            summary["class"] = _clean(m.group(2))
            break

    # ── Label → value pairs via .NoiDungHoSo span pairs ──────────────────────
    spans = soup.find_all("span", class_=re.compile(r"NoiDungHoSo"))
    for i, span in enumerate(spans):
        cls = " ".join(span.get("class", []))
        if "label" in cls:
            continue
        label_text = _clean(span.get_text()).rstrip(":")

        # Value is the next sibling span that has "label" in its class
        val_span = None
        for j in range(i + 1, min(i + 4, len(spans))):
            candidate_cls = " ".join(spans[j].get("class", []))
            if "label" in candidate_cls:
                val_span = spans[j]
                break

        if not val_span:
            continue

        raw = _clean(val_span.get_text())

        if "Mã sinh viên" in label_text:
            summary["student_id"] = raw

        elif "Xếp loại học tập" in label_text and "Hệ 4" in label_text:
            summary["academic_standing_he4"] = raw

        elif "TBC học tập" in label_text and "Hệ 4" in label_text:
            summary["gpa_he4"] = _to_float(raw)

        elif "TBC tích lũy" in label_text and "Hệ 4" in label_text:
            summary["gpa_accum_he4"] = _to_float(raw)

        elif "TBC tích lũy" in label_text and "Hệ 10" in label_text:
            summary["gpa_accum_he10"] = _to_float(raw)

        elif "Số tín chỉ tích lũy" in label_text:
            # Format: "A / B"  where A = passed, B = attempted
            m = re.match(r"(\d+)\s*/\s*(\d+)", raw)
            if m:
                summary["credits_passed"]    = int(m.group(1))
                summary["credits_attempted"] = int(m.group(2))

    return summary


# ── Section 2: Completed Grades ────────────────────────────────────────────────

_TP_RE = re.compile(r"TP(\d)\s*:\s*([\d.]+)", re.I)


def _parse_components(raw: str) -> dict:
    """
    Parse 'TP1 : 8.0 - TP2 : 7.5' → {'tp1': 8.0, 'tp2': 7.5}.
    Missing component → None.
    """
    result: dict = {"tp1": None, "tp2": None}
    if not raw or not raw.strip():
        return result
    for m in _TP_RE.finditer(raw):
        key = f"tp{m.group(1)}"
        if key in result:
            result[key] = _to_float(m.group(2))
    return result


def parse_completed_grades(soup: BeautifulSoup) -> list[dict]:
    """
    Section 2: 'Danh sách điểm học phần đã học'
    Columns (0-indexed): 0=STT 1=Ký hiệu 2=Tên HP 3=Tín chỉ
                          4=Điểm TP 5=Điểm thi 6=TBCHP 7=Điểm số 8=Điểm chữ
    """
    table = _find_section_table(soup, "Danh sách điểm học phần đã học")
    if not table:
        return []

    courses = []
    for tr in table.find_all("tr"):
        tds = tr.find_all("td")
        if len(tds) < 4:
            continue
        cells = [_clean(td.get_text()) for td in tds]

        # STT must be a digit
        if not cells[0].isdigit():
            continue

        course_id   = cells[1] if len(cells) > 1 else ""
        course_name = cells[2] if len(cells) > 2 else ""
        credits_raw = cells[3] if len(cells) > 3 else ""
        comp_raw    = cells[4] if len(cells) > 4 else ""
        exam_raw    = cells[5] if len(cells) > 5 else ""
        overall_raw = cells[6] if len(cells) > 6 else ""
        gpa4_raw    = cells[7] if len(cells) > 7 else ""
        letter      = cells[8] if len(cells) > 8 else ""

        def _safe_float(v: str) -> float | None:
            return _to_float(v) if v not in ("", "-", "null") else None

        courses.append({
            "course_id":    course_id,
            "course_name":  course_name,
            "credits":      _to_int(credits_raw),
            "components":   _parse_components(comp_raw),
            "exam_score":   _safe_float(exam_raw),
            "overall_10":   _safe_float(overall_raw),
            "gpa_4":        _safe_float(gpa4_raw),
            "letter_grade": letter if letter not in ("", "-") else None,
        })

    return courses


# ── Section 3: Certifications ──────────────────────────────────────────────────

def parse_certifications(soup: BeautifulSoup) -> list[dict]:
    """
    Section 3: 'Chứng chỉ sinh viên'
    Columns: 0=STT 1=Ký hiệu 2=Tên 3=Thời hạn HT 4=Thời hạn CC
             5=Đã hoàn thành (icon) 6=Ghi chú 7=Xếp loại
    """
    table = _find_section_table(soup, "Chứng chỉ sinh viên")
    if not table:
        return []

    certs = []
    for tr in table.find_all("tr"):
        tds = tr.find_all("td")
        if len(tds) < 3:
            continue
        cells = [_clean(td.get_text()) for td in tds]
        if not cells[0].isdigit():
            continue

        cert_code = cells[1] if len(cells) > 1 else ""
        cert_name = cells[2] if len(cells) > 2 else ""

        # Col 5 (index 5): completed — look for fa-check icon or checkmark char
        completed = False
        if len(tds) > 5:
            done_cell = tds[5]
            completed = bool(
                done_cell.find("i", class_=re.compile(r"fa-check")) or
                done_cell.find("i", title=re.compile(r"Hoàn thành", re.I)) or
                "✓" in done_cell.get_text() or
                "✔" in done_cell.get_text()
            )

        # Col 7 (index 7): rating / xếp loại
        rating = None
        if len(cells) > 7 and cells[7] not in ("", "-"):
            rating = cells[7]

        certs.append({
            "cert_code":    cert_code,
            "cert_name":    cert_name,
            "is_completed": completed,
            "rating":       rating,
        })

    return certs


# ── Section 4: Pending / Missing Courses ───────────────────────────────────────

def parse_pending_courses(soup: BeautifulSoup) -> list[dict]:
    """
    Section 4: 'Danh sách học phần chưa học hoặc chưa có điểm'
    Columns: 0=Khối KT 1=Kỳ thứ 2=Mã HP 3=Tên HP 4=Tín chỉ 5=Tổng tiết 6=Ghi chú
    Uses rowspan-aware tracking for columns 0 and 1.
    Col 6 (Ghi chú): checkmark char → exempted = true.
    """
    table = _find_section_table(soup, "chưa học hoặc chưa có điểm")
    if not table:
        return []

    pending = []
    current_block  = ""
    current_semester = None

    for tr in table.find_all("tr"):
        tds = tr.find_all("td")
        if not tds:
            continue

        # Detect rowspan cells carrying Khối KT and Kỳ thứ
        for td in tds:
            if td.get("rowspan"):
                val = _clean(td.get_text())
                if val and not val.isdigit():
                    current_block = val
                elif val and val.isdigit():
                    current_semester = _to_int(val)

        cells = [_clean(td.get_text()) for td in tds]

        # Subject code: 7-digit number (e.g. 4111373)
        code_idx = next(
            (i for i, v in enumerate(cells) if re.match(r"^\d{7}$", v)), None
        )
        if code_idx is None:
            continue

        course_id   = cells[code_idx]
        course_name = cells[code_idx + 1] if code_idx + 1 < len(cells) else ""
        credits     = _to_int(cells[code_idx + 2]) if code_idx + 2 < len(cells) else None
        note_raw    = cells[code_idx + 4] if code_idx + 4 < len(cells) else ""

        # Exempted if note column contains a checkmark
        note_cell = tds[code_idx + 4] if code_idx + 4 < len(tds) else None
        exempted  = False
        if note_cell:
            exempted = bool(
                note_cell.find("i", class_=re.compile(r"fa-check")) or
                "✓" in note_cell.get_text() or
                "✔" in note_cell.get_text()
            )

        pending.append({
            "suggested_semester": current_semester,
            "course_id":          course_id,
            "course_name":        course_name,
            "credits":            credits,
            "exempted":           exempted,
        })

    return pending


# ── Filter options (semester / year selects) ───────────────────────────────────

def parse_filters(soup: BeautifulSoup) -> dict:
    filters: dict = {"years": [], "semesters": [], "active": {}}

    for sel in soup.find_all("select"):
        sel_id = (sel.get("id") or sel.get("name") or "").lower()
        opts   = [_clean(o.get_text()) for o in sel.find_all("option")]
        active = _clean(sel.find("option", selected=True).get_text()
                        if sel.find("option", selected=True) else "")

        if "namhoc" in sel_id or "nam_hoc" in sel_id:
            filters["years"]         = opts
            filters["active"]["year"] = active
        elif "hocky" in sel_id or "hoc_ky" in sel_id:
            filters["semesters"]             = opts
            filters["active"]["semester"]    = active

    return filters



# ── Section 5: Training Points (Điểm rèn luyện) ───────────────────────────────

def parse_training_points(html: str) -> dict:
    """
    Parses the Điểm rèn luyện page at /TraCuuDiemSV/DiemRenLuyen.

    Table layout (per spec):
    Header rows group academic years with sub-columns: Kỳ 1 | Kỳ 2 | Tổng | Xếp loại
    Final two columns: Tổng khóa | Xếp loại khóa

    The single data row has exactly 14 cells (4 per year × N years + 2 summary cells).
    Years are detected dynamically from header text so the parser works across
    any number of academic years without hardcoding.

    Returns:
    {
        "yearly_records": [
            {"academic_year":"2023-2024","semester_1":93,"semester_2":89,"total":91,"evaluation":"Xuất sắc"},
            ...
        ],
        "program_summary": {"total_score": 90, "final_evaluation": "Xuất sắc"}
    }
    """
    soup  = BeautifulSoup(html, "lxml")
    empty = {"yearly_records": [], "program_summary": {"total_score": None, "final_evaluation": None}}

    table = _find_section_table(soup, "Thông tin chi tiết điểm sinh viên")
    if not table:
        return empty

    rows = table.find_all("tr")
    if len(rows) < 2:
        return empty

    # ── Detect academic years from header rows ────────────────────────────────
    # Walk all header rows and collect year strings like "Năm học 2023-2024"
    year_pattern = re.compile(r"(\d{4}-\d{4})")
    years: list[str] = []
    for row in rows:
        for cell in row.find_all(["th", "td"]):
            text = _clean(cell.get_text())
            m    = year_pattern.search(text)
            if m and m.group(1) not in years:
                years.append(m.group(1))

    # ── Find the data row ─────────────────────────────────────────────────────
    # The data row is the last <tr> with enough numeric-ish <td> cells.
    data_row = None
    for row in reversed(rows):
        cells = row.find_all("td")
        # Expect at least 4 cells (even if most are blank)
        if len(cells) >= 4:
            data_row = cells
            break

    if not data_row:
        return empty

    def _cell(idx: int) -> int | None:
        if idx >= len(data_row):
            return None
        val = _clean(data_row[idx].get_text())
        return _to_int(val) if val else None

    def _cell_str(idx: int) -> str | None:
        if idx >= len(data_row):
            return None
        val = _clean(data_row[idx].get_text())
        return val if val else None

    # ── Map cells to schema ───────────────────────────────────────────────────
    # Each year occupies 4 consecutive columns: Kỳ1, Kỳ2, Tổng, Xếp loại
    # Last 2 cells: Tổng khóa, Xếp loại khóa
    yearly_records = []
    for i, year in enumerate(years):
        base = i * 4
        yearly_records.append({
            "academic_year": year,
            "semester_1":    _cell(base),
            "semester_2":    _cell(base + 1),
            "total":         _cell(base + 2),
            "evaluation":    _cell_str(base + 3),
        })

    summary_base = len(years) * 4
    program_summary = {
        "total_score":      _cell(summary_base),
        "final_evaluation": _cell_str(summary_base + 1),
    }

    return {"yearly_records": yearly_records, "program_summary": program_summary}



def parse_grade_page(html: str) -> dict:
    """
    Full parser for /TraCuuDiemSV/Index page HTML.
    Returns the exact JSON schema consumed by the bot and Mini App:

    {
      "student_summary":  { name, class, student_id, gpa_he4, ... },
      "completed_grades": [ { course_id, course_name, credits, components,
                               exam_score, overall_10, gpa_4, letter_grade }, ... ],
      "certifications":   [ { cert_code, cert_name, is_completed, rating }, ... ],
      "pending_courses":  [ { suggested_semester, course_id, course_name,
                               credits, exempted }, ... ],
      "filters":          { years, semesters, active },
      # Legacy keys kept for backward compatibility with bot callbacks
      "overall_info":     { "TBC học tập (Hệ 4)": ..., ... },
      "learned_subjects": [ { subject, grade, grade_letter, credits }, ... ],
      "certificates":     [ { code, name, completed, rating }, ... ],
      "unlearned_subjects": [ { course_id, course_name, credits, semester }, ... ],
    }
    """
    soup = BeautifulSoup(html, "lxml")

    student_summary  = parse_student_summary(soup)
    completed_grades = parse_completed_grades(soup)
    certifications   = parse_certifications(soup)
    pending_courses  = parse_pending_courses(soup)
    filters          = parse_filters(soup)

    # ── Legacy aliases for backward compatibility ──────────────────────────────
    overall_info: dict = {}
    if student_summary["student_id"]:
        overall_info["Mã sinh viên"] = student_summary["student_id"]
    if student_summary["academic_standing_he4"]:
        overall_info["Xếp loại học tập (Hệ 4)"] = student_summary["academic_standing_he4"]
    for key, field in [
        ("TBC học tập (Hệ 4)",  "gpa_he4"),
        ("TBC tích lũy (Hệ 4)", "gpa_accum_he4"),
        ("TBC tích lũy (Hệ 10)","gpa_accum_he10"),
    ]:
        if student_summary.get(field) is not None:
            overall_info[key] = str(student_summary[field])
    if student_summary.get("credits_passed") is not None:
        overall_info["Số tín chỉ tích lũy"] = (
            f"{student_summary['credits_passed']} / {student_summary['credits_attempted']}"
        )

    learned_subjects = [
        {
            "subject":      c["course_name"],
            "grade":        str(c["gpa_4"]) if c["gpa_4"] is not None else None,
            "grade_letter": c["letter_grade"],
            "credits":      str(c["credits"]) if c["credits"] is not None else None,
            "overall_10":   c["overall_10"],
            "exam_score":   c["exam_score"],
            "components":   c["components"],
            "course_id":    c["course_id"],
        }
        for c in completed_grades
    ]

    legacy_certs = [
        {
            "code":      c["cert_code"],
            "name":      c["cert_name"],
            "completed": c["is_completed"],
            "rating":    c["rating"],
        }
        for c in certifications
    ]

    unlearned_subjects = [
        {
            "course_id":   p["course_id"],
            "course_name": p["course_name"],
            "credits":     str(p["credits"]) if p["credits"] is not None else None,
            "semester":    str(p["suggested_semester"]) if p["suggested_semester"] else None,
            "exempted":    p["exempted"],
        }
        for p in pending_courses
    ]

    return {
        # ── New structured schema ──
        "student_summary":  student_summary,
        "completed_grades": completed_grades,
        "certifications":   certifications,
        "pending_courses":  pending_courses,
        "filters":          filters,
        # ── Training points (populated separately by process_user) ──
        "training_points":  None,
        # ── Legacy keys (bot callbacks + Mini App still read these) ──
        "overall_info":       overall_info,
        "learned_subjects":   learned_subjects,
        "certificates":       legacy_certs,
        "unlearned_subjects": unlearned_subjects,
    }


# ── Async wrapper — called by process_user with live Playwright page ───────────

async def extract_grade_data(page: Page) -> dict:
    """
    Fetches raw HTML from the current Playwright page and runs parse_grade_page().
    Also iterates semester/year combos to collect ALL subjects across all filters.
    """
    # ── Default view (all semesters) ──
    html = await page.content()
    data = parse_grade_page(html)

    # ── Iterate combobox combos to collect every subject ──────────────────────
    try:
        year_sel = await page.query_selector(
            "select[id*='NamHoc'], select[id*='namhoc'], select[name*='NamHoc']"
        )
        sem_sel = await page.query_selector(
            "select[id*='HocKy'], select[id*='hocky'], select[name*='HocKy']"
        )

        known_ids = {c["course_id"] for c in data["completed_grades"]}

        selectors = [s for s in [year_sel, sem_sel] if s is not None]
        for sel_el in selectors:
            opts = await sel_el.query_selector_all("option")
            for opt in opts:
                val = await opt.get_attribute("value")
                if not val or val in ("-1", "0"):
                    continue
                try:
                    await sel_el.select_option(value=val)
                    view_btn = await page.query_selector(
                        "input[type='submit'][value*='Xem'], button:has-text('Xem')"
                    )
                    if view_btn:
                        await view_btn.click()
                    try:
                        await page.wait_for_load_state("networkidle", timeout=8_000)
                    except PWTimeout:
                        pass
                    await asyncio.sleep(0.5)

                    sub_html = await page.content()
                    sub_data = parse_grade_page(sub_html)

                    for course in sub_data["completed_grades"]:
                        if course["course_id"] not in known_ids:
                            data["completed_grades"].append(course)
                            # Update learned_subjects (legacy key) too
                            data["learned_subjects"].append({
                                "subject":      course["course_name"],
                                "grade":        str(course["gpa_4"]) if course["gpa_4"] is not None else None,
                                "grade_letter": course["letter_grade"],
                                "credits":      str(course["credits"]) if course["credits"] is not None else None,
                                "overall_10":   course["overall_10"],
                                "exam_score":   course["exam_score"],
                                "components":   course["components"],
                                "course_id":    course["course_id"],
                            })
                            known_ids.add(course["course_id"])

                except Exception as e:
                    log.debug("Combo iteration error: %s", e)
                    continue
    except Exception as e:
        log.warning("Combobox iteration failed: %s", e)

    log.info("parse_grade_page: %d completed, %d pending, %d certs",
             len(data["completed_grades"]),
             len(data["pending_courses"]),
             len(data["certifications"]))

    return data


# ── Detailed student info ──────────────────────────────────────────────────────

async def extract_info(page: Page) -> str:
    """
    Mirrors reference bot's _extract_detailed_info().
    Pairs .NoiDungHoSo labels with their associated input/select/img values.
    """
    pairs = []
    labels = await page.query_selector_all(".NoiDungHoSo")

    for label in labels:
        text = (await label.inner_text()).strip().rstrip(":")
        if not text:
            continue

        value = await page.evaluate("""(el) => {
            const parent = el.parentElement;
            const targets = Array.from(parent.querySelectorAll('input, select, img, textarea'));
            const target = targets.find(t => el.compareDocumentPosition(t) & 4);
            if (!target) return '';
            if (target.tagName === 'IMG') return target.src;
            if (target.tagName === 'SELECT') {
                const opt = target.options[target.selectedIndex];
                if (!opt || opt.value === '0' || opt.value === '-1') return null;
                return opt.text;
            }
            if (target.type === 'radio' || target.type === 'checkbox')
                return target.checked ? 'True' : 'False';
            return target.value || '';
        }""", label)

        pairs.append(f"{text}: {value}")

    return "\n".join(pairs)


# ── Main per-user processing ───────────────────────────────────────────────────


# ── Exam Schedule Parser ───────────────────────────────────────────────────────

# Vietnamese "no data" phrases the portal uses
_EMPTY_PHRASES = frozenset([
    "không tìm thấy dữ liệu",
    "không có lịch thi",
    "không có dữ liệu",
    "no data",
])

_VN_TZ = timezone(timedelta(hours=7))


def _parse_exam_time(time_str: str) -> str:
    """
    Convert Vietnamese time string to HH:MM.
    'giờ' → hour, 'phút'/'minute'/digit after space → minute.
    Examples: '9 giờ 30' → '09:30',  '14 giờ' → '14:00'
    """
    s = time_str.strip()
    h_match = re.search(r"(\d{1,2})\s*giờ", s)
    m_match = re.search(r"giờ\s*(\d{1,2})", s)
    hour   = int(h_match.group(1)) if h_match else 0
    minute = int(m_match.group(1)) if m_match else 0
    return f"{hour:02d}:{minute:02d}"


def _parse_exam_date(date_str: str, time_str: str = "00:00") -> str:
    """
    Convert 'DD/MM/YYYY' + 'HH:MM' to ISO-8601 with Vietnam (+07:00) timezone.
    Returns empty string on parse failure.
    """
    try:
        d = datetime.strptime(date_str.strip(), "%d/%m/%Y")
        h, m = (int(x) for x in time_str.split(":"))
        dt = d.replace(hour=h, minute=m, tzinfo=_VN_TZ)
        return dt.isoformat()
    except Exception:
        return ""


def _is_empty_table(soup: BeautifulSoup) -> bool:
    """Return True if the tbody signals no data."""
    tbody = soup.find("tbody")
    if not tbody:
        return True
    rows = tbody.find_all("tr")
    if not rows:
        return True
    # Check for explicit "no data" text anywhere in the tbody
    body_text = tbody.get_text(separator=" ").lower()
    return any(phrase in body_text for phrase in _EMPTY_PHRASES)


def _parse_exam_rows(soup: BeautifulSoup) -> list[dict]:
    """
    Parse valid table rows from the exam schedule table.
    Column indices (0-based):
      0=STT  1=MãHP  2=TênHP  3=NgàyThi  4=ThứNgày  5=GiờThi
      6=CaKhi  7=Phòng(old)  8=SốBáoD  9=PhòngThi  10=HìnhThức
    The spec uses 1-based cols so we subtract 1 in the code below.
    """
    tbody = soup.find("tbody")
    if not tbody:
        return []

    entries = []
    for tr in tbody.find_all("tr"):
        cells = [_clean(td.get_text()) for td in tr.find_all("td")]
        if len(cells) < 8:
            continue
        # STT must be numeric
        if not cells[0].isdigit():
            continue

        course_id   = cells[1]  if len(cells) > 1  else ""
        course_name = cells[2]  if len(cells) > 2  else ""
        date_raw    = cells[3]  if len(cells) > 3  else ""
        time_raw    = cells[5]  if len(cells) > 5  else ""
        seat_num    = cells[8]  if len(cells) > 8  else ""
        room        = cells[9]  if len(cells) > 9  else ""
        fmt         = cells[10] if len(cells) > 10 else ""

        parsed_time = _parse_exam_time(time_raw)
        exam_iso    = _parse_exam_date(date_raw, parsed_time)

        if not course_id:
            continue

        entries.append({
            "course_id":    course_id,
            "course_name":  course_name,
            "exam_date_raw": date_raw,
            "exam_iso":     exam_iso,
            "exam_time":    parsed_time,
            "room":         room,
            "seat_number":  seat_num,
            "format":       fmt,
        })

    return entries


# ── Exam Schedule Playwright Scraper ──────────────────────────────────────────

async def scrape_exam_schedule(page: Page, student_id: str) -> dict:
    """
    Navigate to EXAM_URL, iterate all 4-combobox permutations, collect every
    unique exam entry. Empty combinations are skipped cleanly.

    Returns the full output data contract:
    {
        "student_id": "...",
        "meta": { "last_scraped_timestamp": "...", "combinations_checked": N,
                  "empty_combinations_skipped": M },
        "exam_schedule": [ { course_id, course_name, exam_date_raw, exam_iso,
                              exam_time, room, seat_number, format }, ... ]
    }
    """
    log.info("[%s] Starting exam schedule scrape", student_id)

    await page.goto(EXAM_URL, timeout=30_000)
    try:
        await page.wait_for_load_state("networkidle", timeout=20_000)
    except PWTimeout:
        pass

    # ── Read all combobox options ─────────────────────────────────────────────
    async def get_opts(selectors: list[str]) -> tuple[str, list[dict]]:
        """Returns (actual_selector_used, [{value, text}, ...])."""
        for sel in selectors:
            el = await page.query_selector(sel)
            if not el:
                continue
            opts = await page.evaluate("""(sel) => {
                const el = document.querySelector(sel);
                if (!el) return [];
                return [...el.options]
                    .filter(o => o.value && o.value.trim() && o.value !== '0' && o.value !== '-1')
                    .map(o => ({ value: o.value.trim(), text: o.text.trim() }));
            }""", sel)
            if opts:
                return sel, opts
        return "", []

    _, hk_opts = await get_opts(['select[name="HocKy"]',   'select[id="HocKy"]',
                                  'select[id*="hocky" i]', 'select[id*="HocKy"]'])
    _, nh_opts = await get_opts(['select[name="NamHoc"]',  'select[id="NamHoc"]',
                                  'select[id*="namhoc" i]'])
    _, dot_opts= await get_opts(['select[name="DotHoc"]',  'select[id="DotHoc"]',
                                  'select[name="Dot"]',     'select[id*="dot" i]'])
    _, ng_opts = await get_opts(['select[name="NganhHoc"]','select[id="NganhHoc"]',
                                  'select[id*="nganh" i]'])

    # Fall back to single empty option so loops still run once
    hk_opts  = hk_opts  or [{"value": "", "text": "all"}]
    nh_opts  = nh_opts  or [{"value": "", "text": "all"}]
    dot_opts = dot_opts or [{"value": "", "text": "all"}]
    ng_opts  = ng_opts  or [{"value": "", "text": "all"}]

    log.info("[%s] Exam combos: %d×%d×%d×%d",
             student_id, len(hk_opts), len(nh_opts), len(dot_opts), len(ng_opts))

    # ── Iterate all permutations ──────────────────────────────────────────────
    seen_ids:   set[str] = set()
    all_entries: list[dict] = []
    combos_checked = 0
    combos_skipped = 0
    seen_combos:  set[tuple] = set()

    async def apply_and_fetch(hk: dict, nh: dict, dot: dict, ng: dict) -> list[dict]:
        nonlocal combos_checked, combos_skipped
        combo_key = (hk["value"], nh["value"], dot["value"], ng["value"])
        if combo_key in seen_combos:
            return []
        seen_combos.add(combo_key)
        combos_checked += 1

        # Set each select, dispatch change
        await page.evaluate("""([hk, nh, dot, ng]) => {
            function set(sels, val) {
                if (!val) return;
                for (const s of sels) {
                    const el = document.querySelector(s);
                    if (!el) continue;
                    el.value = val;
                    el.dispatchEvent(new Event('change', { bubbles: true }));
                    return;
                }
            }
            set(['select[name="HocKy"]',  'select[id="HocKy"]'],   hk);
            set(['select[name="NamHoc"]', 'select[id="NamHoc"]'],  nh);
            set(['select[name="DotHoc"]', 'select[id="DotHoc"]',
                 'select[name="Dot"]'],                             dot);
            set(['select[name="NganhHoc"]','select[id="NganhHoc"]'], ng);
        }""", [hk["value"], nh["value"], dot["value"], ng["value"]])

        # Click submit / search button if present
        btn = await page.query_selector(
            'input[type="submit"][value*="Xem"], '
            'button:has-text("Xem"), button:has-text("Tìm"), '
            'input[type="submit"]'
        )
        if btn:
            await btn.click()

        # Wait for DOM to settle
        try:
            await page.wait_for_load_state("networkidle", timeout=8_000)
        except PWTimeout:
            pass
        await asyncio.sleep(0.5)

        html  = await page.content()
        soup  = BeautifulSoup(html, "lxml")

        # ── Empty state check ─────────────────────────────────────────────────
        if _is_empty_table(soup):
            combos_skipped += 1
            log.debug("[%s] Empty: %s/%s/%s/%s",
                      student_id, hk["text"], nh["text"], dot["text"], ng["text"])
            return []

        entries = _parse_exam_rows(soup)
        log.info("[%s] %s/%s/%s/%s → %d exam(s)",
                 student_id, hk["text"], nh["text"], dot["text"], ng["text"], len(entries))
        return entries

    for hk in hk_opts:
        for nh in nh_opts:
            for dot in dot_opts:
                for ng in ng_opts:
                    try:
                        rows = await apply_and_fetch(hk, nh, dot, ng)
                        for row in rows:
                            cid = row["course_id"]
                            if cid and cid not in seen_ids:
                                all_entries.append(row)
                                seen_ids.add(cid)
                    except Exception as e:
                        log.warning("[%s] Exam combo error %s/%s: %s",
                                    student_id, hk["text"], nh["text"], e)

    now_iso = datetime.now(tz=_VN_TZ).isoformat()

    result = {
        "student_id": student_id,
        "meta": {
            "last_scraped_timestamp":    now_iso,
            "combinations_checked":      combos_checked,
            "empty_combinations_skipped": combos_skipped,
        },
        "exam_schedule": all_entries,
    }
    log.info("[%s] Exam scrape done: %d exams, %d/%d combos skipped",
             student_id, len(all_entries), combos_skipped, combos_checked)
    return result


# ── Exam schedule diff & notification helpers ──────────────────────────────────

def _days_until_exam(exam_iso: str) -> int | None:
    """
    Returns integer days between today (Vietnam time) and the exam date.
    Negative = exam already passed.  None = unparseable date.
    """
    try:
        exam_dt = datetime.fromisoformat(exam_iso)
        now_vn  = datetime.now(tz=_VN_TZ).replace(hour=0, minute=0, second=0, microsecond=0)
        exam_day = exam_dt.replace(hour=0, minute=0, second=0, microsecond=0)
        return (exam_day - now_vn).days
    except Exception:
        return None


def diff_exam_schedules(old_data: dict, new_data: dict) -> list[dict]:
    """
    Compare old vs new exam schedule data.
    Returns list of change events:
      { "type": "new"|"changed", "exam": {...}, "changes": {...} }
    Exams with days < 0 are excluded from change tracking.
    """
    old_map = {e["course_id"]: e for e in old_data.get("exam_schedule", [])}
    new_map = {e["course_id"]: e for e in new_data.get("exam_schedule", [])}
    events  = []

    for cid, new_exam in new_map.items():
        days = _days_until_exam(new_exam.get("exam_iso", ""))
        if days is not None and days < 0:
            continue  # already passed — skip

        old_exam = old_map.get(cid)
        if old_exam is None:
            events.append({"type": "new", "exam": new_exam, "changes": {}})
        else:
            changes = {}
            for field in ("room", "exam_iso", "exam_time", "seat_number", "format"):
                if old_exam.get(field) != new_exam.get(field):
                    changes[field] = {"old": old_exam.get(field), "new": new_exam.get(field)}
            if changes:
                events.append({"type": "changed", "exam": new_exam, "changes": changes})

    return events


def find_upcoming_exams(exam_data: dict, days_ahead: int = 7) -> list[dict]:
    """Return exams exactly `days_ahead` days away (for morning notification job)."""
    return [
        e for e in exam_data.get("exam_schedule", [])
        if _days_until_exam(e.get("exam_iso", "")) == days_ahead
    ]


def purge_past_exams(exam_data: dict) -> dict:
    """Remove exams with days_until < 0 from the dataset."""
    active = [
        e for e in exam_data.get("exam_schedule", [])
        if (_days_until_exam(e.get("exam_iso", "")) or 0) >= 0
    ]
    result = dict(exam_data)
    result["exam_schedule"] = active
    return result


def _build_score_lines(course: dict) -> str:
    """Format score fields from a completed_grades course dict into a readable string."""
    lines = []
    comp = course.get("components") or {}
    if comp.get("tp1") is not None: lines.append(f"📝 TP1: {comp['tp1']}")
    if comp.get("tp2") is not None: lines.append(f"📝 TP2: {comp['tp2']}")
    if course.get("exam_score") is not None: lines.append(f"📋 Thi: {course['exam_score']}")
    if course.get("overall_10") is not None: lines.append(f"📊 TBCHP: {course['overall_10']}")
    if course.get("gpa_4")      is not None: lines.append(f"⭐ <b>{course['gpa_4']}</b>")
    if course.get("letter_grade"):           lines.append(f"🔤 {course['letter_grade']}")
    return "\n".join(lines) if lines else "–"


async def process_user(
    user: dict,
    page: Page,
    check_schedule: bool = True,
    check_grades: bool = True,
    check_info: bool = True,
    notify_fn=None,   # async (chat_id: str, message: str) -> None
) -> None:
    """
    Full port of the reference bot's process_user().
    notify_fn is called when a change is detected.
    """
    import hashlib

    user_id    = user["id"]
    chat_id    = user["telegram_chat_id"]
    student_id = user.get("student_id", "")
    enc_pass   = user.get("encrypted_password", "")
    cookies    = user.get("session_cookies")

    if not student_id or not enc_pass:
        log.warning("Skipping %s — missing credentials", chat_id)
        return

    # ── Import here to avoid circular import at module level ──
    from src.utils.crypto import decrypt_password
    from src.db.database import (
        save_session_cookies, update_user_hashes,
    )

    # Inject saved cookies first
    if cookies:
        await _inject_cookies(page.context, cookies)

    # Navigate to detect if session is still valid
    await page.goto(SCHEDULE_URL, timeout=30_000)
    await page.wait_for_load_state("networkidle", timeout=20_000)

    is_login_page = bool(await page.query_selector("#txtTaiKhoan, input[name='txtTaiKhoan']"))
    is_auth_route = "/DangNhap" in page.url
    needs_login   = is_login_page or is_auth_route

    if needs_login:
        log.info("[%s] Login required (url=%s)", chat_id, page.url)
        try:
            password = decrypt_password(enc_pass, _secret_key)
        except Exception as e:
            log.error("[%s] Cannot decrypt password: %s", chat_id, e)
            return

        ok = await _login(page, student_id, password)
        if not ok:
            log.error("[%s] All login strategies failed", chat_id)
            if notify_fn:
                from src.i18n import t
                from src.db.database import get_user_lang
                lang = get_user_lang(chat_id)
                await notify_fn(chat_id, t(lang, "notify_login_failed"))
            return

        # Save fresh cookies
        updated = await page.context.cookies()
        save_session_cookies(user_id, json.dumps(updated, ensure_ascii=False))

    # ── Schedule ──
    if check_schedule:
        if not page.url.startswith(SCHEDULE_URL):
            await page.goto(SCHEDULE_URL, timeout=30_000)
            await page.wait_for_load_state("networkidle", timeout=20_000)

        section = await page.query_selector("#divLichHoc")
        if section:
            text = (await section.inner_text()).strip()
            tomorrow      = date.today() + timedelta(days=1)
            variants      = {tomorrow.strftime("%d/%m/%Y"), tomorrow.strftime("%d/%m")}
            lines         = [l.strip() for l in text.splitlines() if l.strip()]
            matched       = [l for l in lines if any(v in l for v in variants)]
            full_content  = "\n".join(matched)

            if matched:
                sch_hash = hashlib.md5(full_content.encode()).hexdigest()
                if sch_hash != (user.get("last_schedule_hash") or ""):
                    if notify_fn:
                        from src.i18n import t
                        from src.db.database import get_user_lang
                        lang = get_user_lang(chat_id)
                        schedule_text = "\n".join(matched)
                        await notify_fn(chat_id, t(lang, "notify_tomorrow",
                            date=tomorrow.strftime("%Y-%m-%d"),
                            schedule=schedule_text))
                    update_user_hashes(user_id, schedule_hash=sch_hash, schedule_text=full_content)

    # ── Grades ──
    if check_grades:
        await page.goto(GRADE_URL, timeout=30_000)
        await page.wait_for_load_state("networkidle", timeout=20_000)

        grade_data = await extract_grade_data(page)
        grade_json = json.dumps(grade_data, ensure_ascii=False)
        grade_hash = hashlib.md5(grade_json.encode()).hexdigest()

        if grade_hash != (user.get("last_grade_hash") or ""):
            # ── Build baseline snapshot from DB (keyed by composite key) ──────
            # Composite key: student_id + "_" + course_id  (e.g. "411230510_2090180")
            old_snapshot: dict[str, dict] = {}
            is_initial_sync = not bool(user.get("last_grades"))

            if not is_initial_sync:
                try:
                    old_parsed = json.loads(user["last_grades"])
                    for c in old_parsed.get("completed_grades", []):
                        cid = c.get("course_id", "")
                        if cid:
                            key = f"{student_id}_{cid}"
                            old_snapshot[key] = c
                    # Fallback: also index legacy learned_subjects if completed_grades absent
                    if not old_snapshot:
                        for s in old_parsed.get("learned_subjects", []):
                            cid = s.get("course_id", "") or s.get("code", "")
                            if cid:
                                key = f"{student_id}_{cid}"
                                old_snapshot[key] = s
                except Exception as e:
                    log.warning("[%s] Could not parse old grades for diff: %s", chat_id, e)
                    is_initial_sync = True   # treat as initial sync if old data is corrupt

            if is_initial_sync:
                # ── IDEMPOTENT INITIAL SYNC ──────────────────────────────────
                # First login ever: silently populate the DB with current state.
                # DO NOT send any notifications — these are pre-existing grades,
                # not new ones.  The user is just registering.
                log.info("[%s] Initial sync — populating baseline silently (%d courses)",
                         chat_id, len(grade_data.get("completed_grades", [])))
                update_user_hashes(user_id, grade_hash=grade_hash, grade_text=grade_json)

            else:
                # ── SUBSEQUENT SYNC — diff against baseline ──────────────────
                from src.i18n import t
                from src.db.database import get_user_lang
                lang = get_user_lang(chat_id)
                alerts_sent = 0

                for course in grade_data.get("completed_grades", []):
                    cid = course.get("course_id", "")
                    if not cid:
                        continue

                    composite_key = f"{student_id}_{cid}"
                    saved = old_snapshot.get(composite_key)

                    if saved is None:
                        # Genuinely brand-new course that wasn't in DB before
                        if course.get("gpa_4") is not None or course.get("letter_grade"):
                            scores = _build_score_lines(course)
                            await notify_fn(chat_id, t(lang, "notify_new_grade",
                                subject=course.get("course_name", "N/A"),
                                scores=scores))
                            alerts_sent += 1
                            log.info("[%s] NEW course grade: %s", chat_id, cid)

                    else:
                        # Course already exists — check if anything changed
                        comp_changed   = saved.get("components")   != course.get("components")
                        exam_changed   = saved.get("exam_score")   != course.get("exam_score")
                        letter_changed = saved.get("letter_grade") != course.get("letter_grade")
                        gpa_changed    = saved.get("gpa_4")        != course.get("gpa_4")

                        if comp_changed or exam_changed or letter_changed or gpa_changed:
                            if course.get("gpa_4") is not None or course.get("letter_grade"):
                                scores = _build_score_lines(course)
                                await notify_fn(chat_id, t(lang, "notify_new_grade",
                                    subject=course.get("course_name", "N/A"),
                                    scores=scores))
                                alerts_sent += 1
                                log.info("[%s] UPDATED course grade: %s", chat_id, cid)

                update_user_hashes(user_id, grade_hash=grade_hash, grade_text=grade_json)
                log.info("[%s] Grades updated — %d alert(s) sent", chat_id, alerts_sent)

    # ── Training Points (Điểm rèn luyện) ──
    if check_grades:   # reuse same flag — training points are part of grade tracking
        try:
            await page.goto(TRAINING_URL, timeout=30_000)
            await page.wait_for_load_state("networkidle", timeout=20_000)
            training_html = await page.content()
            training_data = parse_training_points(training_html)

            tp_json = json.dumps(training_data, ensure_ascii=False)
            tp_hash = hashlib.md5(tp_json.encode()).hexdigest()

            old_tp_hash = user.get("last_training_hash") or ""
            old_tp_data: dict = {}
            if user.get("last_training"):
                try:
                    old_tp_data = json.loads(user["last_training"])
                except Exception:
                    pass

            is_initial_tp = not bool(user.get("last_training"))

            if tp_hash != old_tp_hash:
                if is_initial_tp:
                    log.info("[%s] Training points: initial sync — saving baseline silently", chat_id)
                else:
                    # Diff yearly_records for any null → value transitions
                    from src.i18n import t
                    from src.db.database import get_user_lang
                    lang = get_user_lang(chat_id)

                    old_records = {
                        r["academic_year"]: r
                        for r in old_tp_data.get("yearly_records", [])
                    }
                    for rec in training_data.get("yearly_records", []):
                        year    = rec["academic_year"]
                        old_rec = old_records.get(year, {})
                        for field, label in [
                            ("semester_1", "Kỳ 1"),
                            ("semester_2", "Kỳ 2"),
                            ("total",      "Tổng"),
                        ]:
                            old_val = old_rec.get(field)
                            new_val = rec.get(field)
                            if old_val is None and new_val is not None:
                                if notify_fn:
                                    await notify_fn(chat_id, t(lang, "notify_training_updated",
                                        year=year,
                                        semester=label,
                                        score=new_val,
                                        evaluation=rec.get("evaluation") or ""))
                                log.info("[%s] Training points updated: %s %s → %s",
                                         chat_id, year, label, new_val)

                    # Check program_summary change
                    old_ps  = old_tp_data.get("program_summary", {})
                    new_ps  = training_data.get("program_summary", {})
                    if (old_ps.get("total_score") is None and
                            new_ps.get("total_score") is not None and notify_fn):
                        await notify_fn(chat_id, t(lang, "notify_training_final",
                            score=new_ps["total_score"],
                            evaluation=new_ps.get("final_evaluation") or ""))

                # Merge training_points into grade_data and persist
                grade_data["training_points"] = training_data
                merged_json = json.dumps(grade_data, ensure_ascii=False)
                update_user_hashes(user_id,
                    training_hash=tp_hash,
                    training_text=tp_json,
                    grade_text=merged_json,
                    grade_hash=hashlib.md5(merged_json.encode()).hexdigest())

        except Exception as e:
            log.warning("[%s] Training points scrape error: %s", chat_id, e)

    # ── Exam Schedule ──
    if check_grades:   # same flag — exam data is part of the grade workflow
        try:
            exam_data    = await scrape_exam_schedule(page, student_id)
            exam_json    = json.dumps(exam_data, ensure_ascii=False)
            exam_hash    = hashlib.md5(exam_json.encode()).hexdigest()
            old_exam_hash = user.get("last_exam_hash") or ""
            is_initial_exam = not bool(user.get("last_exam"))

            if exam_hash != old_exam_hash:
                if is_initial_exam:
                    log.info("[%s] Exam schedule: initial sync — saving baseline silently", chat_id)
                else:
                    from src.i18n import t
                    from src.db.database import get_user_lang
                    lang     = get_user_lang(chat_id)
                    old_exam = {}
                    try:
                        old_exam = json.loads(user["last_exam"])
                    except Exception:
                        pass

                    events = diff_exam_schedules(old_exam, exam_data)
                    for ev in events:
                        exam = ev["exam"]
                        if ev["type"] == "new":
                            await notify_fn(chat_id, t(lang, "notify_exam_new",
                                course=exam.get("course_name", "N/A"),
                                date=exam.get("exam_date_raw", ""),
                                time=exam.get("exam_time", ""),
                                room=exam.get("room", ""),
                                seat=exam.get("seat_number", ""),
                                fmt=exam.get("format", "")))
                        elif ev["type"] == "changed":
                            changes = ev["changes"]
                            change_lines = []
                            if "room"     in changes: change_lines.append(f"📍 Phòng: {changes['room']['old']} → {changes['room']['new']}")
                            if "exam_iso" in changes or "exam_time" in changes:
                                change_lines.append(f"⏰ Giờ/ngày thi thay đổi")
                            await notify_fn(chat_id, t(lang, "notify_exam_changed",
                                course=exam.get("course_name", "N/A"),
                                changes="\n".join(change_lines)))

                update_user_hashes(user_id, exam_hash=exam_hash, exam_text=exam_json)

        except Exception as e:
            log.warning("[%s] Exam schedule scrape error: %s", chat_id, e)

    # ── Info ──
    if check_info:
        await page.goto(INFO_URL, timeout=30_000)
        await page.wait_for_load_state("networkidle", timeout=20_000)

        summary = await extract_info(page)
        if summary:
            name_match = re.search(r"Họ và tên:\s*(.+)", summary)
            full_name  = name_match.group(1).strip() if name_match else "Student"
            update_user_hashes(user_id, info=summary)

            # First-time welcome message
            if notify_fn and not user.get("last_info"):
                from src.i18n import t
                from src.db.database import get_user_lang
                lang    = get_user_lang(chat_id)
                welcome = t(lang, "login_success",
                            name=full_name,
                            interval=30,
                            info=summary[:800])
                await notify_fn(chat_id, welcome)


# ── Secret key injection (set by main.py before any scrape runs) ──────────────
_secret_key: str = ""

def set_secret_key(key: str) -> None:
    global _secret_key
    _secret_key = key


# ── Batch runner ───────────────────────────────────────────────────────────────

async def run_for_users(
    users: list[dict],
    check_schedule: bool = True,
    check_grades: bool = True,
    check_info: bool = True,
    notify_fn=None,
) -> None:
    """
    Launches one Playwright browser, processes all users with concurrency=1
    (matches reference bot's Semaphore(1) for low-RAM environments).
    """
    semaphore = asyncio.Semaphore(1)

    async with async_playwright() as pw:
        browser = await pw.chromium.launch(
            headless=True,
            args=[
                "--disable-dev-shm-usage",
                "--disable-gpu",
                "--no-sandbox",
                "--js-flags=--max-old-space-size=128",
            ],
        )

        async def _scoped(user: dict) -> None:
            async with semaphore:
                ctx = await browser.new_context(
                    user_agent=USER_AGENT,
                    viewport={"width": 1280, "height": 720},
                )
                try:
                    page = await ctx.new_page()
                    await page.route("**/*", _intercept)
                    await process_user(
                        user, page,
                        check_schedule=check_schedule,
                        check_grades=check_grades,
                        check_info=check_info,
                        notify_fn=notify_fn,
                    )
                except PWTimeout as e:
                    log.warning("Timeout for %s: %s", user["telegram_chat_id"], e)
                except Exception as e:
                    log.exception("Error for %s: %s", user["telegram_chat_id"], e)
                finally:
                    await ctx.close()

        await asyncio.gather(*[_scoped(u) for u in users])
        await browser.close()
        log.info("Scrape complete for %d user(s)", len(users))
