"""Group orders: friends add dishes through a link; guardrails of the HOST still apply; the host merges into their cart."""
import pytest
from fastapi import HTTPException

from app import db, groups, services as svc


def _restaurant_with(*conds):
    """An open restaurant that has at least one dish for every SQL condition given."""
    for r in db.q("SELECT id FROM restaurants WHERE is_open=1"):
        ds = [db.q1(f"SELECT d.* FROM dishes d WHERE d.restaurant_id=? AND d.available=1 AND ({c}) LIMIT 1", (r["id"],)) for c in conds]
        if all(ds):
            return r["id"], ds
    pytest.skip("dataset has no restaurant with those dishes")


def test_friend_cannot_add_unsafe_dish_for_host(mkuser):
    host = mkuser(diet="veg", allergens=["peanut"])
    rid, (nonveg, peanut) = _restaurant_with("d.diet_type='nonveg'", "d.allergens LIKE '%peanut%'")
    g = groups.create_group(groups.GroupCreate(restaurant_id=rid), host)
    menu_ids = {d["id"] for d in groups.group_state(g["code"])["menu"]}
    assert nonveg["id"] not in menu_ids and peanut["id"] not in menu_ids          # unsafe dishes are not even shown
    for bad in (nonveg, peanut):
        with pytest.raises(svc.TwiggyError) as e:
            groups.group_add(g["code"], groups.GroupAdd(who="Ravi", dish_id=bad["id"], quantity=1))
        assert e.value.code == "NOT_ALLOWED"
    assert groups.group_state(g["code"])["items"] == []


def test_friends_add_then_host_merges_into_cart(mkuser):
    host = mkuser(diet="nonveg")
    rid, (d1, d2) = _restaurant_with("1=1", "1=1")
    d2 = db.q1("SELECT * FROM dishes WHERE restaurant_id=? AND available=1 AND id<>? LIMIT 1", (rid, d1["id"]))
    g = groups.create_group(groups.GroupCreate(restaurant_id=rid), host)
    groups.group_add(g["code"], groups.GroupAdd(who="Asha", dish_id=d1["id"], quantity=2))
    st = groups.group_add(g["code"], groups.GroupAdd(who="Ravi", dish_id=d1["id"], quantity=1))
    groups.group_add(g["code"], groups.GroupAdd(who="Ravi", dish_id=d2["id"], quantity=1))
    assert len(st["items"]) == 2 and st["total"] == round(d1["price"] * 3, 2)

    other = mkuser(diet="nonveg")
    with pytest.raises(HTTPException) as e:
        groups.merge_group(g["code"], other)                                       # only the host can merge
    assert e.value.status_code == 403

    cart = groups.merge_group(g["code"], host)
    qty = {i["dish_id"]: i["quantity"] for i in cart["items"]}
    assert qty == {d1["id"]: 3, d2["id"]: 1}                                       # same dish from two friends is summed
    with pytest.raises(svc.TwiggyError) as e:
        groups.group_add(g["code"], groups.GroupAdd(who="Late", dish_id=d1["id"], quantity=1))
    assert e.value.code == "GROUP_CLOSED"                                          # link is closed after merging


def test_group_needs_a_restaurant_and_valid_name(mkuser):
    host = mkuser()
    with pytest.raises(svc.TwiggyError) as e:
        groups.create_group(groups.GroupCreate(), host)                            # empty cart, no restaurant_id
    assert e.value.code == "NO_RESTAURANT"
    rid, (d,) = _restaurant_with("1=1")
    g = groups.create_group(groups.GroupCreate(restaurant_id=rid), host)
    with pytest.raises(svc.TwiggyError) as e:
        groups.group_add(g["code"], groups.GroupAdd(who="   ", dish_id=d["id"], quantity=1))
    assert e.value.code == "INVALID_NAME"
    with pytest.raises(svc.TwiggyError) as e:
        groups.group_state("doesnotexist")
    assert e.value.code == "NOT_FOUND"