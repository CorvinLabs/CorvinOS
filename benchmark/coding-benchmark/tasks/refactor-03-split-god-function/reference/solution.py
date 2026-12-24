def _validate_order(order):
    if not order.get('items'):
        raise ValueError('order has no items')

def _compute_total(order):
    return sum(i['price'] * i['qty'] for i in order['items'])

def _format_receipt(order, total):
    return f"Receipt: {len(order['items'])} item(s), total ${total:.2f}"

def process_order(order):
    _validate_order(order)
    total = _compute_total(order)
    return _format_receipt(order, total)
