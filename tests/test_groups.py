import pytest
from sqlalchemy import select

from app.errors import ServiceError
from app.models import Dish, Restaurant
from app.schemas import ProfileIn
from app.services import auth, cart, groups, orders, reset


def test_group_order(db, make_user, find):
    dish, r = find("Masala Dosa")
    host, friend, outsider = make_user(), make_user(diet="veg"), make_user()
    g = groups.create(db, host)
    groups.join(db, friend, g.code.lower())
    cart.add_item(db, friend, dish.id, 2)
    cart.add_item(db, host, dish.id, 1)
    with pytest.raises(ServiceError) as e:
        orders.preview(db, friend)
    assert e.value.code == "GROUP_MEMBER"
    elsewhere = db.scalars(select(Dish).join(Restaurant, Restaurant.id == Dish.restaurant_id).where(
        Restaurant.city == "Bengaluru", Restaurant.is_open.is_(True), Restaurant.id != r.id, Dish.diet_type == "veg", Dish.available.is_(True))).first()
    with pytest.raises(ServiceError) as e:
        cart.add_item(db, friend, elsewhere.id)
    assert e.value.code == "GROUP_RESTAURANT_MISMATCH"
    p = orders.preview(db, host)
    assert p.total_inr == 3 * dish.price_inr and sorted(str(i.member) for i in p.items) == ["Eval user 2", "None"]
    o = orders.place(db, host, p.confirmation_id, p.total_inr)
    assert groups.view(db, friend)["order"]["order_id"] == o.order_id
    assert cart.view(db, friend).item_count == 0 and groups.view(db, outsider) is None


def test_password_reset(db, monkeypatch):
    sent = {}
    monkeypatch.setattr(reset, "_send", lambda to, code: sent.update(code=code))
    auth.signup(db, "reset@example.com", "oldpassword1", ProfileIn(city="Bengaluru"))
    reset.request_code(db, "reset@example.com")
    with pytest.raises(ServiceError):
        reset.reset(db, "reset@example.com", "WRONGONE", "newpassword1")
    reset.reset(db, "reset@example.com", sent["code"].lower(), "newpassword1")
    assert auth.login(db, "reset@example.com", "newpassword1")
    with pytest.raises(ServiceError):   # single use
        reset.reset(db, "reset@example.com", sent["code"], "another-password")
