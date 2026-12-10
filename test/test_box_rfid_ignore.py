# Slots A/B and C/D of a CFS share an RFID reader. A read for a slot whose
# spool has no tag can return the partner's tag, even when the partner's spool
# is not fed in (seen on a K2 Plus: slot 3, no tag, took slot 4's Creality
# Hyper ABS). A slot marked with _BOX_SET_RFID_IGNORE never takes a tag.
import pathlib
import sys

import pytest

# box.py imports its siblings as extras.*, as Klipper loads it.
sys.path.insert(0, str(pathlib.Path(__file__).parents[1] / "klippy"))
from extras import box as box_module  # noqa: E402
from extras import box_protocol  # noqa: E402

RECORD = "A" * 40  # a 40-character tag record, as the CFS returns it
FIELDS = {"mat_id": "103001", "color": "0FFFFFF", "reserve": "000000"}


class Store:
    def __init__(self):
        self.runtime = {}

    def setting(self, name, default=None):
        return self.runtime.get(name, default)

    def set_setting(self, name, value):
        self.runtime[name] = value

    def rfid_mapping(self, code):
        return None


class Gcode:
    class error(Exception):
        pass

    def __init__(self):
        self.messages = []

    def respond_info(self, msg):
        self.messages.append(msg)


class Gcmd(Gcode):
    def __init__(self, **params):
        super().__init__()
        self.params = params

    def get_int(self, name, default=None, minval=None, maxval=None):
        return (
            int(self.params.get(name, default))
            if name in self.params
            else default
        )


def reply(cls, status=box_protocol.STATUS_OK, **values):
    return cls(
        address=1, command=0, status=status, payload=b"", raw=b"", **values
    )


class Driver:
    """A CFS whose reader holds a tag record for every slot asked about."""

    def __init__(self):
        self.remaining_asked = []

    def query_rfid_records(self, mask=0x0F, timeout=None):
        names = box_protocol.RFID_SLOT_NAMES
        chosen = [n for i, n in enumerate(names) if mask & (1 << i)]
        return reply(
            box_protocol.RfidRecordsReply,
            records={n: RECORD for n in chosen},
            fields={n: dict(FIELDS) for n in chosen},
        )

    def query_rfid_remaining(self, mask=0x0F, timeout=None):
        self.remaining_asked.append(mask)
        names = box_protocol.RFID_SLOT_NAMES
        return reply(
            box_protocol.RfidRemainingReply,
            values={n: 3 for i, n in enumerate(names) if mask & (1 << i)},
        )


@pytest.fixture
def box():
    b = box_module.Box.__new__(box_module.Box)
    b.store = Store()
    b.gcode = Gcode()
    b.drivers = {1: Driver()}
    b.rfid_percent = {}
    b.unknown_rfid = {}
    b.rfid_pending = set()
    b.rfid_snapshot = {}
    b.rfid_seen_invalid = set()
    b.spoolman_tokens = {}
    b.applied = []
    b.set_profile = lambda slot, profile: b.applied.append(slot)
    b._ensure_material = lambda material, target: None
    return b


def ignore(box, slot, enable=1):
    box.cmd_rfid_ignore(Gcmd(SLOT=slot, ENABLE=enable))


def test_a_slot_can_be_marked_as_holding_no_tag(box):
    ignore(box, 2)
    assert box.rfid_ignored_slots == {2}
    assert box.store.runtime["rfid_ignored_slots"] == [2]
    ignore(box, 2, enable=0)
    assert box.rfid_ignored_slots == set()


def test_only_physical_slots_can_be_marked(box):
    with pytest.raises(Gcode.error):
        ignore(box, 4)  # the external spool
    with pytest.raises(Gcode.error):
        ignore(box, 9)  # a box that is not there


def test_a_tag_read_for_a_no_tag_slot_is_not_applied(box):
    ignore(box, 2)
    box.rfid_percent[2] = 3
    assert box._apply_rfid_record(2, RECORD, dict(FIELDS)) is False
    assert box.applied == []
    assert 2 not in box.rfid_percent


def test_a_tag_read_for_another_slot_is_still_applied(box):
    ignore(box, 2)
    assert box._apply_rfid_record(0, RECORD, dict(FIELDS)) is True
    assert box.applied == [0]


def test_a_profile_from_a_tag_is_not_applied_to_a_no_tag_slot(box):
    ignore(box, 2)
    assert box._apply_rfid_profile(2, dict(FIELDS)) is None
    assert box.applied == []


def test_startup_reads_skip_no_tag_slots(box):
    ignore(box, 2)
    box._require_reply = lambda r, context: r
    # Every present slot lacks a record, so each would be read but slot 3.
    box.drivers[1].query_rfid_records = lambda mask, timeout=None: reply(
        box_protocol.RfidRecordsReply, records={}, fields={}
    )
    assert box._unread_rfid(1, box.drivers[1], 0b0111) == 0b0011


def test_an_insertion_into_a_no_tag_slot_is_not_watched(box):
    ignore(box, 2)
    box.store.set_setting("rfid_insert_reading_enabled", True)
    box._snapshot_rfid_cache = lambda slot: None
    box._invalidate_spoolman = lambda slot: None
    box._rfid_inserted(2)
    box._rfid_inserted(1)
    assert box.rfid_pending == {1}


def test_a_no_tag_slot_shows_no_remaining_percent(box):
    ignore(box, 2)
    box.rfid_percent[2] = 3
    box._mirror_rfid_remaining(1, box.drivers[1], 0b0111)
    assert box.drivers[1].remaining_asked == [0b0011]
    assert box.rfid_percent == {0: 3, 1: 3}


def test_the_status_lists_no_tag_slots(box):
    ignore(box, 3)
    ignore(box, 2)
    assert sorted(box.rfid_ignored_slots) == [2, 3]
