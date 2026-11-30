"""dataset.py and the API, on made-up snapshots of the Hugging Face files.

The download is replaced with local CSVs, so no network or real data is
used. OLD has the published headers from before the 21 Nov 2026 audit; NEW
adds the audit's columns. The API must answer the same way for both.
"""

import csv
import sys

import huggingface_hub
import pytest
from fastapi.testclient import TestClient

OLD = {
    "products.csv": [
        ["product_id", "brand_id", "brand_name", "product_name", "barcode_ean", "category", "form", "pack_size",
         "price_gbp", "source_url", "data_source", "barcode_source", "date_verified", "notes"],
        ["P001", "B001", "Vitabiotics", "Ultra Vitamin D", "5021265248742", "Vitamins", "tablet", "96", "£5.10",
         "https://example.com/d", "brand_website", "retailer_instore", "2026-07-17", ""],
        ["P002", "B001", "Vitabiotics", "Ultra Iron", "5021265246168", "Minerals", "", "30", "£3.85",
         "https://example.com/iron", "brand_website", "retailer_instore", "2026-07-19", ""],
    ],
    "ingredients.csv": [
        ["ingredient_id", "canonical_name", "synonyms", "type", "cas_number", "unii", "notes"],
        ["I001", "vitamin D3", "cholecalciferol; vitamin D", "vitamin", "67-97-0", "1C6V77QF41", ""],
        ["I003", "ferrous fumarate", "iron", "mineral", "141-01-5", "R5L488RY0Q", ""],
    ],
    "product_ingredients.csv": [
        ["product_id", "ingredient_id", "ingredient_name", "amount", "unit", "per", "pct_nrv", "notes"],
        ["P001", "I001", "vitamin D3", "25", "µg", "per tablet", "500%", ""],
        ["P002", "I003", "ferrous fumarate", "", "", "", "", "amount not stated on label"],
    ],
}


def with_columns(table, extra_headers, extra_values):
    return [table[0] + extra_headers] + [row + extra_values.get(row[0], [""] * len(extra_headers)) for row in table[1:]]


NEW = {
    "products.csv": with_columns(
        OLD["products.csv"],
        ["units_per_day", "daily_dose_source", "search_aliases", "servings_per_day_max"],
        {"P001": ["1", "brand_website", "Ultra D3; Vitabiotics D", "2"]},
    ),
    "ingredients.csv": with_columns(OLD["ingredients.csv"], ["nutrient", "status"], {"I001": ["vitamin D", ""], "I003": ["iron", ""]})
    + [["I099", "vitamin D3", "", "vitamin", "", "", "duplicate of I001", "vitamin D", "retired"]],
    "product_ingredients.csv": with_columns(OLD["product_ingredients.csv"], ["nutrient_override"], {}),
}


@pytest.fixture
def load(tmp_path, monkeypatch):
    """Import dataset and api afresh, reading the given snapshot."""

    def load_snapshot(files):
        folder = tmp_path / f"snapshot{len(list(tmp_path.iterdir()))}"
        folder.mkdir()
        for name, rows in files.items():
            with (folder / name).open("w", newline="", encoding="utf-8") as f:
                csv.writer(f).writerows(rows)
        monkeypatch.setattr(huggingface_hub, "hf_hub_download", lambda **kw: str(folder / kw["filename"]))
        for module in ("api", "dataset"):
            sys.modules.pop(module, None)
        import api

        return api, sys.modules["dataset"]

    yield load_snapshot
    for module in ("api", "dataset"):
        sys.modules.pop(module, None)


def test_old_snapshot_gets_the_new_columns_as_blanks(load):
    _, dataset = load(OLD)
    for table, columns in (
        (dataset.products, ["servings_per_day", "servings_per_day_max", "search_aliases"]),
        (dataset.ingredients, ["nutrient", "status"]),
        (dataset.product_ingredients, ["nutrient_override"]),
    ):
        for column in columns:
            assert table[column].isna().all(), column
    assert list(dataset.active_ingredients["ingredient_id"]) == ["I001", "I003"]


def test_units_per_day_is_read_as_servings_per_day(load):
    _, dataset = load(NEW)
    assert "units_per_day" not in dataset.products.columns
    p001 = dataset.products.set_index("product_id").loc["P001"]
    assert (p001["servings_per_day"], p001["servings_per_day_max"]) == ("1", "2")
    assert p001["search_aliases"] == "Ultra D3; Vitabiotics D"


def test_servings_per_day_wins_when_both_columns_exist(load):
    files = dict(NEW)
    files["products.csv"] = with_columns(NEW["products.csv"], ["servings_per_day"], {"P001": ["3"]})
    _, dataset = load(files)
    assert list(dataset.products.columns).count("servings_per_day") == 1
    assert dataset.products.set_index("product_id").loc["P001", "servings_per_day"] == "3"


def test_retired_ingredients_are_left_out_of_name_lookups(load):
    _, dataset = load(NEW)
    assert "I099" not in set(dataset.active_ingredients["ingredient_id"])
    assert dataset.ingredient_id_for_name("vitamin D3") == "I001"
    assert dataset.ingredient_id_for_name("ferrous fumarate") == "I003"
    assert dataset.ingredient_id_for_name("cholecalciferol") is None  # a synonym, not a canonical name


def test_product_rows_pointing_at_a_retired_id_are_left_as_they_are(load):
    files = dict(NEW)
    files["product_ingredients.csv"] = [list(row) for row in NEW["product_ingredients.csv"]]
    files["product_ingredients.csv"][1][1] = "I099"
    _, dataset = load(files)
    rows = dataset.product_ingredient_rows("P001")
    assert [r["ingredient_id"] for r in rows] == ["I099"]
    assert dataset.canonical_name("I099") == "vitamin D3"


def responses(api):
    client = TestClient(api.app)
    return {
        "/health": client.get("/health").json(),
        "/products": client.get("/products").json(),
        "/product/P001": client.get("/product/P001").json(),
        "/product/P002": client.get("/product/P002").json(),
        "/product/P999": client.get("/product/P999").status_code,
    }


def test_api_answers_the_same_for_old_and_new_snapshots(load):
    old = responses(load(OLD)[0])
    new = responses(load(NEW)[0])
    assert old == new
    assert old["/health"] == {"status": "ok"}
    assert old["/product/P999"] == 404
    assert set(old["/products"][0]) == {"product_id", "brand_name", "product_name", "form", "ingredient_count"}
    assert set(old["/product/P001"]) == {"product_id", "ingredients", "matched_count", "unmatched_count"}
    assert set(old["/product/P001"]["ingredients"][0]) == {
        "ingredient_id", "ingredient_name", "canonical_name", "amount", "unit", "basis", "notes",
        "matched_key", "match_type", "evidence",
    }
    assert old["/product/P002"]["ingredients"][0]["amount"] is None  # not stated on label, never zero
