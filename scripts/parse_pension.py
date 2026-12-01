import argparse
import json
import re
import sys
import time
from datetime import date
from pathlib import Path

import requests
from bs4 import BeautifulSoup, Tag

SOURCE_URL = "https://voensud-mo.ru/cal/pension_01.10.2020"
OUTPUT_FILE = Path("data/pension_constants.json")

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/128.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "ru-RU,ru;q=0.9",
}


def fetch_soup(url: str, retries: int = 5) -> BeautifulSoup:
    last_err: Exception | None = None
    for attempt in range(1, retries + 1):
        session = requests.Session()
        session.headers.update(HEADERS)
        try:
            resp = session.get(url, timeout=30)
            resp.raise_for_status()
            resp.encoding = "utf-8"
            return BeautifulSoup(resp.text, "lxml")
        except Exception as err:
            last_err = err
            time.sleep(2.0 * attempt)
        finally:
            session.close()
    raise RuntimeError(f"Не удалось загрузить {url}: {last_err}")


def parse_float(raw: str) -> float | None:
    cleaned = raw.strip().replace("\xa0", "").replace(" ", "").replace(",", ".")
    try:
        return float(cleaned)
    except ValueError:
        return None


def extract_effective_date(text: str) -> date | None:
    low = " ".join(text.lower().split())
    if re.search(r"\bдо\s+\d{2}\.\d{2}\.\d{2,4}", low):
        return None

    m_full = re.search(r"(\d{2})\.(\d{2})\.(\d{4}|\d{2})", low)
    if m_full:
        day, month = int(m_full.group(1)), int(m_full.group(2))
        year = int(m_full.group(3))
        if year < 100:
            year += 2000
        try:
            return date(year, month, day)
        except ValueError:
            return None

    m_year = re.search(r"(?:^|\s)(20\d{2})\s*год", low)
    if m_year:
        return date(int(m_year.group(1)), 1, 1)

    return None


def get_select(soup: BeautifulSoup, name: str) -> Tag:
    select = soup.find("select", attrs={"name": name})
    if select is None:
        raise ValueError(f"На странице не найден <select name='{name}'>")
    return select


def pick_latest_active(
    candidates: list[tuple[date, float]],
    as_of: date,
    label: str,
) -> tuple[date, float]:
    active = [(d, v) for d, v in candidates if d <= as_of]
    if not active:
        raise ValueError(f"Не найдено действующих записей на {as_of} для '{label}'")
    return max(active, key=lambda item: (item[0], item[1]))


def parse_pk_percent(soup: BeautifulSoup, as_of: date) -> tuple[date, float]:
    select = get_select(soup, "spis6")
    candidates: list[tuple[date, float]] = []

    for opt in select.find_all("option"):
        val = parse_float(str(opt.get("value", "")))
        text = opt.get_text(" ", strip=True)
        if val is None or val <= 0 or "без коэффициента" in text.lower():
            continue
        eff_date = extract_effective_date(text)
        if eff_date is None:
            continue
        pk_pct = round(val * 100.0, 2)
        if 50.0 < pk_pct <= 100.0:
            candidates.append((eff_date, pk_pct))

    return pick_latest_active(candidates, as_of, "ПК (spis6)")


def parse_pk_options(soup: BeautifulSoup) -> list[dict]:
    select = get_select(soup, "spis6")
    options: list[dict] = []
    used_ids: set[str] = set()

    for opt in select.find_all("option"):
        val = parse_float(str(opt.get("value", "")))
        label = " ".join(opt.get_text(" ", strip=True).split())
        if val is None or val <= 0 or val > 1.0 or not label:
            continue

        pk_pct = round(val * 100.0, 2)
        low = label.lower()
        eff_date = extract_effective_date(label)

        if "без коэффициента" in low:
            base_id = "no_coeff"
        elif eff_date is not None:
            base_id = f"{eff_date.isoformat()}_{pk_pct:g}"
        else:
            m_any = re.search(r"(\d{2})\.(\d{2})\.(\d{4}|\d{2})", low)
            if m_any:
                base_id = f"until_{m_any.group(3)}_{m_any.group(2)}_{m_any.group(1)}_{pk_pct:g}"
            else:
                base_id = f"pk_{pk_pct:g}"

        opt_id = base_id
        suffix = 2
        while opt_id in used_ids:
            opt_id = f"{base_id}_{suffix}"
            suffix += 1
        used_ids.add(opt_id)

        options.append(
            {
                "id": opt_id,
                "label": label,
                "percent": pk_pct,
            }
        )

    if len(options) < 5:
        raise ValueError(f"Слишком мало вариантов ПК (spis6): {len(options)}")
    return options


def parse_rrp(soup: BeautifulSoup, as_of: date) -> tuple[date, float]:
    select_inv = get_select(soup, "inv")
    candidates: list[tuple[date, float]] = []

    for opt in select_inv.find_all("option"):
        val = parse_float(str(opt.get("value", "")))
        text = opt.get_text(" ", strip=True)
        if val is None or val <= 0:
            continue
        eff_date = extract_effective_date(text)
        if eff_date is not None:
            candidates.append((eff_date, round(val, 2)))

    rrp_date, rrp_val = pick_latest_active(candidates, as_of, "РРП (inv)")

    select_war = soup.find("select", attrs={"name": "war"})
    if select_war is not None:
        war_candidates: list[tuple[date, float]] = []
        for opt in select_war.find_all("option"):
            val = parse_float(str(opt.get("value", "")))
            text = opt.get_text(" ", strip=True)
            if val is None or val <= 0:
                continue
            eff_date = extract_effective_date(text)
            if eff_date is not None:
                war_candidates.append((eff_date, round(val, 2)))

        if war_candidates:
            war_date, war_val = pick_latest_active(war_candidates, as_of, "ВБД (war)")
            if war_date == rrp_date:
                expected_war = round(rrp_val * 0.32, 2)
                if abs(expected_war - war_val) > 5.0:
                    raise ValueError(
                        f"Расхождение РРП и ВБД на {rrp_date}: "
                        f"32% от {rrp_val} = {expected_war}, но на сайте ВБД = {war_val}"
                    )

    return rrp_date, rrp_val


def parse_edk(soup: BeautifulSoup, as_of: date) -> tuple[date, float, float, float]:
    select = get_select(soup, "inv2")
    by_group: dict[int, list[tuple[date, float]]] = {1: [], 2: [], 3: []}

    for opt in select.find_all("option"):
        val = parse_float(str(opt.get("value", "")))
        text = opt.get_text(" ", strip=True)
        if val is None or val <= 0:
            continue

        eff_date = extract_effective_date(text)
        if eff_date is None:
            continue

        if re.search(r"\bIII\s*гр", text, re.IGNORECASE):
            by_group[3].append((eff_date, round(val, 2)))
        elif re.search(r"\bII\s*гр", text, re.IGNORECASE):
            by_group[2].append((eff_date, round(val, 2)))
        elif re.search(r"\bI\s*гр", text, re.IGNORECASE):
            by_group[1].append((eff_date, round(val, 2)))

    d1, g1 = pick_latest_active(by_group[1], as_of, "ЕДК I гр.")
    d2, g2 = pick_latest_active(by_group[2], as_of, "ЕДК II гр.")
    d3, g3 = pick_latest_active(by_group[3], as_of, "ЕДК III гр.")

    return max(d1, d2, d3), g1, g2, g3


def parse_war_trauma_dmo(soup: BeautifulSoup) -> float:
    select = get_select(soup, "DMOI")
    values = [
        round(v, 2)
        for opt in select.find_all("option")
        if (v := parse_float(str(opt.get("value", "")))) is not None and v > 0
    ]
    if not values:
        raise ValueError("Не найдено значение ДМО военной травмы (DMOI)")
    return max(values)


def load_existing() -> dict | None:
    if not OUTPUT_FILE.exists():
        return None
    try:
        return json.loads(OUTPUT_FILE.read_text(encoding="utf-8"))
    except Exception:
        return None


def validate_constants(
    new_data: dict,
    pk_options: list[dict],
    existing: dict | None,
    allow_decrease: bool,
) -> None:
    if not (50.0 < new_data["pk_percent"] <= 100.0):
        raise ValueError(f"Некорректный ПК: {new_data['pk_percent']}")
    if new_data["rrp"] < 5000.0:
        raise ValueError(f"Подозрительно низкий РРП: {new_data['rrp']}")
    if not (
        new_data["edk_group1"] > new_data["edk_group2"] > new_data["edk_group3"] > 0
    ):
        raise ValueError("Нарушен порядок сумм ЕДК (I > II > III > 0)")
    if new_data["war_trauma_dmo"] < 1000.0:
        raise ValueError(f"Подозрительное ДМО травмы: {new_data['war_trauma_dmo']}")
    if len(pk_options) < 5:
        raise ValueError("Пустой или неполный список pk_options")

    if existing and not allow_decrease:
        for key in (
            "pk_percent",
            "rrp",
            "edk_group1",
            "edk_group2",
            "edk_group3",
            "war_trauma_dmo",
        ):
            old_val = existing.get(key)
            if isinstance(old_val, (int, float)) and new_data[key] < float(old_val):
                raise RuntimeError(
                    f"Защита от регрессии: поле '{key}' уменьшилось "
                    f"({old_val} -> {new_data[key]}). Файл не перезаписан."
                )


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Парсер актуальных констант военной пенсии (ПК, РРП, ЕДК, pk_options)"
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Перезаписать файл, даже если значения не изменились",
    )
    parser.add_argument(
        "--allow-decrease",
        action="store_true",
        help="Разрешить уменьшение числовых констант",
    )
    args = parser.parse_args()

    today = date.today()
    print(f"Загружаем {SOURCE_URL} (расчётная дата: {today.isoformat()})...")
    soup = fetch_soup(SOURCE_URL)

    pk_date, pk_percent = parse_pk_percent(soup, today)
    pk_options = parse_pk_options(soup)
    rrp_date, rrp = parse_rrp(soup, today)
    edk_date, edk1, edk2, edk3 = parse_edk(soup, today)
    war_trauma_dmo = parse_war_trauma_dmo(soup)

    effective_date = max(pk_date, rrp_date, edk_date).isoformat()
    existing = load_existing()

    numeric_fields = {
        "pk_percent": pk_percent,
        "rrp": rrp,
        "edk_group1": edk1,
        "edk_group2": edk2,
        "edk_group3": edk3,
        "war_trauma_dmo": war_trauma_dmo,
    }

    validate_constants(
        numeric_fields,
        pk_options,
        existing,
        allow_decrease=args.allow_decrease,
    )

    values_changed = (
        existing is None
        or any(existing.get(k) != v for k, v in numeric_fields.items())
        or existing.get("pk_options") != pk_options
    )

    if not values_changed and not args.force:
        print(
            f"Константы актуальны (ПК={pk_percent}%, РРП={rrp}, "
            f"вариантов ПК: {len(pk_options)}, ред. {effective_date}). Обновление не требуется."
        )
        return

    updated_at = effective_date
    if existing and values_changed and existing.get("updated_at") == effective_date:
        updated_at = today.isoformat()

    payload = {
        "updated_at": updated_at,
        **numeric_fields,
        "pk_options": pk_options,
    }

    OUTPUT_FILE.parent.mkdir(parents=True, exist_ok=True)
    OUTPUT_FILE.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print(
        f"Сохранено в {OUTPUT_FILE}: ПК={pk_percent}%, РРП={rrp}, "
        f"вариантов ПК={len(pk_options)}, updated_at={updated_at}"
    )


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"Ошибка парсинга пенсионных констант: {exc}", file=sys.stderr)
        sys.exit(1)
