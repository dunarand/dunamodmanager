import pytest

from dunamodmanager.core.models.enums import ModStatus
from dunamodmanager.gui.models import ModItem


@pytest.mark.parametrize("from_snapshot", [True, False])
def test_repair_changes_notify_status_sort_order(from_snapshot):
    item = ModItem(
        mod_uid="test_mod",
        active_file_name="test.zip",
        files=[{"file_name": "test.zip", "status": ModStatus.ENABLED}],
    )
    sort_values = []
    item.connect(
        "notify::status-sort-order", lambda row, _: sort_values.append(row.status_sort_order)
    )

    for needs_repair in (True, True, False):
        if from_snapshot:
            item.update_from_dict({"needs_repair": needs_repair})
        else:
            item.needs_repair = needs_repair

    assert sort_values == [-1, 0]


def test_refresh_derived_fields_notifies_changes_from_an_in_place_file_edit():
    item = ModItem(
        mod_uid="test_mod",
        active_file_name="test.zip",
        files=[{"file_name": "test.zip", "status": ModStatus.ENABLED}],
    )
    observed = []
    item.connect("notify::active-status", lambda row, _: observed.append(row.active_status))

    item.files[0]["status"] = ModStatus.DISABLED
    item.refresh_derived_fields()
    item.refresh_derived_fields()

    assert item.status_sort_order == 1
    assert observed == [ModStatus.DISABLED]
