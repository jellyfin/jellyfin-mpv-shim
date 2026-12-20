"""Audio output modes: what we hand mpv, and the one combination that must
never happen.

The load-bearing fact behind all of this is that ``audio-spdif`` and a PCM
audio filter are mutually exclusive *per track*, and mpv does not arbitrate
between them. Ask for both and the filter chain fails to build
("unsupported conversion: spdif-ac3 -> floatp"); mpv then plays the file
with no audio output at all -- no error, no fallback to PCM, the clock just
runs in silence. jellyfin-media-player shipped exactly that combination for
S/PDIF + AC3 passthrough.

So the tests that matter here are the negative ones: night mode must clear
passthrough, and the AC3 encoder must never be attached to a track that is
being passed through.
"""

# Run as a script, this is what puts the repo root on sys.path -- without
# it `jellyfin_mpv_shim` resolves to whatever is pip-installed. A no-op
# under `discover`; tests/test_module_paths.py is the guard.
if __name__ == "__main__":
    import os
    import sys

    sys.path.insert(0, os.path.dirname(
        os.path.dirname(os.path.abspath(__file__))))

import sys
import unittest
from unittest import mock

sys.argv = [sys.argv[0]]      # importing the shim reaches args.get_args()

from jellyfin_mpv_shim.player_audio import (  # noqa: E402
    AF_DOWNMIX,
    AUDIO_MODE_CHANNELS,
    AUDIO_PASSTHROUGH_CODECS,
    AudioMixin,
    audio_spdif_codecs,
    audio_wants_ac3_encode,
    downmix_filter,
)

ALL_ON = lambda _codec: True        # noqa: E731
ALL_OFF = lambda _codec: False      # noqa: E731

MODES = ["auto", "stereo", "optical", "hdmi"]


class SpdifCodecsTest(unittest.TestCase):
    def test_auto_and_stereo_pass_nothing_through(self):
        # "Default" means we touch nothing; stereo is a downmix, which is the
        # opposite of handing the receiver an undecoded stream.
        for mode in ("auto", "stereo"):
            self.assertEqual(audio_spdif_codecs(mode, False, ALL_ON), [])

    def test_optical_is_limited_to_what_the_cable_carries(self):
        # S/PDIF has ~1.5 Mbps: AC3 and DTS core fit, nothing else does.
        self.assertEqual(audio_spdif_codecs("optical", False, ALL_ON),
                         ["ac3", "dts"])

    def test_hdmi_offers_the_high_bitrate_formats_too(self):
        codecs = audio_spdif_codecs("hdmi", False, ALL_ON)
        self.assertIn("truehd", codecs)
        self.assertIn("eac3", codecs)
        self.assertIn("dts-hd", codecs)

    def test_unticked_codecs_are_dropped(self):
        only_ac3 = audio_spdif_codecs("hdmi", False, lambda c: c == "ac3")
        self.assertEqual(only_ac3, ["ac3"])

    def test_everything_unticked_is_the_same_as_no_passthrough(self):
        for mode in MODES:
            self.assertEqual(audio_spdif_codecs(mode, False, ALL_OFF), [])

    def test_dts_hd_supersedes_dts(self):
        # mpv: "If both dts and dts-hd are specified, it behaves equivalent to
        # specifying dts-hd only." Drop the redundant entry so the value reads
        # the way it behaves.
        codecs = audio_spdif_codecs("hdmi", False, ALL_ON)
        self.assertIn("dts-hd", codecs)
        self.assertNotIn("dts", codecs)

    def test_dts_survives_when_dts_hd_is_unticked(self):
        codecs = audio_spdif_codecs("hdmi", False, lambda c: c != "dts-hd")
        self.assertIn("dts", codecs)

    def test_night_mode_clears_passthrough_in_every_mode(self):
        # The whole point: a compressor cannot run on a stream we never
        # decoded. If this regresses, night mode silences passthrough content.
        for mode in MODES:
            self.assertEqual(
                audio_spdif_codecs(mode, True, ALL_ON), [],
                "%s still passes through with night mode on" % mode)

    def test_unknown_mode_is_inert(self):
        # A config written by a newer version must not turn passthrough on.
        self.assertEqual(audio_spdif_codecs("quadraphonic", False, ALL_ON), [])


class Ac3EncodeTest(unittest.TestCase):
    """lavcac3enc exists to get surround across an optical cable when the
    track is not already something the cable can carry."""

    def test_never_outside_optical(self):
        # HDMI carries multichannel PCM natively; re-encoding would throw away
        # quality for nothing. auto/stereo have no business encoding either.
        for mode in ("auto", "stereo", "hdmi"):
            self.assertFalse(audio_wants_ac3_encode(mode, "aac", ["ac3"]))

    def test_encodes_a_track_the_cable_cannot_carry(self):
        self.assertTrue(
            audio_wants_ac3_encode("optical", "aac", ["ac3", "dts"]))

    def test_leaves_a_passed_through_track_alone(self):
        # THE regression test. Both at once = silence.
        self.assertFalse(
            audio_wants_ac3_encode("optical", "ac3", ["ac3", "dts"]))
        self.assertFalse(
            audio_wants_ac3_encode("optical", "dts", ["ac3", "dts"]))

    def test_codec_match_is_case_insensitive(self):
        # mpv reports lowercase, but nothing guarantees it.
        self.assertFalse(
            audio_wants_ac3_encode("optical", "AC3", ["ac3", "dts"]))

    def test_unticking_ac3_also_refuses_the_ac3_encoder(self):
        # lavcac3enc emits an IEC61937 AC3 *bitstream*, not PCM
        # (af_lavcac3enc.c sets AF_FORMAT_S_AC3 and defaults tospdif=yes). So
        # a receiver that cannot decode AC3 must not be handed AC3 by the
        # back door. Without this the toggle inverts: untick AC3 and *more*
        # content goes out as AC3 than before.
        self.assertFalse(
            audio_wants_ac3_encode("optical", "ac3", ["dts"], True, False))
        self.assertFalse(
            audio_wants_ac3_encode("optical", "aac", ["dts"], True, False))

    def test_ac3_encoder_allowed_when_ac3_passthrough_is_on(self):
        self.assertTrue(
            audio_wants_ac3_encode("optical", "aac", ["ac3", "dts"], True, True))

    def test_encode_others_off_declines_the_encoder(self):
        # Opt-out for receivers where the AC3 encoder adds audible delay.
        # Those tracks go out as stereo PCM: S/PDIF cannot carry multichannel
        # PCM either, so there is no third option.
        self.assertFalse(audio_wants_ac3_encode(
            "optical", "aac", ["ac3", "dts"], False))
        self.assertFalse(audio_wants_ac3_encode(
            "optical", None, ["ac3", "dts"], False))

    def test_encode_others_off_leaves_passthrough_working(self):
        # Declining the encoder must not disturb the tracks the cable can
        # carry directly -- that is the whole point of still being in optical.
        codecs = audio_spdif_codecs("optical", False, ALL_ON)
        self.assertEqual(codecs, ["ac3", "dts"])
        self.assertFalse(audio_wants_ac3_encode("optical", "ac3", codecs, False))

    def test_encode_others_defaults_to_on(self):
        # Surround over optical is the reason the mode exists.
        self.assertTrue(audio_wants_ac3_encode("optical", "aac", ["ac3"]))

    def test_unknown_codec_gets_encoded(self):
        # No track info yet: encoding is the safe direction. It degrades to a
        # needless re-encode, where the other direction degrades to silence.
        self.assertTrue(audio_wants_ac3_encode("optical", None, ["ac3"]))

    def test_never_both_passthrough_and_encode_for_the_same_track(self):
        """The invariant, stated directly over every combination."""
        codecs = ["ac3", "dts", "eac3", "dts-hd", "truehd", "aac", "flac"]
        # Sweep the passthrough toggles too -- ac3_ok is the axis the
        # "unticking AC3 sends more AC3" bug lived on.
        toggle_sets = [ALL_ON, ALL_OFF, lambda c: c != "ac3",
                       lambda c: c == "ac3"]
        for mode in MODES:
            for night in (False, True):
                for encode in (False, True):
                    for enabled in toggle_sets:
                        spdif = audio_spdif_codecs(mode, night, enabled)
                        for codec in codecs:
                            passed = codec in spdif
                            encoded = audio_wants_ac3_encode(
                                mode, codec, spdif, encode, enabled("ac3"))
                            self.assertFalse(
                                passed and encoded,
                                "%s/%s (night=%s, encode=%s) would both pass "
                                "through and encode"
                                % (mode, codec, night, encode))
                            # The encoder emits AC3, so it may only run when
                            # AC3 passthrough is on.
                            self.assertFalse(
                                encoded and not enabled("ac3"),
                                "%s/%s would emit AC3 with AC3 unticked"
                                % (mode, codec))


class ModeTablesTest(unittest.TestCase):
    def test_auto_sets_no_channel_layout(self):
        # "Default (auto)" is defined by touching nothing.
        self.assertNotIn("auto", AUDIO_MODE_CHANNELS)

    def test_stereo_forces_two_channels(self):
        self.assertEqual(AUDIO_MODE_CHANNELS["stereo"], "2.0")

    def test_surround_modes_fall_back_to_stereo(self):
        # Each layout list must end at 2.0 so a stereo-only sink still works.
        for mode in ("optical", "hdmi"):
            self.assertTrue(AUDIO_MODE_CHANNELS[mode].endswith("2.0"))

    def test_optical_is_a_subset_of_hdmi(self):
        self.assertTrue(set(AUDIO_PASSTHROUGH_CODECS["optical"])
                        <= set(AUDIO_PASSTHROUGH_CODECS["hdmi"]))

    def test_every_codec_has_a_setting_behind_it(self):
        from jellyfin_mpv_shim.conf import Settings

        for codecs in AUDIO_PASSTHROUGH_CODECS.values():
            for codec in codecs:
                key = "audio_passthrough_" + codec.replace("-", "_")
                self.assertIn(key, Settings.__annotations__,
                              "%s has no config key" % codec)


class FakePlayer:
    """Records what apply_audio_settings pushes at mpv.

    Rejects unknown property names. Real python-mpv routes every attribute
    through _set_property and raises on an unknown one, and jsonipc only
    forwards names mpv reported at connect time -- so a fake that accepts
    anything would let a misspelled property pass here and then be swallowed
    at runtime by apply_audio_settings' broad except.

    ``initial`` seeds the properties mpv would report before we touch it
    (i.e. what the user's mpv.conf left behind), so snapshot/restore is
    exercised rather than short-circuited.
    """

    # mpv 0.41 defaults, verified with --no-config.
    DEFAULTS = {
        "audio_channels": "auto-safe",
        "audio_normalize_downmix": False,
        "audio_spdif": "",
        "audio_device": "auto",
        "audio_exclusive": False,
    }

    def __init__(self, initial=None):
        self.props = {}
        self.commands = []
        self.initial = dict(self.DEFAULTS)
        self.initial.update(initial or {})

    #: The playing audio track's channel layout as mpv reports it
    #: (``current-tracks/audio/demux-channels``); None = no audio track.
    track_layout = None

    def __setattr__(self, name, value):
        if name in ("props", "commands", "initial", "track_layout"):
            return object.__setattr__(self, name, value)
        if name not in self.DEFAULTS:
            raise AttributeError("mpv has no property %r" % name)
        self.props[name] = value

    def _get_property(self, name):
        if name == "current-tracks/audio":
            return {"id": 1} if self.track_layout else None
        if name == "current-tracks/audio/demux-channels":
            return self.track_layout
        if name == "af":
            # Shaped like mpv's: a list of filter entries carrying labels.
            return [{"name": "x", "label": label} for label in self.filters]
        attr = name.replace("-", "_")
        if attr in self.props:
            return self.props[attr]
        if attr in self.initial:
            return self.initial[attr]
        raise AttributeError("mpv has no property %r" % name)

    def command(self, *args):
        self.commands.append(args)

    @property
    def filters(self):
        """Labels currently attached, in the order they were added."""
        out = []
        for cmd in self.commands:
            if cmd[:2] == ("af", "remove"):
                label = cmd[2].lstrip("@")
                out = [f for f in out if f != label]
            elif cmd[:2] == ("af", "add"):
                out.append(cmd[2].split(":", 1)[0].lstrip("@"))
        return out


class ApplyAudioSettingsTest(unittest.TestCase):
    """The apply path itself, against a fake mpv."""

    def setUp(self):
        import threading

        from jellyfin_mpv_shim.conf import settings

        self.settings = settings
        self._saved = (settings.audio_mode, settings.audio_night_mode,
                       settings.audio_optical_encode_ac3,
                       settings.audio_passthrough_ac3,
                       settings.audio_device, settings.audio_exclusive)
        # The mixin, not a PlayerManager: these methods touch nothing else on
        # the player, so there is no reason to build one (which needs libmpv
        # and opens a window). PlayerManagerUsesTheMixinTest covers the
        # wiring that this no longer exercises.
        self.pm = AudioMixin()
        # The four attributes PlayerManager.__init__ owns and the mixin reads.
        self.pm._audio_configured = False
        self.pm._audio_snapshot = None
        self.pm._device_snapshot = None
        self.pm._audio_lock = threading.RLock()
        self.pm._player = FakePlayer()

    def tearDown(self):
        (self.settings.audio_mode, self.settings.audio_night_mode,
         self.settings.audio_optical_encode_ac3,
         self.settings.audio_passthrough_ac3,
         self.settings.audio_device,
         self.settings.audio_exclusive) = self._saved

    def apply(self, mode, night=False):
        self.settings.audio_mode = mode
        self.settings.audio_night_mode = night
        self.pm.apply_audio_settings()
        return self.pm._player

    def test_auto_touches_nothing_at_all(self):
        # The contract of "Default": a user who configured audio in their own
        # mpv.conf must not have it overwritten.
        p = self.apply("auto")
        self.assertEqual(p.props, {})
        self.assertEqual(p.commands, [])

    def test_stereo_forces_the_layout_and_normalizes(self):
        p = self.apply("stereo")
        self.assertEqual(p.props["audio_channels"], "2.0")
        self.assertTrue(p.props["audio_normalize_downmix"])
        self.assertEqual(p.props["audio_spdif"], "")

    def test_hdmi_sets_passthrough(self):
        p = self.apply("hdmi")
        self.assertIn("truehd", p.props["audio_spdif"])
        self.assertFalse(p.props["audio_normalize_downmix"])

    def test_night_mode_attaches_the_filter(self):
        p = self.apply("hdmi", night=True)
        self.assertIn("jfnight", p.filters)
        # ...and drops passthrough with it.
        self.assertEqual(p.props["audio_spdif"], "")

    def test_switching_night_mode_off_removes_the_filter(self):
        self.apply("hdmi", night=True)
        p = self.apply("hdmi", night=False)
        self.assertNotIn("jfnight", p.filters)
        self.assertIn("truehd", p.props["audio_spdif"])

    def test_returning_to_auto_undoes_what_we_applied(self):
        """The fast path must not strand settings from a previous mode.

        Skipping the work in auto mode unconditionally would leave a forced
        channel layout, passthrough and the night-mode filter attached with
        no way to switch them off short of a restart.
        """
        self.apply("hdmi", night=True)
        p = self.apply("auto", night=False)
        self.assertEqual(p.props["audio_spdif"], "")
        self.assertEqual(p.props["audio_channels"], "auto-safe")
        self.assertFalse(p.props["audio_normalize_downmix"])
        self.assertEqual(p.filters, [])

    def test_night_mode_in_auto_restores_the_users_mpv_conf(self):
        """Regression: night mode used to permanently clobber mpv.conf.

        Night mode forces the slow path even in auto mode (it has to clear
        passthrough). Writing hardcoded defaults there discarded an
        audio-spdif the user had set themselves, and because _audio_configured
        was then True, turning night mode back off re-wrote the defaults
        instead of restoring -- unrecoverable short of a restart.
        """
        self.pm._player = FakePlayer({"audio_spdif": "ac3,dts",
                                      "audio_channels": "7.1,5.1,2.0"})
        p = self.apply("auto", night=True)
        # Passthrough has to go while night mode is on -- a PCM filter cannot
        # sit downstream of a compressed stream.
        self.assertEqual(p.props["audio_spdif"], "")
        self.assertIn("jfnight", p.filters)
        # ...but the layout the user chose is not ours to change.
        self.assertEqual(p.props["audio_channels"], "7.1,5.1,2.0")

        p = self.apply("auto", night=False)
        self.assertEqual(p.props["audio_spdif"], "ac3,dts")
        self.assertEqual(p.props["audio_channels"], "7.1,5.1,2.0")
        self.assertEqual(p.filters, [])

    def test_returning_to_auto_restores_rather_than_defaults(self):
        self.pm._player = FakePlayer({"audio_spdif": "truehd"})
        self.apply("stereo")
        p = self.apply("auto")
        self.assertEqual(p.props["audio_spdif"], "truehd")

    def test_optical_attaches_the_encoder_for_a_non_passthrough_track(self):
        # The only mode with per-track logic, and the only one that can build
        # a chain mpv refuses. Exercises _mpv_property and the encoder branch.
        self.pm._mpv_property = lambda prop: "aac"
        p = self.apply("optical")
        self.assertEqual(p.props["audio_spdif"], "ac3,dts")
        self.assertIn("jfac3", p.filters)

    def test_optical_leaves_a_passed_through_track_alone(self):
        self.pm._mpv_property = lambda prop: "ac3"
        p = self.apply("optical")
        self.assertEqual(p.props["audio_spdif"], "ac3,dts")
        self.assertNotIn("jfac3", p.filters)

    def test_an_unset_device_is_not_touched_at_all(self):
        """Unset means untouched, not "auto".

        Someone whose mpv.conf already selects a device must not have it
        overwritten by a setting they never filled in — the same contract
        audio_mode's "auto" has.
        """
        self.settings.audio_device = None
        self.settings.audio_exclusive = False
        p = self.apply("auto")
        self.assertNotIn("audio_device", p.props)
        self.assertNotIn("audio_exclusive", p.props)

    def test_a_chosen_device_is_applied_in_every_mode(self):
        """Including "auto". The device is not a property of the mode: "leave
        my audio alone" and "use the S/PDIF card" are a reasonable pair, and
        passthrough is exactly the case that needs the second."""
        self.settings.audio_device = "alsa/iec958:CARD=X,DEV=0"
        for mode in ("auto", "stereo", "optical", "hdmi"):
            self.pm._player = FakePlayer()
            self.pm._device_snapshot = None
            self.pm._audio_snapshot = None
            self.pm._audio_configured = False
            p = self.apply(mode)
            self.assertEqual(p.props.get("audio_device"),
                             "alsa/iec958:CARD=X,DEV=0",
                             "device not applied in %s mode" % mode)

    def test_going_back_to_default_restores_what_was_there(self):
        """Otherwise the only way back from a device chosen once is to edit
        the config by hand."""
        self.pm._player = FakePlayer({"audio_device": "auto"})
        self.settings.audio_device = "alsa/iec958:CARD=X,DEV=0"
        self.apply("auto")
        self.settings.audio_device = None
        p = self.apply("auto")
        self.assertEqual(p.props.get("audio_device"), "auto")

    def test_default_still_works_on_the_run_after_one_was_chosen(self):
        """The reported bug, and the reason the device is applied live only.

        A fresh mpv with the setting already saved: if construction had also
        applied it, the snapshot taken here would record OUR value as the
        original, and choosing Default would restore the device it was trying
        to leave. Reproduced by starting from a player whose device is
        whatever mpv/mpv.conf says, which is what not passing it at
        construction guarantees.
        """
        self.settings.audio_device = "alsa/iec958:CARD=X,DEV=0"
        # A brand-new mpv, as after a restart. Its device is mpv's own,
        # because build_mpv_options does not pass ours.
        self.pm._player = FakePlayer({"audio_device": "auto"})
        self.pm._device_snapshot = None
        self.apply("auto")
        self.assertEqual(self.pm._player.props.get("audio_device"),
                         "alsa/iec958:CARD=X,DEV=0")
        # ...and now Default, with no restart in between.
        self.settings.audio_device = None
        p = self.apply("auto")
        self.assertEqual(p.props.get("audio_device"), "auto",
                         "Default restored the device it was leaving")

    def test_exclusive_is_applied_and_cleared(self):
        self.settings.audio_exclusive = True
        p = self.apply("auto")
        self.assertTrue(p.props.get("audio_exclusive"))
        self.settings.audio_exclusive = False
        p = self.apply("auto")
        self.assertFalse(p.props.get("audio_exclusive"))

    def test_optical_with_nothing_loaded_does_not_attach_the_encoder(self):
        """No stub: mpv has no current audio track, as at _init_mpv time.

        apply_audio_settings runs once per mpv instance from _init_mpv, and
        again from the in-player menu with nothing playing. It used to ask
        the per-track question anyway, get the unreadable-codec answer (yes,
        encode) and attach lavcac3enc to an idle player -- so the next AC3
        file to load built the one chain the whole module exists to avoid,
        and mpv reported it and dropped the filter:

            swresample: unsupported conversion: spdif-ac3 -> floatp
            af: Disabling filter jfac3 because it has failed.

        Reported from the 2026-07-25 smoke test.
        """
        p = self.apply("optical")
        self.assertEqual(p.props["audio_spdif"], "ac3,dts")
        self.assertNotIn("jfac3", p.filters)

    def test_a_track_whose_codec_is_unreadable_still_gets_the_encoder(self):
        """The distinction the fix rests on: "no track" is not "unknown
        codec". A track that exists but will not say what it is keeps the
        old, deliberate answer -- a needless re-encode beats losing
        surround (see Ac3EncodeTest.test_unknown_codec_gets_encoded)."""
        real = self.pm._mpv_property

        def stub(prop):
            if prop == "current-tracks/audio":
                return {"id": 1}
            if prop == "current-tracks/audio/codec":
                return None
            return real(prop)

        self.pm._mpv_property = stub
        p = self.apply("optical")
        self.assertIn("jfac3", p.filters)

    def test_optical_refuses_the_encoder_when_ac3_is_unticked(self):
        self.settings.audio_passthrough_ac3 = False
        self.pm._mpv_property = lambda prop: "aac"
        p = self.apply("optical")
        self.assertNotIn("jfac3", p.filters)
        self.assertNotIn("ac3", p.props["audio_spdif"])

    def test_no_pointless_af_remove_for_an_unattached_filter(self):
        """mpv logs a warning for `af remove` of an absent label, and the
        shim surfaces those -- so an unconditional remove put two warnings in
        the log on every night-mode toggle."""
        p = self.apply("auto", night=True)
        removes = [c for c in p.commands if c[:2] == ("af", "remove")]
        self.assertEqual(removes, [],
                         "removed filters that were never attached")
        self.assertIn("jfnight", p.filters)

        p = self.apply("auto", night=False)
        # Now it *is* attached, so exactly one real removal is expected.
        removes = [c for c in p.commands if c[:2] == ("af", "remove")]
        self.assertEqual(removes, [("af", "remove", "@jfnight")])
        self.assertEqual(p.filters, [])

    def test_leaving_optical_drops_the_ac3_encoder(self):
        self.settings.audio_mode = "optical"
        self.settings.audio_night_mode = False
        self.pm._player.commands.append(("af", "add", "@jfac3:lavcac3enc"))
        p = self.apply("hdmi")
        self.assertNotIn("jfac3", p.filters)


class SettingsFormTest(unittest.TestCase):
    """The passthrough toggles are shown per mode; a hidden one must not
    reappear somewhere else in the form."""

    def setUp(self):
        from jellyfin_mpv_shim.conf import settings
        from jellyfin_mpv_shim.mpvtk_browser import config

        self.cfg = config
        self.settings = settings
        self._saved = settings.audio_mode

    def tearDown(self):
        self.settings.audio_mode = self._saved

    def _keys(self):
        return {k for _t, keys in self.cfg.sections() for k in keys}

    def test_no_passthrough_toggles_in_auto_or_stereo(self):
        for mode in ("auto", "stereo"):
            self.settings.audio_mode = mode
            self.assertEqual(self.cfg.visible_passthrough_keys(), [])

    def test_optical_offers_only_ac3_and_dts(self):
        self.settings.audio_mode = "optical"
        self.assertEqual(self.cfg.visible_passthrough_keys(),
                         ["audio_passthrough_ac3", "audio_passthrough_dts"])

    def test_hdmi_offers_all_five(self):
        self.settings.audio_mode = "hdmi"
        self.assertEqual(len(self.cfg.visible_passthrough_keys()), 5)

    def test_hidden_toggles_do_not_leak_into_advanced(self):
        # sections() puts anything uncurated under "Advanced"; a key filtered
        # out of the Audio group must not resurface there.
        for mode in MODES:
            self.settings.audio_mode = mode
            shown = set(self.cfg.visible_passthrough_keys())
            for _codec, key in self.cfg.AUDIO_PASSTHROUGH_KEYS:
                if key not in shown:
                    self.assertNotIn(key, self._keys(),
                                     "%s leaked in %s mode" % (key, mode))

    def test_encode_toggle_is_offered_in_optical_only(self):
        for mode in MODES:
            self.settings.audio_mode = mode
            offered = "audio_optical_encode_ac3" in self._keys()
            self.assertEqual(offered, mode == "optical",
                             "encode toggle visibility wrong in %s" % mode)

    def test_mode_only_keys_do_not_leak_into_advanced(self):
        for mode in MODES:
            if mode == "optical":
                continue
            self.settings.audio_mode = mode
            self.assertNotIn("audio_optical_encode_ac3", self._keys())

    def test_mode_and_night_mode_are_always_offered(self):
        for mode in MODES:
            self.settings.audio_mode = mode
            keys = self._keys()
            self.assertIn("audio_mode", keys)
            self.assertIn("audio_night_mode", keys)

    def test_retired_audio_output_key_is_gone(self):
        from jellyfin_mpv_shim.conf import Settings

        self.assertNotIn("audio_output", Settings.__annotations__)


class DeviceProfileChannelsTest(unittest.TestCase):
    """MaxAudioChannels in the device profile.

    This has drifted twice from values copied without checking: 6 from Kodi's
    profile, and 2 for live TV. Both silently capped audio, because the field
    does not stop a transcode -- it caps the audio *inside* one. At
    StreamBuilder.cs's channelsExceedsLimit, a track above the limit stops
    being eligible for stream-copy and gets re-encoded and downmixed instead.

    Downmixing is the client's job here (see audio_mode), so the profile
    should not ask the server to do it.
    """

    def _video_transcode_profiles(self, **kw):
        from jellyfin_mpv_shim.utils import get_profile

        return [p for p in get_profile(**kw)["TranscodingProfiles"]
                if p.get("Type") == "Video"]

    def test_video_transcodes_allow_full_surround(self):
        for profile in self._video_transcode_profiles():
            self.assertEqual(profile["MaxAudioChannels"], "8")

    def test_every_video_transcode_profile_is_covered(self):
        # Guards the assertion above against a second video profile being
        # added later with a lower cap, which is how the old is_tv entry
        # ended up carrying "2" unnoticed.
        profiles = self._video_transcode_profiles()
        self.assertTrue(profiles)
        for profile in profiles:
            self.assertIn("MaxAudioChannels", profile)

    def test_direct_play_declares_no_channel_limit(self):
        # A channel condition here *would* force a transcode. The wildcard
        # direct-play profiles must stay unconditional.
        from jellyfin_mpv_shim.utils import get_profile

        for profile in get_profile()["DirectPlayProfiles"]:
            self.assertNotIn("MaxAudioChannels", profile)


class TheMixinDoesNotCaptureTheBackendTest(unittest.TestCase):
    """``is_using_ext_mpv`` / ``_mpv_errors`` must stay per-call imports.

    Hoisting them to module scope is the obvious tidy-up and it breaks the
    integration harness: it swaps a fake mpv in and out by evicting modules
    from ``sys.modules``, and a module that bound the values at import time
    keeps handing back the stale backend. That reached the whole-suite leg as
    "real-mpv smoke test is bound to FakeMPV" and nothing else caught it, so
    it is pinned here where the cost of finding out is a second rather than a
    full matrix run.
    """

    def test_importing_it_pulls_in_neither_player_nor_a_backend(self):
        import subprocess

        code = ("import sys; sys.argv=[sys.argv[0]];"
                "import jellyfin_mpv_shim.player_audio;"
                "bad=[m for m in ('jellyfin_mpv_shim.player','mpv',"
                "'python_mpv_jsonipc') if m in sys.modules];"
                "print(','.join(bad))")
        out = subprocess.run([sys.executable, "-c", code],
                             capture_output=True, text=True, timeout=120)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(out.stdout.strip(), "",
                         "player_audio captured the backend at import time")


class PlayerManagerUsesTheMixinTest(unittest.TestCase):
    """The one thing testing against AudioMixin directly cannot see.

    Everything above drives the mixin, so it would all still pass if
    PlayerManager stopped inheriting it and the audio settings silently
    stopped being applied to real playback.
    """

    def test_the_player_inherits_it_and_the_methods_resolve_to_it(self):
        from jellyfin_mpv_shim.player import PlayerManager

        self.assertTrue(issubclass(PlayerManager, AudioMixin))
        for name in ("apply_audio_settings", "apply_audio_filters",
                     "set_night_mode", "_mpv_property", "_set_af"):
            self.assertIs(getattr(PlayerManager, name),
                          getattr(AudioMixin, name),
                          "%s is no longer the mixin's" % name)

    def test_init_still_creates_the_state_the_mixin_reads(self):
        # The mixin reads four attributes it does not own. __init__ setting
        # them is what makes the inheritance valid.
        import inspect

        from jellyfin_mpv_shim.player import PlayerManager

        src = inspect.getsource(PlayerManager.__init__)
        for attr in ("_audio_configured", "_audio_snapshot", "_audio_lock"):
            self.assertIn("self.%s" % attr, src)




class DownmixFilterTest(unittest.TestCase):
    """#865: the Jellyfin server's own downmix algorithms, client-side."""

    def test_the_servers_filter_for_the_layout(self):
        self.assertEqual(
            downmix_filter("dave750", "5.1"),
            "lavfi=[pan=stereo|c0=0.5*c2+0.707*c0+0.707*c4+0.5*c3"
            "|c1=0.5*c2+0.707*c1+0.707*c5+0.5*c3]")

    def test_a_side_variant_with_the_same_positions_takes_the_pan(self):
        # The pan indexes channels; mpv's bare 5.1/5.0/quad put the
        # surround pair at the back, at the same indices.
        for algorithm, layout, bare in (("dave750", "5.1(side)", "5.1"),
                                        ("ac4", "5.0(side)", "5.0"),
                                        ("rfc7845", "quad(side)", "quad")):
            self.assertEqual(downmix_filter(algorithm, layout),
                             downmix_filter(algorithm, bare), layout)
            self.assertIsNotNone(downmix_filter(algorithm, layout))

    def test_a_layout_with_channels_elsewhere_gets_mpvs_mix(self):
        # The server's suffix-stripping would mis-mix these; deliberately
        # not matched (docs/do-not-fix.md).
        for layout in ("6.1(back)", "3.0(back)", "7.1(wide)",
                       "7.1(wide-side)", "5.1(alsa)"):
            self.assertIsNone(downmix_filter("rfc7845", layout), layout)

    def test_mpvs_own_and_unmapped_layouts_get_no_filter(self):
        self.assertIsNone(downmix_filter("mpv", "5.1"))
        self.assertIsNone(downmix_filter("dave750", "stereo"))
        self.assertIsNone(downmix_filter("dave750", "3.0"))   # not in its table
        self.assertIsNone(downmix_filter("nonsense", "5.1"))
        self.assertIsNone(downmix_filter("rfc7845", None))


class ApplyDownmixTest(unittest.TestCase):
    """The decision is per track, and re-made on every file load and track
    change, because an af outlives the queue item it was attached for."""

    def setUp(self):
        import threading

        from jellyfin_mpv_shim.conf import settings

        self.settings = settings
        for key in ("audio_mode", "audio_night_mode", "audio_downmix"):
            self.addCleanup(setattr, settings, key, getattr(settings, key))
        self.pm = AudioMixin()
        self.pm._audio_configured = False
        self.pm._audio_snapshot = None
        self.pm._device_snapshot = None
        self.pm._audio_lock = threading.RLock()
        self.pm._player = FakePlayer()

    def apply(self, mode):
        self.settings.audio_mode = mode
        self.settings.audio_night_mode = False
        self.pm.apply_audio_settings()
        return self.pm._player

    def test_only_in_stereo_mode_and_only_for_a_mapped_layout(self):
        self.settings.audio_downmix = "rfc7845"
        p = self.pm._player
        p.track_layout = "5.1(side)"
        self.apply("stereo")
        self.assertIn(AF_DOWNMIX, p.filters)
        added = [c for c in p.commands if c[:2] == ("af", "add")
                 and c[2].startswith("@" + AF_DOWNMIX)]
        self.assertEqual(added[-1][2], "@%s:%s" % (
            AF_DOWNMIX, downmix_filter("rfc7845", "5.1")))
        for _ in range(3):              # next item is stereo: it comes off
            p.track_layout = "stereo"
            self.pm.apply_audio_filters()
            self.assertNotIn(AF_DOWNMIX, p.filters)
            p.track_layout = "7.1"      # and back on for the one after
            self.pm.apply_audio_filters()
            self.assertIn(AF_DOWNMIX, p.filters)

    def test_leaving_stereo_mode_takes_it_off(self):
        self.settings.audio_downmix = "ac4"
        self.pm._player.track_layout = "5.1"
        self.apply("stereo")
        self.assertIn(AF_DOWNMIX, self.pm._player.filters)
        self.apply("hdmi")
        self.assertNotIn(AF_DOWNMIX, self.pm._player.filters)

    def test_nothing_wanted_and_an_unreadable_chain_sends_nothing(self):
        """Runs on every filter decision, idle and shutdown included. An af
        chain that cannot be read (a dead handle) must not become an
        unconditional `af remove`: on libmpv a command after terminate is a
        SIGSEGV, which killed the app before its restart could run."""
        p = self.pm._player
        p.track_layout = None
        with mock.patch.object(AudioMixin, "_attached_af_labels",
                               return_value=None):
            for mode in ("stereo", "auto", "hdmi"):
                p.commands.clear()
                self.settings.audio_mode = mode
                self.pm.apply_audio_filters()
                self.assertEqual(
                    [c for c in p.commands if AF_DOWNMIX in str(c)], [], mode)

    def test_the_default_adds_nothing(self):
        self.pm._player.track_layout = "5.1"
        self.apply("stereo")
        self.assertNotIn(AF_DOWNMIX, self.pm._player.filters)

if __name__ == "__main__":
    unittest.main()
