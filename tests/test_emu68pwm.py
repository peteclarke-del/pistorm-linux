"""The jack audio driver: where it is offered and what it places."""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pistorm_imager.core import machines, packages          # noqa: E402
from pistorm_imager.core.machines import Pi                 # noqa: E402

LAYOUT = (
    "Emu68PWM/COPYING",
    "Emu68PWM/Devs/AHI/emu68pwm.audio",
    "Emu68PWM/Devs/AudioModes/Emu68PWM",
    "Emu68PWM/Emu68PWM-Mixer",
    "Emu68PWM/Emu68PWM.guide",
    "Emu68PWM/Libs/arm-intc.library",
    "Emu68PWM/PWMDiag",
    "Emu68PWM/PWMTest",
)


class Emu68PWM(unittest.TestCase):
    def setUp(self):
        self.pwm = packages.CATALOGUE_BY_KEY["emu68pwm"]

    def fetched(self, pi):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "unpacked"
            for name in LAYOUT:
                path = root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b"x")
            with mock.patch.object(packages, "download_archive",
                                   return_value=Path(tmp) / "a.lha"), \
                    mock.patch.object(packages, "unpack", return_value=root):
                pairs = packages.fetch(
                    self.pwm, packages.Progress(), machines.Cpu.M68040,
                    ["emu68pwm"], pi=pi)
            return sorted((Path(source).relative_to(root).as_posix(),
                           destination) for source, destination in pairs)

    def test_it_needs_ahi_and_is_in_the_media_group(self):
        self.assertEqual(self.pwm.requires, ("ahi",))
        self.assertEqual(self.pwm.category, packages.Category.MEDIA)
        self.assertIn("ahi", packages.expand(["emu68pwm"]))

    def test_it_is_offered_on_a_pi_3_or_4_only(self):
        self.assertEqual(self.pwm.pi_models, (Pi.PI3, Pi.PI4))
        self.assertTrue(self.pwm.needs_emu68)
        for pi in (Pi.CM4, None):
            self.assertNotIn(pi, self.pwm.pi_models)

    def test_everything_it_places_is_in_the_archive(self):
        download = self.pwm.download
        for inside in ([item[0] for item in download.items]
                       + [item[0] for item in download.pi_items]):
            self.assertIn(inside, LAYOUT)

    def test_the_driver_and_its_mode_go_to_devs(self):
        for pi in (Pi.PI3, Pi.PI4):
            placed = self.fetched(pi)
            self.assertIn(("Emu68PWM/Devs/AHI/emu68pwm.audio", "Devs/AHI"),
                          placed)
            self.assertIn(("Emu68PWM/Devs/AudioModes/Emu68PWM",
                           "Devs/AudioModes"), placed)

    def test_the_interrupt_library_goes_on_a_pi_3_only(self):
        library = ("Emu68PWM/Libs/arm-intc.library", "Libs")
        self.assertIn(library, self.fetched(Pi.PI3))
        self.assertNotIn(library, self.fetched(Pi.PI4))

    def test_the_mixer_and_test_tools_stay_off_the_card(self):
        placed = self.fetched(Pi.PI3)
        self.assertFalse([p for p in placed
                          if p[0].endswith(("Mixer", "PWMTest", "PWMDiag"))])

    def test_the_note_names_the_beta_and_the_boards_it_refuses(self):
        for words in ("beta", "Pi 400", "Zero 2 W", "Emu68 1.1"):
            self.assertIn(words, self.pwm.note)


if __name__ == "__main__":
    unittest.main()
