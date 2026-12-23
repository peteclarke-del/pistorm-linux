"""Running installers on the Amiga's first boot.

Some software can only be installed by its own Installer script: it patches
the running system, or asks questions only the owner can answer. The build
leaves those scripts in ``Storage/Install``. When the card is built to run
them, this module writes a WBStartup project that does it once Workbench is
up: it runs each installer from its own drawer, notes each one done so a
reboot half way through does not start it again, and removes itself and its
icon when everything has run.
"""
from __future__ import annotations

import dataclasses
from pathlib import Path

from . import amigainfo

#  Where it lives on the boot drive, and what it is called.
DRAWER = "WBStartup"
NAME = "FirstBoot"
#  One file per finished installer, kept where an interrupted boot finds them.
#  Installer scripts such as Scalos need more than the default 4096 bytes.
STACK = 16384
STATE = "ENVARC:FirstBoot"
SYSTEM = "SYS:"

#  The choices for when installers run.
NOW = "now"
FIRST_BOOT = "first_boot"
LEAVE = "leave"
CHOICES = (NOW, FIRST_BOOT, LEAVE)
DEFAULT = NOW

#  What each choice means for a package with an installer of its own, as the
#  package list says it.
SAYS = {
    NOW: "Staged in Storage/Install; its installer runs on the first boot",
    FIRST_BOOT: "Staged in Storage/Install; its installer runs on the first "
                "boot",
    LEAVE: "Its installer is left in Storage/Install, to run by hand",
}
SAYS_BY_HAND = "Its installer is left in Storage/Install, to run by hand"
SAYS_ELSEWHERE = ("Kept on another drive, so its installer is left in "
                  "Storage/Install, to run by hand")
SAYS_INSTALLED = "Installed while the card is built"
SAYS_COPIED = "Copied while the card is built; it has no installer"


@dataclasses.dataclass(frozen=True)
class Job:
    """One installer to run: a label, its drawer on the card and its script."""
    label: str
    drawer: str
    script: str
    options: tuple[tuple[str, str], ...] = ()


def runs_installers(choice: str) -> bool:
    """Whether the card carries a runner for the installers it stages."""
    return choice in (NOW, FIRST_BOOT)


def valid(choice: str) -> str:
    return choice if choice in CHOICES else DEFAULT


def ordered(jobs: list[Job], last: tuple[str, ...] = ()) -> list[Job]:
    """System patches first, in the order given; the drawers in ``last`` at
    the end, because they sit on top of everything else."""
    ends = tuple(drawer.lower() for drawer in last)
    return ([job for job in jobs if job.drawer.lower() not in ends]
            + [job for job in jobs if job.drawer.lower() in ends])


def _quote(text: str) -> str:
    return '"' + text.replace('"', "'").replace("*", "") + '"'


def _command(job: Job) -> str:
    words = ["Installer", _quote(job.script)]
    for name, value in job.options:
        words += [name, _quote(value)]
    return " ".join(words)


def render(jobs: list[Job]) -> str:
    """The AmigaDOS script."""
    cleanup = (f"{SYSTEM}{DRAWER}/{NAME}", f"{SYSTEM}{DRAWER}/{NAME}.info")
    out = [
        "; Written by the PiStorm imager. Runs the installers this card was",
        "; built to run on its first boot, once each, and removes itself and",
        "; its icon when they have all been run. An installer that is",
        "; cancelled is offered again on the next boot. Without Installer it",
        "; says so once and removes itself.",
        "",
        #  Installer returns 5 (WARN) when cancelled and 10 or more (ERROR)
        #  when it fails; without this the script would stop at the first
        #  failure and the later installers would never be offered.
        "FailAt 21",
        "Set left 0",
        f"If NOT EXISTS {STATE}",
        f"  MakeDir >NIL: {STATE}",
        "EndIf",
        "Which >NIL: Installer",
        "If WARN",
        #  Said once: the runner removes itself below, so a card without
        #  Installer does not ask on every boot.
        '  RequestChoice >NIL: "First boot" "Installer is not on this system,*n'
        'so its installers were left in Storage/Install." "OK"',
        "Else",
    ]
    for number, job in enumerate(jobs, 1):
        out += [
            f"  ; {job.label}",
            f"  If NOT EXISTS {STATE}/{number}",
            f"    CD {_quote(SYSTEM + job.drawer)}",
            f"    {_command(job)}",
            "    If WARN",
            "      Set left 1",
            "    Else",
            f'      Echo >{STATE}/{number} "done"',
            "    EndIf",
            "  EndIf",
        ]
    out += [
        "EndIf",
        "If $left EQ 0",
        #  A script cannot delete the file it is being read from, so a second
        #  one does it once this has ended.
        f"  Echo >T:{NAME}Clean \"Wait 5 SECS*nDelete >NIL: "
        f"{cleanup[0]} {cleanup[1]} {STATE} ALL\"",
        f"  Run >NIL: Execute T:{NAME}Clean",
        "EndIf",
        "",
    ]
    return "\n".join(out)


def write(into: Path, jobs: list[Job]) -> list[tuple[str, str]]:
    """Write the runner and its icon under ``into``; the overlay pairs that
    put them in WBStartup."""
    into.mkdir(parents=True, exist_ok=True)
    script = into / NAME
    script.write_bytes(render(jobs).encode("latin-1", errors="replace"))
    icon = into / f"{NAME}.info"
    #  DONOTWAIT: Workbench holds the rest of WBStartup for a project that
    #  has not finished, and an installer waits for the user.
    icon.write_bytes(amigainfo.new_project_icon(
        "C:IconX", ["DONOTWAIT"], stack=STACK))
    return [(str(script), DRAWER), (str(icon), DRAWER)]
