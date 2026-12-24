def process_order(order):
    if not order.get('items'):
        raise ValueError('order has no items')
    total = sum(i['price'] * i['qty'] for i in order['items'])
    return f"Receipt: {len(order['items'])} item(s), total ${total:.2f}"
