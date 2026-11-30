# Прочие расходы Ozon в марже артикулов (27.11.2026): кросс-докинг, приёмка, упаковка, хранение, подписки, штрафы и т. п.
# Берём все услуги из /v1/finance/balance за 28 дней, кроме уже учтённых (реклама, логистика, эквайринг),
# и делим поровну на каждую прогнозную выкупленную штуку кабинета за те же дни.
DAYS = 28
COUNTED = {'pay_per_click', 'logistics', 'reverse_logistics', 'acquiring', 'courier_client_reinvoice',
           'partner_returns_cancellations_processing', 'delivery_to_handover_place_by_ozon'}


def apply(skus, days, bal):
    """skus — список из D['sku'], bal — {день: {услуга: ₽, расход со знаком минус}}. Меняет маржу на месте, возвращает (₽/шт, всего ₽)."""
    last = days[-DAYS:]
    total = -sum(v for d in last for k, v in bal[d].items() if k not in COUNTED)
    units = sum(sum(s['grid']['vykp'][-len(last):]) for s in skus)
    rate = round(total / units, 2) if units and total > 0 else 0
    for s in skus:
        u, g = s['unit'], s['grid']
        u['other'] = rate
        if not u.get('seb') or 'margp' not in g: continue
        if u.get('margin') is not None:
            u['margin'] = round(u['margin'] - rate, 2)
            u['margin_pct'] = round(u['margin'] / u['price'] * 100, 1) if u.get('price') else None
        for i in range(len(days)):
            g['margp'][i] = round(g['margp'][i] - g['vykp'][i] * rate)
            g['marged'][i] = round(g['marged'][i] - rate)
            if g['vykf'][i]: g['marg'][i] = round(g['marg'][i] - g['vykf'][i] * rate)
    return rate, round(total)
