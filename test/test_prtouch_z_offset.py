# Klipper's configfile.config must hold only what the config files say. Tools
# that write the config (SAVE_CONFIG callers such as Sindri's gateway) compare
# the two to see whether the files changed since Klipper started. PRTouch
# defaults z_offset to 0 when no file sets it, and must not add the option to
# Klipper's config to do so.
import configparser
from unittest import mock

import pytest

from klippy import configfile
from klippy.extras import prtouch


def load(z_offset=None):
    fileconfig = configparser.RawConfigParser()
    fileconfig.add_section("printer")
    fileconfig.add_section("prtouch")
    if z_offset is not None:
        fileconfig.set("prtouch", "z_offset", z_offset)
    printer = mock.MagicMock()
    config = configfile.ConfigWrapper(printer, fileconfig, {}, "prtouch")
    return fileconfig, prtouch.load_config(config)


def test_given_no_z_offset_in_the_files_then_klipper_config_does_not_hold_one():
    fileconfig, _ = load()
    assert not fileconfig.has_option("prtouch", "z_offset")


@pytest.mark.parametrize(
    "z_offset, expected", [(None, 0.0), ("-0.125", -0.125)]
)
def test_given_z_offset_then_the_endstop_and_probe_use_it(z_offset, expected):
    _, wrapper = load(z_offset)
    assert wrapper.get_position_endstop() == expected
    assert wrapper._printer_probe.z_offset == expected
