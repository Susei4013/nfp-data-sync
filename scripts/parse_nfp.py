import argparse
import json
import re
import sys
import time
from pathlib import Path
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup, Tag

BASE_URL = "https://sudact.ru/law/prikaz-ministra-oborony-rf-ot-20042023-n_1/"
APPENDIX_5_URL = urljoin(BASE_URL, "prilozhenie/prilozhenie-n-5/")
APPENDIX_6_URL = urljoin(BASE_URL, "prilozhenie/prilozhenie-n-6/")
OUTPUT_FILE = Path("data/nfp_data.json")

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/128.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "ru-RU,ru;q=0.9",
}

GENERIC_HEADER_WORDS = (
    "возраст",
    "весовые категории",
    "секунды",
    "минуты",
    "минуты, секунды",
    "количество раз",
    "количество комплексов",
    "результат",
    "баллы",
    "балл",
)

MIN_SEC_KEYWORDS = (
    "400 м",
    "500 м",
    "1 км",
    "3 км",
    "5 км",
    "10 км",
    "лыж",
    "плаван",
    "марш",
    "полос",
    "кросс",
    "бег на 1",
    "бег на 3",
    "бег на 5",
    "бег с преодолением",
    "вис на перекладине",
    "нырян",
    "восхождение",
)

SEC_KEYWORDS = (
    "60 м",
    "100 м",
    "челночн",
    "ускорен",
    "квадрат",
    "ловкост",
)

WORD_NUMBERS: list[tuple[str, float]] = [
    (r"\b(?:десять|десяти)\b", 10.0),
    (r"\b(?:девять|девяти)\b", 9.0),
    (r"\b(?:восемь|восьми)\b", 8.0),
    (r"\b(?:семь|семи)\b", 7.0),
    (r"\b(?:шесть|шести)\b", 6.0),
    (r"\b(?:пять|пяти)\b", 5.0),
    (r"\b(?:четыре|четырех|четырёх)\b", 4.0),
    (r"\b(?:три|трех|трёх)\b", 3.0),
    (r"\b(?:два|две|двух)\b", 2.0),
    (r"\b(?:один|одна|одно|одного|одной)\b", 1.0),
]


def create_session() -> requests.Session:
    session = requests.Session()
    session.headers.update(HEADERS)
    return session


def fetch_soup(session: requests.Session, url: str, retries: int = 3) -> BeautifulSoup:
    last_err: Exception | None = None
    for attempt in range(1, retries + 1):
        try:
            resp = session.get(url, timeout=30)
            resp.raise_for_status()
            return BeautifulSoup(resp.text, "lxml")
        except Exception as err:
            last_err = err
            time.sleep(1.5 * attempt)
    raise RuntimeError(f"Не удалось загрузить {url}: {last_err}")


def extract_revision_date(soup: BeautifulSoup) -> str:
    text = soup.get_text(" ", strip=True)
    match = re.search(r"ред\.\s*от\s*(\d{2}\.\d{2}\.\d{4})", text)
    return match.group(1) if match else "20.04.2023"


def _safe_span(raw: object) -> int:
    try:
        val = int(str(raw).strip())
        return max(val, 1)
    except (ValueError, TypeError):
        return 1


def table_to_matrix(table: Tag) -> list[list[str]]:
    """Разворачивает HTML-таблицу с rowspan/colspan без искажения строк времени."""
    matrix: list[list[str]] = []
    spans: dict[tuple[int, int], str] = {}

    for r_idx, tr in enumerate(table.find_all("tr")):
        row: list[str] = []
        c_idx = 0
        for cell in tr.find_all(["th", "td"]):
            while (r_idx, c_idx) in spans:
                row.append(spans.pop((r_idx, c_idx)))
                c_idx += 1

            text = " ".join(cell.get_text(" ", strip=True).split())
            rowspan = _safe_span(cell.get("rowspan"))
            colspan = _safe_span(cell.get("colspan"))

            for dc in range(colspan):
                row.append(text)
                for dr in range(1, rowspan):
                    spans[(r_idx + dr, c_idx + dc)] = text
            c_idx += colspan

        while (r_idx, c_idx) in spans:
            row.append(spans.pop((r_idx, c_idx)))
            c_idx += 1

        if row:
            matrix.append(row)

    return matrix


def detect_exercise_group(soup: BeautifulSoup, url: str, title: str) -> str:
    low_url = url.lower()
    if "spetsialnye" in low_url:
        return "special"

    breadcrumb_parts: list[str] = []
    for sel in (
        ".b-breadcrumbs",
        ".breadcrumbs",
        "nav",
        ".law-breadcrumbs",
        ".doc-path",
    ):
        for el in soup.select(sel):
            breadcrumb_parts.append(el.get_text(" ", strip=True))
    h1 = soup.find("h1")
    if h1:
        for prev in h1.find_all_previous("a", limit=8):
            breadcrumb_parts.append(prev.get_text(" ", strip=True))

    crumb_text = " ".join(breadcrumb_parts).lower()

    if "специальн" in crumb_text or "военно-приклад" in crumb_text:
        return "special"
    if "силы" in crumb_text or "силов" in crumb_text:
        return "strength"
    if "быстрот" in crumb_text:
        return "speed"
    if "выносливост" in crumb_text:
        return "endurance"
    if "ловкост" in crumb_text:
        return "agility"

    if "napravlennye-na-razvitie_3" in low_url:
        return "agility"
    if "napravlennye-na-razvitie_2" in low_url:
        return "endurance"
    if "napravlennye-na-razvitie_1" in low_url:
        return "speed"
    if "napravlennye-na-razvitie/" in low_url:
        return "strength"

    low_t = title.lower()
    if any(
        k in low_t
        for k in (
            "подтягив",
            "отжим",
            "сгибан",
            "гир",
            "штанг",
            "силой",
            "переворот",
            "брусь",
            "комбинирован",
        )
    ):
        return "strength"
    if any(k in low_t for k in ("60 м", "100 м", "челноч")):
        return "speed"
    if any(k in low_t for k in ("1 км", "3 км", "5 км", "лыж", "400 м", "500 м")):
        return "endurance"
    if any(k in low_t for k in ("ловкост", "прыж", "кувыр", "передвижен")):
        return "agility"

    return "special"


def detect_table_gender(table: Tag, header_text: str, page_title: str) -> str:
    prev_text = ""
    prev = table.find_previous(["p", "h2", "h3", "h4", "div"])
    if prev:
        prev_text = prev.get_text(" ", strip=True)[:200]

    combined = f"{page_title} {prev_text} {header_text}".lower()
    has_female = "женщин" in combined or "женск" in combined
    has_male = "мужчин" in combined or "мужск" in combined

    if has_female and not has_male:
        return "female"
    if has_male and not has_female:
        return "male"
    return "any"


def detect_unit_and_time(
    title: str, header_text: str, sample_cells: list[str]
) -> tuple[str, bool]:
    low_title = title.lower()
    low_header = header_text.lower()

    # 0. Качественная оценка ("отлично", "хорошо", "удовлетворительно")
    if any(
        any(w in c.lower() for w in ("отличн", "хорош", "удовлетвор"))
        for c in sample_cells
    ):
        return "оценка (3-5)", False

    # 0.5. Попадания (метание ножей, малых пехотных лопат, гранат — Упр. N 54, 55, 69)
    if "попадан" in low_header or any("попадан" in c.lower() for c in sample_cells):
        return "попад.", False

    # 1. Явный формат времени в ячейках ("2 мин 50 с" или "12:30")
    if any(re.search(r"\d+\s*мин\b", c.lower()) or ":" in c for c in sample_cells):
        return "мин:сек", True

    # 2. Комплексы (например, Упражнение N 7: "Количество комплексов")
    if "комплекс" in low_header:
        return "компл.", False

    # 3. Явное указание "Количество раз" в шапке
    if "количество раз" in low_header or re.search(
        r"(?:^|[\s(,./])раз(?:$|[\s),./])", low_header
    ):
        return "раз", False

    # 4. Отдельная единица "мин" / "мин." в шапке (без срабатывания на "Министра" и "минимум")
    if re.search(r"(?:^|[\s(,./])мин(?:\.|(?=$|[\s),./]))", low_header):
        return "мин:сек", True

    # 5. Длинные дистанции по названию
    if any(k in low_title for k in MIN_SEC_KEYWORDS):
        return "мин:сек", True

    # 6. Короткие дистанции и секунды
    if any(k in low_title for k in SEC_KEYWORDS) or re.search(
        r"(?:^|[\s(,./])(сек|с)(?:\.|(?=$|[\s),./]))", low_header
    ):
        return "сек", False

    # 7. Дробные числа в ячейках (12,4) — секунды или метры
    if any(re.search(r"\d+[.,]\d+", c) for c in sample_cells):
        if re.search(r"(?:^|[\s(,./])м(?:\.|(?=$|[\s),./]))", low_header):
            return "м", False
        return "сек", False

    return "раз", False


def parse_points(raw: str) -> int | None:
    cleaned = raw.strip().replace("\xa0", "").rstrip(".")
    if not cleaned or cleaned in ("-", "—", "–"):
        return None
    if re.fullmatch(r"\d{1,3}", cleaned):
        pts = int(cleaned)
        if 1 <= pts <= 200:
            return pts
    return None


def parse_result_value(raw: str, is_time: bool) -> float | None:
    cleaned = raw.strip().replace("\xa0", "").lower()
    if not cleaned or cleaned in ("-", "—", "–"):
        return None

    # Словесные оценки ("отлично" / "хорошо" / "удовлетворительно")
    if "отличн" in cleaned:
        return 5.0
    if "хорош" in cleaned:
        return 4.0
    if "удовлетвор" in cleaned:
        return 3.0

    if is_time:
        h_m_s = re.search(
            r"(?:(\d+)\s*ч)?\s*(?:(\d+)\s*мин)?\s*(?:(\d+(?:[.,]\d+)?)\s*с)?",
            cleaned,
        )
        if h_m_s and ("мин" in cleaned or "ч" in cleaned):
            hours = int(h_m_s.group(1) or 0)
            mins = int(h_m_s.group(2) or 0)
            secs = float((h_m_s.group(3) or "0").replace(",", "."))
            total = hours * 3600 + mins * 60 + secs
            return total if total > 0 else None

        mm_ss = re.search(r"(\d+)[:.,](\d{1,2})", cleaned)
        if mm_ss:
            mins = int(mm_ss.group(1))
            secs = int(mm_ss.group(2))
            if secs < 60:
                return float(mins * 60 + secs)

        only_num = re.search(r"\d+(?:[.,]\d+)?", cleaned)
        return float(only_num.group(0).replace(",", ".")) if only_num else None

    # Сначала ищем обычные цифры
    match = re.search(r"\d+(?:[.,]\d+)?", cleaned)
    if match:
        return float(match.group(0).replace(",", "."))

    # Если цифр нет — проверяем числительные словами ("Три попадания", "Два попадания", "Одно попадание")
    for pattern, num_val in WORD_NUMBERS:
        if re.search(pattern, cleaned):
            return num_val

    return None


def _is_column_number_row(row: list[str]) -> bool:
    """Распознает служебную строку нумерации колонок вида ['1', '2', '3', '4']."""
    if len(row) < 3:
        return False
    nums: list[int] = []
    for cell in row:
        c = cell.strip()
        if not c.isdigit():
            return False
        nums.append(int(c))
    return nums == list(range(1, len(row) + 1))


def _build_col_label(header_rows: list[list[str]], col_idx: int) -> str:
    parts: list[str] = []
    for row in header_rows:
        if col_idx >= len(row):
            continue
        cell = row[col_idx].strip()
        low = cell.lower().rstrip(".")
        if not cell or low in GENERIC_HEADER_WORDS or "балл" in low:
            continue
        if cell not in parts:
            parts.append(cell)
    return ", ".join(parts)


def extract_table_series(
    matrix: list[list[str]],
) -> tuple[list[tuple[str, list[tuple[int, int]]]], int]:
    """
    Универсальный разбор таблиц баллов НФП-2023:
      - 2-колоночные блоки: [Результат | Баллы] × N (Упр. 1, 3, 7...)
      - 3-колоночные блоки: [До 35 лет | 35 лет и старше | Баллы] × N (Упр. 17, 18, 19...)
      - 4-колоночные блоки: [Вес 1 | Вес 2 | Вес 3 | Баллы] × N (Упр. 10, 11, 12...)
      - Одна общая колонка Баллы слева + несколько колонок категорий.
    """
    if len(matrix) < 2:
        return [], 1

    # 1. Ищем первую строку с реальными данными (где в колонках "Баллы" уже стоят числа)
    pts_cols: list[int] = []
    data_start_row = 1

    for r_idx in range(min(8, len(matrix))):
        row = matrix[r_idx]
        found_pts_in_row = [i for i, c in enumerate(row) if "балл" in c.lower()]
        if found_pts_in_row:
            pts_cols = found_pts_in_row
            data_start_row = r_idx + 1
            continue

        if pts_cols and not _is_column_number_row(row):
            has_points_val = any(
                p < len(row) and parse_points(row[p]) is not None for p in pts_cols
            )
            if has_points_val:
                data_start_row = r_idx
                break

    if data_start_row < len(matrix) and _is_column_number_row(matrix[data_start_row]):
        data_start_row += 1

    if not pts_cols:
        if len(matrix[0]) >= 2 and len(matrix[0]) % 2 == 0:
            pairs = [(i, i + 1) for i in range(0, len(matrix[0]), 2)]
            return [("", pairs)], 1
        return [], 1

    header_rows = matrix[:data_start_row]

    # Случай А: одна общая колонка "Баллы" слева (col 0)
    if len(pts_cols) == 1 and pts_cols[0] == 0:
        col_count = len(matrix[0])
        other_cols = [
            c
            for c in range(1, col_count)
            if not re.fullmatch(r"(?:№|n)?\s*п/?п\.?", matrix[0][c].strip().lower())
        ]
        if len(other_cols) == 1:
            return [("", [(other_cols[0], 0)])], data_start_row
        return [
            (_build_col_label(header_rows, c) or f"вариант {idx}", [(c, 0)])
            for idx, c in enumerate(other_cols, start=1)
        ], data_start_row

    # Случай Б: один или несколько повторяющихся блоков [...результаты... | Баллы]
    blocks: list[tuple[int, int]] = []
    block_start = 0
    for p_col in pts_cols:
        if p_col > block_start:
            blocks.append((block_start, p_col))
        block_start = p_col + 1

    if not blocks:
        return [], data_start_row

    widths = [p - s for s, p in blocks]
    block_width = min(widths)

    if block_width == 1:
        pairs = [(s, p) for s, p in blocks]
        return [("", pairs)], data_start_row

    # Несколько подколонок в каждом блоке (возраст: 2 колонки, весовые категории: 3 колонки)
    series: list[tuple[str, list[tuple[int, int]]]] = []
    for offset in range(block_width):
        col_idx = blocks[0][0] + offset
        label = _build_col_label(header_rows, col_idx) or f"вариант {offset + 1}"
        pairs = [(s + offset, p) for s, p in blocks if s + offset < p]
        series.append((label, pairs))

    return series, data_start_row


def _is_exercise_link(href: str, text: str) -> bool:
    low_href = href.lower()
    if "prilozhenie-n-5" not in low_href:
        return False
    if "uprazhnenie-n-" in low_href:
        return True
    return bool(re.search(r"упражнен\w*\s*(?:n|№)\s*\d+", text, re.IGNORECASE))


def collect_exercise_links(session: requests.Session) -> list[tuple[str, str]]:
    """Собирает ссылки на все упражнения Приложения № 5 (включая вложенные разделы)."""
    root_soup = fetch_soup(session, APPENDIX_5_URL)
    links: list[tuple[str, str]] = []
    seen_ex_urls: set[str] = set()
    section_urls: list[str] = []
    seen_sections: set[str] = {APPENDIX_5_URL.rstrip("/")}

    def scan_soup(soup: BeautifulSoup, collect_subsections: bool) -> None:
        for a in soup.find_all("a", href=True):
            href = str(a["href"])
            if "prilozhenie-n-5" not in href.lower():
                continue
            full_url = urljoin(BASE_URL, href).split("#")[0]
            norm_url = full_url.rstrip("/")
            title = " ".join(a.get_text(" ", strip=True).split())

            if _is_exercise_link(full_url, title):
                if norm_url not in seen_ex_urls:
                    seen_ex_urls.add(norm_url)
                    links.append((title, full_url))
            elif collect_subsections and norm_url not in seen_sections:
                # Подразделы (например, "Общие физические упражнения", "Специальные...")
                seen_sections.add(norm_url)
                section_urls.append(full_url)

    scan_soup(root_soup, collect_subsections=True)

    # Обходим найденные подразделы Приложения № 5 (до 15 штук), чтобы не упустить вложенные упражнения
    for sec_url in section_urls[:15]:
        try:
            sec_soup = fetch_soup(session, sec_url)
            scan_soup(sec_soup, collect_subsections=False)
            time.sleep(0.2)
        except Exception:
            pass

    return links


def detect_table_exercise_num(table: Tag) -> str | None:
    """Ищет в 1–3 абзацах перед таблицей номер упражнения, например 'упражнения N 17'."""
    prev = table
    for _ in range(4):
        prev = prev.find_previous(["p", "h2", "h3", "h4", "div", "caption"])
        if prev is None:
            break
        text = " ".join(prev.get_text(" ", strip=True).split())
        if len(text) > 250:
            continue
        m = re.search(
            r"таблиц\w*.*упражнен\w*\s*(?:n|№)\s*(\d+(?:\.\d+)?)",
            text,
            re.IGNORECASE,
        )
        if m:
            return m.group(1)
    return None


def parse_exercise_page(
    session: requests.Session,
    fallback_title: str,
    url: str,
    title_by_num: dict[str, str],
) -> tuple[list[dict], str | None]:
    soup = fetch_soup(session, url)

    h1 = soup.find("h1")
    page_title = (
        " ".join(h1.get_text(" ", strip=True).split()) if h1 else fallback_title
    )
    page_title = re.split(r"Приказ Министра обороны", page_title)[0].strip()

    title_num = re.search(
        r"упражнен\w*\s*(?:n|№)\s*(\d+(?:\.\d+)?)", page_title, re.IGNORECASE
    )
    url_num = re.search(r"uprazhnenie-n-(\d+)", url)
    page_ex_num = (
        title_num.group(1) if title_num else (url_num.group(1) if url_num else "0")
    )

    group = detect_exercise_group(soup, url, page_title)

    tables = [t for t in soup.find_all("table") if t.find("table") is None]
    if not tables:
        return (
            [],
            "нет HTML-таблиц на странице (возможно, таблица перенесена в соседнее упражнение)",
        )

    parsed_exercises: list[dict] = []

    for t_idx, table in enumerate(tables):
        matrix = table_to_matrix(table)
        if len(matrix) < 2:
            continue

        series_list, start_row = extract_table_series(matrix)
        if not series_list:
            continue

        # Определяем, к какому именно упражнению относится эта таблица
        table_ex_num = detect_table_exercise_num(table) or page_ex_num
        effective_title = title_by_num.get(table_ex_num, page_title)

        header_text = " ".join(" ".join(r) for r in matrix[:start_row])
        gender = detect_table_gender(table, header_text, effective_title)

        for s_idx, (series_label, pairs) in enumerate(series_list):
            sample_results: list[str] = []
            for row in matrix[start_row:]:
                for res_col, _ in pairs:
                    if res_col < len(row) and row[res_col]:
                        sample_results.append(row[res_col])

            unit, is_time = detect_unit_and_time(
                effective_title, f"{header_text} {series_label}", sample_results
            )

            score_by_points: dict[int, float] = {}
            for row in matrix[start_row:]:
                for res_col, pts_col in pairs:
                    if res_col >= len(row) or pts_col >= len(row):
                        continue
                    pts = parse_points(row[pts_col])
                    if pts is None:
                        continue
                    val = parse_result_value(row[res_col], is_time=is_time)
                    if val is None or val <= 0:
                        continue
                    score_by_points[pts] = val

            if len(score_by_points) < 2:
                continue

            sorted_rows = [
                {"value": val, "points": pts}
                for pts, val in sorted(
                    score_by_points.items(), key=lambda x: x[0], reverse=True
                )
            ]

            higher_is_better = sorted_rows[0]["value"] > sorted_rows[-1]["value"]

            suffix_parts: list[str] = []
            if series_label:
                suffix_parts.append(series_label)
            if len(tables) > 1 and table_ex_num == page_ex_num:
                if gender == "female":
                    suffix_parts.append("женщины")
                elif gender == "male":
                    suffix_parts.append("мужчины")
                elif t_idx > 0 and not series_label:
                    suffix_parts.append(f"табл. {t_idx + 1}")

            suffix = f" ({', '.join(suffix_parts)})" if suffix_parts else ""
            ex_id = f"ex_{table_ex_num.replace('.', '_')}"
            if s_idx > 0 or series_label:
                ex_id += f"_s{s_idx + 1}"

            parsed_exercises.append(
                {
                    "id": ex_id,
                    "name": f"{effective_title}{suffix}",
                    "group": group,
                    "gender": gender,
                    "unit": unit,
                    "isTime": is_time,
                    "higherIsBetter": higher_is_better,
                    "table": sorted_rows,
                }
            )

    if not parsed_exercises:
        return (
            [],
            f"найдено таблиц: {len(tables)}, но не распознаны колонки результат/баллы",
        )
    return parsed_exercises, None


def _extract_int(cell: str) -> int | None:
    m = re.search(r"\d+", cell.replace("\xa0", ""))
    return int(m.group(0)) if m else None


def _extract_all_ints(cell: str) -> list[int]:
    return [int(x) for x in re.findall(r"\d+", cell.replace("\xa0", ""))]


def _parse_categories(raw: str) -> list[int]:
    cleaned = raw.strip().replace("–", "-").replace("—", "-")
    range_m = re.search(r"(\d)\s*-\s*(\d)", cleaned)
    if range_m:
        start, end = int(range_m.group(1)), int(range_m.group(2))
        return list(range(start, end + 1))
    cats = [int(c) for c in re.findall(r"[123]", cleaned)]
    return sorted(set(cats))


def parse_grade_rules(session: requests.Session) -> list[dict]:
    soup = fetch_soup(session, APPENDIX_6_URL)
    rules: list[dict] = []
    seen_ids: set[str] = set()

    for table in [t for t in soup.find_all("table") if t.find("table") is None]:
        matrix = table_to_matrix(table)
        if len(matrix) < 5:
            continue

        max_cols = max(len(r) for r in matrix)
        if max_cols < 16:
            continue

        current_gender = "male"
        in_contract_section = False
        last_age_group: int | None = None
        last_age_label: str = ""
        last_min_pts: int = 30

        for row in matrix:
            if len(row) < 16:
                continue

            row_text = " ".join(row).lower()
            if "минимум баллов" in row_text or (
                row[0].strip() == "1" and row[1].strip() == "2"
            ):
                continue

            col1 = row[1].strip()
            col1_low = col1.lower()

            if "женского пола" in col1_low or "женщин" in col1_low:
                current_gender = "female"
                in_contract_section = True
                last_age_group = None
            elif "по контракту" in col1_low:
                in_contract_section = True
                if "женск" not in col1_low:
                    current_gender = "male"
                last_age_group = None
            elif (
                "по призыву" in col1_low
                or "курсант" in col1_low
                or "поступающ" in col1_low
            ):
                in_contract_section = False
                last_age_group = None

            age_m = re.search(r"(\d)\s*возрастн", col1_low)
            if age_m:
                in_contract_section = True
                last_age_group = int(age_m.group(1))
                last_age_label = col1

            if not in_contract_section or last_age_group is None:
                continue

            categories = _parse_categories(row[2])
            if not categories:
                continue

            min_pts = _extract_int(row[3])
            if min_pts is not None:
                last_min_pts = min_pts

            ex_blocks = [
                (2, 4, 5, 6),
                (3, 7, 8, 9),
                (4, 10, 11, 12),
                (5, 13, 14, 15),
            ]

            valid_blocks: list[tuple[int, int, int, int]] = []
            for ex_cnt, c5, c4, c3 in ex_blocks:
                if c3 >= len(row):
                    continue
                v5 = _extract_int(row[c5])
                v4 = _extract_int(row[c4])
                v3 = _extract_int(row[c3])
                if v5 is not None and v4 is not None and v3 is not None:
                    valid_blocks.append((ex_cnt, v5, v4, v3))

            if not valid_blocks:
                continue

            lvl_hi_list = _extract_all_ints(row[16]) if len(row) > 16 else []
            lvl_1_list = _extract_all_ints(row[17]) if len(row) > 17 else []
            lvl_2_list = _extract_all_ints(row[18]) if len(row) > 18 else []
            lvl_3_list = _extract_all_ints(row[19]) if len(row) > 19 else []

            def pick_level(vals: list[int], block_idx: int) -> int | None:
                if not vals:
                    return None
                return vals[block_idx] if block_idx < len(vals) else vals[-1]

            gender_prefix = "m" if current_gender == "male" else "f"
            gender_ru = "Мужчины" if current_gender == "male" else "Женщины"

            for cat in categories:
                for b_idx, (ex_cnt, v5, v4, v3) in enumerate(valid_blocks):
                    rule_id = f"{gender_prefix}_age{last_age_group}_cat{cat}_{ex_cnt}ex"
                    if rule_id in seen_ids:
                        continue
                    seen_ids.add(rule_id)

                    age_short = re.sub(r"\s+", " ", last_age_label).strip()
                    rules.append(
                        {
                            "id": rule_id,
                            "title": f"{gender_ru}, {age_short}, кат. {cat}, {ex_cnt} упр.",
                            "gender": current_gender,
                            "ageGroup": last_age_group,
                            "category": cat,
                            "exercisesCount": ex_cnt,
                            "minPerExercise": last_min_pts,
                            "satisfactory": v3,
                            "good": v4,
                            "excellent": v5,
                            "levelHighest": pick_level(lvl_hi_list, b_idx),
                            "level1": pick_level(lvl_1_list, b_idx),
                            "level2": pick_level(lvl_2_list, b_idx),
                            "level3": pick_level(lvl_3_list, b_idx),
                        }
                    )

    return rules


def load_existing_data() -> dict | None:
    if not OUTPUT_FILE.exists():
        return None
    try:
        return json.loads(OUTPUT_FILE.read_text(encoding="utf-8"))
    except Exception:
        return None


def validate_dataset(exercises: list[dict], grade_rules: list[dict]) -> None:
    if len(exercises) < 15:
        raise ValueError(f"Собрано слишком мало упражнений ({len(exercises)}).")
    if len(grade_rules) < 10:
        raise ValueError(f"Собрано слишком мало правил оценок ({len(grade_rules)}).")
    for ex in exercises:
        if len(ex["table"]) < 2:
            raise ValueError(f"Пустая или битая таблица баллов для: {ex['name']}")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Парсер нормативов НФП-2023 (Приказ № 230)"
    )
    parser.add_argument("--force", action="store_true", help="Обновить принудительно")
    parser.add_argument(
        "--limit", type=int, default=0, help="Ограничить число упражнений"
    )
    args = parser.parse_args()

    session = create_session()
    existing = load_existing_data()

    print(f"Проверяем редакцию документа: {BASE_URL}")
    main_soup = fetch_soup(session, BASE_URL)
    revision = extract_revision_date(main_soup)
    print(f"Обнаружена редакция: {revision}")

    if not args.force and existing and existing.get("revisionDate") == revision:
        print(f"Редакция {revision} уже актуальна. Выход.")
        return

    links = collect_exercise_links(session)
    print(f"Найдено ссылок на упражнения в Приложении № 5: {len(links)}")
    if args.limit > 0:
        links = links[: args.limit]

    exercises: list[dict] = []
    used_ids: set[str] = set()
    skipped: list[tuple[str, str, str]] = []

    for idx, (title, url) in enumerate(links, start=1):
        title_by_num: dict[str, str] = {}
        for link_title, link_url in links:
            m = re.search(
                r"упражнен\w*\s*(?:n|№)\s*(\d+(?:\.\d+)?)", link_title, re.IGNORECASE
            )
            if not m:
                m = re.search(r"uprazhnenie-n-(\d+)", link_url)
            if m:
                title_by_num[m.group(1)] = link_title
        try:
            items, skip_reason = parse_exercise_page(session, title, url, title_by_num)
            if not items:
                skipped.append((title, url, skip_reason or "пустой результат"))
                print(f"[{idx}/{len(links)}] SKIP: {title} — {skip_reason}")
            else:
                for item in items:
                    base_id = item["id"]
                    unique_id = base_id
                    n = 2
                    while unique_id in used_ids:
                        unique_id = f"{base_id}_{n}"
                        n += 1
                    used_ids.add(unique_id)
                    item["id"] = unique_id
                    exercises.append(item)
                groups = ",".join(i["group"] for i in items)
                print(
                    f"[{idx}/{len(links)}] OK: {title} (+{len(items)} табл., группы: {groups})"
                )
        except Exception as err:
            skipped.append((title, url, str(err)))
            print(f"[{idx}/{len(links)}] WARN ({title}): {err}", file=sys.stderr)
        time.sleep(0.35)

    if skipped:
        print("\n=== ПРОПУЩЕННЫЕ СТРАНИЦЫ ===")
        for title, url, reason in skipped:
            print(f"- {title} | {reason} | {url}")
        print(f"Всего пропущено: {len(skipped)}\n")

    print("Парсим Приложение № 6 (таблица оценок по категориям и возрастам)...")
    grade_rules = parse_grade_rules(session)
    print(f"Собрано правил из Приложения № 6: {len(grade_rules)}")

    if not grade_rules and existing and existing.get("gradeRules"):
        print("WARN: Приложение № 6 не распарсилось — оставляем прошлые gradeRules.")
        grade_rules = existing["gradeRules"]

    if args.limit == 0:
        validate_dataset(exercises, grade_rules)

    payload = {
        "revisionDate": revision,
        "sourceUrl": BASE_URL,
        "exercises": exercises,
        "gradeRules": grade_rules,
    }

    OUTPUT_FILE.parent.mkdir(parents=True, exist_ok=True)
    OUTPUT_FILE.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    print(f"Готово! Сохранено {len(exercises)} упражнений и {len(grade_rules)} правил.")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"Критическая ошибка парсинга: {exc}", file=sys.stderr)
        sys.exit(1)
