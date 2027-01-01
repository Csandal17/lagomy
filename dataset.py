"""Lagomy UK Supplements dataset, fetched from Hugging Face.

The dataset is CC BY-NC 4.0 and lives at
https://huggingface.co/datasets/Csandal17/lagomy-uk-supplements
It is deliberately not committed to this repository.
"""
import pandas as pd
from huggingface_hub import hf_hub_download

REPO_ID = "Csandal17/lagomy-uk-supplements"


def _load(filename: str) -> pd.DataFrame:
    path = hf_hub_download(
        repo_id=REPO_ID,
        filename=filename,
        repo_type="dataset",
    )
    return pd.read_csv(path, dtype=str)


# Columns added to the tracker on 21 Nov 2026. Older snapshots on Hugging
# Face don't have them, so a missing one is added as a blank column and
# everything below can rely on it being there.
NEW_COLUMNS = {
    "products": ["servings_per_day", "servings_per_day_max", "search_aliases"],
    "ingredients": ["nutrient", "status"],
    "product_ingredients": ["nutrient_override"],
}


def _with_columns(df: pd.DataFrame, columns: list[str]) -> pd.DataFrame:
    for column in columns:
        if column not in df.columns:
            df[column] = None
    return df


def _prepare_products(df: pd.DataFrame) -> pd.DataFrame:
    """units_per_day counts servings, not tablets, and is being renamed
    servings_per_day. Accept either name; use servings_per_day from here on."""
    if "units_per_day" in df.columns:
        if "servings_per_day" in df.columns:
            df = df.drop(columns="units_per_day")
        else:
            df = df.rename(columns={"units_per_day": "servings_per_day"})
    return _with_columns(df, NEW_COLUMNS["products"])


def _active(df: pd.DataFrame) -> pd.DataFrame:
    """Ingredients that aren't retired. A retired entry is kept only so its ID
    is never reused, and may share a name with the entry that replaced it."""
    status = df["status"].fillna("").str.strip().str.lower()
    return df[status != "retired"]


products = _prepare_products(_load("products.csv"))
product_ingredients = _with_columns(_load("product_ingredients.csv"), NEW_COLUMNS["product_ingredients"])
ingredients = _with_columns(_load("ingredients.csv"), NEW_COLUMNS["ingredients"])
active_ingredients = _active(ingredients)

print(
    f"Dataset loaded: {len(products)} products, "
    f"{len(ingredients)} ingredients, "
    f"{len(product_ingredients)} ingredient rows"
)

def find_products(query: str) -> list[dict]:
    """Products whose name or brand contains the query, case-insensitive."""
    q = query.lower()
    matches = products[
        products["product_name"].str.lower().str.contains(q, na=False)
        | products["brand_name"].str.lower().str.contains(q, na=False)
    ]
    return matches.to_dict("records")

def ingredient_id_for_name(name: str) -> str | None:
    """The active ingredient with exactly this canonical name. Retired
    entries are left out, so a name never matches two rows."""
    rows = active_ingredients[active_ingredients["canonical_name"] == name]
    return rows.iloc[0]["ingredient_id"] if len(rows) == 1 else None


# Lookups by ID use every entry, retired or not: a product row that still
# points at a retired ID is shown as it is, and check_data.py reports it so
# it gets fixed in the sheet.
def canonical_name(ingredient_id: str) -> str | None:
    """The dictionary's canonical name for an ingredient."""
    row = ingredients[ingredients["ingredient_id"] == ingredient_id]
    if row.empty:
        return None
    return row.iloc[0]["canonical_name"]

def nutrient_names(ingredient_id: str) -> list[str]:
    """Every name this ingredient goes by: canonical first, then synonyms."""
    row = ingredients[ingredients["ingredient_id"] == ingredient_id]
    if row.empty:
        return []
    names = [row.iloc[0]["canonical_name"]]
    synonyms = row.iloc[0]["synonyms"]
    if not pd.isna(synonyms) and synonyms:
        names += [s.strip() for s in synonyms.split(";")]
    seen = set()
    out = []
    for n in names:
        if n and n.lower() not in seen:
            seen.add(n.lower())
            out.append(n)
    return out

def nutrient_name(ingredient_id: str) -> str | None:
    """The everyday nutrient name for an ingredient, from its synonyms."""
    row = ingredients[ingredients["ingredient_id"] == ingredient_id]
    if row.empty:
        return None
    synonyms = row.iloc[0]["synonyms"]
    if pd.isna(synonyms) or not synonyms:
        return row.iloc[0]["canonical_name"]
    return synonyms.split(";")[0].strip()


def product_ingredient_rows(product_id: str) -> list[dict]:
    """Every ingredient row for a product, with its nutrient name attached."""
    rows = product_ingredients[
        product_ingredients["product_id"] == product_id
    ].to_dict("records")
    for row in rows:
        row["nutrient_name"] = nutrient_name(row["ingredient_id"])
    return rows

def normalise(name: str) -> str:
    """Lowercase, strip hyphens and collapse spaces, for tolerant matching."""
    return " ".join(name.lower().replace("-", " ").replace("'", "").split())


ALIASES = {
    "folic acid": "Folate",
    "l methylfolate": "Folate",
    "phytomenadione": "Vitamin K",
    "vitamin k2": "Vitamin K",
    "food grown vitamin d3": "Vitamin D",
    "food grown thiamine": "Thiamin",
    "coenzyme q10": "Co-enzyme Q10",
    "n acetyl cysteine": "N-acetylcysteine",
    "food grown n acetyl l cysteine": "N-acetylcysteine",
}

MODIFIERS = ("food grown", "extract", "root extract", "leaf extract", "seed extract")


def match_store_key(ingredient_id: str, store_keys: list[str]) -> tuple[str | None, str]:
    """Find the store key for an ingredient.

    Returns (key, how) where how is one of: exact, alias, modifier, none.
    """
    lookup = {normalise(k): k for k in store_keys}
    names = [normalise(n) for n in nutrient_names(ingredient_id)]

    for n in names:
        if n in lookup:
            return lookup[n], "exact"

    for n in names:
        if n in ALIASES:
            return ALIASES[n], "alias"

    for n in names:
        stripped = n
        for m in MODIFIERS:
            stripped = stripped.replace(m, "")
        stripped = " ".join(stripped.split())
        if stripped and stripped in lookup:
            return lookup[stripped], "modifier"

    return None, "none"
