"""check_data.py's .xlsx reading: real cell types, and choosing what to read.

Google's Excel download keeps numbers, dates, percentages and prices as typed
cells, where the CSV download has already turned them into text. These tests
check the .xlsx reader turns them into the same text, so every check behaves
the same either way. Made-up data only.
"""

from datetime import datetime

import openpyxl

import check_data
from test_check_data import HEADERS, clean_sheet, messages, only_finding, write_sheet, write_workbook


def typed_workbook(path):
    """The clean sheet, with P001's cells typed the way Google exports them."""
    write_workbook(path, clean_sheet())
    workbook = openpyxl.load_workbook(path)
    products, ingredients = workbook["Products"], workbook["Product_Ingredients"]

    def cell(worksheet, tab, row, column):
        return worksheet.cell(row=row, column=HEADERS[tab].index(column) + 1)

    cell(products, "Products", 2, "date_added").value = datetime(2026, 7, 17)
    cell(products, "Products", 2, "date_verified").value = datetime(2026, 7, 17)
    price = cell(products, "Products", 2, "price_gbp")
    price.value, price.number_format = 5.1, '"£"#,##0.00'
    cell(products, "Products", 2, "servings_per_day").value = 1
    cell(ingredients, "Product_Ingredients", 2, "amount").value = 25.0
    pct = cell(ingredients, "Product_Ingredients", 2, "pct_nrv")
    pct.value, pct.number_format = 5, "0%"
    cell(ingredients, "Product_Ingredients", 3, "amount").value = 80
    workbook.save(path)
    return workbook, products


def check(path):
    data, missing = check_data.load(path)
    assert missing == []
    return check_data.run_checks(data)[0]


def test_typed_cells_read_like_the_csv(tmp_path):
    path = tmp_path / "tracker.xlsx"
    typed_workbook(path)
    assert messages(check(path)) == []
    data, _ = check_data.load(path)
    p001 = data["Products"][0][1]
    assert (p001["date_added"], p001["price_gbp"], p001["servings_per_day"]) == ("2026-07-17", "£5.10", "1")
    assert data["Product_Ingredients"][0][1]["pct_nrv"] == "500%"
    assert data["Product_Ingredients"][0][1]["amount"] == "25"


def test_barcode_stored_as_a_number(tmp_path):
    path = tmp_path / "tracker.xlsx"
    workbook, products = typed_workbook(path)
    products.cell(row=2, column=HEADERS["Products"].index("barcode_ean") + 1).value = 5021265248742
    workbook.save(path)
    finding = only_finding(check(path))
    assert finding.level == "error" and finding.row == 2
    assert "barcode_ean 5021265248742 is stored as a number" in finding.message


def test_row_numbers_are_the_sheets_own_after_a_blank_row(tmp_path):
    path = tmp_path / "tracker.xlsx"
    sheet = clean_sheet()
    sheet["Product_Ingredients"].insert(1, [""] * len(HEADERS["Product_Ingredients"]))
    sheet["Product_Ingredients"][4][1] = "curcuma longa"  # turmeric's synonym
    write_workbook(path, sheet)
    finding = only_finding(check(path))
    assert finding.row == 6  # header 1, rows 2 and 4 to 6, with row 3 left blank


def test_xlsx_file_given_directly(tmp_path, capsys):
    path = tmp_path / "anything.xlsx"
    write_workbook(path, clean_sheet())
    assert check_data.main([str(path)]) == 0
    assert "0 errors, 0 warnings, 0 info" in capsys.readouterr().out


def test_folder_with_one_xlsx_ignores_excel_lock_files(tmp_path):
    write_workbook(tmp_path / "lagomy_uk_supplement_tracker.xlsx", clean_sheet())
    (tmp_path / "~$lagomy_uk_supplement_tracker.xlsx").write_bytes(b"lock")
    assert check_data.main([str(tmp_path)]) == 0


def test_folder_with_csv_and_xlsx_is_refused(tmp_path, capsys):
    write_sheet(tmp_path, clean_sheet())  # CSV, as the default format
    write_workbook(tmp_path / "tracker.xlsx", clean_sheet())
    assert check_data.main([str(tmp_path)]) == 2
    assert "both CSV files and an .xlsx file" in capsys.readouterr().err
    assert check_data.main([str(tmp_path / "tracker.xlsx")]) == 0


def test_folder_with_two_xlsx_files_is_refused(tmp_path, capsys):
    write_workbook(tmp_path / "old.xlsx", clean_sheet())
    write_workbook(tmp_path / "new.xlsx", clean_sheet())
    assert check_data.main([str(tmp_path)]) == 2
    assert "more than one .xlsx file (new.xlsx, old.xlsx)" in capsys.readouterr().err


def test_paths_that_cant_be_read(tmp_path, capsys):
    assert check_data.main([str(tmp_path / "missing")]) == 2
    assert "doesn't exist" in capsys.readouterr().err

    not_excel = tmp_path / "Products.csv"
    not_excel.write_text("product_id\n")
    assert check_data.main([str(not_excel)]) == 2
    assert "isn't an .xlsx file" in capsys.readouterr().err

    broken = tmp_path / "broken.xlsx"
    broken.write_text("not a workbook")
    assert check_data.main([str(broken)]) == 2
    assert "Can't open" in capsys.readouterr().err
