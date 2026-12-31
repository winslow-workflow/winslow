"""The history pane keeps no card that did not compose: a batch event can
arrive while the pane is removed or the app exits, and the mount then takes
no widget."""

import asyncio
import time
from types import SimpleNamespace

from textual.app import App
from textual.screen import Screen

from winslow.task.status import TaskStatus
from winslow.ui.builtin_plugins.workflow.history import (
    BatchCard,
    BatchView,
    HistoryPane,
)
from winslow.ui.workflow_events import BatchCreated, ExecutionStatusChanged


def batch_info(uuid):
    return SimpleNamespace(
        uuid=uuid,
        action="RUN",
        status="RUNNING",
        task_count=2,
        tasks={"alpha": "Alpha", "beta": "Beta"},
        options={},
        created_at=time.time(),
        started_at=None,
        completed_at=None,
        user=None,
        credential=None,
        credential_id=None,
    )


class PaneScreen(Screen):
    permission_scope = None

    def compose(self):

        def no_history(before=None):
            return ()

        client = SimpleNamespace(history=no_history)
        yield HistoryPane(client, {})


class PaneApp(App):
    def on_mount(self):
        self.push_screen(PaneScreen())


def test_a_card_that_never_composed_has_a_title():
    """An event can refresh the title of a card before its compose ran."""
    card = BatchCard(BatchView.from_batch_info(batch_info("0123456789")), {})

    card.refresh_title()

    assert card.border_title.startswith(" RUN  ·  ")
    assert "  ·  01234567  ·  " in card.border_title
    assert card.border_title.endswith("  ·  RUNNING ")


def test_a_batch_created_during_the_removal_of_the_pane_registers_no_card():
    async def run():
        app = PaneApp()
        async with app.run_test() as pilot:
            await pilot.pause()
            pane = app.screen.query_one(HistoryPane)
            pane.post_message(BatchCreated(batch_info("late")))
            pane.post_message(
                ExecutionStatusChanged("late", "alpha", TaskStatus.RUNNING)
            )
            pane.remove()
            await pilot.pause()
            return pane

    pane = asyncio.run(run())

    assert pane._cards == {}


def test_the_removal_of_the_pane_at_any_step_of_a_card_mount_raises_nothing():
    """The steps are turns of the event loop between the event and the
    removal: at each one the card and its rows are composed to another depth."""

    async def run(steps):
        app = PaneApp()
        # run_test raises what a handler of the app raised.
        async with app.run_test() as pilot:
            await pilot.pause()
            pane = app.screen.query_one(HistoryPane)
            pane.post_message(BatchCreated(batch_info("late")))
            pane.post_message(
                ExecutionStatusChanged("late", "alpha", TaskStatus.RUNNING)
            )
            for _ in range(steps):
                await asyncio.sleep(0)
            pane.remove()
            await pilot.pause()

    for steps in range(8):
        asyncio.run(run(steps))


def test_an_empty_history_and_a_batch_without_outcomes_show_a_message():
    async def run():
        app = PaneApp()
        async with app.run_test() as pilot:
            await pilot.pause()
            pane = app.screen.query_one(HistoryPane)
            assert len(pane.query("#no-batches")) == 1

            info = batch_info("stored")
            info.tasks = {}
            pane.post_message(BatchCreated(info))
            await pilot.pause()
            card = pane.query_one(BatchCard)
            assert len(pane.query("#no-batches")) == 0
            assert len(card.query(".no-outcomes")) == 1

            pane._apply_visibility()
            assert card.display
            pane._hide_completed = True
            pane._apply_visibility()
            assert not card.display

    asyncio.run(run())
