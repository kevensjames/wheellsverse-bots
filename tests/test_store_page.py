"""The public store page may only sell what we can deliver, and may only say what is true."""
import csv
import json
import re
from pathlib import Path

import pytest

from core.store_delivery import has_local_deliverable
from core.store_setup import CATALOG

ROOT = Path(__file__).parent.parent
PAGE = (ROOT / "frontend" / "store" / "index.html").read_text(encoding="utf-8")
LINKS = json.loads((ROOT / "data" / "store" / "payment_links.json").read_text())
CARDS = {
    m.group(1): m.group(0)
    for m in re.finditer(r'<div class="product-card" data-store-key="(\w+)">.*?</a>', PAGE, re.S)
}


def test_page_sells_something():
    assert CARDS


@pytest.mark.parametrize("key", sorted(CARDS))
def test_each_product_is_deliverable_and_uses_its_real_link(key):
    assert has_local_deliverable(key), f"no file to send buyers of {key}"
    assert f'href="{LINKS[key]}"' in CARDS[key]


@pytest.mark.parametrize("key", sorted(CARDS))
def test_page_price_matches_catalog(key):
    item = next(i for i in CATALOG if i["store_key"] == key)
    assert f'>${item["amount_cents"] // 100}<' in CARDS[key]


def test_every_buy_button_belongs_to_a_checked_card():
    buttons = re.findall(r'class="btn-buy"', PAGE)
    assert len(buttons) == len(CARDS)
    assert "gum.co" not in PAGE


def test_counts_match_the_files():
    prompts = (ROOT / "data/store/prompt_bible/prompt_bible.md").read_text(encoding="utf-8")
    n_prompts = len(re.findall(r"^\d+\. ", prompts, re.M))
    with open(ROOT / "data/store/social_templates/social_templates.csv", encoding="utf-8") as fh:
        n_posts = len(list(csv.DictReader(fh)))
    assert f"{n_prompts} copy-paste prompts" in CARDS["prompt_bible"]
    assert f"{n_posts} pre-written posts" in CARDS["social_templates"]
