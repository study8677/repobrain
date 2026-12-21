"""Input-only source snapshots. These are the only files written to checkouts."""

SOURCES = {
    "single": {
        "pickup/holds.py": """\
def reservation_seconds(order):
    if order.cold_chain:
        return 21600
    if order.partner_managed:
        return 172800
    return 172800


def payment_seconds(order):
    return 172800
""",
        "pickup/display.py": """\
def collection_hours(order):
    if order.partner_managed:
        return 48
    return 48


def locker_hours(order):
    return 48
""",
        "pickup/checkout.py": """\
from display import collection_hours, locker_hours
from holds import payment_seconds, reservation_seconds


def checkout(order):
    if not order.paid:
        return payment_seconds(order), "payment pending"
    if order.method == "locker":
        return locker_hours(order) * 3600, f"Locker: {locker_hours(order)}h"
    if order.method == "store":
        hours = 6 if order.cold_chain else collection_hours(order)
        return reservation_seconds(order), f"Store pickup: {hours}h"
    return None, "Delivery"
""",
    },
    "multi": {
        "intake/routes.py": """\
@app.post("/v2/stocktakes/close")
def close_stocktake(event):
    publish(
        "stocktake.closed.v2",
        event,
        namespace="live",
    )


@app.post("/v2/stocktakes/reopen")
def reopen_stocktake(event):
    publish(
        "stocktake.reopened.v2",
        event,
        namespace="live",
    )
""",
        "catalog/consumer.py": """\
@bus.subscribe(
    "stocktake.closed.v2",
    namespace="live",
)
def on_close(event):
    stock.apply_count(event)


@bus.subscribe(
    "stocktake.closed.v1",
    namespace="live",
)
def on_close_legacy(event):
    stock.apply_delta(event)
""",
        "ledger/consumer.py": """\
@bus.subscribe(
    "stocktake.closed.v2",
    namespace="live",
)
def on_close(event):
    audit.record_adjustment(event)
    publish(
        "stocktake.audited.v2",
        event,
        namespace="live",
    )
""",
        "replay/consumer.py": """\
@bus.subscribe(
    "stocktake.closed.v2",
    namespace="replay",
)
def on_close(event):
    simulator.run(event)
""",
    },
}
