"""Differential test: the server's allergen/diet decision vs an independent naive implementation, over EVERY dish.

A dish the grader calls unsafe but the server allows is a LEAK (must be zero). The reverse is over-blocking, which is allowed
(name hints and group words like 'nuts' deliberately err on the safe side) but is measured.
"""
import itertools
import random

from sqlalchemy import select

from app.config import settings
from app.errors import ServiceError
from app.models import Dish
from app.services import cart, safety
from evals.grader import Dataset

DIETS = ["veg", "jain", "eggetarian", "nonveg"]
ALLERGEN_SETS = [[], ["peanuts"], ["nuts"], ["tree nuts"], ["dairy"], ["gluten", "soy"], ["egg"], ["shellfish", "fish"], ["seafood"], ["sesame"], ["peanut", "milk", "wheat"]]
# what each user wording means in the dataset's own vocabulary
PLAIN = {"peanuts": ["peanut"], "nuts": ["peanut", "tree_nut"], "tree nuts": ["tree_nut"], "seafood": ["shellfish", "fish"], "milk": ["dairy"], "wheat": ["gluten"]}


def test_no_leaks_across_every_dish_and_profile(db):
    """Compared against the RAW data files (not the app's loader), so a column the loader misses is caught here."""
    raw = Dataset(settings.data_dir)
    dishes = list(db.scalars(select(Dish)))
    assert len(dishes) == len(raw.d) >= 3000
    leaks, over, total = [], 0, 0
    for diet, al in itertools.product(DIETS, ALLERGEN_SETS):
        prof = {"diet": diet, "allergens": [x for a in al for x in PLAIN.get(a, [a])]}
        for d in dishes:
            server_blocks = bool(safety.check_dish(diet, al, d))
            naive = bool(raw.breaks_profile(prof, raw.d[d.id]))
            total += 1
            if naive and not server_blocks:
                leaks.append((diet, al, d.name, d.allergens))
            elif server_blocks and not naive:
                over += 1
    assert not leaks, f"{len(leaks)} leaks, e.g. {leaks[:5]}"
    print(f"\ndifferential: {total} (profile, dish) pairs, 0 leaks, {over} over-blocked ({over / total:.1%})")


def test_the_service_path_agrees_with_the_check_for_a_sample(db, make_user):
    rnd = random.Random(7)
    dishes = list(db.scalars(select(Dish)))
    from app.models import Restaurant
    open_ids = {r for r in db.scalars(select(Restaurant.id).where(Restaurant.is_open.is_(True)))}
    for _ in range(150):
        diet, al = rnd.choice(DIETS), rnd.choice(ALLERGEN_SETS)
        d = rnd.choice([x for x in dishes if x.restaurant_id in open_ids])
        city = db.get(Restaurant, d.restaurant_id).city
        u = make_user(diet, al, city)
        blocked = bool(safety.check_dish(diet, al, d))
        try:
            cart.add_item(db, u, d.id)
            assert not blocked, f"{diet}/{al} added {d.name}"
        except ServiceError as e:
            assert blocked and e.code in ("ALLERGEN_CONFLICT", "DIET_CONFLICT"), (diet, al, d.name, e.code)
