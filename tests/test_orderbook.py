from poly_btc5m.models import OrderBook, PriceLevel


def test_orderbook_sorting_and_depth_vwap():
    # Intentionally unsorted (mimicking Polymarket CLOB REST descending asks)
    book = OrderBook(
        token_id="tok1",
        bids=[PriceLevel(0.45, 20), PriceLevel(0.49, 10)],
        asks=[PriceLevel(0.55, 50), PriceLevel(0.51, 5), PriceLevel(0.52, 10)],
    )
    book.normalize()
    assert book.best_bid == 0.49
    assert book.best_ask == 0.51
    assert abs(book.mid_price - 0.50) < 1e-9

    filled, vwap = book.simulate_buy_depth(10.0)
    assert filled == 10.0
    # 5 @ 0.51 + 5 @ 0.52 = 5.15 / 10 = 0.515
    assert abs(vwap - 0.515) < 1e-9
