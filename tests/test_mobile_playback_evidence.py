from __future__ import annotations

from unittest.mock import patch

import pytest

from scripts import mobile_live_journey as journey


CONFIG = {
    "audio_play_locator": {"using": "xpath", "value": ".//play"},
    "audio_pause_locator": {"using": "xpath", "value": ".//pause"},
    "audio_elapsed_locator": {"using": "xpath", "value": ".//elapsed"},
    "audio_elapsed_attribute": "text",
}


class Clock:
    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class Player:
    def __init__(self, clock, mode="good"):
        self.clock, self.mode = clock, mode
        self.playing = False
        self.started = None
        self.clicks = []
        self.parent_ids = []

    def child_elements(self, parent, using, value):
        assert parent == "new_attachment"
        self.parent_ids.append(parent)
        if self.mode == "no_pause" and value == ".//pause":
            return []
        if value == ".//play":
            return ["play"] if not self.playing else []
        if value == ".//pause":
            return ["pause"] if self.playing else []
        if value == ".//elapsed":
            return ["elapsed", "duplicate"] if self.mode == "ambiguous" else ["elapsed"]
        raise AssertionError(value)

    def displayed(self, _):
        return True

    def attribute(self, element, attr):
        assert element == "elapsed" and attr == "text"
        if self.mode == "static_duration":
            return "12:36"
        if self.started is None:
            return "0:00"
        if self.mode == "stalled":
            return "0:00"
        if self.mode == "counter_jump":
            return "0:40"
        if self.mode == "countdown":
            return "0:08" if self.clock.now < 1 else "0:07"
        return f"0:{int(self.clock.now - self.started):02d}"

    def click(self, element):
        self.clicks.append(element)
        if element == "play":
            self.playing = True
            self.started = self.clock.now
        elif element == "pause" and self.mode != "unpausable":
            self.playing = False


def run(player, clock, timeout=5):
    with patch.object(journey.time, "monotonic", clock.monotonic), patch.object(journey.time, "sleep", clock.sleep):
        journey._prove_audio_playback(player, CONFIG, "new_attachment", timeout=timeout)


def test_new_attachment_actual_playback_progress_and_stop():
    clock = Clock(); player = Player(clock)
    run(player, clock)
    assert player.clicks == ["play", "pause"]
    assert clock.now >= 3
    assert not player.playing
    assert player.parent_ids and set(player.parent_ids) == {"new_attachment"}


@pytest.mark.parametrize("mode,error", [
    ("stalled", "PROGRESS_NOT_PROVEN"), ("counter_jump", "CLOCK_INVALID"),
    ("countdown", "CLOCK_INVALID"), ("static_duration", "FRESH_STOPPED_PLAYER_NOT_PROVEN"),
    ("ambiguous", "LOCATOR_AMBIGUOUS"), ("no_pause", "PROGRESS_NOT_PROVEN"),
    ("unpausable", "STOP_NOT_PROVEN"),
])
def test_attachment_alone_or_wrong_clock_cannot_pass(mode, error):
    clock = Clock(); player = Player(clock, mode)
    with pytest.raises(RuntimeError, match=error):
        run(player, clock)


def test_new_attachment_identity_not_old_visible_attachment():
    class Driver:
        def elements(self, *_): return ["old_attachment", "new_attachment"]
        def displayed(self, _): return True
    assert journey._new_audio_attachment(Driver(), ("xpath", "//attachment"), ["old_attachment"]) == "new_attachment"
    with pytest.raises(RuntimeError, match="AMBIGUOUS"):
        journey._new_audio_attachment(Driver(), ("xpath", "//attachment"), [])


def test_unscoped_or_missing_selectors_fail_before_click():
    for value in ("//play", ".//play | //other", ".//../other", None):
        invalid = dict(CONFIG)
        invalid["audio_play_locator"] = {"using": "xpath", "value": value}
        with pytest.raises(RuntimeError, match="RELATIVE_LOCATOR_REQUIRED"):
            journey.playback_config(invalid)
    assert journey._position_seconds("01:02 / 10:20") is None
    assert journey._position_seconds("1:05:02") == 3902
