import argparse
import hashlib
import json
import re
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup, Tag

BASE_URL = "https://sudact.ru/law/prikaz-ministra-oborony-rf-ot-20042023-n_1/"
APPENDIX_6_URL = urljoin(BASE_URL, "prilozhenie/prilozhenie-n-6/")
OUTPUT_FILE = Path("data/nfp_data.json")
MANUAL_FILE = Path("data/manual_exercises.json")
CACHE_DIR = Path(".cache_html")

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/128.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "ru-RU,ru;q=0.9",
}

MIN_SEC_KEYWORDS = (
    "400 м",
    "500 м",
    "800 м",
    "1 км",
    "3 км",
    "5 км",
    "10 км",
    "лыж",
    "плаван",
    "марш",
    "полос",
    "кросс",
    "вис на перекладине",
    "упор лежа на предплечьях",
)

SEC_KEYWORDS = (
    "60 м",
    "100 м",
    "челночн",
    "квадрат",
    "ловкост",
)

GENERIC_HEADER_WORDS = (
    "возраст",
    "весовые категории",
    "секунды",
    "минуты",
    "минуты, секунды",
    "метры",
    "количество раз",
    "количество комплексов",
    "результат",
    "баллы",
    "балл",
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


HAND_TO_HAND_FALLBACK_URL = urljoin(
    BASE_URL,
    "prilozhenie/prilozhenie-n-5/spetsialnye-fizicheskie-uprazhneniia/proverka-i-otsenka-voennosluzhashchego-po/",
)


@dataclass
class TocExercise:
    num: str
    title: str
    url: str
    group: str


class Fetcher:
    """Загрузчик страниц с локальным HTML-кэшем и защитой от обрывов SSL."""

    def __init__(self, use_cache: bool = False, save_cache: bool = False) -> None:
        self.use_cache = use_cache
        self.save_cache = save_cache
        self.session = self._new_session()
        if self.save_cache:
            CACHE_DIR.mkdir(parents=True, exist_ok=True)

    def _new_session(self) -> requests.Session:
        session = requests.Session()
        session.headers.update(HEADERS)
        return session

    def _cache_path(self, url: str) -> Path:
        digest = hashlib.md5(url.encode("utf-8")).hexdigest()
        return CACHE_DIR / f"{digest}.html"

    def get_soup(self, url: str, retries: int = 5, delay: float = 0.0) -> BeautifulSoup:
        path = self._cache_path(url)
        if self.use_cache and path.exists():
            return BeautifulSoup(path.read_text(encoding="utf-8"), "lxml")

        last_err: Exception | None = None
        for attempt in range(1, retries + 1):
            try:
                resp = self.session.get(url, timeout=30)
                resp.raise_for_status()
                html = resp.text
                if self.save_cache:
                    path.write_text(html, encoding="utf-8")
                if delay > 0:
                    time.sleep(delay)
                return BeautifulSoup(html, "lxml")
            except Exception as err:
                last_err = err
                # Сбрасываем битый SSL-пул соединений перед повтором
                self.session.close()
                self.session = self._new_session()
                time.sleep(2.0 * attempt)
        raise RuntimeError(f"Не удалось загрузить {url}: {last_err}")


def extract_revision_date(soup: BeautifulSoup) -> str:
    # 1. Из заголовка H1 / текста документа: "(ред. от 08.12.2025)"
    h1 = soup.find("h1")
    search_text = h1.get_text(" ", strip=True) if h1 else soup.get_text(" ", strip=True)
    match = re.search(r"ред\.\s*от\s*(\d{2}\.\d{2}\.\d{4})", search_text)
    if match:
        return match.group(1)

    # 2. Фолбэк из JSON-LD ("datePublished": "2025-12-08")
    for script in soup.find_all("script", type="application/ld+json"):
        raw = script.string or ""
        m = re.search(r'"datePublished"\s*:\s*"(\d{4})-(\d{2})-(\d{2})"', raw)
        if m:
            return f"{m.group(3)}.{m.group(2)}.{m.group(1)}"

    return "20.04.2023"


def collect_exercises_from_toc(main_soup: BeautifulSoup) -> list[TocExercise]:
    """
    Читает готовое дерево Приложения № 5 прямо с главной страницы документа
    (div.m_level_3 .. div.m_level_6 внутри td.h-col1).
    """
    container = main_soup.select_one("td.h-col1") or main_soup

    exercises: list[TocExercise] = []
    seen_urls: set[str] = set()

    in_appendix_5 = False
    in_special = False
    current_group = "other"

    for div in container.find_all("div", class_=re.compile(r"\bm_level_\d+\b")):
        classes = div.get("class") or []
        level: int | None = None
        for cls in classes:
            m = re.fullmatch(r"m_level_(\d+)", str(cls))
            if m:
                level = int(m.group(1))
                break
        if level is None:
            continue

        a = div.find("a", href=True)
        if not a:
            continue

        href = str(a["href"])
        full_url = urljoin(BASE_URL, href).split("#")[0].split("?")[0]
        text = " ".join(a.get_text(" ", strip=True).split())
        low_text = text.lower()

        if level <= 3:
            in_appendix_5 = "prilozhenie-n-5" in href.lower()
            in_special = False
            current_group = "other"
            continue

        if not in_appendix_5:
            continue

        if level == 4:
            if "spetsialnye" in href.lower() or "специальн" in low_text:
                in_special = True
                current_group = "special"
            else:
                in_special = False
                current_group = "other"
            continue

        if level == 5:
            if in_special:
                current_group = "special"
            elif "сила" in low_text:
                current_group = "strength"
            elif "быстрота" in low_text:
                current_group = "speed"
            elif "выносливость" in low_text:
                current_group = "endurance"
            elif "ловкость" in low_text:
                current_group = "agility"
            continue

        if level == 6:
            num_m = re.search(
                r"упражнен\w*\s*(?:n|№)\s*(\d+(?:\.\d+)?)", text, re.IGNORECASE
            )
            if not num_m:
                num_m = re.search(r"uprazhnenie-n-(\d+)", href)
            if not num_m:
                continue

            if full_url in seen_urls:
                continue
            seen_urls.add(full_url)

            exercises.append(
                TocExercise(
                    num=num_m.group(1),
                    title=text,
                    url=full_url,
                    group=current_group if current_group != "other" else "special",
                )
            )

    return exercises


def _safe_span(raw: object) -> int:
    try:
        return max(int(str(raw).strip()), 1)
    except (ValueError, TypeError):
        return 1


def table_to_matrix(table: Tag) -> list[list[str]]:
    """Преобразует HTML-таблицу в ровную прямоугольную матрицу строк."""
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

    if not matrix:
        return []

    max_cols = max(len(r) for r in matrix)
    for row in matrix:
        if len(row) < max_cols:
            row.extend([""] * (max_cols - len(row)))
    return matrix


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

    # 1. Приоритет по фактическому формату ячеек
    if any(
        any(w in c.lower() for w in ("отличн", "хорош", "удовлетвор"))
        for c in sample_cells
    ):
        return "оценка (3-5)", False

    if "попадан" in low_header or any("попадан" in c.lower() for c in sample_cells):
        return "попад.", False

    if any(re.search(r"\d+\s*мин\b", c.lower()) or ":" in c for c in sample_cells):
        return "мин:сек", True

    # 2. Приоритет по шапке самой таблицы
    if "комплекс" in low_header:
        return "компл.", False

    if "количество раз" in low_header or re.search(
        r"(?:^|[\s(,./])раз(?:$|[\s),./])", low_header
    ):
        return "раз", False

    if "метр" in low_header or re.search(
        r"(?:^|[\s(,./])м(?:\.|(?=$|[\s),./]))", low_header
    ):
        return "м", False

    if "минут" in low_header or re.search(
        r"(?:^|[\s(,./])мин(?:\.|(?=$|[\s),./]))", low_header
    ):
        return "мин:сек", True

    if "секунд" in low_header or re.search(
        r"(?:^|[\s(,./])(сек|с)(?:\.|(?=$|[\s),./]))", low_header
    ):
        return "сек", False

    # 3. Фолбэк по названию упражнения и формату чисел
    if any(k in low_title for k in ("в длину", "на дальность")):
        return "м", False

    if any(k in low_title for k in MIN_SEC_KEYWORDS):
        return "мин:сек", True

    if any(k in low_title for k in SEC_KEYWORDS):
        return "сек", False

    if any(re.search(r"\d+[.,]\d+", c) for c in sample_cells):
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

    match = re.search(r"\d+(?:[.,]\d+)?", cleaned)
    if match:
        return float(match.group(0).replace(",", "."))

    for pattern, num_val in WORD_NUMBERS:
        if re.search(pattern, cleaned):
            return num_val

    return None


def _is_column_number_row(row: list[str]) -> bool:
    non_empty = [c.strip() for c in row if c.strip()]
    if len(non_empty) < 3 or not all(c.isdigit() for c in non_empty):
        return False
    nums = [int(c) for c in non_empty]
    return nums == list(range(1, len(nums) + 1))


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
    """Геометрический разбор таблиц с колонкой 'Баллы' справа или слева."""
    if len(matrix) < 2:
        return [], 1

    num_cols = len(matrix[0])
    pts_cols: list[int] = []
    last_pts_header_row = -1

    for r_idx in range(min(8, len(matrix))):
        found = [i for i, c in enumerate(matrix[r_idx]) if "балл" in c.lower()]
        if found:
            if len(found) >= len(pts_cols):
                pts_cols = found
            last_pts_header_row = r_idx

    if not pts_cols:
        return [], 1

    data_start_row = -1
    for r_idx in range(last_pts_header_row + 1, len(matrix)):
        row = matrix[r_idx]
        if _is_column_number_row(row):
            continue
        if any(parse_points(row[p]) is not None for p in pts_cols):
            data_start_row = r_idx
            break

    if data_start_row == -1:
        return [], 1

    header_rows = matrix[:data_start_row]

    def is_index_col(col_idx: int) -> bool:
        lbl = " ".join(r[col_idx].strip().lower() for r in header_rows)
        return bool(re.search(r"(?:№|n)\s*п/?п", lbl))

    left_meaningful = [c for c in range(pts_cols[0]) if not is_index_col(c)]
    points_on_left = len(left_meaningful) == 0

    blocks: list[tuple[list[int], int]] = []
    if points_on_left:
        for idx, p_col in enumerate(pts_cols):
            end_col = pts_cols[idx + 1] if idx + 1 < len(pts_cols) else num_cols
            res_cols = [c for c in range(p_col + 1, end_col) if not is_index_col(c)]
            if res_cols:
                blocks.append((res_cols, p_col))
    else:
        start_col = 0
        for p_col in pts_cols:
            res_cols = [c for c in range(start_col, p_col) if not is_index_col(c)]
            if res_cols:
                blocks.append((res_cols, p_col))
            start_col = p_col + 1

    if not blocks:
        return [], data_start_row

    block_width = min(len(res_cols) for res_cols, _ in blocks)
    if block_width == 1:
        pairs = [(res_cols[0], p_col) for res_cols, p_col in blocks]
        return [("", pairs)], data_start_row

    series: list[tuple[str, list[tuple[int, int]]]] = []
    for offset in range(block_width):
        sample_col = blocks[0][0][offset]
        label = _build_col_label(header_rows, sample_col) or f"вариант {offset + 1}"
        pairs = [(res_cols[offset], p_col) for res_cols, p_col in blocks]
        series.append((label, pairs))

    return series, data_start_row


def detect_table_exercise_num(table: Tag) -> str | None:
    prev = table
    for _ in range(5):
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


def detect_series_gender(series_label: str, table_gender: str) -> str:
    low = series_label.lower()
    has_female = (
        "женщ" in low
        or "женск" in low
        or bool(re.search(r"(?:^|[\s(,/])жен\.?(?:$|[\s),/])", low))
    )
    has_male = (
        "мужч" in low
        or "мужск" in low
        or bool(re.search(r"(?:^|[\s(,/])муж\.?(?:$|[\s),/])", low))
    )
    if has_female and not has_male:
        return "female"
    if has_male and not has_female:
        return "male"
    return table_gender


def parse_exercise_page(
    fetcher: Fetcher,
    toc_item: TocExercise,
    toc_by_num: dict[str, TocExercise],
) -> tuple[list[dict], str | None]:
    soup = fetcher.get_soup(toc_item.url, delay=0.2)
    container = soup.select_one("td.h-col1") or soup

    # Только листовые таблицы внутри основного контента td.h-col1
    tables = [t for t in container.find_all("table") if t.find("table") is None]
    if not tables:
        return [], "нет HTML-таблиц на странице"

    parsed_exercises: list[dict] = []

    for t_idx, table in enumerate(tables):
        matrix = table_to_matrix(table)
        if len(matrix) < 2:
            continue

        series_list, start_row = extract_table_series(matrix)
        if not series_list:
            continue

        table_ex_num = detect_table_exercise_num(table) or toc_item.num
        meta = toc_by_num.get(table_ex_num, toc_item)

        header_text = " ".join(" ".join(r) for r in matrix[:start_row])
        gender = detect_table_gender(table, header_text, meta.title)

        for s_idx, (series_label, pairs) in enumerate(series_list):
            sample_results: list[str] = []
            for row in matrix[start_row:]:
                for res_col, _ in pairs:
                    if row[res_col]:
                        sample_results.append(row[res_col])

            unit, is_time = detect_unit_and_time(
                meta.title, f"{header_text} {series_label}", sample_results
            )

            score_by_points: dict[int, float] = {}
            for row in matrix[start_row:]:
                for res_col, pts_col in pairs:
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
            if len(tables) > 1 and table_ex_num == toc_item.num:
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
                    "name": f"{meta.title}{suffix}",
                    "group": meta.group,
                    "gender": detect_series_gender(series_label, gender),
                    "unit": unit,
                    "isTime": is_time,
                    "higherIsBetter": higher_is_better,
                    "table": sorted_rows,
                }
            )

    if not parsed_exercises:
        return [], f"таблиц: {len(tables)}, но нет колонки 'Баллы'"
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


def parse_grade_rules(fetcher: Fetcher) -> list[dict]:
    soup = fetcher.get_soup(APPENDIX_6_URL)
    container = soup.select_one("td.h-col1") or soup

    rules: list[dict] = []
    seen_ids: set[str] = set()

    for table in [t for t in container.find_all("table") if t.find("table") is None]:
        matrix = table_to_matrix(table)
        if len(matrix) < 5 or len(matrix[0]) < 16:
            continue

        current_gender = "male"
        in_contract_section = False
        last_age_group: int | None = None
        last_age_label: str = ""
        last_min_pts: int = 30

        for row in matrix:
            row_text = " ".join(row).lower()
            if "минимум баллов" in row_text or _is_column_number_row(row):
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


def load_json_file(path: Path) -> dict | list | None:
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None


def _base_ex_num(ex_id: str) -> int | None:
    m = re.match(r"ex_(\d+)", ex_id)
    return int(m.group(1)) if m else None


def print_coverage_audit(
    exercises: list[dict],
    toc_items: list[TocExercise],
    existing: dict | None,
    allow_drop: bool,
) -> None:
    expected_nums = sorted(
        {int(t.num.split(".")[0]) for t in toc_items if t.num.split(".")[0].isdigit()}
    )
    new_nums = sorted(
        {n for e in exercises if (n := _base_ex_num(e["id"])) is not None}
    )
    missing = [n for n in expected_nums if n not in set(new_nums)]

    print(
        f"\n=== АУДИТ ПОКРЫТИЯ (ожидалось {len(expected_nums)} упр. из оглавления) ==="
    )
    print(
        f"Собрано уникальных номеров: {len(new_nums)} (всего таблиц/вариантов: {len(exercises)})"
    )
    print(f"Отсутствующие номера: {missing if missing else 'НЕТ — 100% покрытие!'}")

    if (
        existing
        and isinstance(existing.get("exercises"), list)
        and len(existing["exercises"]) >= 15
    ):
        old_nums = {
            n for e in existing["exercises"] if (n := _base_ex_num(e["id"])) is not None
        }
        dropped = sorted(old_nums - set(new_nums))
        added = sorted(set(new_nums) - old_nums)
        if added:
            print(f"+ Добавлены номера: {added}")
        if dropped:
            print(f"- ПРОПАЛИ ранее работавшие номера: {dropped}", file=sys.stderr)
            if not allow_drop:
                raise RuntimeError(
                    f"Защита от регрессии: пропали упражнения {dropped}. "
                    "Передайте --allow-drop, если удаление намеренное."
                )


def parse_hand_to_hand_exercise(
    fetcher: Fetcher,
    main_soup: BeautifulSoup,
    toc_by_num: dict[str, TocExercise],
) -> dict | None:
    """
    Парсит горизонтальную таблицу перевода оценок ("5"/"4"/"3" -> 100/70/40 баллов)
    со страницы 'Проверка и оценка военнослужащего по рукопашному бою'.
    """
    target_url = HAND_TO_HAND_FALLBACK_URL
    container_toc = main_soup.select_one("td.h-col1") or main_soup
    for a in container_toc.find_all("a", href=True):
        href = str(a["href"])
        if "proverka-i-otsenka-voennosluzhashchego-po" in href.lower():
            target_url = urljoin(BASE_URL, href).split("#")[0].split("?")[0]
            break

    soup = fetcher.get_soup(target_url, delay=0.2)
    container = soup.select_one("td.h-col1") or soup
    tables = [t for t in container.find_all("table") if t.find("table") is None]

    for table in tables:
        matrix = table_to_matrix(table)
        if len(matrix) < 2:
            continue

        for r_idx, row in enumerate(matrix):
            # Ищем горизонтальную строку с баллами: ['100 баллов', '70 баллов', '40 баллов', ...]
            pts_by_col: dict[int, int] = {}
            for c_idx, cell in enumerate(row):
                m = re.search(r"(\d+)\s*балл", cell.lower())
                if m:
                    pts_by_col[c_idx] = int(m.group(1))

            if len(pts_by_col) < 3:
                continue

            # Ищем соседнюю строку с оценками "5", "4", "3", "2"
            for neighbor_idx in (r_idx + 1, r_idx - 1):
                if not (0 <= neighbor_idx < len(matrix)):
                    continue
                grade_row = matrix[neighbor_idx]
                score_by_points: dict[int, float] = {}

                for c_idx, pts in pts_by_col.items():
                    if pts <= 0 or c_idx >= len(grade_row):
                        continue
                    g_m = re.search(r"\b([345])\b", grade_row[c_idx])
                    if g_m:
                        score_by_points[pts] = float(int(g_m.group(1)))

                if len(score_by_points) >= 3:
                    sorted_rows = [
                        {"value": val, "points": pts}
                        for pts, val in sorted(
                            score_by_points.items(),
                            key=lambda x: x[0],
                            reverse=True,
                        )
                    ]
                    meta = toc_by_num.get("53")
                    title = (
                        meta.title
                        if meta
                        else "Упражнение N 53. Комплекс приемов и действий рукопашного боя"
                    )
                    return {
                        "id": "ex_53",
                        "name": title,
                        "group": "special",
                        "gender": "any",
                        "unit": "оценка (3-5)",
                        "isTime": False,
                        "higherIsBetter": True,
                        "table": sorted_rows,
                    }

    return None


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Парсер нормативов НФП-2023 (Приказ № 230)"
    )
    parser.add_argument("--force", action="store_true", help="Обновить принудительно")
    parser.add_argument("--limit", type=int, default=0, help="Ограничить число страниц")
    parser.add_argument(
        "--save-cache", action="store_true", help="Сохранять HTML в .cache_html/"
    )
    parser.add_argument(
        "--use-cache", action="store_true", help="Читать HTML из .cache_html/"
    )
    parser.add_argument(
        "--allow-drop", action="store_true", help="Разрешить уменьшение набора"
    )
    args = parser.parse_args()

    fetcher = Fetcher(use_cache=args.use_cache, save_cache=args.save_cache)
    existing = load_json_file(OUTPUT_FILE)
    existing_dict = existing if isinstance(existing, dict) else None

    main_soup = fetcher.get_soup(BASE_URL)
    revision = extract_revision_date(main_soup)
    print(f"Редакция документа: {revision}")

    if (
        not args.force
        and not args.use_cache
        and existing_dict
        and existing_dict.get("revisionDate") == revision
    ):
        print(f"Редакция {revision} уже актуальна. Выход.")
        return

    toc_items = collect_exercises_from_toc(main_soup)
    print(f"Найдено упражнений в оглавлении главной страницы: {len(toc_items)}")
    toc_by_num = {item.num: item for item in toc_items}

    items_to_parse = toc_items[: args.limit] if args.limit > 0 else toc_items

    exercises: list[dict] = []
    used_ids: set[str] = set()
    skipped: list[tuple[str, str]] = []

    for item in items_to_parse:
        try:
            parsed, skip_reason = parse_exercise_page(fetcher, item, toc_by_num)
            if not parsed:
                skipped.append((item.title, skip_reason or "пустой результат"))
            else:
                for ex in parsed:
                    base_id = ex["id"]
                    unique_id = base_id
                    n = 2
                    while unique_id in used_ids:
                        unique_id = f"{base_id}_{n}"
                        n += 1
                    used_ids.add(unique_id)
                    ex["id"] = unique_id
                    exercises.append(ex)
        except Exception as err:
            skipped.append((item.title, str(err)))

    if "ex_53" not in used_ids:
        try:
            ex_53 = parse_hand_to_hand_exercise(fetcher, main_soup, toc_by_num)
            if ex_53 is not None:
                used_ids.add(ex_53["id"])
                exercises.append(ex_53)
                skipped = [
                    (t, r)
                    for t, r in skipped
                    if not re.search(r"упражнен\w*\s*(?:n|№)\s*53\b", t, re.IGNORECASE)
                ]
        except Exception as err:
            print(f"WARN: не удалось распарсить Упр. 53: {err}", file=sys.stderr)

    # Подмешиваем нетабличные упражнения из data/manual_exercises.json (например, Упр. N 53)
    manual_raw = load_json_file(MANUAL_FILE)
    if isinstance(manual_raw, list):
        added_manual = 0
        for m_item in manual_raw:
            if isinstance(m_item, dict) and m_item.get("id") not in used_ids:
                used_ids.add(m_item["id"])
                exercises.append(m_item)
                added_manual += 1
        if added_manual:
            print(f"Добавлено из {MANUAL_FILE}: {added_manual} упр.")

    if skipped:
        print("\n=== СТРАНИЦЫ БЕЗ ТАБЛИЦЫ БАЛЛОВ ===")
        for title, reason in skipped:
            print(f"- {title} | {reason}")

    grade_rules = parse_grade_rules(fetcher)
    print(f"\nСобрано правил из Приложения № 6: {len(grade_rules)}")
    if not grade_rules and existing_dict and existing_dict.get("gradeRules"):
        grade_rules = existing_dict["gradeRules"]

    if args.limit == 0:
        if len(exercises) < 15 or len(grade_rules) < 10:
            raise ValueError("Слишком мало данных для сохранения.")
        print_coverage_audit(
            exercises, toc_items, existing_dict, allow_drop=args.allow_drop
        )
    exercises.sort(
        key=lambda e: (
            _base_ex_num(e["id"]) or 9999,
            e["id"],
        )
    )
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
    print(f"Готово! Сохранено {len(exercises)} таблиц и {len(grade_rules)} правил.")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"Ошибка: {exc}", file=sys.stderr)
        sys.exit(1)
