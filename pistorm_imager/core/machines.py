"""Target machine profiles.

Almost everything about a PiStorm card is the same whatever Amiga it goes into:
the games, the demos, WHDLoad, the work partition.  What genuinely differs is
which PiStorm board is fitted, which Kickstart suits the machine, what the
chipset can display, and a handful of memory options that only exist on some
models.  Keeping that difference in one place means the rest of a build can be
identical everywhere.
"""
from __future__ import annotations

import dataclasses
import enum

from . import bootcfg


class Chipset(enum.Enum):
    OCS = "OCS"
    ECS = "ECS"
    AGA = "AGA"
    NONE = "none"           # a bare Raspberry Pi, with no Amiga around it

    @property
    def native_colours(self) -> str:
        return {
            Chipset.OCS: "32 colours (64 with EHB), HAM6",
            Chipset.ECS: "32 colours (64 with EHB), HAM6, productivity modes",
            Chipset.AGA: "256 colours, HAM8",
            Chipset.NONE: "no Amiga chipset",
        }[self]


class Cpu(enum.Enum):
    """The processor actually executing 68k code on the target machine.

    Recorded even though a PiStorm always satisfies every requirement here,
    because the requirement belongs to the software rather than to today's
    hardware: AmigaOS 3.5 and 3.9 need a 68020 or better and will not run on a
    68000, and the reason a release is offered or refused should be stated
    where the decision is made.

    Three situations have to be told apart, and only the middle one varies:
    a stock machine still running its original processor, a stock machine with
    an accelerator card in it, and a PiStorm - where Emu68 replaces the
    processor entirely and the original 68000 is not involved at all.
    """

    M68000 = "68000"
    M68010 = "68010"
    M68020 = "68020"
    M68030 = "68030"
    M68040 = "68040"
    M68060 = "68060"

    @property
    def generation(self) -> int:
        """20 for a 68020, and so on - the number a requirement is stated in."""
        return int(self.value[3:5])

    def at_least(self, needed: "Cpu") -> bool:
        return self.generation >= needed.generation

    @property
    def label(self) -> str:
        return f"MC{self.value}"


class Accelerator(enum.Enum):
    """What is providing the processor, which is not always the machine."""

    STOCK = "stock"                 # the processor the Amiga shipped with
    ACCELERATOR = "accelerator"     # a 68020+ card in the trapdoor or a slot
    PISTORM = "pistorm"             # Emu68 on a Raspberry Pi, in place of the CPU

    @property
    def label(self) -> str:
        return {
            Accelerator.STOCK: "Stock processor",
            Accelerator.ACCELERATOR: "Accelerator card",
            Accelerator.PISTORM: "PiStorm (Emu68)",
        }[self]


#  What Emu68 presents to the Amiga.  It is a 68040-class core, so a PiStorm
#  clears every processor requirement AmigaOS has ever had - which is why the
#  check below can only ever refuse a stock machine or an under-specified
#  accelerator, never a PiStorm.
PISTORM_CPU = Cpu.M68040


class Pi(enum.Enum):
    """Which Raspberry Pi is on the PiStorm board.

    Nothing on a card used to depend on this.  The boot partition carries a
    device tree for every model Emu68 supports and the firmware picks its own,
    so a card built for one Pi booted on another - and the question was
    therefore never worth asking.

    USB changed that.  ``xhci.device`` drives an xHCI host controller, and a
    Pi 3 has none: its USB is a DWC OTG controller on the SoC, reached through
    an interface no driver here speaks.  So the Pi has to be *stated* before
    USB can honestly be offered, rather than assumed - offering a USB stack to
    a machine that cannot have one is the failure this project guards against
    hardest, because the card then looks as though the choice was honoured.
    """

    PI3 = "pi3"                 # Raspberry Pi 3A+ / 3B+ / Zero 2 W
    PI4 = "pi4"                 # Raspberry Pi 4B / 400
    CM4 = "cm4"                 # Compute Module 4

    @property
    def label(self) -> str:
        return {
            Pi.PI3: "Raspberry Pi 3A+, 3B+ or Zero 2 W",
            Pi.PI4: "Raspberry Pi 4B or 400",
            Pi.CM4: "Compute Module 4",
        }[self]

    @property
    def has_xhci(self) -> bool:
        """Whether this Pi has an xHCI USB host controller at all.

        The Pi 4 and the CM4 have two paths to one: the SoC's own OTG port,
        and - on a Pi 4B - a VL805 xHCI controller on PCIe behind the four
        USB-A sockets.  A Pi 3 has neither.
        """
        return self in (Pi.PI4, Pi.CM4)


class UsbPort(enum.Enum):
    """Which of the Pi's USB paths the Amiga is given.

    ``xhci.device`` numbers its units by path rather than by socket: unit 0 is
    the SoC's onboard OTG port and units 1 and up are the PCIe controllers,
    indexed from 1.  On a stock Pi 4B that makes unit 1 the VL805 behind the
    four USB-A sockets - which is where anybody would actually plug a keyboard
    in, and *not* what a default of unit 0 would attach.
    """

    VL805 = "vl805"             # the four USB-A sockets on a Pi 4B, unit 1
    OTG = "otg"                 # the onboard OTG port, unit 0

    @property
    def label(self) -> str:
        return {
            UsbPort.VL805: "The four USB-A sockets",
            UsbPort.OTG: "The onboard OTG port (USB-C on a Pi 4B)",
        }[self]

    @property
    def unit(self) -> int:
        """The ``xhci.device`` unit number this port is.

        Read by whatever writes the ``AddUSBHardware`` line, so the number and
        the socket it means are stated once, here, rather than written into a
        startup line in the catalogue where nothing could check it.
        """
        return {UsbPort.VL805: 1, UsbPort.OTG: 0}[self]

    @property
    def needs_otg_mode(self) -> bool:
        """Whether ``otg_mode=1`` has to go into config.txt for this port.

        The OTG port is not a host port until the firmware is told to make it
        one.  Choosing it and not writing that line gives a card with a USB
        stack attached to a socket that will never enumerate anything.
        """
        return self is UsbPort.OTG


def usb_ports(pi: Pi) -> tuple[UsbPort, ...]:
    """The USB paths this Pi can offer the Amiga, best first.

    A Pi 4B has both, and the four USB-A sockets are the obvious answer, so
    they come first.  A CM4 has only the OTG port unless somebody has attached
    a PCIe xHCI card to the carrier board, which is not something this tool
    can see - so it offers what the module itself has.
    """
    if pi is Pi.PI4:
        return (UsbPort.VL805, UsbPort.OTG)
    if pi is Pi.CM4:
        return (UsbPort.OTG,)
    return ()


class Display(enum.Enum):
    """How the machine is actually being looked at."""

    NATIVE = "native"           # the Amiga's own RGB/composite output
    RTG_HDMI = "rtg"            # the Pi's HDMI, using Emu68's RTG driver
    #  Both outputs live at once: the Pi's HDMI for RTG and the Amiga's own
    #  video port for native screens, on two monitors.  This is a common
    #  PiStorm setup - Workbench on a flat panel, games on a 1084 - and it is
    #  not the same as RTG alone, where native screens go nowhere anyone can
    #  see, nor the same as a Framethrower, which brings both to one screen.
    BOTH = "both"
    FRAMETHROWER = "framethrower"  # Amiga video captured into the Pi's HDMI

    @property
    def label(self) -> str:
        return {
            Display.NATIVE: "The Amiga's own video output",
            Display.RTG_HDMI: "The Pi's HDMI output (RTG)",
            Display.BOTH: "Both are wired - HDMI and the Amiga's own video, "
                          "switchable on the Amiga",
            Display.FRAMETHROWER: "Framethrower - Amiga video and RTG on HDMI",
        }[self]

    @property
    def uses_rtg(self) -> bool:
        return self in (Display.RTG_HDMI, Display.BOTH, Display.FRAMETHROWER)

    @property
    def uses_native(self) -> bool:
        """Whether the Amiga's own screen modes end up somewhere visible."""
        return self in (Display.NATIVE, Display.BOTH, Display.FRAMETHROWER)

    @property
    def has_choice_of_screen(self) -> bool:
        """Whether Workbench could sensibly open on either output."""
        return self.uses_rtg and self.uses_native


def chip_ram_label(kilobytes: int) -> str:
    """How much chip RAM, said the way an Amiga owner says it."""
    if kilobytes <= 0:
        return "no Amiga chipset"
    if kilobytes < 1024:
        return f"{kilobytes}K"
    whole = kilobytes // 1024
    return f"{whole} MB"


@dataclasses.dataclass(frozen=True)
class Machine:
    key: str
    label: str
    chipset: Chipset
    board: str                       # an emu68.VARIANTS key
    board_label: str
    #  Kickstarts that suit this machine, best first, as (version, revision).
    kickstarts: tuple[tuple[int, int], ...]
    trapdoor_ram: bool = False       # the A500's 512K expansion at 0xC00000
    #  Which Raspberry Pi the board takes, best first - the first is what the
    #  model is assumed to have until somebody says otherwise.  The board
    #  decides this, not the Amiga: a PiStorm16 is a Compute Module carrier
    #  and has no other option, while a classic PiStorm or a PiStorm32-lite
    #  takes whichever Pi was to hand.
    #
    #  The default is deliberately the Pi with no xHCI where there is a
    #  choice.  Guessing the newer Pi would offer USB to a card that cannot
    #  have it, and a stated Pi 4 is one keystroke away; a USB stack that
    #  enumerates nothing is not.
    pi_models: tuple[Pi, ...] = (Pi.PI3, Pi.PI4)
    #  Chip RAM in KB, the sizes this model can have, stock first.  Chip RAM
    #  is the chipset's own memory and an Agnus decides how much of it there
    #  can be, so an unexpanded A500 has 512K and an A500+ has a megabyte.
    #
    #  Nothing needed this until an add-on that emulates a chipset did: AGA
    #  wants a megabyte and an unexpanded A500 has not got one, which is a
    #  requirement a real machine really fails.  Deliberately *not* tied to
    #  the trapdoor switch: Emu68's ``move_slow_to_chip`` makes the Amiga see
    #  a megabyte, but whether that satisfies software which wants the chipset
    #  itself to address it is untested here, and claiming it does would be
    #  the kind of confident guess this project has been wrong with before.
    chip_ram_options: tuple[int, ...] = (512, 1024, 2048)
    notes: str = ""
    #  The processor the machine left the factory with.  What is actually
    #  executing depends on what has been fitted since, which is why this is
    #  the stock figure and ``cpu_fitted`` below answers the real question.
    stock_cpu: Cpu = Cpu.M68000
    #  What AmigaOS's own ``AmigaModel`` command calls this machine, which is
    #  how a release names the files it keeps per model - AmigaOS 3.2's
    #  Kickstart modules are on a disk called ``ModulesA500_3.2``.  Several
    #  machines share one: to AmigaOS an A1000 and an A500+ are both an A500.
    amiga_model: str = "A500"
    #  An IDE port on the board, run by the scsi.device in its ROM.  A drive
    #  on it is read by that driver, which is what decides how far into the
    #  drive the Amiga can reach.
    ide_port: bool = False
    #  A PCMCIA slot on the board, run by Gayle's card.resource: memory
    #  cards, CF adapters, network cards and CD-ROM drives plug in here.
    pcmcia_slot: bool = False

    @property
    def aga(self) -> bool:
        return self.chipset is Chipset.AGA

    @property
    def stock_chip_ram(self) -> int:
        """What the machine left the factory with, in KB."""
        return self.chip_ram_options[0]

    def chip_ram_fitted(self, chosen: int = 0) -> int:
        """How much chip RAM the machine actually has, in KB.

        ``chosen`` is what the user said; anything this model cannot have
        falls back to the stock figure rather than being honoured silently.
        """
        return chosen if chosen in self.chip_ram_options else self.stock_chip_ram

    @property
    def default_pi(self) -> Pi:
        """The Pi this model is assumed to have until somebody says otherwise."""
        return self.pi_models[0]

    def pi_fitted(self, chosen: str = "") -> Pi:
        """The Pi that is actually on the board.

        ``chosen`` is what the user said, as a :class:`Pi` value; anything the
        board cannot take falls back to its default rather than being honoured
        silently, because a PiStorm16 reported as carrying a Pi 3 would refuse
        USB on a Compute Module that has it.
        """
        for pi in self.pi_models:
            if pi.value == chosen:
                return pi
        return self.default_pi

    def cpu_fitted(self, accelerator: Accelerator,
                   card_cpu: Cpu | None = None) -> Cpu:
        """The processor that will actually run the card.

        ``card_cpu`` says what an accelerator provides, for the one case where
        the machine cannot answer it: a stock Amiga with a third-party card in
        it can be anything from a 68020 to a 68060, and only the owner knows.
        It is ignored for a PiStorm, where Emu68 is the processor.
        """
        if accelerator is Accelerator.PISTORM:
            return PISTORM_CPU
        if accelerator is Accelerator.ACCELERATOR:
            #  An accelerator with nothing said about it is assumed to be a
            #  68020, the slowest thing anybody calls an accelerator - so the
            #  assumption is the one that refuses the most, not the least.
            return card_cpu or Cpu.M68020
        return self.stock_cpu


MACHINES: list[Machine] = [
    Machine("a500", "Amiga 500", Chipset.OCS, "pistorm", "PiStorm (classic)",
            ((40, 68), (40, 63), (37, 175)), trapdoor_ram=True,
            notes="The classic PiStorm replaces the 68000. The chipset is "
                  "untouched, so the Amiga's own video output stays OCS. If "
                  "a Super Denise has been fitted, choose \"Amiga 500 with "
                  "ECS\" instead."),
    Machine("a500ecs", "Amiga 500 with ECS", Chipset.ECS, "pistorm",
            "PiStorm (classic)", ((40, 68), (40, 63), (37, 175)),
            trapdoor_ram=True,
            notes="A rev 6A board with a Super Denise fitted is a full ECS "
                  "machine, not an OCS one - a common enough upgrade that "
                  "picking the plain A500 would quietly get the chipset "
                  "wrong, and with it which game collections are worth "
                  "copying and which screen modes exist."),
    Machine("a500plus", "Amiga 500+", Chipset.ECS, "pistorm", "PiStorm (classic)",
            ((40, 68), (40, 63), (37, 175)), trapdoor_ram=True,
            chip_ram_options=(1024, 2048),
            notes="ECS chipset; otherwise identical to an A500 for our purposes."),
    Machine("a600", "Amiga 600", Chipset.ECS, "pistorm32lite", "PiStorm16",
            ((40, 68), (40, 63)), pi_models=(Pi.CM4,),
            chip_ram_options=(1024, 2048), amiga_model="A600", ide_port=True,
            pcmcia_slot=True,
            notes="PiStorm16 is the board for the A600 and uses a Compute "
                  "Module 4. It shares Emu68's build with the PiStorm32-lite."),
    Machine("a1000", "Amiga 1000", Chipset.OCS, "pistorm", "PiStorm (classic)",
            ((40, 68), (40, 63)), chip_ram_options=(256, 512),
            notes="OCS, and the machine has no Kickstart ROM of its own, so a "
                  "mapped Kickstart is essential."),
    Machine("a2000", "Amiga 2000", Chipset.ECS, "pistorm", "PiStorm (classic)",
            ((40, 68), (40, 63)), amiga_model="A2000",
            notes="Zorro II slots are present, so leave room for other cards "
                  "when setting the Zorro RAM size."),
    Machine("a1200", "Amiga 1200", Chipset.AGA, "pistorm32lite",
            "PiStorm32-lite", ((40, 68), (47, 111), (47, 96)),
            stock_cpu=Cpu.M68020, pi_models=(Pi.PI3, Pi.PI4, Pi.CM4),
            chip_ram_options=(2048,), amiga_model="A1200", ide_port=True,
            pcmcia_slot=True,
            notes="AGA, and the only model here that can show 256-colour "
                  "native screen modes. The only one that shipped with a "
                  "68020, so the only one that could run AmigaOS 3.5 or 3.9 "
                  "without an accelerator."),
    Machine("raspi", "Raspberry Pi on its own", Chipset.NONE, "raspi",
            "No PiStorm", ((40, 68),), stock_cpu=PISTORM_CPU,
            pi_models=(Pi.PI3, Pi.PI4, Pi.CM4), chip_ram_options=(0,),
            #  No Amiga at all, so the model is whichever one its Kickstart
            #  was written for.
            amiga_model="A1200",
            notes="Emu68 with no Amiga hardware at all: no chipset, so RTG on "
                  "HDMI is the only display."),
]

MACHINES_BY_KEY = {m.key: m for m in MACHINES}


#  What each Workbench monitor driver needs of the chipset.  These are the
#  files in DEVS:Monitors - the ones actually installed, as opposed to the
#  copies sitting unused in STORAGE:Monitors.
MONITOR_NEEDS = {
    "pal": Chipset.OCS,
    "ntsc": Chipset.OCS,
    "a2024": Chipset.ECS,
    "dblpal": Chipset.ECS,
    "dblntsc": Chipset.ECS,
    "multiscan": Chipset.ECS,
    "euro36": Chipset.ECS,
    "euro72": Chipset.ECS,
    "super72": Chipset.ECS,
    "vgaonly": Chipset.ECS,
    "aga": Chipset.AGA,
}

CHIPSET_ORDER = [Chipset.OCS, Chipset.ECS, Chipset.AGA]


def chipset_provides(machine: Machine, needed: Chipset) -> bool:
    """Whether this machine's chipset is at least ``needed``."""
    if machine.chipset is Chipset.NONE:
        return False
    return CHIPSET_ORDER.index(machine.chipset) >= CHIPSET_ORDER.index(needed)


def monitors_beyond(machine: Machine, monitors: list[str]) -> list[tuple[str, Chipset]]:
    """Installed monitor drivers this machine's chipset cannot drive."""
    out = []
    for name in monitors:
        needed = MONITOR_NEEDS.get(name.lower())
        if needed is not None and not chipset_provides(machine, needed):
            out.append((name, needed))
    return out


def workbench_on_rtg(display: Display, prefer_rtg: bool = True) -> bool:
    """Where Workbench should open, given what is actually plugged in.

    Only a setup with both outputs has a choice to make; with one output the
    answer is forced, and honouring a stale preference instead would put
    Workbench on a screen nobody is looking at.
    """
    if not display.uses_rtg:
        return False
    if not display.uses_native:
        return True
    return prefer_rtg


#  Options this module may put into cmdline.txt.  They share the one
#  "additional options" field with whatever a person typed there by hand, so
#  anything that puts the two together has to know which words are ours - to
#  add them, and to take them away again when the choice behind them changes.
CMDLINE_OPTIONS = ("move_slow_to_chip",)


def wants_unicam(display: Display) -> bool:
    """Whether Emu68 should load the framethrower overlay.

    Nothing on screen decides this beyond the display choice itself, and it
    was set only where a quick setup is assembled - so a card written from
    the pages went out with the Framethrower chosen and no overlay to drive
    it, which is the same defect the slow RAM options had.
    """
    return display is Display.FRAMETHROWER


def wants_slow_ram(machine: Machine) -> bool:
    """Whether Emu68 should map the slow RAM ranges for this machine.

    ``move_slow_to_chip`` moves the trapdoor RAM at 0xC00000 into the chip
    range - but only if that RAM has been mapped in the first place, which is
    what ``enable_c0_slow`` and its neighbours do. Sent on its own it moves
    nothing, and a machine told to give Workbench a megabyte of chip RAM comes
    up with 512K, which is exactly what happened.

    Asked here rather than decided in one place and copied in another, because
    that is how the two came apart: this was set only where a quick setup was
    assembled, and the configuration the card is actually written from is
    gathered from the pages.
    """
    return machine.chipset in (Chipset.OCS, Chipset.ECS)


def boot_options(machine: Machine, display: Display,
                 hdmi: tuple[int | None, int | None] = (None, None),
                 trapdoor_to_chip: bool = False,
                 usb_port: "UsbPort | None" = None) -> bootcfg.BootOptions:
    """The Emu68 settings that follow from the hardware and the display.

    ``usb_port`` is the USB path the Amiga is being given, or ``None`` when no
    USB stack is going on the card.  It is asked for here rather than left to
    whatever builds the boot options, because the OTG port needs a config.txt
    line to become a host port at all - and an option set in one code path and
    not in the other is the defect this function exists to prevent.
    """
    options = bootcfg.BootOptions()

    #  Only when USB is actually being installed.  otg_mode=1 changes what the
    #  Pi's USB-C socket is for, and writing it on a card with no USB stack
    #  would be changing the hardware's behaviour to no purpose.
    if usb_port is not None and usb_port.needs_otg_mode:
        options.otg_mode = True

    #  Software written for OCS/ECS machines often busy-waits on the chipset,
    #  which a JIT runs straight past.
    options.chip_slowdown = machine.chipset in (Chipset.OCS, Chipset.ECS)
    #  Moving the vector base into fast RAM is quicker, but it takes the
    #  interrupt vectors away from address 0 - where software that takes the
    #  machine over installs its own.  Emu68 puts it as hurting floppy-loaded
    #  games and demos badly, and that phrase is about how the software was
    #  written rather than where it is loaded from: WHDLoad exists to run
    #  exactly that software off a hard drive, and the code inside still
    #  pokes the vectors at 0.  The wrong trade on a machine kept for games.
    options.vbr_move = False

    if machine.trapdoor_ram and trapdoor_to_chip:
        options.extra_cmdline = "move_slow_to_chip"       # in CMDLINE_OPTIONS
    options.enable_slow_ram = wants_slow_ram(machine)

    if display is Display.NATIVE:
        #  No RTG, so nothing should force an HDMI mode.
        options.hdmi_automatic = True
    else:
        group, mode = hdmi
        if group and mode:
            options.hdmi_group, options.hdmi_mode = group, mode
        else:
            options.hdmi_automatic = True
        options.vc4_mem = 64
    options.unicam = wants_unicam(display)
    options.unicam_smooth = options.unicam
    return options


def advice(machine: Machine, display: Display) -> list[str]:
    """Plain warnings and reminders for this combination."""
    out = [machine.notes] if machine.notes else []
    if display is Display.NATIVE:
        out.append(
            f"Workbench will run on the {machine.chipset.value} chipset: "
            f"{machine.chipset.native_colours}. No RTG driver is installed.")
        if not machine.aga:
            out.append(
                "Do not choose a 256-colour screen mode - that needs AGA.")
        out.append(
            "A system image built for RTG (ClassicWB P96, PiMiga) can boot to "
            "a screen you cannot see on this setup; prefer a native one.")
    else:
        out.append(
            "Emu68's RTG driver draws on the Pi's HDMI output, not the Amiga's "
            "video port.")
        out.append(
            "Attach a monitor or splitter to the Pi's HDMI before powering on: "
            "the port is configured once at startup and the driver cannot "
            "change it later.")
    if display is Display.BOTH:
        out.append(
            "Both outputs stay live: RTG screens appear on the Pi's HDMI and "
            f"native {machine.chipset.value} screens on the Amiga's own video "
            "port, so games and demos are watched on the Amiga's monitor.")
        out.append(
            "A native monitor driver is installed so native screen modes can "
            "be chosen in Prefs; without one only the default mode is offered.")
    if display.has_choice_of_screen:
        out.append(
            "Which monitor is actually switched on varies, so this is only the "
            "starting point: run Execute S:PiStorm-Use-HDMI or Execute "
            "S:PiStorm-Use-Amiga-Video on the Amiga and reboot to move "
            "Workbench between them. Nothing has to be rebuilt.")
    if display is Display.FRAMETHROWER:
        out.append(
            "Framethrower captures the Amiga's own video into the Pi so native "
            "screens and RTG share one HDMI display.")
    if machine.chipset is Chipset.NONE and display is Display.NATIVE:
        out.append(
            "With no Amiga attached there is no native video at all - use the "
            "Pi's HDMI.")
    return out
