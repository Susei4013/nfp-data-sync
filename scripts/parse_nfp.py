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

# Ключевые слова для определения упражнений, где время записывается как ММ.СС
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
)

SEC_KEYWORDS = (
    "60 м",
    "100 м",
    "челночн",
    "ускорен",
    "квадрат",
    "ловкост",
)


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
    """Извлекает дату редакции из заголовка, например '(ред. от 08.12.2025)'."""
    text = soup.get_text(" ", strip=True)
    match = re.search(r"ред\.\s*от\s*(\d{2}\.\d{2}\.\d{4})", text)
    if match:
        return match.group(1)
    return "20.04.2023"


def _safe_span(raw: object) -> int:
    try:
        val = int(str(raw).strip())
        return max(val, 1)
    except (ValueError, TypeError):
        return 1


def table_to_matrix(table: Tag) -> list[list[str]]:
    """
    Преобразует HTML-таблицу в двумерный список строк с разворотом rowspan/colspan.
    Сохраняет исходные строки (например, '12.30') без обрезки нулей.
    """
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


def detect_unit_and_time(
    title: str, header_text: str, sample_cells: list[str]
) -> tuple[str, bool]:
    """Определяет единицу измерения и флаг isTime для упражнения."""
    combined = f"{title} {header_text}".lower()

    if any(k in combined for k in MIN_SEC_KEYWORDS) or "мин" in header_text.lower():
        return "мин:сек", True

    if any(":" in c or "мин" in c.lower() for c in sample_cells):
        return "мин:сек", True

    if any(k in combined for k in SEC_KEYWORDS) or re.search(
        r"\bсек\b|\bс\b", header_text.lower()
    ):
        return "сек", False

    # Если встречаются дробные числа (12,4 / 12.4) и это не метры — вероятнее всего секунды
    if any(re.search(r"\d+[.,]\d+", c) for c in sample_cells):
        if "м" in header_text.lower() and "мин" not in header_text.lower():
            return "м", False
        return "сек", False

    return "раз", False


def parse_points(raw: str) -> int | None:
    cleaned = raw.strip().replace("\xa0", "")
    if not cleaned or cleaned in ("-", "—", "–"):
        return None
    if re.fullmatch(r"\d{1,3}", cleaned):
        pts = int(cleaned)
        if 1 <= pts <= 120:
            return pts
    return None


def parse_result_value(raw: str, is_time: bool) -> float | None:
    """
    Парсит значение результата:
    - Для is_time=True: '12.30', '12,30', '12:30', '12 мин 30 с' -> 750.0 (секунды)
    - Для обычных чисел: '25', '12,4' -> 25.0, 12.4
    """
    cleaned = raw.strip().replace("\xa0", "").lower()
    if not cleaned or cleaned in ("-", "—", "–"):
        return None

    if is_time:
        # Формат "12 мин 30 с" или "1 ч 05 мин"
        h_m_s = re.search(
            r"(?:(\d+)\s*ч)?\s*(?:(\d+)\s*мин)?\s*(?:(\d+(?:[.,]\d+)?)\s*с)?", cleaned
        )
        if h_m_s and ("мин" in cleaned or "ч" in cleaned):
            hours = int(h_m_s.group(1) or 0)
            mins = int(h_m_s.group(2) or 0)
            secs = float((h_m_s.group(3) or "0").replace(",", "."))
            total = hours * 3600 + mins * 60 + secs
            return total if total > 0 else None

        # Формат "12:30" или "12.30" или "12,30"
        mm_ss = re.search(r"(\d+)[:.,](\d{1,2})", cleaned)
        if mm_ss:
            mins = int(mm_ss.group(1))
            sec_str = mm_ss.group(2)
            # В таблицах НФП '12.30' = 12 мин 30 сек, '12.05' = 12 мин 5 сек
            secs = int(sec_str)
            if secs < 60:
                return float(mins * 60 + secs)

        # Просто целые секунды (например, "55")
        only_num = re.search(r"\d+(?:[.,]\d+)?", cleaned)
        return float(only_num.group(0).replace(",", ".")) if only_num else None

    match = re.search(r"\d+(?:[.,]\d+)?", cleaned)
    return float(match.group(0).replace(",", ".")) if match else None


def find_column_pairs(matrix: list[list[str]]) -> tuple[list[tuple[int, int]], int]:
    """
    Находит пары колонок (result_col, points_col) и индекс строки начала данных.
    Поддерживает обе раскладки: [Результат | Баллы] и [Баллы | Результат].
    """
    max_header_rows = min(3, len(matrix))
    best_pairs: list[tuple[int, int]] = []
    data_start_row = 1

    for r_idx in range(max_header_rows):
        row = matrix[r_idx]
        pairs: list[tuple[int, int]] = []
        c = 0
        while c + 1 < len(row):
            left = row[c].lower()
            right = row[c + 1].lower()
            left_is_pts = "балл" in left
            right_is_pts = "балл" in right

            if right_is_pts and not left_is_pts:
                pairs.append((c, c + 1))
                c += 2
            elif left_is_pts and not right_is_pts:
                pairs.append((c + 1, c))
                c += 2
            else:
                c += 1

        if len(pairs) > len(best_pairs):
            best_pairs = pairs
            data_start_row = r_idx + 1

    # Фолбэк: если шапка нестандартная, но в таблице четное число колонок (>=2)
    # и в четных/нечетных колонках идут баллы от 1 до 100
    if (
        not best_pairs
        and len(matrix) >= 5
        and len(matrix[0]) >= 2
        and len(matrix[0]) % 2 == 0
    ):
        cols = len(matrix[0])
        best_pairs = [(i, i + 1) for i in range(0, cols, 2)]
        data_start_row = 1

    return best_pairs, data_start_row


def collect_exercise_links(session: requests.Session) -> list[tuple[str, str]]:
    """Собирает список уникальных ссылок на страницы упражнений из Приложения № 5."""
    soup = fetch_soup(session, APPENDIX_5_URL)
    links: list[tuple[str, str]] = []
    seen_urls: set[str] = set()

    for a in soup.find_all("a", href=True):
        href = str(a["href"])
        if "prilozhenie-n-5" in href and "uprazhnenie-n-" in href:
            full_url = urljoin(BASE_URL, href)
            if full_url not in seen_urls:
                seen_urls.add(full_url)
                title = " ".join(a.get_text(" ", strip=True).split())
                links.append((title, full_url))

    return links


def parse_exercise_page(
    session: requests.Session, fallback_title: str, url: str
) -> list[dict]:
    """Парсит одну страницу упражнения (может содержать 1 или несколько таблиц)."""
    soup = fetch_soup(session, url)

    h1 = soup.find("h1")
    page_title = (
        " ".join(h1.get_text(" ", strip=True).split()) if h1 else fallback_title
    )
    # Убираем хвост вида "Приказ Министра обороны..."
    page_title = re.split(r"Приказ Министра обороны", page_title)[0].strip()

    num_match = re.search(r"uprazhnenie-n-(\d+)", url)
    ex_num = num_match.group(1) if num_match else "0"

    parsed_exercises: list[dict] = []
    tables = soup.find_all("table")

    for t_idx, table in enumerate(tables):
        matrix = table_to_matrix(table)
        if len(matrix) < 4:
            continue

        pairs, start_row = find_column_pairs(matrix)
        if not pairs:
            continue

        header_text = " ".join(" ".join(r) for r in matrix[:start_row])

        # Собираем сырые образцы результатов для определения единицы измерения
        sample_results: list[str] = []
        for row in matrix[start_row:]:
            for res_col, _ in pairs:
                if res_col < len(row) and row[res_col]:
                    sample_results.append(row[res_col])

        unit, is_time = detect_unit_and_time(page_title, header_text, sample_results)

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

        if len(score_by_points) < 5:
            continue

        sorted_rows = [
            {"value": val, "points": pts}
            for pts, val in sorted(
                score_by_points.items(), key=lambda x: x[0], reverse=True
            )
        ]

        higher_is_better = sorted_rows[0]["value"] > sorted_rows[-1]["value"]

        # Если на странице несколько таблиц (например, мужчины / женщины или весовые категории)
        suffix = f" (табл. {t_idx + 1})" if len(tables) > 1 and t_idx > 0 else ""
        ex_id = f"ex_{ex_num}" if t_idx == 0 else f"ex_{ex_num}_t{t_idx + 1}"

        parsed_exercises.append(
            {
                "id": ex_id,
                "name": f"{page_title}{suffix}",
                "unit": unit,
                "isTime": is_time,
                "higherIsBetter": higher_is_better,
                "table": sorted_rows,
            }
        )

    return parsed_exercises


def parse_grade_rules(session: requests.Session) -> list[dict]:
    """
    Парсит Приложение № 6 (таблицы оценки уровня физподготовленности).
    Определяет колонку с количеством упражнений (3/4/5) по шапке таблицы.
    """
    root_soup = fetch_soup(session, APPENDIX_6_URL)
    soups = [root_soup]

    # Если Приложение № 6 разбито на подстраницы — обходим и их
    seen = {APPENDIX_6_URL}
    for a in root_soup.find_all("a", href=True):
        href = str(a["href"])
        if "prilozhenie-n-6" in href:
            full = urljoin(BASE_URL, href)
            if full not in seen:
                seen.add(full)
                try:
                    soups.append(fetch_soup(session, full))
                except Exception:
                    pass

    rules: list[dict] = []
    rule_idx = 0

    for soup in soups:
        for table in soup.find_all("table"):
            matrix = table_to_matrix(table)
            if len(matrix) < 4:
                continue

            # Ищем колонку "Количество упражнений" в первых 3 строках шапки
            ex_count_col: int | None = None
            data_start = 2
            for r_idx in range(min(3, len(matrix))):
                for c_idx, cell in enumerate(matrix[r_idx]):
                    low = cell.lower()
                    if "упражн" in low or "кол-во" in low or "количество" in low:
                        ex_count_col = c_idx
                        data_start = max(data_start, r_idx + 1)

            for row in matrix[data_start:]:
                # Пороговые суммы баллов (обычно в правой части таблицы)
                threshold_cells = (
                    row[ex_count_col + 1 :] if ex_count_col is not None else row[2:]
                )
                nums = [
                    int(m)
                    for m in re.findall(r"\b\d{2,3}\b", " ".join(threshold_cells))
                ]
                thresholds = [n for n in nums if 100 <= n <= 500]
                if len(thresholds) < 3:
                    continue

                ex_count = 3
                if ex_count_col is not None and ex_count_col < len(row):
                    m_cnt = re.search(r"\b([345])\b", row[ex_count_col])
                    if m_cnt:
                        ex_count = int(m_cnt.group(1))
                else:
                    # Фолбэк по величине порога "Отлично": для 4 упр. обычно >= 260, для 5 >= 330
                    if max(thresholds) >= 350:
                        ex_count = 5
                    elif max(thresholds) >= 285:
                        ex_count = 4

                sorted_th = sorted(set(thresholds))
                if len(sorted_th) < 3:
                    continue

                meta_end = ex_count_col if ex_count_col is not None else 3
                label_parts = [c for c in row[:meta_end] if c]
                label_prefix = (
                    ", ".join(dict.fromkeys(label_parts)) or f"Группа {rule_idx + 1}"
                )

                rule_idx += 1
                rules.append(
                    {
                        "id": f"rule_{rule_idx}",
                        "title": f"{label_prefix} ({ex_count} упр.)",
                        "exercisesCount": ex_count,
                        "minPerExercise": 35 if ex_count == 3 else 30,
                        "satisfactory": sorted_th[0],
                        "good": sorted_th[1],
                        "excellent": sorted_th[2],
                        "level3": sorted_th[-4]
                        if len(sorted_th) >= 4
                        else sorted_th[2],
                        "level2": sorted_th[-3] if len(sorted_th) >= 5 else None,
                        "level1": sorted_th[-2] if len(sorted_th) >= 5 else None,
                        "levelHighest": sorted_th[-1] if len(sorted_th) >= 4 else None,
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
        raise ValueError(
            f"Собрано слишком мало упражнений ({len(exercises)}). "
            "Возможно, изменилась верстка sudact.ru."
        )
    if not grade_rules:
        raise ValueError("Список gradeRules пуст — файл не будет перезаписан.")

    for ex in exercises:
        if len(ex["table"]) < 5:
            raise ValueError(f"Слишком короткая таблица баллов для: {ex['name']}")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Парсер нормативов НФП-2023 (Приказ № 230)"
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Обновить принудительно, игнорируя дату редакции",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=0,
        help="Ограничить число упражнений (для быстрого теста)",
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
    for idx, (title, url) in enumerate(links, start=1):
        try:
            items = parse_exercise_page(session, title, url)
            exercises.extend(items)
            print(f"[{idx}/{len(links)}] OK: {title} (+{len(items)} табл.)")
        except Exception as err:
            print(f"[{idx}/{len(links)}] WARN ({title}): {err}", file=sys.stderr)
        time.sleep(0.4)  # Щадящая пауза между запросами

    print("Парсим Приложение № 6 (правила оценок)...")
    grade_rules = parse_grade_rules(session)
    if not grade_rules and existing and existing.get("gradeRules"):
        print(
            "WARN: Приложение № 6 не распарсилось — оставляем проверенные gradeRules из прошлого файла."
        )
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
    print(
        f"Готово! Сохранено {len(exercises)} упражнений и {len(grade_rules)} правил в {OUTPUT_FILE}"
    )


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"Критическая ошибка парсинга: {exc}", file=sys.stderr)
        sys.exit(1)
