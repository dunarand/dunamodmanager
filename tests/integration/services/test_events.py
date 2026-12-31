"""Unit tests for the in-process EventBus and domain events."""

from dunamodmanager.core.events import EventBus, GameSelected, ModStatusChanged


def test_event_bus_publish_subscribe():
    bus = EventBus()
    received_events = []

    def handler(evt: ModStatusChanged):
        received_events.append(evt)

    unsubscribe = bus.subscribe(ModStatusChanged, handler)

    evt1 = ModStatusChanged(
        game_id="test_game",
        mod_uid=_fixture_uid("100"),
        old_status="Downloaded",
        new_status="Enabled",
    )
    bus.publish(evt1)
    assert len(received_events) == 1
    assert received_events[0] == evt1

    # Publish unrelated event
    bus.publish(GameSelected(game_id="test_game"))
    assert len(received_events) == 1

    # Unsubscribe
    unsubscribe()
    bus.publish(evt1)
    assert len(received_events) == 1


def test_event_bus_unsubscribe_suppresses_queued_ui_dispatch():
    import gi

    gi.require_version("GLib", "2.0")
    from gi.repository import GLib

    bus = EventBus()
    received_cancelled: list[GameSelected] = []
    received_active: list[GameSelected] = []

    unsub_cancelled = bus.subscribe(GameSelected, received_cancelled.append, dispatch_to_ui=True)
    unsub_active = bus.subscribe(GameSelected, received_active.append, dispatch_to_ui=True)
    try:
        evt = GameSelected(game_id="test_game")
        bus.publish(evt)
        # Unsubscribe before the GLib main loop drains the queued idle callback.
        unsub_cancelled()

        ctx = GLib.MainContext.default()
        for _ in range(100):
            if not ctx.pending():
                break
            ctx.iteration(False)

        assert received_cancelled == []
        assert received_active == [evt]
    finally:
        unsub_cancelled()
        unsub_active()


def test_event_bus_duplicate_handler_unsubscribes_only_targeted_registration():
    bus = EventBus()
    received: list[GameSelected] = []

    def handler(evt: GameSelected) -> None:
        received.append(evt)

    unsub_first = bus.subscribe(GameSelected, handler)
    unsub_second = bus.subscribe(GameSelected, handler)

    evt = GameSelected(game_id="test_game")
    bus.publish(evt)
    assert len(received) == 2

    # Removing the first registration twice must leave the second registration intact.
    unsub_first()
    unsub_first()
    bus.publish(evt)
    assert len(received) == 3

    unsub_second()
    bus.publish(evt)
    assert len(received) == 3


def _fixture_uid(label):
    from uuid import NAMESPACE_URL, uuid5

    return str(uuid5(NAMESPACE_URL, "dmm-test:" + label))
