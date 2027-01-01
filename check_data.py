"""Check the Lagomy master sheet against the dataset's own rules.

How to run it:

1. In Google Sheets, open lagomy_uk_supplement_tracker and download it,
   either:
   - the whole sheet as one file: File > Download > Microsoft Excel
     (.xlsx), or
   - each tab as CSV: open the tab and choose File > Download >
     Comma-separated values, for Products, Ingredients,
     Product_Ingredients, Product_Warnings, Product_Claims, Brands and
     Categories. Google's file names, like
     "lagomy_uk_supplement_tracker - Products.csv", work as they are.
2. Put the download in sheet_export/ in this repo, which .gitignore keeps
   out of git. Use one or the other: a folder holding both CSVs and an
   .xlsx is refused, so the script never checks an old copy by mistake.
3. Run:  uv run python check_data.py sheet_export
   or name the file:  uv run python check_data.py sheet_export/<name>.xlsx
   The CSV route also works with plain  python check_data.py sheet_export,
   because it needs nothing beyond Python. Only the .xlsx route needs
   openpyxl, which uv installs with the project.

What it reports, with the sheet's own row numbers (row 2 is the first row
under the headers):

- ERROR: breaks one of the dataset's rules, such as a name that isn't an
  active canonical name, a unit that isn't allowed, a barcode whose check
  digit is wrong, or a row pointing at a retired ingredient. The script
  exits with status 1 if there are any.
- WARNING: worth checking against the label or the sheet, but may be right
  as it is (labels sometimes round % NRV their own way). Never changes the
  exit status.
- INFO: a list to read, not a problem, such as every blank amount (the
  app shows "not stated on label") or an ingredient that appears twice in
  one product. Never changes the exit status.

The script only reads the download: it changes nothing and uploads
nothing.
"""

import argparse
import csv
import re
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date, datetime, time
from pathlib import Path

TABS = ["Products", "Ingredients", "Product_Ingredients", "Product_Warnings", "Product_Claims", "Brands", "Categories"]
REQUIRED_TABS = ["Products", "Ingredients", "Product_Ingredients"]

# Dropdown values, as set in the sheet. The sheet's own dropdowns also
# contain a few leftover header words ("form", "per", "daily_dose_source"),
# which are deliberately not valid here.
PER_VALUES = {"per capsule", "per serving", "per tablet", "per spray"}
FORMS = {"capsule", "liquid", "other", "tablet", "gummy"}
DATA_SOURCES = {"brand_website", "label_photo", "retailer", "TBC"}
BARCODE_SOURCES = {"retailer_instore", "label_photo", "TBC"}
DAILY_DOSE_SOURCES = {"label_photo", "brand_website", "retailer_instore", "TBC"}
STATUSES = {"current", "delisted", "unknown"}
INGREDIENT_TYPES = {"vitamin", "mineral", "botanical", "amino acid", "fatty acid", "probiotic", "enzyme", "other"}
WARNING_TYPES = {"allergen", "interaction", "upper_limit", "population", "contains_caution", "storage", "other"}
HEADER_LEFTOVERS = {"form", "per", "daily_dose_source"}

# Ingredient types that have no NRV, so a % NRV on them can't be right.
NO_NRV_TYPES = {"botanical", "amino acid", "fatty acid", "probiotic", "enzyme"}

# Two characters look like "µ": the micro sign (U+00B5) and the Greek
# letter mu (U+03BC). They don't match each other. The dataset uses the
# micro sign, so µg is right and μg is an error.
MICRO_SIGN = "µ"
GREEK_MU = "μ"

# Units. Weights are fine (g is converted to mg for totals). Counts and
# volumes are real label values, but they can't be added to weights.
WEIGHT_UNITS = {"mg", MICRO_SIGN + "g", "g"}
NON_WEIGHT_UNITS = {"billion CFU", "ml"}
MICROGRAM_MISSPELLINGS = {"mcg", "ug", "mcgs", GREEK_MU + "g"}

# Nutrient reference values for adults, from Regulation (EU) No 1169/2011,
# Annex XIII Part A (retained in Great Britain). Used only to sanity-check
# a row's % NRV against its amount; nothing here is written to the data.
NRV = {
    "vitamin a": (800, "µg"),
    "vitamin d": (5, "µg"),
    "vitamin e": (12, "mg"),
    "vitamin k": (75, "µg"),
    "vitamin c": (80, "mg"),
    "thiamin": (1.1, "mg"),
    "riboflavin": (1.4, "mg"),
    "niacin": (16, "mg"),
    "vitamin b6": (1.4, "mg"),
    "folic acid": (200, "µg"),
    "vitamin b12": (2.5, "µg"),
    "biotin": (50, "µg"),
    "pantothenic acid": (6, "mg"),
    "potassium": (2000, "mg"),
    "chloride": (800, "mg"),
    "calcium": (800, "mg"),
    "phosphorus": (700, "mg"),
    "magnesium": (375, "mg"),
    "iron": (14, "mg"),
    "zinc": (10, "mg"),
    "copper": (1, "mg"),
    "manganese": (2, "mg"),
    "fluoride": (3.5, "mg"),
    "selenium": (55, "µg"),
    "chromium": (40, "µg"),
    "molybdenum": (50, "µg"),
    "iodine": (150, "µg"),
}
# Everyday names that mean the same nutrient. Matching is exact on these
# names only (never by substring), so an ingredient that matches nothing
# is simply not checked rather than checked against the wrong NRV.
NRV_NAMES = {
    **{name: name for name in NRV},
    "vitamin d2": "vitamin d", "vitamin d3": "vitamin d",
    "vitamin k1": "vitamin k", "vitamin k2": "vitamin k",
    "thiamine": "thiamin", "vitamin b1": "thiamin",
    "vitamin b2": "riboflavin",
    "vitamin b3": "niacin",
    "folate": "folic acid", "folacin": "folic acid", "vitamin b9": "folic acid",
    "vitamin b7": "biotin",
    "vitamin b5": "pantothenic acid",
}
TO_MICROGRAMS = {"g": 1_000_000, "mg": 1000, MICRO_SIGN + "g": 1}

PLAIN_NUMBER = re.compile(r"^\d+(\.\d+)?$")
PCT_NRV = re.compile(r"^[<>]?\d+(\.\d+)?%$")
CAS = re.compile(r"^(\d{2,7})-(\d{2})-(\d)$")
UNII = re.compile(r"^[A-Z0-9]{10}$")
PRICE = re.compile(r"^£\d+(\.\d{2})?$")
STATUTORY_LINE = re.compile(r"should not be used as a substitute for a varied", re.I)
NULL_WORDS = {"", "NULL", "TBC"}


@dataclass
class Finding:
    tab: str
    row: int | None  # the sheet's row number; None for whole-tab findings
    level: str  # "error", "warning" or "info"
    message: str


LEVELS = ["error", "warning", "info"]


class Report:
    """Findings at three levels. Only errors change the exit status."""

    def __init__(self):
        self.findings: list[Finding] = []

    def error(self, tab, row, message):
        self.findings.append(Finding(tab, row, "error", message))

    def warning(self, tab, row, message):
        self.findings.append(Finding(tab, row, "warning", message))

    def info(self, tab, row, message):
        self.findings.append(Finding(tab, row, "info", message))

    def at(self, level):
        return [f for f in self.findings if f.level == level]

    @property
    def errors(self):
        return self.at("error")

    @property
    def warnings(self):
        return self.at("warning")

    @property
    def infos(self):
        return self.at("info")


# Reading the files ----------------------------------------------------------


def find_tab_file(folder: Path, tab: str) -> Path | None:
    """Find a tab's CSV: "Products.csv", or Google's "<title> - Products.csv"."""
    exact = folder / f"{tab}.csv"
    if exact.exists():
        return exact
    matches = sorted(folder.glob(f"* - {tab}.csv"))
    return matches[0] if matches else None


def read_tab(path: Path) -> list[tuple[int, dict]]:
    """Rows as (sheet row number, {column: value}), skipping fully blank rows."""
    with path.open(newline="", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        rows = []
        for i, row in enumerate(reader, start=2):
            clean = {(k or "").strip(): (v if v is not None else "") for k, v in row.items() if k is not None}
            if any(value.strip() for value in clean.values()):
                rows.append((i, clean))
        return rows


# Cells that must hold text, so a number there is a mistake: a barcode stored
# as a number loses its leading zeros. Only an .xlsx file can show this; in a
# CSV the number has already been turned into text. The .xlsx reader records
# such cells under this key as (tab, row, column).
NUMBER_CELLS = "number cells"
TEXT_ONLY_COLUMNS = {"barcode_ean"}


class SheetError(Exception):
    """The input can't be read, so there's nothing to check."""


def number_text(number) -> str:
    """A number as the sheet shows it: 25.0 as 25, never 0.30000000000000004."""
    if isinstance(number, float) and number.is_integer():
        return str(int(number))
    return str(number) if isinstance(number, int) else f"{number:.15g}"


def cell_text(cell) -> str:
    """An .xlsx cell as text, matching what Google's CSV download gives."""
    v = cell.value
    if v is None:
        return ""
    if isinstance(v, str):
        return v
    if isinstance(v, bool):
        return "TRUE" if v else "FALSE"
    if isinstance(v, datetime):
        return v.date().isoformat() if v.time() == time(0) else v.isoformat(sep=" ")
    if isinstance(v, (date, time)):
        return v.isoformat()
    if isinstance(v, (int, float)):
        style = cell.number_format or ""
        if "%" in style:
            return number_text(v * 100) + "%"
        if "£" in style:
            return f"£{v:.2f}"
        return number_text(v)
    return str(v)


def read_xlsx(path: Path) -> tuple[dict, list[str]]:
    """Every tab of a Microsoft Excel download of the whole sheet. Tabs not
    listed in TABS (such as README) are ignored."""
    try:
        import openpyxl
    except ImportError:
        raise SheetError("Reading an .xlsx file needs openpyxl. Run it with: uv run python check_data.py ...") from None
    try:
        workbook = openpyxl.load_workbook(path, data_only=True)
    except Exception as e:  # a corrupt or non-Excel file
        raise SheetError(f"Can't open {path} as an Excel file ({e}).") from None

    data, missing, numbers = {}, [], set()
    for tab in TABS:
        if tab not in workbook.sheetnames:
            missing.append(tab)
            continue
        cells = workbook[tab].iter_rows()
        header = [str(c.value).strip() if c.value is not None else "" for c in next(cells, ())]
        rows = []
        for number, row in enumerate(cells, start=2):
            clean = {}
            for column, cell in zip(header, row):
                if not column:
                    continue
                clean[column] = cell_text(cell)
                if column in TEXT_ONLY_COLUMNS and isinstance(cell.value, (int, float)):
                    numbers.add((tab, number, column))
            clean.update({column: "" for column in header if column and column not in clean})
            if any(text.strip() for text in clean.values()):
                rows.append((number, clean))
        data[tab] = rows
    if numbers:
        data[NUMBER_CELLS] = numbers
    return data, missing


def read_csv_folder(folder: Path) -> tuple[dict, list[str]]:
    data, missing = {}, []
    for tab in TABS:
        path = find_tab_file(folder, tab)
        if path is None:
            missing.append(tab)
        else:
            data[tab] = read_tab(path)
    return data, missing


def excel_files(folder: Path) -> list[Path]:
    # Excel's own "~$name.xlsx" lock files aren't downloads.
    return sorted(p for p in folder.glob("*.xlsx") if not p.name.startswith("~$"))


def load(path: Path) -> tuple[dict, list[str]]:
    """Read the sheet from a folder of per-tab CSVs, a folder holding one
    .xlsx download, or an .xlsx file. Returns (data, missing tabs)."""
    if path.is_file():
        if path.suffix.lower() != ".xlsx":
            raise SheetError(f"{path} isn't an .xlsx file. Give an .xlsx file, or the folder holding the CSV files.")
        return read_xlsx(path)
    if not path.is_dir():
        raise SheetError(f"{path} doesn't exist.")
    has_csv = any(find_tab_file(path, tab) for tab in TABS)
    workbooks = excel_files(path)
    if has_csv and workbooks:
        raise SheetError(f"{path} holds both CSV files and an .xlsx file. Name the .xlsx file to check it, or move one set out.")
    if len(workbooks) > 1:
        names = ", ".join(p.name for p in workbooks)
        raise SheetError(f"{path} holds more than one .xlsx file ({names}). Name the one to check.")
    if workbooks:
        return read_xlsx(workbooks[0])
    return read_csv_folder(path)


# Small helpers --------------------------------------------------------------


def value(row: dict, column: str) -> str:
    return (row.get(column) or "").strip()


def columns_of(rows) -> set[str]:
    return {column for _, row in rows for column in row}


def normalise(name: str) -> str:
    return " ".join(name.lower().replace("-", " ").split())


# Free-text columns, where a stray space doesn't break anything.
FREE_TEXT = {"notes", "warning_text", "claim_text", "source", "synonyms", "url_source", "product_name", "website", "country"}


def check_spaces(report, tab, number, row):
    """A space at the start or end of an ID, name or dropdown value stops it
    matching, even though it looks identical in the sheet."""
    for column, raw in row.items():
        if column not in FREE_TEXT and raw and raw != raw.strip():
            report.error(tab, number, f"{column} {raw!r} has a space at the start or end, so it won't match.")


def check_ids(report, tab, rows, column, prefix):
    """IDs look like P001 and are unique. Returns {id: row number}."""
    pattern = re.compile(rf"^{prefix}\d{{3,}}$")
    seen = {}
    for number, row in rows:
        ident = value(row, column)
        if not ident:
            report.error(tab, number, f"{column} is blank.")
        elif not pattern.match(ident):
            report.error(tab, number, f"{column} {ident!r} isn't in the {prefix}001 format.")
        elif ident in seen:
            report.error(tab, number, f"{column} {ident} is used twice (also row {seen[ident]}).")
        else:
            seen[ident] = number
    return seen


def next_id(ids, prefix):
    numbers = [int(i[len(prefix):]) for i in ids if re.match(rf"^{prefix}\d+$", i)]
    return f"{prefix}{(max(numbers) + 1 if numbers else 1):03d}"


def is_iso_date(text: str) -> bool:
    try:
        date.fromisoformat(text)
        return len(text) == 10
    except ValueError:
        return False


def gs1_check_digit_ok(digits: str) -> bool:
    """GS1 check digit (EAN-8, UPC-A, EAN-13, GTIN-14)."""
    body, check = digits[:-1], int(digits[-1])
    total = sum(int(d) * (3 if i % 2 == 0 else 1) for i, d in enumerate(reversed(body)))
    return (10 - total % 10) % 10 == check


def cas_check_digit_ok(cas: str) -> bool:
    match = CAS.match(cas)
    digits = (match.group(1) + match.group(2))[::-1]
    return sum((i + 1) * int(d) for i, d in enumerate(digits)) % 10 == int(match.group(3))


# The checks, tab by tab -----------------------------------------------------


def check_brands(report, rows):
    ids = check_ids(report, "Brands", rows, "brand_id", "B")
    names = Counter(value(r, "brand_name").lower() for _, r in rows if value(r, "brand_name"))
    for number, row in rows:
        check_spaces(report, "Brands", number, row)
        name = value(row, "brand_name")
        if not name:
            report.error("Brands", number, "brand_name is blank.")
        elif names[name.lower()] > 1:
            report.error("Brands", number, f"brand_name {name!r} appears more than once.")
    return ids, {value(r, "brand_name") for _, r in rows if value(r, "brand_name")}


@dataclass
class Dictionary:
    """What the Ingredients tab says, for checking the other tabs against it."""

    active: dict  # canonical_name -> row, for active entries only
    retired_names: dict  # canonical_name -> ingredient_id, for retired names no active entry uses
    retired_ids: set
    nutrients: set  # every nutrient value on the tab, apart from TBC


def is_retired(row: dict) -> bool:
    return value(row, "status") == "retired"


def check_ingredients(report, rows) -> tuple[dict, Dictionary]:
    tab = "Ingredients"
    ids = check_ids(report, tab, rows, "ingredient_id", "I")
    has_nutrient = "nutrient" in columns_of(rows)
    if rows and not has_nutrient:
        report.error(tab, None, "there's no nutrient column, so forms can't be grouped into totals.")

    active = {}
    by_lower = {}  # lower-case canonical name -> ingredient_id, active entries only
    retired = []
    unii_seen = {}
    for number, row in rows:
        check_spaces(report, tab, number, row)
        ident, name = value(row, "ingredient_id"), value(row, "canonical_name")
        status = value(row, "status")
        if status not in ("", "retired"):
            report.error(tab, number, f"status {status!r} should be blank (active) or 'retired'.")
        if not name:
            report.error(tab, number, "canonical_name is blank.")
        if is_retired(row):
            # Kept only so its ID is never reused: nothing else about it matters.
            if name:
                retired.append((name, ident))
            continue
        if name and name.lower() in by_lower:
            report.error(tab, number, f"canonical_name {name!r} is already used by {by_lower[name.lower()]}.")
        elif name:
            active[name] = row
            by_lower[name.lower()] = ident

        if has_nutrient:
            nutrient = value(row, "nutrient")
            if not nutrient:
                report.error(tab, number, "nutrient is blank. Say which nutrient this counts towards, or TBC if it isn't decided.")
            elif nutrient == "TBC":
                report.warning(tab, number, f"nutrient is TBC for {name!r}.")

        kind = value(row, "type")
        if kind and kind not in INGREDIENT_TYPES:
            report.error(tab, number, f"type {kind!r} isn't one of the dropdown values.")
        elif not kind:
            report.warning(tab, number, "type is blank.")

        synonyms = value(row, "synonyms")
        if ", " in synonyms:
            report.warning(tab, number, "synonyms contain a comma: separate synonyms with ; (semicolons).")

        notes = value(row, "notes")
        cas = value(row, "cas_number")
        if cas not in NULL_WORDS:
            if not CAS.match(cas):
                report.error(tab, number, f"cas_number {cas!r} isn't in the 1234-56-7 format.")
            elif not cas_check_digit_ok(cas):
                report.error(tab, number, f"cas_number {cas} has the wrong check digit. Check it against PubChem.")
        unii = value(row, "unii")
        if unii not in NULL_WORDS:
            if not UNII.match(unii):
                report.error(tab, number, f"unii {unii!r} isn't 10 capital letters and digits.")
            elif unii in unii_seen:
                other = unii_seen[unii]
                report.warning(tab, number, f"unii {unii} is also on {other}. If they're the same substance, they're a duplicate pair.")
            else:
                unii_seen[unii] = ident
        if (cas == "NULL" or unii == "NULL") and not notes:
            report.warning(tab, number, "cas_number or unii is NULL with no reason in notes.")

    # A synonym that is another active ingredient's canonical name makes lookups ambiguous.
    for number, row in rows:
        if is_retired(row):
            continue
        for synonym in [s.strip() for s in value(row, "synonyms").split(";") if s.strip()]:
            owner = by_lower.get(synonym.lower())
            if owner and owner != value(row, "ingredient_id"):
                report.warning(tab, number, f"synonym {synonym!r} is the canonical name of {owner}.")

    dictionary = Dictionary(
        active=active,
        retired_names={name: ident for name, ident in retired if name not in active},
        retired_ids={value(r, "ingredient_id") for _, r in rows if is_retired(r)},
        nutrients={value(r, "nutrient") for _, r in rows if value(r, "nutrient") not in ("", "TBC")},
    )
    return ids, dictionary


def name_problem(name: str, dictionary: Dictionary) -> str | None:
    """Why an ingredient name isn't an active canonical name, or None if it is."""
    if name in dictionary.active:
        return None
    if name in dictionary.retired_names:
        return (
            f"{name!r} is retired ingredient {dictionary.retired_names[name]}, kept only so its ID isn't reused. "
            "Use the active entry for this ingredient."
        )
    for canonical in dictionary.active:
        if canonical.lower() == name.lower():
            return f"{name!r} differs only in capitals from the dictionary's {canonical!r}."
    for canonical, row in dictionary.active.items():
        if name.lower() in (s.strip().lower() for s in value(row, "synonyms").split(";")):
            return f"{name!r} is a synonym. Use the canonical name {canonical!r}."
    return f"{name!r} isn't a canonical_name on the Ingredients tab."


def check_retired_ids(report, tab, rows, dictionary):
    """Tabs that carry an ingredient_id column must not point at a retired entry."""
    for number, row in rows:
        ident = value(row, "ingredient_id")
        if ident in dictionary.retired_ids:
            report.error(tab, number, f"ingredient_id {ident} is a retired ingredient. Use the active entry for this ingredient.")


def use_servings_column(report, rows):
    """The sheet's units_per_day is being renamed servings_per_day (it counts
    servings, not tablets). Accept either, and check it as servings_per_day."""
    columns = columns_of(rows)
    if "units_per_day" not in columns:
        return
    if "servings_per_day" in columns:
        report.warning("Products", None, "has both units_per_day and servings_per_day columns. Only servings_per_day is checked; delete the other.")
    else:
        report.info("Products", None, "the servings column is still called units_per_day. It's checked here as servings_per_day.")
        for _, row in rows:
            row["servings_per_day"] = row.pop("units_per_day", "")


WHOLE_NUMBER = re.compile(r"^[1-9]\d*$")


def check_servings(report, tab, number, row):
    servings, most = value(row, "servings_per_day"), value(row, "servings_per_day_max")
    source = value(row, "daily_dose_source")
    if servings and not WHOLE_NUMBER.match(servings):
        report.error(tab, number, f"servings_per_day {servings!r} isn't a whole number.")
    if servings and not source:
        report.warning(tab, number, "servings_per_day is filled in but daily_dose_source is blank.")
    if source and not servings:
        report.warning(tab, number, "daily_dose_source is filled in but servings_per_day is blank.")
    if most:
        if not WHOLE_NUMBER.match(most):
            report.error(tab, number, f"servings_per_day_max {most!r} isn't a whole number.")
        elif not servings:
            report.error(tab, number, "servings_per_day_max is filled in but servings_per_day is blank. Put the lower number of the label's range in servings_per_day.")
        elif WHOLE_NUMBER.match(servings) and int(most) < int(servings):
            report.error(tab, number, f"servings_per_day_max {most} is lower than servings_per_day {servings}.")


def check_products(report, rows, brand_names, categories, number_cells=frozenset()):
    tab = "Products"
    reserved = 0
    filled = []
    for number, row in rows:
        others = [v for k, v in row.items() if k != "product_id" and v.strip()]
        if value(row, "product_id") and not others:
            reserved += 1  # a pre-numbered empty row, not a product yet
        else:
            filled.append((number, row))
    ids = check_ids(report, tab, filled, "product_id", "P")

    barcodes = {}
    for number, row in filled:
        check_spaces(report, tab, number, row)
        for column in ("brand_name", "product_name"):
            if not value(row, column):
                report.error(tab, number, f"{column} is blank.")

        brand = value(row, "brand_name")
        if brand and brand_names is not None and brand not in brand_names:
            report.error(tab, number, f"brand_name {brand!r} isn't on the Brands tab.")
        category = value(row, "category")
        if category and categories is not None and category not in categories:
            report.error(tab, number, f"category {category!r} isn't on the Categories tab.")
        form = value(row, "form")
        if form and form not in FORMS:
            report.error(tab, number, f"form {form!r} isn't a valid form" + (" (it's a leftover header word in the dropdown)." if form in HEADER_LEFTOVERS else "."))

        for column, allowed in (("data_source", DATA_SOURCES), ("barcode_source", BARCODE_SOURCES), ("daily_dose_source", DAILY_DOSE_SOURCES), ("status", STATUSES)):
            text = value(row, column)
            if text and text not in allowed:
                extra = " (it's a leftover header word in the dropdown)" if text in HEADER_LEFTOVERS else ""
                report.error(tab, number, f"{column} {text!r} isn't one of {', '.join(sorted(allowed))}{extra}.")

        for column in ("date_added", "date_verified"):
            text = value(row, column)
            if text and not is_iso_date(text):
                report.error(tab, number, f"{column} {text!r} isn't a date in YYYY-MM-DD format.")

        url = value(row, "url_source")
        if url and not url.startswith(("https://", "http://")):
            report.warning(tab, number, f"url_source {url!r} doesn't start with https://.")
        price = value(row, "price_gbp")
        if price and not PRICE.match(price):
            report.warning(tab, number, f"price_gbp {price!r} isn't in the £1.23 format.")

        check_servings(report, tab, number, row)

        barcode = value(row, "barcode_ean")
        if (tab, number, "barcode_ean") in number_cells:
            report.error(tab, number, f"barcode_ean {barcode} is stored as a number, which drops leading zeros. Format the column as plain text and retype it.")
        if barcode and barcode != "TBC":
            if re.match(r"^\d+(\.\d+)?[eE]\+\d+$", barcode):
                report.error(tab, number, f"barcode_ean {barcode!r} was turned into a number. Retype it as plain text.")
            elif not barcode.isdigit():
                report.error(tab, number, f"barcode_ean {barcode!r} should contain digits only.")
            elif len(barcode) not in (8, 12, 13, 14):
                hint = " A leading zero may have been dropped." if len(barcode) in (7, 11) else ""
                report.error(tab, number, f"barcode_ean {barcode} has {len(barcode)} digits; barcodes have 8, 12, 13 or 14.{hint}")
            elif not gs1_check_digit_ok(barcode):
                report.error(tab, number, f"barcode_ean {barcode} has the wrong check digit. Check it against the pack.")
            if barcode in barcodes:
                report.error(tab, number, f"barcode_ean {barcode} is also on row {barcodes[barcode]}.")
            else:
                barcodes[barcode] = number
    return ids, {value(r, "product_id"): r for _, r in filled}, reserved


def nrv_for(ingredient_row: dict) -> tuple[float, str, str] | None:
    """The NRV for an ingredient, found by exact name match on its canonical
    name or synonyms. None if nothing matches, or if names point to two
    different nutrients."""
    names = [value(ingredient_row, "canonical_name")] + value(ingredient_row, "synonyms").split(";")
    keys = {NRV_NAMES[normalise(n)] for n in names if normalise(n) in NRV_NAMES}
    if len(keys) != 1:
        return None
    key = keys.pop()
    amount, unit = NRV[key]
    return amount, unit, key


def check_unit(report, tab, number, unit):
    if unit in WEIGHT_UNITS:
        return
    if unit in NON_WEIGHT_UNITS:
        report.warning(tab, number, f"unit is {unit}, which is right if the label says so, but can't be added to weights in a total.")
    elif unit == GREEK_MU + "g":
        report.error(tab, number, "unit uses the Greek letter mu (μ), which looks like µ but doesn't match it. Pick µg from the dropdown.")
    elif unit in MICROGRAM_MISSPELLINGS:
        report.error(tab, number, f"unit {unit!r} should be µg.")
    elif unit == "IU":
        report.error(tab, number, "unit is IU. Put the amount in µg and keep the IU figure in notes.")
    else:
        allowed = ", ".join(sorted(WEIGHT_UNITS | NON_WEIGHT_UNITS))
        report.error(tab, number, f"unit {unit!r} isn't allowed. Use one of: {allowed}.")


def check_product_ingredients(report, rows, product_ids, products, dictionary):
    tab = "Product_Ingredients"
    check_retired_ids(report, tab, rows, dictionary)
    seen_rows = {}
    repeats = defaultdict(list)  # (product_id, ingredient_name) -> rows with no nutrient_override
    serving_products = {}
    with_rows = set()
    for number, row in rows:
        check_spaces(report, tab, number, row)
        product_id, name = value(row, "product_id"), value(row, "ingredient_name")
        amount, unit, per = value(row, "amount"), value(row, "unit"), value(row, "per")
        pct, notes = value(row, "pct_nrv"), value(row, "notes")

        if not product_id:
            report.error(tab, number, "product_id is blank.")
        elif product_id not in product_ids:
            report.error(tab, number, f"product_id {product_id} isn't on the Products tab.")
        else:
            with_rows.add(product_id)

        ingredient = dictionary.active.get(name)
        if not name:
            report.error(tab, number, "ingredient_name is blank.")
        elif ingredient is None:
            report.error(tab, number, f"ingredient_name {name_problem(name, dictionary)}")

        # Amount, unit and per go together.
        if amount:
            if not PLAIN_NUMBER.match(amount):
                report.error(tab, number, f"amount {amount!r} should be a plain number, with no commas, units or symbols.")
            if not unit:
                report.error(tab, number, f"amount {amount} has no unit.")
            if not per:
                report.error(tab, number, f"amount {amount} has no per value.")
        else:
            report.info(tab, number, f"amount is blank for {product_id} {name!r}. The app shows 'not stated on label', never zero.")
        if not amount and (unit or pct):
            report.error(tab, number, "unit or pct_nrv is filled in but amount is blank.")
        elif not amount and not notes:
            report.error(tab, number, "amount is blank with no reason in notes.")

        if unit:
            check_unit(report, tab, number, unit)

        if per:
            if per in HEADER_LEFTOVERS:
                report.error(tab, number, f"per {per!r} is a leftover header word in the dropdown.")
            elif per not in PER_VALUES:
                report.error(tab, number, f"per {per!r} isn't valid. Use 'per serving' and say what a serving is on the Products row.")
            elif per == "per serving" and product_id:
                serving_products.setdefault(product_id, number)

        # % NRV: never invented, and consistent with the amount where we can tell.
        if pct:
            kind = value(ingredient, "type") if ingredient else ""
            if not PCT_NRV.match(pct):
                report.warning(tab, number, f"pct_nrv {pct!r} isn't in the usual 100% form.")
            elif kind in NO_NRV_TYPES:
                report.error(tab, number, f"pct_nrv {pct} is filled in, but {name!r} is a {kind}, which has no NRV.")
            elif ingredient and amount and PLAIN_NUMBER.match(amount) and unit in TO_MICROGRAMS:
                nrv = nrv_for(ingredient)
                stated = float(pct.lstrip("<>").rstrip("%"))
                if nrv and not pct.startswith(("<", ">")):
                    nrv_amount, nrv_unit, nutrient = nrv
                    expected = float(amount) * TO_MICROGRAMS[unit] / (nrv_amount * TO_MICROGRAMS[nrv_unit]) * 100
                    if abs(expected - stated) > max(1.0, expected * 0.05):
                        report.warning(
                            tab,
                            number,
                            f"pct_nrv {pct} doesn't match {amount} {unit} against the {nutrient} NRV of "
                            f"{nrv_amount:g} {nrv_unit} ({expected:.0f}%). Check the label; if it prints {pct}, keep it.",
                        )

        override = value(row, "nutrient_override")
        if override:
            check_override(report, tab, number, override, dictionary)

        key = (product_id, name, amount, unit, per, notes, override)
        if product_id and name and key in seen_rows:
            report.warning(tab, number, f"same ingredient, dose and notes as row {seen_rows[key]}. Is it a duplicate?")
        else:
            seen_rows[key] = number
            if product_id and name and not override:
                repeats[(product_id, name)].append(number)

    for product_id, number in serving_products.items():
        product = products.get(product_id, {})
        if "serving" not in value(product, "notes").lower() and not value(product, "servings_per_day"):
            report.warning(tab, number, f"{product_id} uses 'per serving', but its Products row doesn't say what a serving is (in notes or servings_per_day).")

    # The same ingredient twice is right for packs with two components (P004
    # has vitamin D3 in two tablets), but worth confirming.
    for (product_id, name), numbers in repeats.items():
        if len(numbers) > 1:
            where = ", ".join(str(n) for n in numbers)
            report.info(tab, numbers[0], f"{product_id} has {name!r} on rows {where} with no nutrient_override. Confirm they're separate components.")
    return with_rows


def check_override(report, tab, number, override, dictionary):
    if override in dictionary.nutrients:
        return
    same = [n for n in dictionary.nutrients if n.lower() == override.lower()]
    if same:
        report.warning(tab, number, f"nutrient_override {override!r} differs only in capitals from the nutrient {same[0]!r}, so they won't add up together.")
    else:
        report.warning(tab, number, f"nutrient_override {override!r} isn't the nutrient of any Ingredients row. That's right for a nutrient that only comes from overrides; otherwise check the spelling.")


def check_product_completeness(report, products, product_ids, with_rows, warned):
    """Products that have ingredient rows are published, so they need their
    provenance and servings. Products without them are stubs, marked TBC."""
    tab = "Products"
    for product_id, product in products.items():
        number = product_ids.get(product_id)
        source = value(product, "data_source")
        if product_id not in with_rows:
            if source != "TBC":
                report.warning(tab, number, f"{product_id} has no ingredient rows, but data_source is {source or 'blank'}, not TBC.")
            continue
        if source == "TBC":
            report.warning(tab, number, f"{product_id} has ingredient rows but data_source is TBC, so the export would publish it.")
        blank = [c for c in ("data_source", "barcode_source", "date_verified") if not value(product, c)]
        if blank:
            report.error(tab, number, f"{product_id} has ingredient rows but {' and '.join(blank)} {'is' if len(blank) == 1 else 'are'} blank.")
        if not value(product, "servings_per_day"):
            report.warning(tab, number, f"{product_id} has ingredient rows but servings_per_day is blank, so daily amounts can't be worked out.")
        if warned is not None and product_id not in warned:
            report.warning(tab, number, f"{product_id} has ingredient rows but no Product_Warnings rows.")


def check_warnings(report, rows, product_ids):
    tab = "Product_Warnings"
    ids = check_ids(report, tab, rows, "warning_id", "W")
    texts = {}  # (product_id, warning_text) -> first row
    for number, row in rows:
        check_spaces(report, tab, number, row)
        product_id, kind, text = value(row, "product_id"), value(row, "warning_type"), value(row, "warning_text")
        if product_id not in product_ids:
            report.error(tab, number, f"product_id {product_id!r} isn't on the Products tab.")
        if kind not in WARNING_TYPES:
            report.error(tab, number, f"warning_type {kind!r} isn't one of the dropdown values.")
        if not text:
            report.error(tab, number, "warning_text is blank.")
        elif STATUTORY_LINE.search(text):
            report.warning(tab, number, "this is the statutory 'not a substitute for a varied diet' line, which isn't captured as a warning.")
        if text and (product_id, text) in texts:
            first = texts[(product_id, text)]
            report.info(tab, number, f"same warning_text as row {first} for {product_id}. Fine if it's tagged twice on purpose; the app shows it once.")
        elif text:
            texts[(product_id, text)] = number
    return ids


def check_claims(report, rows, product_ids, dictionary, ingredient_rows):
    tab = "Product_Claims"
    ids = check_ids(report, tab, rows, "claim_id", "C")
    check_retired_ids(report, tab, rows, dictionary)
    by_product = defaultdict(set)
    for _, row in ingredient_rows:
        by_product[value(row, "product_id")].add(value(row, "ingredient_name"))
    for number, row in rows:
        check_spaces(report, tab, number, row)
        product_id = value(row, "product_id")
        names = [n.strip() for n in value(row, "ingredient").split(";") if n.strip()]
        if product_id not in product_ids:
            report.error(tab, number, f"product_id {product_id!r} isn't on the Products tab.")
        if not value(row, "claim_text"):
            report.error(tab, number, "claim_text is blank.")
        if not value(row, "source"):
            report.warning(tab, number, "source is blank.")
        detailed = product_id in product_ids and bool(by_product[product_id])
        if product_id in product_ids and not detailed:
            report.warning(tab, number, f"{product_id} has a claim but no ingredient rows.")
        for name in names:
            problem = name_problem(name, dictionary)
            if problem:
                report.error(tab, number, f"ingredient {problem}")
            elif detailed and name not in by_product[product_id]:
                report.warning(tab, number, f"{product_id} has no Product_Ingredients row for {name!r}.")
    return ids


# Running it -------------------------------------------------------------------


def run_checks(data: dict) -> tuple[Report, dict]:
    report = Report()
    brand_ids, brand_names = check_brands(report, data["Brands"]) if "Brands" in data else ({}, None)
    categories = {value(r, "category") for _, r in data["Categories"] if value(r, "category")} if "Categories" in data else None
    ingredient_ids, dictionary = check_ingredients(report, data["Ingredients"])
    use_servings_column(report, data["Products"])
    product_ids, products, reserved = check_products(report, data["Products"], brand_names, categories, data.get(NUMBER_CELLS, frozenset()))
    with_rows = check_product_ingredients(report, data["Product_Ingredients"], product_ids, products, dictionary)
    warned = {value(r, "product_id") for _, r in data["Product_Warnings"]} if "Product_Warnings" in data else None
    check_product_completeness(report, products, product_ids, with_rows, warned)
    warning_ids = check_warnings(report, data["Product_Warnings"], product_ids) if "Product_Warnings" in data else {}
    claim_ids = check_claims(report, data["Product_Claims"], product_ids, dictionary, data["Product_Ingredients"]) if "Product_Claims" in data else {}
    if "Product_Warnings" in data:
        check_retired_ids(report, "Product_Warnings", data["Product_Warnings"], dictionary)

    used = {value(r, "ingredient_name") for _, r in data["Product_Ingredients"]}
    summary = {
        "products": len(products),
        "detailed": len(with_rows),
        "reserved": reserved,
        "ingredients": len(dictionary.active),
        "retired_ingredients": len(dictionary.retired_ids),
        "unused_ingredients": len([n for n in dictionary.active if n not in used]),
        "ingredient_rows": len(data["Product_Ingredients"]),
        "warnings": len(data.get("Product_Warnings", [])),
        "claims": len(data.get("Product_Claims", [])),
        "next_ids": [
            next_id(product_ids, "P"),
            next_id(ingredient_ids, "I"),
            next_id(warning_ids, "W"),
            next_id(claim_ids, "C"),
            next_id(brand_ids, "B"),
        ],
    }
    return report, summary


def plural(count: int, word: str) -> str:
    return f"{count} {word}" + ("" if count == 1 else "s")


def format_report(report: Report, summary: dict, missing: list[str]) -> str:
    lines = [
        f"Lagomy data check: {plural(len(report.errors), 'error')}, "
        f"{plural(len(report.warnings), 'warning')}, {len(report.infos)} info",
        "",
    ]
    for tab in missing:
        lines.append(f"Not found: the {tab} tab, so its checks were skipped.")
    if missing:
        lines.append("")

    by_tab = defaultdict(list)
    for finding in report.findings:
        by_tab[finding.tab].append(finding)
    for tab in TABS:
        if not by_tab[tab]:
            continue
        lines.append(tab)
        for finding in sorted(by_tab[tab], key=lambda f: (LEVELS.index(f.level), f.row or 0)):
            where = f"row {finding.row}" if finding.row else "tab"
            lines.append(f"  {where:<9} {finding.level.upper():<7} {finding.message}")
        lines.append("")

    lines += [
        "Summary",
        f"  Products: {summary['products']} ({summary['detailed']} with ingredient rows)"
        + (f", plus {plural(summary['reserved'], 'empty numbered row')}" if summary["reserved"] else ""),
        f"  Ingredients: {summary['ingredients']} active ({summary['unused_ingredients']} not used by any product)"
        + (f", plus {summary['retired_ingredients']} retired" if summary["retired_ingredients"] else ""),
        f"  Ingredient rows: {summary['ingredient_rows']}",
        f"  Warnings: {summary['warnings']}",
        f"  Claims: {summary['claims']}",
        f"  Next free IDs: {', '.join(summary['next_ids'])}",
    ]
    return "\n".join(lines)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Check the Lagomy master sheet against the dataset's rules.")
    parser.add_argument("path", type=Path, help="An .xlsx download of the sheet, or a folder holding one, or a folder of per-tab CSVs.")
    args = parser.parse_args(argv)

    try:
        data, missing = load(args.path)
    except SheetError as e:
        print(e, file=sys.stderr)
        return 2
    absent_required = [tab for tab in REQUIRED_TABS if tab not in data]
    if absent_required:
        print(f"Can't run without these tabs: {', '.join(absent_required)}. See the top of check_data.py for how to download them.", file=sys.stderr)
        return 2

    report, summary = run_checks(data)
    print(format_report(report, summary, missing))
    return 1 if report.errors else 0


if __name__ == "__main__":
    sys.exit(main())
