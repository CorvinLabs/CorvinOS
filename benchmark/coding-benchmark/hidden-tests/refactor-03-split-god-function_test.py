import pytest
from solution import process_order, _validate_order, _compute_total, _format_receipt

def test_happy_path_unchanged():
    order = {'items': [{'price': 2.5, 'qty': 2}, {'price': 1.0, 'qty': 1}]}
    assert process_order(order) == "Receipt: 2 item(s), total $6.00"

def test_empty_order_raises_same_message():
    with pytest.raises(ValueError, match='order has no items'):
        process_order({'items': []})

def test_helpers_exist_and_are_used():
    order = {'items': [{'price': 1.0, 'qty': 3}]}
    assert _compute_total(order) == 3.0
    assert _format_receipt(order, 3.0) == "Receipt: 1 item(s), total $3.00"
