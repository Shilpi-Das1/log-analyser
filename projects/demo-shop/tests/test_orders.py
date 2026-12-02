import pytest
from shop.pricing import compute_total

def test_checkout_total():
    assert compute_total([{"price": 10.0, "qty": 2}]) == 20.0

def test_empty_cart():
    assert compute_total([]) == 0.0

def test_discount_applied_once():
    cart = [{"price": 10.0, "qty": 3}, {"price": 5.0, "qty": 2}]
    assert compute_total(cart, discount_pct=10) == 36.0

@pytest.mark.skip(reason="gift wrap not implemented")
def test_gift_wrap():
    raise NotImplementedError
