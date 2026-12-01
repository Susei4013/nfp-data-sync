import argparse
import json
import re
import sys
import time
from datetime import date
from pathlib import Path

import requests
from bs4 import BeautifulSoup

CONTRIBUTION_SOURCES = [
    (
        "rosvoenipoteka.ru",
        "https://www.rosvoenipoteka.ru/rp/lichnaya_informaciya/ejegodnie_vznosi",
    ),
    (
        "povoenke.ru",
        "https://povoenke.ru/kalkulyator-nakopleniy-nis/",
    ),
    (
        "voenschet.ru",
        "https://voenschet.ru/calculators/calculator-nis",
    ),
]

YIELD_SOURCES = [
    (
        "legiskrd.ru",
        "https://legiskrd.ru/nis/kalkulyator",
    ),
]

OUTPUT_FILE = Path("data/nis_constants.json")

BASE_HISTORY: dict[str, float] = {
    "2005": 37000.0,
    "2006": 40600.0,
    "2007": 82800.0,
    "2008": 89900.0,
    "2009": 168000.0,
    "2010": 175600.0,
    "2011": 189800.0,
    "2012": 205200.0,
    "2013": 222000.0,
    "2014": 233100.0,
    "2015": 245880.0,
    "2016": 245880.0,
    "2017": 260141.0,
    "2018": 268465.6,
    "2019": 280009.7,
    "2020": 288410.0,
    "2021": 299081.2,
    "2022": 311044.5,
    "2023": 349614.0,
    "2024": 367444.3,
    "2025": 395370.1,
    "2026": 411184.9,
}

# Официальная годовая доходность инвестирования накоплений НИС (% годовых)
BASE_HISTORICAL_YIELDS: dict[str, float] = {
    "2010": 9.50,
    "2011": 5.04,
    "2012": 9.03,
    "2013": 8.84,
    "2014": 7.87,
    "2015": 12.72,
    "2016": 12.92,
    "2017": 9.35,
    "2018": 8.02,
    "2019": 9.76,
    "2020": 7.40,
    "2021": 4.34,
    "2022": 5.26,
    "2023": 8.69,
    "2024": 13.01,
    "2025": 23.36,
}

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/128.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "ru-RU,ru;q=0.9",
}


def fetch_soup(url: str, retries: int = 3) -> BeautifulSoup:
    last_err: Exception | None = None
    for attempt in range(1, retries + 1):
        session = requests.Session()
        session.headers.update(HEADERS)
        try:
            resp = session.get(url, timeout=25)
            resp.raise_for_status()
            resp.encoding = resp.apparent_encoding or "utf-8"
            return BeautifulSoup(resp.text, "lxml")
        except Exception as err:
            last_err = err
            time.sleep(1.5 * attempt)
        finally:
            session.close()
    raise RuntimeError(f"Ошибка загрузки {url}: {last_err}")


def parse_amount(raw: str) -> float | None:
    cleaned = (
        raw.replace("\xa0", "").replace("\u202f", "").replace(" ", "").replace(",", ".")
    )
    match = re.search(r"\d+(?:\.\d{1,2})?", cleaned)
    if not match:
        return None
    try:
        val = round(float(match.group(0)), 2)
    except ValueError:
        return None
    return val if 35000.0 <= val <= 5000000.0 else None


def parse_percent(raw: str) -> float | None:
    cleaned = (
        raw.replace("\xa0", "").replace("\u202f", "").replace(" ", "").replace(",", ".")
    )
    match = re.search(r"-?\d+(?:\.\d{1,2})?", cleaned)
    if not match:
        return None
    try:
        val = round(float(match.group(0)), 2)
    except ValueError:
        return None
    return val if 0.0 <= val <= 50.0 else None


def extract_contributions_from_soup(
    soup: BeautifulSoup,
    max_allowed_year: int,
) -> dict[str, float]:
    best_table_data: dict[str, float] = {}

    for table in soup.find_all("table"):
        if table.find("table") is not None:
            continue

        found: dict[str, float] = {}
        for tr in table.find_all("tr"):
            cells = [
                " ".join(td.get_text(" ", strip=True).split())
                for td in tr.find_all(["td", "th"])
            ]
            if len(cells) < 2:
                continue

            row_text_low = " ".join(cells).lower()
            if any(
                w in row_text_low
                for w in ("проект", "план", "прогноз", "январ", "феврал", "март")
            ):
                continue

            year_match = re.fullmatch(r"(20\d{2})(?:\s*г\.?|\s*год)?", cells[0].lower())
            if not year_match:
                continue

            year = int(year_match.group(1))
            if not (2005 <= year <= max_allowed_year):
                continue

            amount = parse_amount(cells[1])
            if amount is not None:
                found[str(year)] = amount

        if len(found) > len(best_table_data):
            best_table_data = found

    return best_table_data


def extract_yields_from_soup(
    soup: BeautifulSoup,
    max_completed_year: int,
) -> dict[str, float]:
    best_table_data: dict[str, float] = {}

    for table in soup.find_all("table"):
        if table.find("table") is not None:
            continue

        table_text_low = table.get_text(" ", strip=True).lower()
        is_yield_table = "доходн" in table_text_low or "%" in table_text_low
        if not is_yield_table:
            continue

        found: dict[str, float] = {}
        for tr in table.find_all("tr"):
            cells = [
                " ".join(td.get_text(" ", strip=True).split())
                for td in tr.find_all(["td", "th"])
            ]
            if len(cells) < 2:
                continue

            row_text_low = " ".join(cells).lower()
            if any(w in row_text_low for w in ("прогноз", "план", "оценка", "квартал")):
                continue

            year_match = re.fullmatch(r"(20\d{2})(?:\s*г\.?|\s*год)?", cells[0].lower())
            if not year_match:
                continue

            year = int(year_match.group(1))
            if not (2006 <= year <= max_completed_year):
                continue

            if "%" not in cells[1] and "доходн" not in table_text_low:
                continue

            pct = parse_percent(cells[1])
            if pct is not None:
                found[str(year)] = pct

        if len(found) > len(best_table_data):
            best_table_data = found

    return best_table_data


def load_existing() -> dict | None:
    if not OUTPUT_FILE.exists():
        return None
    try:
        return json.loads(OUTPUT_FILE.read_text(encoding="utf-8"))
    except Exception:
        return None


def validate_data(
    contributions: dict[str, float],
    historical_yields: dict[str, float],
    existing: dict | None,
    allow_decrease: bool,
) -> None:
    if len(contributions) < 20:
        raise ValueError(
            f"Слишком мало лет в таблице взносов НИС: {len(contributions)}"
        )
    if len(historical_yields) < 10:
        raise ValueError(
            f"Слишком мало лет в таблице доходности НИС: {len(historical_yields)}"
        )

    years = sorted(int(y) for y in contributions)
    if years[0] > 2005:
        raise ValueError(
            f"Отсутствует базовая история взносов с 2005 года (минимум {years[0]})"
        )

    for y_str, val in contributions.items():
        if val < 35000.0:
            raise ValueError(f"Подозрительный взнос за {y_str}: {val}")

    for y_str, val in historical_yields.items():
        if not (0.0 <= val <= 50.0):
            raise ValueError(f"Подозрительная доходность за {y_str}: {val}%")

    if existing and not allow_decrease:
        old_contrib = existing.get("contributions", {})
        if isinstance(old_contrib, dict):
            for y_str, old_val in old_contrib.items():
                if y_str not in contributions:
                    raise RuntimeError(
                        f"Защита от регрессии: пропал год взноса {y_str}."
                    )
                if isinstance(old_val, (int, float)) and contributions[y_str] < float(
                    old_val
                ):
                    raise RuntimeError(
                        f"Защита от регрессии: взнос за {y_str} уменьшился "
                        f"({old_val} -> {contributions[y_str]})."
                    )

        old_yields = existing.get("historical_yields", {})
        if isinstance(old_yields, dict):
            for y_str in old_yields:
                if y_str not in historical_yields:
                    raise RuntimeError(
                        f"Защита от регрессии: пропал год доходности {y_str}."
                    )


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Парсер взносов и исторической доходности НИС"
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Перезаписать JSON, даже если данные не изменились",
    )
    parser.add_argument(
        "--allow-decrease",
        action="store_true",
        help="Разрешить уменьшение ранее сохранённых сумм взносов",
    )
    args = parser.parse_args()

    today = date.today()
    max_allowed_year = today.year + 1 if today.month == 12 else today.year
    max_completed_yield_year = today.year - 1

    # 1. Парсинг ежегодных взносов
    parsed_contrib: dict[str, float] = {}
    used_source = ""
    errors: list[str] = []

    for name, url in CONTRIBUTION_SOURCES:
        try:
            print(f"Пробуем источник взносов {name}: {url}")
            soup = fetch_soup(url)
            candidate = extract_contributions_from_soup(soup, max_allowed_year)
            if len(candidate) >= 5:
                parsed_contrib = candidate
                used_source = name
                print(f"Успешно извлечено {len(candidate)} лет взносов с {name}")
                break
            errors.append(f"{name}: найдено слишком мало строк ({len(candidate)})")
        except Exception as err:
            errors.append(f"{name}: {err}")

    if not parsed_contrib:
        raise RuntimeError(
            "Ни один источник не вернул таблицу взносов НИС:\n- " + "\n- ".join(errors)
        )

    # 2. Парсинг фактической доходности по завершённым годам
    parsed_yields: dict[str, float] = {}
    for name, url in YIELD_SOURCES:
        try:
            print(f"Пробуем источник доходности {name}: {url}")
            soup = fetch_soup(url)
            candidate = extract_yields_from_soup(soup, max_completed_yield_year)
            if len(candidate) >= 5:
                parsed_yields = candidate
                print(f"Успешно извлечено {len(candidate)} лет доходности с {name}")
                break
            print(
                f"Предупреждение: {name} вернул мало строк доходности ({len(candidate)})"
            )
        except Exception as err:
            print(f"Предупреждение: не удалось загрузить доходность с {name}: {err}")

    existing = load_existing()

    # Слияние взносов
    merged_contrib: dict[str, float] = dict(BASE_HISTORY)
    if existing and isinstance(existing.get("contributions"), dict):
        for k, v in existing["contributions"].items():
            if isinstance(v, (int, float)):
                merged_contrib[str(k)] = round(float(v), 2)

    for y_str, val in parsed_contrib.items():
        if int(y_str) >= 2024 or y_str not in merged_contrib:
            merged_contrib[y_str] = val

    # Слияние доходностей (архив до 2024 фиксируем, свежие годы >= 2024 обновляем)
    merged_yields: dict[str, float] = dict(BASE_HISTORICAL_YIELDS)
    if existing and isinstance(existing.get("historical_yields"), dict):
        for k, v in existing["historical_yields"].items():
            if isinstance(v, (int, float)):
                merged_yields[str(k)] = round(float(v), 2)

    for y_str, val in parsed_yields.items():
        if int(y_str) >= 2024 or y_str not in merged_yields:
            merged_yields[y_str] = val

    sorted_contrib = {
        str(y): merged_contrib[str(y)] for y in sorted(int(k) for k in merged_contrib)
    }
    sorted_yields = {
        str(y): merged_yields[str(y)] for y in sorted(int(k) for k in merged_yields)
    }

    validate_data(
        sorted_contrib,
        sorted_yields,
        existing,
        allow_decrease=args.allow_decrease,
    )

    changed = (
        existing is None
        or existing.get("contributions") != sorted_contrib
        or existing.get("historical_yields") != sorted_yields
    )

    if not changed and not args.force:
        latest_c = max(sorted_contrib, key=int)
        latest_y = max(sorted_yields, key=int)
        print(
            f"Данные НИС актуальны (взносы по {latest_c} г., доходность по {latest_y} г.: "
            f"{sorted_yields[latest_y]}%). Обновление не требуется."
        )
        return

    payload = {
        "updated_at": today.isoformat(),
        "source": used_source,
        "default_indexation_percent": 4.0,
        "default_investment_yield_percent": 7.0,
        "contributions": sorted_contrib,
        "historical_yields": sorted_yields,
    }

    OUTPUT_FILE.parent.mkdir(parents=True, exist_ok=True)
    OUTPUT_FILE.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    latest_c = max(sorted_contrib, key=int)
    latest_y = max(sorted_yields, key=int)
    print(
        f"Сохранено в {OUTPUT_FILE}: взносы по {latest_c} г. ({sorted_contrib[latest_c]} ₽), "
        f"доходность по {latest_y} г. ({sorted_yields[latest_y]}%)"
    )


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"Ошибка парсинга НИС: {exc}", file=sys.stderr)
        sys.exit(1)
