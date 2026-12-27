"""Construct the window for real and exercise the settings round trip.

This runs a genuine GTK application (it needs a display), builds every page,
flips through the task modes and checks that a configuration survives being
written into the widgets and read back out.
"""
import dataclasses
import os
import shutil
import sys
import tempfile as _tempfile
import types
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

#  Applying a quick setup saves the session, and the real one belongs to
#  whoever is running the test.  Point the config directory somewhere of our
#  own before anything can read it.
CONFIG_HOME = _tempfile.mkdtemp(prefix="pistorm-gui-config-")
os.environ["XDG_CONFIG_HOME"] = CONFIG_HOME

from pistorm_imager.app import ImagerApplication  # noqa: E402  (also scrubs snap GTK env)

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, GLib, Gtk  # noqa: E402

from pistorm_imager.core import (bootcfg, builder, emu68, jobs,  # noqa: E402
                                 machines,
                                 packages as packages_mod)
from pistorm_imager.ui.window import (FRESH_SOURCES,  # noqa: E402
                                      MODES, select_matching)

import tempfile  # noqa: E402

from test_amigacd import rom as amigacd_rom  # noqa: E402

#  Self-contained stand-ins so the test never depends on files left behind by
#  an earlier run.
SCRATCH = Path(tempfile.mkdtemp(prefix="pistorm-gui-test-"))
SOURCE_IMAGE = SCRATCH / "source.img"
SOURCE_IMAGE.write_bytes(b"\0" * 4096)
#  A real Rigid Disk Block with two named drives, so the drive chooser has
#  something to list.  An empty file would leave it with nothing to offer and
#  the check below would prove nothing.
HDF_IMAGE = SCRATCH / "disk.hdf"
#  The real Workbench disks, so the ADF-install path is exercised as
#  the user actually drives it.
ADF_FOLDER = Path(__file__).resolve().parent.parent / "samples" / "workbench"


CLUTTER_IMAGE = SCRATCH / "clutter.hdf"

#  A small image with two Amiga drives in it, for the export page to read.
EXPORT_IMAGE = SCRATCH / "toexport.img"

#  A disc shaped like an AmigaOS 3.9 CD - the trees it carries, empty - so the
#  CD path can be driven without the real 490 MB image being on this machine.
CD_IMAGE = SCRATCH / "AmigaOS39.iso"
CD32_IMAGE = SCRATCH / "AmigaOS32.iso"
from pistorm_imager.core.util import Progress as _Progress  # noqa: E402
QUIET_PROGRESS = _Progress()


def _make_cd_image() -> bool:
    """Master a stand-in AmigaOS 3.9 disc.  False if there is no tool for it."""
    import shutil as _shutil                                # noqa: PLC0415
    import subprocess as _subprocess                        # noqa: PLC0415
    from pistorm_imager.core import amigacd                 # noqa: PLC0415
    tool = _shutil.which("genisoimage") or _shutil.which("mkisofs")
    if tool is None:
        return False
    tree = SCRATCH / "cdtree"
    for layer in amigacd.RELEASES_BY_KEY["3.9"].layers:
        drawer = tree / layer.source
        drawer.mkdir(parents=True, exist_ok=True)
        (drawer / "afile").write_bytes(b"content")
    #  Rock Ridge, because that is what the real 3.9 disc carries and what
    #  the reader has to go through to get the names right.
    _subprocess.run([tool, "-quiet", "-R", "-V", "AmigaOS3.9",
                     "-o", str(CD_IMAGE), str(tree)], check=True)
    #  And one shaped like the 3.2 disc, which is floppy images: the same
    #  stand-in the installer's own tests master.
    import test_amigacd                                     # noqa: PLC0415
    release = amigacd.RELEASES_BY_KEY["3.2"]
    test_amigacd.make_iso(
        test_amigacd.make_disc_tree(release, SCRATCH / "cdtree32"),
        CD32_IMAGE, rock_ridge=True, volume=release.volume)
    return True


def _make_export_image() -> None:
    from pistorm_imager.core import rdb                    # noqa: PLC0415
    geom = rdb.Geometry()
    cyl = geom.cyl_blocks * geom.block_size
    total = 10 * cyl
    parts = rdb.layout(geom, total // geom.block_size,
                       [("DH0", 2 * cyl, rdb.parse_dostype("PFS3")),
                        ("DH1", None, rdb.parse_dostype("PFS3"))])
    table = rdb.Rdb(geometry=geom, partitions=parts,
                    filesystems=[rdb.FileSystem(
                        dostype=rdb.parse_dostype("PFS3"),
                        seglist=b"handler" * 128, version=19 << 16 | 2)],
                    cylinders=total // cyl)
    with open(EXPORT_IMAGE, "wb") as handle:
        handle.truncate(total)
        table.write(handle, 0)


def _make_clutter_hdf() -> None:
    """A small drive carrying one of each thing the clutter pass looks for.

    The empty drive above proves the wiring does not fall over; this one proves
    it actually finds something and that the answer reaches the build.
    """
    from pistorm_imager.core import amigaos, rdb           # noqa: PLC0415
    geometry = rdb.Geometry()
    size = 16 * 1024 * 1024
    cylinders = (size // 512) // geometry.cyl_blocks
    table = rdb.Rdb(geometry=geometry,
                    partitions=[rdb.Partition("DH0", 1, cylinders - 1,
                                              rdb.DOSTYPE_FFS_INTL,
                                              bootable=True)],
                    filesystems=[], cylinders=cylinders)
    #  Read-write: making a volume reads blocks back as it writes them.
    with open(CLUTTER_IMAGE, "w+b") as handle:
        handle.truncate(size)
        table.write(handle, 0)
        part = table.partitions[0]
        volume = amigaos.make_volume(handle,
                                     part.byte_offset(geometry, 0),
                                     part.blocks(geometry), "Sys",
                                     rdb.DOSTYPE_FFS_INTL)
        #  An empty drawer, a drawer of emulator-only scripts, and an assign
        #  pointing at a drawer that is there for now.
        volume.makedirs("Spare")
        uae = volume.makedirs("MyFiles/UAE")
        volume.write_file(uae, "JIT", b"uae-configuration cpu_speed max\n")
        volume.write_file(uae, "Blitter", b"uae-configuration blitter on\n")
        games = volume.makedirs("Games")
        volume.write_file(games, "AGame", b"a real game")
        script = volume.makedirs("S")
        #  One assign into a drawer that survives, and one into the empty
        #  drawer the list offers to remove - so the rule is seen to fire only
        #  when the removal it depends on is actually happening.
        volume.write_file(script, "Assign-Startup",
                          b"Assign >NIL: A-Games: SYS:Games\n"
                          b"Assign >NIL: A-Spare: SYS:Spare\n")
        #  A distribution's own installer that rewrites the boot script. What
        #  it says, and whether it is switched on, depends on whether the build
        #  installs the library it provides - so it is the case that proves a
        #  row is recomputed rather than frozen as first drawn.
        icons = volume.makedirs("Extras/Install/Icons")
        volume.write_file(icons, "Install_Support",
                          b"Copy SYS:S/Startup-Sequence Disable/S/ CLONE\n"
                          b"Copy Stub SYS:S/Startup-Sequence CLONE\n")
        libs = volume.makedirs("Extras/Install/Icons/Enable/Libs")
        volume.write_file(libs, "icon.library", b"the newer one")
        #  Two icons the drive keeps on the desktop: one reachable in a drawer
        #  anybody opens, one that is not.
        tools = volume.makedirs("Tools/Commodities")
        volume.write_file(tools, "CXHandler", b"a commodity")
        volume.write_file(volume.root, ".backdrop",
                          b":Tools/Commodities/CXHandler\n:Games/AGame\n")
        volume.close()


def _make_test_hdf() -> None:
    from pistorm_imager.core import rdb  # noqa: PLC0415
    geometry = rdb.Geometry()
    size = 64 * 1024 * 1024
    table = rdb.Rdb(
        geometry=geometry,
        partitions=[
            rdb.Partition("DH0", 1, 40, rdb.DOSTYPE_FFS_INTL, bootable=True),
            rdb.Partition("DH1", 41, 80, rdb.DOSTYPE_FFS_INTL),
        ],
        filesystems=[],
        cylinders=(size // 512) // geometry.cyl_blocks)
    with open(HDF_IMAGE, "wb") as handle:
        handle.truncate(size)
        table.write(handle, 0)


_make_test_hdf()
_make_clutter_hdf()
_make_export_image()
HAVE_CD = _make_cd_image()

failures: list[str] = []


def pump() -> None:
    """Let GTK settle, so a check sees the state a person would."""
    context = GLib.MainContext.default()
    while context.pending():
        context.iteration(False)


def check(condition: bool, message: str) -> None:
    print(("  ok   " if condition else "  FAIL ") + message)
    if not condition:
        failures.append(message)


def wait_for(condition, what: str, seconds: float = 5.0) -> bool:
    """Run the main loop until ``condition`` holds, for work done on a thread."""
    import time                                             # noqa: PLC0415
    context = GLib.MainContext.default()
    deadline = time.monotonic() + seconds
    while not condition():
        if time.monotonic() > deadline:
            check(False, f"timed out waiting for {what}")
            return False
        context.iteration(False)
        time.sleep(0.01)
    return True


def close_dialogs(window) -> None:
    """Close every dialog the window shows, asking again until each takes.

    A dialog still animating open ignores force_close(), and one left open
    is what the About dialog's checks later find instead of their own.
    """
    def none_left() -> bool:
        dialog = window.get_visible_dialog()
        if dialog is None:
            return True
        dialog.force_close()
        return False
    wait_for(none_left, "the advice dialog to close")


def settle(seconds: float) -> None:
    """Run the main loop for a while, for an animation that has no signal."""
    import time                                             # noqa: PLC0415
    deadline = time.monotonic() + seconds
    wait_for(lambda: time.monotonic() > deadline, "the main loop", seconds + 5)


def _check_amipi603(window) -> None:
    """The AmiPi603 task: offered only where it works, and its settings go
    into a job and come back."""
    from pistorm_imager.core import amipi603                # noqa: PLC0415
    print("\nthe AmiPi603 task")
    tile = window.task_tiles[builder.Task.AMIPI603]
    a1200 = next(i for i, m in enumerate(machines.MACHINES)
                 if m.key == "a1200")
    window.quick_machine.set_selected(a1200)
    pis = list(machines.MACHINES[a1200].pi_models)
    window.quick_pi.set_selected(pis.index(machines.Pi.PI3))
    pump()
    check(not tile.get_sensitive()
          and "Raspberry Pi 4" in (tile.get_tooltip_text() or ""),
          "it is not offered with a Pi 3, and says why")
    window.quick_pi.set_selected(pis.index(machines.Pi.PI4))
    pump()
    check(tile.get_sensitive(), "it is offered for an A1200 with a Pi 4")
    a500 = next(i for i, m in enumerate(machines.MACHINES)
                if m.key == "a500")
    window.quick_machine.set_selected(a500)
    pump()
    check(not tile.get_sensitive(), "and not for another Amiga")
    window.quick_machine.set_selected(a1200)
    window.quick_pi.set_selected(pis.index(machines.Pi.PI4))
    pump()

    window._start_task(builder.Task.AMIPI603)
    pump()
    from pistorm_imager.ui.window import TASK_STEPS as steps  # noqa: PLC0415
    check(steps[builder.Task.AMIPI603] == ("amiga", "amipi603", "target",
                                           "review"),
          "its steps leave out the system, drives, software and Emu68")
    window.amipi_iso.set_path("/discs/os4.iso")
    window.amipi_updates[0].set_path("/discs/update1.lha")
    window.amipi_video.set_selected(1)
    window.amipi_system.set_value(4096)
    window.amipi_work.set_value(512)
    window.amipi_console.set_active(True)
    window.amipi_network.set_selected(1)
    window.amipi_ssid.set_text("home")
    window.amipi_psk.set_text("secret99")
    config = window.gather(require_target=False)
    check(config.mode is builder.BuildMode.AMIPI603
          and config.task is builder.Task.AMIPI603,
          "the build is the AmiPi603 task")
    check(config.amipi603_iso == "/discs/os4.iso"
          and config.amipi603_updates == ["/discs/update1.lha"]
          and config.amipi603_video == "ntsc"
          and config.amipi603_system_mb == 4096
          and config.amipi603_work_mb == 512
          and config.amipi603_console
          and config.amipi603_network == "wifi"
          and config.wifi_ssid == "home"
          and config.wifi_password == "secret99",
          "its choices reach the job")
    check(not config.install_emu68 and not config.package_keys
          and not config.boot_addons and not config.os_cd,
          "and nothing of this program's own card does")
    window.apply(dataclasses.replace(
        config, amipi603_iso="/other.iso", amipi603_video="pal",
        amipi603_network="ethernet", amipi603_console=False,
        wifi_ssid="", wifi_password=""))
    back = window.gather(require_target=False)
    check(back.amipi603_iso == "/other.iso" and back.amipi603_video == "pal"
          and back.amipi603_network == "ethernet"
          and not back.amipi603_console and not back.wifi_ssid,
          "a saved job comes back onto the page")
    window._start_task(builder.Task.NEW_CARD)
    other = window.gather(require_target=False)
    check(not other.amipi603_iso and other.amipi603_network == "ethernet",
          "another task carries none of it")
    window._leave_task()
    pump()


def _check_application_updates(window) -> None:
    """Check for Application Updates, in the About dialog, without GitHub.

    The check is replaced by one that answers what each case needs; the
    buttons, the messages and the menu item are the real ones.
    """
    from unittest import mock                               # noqa: PLC0415

    from pistorm_imager import APPLICATION_NAME, __version__  # noqa: PLC0415
    from pistorm_imager.core import updates                 # noqa: PLC0415
    from pistorm_imager.ui import app_updater               # noqa: PLC0415

    newer = updates.Release("99.0.0", "v99.0.0",
                            f"{updates.RELEASES_PAGE}/tag/v99.0.0")
    answers: list = []
    asked: list[int] = []

    def answer():
        asked.append(1)
        reply = answers.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply

    checkout = updates.Installation("checkout", Path("/home/me/pistorm-linux"))
    window.app_updater = app_updater.AppUpdater(check=answer, where=checkout)
    updater = window.app_updater

    def controls_in(about):
        found, stack = [], [about]
        while stack:
            widget = stack.pop()
            if isinstance(widget, app_updater.AppUpdateControls):
                found.append(widget)
            child = widget.get_first_child()
            while child is not None:
                stack.append(child)
                child = child.get_next_sibling()
        return found

    def open_about():
        window.activate_action("win.about", None)
        #  A dialog that has not finished appearing ignores force_close().
        wait_for(lambda: window.about_dialog.get_mapped(), "the About dialog")
        settle(0.3)
        found = controls_in(window.about_dialog)
        check(len(found) == 1,
              f"the About dialog has one set of update controls ({len(found)})")
        return found[0] if found else None

    def closed() -> bool:
        #  Asked again until it takes: a dialog still animating open ignores
        #  force_close(), and being mapped does not mean it has finished -
        #  so a single close lost the race now and then and timed out.
        if window.get_visible_dialog() is None:
            return True
        window.about_dialog.force_close()
        return False

    def close_about():
        if not wait_for(closed, "the About dialog to close"):
            d = window.get_visible_dialog()
            print("DIAG dialog", d, getattr(d, "get_heading", lambda: "")(),
                  "mapped", window.get_mapped(), "active", window.is_active(),
                  "visible page", window.stack.get_visible_child_name(),
                  "task", window._task)
        check(not updater._listeners,
              "a closed About dialog stops following the update check")

    controls = open_about()
    if controls is None:
        return
    version = controls.get_prev_sibling()
    check(version is not None and version.has_css_class("app-version")
          and version.get_label() == __version__,
          "the update button sits under the version the About dialog shows")
    check(controls.button.get_label() == "_Check for Application Updates",
          f"the button says Check for Application Updates "
          f"({controls.button.get_label()!r})")
    check(not controls.status.get_visible(), "nothing is said before a check")
    check(asked == [], "nothing is asked of GitHub until the button is pressed")

    answers.append(None)
    controls.button.emit("clicked")
    wait_for(lambda: updater.state.phase == "current", "the newest-version answer")
    check(controls.status.get_text()
          == f"{APPLICATION_NAME} {__version__} is the newest version",
          f"an up-to-date copy says so ({controls.status.get_text()!r})")
    check(controls.button.get_label() == "_Check for Application Updates",
          "and the button checks again")

    answers.append(updates.UpdateError(
        "api.github.com could not be reached: timed out."))
    controls.button.emit("clicked")
    wait_for(lambda: updater.state.phase == "failed", "the failed check")
    said = controls.status.get_text()
    check(said == "Could not check for a newer version: "
                  "api.github.com could not be reached: timed out.",
          f"a failed check gives the reason ({said!r})")
    check("newest" not in said, "and never claims this is the newest version")

    answers.append(newer)
    controls.button.emit("clicked")
    check(updater.state.phase == "checking"
          and controls.button.get_label() == "Checking"
          and not controls.button.get_sensitive(),
          "the button is off while GitHub is asked")
    updater.check()
    wait_for(lambda: updater.state.phase == "available", "the newer release")
    check(len(asked) == 3, f"a second press while checking asks nothing ({len(asked)})")
    said = controls.status.get_text()
    check(said.startswith(f"{APPLICATION_NAME} 99.0.0 is available. "
                          f"You have version {__version__}."),
          f"a newer release is named with the running version ({said!r})")
    check(said.endswith("Update it in a terminal with: "
                        "git -C /home/me/pistorm-linux pull"),
          f"and a checkout is told how to update itself ({said!r})")
    check(controls.button.get_label() == "Open Release _Page",
          f"the button opens the release page ({controls.button.get_label()!r})")
    with mock.patch.object(app_updater, "open_uri") as opened:
        controls.button.emit("clicked")
    check(opened.call_args is not None and opened.call_args.args[1] == newer.url,
          "which is the page of the newer release")
    check(len(asked) == 3, "opening the page asks GitHub nothing more")
    close_about()

    controls = open_about()
    check(controls is not None
          and controls.status.get_text().startswith(f"{APPLICATION_NAME} 99.0.0"),
          "the answer is still there when the About dialog is opened again")
    close_about()

    #  The menu item is the same check, made in the About dialog.
    answers.append(None)
    window.activate_action("win.check-updates", None)
    wait_for(lambda: window.about_dialog.get_mapped(), "the About dialog")
    settle(0.3)
    found = controls_in(window.about_dialog)
    check(len(found) == 1 and window.get_visible_dialog() is window.about_dialog,
          "Check for Application Updates in the menu opens the About dialog")
    wait_for(lambda: updater.state.phase == "current", "the menu's check")
    check(len(asked) == 4 and found
          and found[0].status.get_text().endswith("is the newest version"),
          "and checks there, once")
    close_about()

    #  The real window is the host, and a window that has written nothing
    #  is not writing: it read the progress window's Cancel button, visible
    #  from birth, and refused every update until a card had been written.
    check(not window.writing(), "a fresh window is not writing a card")

    #  A copy installed from a release package updates itself: the button
    #  installs, a card being written holds it back, and it ends in Restart.
    target = updates.PackageTarget("ubuntu24.04", "all",
                                   "PiStorm-Imager_{version}_ubuntu24.04_all.deb")
    packaged = updates.Release("99.0.0", "v99.0.0", "https://example/r",
                               "PiStorm-Imager_99.0.0_ubuntu24.04_all.deb",
                               "https://example/p.deb", 10, "https://example/s",
                               "Notes.")
    steps: list[str] = []
    host = types.SimpleNamespace(writing=lambda: bool(steps and
                                                      steps[-1] == "writing"),
                                 restart=lambda: steps.append("restart") or True)

    def download(release, progress, cancel):
        progress(5, 10)
        steps.append("downloaded")
        return updates.VerifiedPackage(Path("/tmp/x.deb"), "a" * 64)

    window.app_updater = app_updater.AppUpdater(
        check=lambda: packaged, where=updates.Installation("package",
                                                           target=target),
        host=host, download=download,
        install=lambda package: steps.append("installed"))
    updater = window.app_updater
    controls = open_about()
    if controls is None:
        return
    controls.button.emit("clicked")
    wait_for(lambda: updater.state.phase == "available", "the packaged check")
    check(controls.button.get_label() == "_Update to 99.0.0",
          f"a package copy is offered the update itself "
          f"({controls.button.get_label()!r})")
    steps.append("writing")
    updater.update(packaged)
    check(updater.state.phase == "available"
          and updater.state.message == app_updater.BUSY_WRITING
          and "downloaded" not in steps,
          "nothing is installed while a card is being written")
    steps.clear()
    updater.update(packaged)
    wait_for(lambda: updater.state.phase == "installed", "the install")
    check(steps == ["downloaded", "installed"]
          and controls.button.get_label() == app_updater.RESTART_LABEL,
          f"it downloads, installs and offers the restart ({steps})")
    controls.button.emit("clicked")
    check(steps[-1] == "restart", "and Restart restarts")
    close_about()

    #  And with the window itself deciding whether a card is being written.
    real = app_updater.AppUpdater(
        check=lambda: packaged, where=updates.Installation("package",
                                                           target=target),
        host=window, download=download,
        install=lambda package: steps.append("installed by the window"))
    real.update(packaged)
    wait_for(lambda: real.state.phase in ("installed", "available"),
             "the window-hosted install")
    check(real.state.phase == "installed",
          f"with the real window as host the update installs "
          f"({real.state.phase}: {real.state.message})")


def on_activate(app: ImagerApplication) -> None:
    #  The test swaps the stack's pages faster than a person can; a page
    #  removed mid-fade crashes libadwaita's animation, so there is none.
    Gtk.Settings.get_default().set_property("gtk-enable-animations", False)
    try:
        window = app.window
        check(window is not None, "window constructed")
        check(getattr(window, "_settled", False),
              "the startup work has finished before the window is handed over")
        #  How the window looks before anything is done to it, so "forget the
        #  saved setup" can be held to putting it back exactly here.
        pristine_rows = [dataclasses.asdict(r.spec())
                         for r in window.partition_rows]
        pristine_ticks = {k for k, r in window.package_rows.items()
                          if r.get_active()}

        for index in range(len(MODES)):
            window.mode_row.set_selected(index)
            window._sync_visibility()
        check(True, f"all {len(MODES)} task modes render without error")

        #  Every control the CD group puts on screen has to reach the card.
        #  A save/load round trip cannot catch a field that is never set at
        #  all - it is consistently wrong in both directions and survives the
        #  comparison - so these are read back off gather() itself, which is
        #  what actually writes the card.
        window.mode_row.set_selected(0)                 # a fresh card
        window._sync_visibility()
        #  gather() needs somewhere to write before it will answer at all.
        window.target_row.set_selected(1)               # an image file, not a card
        window.file_row.set_path("/tmp/pistorm-gui-test.img")
        window.quick_accelerator.set_selected(
            list(machines.Accelerator).index(machines.Accelerator.ACCELERATOR))
        window._on_accelerator_changed()
        window.quick_accelerator_cpu.set_selected(
            list(machines.Cpu).index(machines.Cpu.M68060))
        window.boingbag_community.set_active(False)
        window.boingbag_emulator.set_active(False)
        settings = window.gather()
        check(settings.accelerator == machines.Accelerator.ACCELERATOR.value,
              f"the accelerator choice reaches the card: {settings.accelerator}")
        check(settings.accelerator_cpu == machines.Cpu.M68060.value,
              f"and the processor fitted to it: {settings.accelerator_cpu!r}")
        check(settings.boingbag_emulator is False,
              "the FS-UAE switch reaches the card")
        #  Which Amiga the card is for.  The chipset alone cannot answer it,
        #  and the build needs the machine itself - to decide whether its
        #  processor can run 3.5/3.9, and which of a BoingBag's per-machine
        #  drivers to install.  Reaching the build only as a chipset is how
        #  _prepare_os_cd came to ask for a field that was not there.
        check(settings.machine_key == window._machine().key,
              f"the machine reaches the card: {settings.machine_key!r}")
        window.boingbag_emulator.set_active(True)
        check(window.gather().boingbag_emulator is True,
              "and reaches it the other way round too")
        #  A stock machine has no accelerator to describe, so the row that
        #  describes one is not offered and nothing is claimed about it.
        window.quick_accelerator.set_selected(
            list(machines.Accelerator).index(machines.Accelerator.PISTORM))
        window._on_accelerator_changed()
        check(window.gather().accelerator_cpu == "",
              "a PiStorm claims no accelerator processor")
        check(not window.quick_accelerator_cpu.get_visible(),
              "and the row asking for one is hidden")

        #  The task decides the card's shape. The three switches that used to
        #  - install Emu68, Emu68 only, drives only - could describe a card
        #  that cannot start, so they are no longer on the window at all.
        from pistorm_imager.core import builder as _b          # noqa: PLC0415
        window._start_task(_b.Task.AMIGA_DRIVE)
        pump()
        settings = window.gather(require_target=False)
        check(settings.amiga_only and not settings.install_emu68
              and settings.task is _b.Task.AMIGA_DRIVE,
              "a drive for the IDE port is drives only, with no Emu68")
        check(not window.boot_only_group.get_visible()
              and not window.install_emu_row.get_visible(),
              "and none of the switches that decide that is offered")
        check("options" not in window._steps
              and not window.boot_group.get_visible(),
              "a card with no boot partition stops asking about one")
        check(window.group_kickstart.get_visible(),
              "but still asks for the Kickstart, which WHDLoad's images "
              "come from")
        #  But the screen is a fact about the machine, not this drive.
        #  Reported as "picasso 96 and the how do you look at it menus are
        #  unavailable" for an A1200 whose PiStorm boots from its own card
        #  and whose drives are on the IDE port.
        rtg = list(machines.Display).index(machines.Display.RTG_HDMI)
        window.quick_display.set_selected(rtg)
        window._on_display_changed()
        check(window.quick_display.get_sensitive()
              and window.quick_display.get_selected() == rtg,
              "a drives-only card can still be watched on RTG")
        check(window.gather().rtg_display
              and window.gather().package_display == "rtg",
              "and the RTG display reaches the drive")
        #  An RTG display holds Picasso96 on, so "offered" is ticked and
        #  going onto the drive.
        check(window.package_rows["picasso96"].get_active()
              and "picasso96" in window.gather().package_keys,
              "and Picasso96 goes onto the drive with it")
        #  Nor is it the processor's: the drive may go into a machine with
        #  an RTG card of its own.
        window.quick_accelerator.set_selected(
            list(machines.Accelerator).index(machines.Accelerator.STOCK))
        window._on_accelerator_changed()
        check(window.quick_display.get_sensitive()
              and window.gather().rtg_display,
              "RTG stays on offer without a PiStorm")
        window.quick_accelerator.set_selected(
            list(machines.Accelerator).index(machines.Accelerator.PISTORM))
        window._on_accelerator_changed()
        window.quick_display.set_selected(
            list(machines.Display).index(machines.Display.NATIVE))
        window._on_display_changed()
        #  Another task brings its own shape, with nothing left over.
        window._start_task(_b.Task.NEW_CARD)
        pump()
        settings = window.gather(require_target=False)
        check(not settings.amiga_only and settings.install_emu68
              and settings.task is _b.Task.NEW_CARD,
              "a new card is Emu68 and drives, whatever the last task was")
        check("options" in window._steps and window.boot_group.get_visible(),
              "and brings back everything that lives on the boot partition")

        #  What to do with the finished card depends on what was built. An
        #  Amiga-drives-only card cannot boot in a PiStorm at all, so telling
        #  somebody to put it in one sends them to fit a card that was never
        #  going to work in that slot.
        window._start_task(_b.Task.AMIGA_DRIVE)
        drives_only = window._where_the_card_goes()
        check("IDE or SCSI" in drives_only and "cannot start" in drives_only,
              f"a drives-only card is not sent to a PiStorm: {drives_only!r}")
        window._start_task(_b.Task.BOOT_CARD)
        boot_only = window._where_the_card_goes()
        check("PiStorm" in boot_only and "own storage" in boot_only,
              f"a boot-only card says where its drives are: {boot_only!r}")
        window._start_task(_b.Task.NEW_CARD)
        check(window._where_the_card_goes() == "Eject the card and put it in "
              "your PiStorm.", "and an ordinary card reads as it always did")

        #  The community pack is separable, so the two states have to differ.
        window.os_cd_row.set_path("")
        with_none = window.gather().boingbags
        check(with_none == [],
              f"no CD means no BoingBags to name: {with_none}")

        #  A CD carries the whole operating system, so a build taking one must
        #  not still be asking for floppies.  Reported from the running app:
        #  "I am selecting OS3.9 from CD but the config won't apply unless I
        #  select a floppy disc folder!" - Apply stayed off with a 3.9 disc
        #  chosen and nothing actually missing.
        if not HAVE_CD:
            print("  skip  no genisoimage, so the CD checks are not run")
        else:
            #  A task fills the folder from what was found on this machine;
            #  the check is about a card with none.
            window.adf_row.set_path("")
            window.quick_system_source.set_selected(FRESH_SOURCES.index("cd"))
            window._on_source_changed()
            window.os_cd_row.set_path(str(CD_IMAGE))
            window._on_os_cd_chosen()
            check(not window.adf_row.path,
                  "the floppy folder is genuinely empty for this check")
            wanted = window._missing_choices()
            floppies = [item for item in wanted
                        if "floppy" in item or "Workbench disks" in item]
            check(not floppies,
                  f"a CD install does not ask for floppies: {floppies}")
            check(window.gather().os_cd == str(CD_IMAGE),
                  "and the CD reaches the build")
            check(window.gather().os_cd_release == "3.9",
                  f"with its release read off the disc: "
                  f"{window.gather().os_cd_release!r}")
            #  Choosing the CD source and then no CD has to say so, rather
            #  than falling silent because the floppy question no longer
            #  applies either.
            window.os_cd_row.set_path("")
            window._on_os_cd_chosen()
            asked = window._missing_choices()
            check(any("CD image" in item for item in asked),
                  f"a CD install with no CD asks for one: {asked}")
            window.os_cd_row.set_path(str(CD_IMAGE))
            window._on_os_cd_chosen()

            #  What a disc's installer asks is asked of that disc alone, and
            #  the answer has to reach the build.  A switch that is on screen
            #  and changes nothing on the card is worse than no switch.
            #  The stand-in 3.2 disc's Kickstart is a stand-in too, and has
            #  the real one's name: kept where the real one is kept, it would
            #  replace it.  So before that disc is chosen at all.
            window._kickstart_cache = lambda: SCRATCH / "kickstart"
            asked = window.os_cd_options
            check(not any(row.get_visible() for row in asked.values()),
                  "a 3.9 disc is asked none of the 3.2 disc's questions")
            for row in asked.values():
                row.set_active(True)
            check(window.gather().os_cd_options == [],
                  f"and an answer it never asked for does not follow it: "
                  f"{window.gather().os_cd_options}")
            window.os_cd_row.set_path(str(CD32_IMAGE))
            window._on_os_cd_chosen()
            check(window.gather().os_cd_release == "3.2",
                  f"a 3.2 disc is read as one: "
                  f"{window.gather().os_cd_release!r}")
            check(all(row.get_visible() for row in asked.values()),
                  "and its questions are put")
            check(sorted(window.gather().os_cd_options) == sorted(asked),
                  f"an answer given reaches the build: "
                  f"{window.gather().os_cd_options}")
            check(window.famios_licence.get_visible()
                  and not window.gather().famios_licence_accepted
                  and any("licence" in m for m in window._missing_choices()),
                  "FamiOS asks for its licence before the build may start")
            window.famios_licence.set_active(True)
            check(window.gather().famios_licence_accepted
                  and not any("licence" in m
                              for m in window._missing_choices()),
                  "and takes the acceptance")
            check(window.gather().installers == "now",
                  "installers run now, and on the first boot, by default")
            window.installers_row.set_selected(2)
            check(window.gather().installers == "leave",
                  "and the one question about them reaches the build")
            window.installers_row.set_selected(0)
            for row in asked.values():
                row.set_active(False)
            check(window.gather().os_cd_options == [],
                  "and so does taking it back")
            for row in asked.values():
                row.set_active(True)
            answered = window.gather()
            kept = window._keep_other_pages(
                dataclasses.replace(answered, os_cd_options=[]), answered)
            check(kept.os_cd_options == answered.os_cd_options,
                  f"a quick setup keeps the answers: {kept.os_cd_options}")
            for row in asked.values():
                row.set_active(False)
            window.apply(answered)
            check(window.gather().os_cd_options == answered.os_cd_options,
                  f"and a loaded setup gives them back: "
                  f"{window.gather().os_cd_options}")
            roundtrip = jobs.from_dict(jobs.to_dict(answered)) \
                if hasattr(jobs, "from_dict") else answered
            check(roundtrip.os_cd_options == answered.os_cd_options,
                  "and a saved job holds them")
            window.boingbag_row.set_path(str(SCRATCH))
            found = window.boingbag_found.get_subtitle() or ""
            check("no BoingBags" in found or "No .lha" in found,
                  f"3.2 has no BoingBags, and says so: {found!r}")
            for row in asked.values():
                row.set_active(False)
            #  The 3.2 disc carries Kickstarts, and Emu68 loads its Kickstart
            #  from a file - so a PiStorm is given the disc's.  A machine
            #  that boots from the chip on its board is not: what is on a
            #  disc cannot be assumed to be what is soldered in.
            window.quick_system_source.set_selected(FRESH_SOURCES.index("cd"))
            window._on_source_changed()
            window.os_cd_row.set_path(str(CD32_IMAGE))
            window._on_os_cd_chosen()
            before = window.rom_row.path
            window.rom_row.set_path("")
            window.quick_accelerator.set_selected(
                list(machines.Accelerator).index(machines.Accelerator.PISTORM))
            window._on_accelerator_changed()
            given = window.rom_row.path
            check(given.endswith(".rom") and "AmigaOS3.2CD" in given
                  and given.startswith(str(SCRATCH)),
                  f"a PiStorm is given the Kickstart on the disc: {given!r}")
            check(window.gather().kickstart_path == given,
                  "and it reaches the build")
            window.quick_accelerator.set_selected(
                list(machines.Accelerator).index(
                    machines.Accelerator.ACCELERATOR))
            window._on_accelerator_changed()
            check(window.rom_row.path != given,
                  f"a machine with a ROM chip is not: {window.rom_row.path!r}")
            window.quick_accelerator.set_selected(
                list(machines.Accelerator).index(machines.Accelerator.PISTORM))
            window._on_accelerator_changed()
            theirs = SCRATCH / "theirs.rom"
            theirs.write_bytes(amigacd_rom(40, 68))
            window.rom_row.set_path(str(theirs))
            window._on_os_cd_chosen()
            check(window.rom_row.path == str(theirs),
                  f"a Kickstart chosen by hand is left alone: "
                  f"{window.rom_row.path!r}")
            window.rom_row.set_path(before)
            del window._kickstart_cache

            #  Loading a setup chooses its own source, so the one these
            #  checks are being made under is chosen again.
            window.quick_system_source.set_selected(FRESH_SOURCES.index("cd"))
            window._on_source_changed()
            window.os_cd_row.set_path(str(CD_IMAGE))
            window._on_os_cd_chosen()

            #  A row's subtitle is Pango markup, so a label carrying an
            #  ampersand - "BoingBags 3 & 4" - makes GTK refuse the whole
            #  string and keep whatever the row said before.  Reported as
            #  "says updates found, but then also says no folder - but I
            #  selected a folder".
            packs = SCRATCH / "boingbags"
            packs.mkdir(exist_ok=True)
            for name in ("BoingBag39-1.lha", "BB1-4.lha"):
                (packs / name).write_bytes(b"not a real archive")
            window.boingbag_row.set_path(str(packs))
            found = window.boingbag_found.get_subtitle() or ""
            check("archive(s)" in found and "No folder" not in found,
                  f"the packs found are named, not swallowed: {found!r}")

            #  What is providing the processor is a person's choice, so a
            #  quick setup must hand it back rather than reset it.  Reported
            #  as "doesn't persist the accelerator type - defaults to
            #  pistorm".
            window.quick_accelerator.set_selected(
                list(machines.Accelerator).index(
                    machines.Accelerator.ACCELERATOR))
            window._on_accelerator_changed()
            window.quick_accelerator_cpu.set_selected(
                list(machines.Cpu).index(machines.Cpu.M68030))
            saved = window.gather()
            kept = window._keep_other_pages(
                dataclasses.replace(saved, accelerator="pistorm",
                                    accelerator_cpu="", os_cd=""),
                saved)
            check(kept.accelerator == machines.Accelerator.ACCELERATOR.value,
                  f"a quick setup keeps the accelerator: {kept.accelerator}")
            check(kept.accelerator_cpu == machines.Cpu.M68030.value,
                  f"and its processor: {kept.accelerator_cpu!r}")
            check(kept.os_cd == str(CD_IMAGE),
                  "and the CD it was going to install from")

            #  And a loaded setup has to put them back into the widgets.
            window.quick_accelerator.set_selected(
                list(machines.Accelerator).index(machines.Accelerator.PISTORM))
            window._on_accelerator_changed()
            window.apply(saved)
            check(window._accelerator() is machines.Accelerator.ACCELERATOR,
                  f"a loaded setup restores the accelerator: "
                  f"{window._accelerator().value}")
            check(window.os_cd_row.path == str(CD_IMAGE),
                  "and the CD image it named")

            #  And the other direction: a path left in the row after switching
            #  back to floppies must not quietly install from it.
            window.quick_system_source.set_selected(FRESH_SOURCES.index("adf"))
            window._on_source_changed()
            check(window.gather().os_cd == "",
                  "switching back to floppies stops using the CD")

        window.mode_row.set_selected(0)
        window._sync_visibility()
        before = len(window.partition_rows)
        window._add_partition()
        window._add_partition()
        check(len(window.partition_rows) == before + 2, "partitions can be added")
        window._remove_partition(window.partition_rows[-1])
        check(len(window.partition_rows) == before + 1, "partitions can be removed")

        config = builder.BuildConfig(
            mode=builder.BuildMode.IMAGE,
            target="/tmp/pistorm-gui-test.img",
            target_is_device=False,
            source_image=str(SOURCE_IMAGE),
            hdf_image=str(HDF_IMAGE),
            variant="pistorm",
            install_emu68=True,
            boot_size=192 * 1024 * 1024,
            amiga_partitions=[
                builder.AmigaPartitionSpec("DH0", 2 * 1024**3, "PFS3", True, 0),
                builder.AmigaPartitionSpec("DH1", None, "FFS-INTL", False, -128),
            ],
            boot_options=bootcfg.BootOptions(
                hdmi_group=2, hdmi_mode=82, overclock="mild",
                cm4_external_antenna=False, vc4_mem=64, vbr_move=True,
                chip_slowdown=True, extra_cmdline="sd.verbose=1"),
            wifi_ssid="Amiga", wifi_password="secret", wifi_country="IE",
            expand_to_fill=True,
            extra_partitions=[
                builder.AmigaPartitionSpec("DH4", 512 * 1024**2, "PFS3", False, -128),
                builder.AmigaPartitionSpec("DH5", None, "FFS-INTL", False, -128)],
        )
        window.apply(config)
        window.file_row.set_path(config.target)
        result = window.gather()

        check(result.mode is config.mode, "task mode survives a round trip")
        check(result.variant == config.variant, "board choice survives a round trip")
        check(result.source_image == config.source_image, "source image survives")
        #  One image is chosen, and it is either a card or a drive: a drive
        #  left over beside a card image is not carried into the build.
        check(result.hdf_image == "", "a card image task carries no drive")
        check(result.boot_options.hdmi_mode == 82, "HDMI mode survives")
        check(result.boot_options.overclock == "mild", "overclock survives")
        check(result.boot_options.cm4_external_antenna is False, "antenna survives")
        check(result.boot_options.vc4_mem == 64, "vc4.mem survives")
        check(result.boot_options.vbr_move and result.boot_options.chip_slowdown,
              "cmdline switches survive")
        check(result.boot_options.extra_cmdline == "sd.verbose=1", "extra cmdline survives")
        check(result.wifi_ssid == "Amiga" and result.wifi_password == "secret",
              "WiFi settings survive")
        check([p.name for p in result.amiga_partitions] == ["DH0", "DH1"],
              "partition names survive")
        check(result.amiga_partitions[0].size == 2 * 1024**3,
              f"partition size survives (got {result.amiga_partitions[0].size})")
        check(result.amiga_partitions[1].size is None,
              "'rest of the card' partition survives")
        check(result.amiga_partitions[1].dostype == "FFS-INTL", "file system survives")
        check(result.expand_to_fill
              and [p.name for p in result.extra_partitions] == ["DH4", "DH5"]
              and result.extra_partitions[0].size == 512 * 1024**2,
              f"extra partitions survive ({[p.name for p in result.extra_partitions]})")
        check(result.validate() == [], f"gathered config is valid: {result.validate()}")

        window.mode_row.set_selected(0)
        window._sync_visibility()
        check(window.gather().mode is builder.BuildMode.FRESH, "mode switch takes effect")

        #  A layout that arrived with a saved setup is the user's own. It used
        #  to be recorded as though the quick settings had derived it, so the
        #  next relayout replaced the drives someone had arranged - four
        #  partitions saved, one generic layout loaded.
        #  apply() writes every row from the config it is given, so anything a
        #  later check depends on has to be put back afterwards.
        kept_hdf = window.hdf_row.get_path() if hasattr(
            window.hdf_row, "get_path") else window.hdf_row.path
        saved = builder.BuildConfig(
            target=str(SCRATCH / "restored.img"),
            amiga_partitions=[
                builder.AmigaPartitionSpec(name="DH0", volume_name="Workbench",
                                      size=10 * 1024 ** 3, bootable=True),
                builder.AmigaPartitionSpec(name="DH1", volume_name="Games",
                                      size=20 * 1024 ** 3),
                builder.AmigaPartitionSpec(name="DH2", volume_name="Demos",
                                      size=10 * 1024 ** 3),
                builder.AmigaPartitionSpec(name="DH3", volume_name="Work",
                                      size=None),
            ])
        window.apply(saved)
        check([r.spec().volume_name for r in window.partition_rows]
              == ["Workbench", "Games", "Demos", "Work"],
              "a loaded layout reaches the rows")
        #  Anything that would normally redraw the layout must now leave it be.
        window._relayout_partitions()
        names = [r.spec().volume_name for r in window.partition_rows]
        check(names == ["Workbench", "Games", "Demos", "Work"],
              f"a loaded layout survives a relayout ({names})")
        window.quick_pimiga.set_path(str(SCRATCH / "pimiga"))
        names = [r.spec().volume_name for r in window.partition_rows]
        check(names == ["Workbench", "Games", "Demos", "Work"],
              f"a loaded layout survives a quick-setting change ({names})")
        check(window._hand_edited_partitions() is not None,
              "a loaded layout counts as the user's when Apply is pressed")
        window.quick_pimiga.set_path("")

        #  Forgetting the saved setup puts the window back as it started.
        #  Deleting the file alone left everything on screen exactly as it
        #  was, and clearing the widgets by hand left the storage behind.
        window.quick_hdf.set_path(str(HDF_IMAGE))
        window.quick_trapdoor.set_active(True)
        window.extra_row.set_text("sd.verbose=1")
        window.vc4_row.set_value(64)
        window._add_partition()
        window._add_partition()
        window._on_forget_session(None)
        check(window.quick_hdf.path == "" and window.extra_row.get_text() == "",
              "forgetting clears what was chosen")
        check(not window.quick_trapdoor.get_active()
              and window.vc4_row.get_value() == 0,
              "and the switches go back to their defaults")
        after = [r.spec() for r in window.partition_rows]
        #  Not "the same rows as a window that has just opened" - a target has
        #  been chosen since, and the layout follows it. What matters is that
        #  the two drives added by hand are gone and the settings own the
        #  layout again, which is what leaving it alone got wrong.
        check(after == list(window._quick_config().amiga_partitions)
              and window._hand_edited_partitions() is None,
              f"the storage layout goes back to the settings ({len(after)} "
              f"rows, {len(pristine_rows) + 2} before forgetting)")
        check({k for k, r in window.package_rows.items() if r.get_active()}
              == pristine_ticks,
              "and the software ticks are the ones it opened with")

        #  Hand the layout back to the quick settings, or every check after
        #  this one is testing a deliberately protected layout.
        #  The software choices were saved by gather() and never put back,
        #  so loading a setup cleared every tick.
        with_packages = dataclasses.replace(
            saved, package_keys=["whdload", "lha"])
        window.apply(with_packages)
        ticked = {k for k, r in window.package_rows.items() if r.get_active()}
        check({"whdload", "lha"} <= ticked,
              f"the chosen software is restored ({sorted(ticked)})")
        check("newicons" not in ticked,
              "software that was not chosen stays off")
        back = window.gather()
        check(set(back.package_keys) >= {"whdload", "lha"},
              f"and survives a round trip ({back.package_keys})")
        for row in window.package_rows.values():
            row.set_active(False)

        #  Which copy wins when an imported drive already has a program that
        #  was ticked is the user's choice, and it has to survive the round
        #  trip like any other.
        window.mode_row.set_selected(
            next(i for i, m in enumerate(MODES)
                 if m[1] is builder.BuildMode.FRESH))
        window.partition_rows[0].hdf_row.set_path(str(HDF_IMAGE))
        window._sync_visibility()
        check(window.replace_older_row.get_visible(),
              "importing a drive raises the question of which copy wins")
        check(window.gather().replace_older_software,
              "and the newer release is the default answer")
        window.replace_older_row.set_active(False)
        check(not window.gather().replace_older_software,
              "keeping the drive's own copy reaches the build")
        window.replace_older_row.set_active(True)
        for row in window.partition_rows:
            row.hdf_row.set_path("")
        window._sync_visibility()
        check(not window.replace_older_row.get_visible(),
              "and it is not asked when nothing is being imported")

        #  "Adapt the display after writing" sat on the image chooser, which
        #  a build that partitions the card never shows - so a card whose DH0
        #  came from an .hdf had no way to ask for it. It lives with the
        #  display now, on the Amiga page.
        group = window.patch_display_row.get_ancestor(Adw.PreferencesGroup)
        check(group.get_ancestor(Adw.PreferencesPage) is window.page_amiga,
              "the display switch is on the Amiga page")
        fresh_index = next(i for i, m in enumerate(MODES)
                           if m[1] is builder.BuildMode.FRESH)
        window.mode_row.set_selected(fresh_index)
        window.quick_hdf.set_path("")
        for row in window.partition_rows:
            row.hdf_row.set_path("")
        window._sync_visibility()
        check(not window.display_group.get_visible(),
              "a Workbench from floppies is not asked about it")
        window.partition_rows[0].hdf_row.set_path(str(HDF_IMAGE))
        window._sync_visibility()
        check(window.display_group.get_visible(),
              "a drive imported into DH0 is")
        for row in window.partition_rows:
            row.hdf_row.set_path("")
        window._sync_visibility()

        #  The card is written from gather(), and gather() built its boot
        #  options from the widgets alone. enable_slow_ram has no widget - the
        #  machine decides it - so every card went out without
        #  enable_c0_slow, and move_slow_to_chip had nothing to move: a
        #  machine told to give Workbench a megabyte of chip RAM came up with
        #  512K. Found on a real card's cmdline.txt.
        for index, machine in enumerate(machines.MACHINES):
            if machine.key == "a500ecs":
                window.quick_machine.set_selected(index)
        window._on_machine_changed()
        window.quick_trapdoor.set_active(True)
        line = window.gather().boot_options.cmdline()
        check("move_slow_to_chip" in line and "enable_c0_slow" in line,
              f"the trapdoor RAM is mapped as well as moved ({line})")
        window.quick_trapdoor.set_active(False)
        line = window.gather().boot_options.cmdline()
        check("enable_c0_slow" in line and "move_slow_to_chip" not in line,
              f"and the ranges stay mapped without the choice ({line})")

        #  Choosing a display that draws on the Pi's HDMI is choosing the
        #  RTG subsystem with it. Nothing rebuilt the software list when the
        #  display changed, so ticking "both outputs" left Picasso96 off and
        #  the card had no RTG screen modes at all.
        from pistorm_imager.core.machines import Display as _Display
        for wanted in (_Display.BOTH, _Display.RTG_HDMI):
            for index, display in enumerate(_Display):
                if display is wanted:
                    window.quick_display.set_selected(index)
            window._on_display_changed()
            picasso = window.package_rows["picasso96"]
            check(picasso.get_active() and not picasso.get_sensitive(),
                  f"{wanted.name} brings Picasso96 with it and holds it on")
            check("picasso96" in window._chosen_packages(),
                  f"and it reaches the build for {wanted.name}")
        for index, display in enumerate(_Display):
            if display is _Display.NATIVE:
                window.quick_display.set_selected(index)
        window._on_display_changed()
        check(not window.package_rows["picasso96"].get_active(),
              "and a native-only display does not carry it")

        #  The software is chosen on its own page, a category at a time.
        #  A page of switch rows ran to several screens, and then a window
        #  showing everything at once was "too large and cumbersome".
        from gi.repository import Adw as _A                   # noqa: PLC0415
        check(window.software_list.get_ancestor(_A.PreferencesPage)
              is window.page_packages,
              "the software lives on the Packages page")
        check(window.stack.get_child_by_name("packages") is not None,
              "and the Packages page is in the switcher")
        def visible() -> list[str]:
            out, index = [], 0
            while (holder := window.software_list.get_row_at_index(index)):
                if window._software_shown(holder):
                    out.append(holder.package.key)
                index += 1
            return out
        games = list(window._software_views).index(
            packages_mod.Category.GAMES)
        window.software_sidebar.select_row(
            window.software_sidebar.get_row_at_index(games))
        pump()
        check(set(visible()) == {p.key for p in packages_mod.in_category(
                  packages_mod.Category.GAMES)},
              "a category shows its own software and nothing else")
        window.software_sidebar.select_row(
            window.software_sidebar.get_row_at_index(0))
        pump()
        check(set(visible()) == set(window._chosen_packages()),
              "Chosen shows exactly what the card will carry")
        window.software_search.set_text("scumm")
        pump()
        check(visible() and all("scumm" in k for k in visible()),
              f"the search finds across categories ({visible()})")
        window.software_search.set_text("")
        pump()
        check(window.software_counts[window.CHOSEN].get_label()
              == str(len(window._chosen_packages())),
              "the Chosen count is the number ticked")
        before = window.software_counts[window.CHOSEN].get_label()
        window.package_rows["whdload"].set_active(
            not window.package_rows["whdload"].get_active())
        check(window.software_counts[window.CHOSEN].get_label() != before,
              f"and follows the ticks ({before})")
        window.package_rows["whdload"].set_active(
            not window.package_rows["whdload"].get_active())
        window.software_sidebar.select_row(
            window.software_sidebar.get_row_at_index(games))
        pump()

        #  Two packages doing one job clash, and the user is told why before
        #  either goes on - asked about on the tick that made the clash.
        check(packages_mod.CATALOGUE_BY_KEY["deficons"].role
              == packages_mod.CATALOGUE_BY_KEY["newicons"].role != "",
              "DefIcons and NewIcons are both a default-icon system")
        window.package_rows["newicons"].set_active(False)
        window.package_rows["deficons"].set_active(True)
        said = window._package_advice("newicons")
        check(any("DefIcons" in reason for reason in said),
              f"NewIcons is advised against beside DefIcons ({said})")
        check(not any("same job" in r
                      for r in window._package_advice("whdload")),
              "a package with no rival raises no clash")
        window.package_rows["deficons"].set_active(False)

        #  Software that does not suit this card, or is a poor choice on
        #  its AmigaOS, is never greyed out and never ticked in silence: the
        #  user is told why, and may install it anyway.
        unsuited = next((k for k, row in window.package_rows.items()
                         if window._package_advice(k) and not row.get_active()
                         and row.get_sensitive()), None)
        check(unsuited is not None,
              "something on offer does not suit this card, and can be ticked")
        if unsuited is not None:
            #  Asked with the Software page in front of somebody.
            window.stack.set_visible_child_name("packages")
            pump()
            window.package_rows[unsuited].set_active(True)
            pump()
            check(getattr(window, "_advice_dialog", None) is not None,
                  f"ticking {unsuited} asks first")
            check(window.package_rows[unsuited].get_subtitle()
                  .startswith("Not advised here."),
                  "and its row says why before it is ticked")
            dialog = window._advice_dialog
            #  What it brought along is asked about with it, and answered
            #  with it: leaving that off would take the package off too.
            window._answer_advice(
                install=sorted(window._advice_pending | {unsuited}))
            close_dialogs(window)
            check(unsuited in window.gather().against_advice,
                  "installing anyway is kept, so the build installs it")
            window.package_rows[unsuited].set_active(False)
            pump()
            check(unsuited not in window.gather().against_advice,
                  "and taking it off forgets the answer")
            window.package_rows[unsuited].set_active(True)
            pump()
            dialog = window._advice_dialog
            window._answer_advice(leave=[unsuited])
            close_dialogs(window)
            check(not window.package_rows[unsuited].get_active(),
                  "leaving it off unticks it")

        #  Leaving picture.datatype V43 off on AmigaOS 3.2 - which has its
        #  own - took Picasso96 with it, and the display then held the
        #  switch locked off: a card for RTG with no RTG on it.
        for index, display in enumerate(machines.Display):
            if display is machines.Display.BOTH:
                window.quick_display.set_selected(index)
        window._on_display_changed()
        pump()
        real_release = window._os_release
        window._os_release = lambda: (3, 2)
        window.stack.set_visible_child_name("packages")
        window.package_rows["picturedt43"].set_active(True)
        pump()
        window._answer_advice(leave=["picturedt43"])
        dialog = getattr(window, "_advice_dialog", None)
        close_dialogs(window)
        check(window.package_rows["picasso96"].get_active()
              and "picasso96" in window._chosen_packages(),
              "on 3.2, leaving picture.datatype off keeps Picasso96 on")
        #  A clash with what the display holds on is said on the other one:
        #  BlazeWCP is the choice, Picasso96 is the display's.
        window._advice_pending.clear()
        window.package_rows["blazewcp"].set_active(True)
        pump()
        dialog = getattr(window, "_advice_dialog", None)
        check(any("Picasso96" in r for r in window._package_advice("blazewcp"))
              and window.package_rows["blazewcp"].get_subtitle()
              .startswith("Not advised here."),
              "BlazeWCP beside Picasso96 says why, on BlazeWCP's row")
        check(not window.package_rows["picasso96"].get_subtitle()
              .startswith("Not advised here."),
              "and not on Picasso96's, which the display holds on")
        window._answer_advice(leave=["blazewcp"])
        close_dialogs(window)
        window._os_release = real_release
        window._advice_pending.clear()
        #  Back to the release the window really has, and what it needs.
        window._tick_what_is_needed()
        window._refresh_packages()
        pump()

        #  The System step suggests the AmigaOS that suits the machine, and
        #  choosing it sets the system, its Kickstart and its software.
        window._update_summary()
        pump()
        found = getattr(window, "_suggested", None)
        check(found is not None and window.suggest_row.get_visible(),
              "the System step suggests an AmigaOS for this machine")
        if found is not None:
            use = found.instead if found.instead is not None else found
            window._use_suggestion(found.instead is not None)
            pump()
            check(window._system_source() == use.choice.source,
                  f"and using it chooses it ({use.choice.label})")
            check(set(window._chosen_packages()) >= set(use.packages),
                  "with the software load suggested for it")
            close_dialogs(window)
            window._advice_pending.clear()

        #  SysInfo, whose 4.0 carries a guru that Aminet still ships a
        #  patch for - fixed in 4.4, which its Aminet address serves.
        check("sysinfo" in window.package_rows, "SysInfo is on offer")

        #  Dependencies are linked both ways, and a package worth having on
        #  its own is not dragged off with the thing that needed it.
        rows = window.package_rows
        for row in rows.values():
            row.set_active(False)
        rows["igame"].set_active(True)
        check(all(rows[k].get_active() for k in
                  ("mui", "mcc_nlist", "mcc_texteditor", "mcc_urltext")),
              "ticking iGame ticks everything it needs")
        rows["mui"].set_active(False)
        check(not rows["igame"].get_active(),
              "turning MUI off turns off what cannot work without it")
        check(not rows["mcc_nlist"].get_active(),
              "and the classes that were only there for it")
        rows["igame"].set_active(True)
        rows["igame"].set_active(False)
        check(not rows["mcc_nlist"].get_active(),
              "dropping iGame drops the classes nothing else wants")
        check(rows["mui"].get_active(),
              "but MUI stays: it is worth having on its own")
        for row in rows.values():
            row.set_active(False)

        #  A job any package may do: a browser needs a TCP/IP stack, not one
        #  stack, and the two stacks cannot share a card.
        def off() -> None:
            for row in rows.values():
                row.set_active(False)
            window._advice_pending.clear()
            close_dialogs(window)

        rows["netsurf"].set_active(True)
        check(rows["roadshow"].get_active() and rows["mui"].get_active(),
              "ticking a browser brings the recommended stack and MUI")
        rows["roadshow"].set_active(False)
        check(not rows["netsurf"].get_active(),
              "turning the stack off turns off what needs a stack")
        off()
        rows["lwip"].set_active(True)
        rows["netsurf"].set_active(True)
        check(rows["lwip"].get_active() and not rows["roadshow"].get_active(),
              "a stack already ticked does the job: no second one comes")
        rows["lwip"].set_active(False)
        check(not rows["netsurf"].get_active(),
              "and taking that stack off takes the browser with it")
        off()
        rows["netsurf"].set_active(True)
        rows["lwip"].set_active(True)
        check(rows["lwip"].get_active() and not rows["roadshow"].get_active()
              and rows["netsurf"].get_active(),
              "ticking the other stack replaces the first and keeps the "
              "browser, whose job is still done")
        rows["mui"].set_active(False)
        check(not rows["netsurf"].get_active(),
              "unticking a requirement unticks what needs it")
        off()
        #  A pair that is refused is refused on the tick, and what was
        #  switched on only for the refused package goes off again.
        rows["whdload"].set_active(True)
        rows["mmulib"].set_active(True)
        check(rows["whdload"].get_active() and not rows["mmulib"].get_active(),
              "MMULib is refused beside WHDLoad, which stays")
        off()
        rows["mmulib"].set_active(True)
        rows["ags2"].set_active(True)
        check(rows["mmulib"].get_active() and not rows["ags2"].get_active()
              and not rows["whdload"].get_active()
              and not rows["ags2_screens"].get_active(),
              "a package that would bring in WHDLoad is refused beside "
              "MMULib, and what it brought goes with it")
        off()
        rows["neptune"].set_active(True)
        rows["poseidon"].set_active(True)
        check(rows["poseidon"].get_active() and not rows["neptune"].get_active()
              and rows["xhcidriver"].get_active(),
              "the second of two exclusive stacks replaces the first")
        off()
        #  What needs something this card cannot have says so too, on its own
        #  row: nothing is hidden, and nothing is offered without the reason.
        hardware = dict(
            pi=window._pi(),
            cpu=window._machine().cpu_fitted(window._accelerator(),
                                             window._accelerator_cpu()),
            emu68_tag=window._release_tag(), machine=window._machine(),
            emu68=window._runs_emu68())
        gaps = []
        for key in rows:
            for need in packages_mod.expand([key]):
                package = packages_mod.CATALOGUE_BY_KEY[need]
                if need != key and not package.suits(
                        window._machine().chipset, window._display(),
                        **hardware) and not window._package_advice(key):
                    gaps.append((key, need))
        check(not gaps, f"every row that needs what does not suit says so "
                        f"({gaps[:3]})")

        #  USB.  The socket a person picks decides two things written into two
        #  different files - the unit number on the AddUSBHardware line in
        #  S:User-Startup, and whether config.txt turns the onboard OTG socket
        #  into a host port - and an option set in one place and not the other
        #  is the defect this project has been bitten by twice.  So it is
        #  driven here, through the real window, and read back off what
        #  gather() actually produces.
        print()
        print("USB, and the Raspberry Pi that decides whether it can be had")
        #  Everything this block disturbs, so the checks after it are looking
        #  at the window they were written for.
        was_machine = window.quick_machine.get_selected()
        was_release = window.release_row.get_selected()
        for index, machine in enumerate(machines.MACHINES):
            if machine.key == "a500":
                window.quick_machine.set_selected(index)
        window._on_machine_changed()
        pump()

        #  A Pi that could host the driver, so the only thing left to refuse
        #  it is the Emu68 build - which is what the next few checks are
        #  about. Asking about the version on a Pi 3 would read the Pi's
        #  refusal and call it the version's.
        pi_choices = window._pi_choices
        window.quick_pi.set_selected(pi_choices.index(machines.Pi.PI4))
        window._on_pi_changed()
        pump()

        #  The USB driver needs Emu68 1.1, which is what maps the PCIe window
        #  where the controller lives.  1.1 is still a pre-release, so the
        #  newest *stable* build refuses it - and says so rather than leaving
        #  a dead tick box.
        choices = list(getattr(window, "_release_choices", []))

        def choose_release(wanted) -> str:
            for index, release in enumerate(choices):
                if wanted(release.tag):
                    window.release_row.set_selected(index)
                    pump()
                    return release.tag
            return ""

        older = choose_release(lambda tag: not emu68.at_least(tag, (1, 1)))
        if older:
            check(rows["poseidon"].get_subtitle().startswith(
                      "Not advised here.") and window._package_advice("poseidon"),
                  f"Emu68 {older} cannot reach the controller, so USB is "
                  f"advised against")
            check("Emu68 1.1" in rows["poseidon"].get_subtitle(),
                  f"and says which build it wants: "
                  f"{rows['poseidon'].get_subtitle()}")
        newer = choose_release(lambda tag: emu68.at_least(tag, (1, 1)))
        check(bool(newer) or not choices,
              f"an Emu68 that can drive it is on offer ({newer or 'offline'})")

        window.quick_pi.set_selected(pi_choices.index(machines.Pi.PI3))
        window._on_pi_changed()
        pump()
        check(rows["poseidon"].get_subtitle().startswith("Not advised here.")
              and "Pi" in rows["poseidon"].get_subtitle(),
              "a Pi 3 has no xHCI controller, so the USB stack is advised "
              "against, and says so")
        check("Raspberry Pi 4B" in rows["poseidon"].get_subtitle(),
              f"and says which Pi it wants: {rows['poseidon'].get_subtitle()}")
        check(not window.usb_group.get_visible(),
              "and no socket is asked about, there being none")

        window.quick_pi.set_selected(pi_choices.index(machines.Pi.PI4))
        window._on_pi_changed()
        pump()
        check(rows["poseidon"].get_sensitive(),
              "a Pi 4B has one, so the USB stack is on offer")
        rows["poseidon"].set_active(True)
        pump()
        check(rows["xhcidriver"].get_active(),
              "ticking the stack brings the host controller driver with it")
        check(rows["mui"].get_active(),
              "and MUI, without which Trident opens no window")
        check(window.usb_group.get_visible(),
              "and now the socket is worth asking about")

        config = window.gather()
        check(config.pi_model == machines.Pi.PI4.value,
              f"the Pi reaches the build ({config.pi_model!r})")
        check(config.usb_port == machines.UsbPort.VL805.value,
              f"and the socket, defaulting to the USB-A ones "
              f"({config.usb_port!r})")
        check(config.boot_options.otg_mode is None,
              "the USB-A sockets need nothing adding to config.txt")
        lines = builder._package_startup_lines(config, credit={})
        check(any("xhci.device 1" in line for line in lines),
              f"and the startup line attaches unit 1, which is what those "
              f"sockets are: {[l for l in lines if 'xhci' in l]}")

        sockets = window._usb_ports()
        window.usb_port_row.set_selected(sockets.index(machines.UsbPort.OTG))
        pump()
        config = window.gather()
        check(config.usb_port == machines.UsbPort.OTG.value,
              f"choosing the OTG port reaches the build ({config.usb_port!r})")
        check(config.boot_options.otg_mode is True,
              "and config.txt is told to make it a host port")
        text = config.boot_options.apply_config(bootcfg.ConfigTxt("")).text()
        check("otg_mode=1" in text,
              f"which is a line in the file, not merely a field: {text!r}")
        lines = builder._package_startup_lines(config, credit={})
        check(any("xhci.device 0" in line for line in lines),
              f"and the startup line moves to unit 0 with it: "
              f"{[l for l in lines if 'xhci' in l]}")

        #  The mirror of it.  A card with no USB stack must not have its
        #  socket quietly reconfigured, and a line in config.txt that changes
        #  what the hardware does is exactly the kind nobody would look for.
        rows["poseidon"].set_active(False)
        pump()
        config = window.gather()
        check(config.boot_options.otg_mode is None,
              "with no USB stack the OTG socket is left as the release had it")
        check(config.usb_port == "",
              f"and no socket is claimed ({config.usb_port!r})")
        check(not window.usb_group.get_visible(),
              "and the question goes away with the software that asked it")

        #  Neptune is the other stack. Ticking it brings the same driver and
        #  asks the same question, and the two never share a card.
        rows["neptune"].set_active(True)
        pump()
        check(rows["xhcidriver"].get_active() and rows["mui"].get_active(),
              "Neptune brings the host controller driver and MUI too")
        check(window.usb_group.get_visible(),
              "and asks which socket as well")
        check(any(line.startswith("C:USBStart >NIL: xhci.device ")
                  and "{" not in line for line in
                  builder._package_startup_lines(window.gather(), credit={})),
              "its one startup line names the unit")
        rows["poseidon"].set_active(True)
        pump()
        check(rows["poseidon"].get_active() and not rows["neptune"].get_active(),
              "ticking Poseidon takes Neptune off, one stack to a card")
        rows["harald"].set_active(True)
        pump()
        check(not rows["harald"].get_active(),
              "Harald is refused beside Poseidon, which has no Bluetooth class")
        rows["neptune"].set_active(True)
        pump()
        check(rows["neptune"].get_active() and not rows["poseidon"].get_active(),
              "choosing Neptune instead takes Poseidon off")
        rows["harald"].set_active(True)
        pump()
        check(rows["harald"].get_active() and rows["neptune"].get_active(),
              "and Harald is then allowed beside it")
        check(window.gather().package_keys.index("neptune")
              < window.gather().package_keys.index("harald"),
              "after Neptune, so its startup line follows Neptune's")
        rows["poseidon"].set_active(True)
        pump()
        check(rows["neptune"].get_active() and rows["harald"].get_active()
              and not rows["poseidon"].get_active(),
              "Poseidon is refused beside Neptune and Harald, so the card "
              "keeps a USB stack")
        rows["harald"].set_active(False)
        rows["neptune"].set_active(False)
        pump()
        rows["harald"].set_active(True)
        pump()
        check(rows["harald"].get_active() and not rows["neptune"].get_active()
              and not rows["xhcidriver"].get_active(),
              "Harald alone needs no USB stack for the Pi's own chip")
        rows["harald"].set_active(False)
        pump()
        check(not any("AddUSBHardware" in line for line in
                      builder._package_startup_lines(config, credit={})),
              "and nothing attaches a stack that is not there")

        for row in rows.values():
            row.set_active(False)

        #  The network settings belong to a TCP/IP stack: nothing to ask
        #  without one, and what is asked reaches the build.
        print()
        print("Network settings")
        check(not window.network_group.get_visible(),
              "no stack on the card, so no network question")
        stack = next(p.key for p in packages_mod.CATALOGUE
                     if p.role == packages_mod.ROLE_TCP_IP_STACK
                     and p.download is not None and not p.download.manual
                     and p.key in rows and rows[p.key].get_sensitive())
        rows[stack].set_active(True)
        pump()
        check(window.network_group.get_visible(),
              f"a stack ({stack}) is chosen, so the question is asked")
        check(not window.net_address_row.get_visible(),
              "DHCP needs no address fields")
        config = window.gather()
        check(config.net_mode == "dhcp" and not config.net_address,
              "and DHCP is what the build gets until it is changed")
        window.net_mode_row.set_selected(1)
        pump()
        check(window.net_address_row.get_visible()
              and window.net_netmask_row.get_visible()
              and window.net_gateway_row.get_visible(),
              "a fixed address shows its fields")
        window.net_address_row.set_text("192.168.1.50")
        window.net_netmask_row.set_text("255.255.255.0")
        window.net_gateway_row.set_text("192.168.1.1")
        window.net_dns1_row.set_text("9.9.9.9")
        window.net_hostname_row.set_text("bigbox")
        pump()
        config = window.gather()
        check((config.net_mode, config.net_address, config.net_netmask,
               config.net_gateway, config.net_dns1, config.net_hostname)
              == ("static", "192.168.1.50", "255.255.255.0", "192.168.1.1",
                  "9.9.9.9", "bigbox"),
              "the fields reach the build")
        check(not config.network_problems(), "and they are fit")
        window.net_gateway_row.set_text("10.0.0.1")
        pump()
        check(any("not in the network" in p
                  for p in window.gather().network_problems()),
              "a gateway off the subnet is refused")
        window.net_gateway_row.set_text("192.168.1.1")
        pump()
        saved = window.gather()
        window.net_mode_row.set_selected(0)
        window.net_address_row.set_text("")
        window._restore_network(saved)
        pump()
        check(window.net_mode_row.get_selected() == 1
              and window.net_address_row.get_text() == "192.168.1.50"
              and window.net_hostname_row.get_text() == "bigbox",
              "a saved job puts the fields back")
        rows[stack].set_active(False)
        pump()
        check(not window.network_group.get_visible(),
              "and they go away with the stack")
        window.net_mode_row.set_selected(0)
        for row in (window.net_address_row, window.net_netmask_row,
                    window.net_gateway_row, window.net_dns1_row,
                    window.net_hostname_row):
            row.set_text("")

        for row in rows.values():
            row.set_active(False)

        #  AGA-PISTORM: an add-on that goes onto the boot partition rather
        #  than onto an Amiga drive. Its own instructions ask for a Windows PC
        #  for this step. The machine and the Emu68 build are already what it
        #  wants from the USB checks above; what is left is the chip RAM,
        #  which is the requirement a real machine actually fails.
        print()
        print("AGA-PISTORM, and the boot partition it goes onto")
        from pistorm_imager.core import bootaddon as _bootaddon
        addons = [a for a in _bootaddon.CATALOGUE if a.writable_boot]
        if not addons:
            check(False, "no boot add-on needs a writable boot partition")
        else:
            addon = addons[0]
            row = window.addon_rows[addon.key]
            #  A stand-in download where the tool looks, so the row can say
            #  where the archive it would use is rather than how to get one.
            from test_bootaddon import make_download
            store = SCRATCH / "addon-store"
            store.mkdir(exist_ok=True)
            make_download(store)
            real_roots = _bootaddon.search_roots
            _bootaddon.search_roots = lambda extra=None: [store]
            try:
                sizes = window._chip_ram_choices
                window.quick_chip_ram.set_selected(sizes.index(512))
                window._on_chip_ram_changed()
                pump()
                check(not row.get_sensitive(),
                      "an unexpanded A500 has not the chip RAM for it")
                check("chip RAM" in row.get_subtitle(),
                      f"and the row says so: {row.get_subtitle()}")

                window.quick_chip_ram.set_selected(sizes.index(2048))
                window._on_chip_ram_changed()
                pump()
                check(row.get_sensitive(),
                      "with a 2 MB Agnus it is on offer")
                check("will be taken from" in row.get_subtitle(),
                      f"and names the archive it found: {row.get_subtitle()}")

                #  The switch this holds on is the one that lets the Amiga
                #  write to the partition it was installed onto. Without it
                #  the add-on's own installer fails at its last step, on the
                #  Amiga, long after this tool has stopped watching.
                window.unit0_row.set_active(False)
                pump()
                row.set_active(True)
                pump()
                check(window.unit0_row.get_active(),
                      "choosing it makes the boot partition writable")
                check(not window.unit0_row.get_sensitive(),
                      "and holds that switch there while it lasts")
                config = window.gather()
                check(config.boot_addons == [addon.key],
                      f"the add-on reaches the build ({config.boot_addons})")
                check(config.chip_ram == 2048,
                      f"and the chip RAM with it ({config.chip_ram})")
                check(config.boot_options.sd_unit0_rw,
                      "and so does the switch it held on")
                check("sd.unit0=rw" in config.boot_options.cmdline(),
                      f"which is a word on the command line: "
                      f"{config.boot_options.cmdline()}")

                row.set_active(False)
                pump()
                check(window.unit0_row.get_sensitive(),
                      "turning it off gives the switch back")
                check(window.gather().boot_addons == [],
                      "and nothing is installed")

                #  A machine that already has AGA does not want AGA emulated.
                for index, machine in enumerate(machines.MACHINES):
                    if machine.key == "a1200":
                        window.quick_machine.set_selected(index)
                window._on_machine_changed()
                pump()
                check(not row.get_sensitive(),
                      "an A1200 already has AGA, so it is refused there")
                check("AGA" in row.get_subtitle(),
                      f"and says why: {row.get_subtitle()}")
            finally:
                _bootaddon.search_roots = real_roots

        window.release_row.set_selected(was_release)
        window.quick_machine.set_selected(was_machine)
        window._on_machine_changed()
        pump()

        #  A size typed for a card is a guess, and "125G" means 125 GiB - nine
        #  gigabytes more than a card sold as 125 GB. When a card is in front
        #  of us its capacity is known, so it is used and the box is closed.
        from pistorm_imager.core import devices as _devices
        card = _devices.Device(path="/dev/nonexistent-test", name="mmcblk0",
                               size=125_000_000_000, model="TestCard",
                               vendor="", transport="sd", removable=True,
                               hotplug=True, read_only=False, partitions=[])
        window.device_list = [card]
        from pistorm_imager.ui.window import combo as _combo
        labels = _combo(["Select a card", card.description])
        window.device_row.set_model(labels)
        window.device_row.set_model(_combo(["Select a card",
                                              card.description]))
        window.target_row.set_selected(0)
        window.target_row.set_selected(0)
        window.file_size_row.set_text("125G")          # the trap: 125 GiB
        window.device_row.set_selected(1)
        check(not window.file_size_row.get_sensitive(),
              "the size box is closed while writing to a card")
        check(window.gather().image_size == card.size,
              f"the card's own capacity is the size "
              f"({window.gather().image_size} vs {card.size})")
        check("125" in window.file_size_row.get_title()
              and "GB" in window.file_size_row.get_title(),
              f"the card is named with both readings ({window.file_size_row.get_title()!r})")
        #  Choosing a card for a split build's drives wrote its size into
        #  the size box, whose change came back round and wrote it again:
        #  the window recursed until Python stopped it, and hung.
        was_task = window._task
        window._start_task(builder.Task.SPLIT)
        window.drives_device_row.set_model(_combo(["Select a card",
                                                   card.description]))
        window.drives_kind_row.set_selected(0)
        calls = []
        real = window._drives_target_changed
        window._drives_target_changed = lambda: (calls.append(1), real())
        window.drives_device_row.set_selected(1)
        window._drives_target_changed = real
        #  The size box's own change comes back a pass or two and is turned
        #  away; with the bug this never returned at all.
        check(len(calls) <= 4 and window._drives_target()[0] == card.path,
              f"choosing the drives' card settles at once ({len(calls)} "
              f"passes, {window._drives_target()})")
        #  What will build but is probably not meant goes on the Review
        #  page; the bar keeps to one line and counts them. Appended to the
        #  bar, they grew it until it covered the page.
        import unittest.mock as _mock                          # noqa: PLC0415
        said = ["A first concern. " * 12, "A second one."]
        with _mock.patch.object(builder.BuildConfig, "concerns",
                                lambda self, **_k: said), \
                _mock.patch.object(window, "_missing_choices", lambda *_a: []), \
                _mock.patch.object(builder.BuildConfig, "validate",
                                   lambda self: []):
            window._update_summary()
            bar = window.summary.get_text()
            check("\n" not in bar and "2 things worth checking" in bar
                  and all(c in window.concerns_label.get_text() for c in said)
                  and window.concerns_group.get_visible(),
                  f"the bar is one line and the concerns are on Review "
                  f"({bar!r})")
        window._update_summary()
        check(not window.concerns_group.get_visible()
              or window.gather().concerns(),
              "and the Review page lets them go when they are settled")
        #  The plan of what will be written is on Review, worked out when it
        #  is opened, and writes and fetches nothing to do it.
        def refused(*_a, **_k):
            raise AssertionError("the plan touched a card or the network")
        window.written_expander.set_expanded(False)
        window._update_summary()
        with _mock.patch.object(builder, "run_build", refused), \
                _mock.patch.object(builder, "_open_target", refused), \
                _mock.patch.object(packages_mod, "download_archive", refused), \
                _mock.patch.object(emu68, "fetch_releases", refused):
            window.written_expander.set_expanded(True)
            shown = window.written_label.get_text()
            window._update_summary()
            window.written_expander.set_expanded(False)
        check("Partitions" in shown and "Boot partition" in shown,
              f"Review shows what will be written ({shown[:60]!r})")
        check(window.written_label.get_text() == shown
              or "Partitions" in window.written_label.get_text(),
              "and keeps it up to date while it is open")
        window.drives_device_row.set_selected(0)
        window._start_task(was_task or builder.Task.NEW_CARD)

        window.device_row.set_selected(0)
        window.target_row.set_selected(1)
        window.target_row.set_selected(1)
        check(window.file_size_row.get_sensitive(),
              "and opens again for an image file")
        check("32GB as cards are sold" in window.file_size_row.get_title(),
              f"which says which unit it means ({window.file_size_row.get_title()!r})")
        window.file_size_row.set_text("125G")
        window._show_size()
        said = window.quick_size_info.get_subtitle()
        check("binary" in said and "125GB" in said,
              f"a bare G is called out as binary ({said!r})")
        window.file_size_row.set_text("125GB")
        window._show_size()
        said = window.quick_size_info.get_subtitle()
        check("binary" not in said,
              f"and an explicit GB is left alone ({said!r})")
        window.device_list = []

        #  The whole setup, not one field at a time. Three separate things
        #  were saved faithfully and never restored - the drives, the software
        #  and the Emu68 release - and each was found only when somebody
        #  noticed it missing. This compares every field at once.
        window.target_row.set_selected(1)
        window.target_row.set_selected(1)
        window.file_row.set_path(str(SCRATCH / "roundtrip.img"))
        window.file_row.set_path(str(SCRATCH / "roundtrip.img"))
        window.file_size_row.set_text("40GB")
        for key in ("whdload", "lha"):
            if key in window.package_rows:
                window.package_rows[key].set_active(True)
        saved_config = window.gather()
        saved_state = window.interface_state()
        #  Ticking WHDLoad here asks whether it suits; the question is not
        #  this check's, and left open it holds up every dialog after it.
        close_dialogs(window)
        session = SCRATCH / "session.json"
        jobs.save_session(saved_config, saved_state, session)

        #  Scramble everything the load has to put back.
        window.file_size_row.set_text("8GB")
        window.file_row.set_path(str(SCRATCH / "somewhere-else.img"))
        for row in window.package_rows.values():
            row.set_active(False)
        loaded, state, _reduced = jobs.load_session(session)
        window._apply_saved(loaded, state)
        back = window.gather()

        differences = []
        for field in dataclasses.fields(saved_config):
            want, got = (getattr(saved_config, field.name),
                         getattr(back, field.name))
            if field.name == "package_keys":
                want, got = sorted(want), sorted(got)
            if field.name == "amiga_partitions":
                want = [dataclasses.asdict(x) for x in want]
                got = [dataclasses.asdict(x) for x in got]
            if want != got:
                differences.append(f"{field.name}: saved {want!r}, back {got!r}")
        check(not differences,
              "every field of a saved setup survives the round trip"
              + ("" if not differences else ": " + "; ".join(differences)))

        #  A saved setup names the Emu68 build it was made against, and the
        #  list it has to be found in arrives from GitHub after the setup
        #  does. Falling to the newest stable one swapped a card built on a
        #  beta onto a different Emu68 without saying so.
        from pistorm_imager.core import emu68 as _emu68
        assets = ["v1.0.7-Emu68-pistorm.zip", "v1.1.0-beta.1-Emu68-pistorm.zip"]
        window.releases = [
            _emu68.Release(tag="v1.1.0-beta.1", name="1.1 beta 1",
                           prerelease=True, published="2025-01-02",
                           assets=assets),
            _emu68.Release(tag="v1.0.7", name="1.0.7", prerelease=False,
                           published="2024-01-01", assets=assets),
        ]
        window.variant_row.set_selected(
            [v.key for v in _emu68.VARIANTS].index("pistorm"))
        beta = dataclasses.replace(window.gather(), release_tag="v1.1.0-beta.1")
        window.apply(beta)
        check(window.gather().release_tag == "v1.1.0-beta.1",
              f"a saved Emu68 release is restored ({window.gather().release_tag!r})")
        #  And a setup that named none still gets the newest stable build.
        plain = dataclasses.replace(window.gather(), release_tag="")
        window.apply(plain)
        check(window.gather().release_tag == "v1.0.7",
              f"with none saved, the newest stable is chosen ({window.gather().release_tag!r})")
        #  The summary is written before that list arrives, so it says an
        #  Emu68 release is still needed; nothing rewrote it once one was
        #  there, and a loaded setup sat on "Still needed" for ever.
        window.releases = []
        rewrites = []
        real_update = window._update_summary
        window._update_summary = lambda: rewrites.append(1)
        window._releases_loaded([
            _emu68.Release(tag="v1.0.7", name="1.0.7", prerelease=False,
                           published="2024-01-01", assets=assets)])
        window._releases_failed("no network")
        window._update_summary = real_update
        check(len(rewrites) == 2,
              f"the summary is rewritten when the Emu68 list settles ({rewrites})")
        window.releases = []
        window._update_summary()
        #  Hand the layout back to the quick settings and put the hard disk
        #  chooser back: every check after this one depends on both.
        window._derived_partitions = [r.spec() for r in window.partition_rows]
        window._relayout_partitions()
        window.hdf_row.set_path(kept_hdf)

        #  The PiMiga summary must update even before a target is chosen: it
        #  used to sit after an early return and so never ran.
        window.target_row.set_selected(0)          # SD card, none selected
        window.device_row.set_selected(0)          # the "Select a card" row
        pimiga = SCRATCH / "pimiga" / "disks"
        for drive in ("System", "Games", "Demos", "Work"):
            (pimiga / drive).mkdir(parents=True, exist_ok=True)
        before = window.quick_pimiga_info.get_subtitle()
        window.quick_pimiga.set_path(str(SCRATCH / "pimiga"))
        after = window.quick_pimiga_info.get_subtitle()
        check(after != before and "Found" in after,
              f"PiMiga content is described without a target chosen ({after!r})")
        window.quick_pimiga.set_path("")
        check("Nothing chosen" in window.quick_pimiga_info.get_subtitle(),
              "clearing the PiMiga folder resets the description")
        #  Put the target back: later checks gather a full configuration.
        window.target_row.set_selected(1)
        window.file_row.set_path(str(SCRATCH / "restored.img"))

        #  Saved settings must carry the hardware choices, not just the build:
        #  a BuildConfig alone cannot say which Amiga or which display.
        window.quick_machine.set_selected(
            next(i for i, m in enumerate(__import__(
                "pistorm_imager.core.machines", fromlist=["x"]).MACHINES)
                if m.key == "a600"))
        window.quick_trapdoor.set_active(True)
        window.file_size_row.set_text("32G")
        window.quick_pimiga.set_path(str(SCRATCH / "pimiga"))
        saved = window.interface_state()
        check(saved["machine"] == "a600",
              "interface state captures the hardware choices")
        #  The target and the card size belong to the configuration. Kept here
        #  as well they went stale the moment either was set on its own page,
        #  and this state is applied last, so the stale copy won.
        check("card_size" not in saved and "target_kind" not in saved
              and "image_path" not in saved,
              f"the config's own settings are not duplicated ({sorted(saved)})")

        window.quick_machine.set_selected(0)
        window.quick_pimiga.set_path("")
        window.apply_interface_state(saved)
        restored = window.interface_state()
        check(restored["machine"] == "a600", "machine is restored")
        check(restored["pimiga_folder"] == saved["pimiga_folder"],
              "folders are restored")

        #  A 125 GiB image target, then a session saved when the quick screen
        #  still said "SD card" at 59 GiB: the configuration has to win.
        big = dataclasses.replace(
            window.gather(), target=str(SCRATCH / "big.img"),
            target_is_device=False, image_size=125 * 1024 ** 3)
        window.apply(big)
        window.apply_interface_state(dict(saved, card_size="59.48G",
                                          target_kind=0,
                                          image_path="/tmp/somewhere-else.img"))
        check(window.file_size_row.get_text().startswith("125"),
              f"the card size survives loading ({window.file_size_row.get_text()!r})")
        check(window.gather().target == str(SCRATCH / "big.img"),
              f"the target survives loading ({window.gather().target!r})")
        check(window.gather().image_size == 125 * 1024 ** 3,
              f"and so does its size ({window.gather().image_size})")
        #  apply() protects the layout it was given; hand it back, or the
        #  checks below are testing a layout deliberately left alone.
        window._derived_partitions = [r.spec() for r in window.partition_rows]
        window.file_size_row.set_text("32G")

        #  A source defines the partition layout, so changing it must redraw
        #  it: the rows are what a build reads, and leaving them behind would
        #  copy from a place the user had just cleared.
        window.quick_system_source.set_selected(0)          # "Choose for me"
        window.target_row.set_selected(1)
        window.target_row.set_selected(1)
        window.file_row.set_path(str(SCRATCH / "layout.img"))
        pimiga_root = SCRATCH / "pimiga"
        for drive in ("System", "Games", "Demos", "Work"):
            (pimiga_root / "disks" / drive).mkdir(parents=True, exist_ok=True)
        window.quick_pimiga.set_path(str(pimiga_root))
        with_source = window.gather().amiga_partitions
        check(len(with_source) == 4 and all(p.content_folder for p in with_source[1:]),
              f"a PiMiga source lays out its drives ({[p.name for p in with_source]})")
        #  Every choice that shapes the layout must redraw it, or the page and
        #  the build disagree about what is being made.
        window.file_size_row.set_text("16GB")
        smaller = window.gather().amiga_partitions
        check(sum(p.size or 0 for p in smaller) < sum(p.size or 0 for p in with_source),
              "changing the card size resizes the partitions")

        window.quick_work.set_active(False)
        window.quick_pimiga.set_path("")
        without = window.gather().amiga_partitions
        check(not any(p.content_folder for p in without),
              "clearing the source clears the partitions that came from it")
        check(len(without) == 1,
              f"turning off the work drive leaves one partition ({len(without)})")
        window.quick_work.set_active(True)
        check(len(window.gather().amiga_partitions) == 2,
              "turning it back on restores it")

        #  A layout the user has edited by hand must survive the next change.
        window.partition_rows[0].name_row.set_text("DX0")
        window.file_size_row.set_text("8GB")
        kept = [p.name for p in window.gather().amiga_partitions]
        check("DX0" in kept, f"a hand-edited partition is not overwritten ({kept})")

        #  Editing a partition must not discard what the editor does not show:
        #  a drive whose contents come from PiMiga would otherwise be built
        #  empty, with nothing to say so.
        rich = builder.AmigaPartitionSpec(
            "DH2", 2 * 1024**3, "PFS3", False, -128,
            content_folder="/somewhere/Games", volume_name="Games",
            exclude=["WHDLOAD/AGA"], overlays=[("/a/b", "C")])
        for row in list(window.partition_rows):
            window.partition_group.remove(row)
        window.partition_rows.clear()
        window._add_partition(rich)
        back = window.partition_rows[0].spec()
        check(back.content_folder == "/somewhere/Games",
              "editing a partition keeps where its contents come from")
        check(back.volume_name == "Games", "volume name survives")
        check(back.exclude == ["WHDLOAD/AGA"], "exclusions survive")
        check(back.overlays == [("/a/b", "C")], "overlays survive")
        window.partition_rows[0].volume_row.set_text("Spiele")
        check(window.partition_rows[0].spec().volume_name == "Spiele",
              "volume name is editable")
        check(window.partition_rows[0].spec().content_folder == "/somewhere/Games",
              "editing the volume name does not lose the contents")
        #  Leave a partition the later checks can actually build.
        for row in list(window.partition_rows):
            window.partition_group.remove(row)
        window.partition_rows.clear()
        window._add_partition(
            builder.AmigaPartitionSpec("DH0", None, "PFS3", True, 0))

        #  The boot partition takes its space from the Amiga drives, so typing
        #  a size there has to reach the layout - it used to be ignored by the
        #  quick setup and then overwritten by it.
        window.quick_system_source.set_selected(0)
        window.file_size_row.set_text("8GB")
        window.boot_size_row.set_text("512M")
        check(window.gather().boot_size == 512 * 1024 * 1024,
              f"the boot size is used ({window.gather().boot_size})")
        check(window._quick_config().boot_size == 512 * 1024 * 1024,
              "the quick setup uses it too, rather than its own default")
        window.boot_size_row.set_text("256M")

        #  The primary source is one choice of three, and the two it is not
        #  must not be left holding paths that would still reach the build.
        window.apply_interface_state({"system_source": "adf",
                                      "pimiga_folder": "", "hdf_source": ""})
        check(window._primary() == "default" and window._system_source() == "adf",
              "Default installs Workbench from floppies")
        check(not window.quick_pimiga.get_visible()
              and not window.quick_hdf.get_visible(),
              "Default shows neither source chooser")
        window.quick_primary.set_selected(1)
        check(window.quick_pimiga.get_visible()
              and not window.quick_system_source.get_visible(),
              "PiMiga replaces the operating system question")
        check(window._system_source() == "none",
              "PiMiga with no folder yet installs nothing")
        window.quick_pimiga.set_path(str(SCRATCH / "pimiga"))
        check(window._system_source() == "pimiga", "a PiMiga folder is the system")
        window.quick_primary.set_selected(2)
        # ---------------------------------------------- the clutter list
        print("\nclutter the card is better off without")
        window.quick_hdf.set_path(str(CLUTTER_IMAGE))
        window._refresh_clutter()
        offered = {where: row.get_active()
                   for where, row in window.clutter_rows.items()}
        check(bool(offered), f"found on a drive that has some: {sorted(offered)}")
        check("Spare" in offered, "the empty drawer is offered")
        check("MyFiles/UAE" in offered,
              "the drawer of emulator-only scripts is offered")
        check(window.clutter_group.get_visible(),
              "and the group is shown when there is something in it")
        #  What is ticked has to reach the card, or the list is decoration.
        for row in window.clutter_rows.values():
            row.set_active(True)
        leaving = window.gather().leave_out
        check("Spare" in leaving and "MyFiles/UAE" in leaving,
              f"ticked clutter reaches leave_out: {leaving}")
        #  ...and with those going, the assign pointing into one is reported.
        window._refresh_clutter()
        assigns = [w for w in window.clutter_rows if "Assign" in w]
        check(any("A-Spare" in w for w in assigns),
              f"the assign into a removed drawer is reported: {assigns}")
        check(not any("A-Games" in w for w in assigns),
              "and the one into a drawer that stays is left alone")
        for row in window.clutter_rows.values():
            row.set_active(False)
        window.quick_hdf.set_path("")
        window._refresh_clutter()
        #  The row's wording and its default both depend on the rest of the
        #  page. Created once and then skipped, it kept the wording and the
        #  switch it was born with - so a card went out still carrying an
        #  installer that had bricked one.
        window.quick_hdf.set_path(str(CLUTTER_IMAGE))
        for key, row in window.package_rows.items():
            if key == "iconlib":
                row.set_active(False)
        window._refresh_clutter()
        risky = window.clutter_rows.get("Extras/Install/Icons")
        check(risky is not None,
              f"the boot-script installer is offered: {sorted(window.clutter_rows)}")
        if risky is not None:
            check(not risky.get_active(),
                  "and is only a question while nothing replaces it")
            for key, row in window.package_rows.items():
                if key == "iconlib" and row.get_sensitive():
                    row.set_active(True)
            window._refresh_clutter()
            risky = window.clutter_rows.get("Extras/Install/Icons")
            check(risky.get_active(),
                  "choosing the icon library switches it on")
            check("already installs" in risky.get_subtitle(),
                  f"and says why: {risky.get_subtitle()}")
            #  An answer the user has given is not overwritten.
            risky.set_active(False)
            window._refresh_clutter()
            check(not window.clutter_rows["Extras/Install/Icons"].get_active(),
                  "an answer you have given survives a refresh")

        window.quick_hdf.set_path("")
        window._refresh_clutter()
        check(not window.clutter_group.get_visible(),
              "and the group hides again with no drive chosen")

        # ---------------------------------------- a card with no Amiga drive
        #  The pinned rule for this project: an option on screen that does not
        #  change the card is worse than no option, because it looks honoured.
        print("\na card with no Amiga drive")
        window.mode_row.set_selected(0)
        window._sync_visibility()
        before = len(window.partition_rows)
        window.boot_only_row.set_active(True)
        built = window.gather()
        check(built.boot_only, "the switch reaches the build")
        check(built.amiga_partitions == [],
              f"and no drives go with it: {built.amiga_partitions}")
        check(not window.partition_group.get_visible(),
              "the layout is hidden while it cannot apply")
        check(len(window.partition_rows) == before,
              "but the rows are kept, not destroyed")
        check(built.validate() == [],
              f"no drives is valid, not an error: {built.validate()}")
        window.boot_only_row.set_active(False)
        back = window.gather()
        check(not back.boot_only and len(back.amiga_partitions) == before,
              "and switching back restores exactly the layout that was there")
        check(window.partition_group.get_visible(), "with the rows on screen again")

        # ------------------------- one drive, several lists, one set of answers
        #  The page shows the same drive through several lists, and they
        #  describe the same facts. Assembled independently they contradicted
        #  each other: AWeb was switched on under "older copies", meaning
        #  remove it, and switched on under "already installed on the drive",
        #  meaning keep it, and moving either switch did nothing to the other.
        print("\none drive, several lists, one set of answers")

        cover = type(window)._covered_by
        check(cover("Programs/Thing", ["Programs/Thing"]),
              "a path being dropped is covered by itself")
        check(cover("Programs/Thing/Sub", ["Programs/Thing"]),
              "and so is anything inside it")
        check(not cover("Programs/Thingamajig", ["Programs/Thing"]),
              "but a longer name is a different drawer")
        check(not cover("Programs/Thing", ["Programs/Other"]),
              "and an unrelated drawer is not covered")

        #  Every removal list feeds the one shared answer, not just the one
        #  the original exclusion happened to be written for.
        class _Row:
            def __init__(self, on): self._on = on
            def get_active(self): return self._on
        keep = dict(window.older_rows), dict(window.broken_rows), \
            dict(window.clutter_rows), dict(window.arrives_rows)
        window.older_rows = {"Programs/Older": _Row(True)}
        window.broken_rows = {"Programs/Broken": _Row(True)}
        window.clutter_rows = {"Programs/Clutter": _Row(True),
                               "Programs/Kept": _Row(False)}
        window.arrives_rows = {}
        removing = set(window._being_removed())
        for where in ("Programs/Older", "Programs/Broken", "Programs/Clutter"):
            check(where in removing, f"{where} counts as being removed")
        check("Programs/Kept" not in removing,
              "a removal row switched off does not count")
        window.older_rows, window.broken_rows, window.clutter_rows, \
            window.arrives_rows = keep

        #  And the tie itself, driven through the real window on the real
        #  drive when it is here: answering one list re-derives the other.
        drive = Path.home() / "Downloads/ClassicWB_FULL_v28/System.hdf"
        if drive.exists():
            window.quick_hdf.set_path(str(drive))
            #  Every package that suits this machine, so the older-copy search
            #  has something to supersede whatever the drive happens to carry.
            #  Nothing is named: the ticks come from the catalogue and the
            #  answers from the drive, so this holds for any setup.
            was_settling = getattr(window, "_settling_packages", False)
            window._settling_packages = True
            ticked = {}
            try:
                for key, row in window.package_rows.items():
                    ticked[key] = row.get_active()
                    if row.get_sensitive():
                        row.set_active(True)
            finally:
                window._settling_packages = was_settling
            window._refresh_older_copies()
            window._refresh_what_cannot_work()
            window._refresh_what_arrives()
            clash = [k for k in window.arrives_rows
                     if cover(k, window._being_removed())]
            check(not clash,
                  f"no program is in two lists at once: {clash}")
            picked = next((d for d, r in window.older_rows.items()
                           if r.get_active()), None)
            if picked is not None:
                check(picked not in window.arrives_rows,
                      f"{picked} is not also listed as arriving")
                window.older_rows[picked].set_active(False)
                check(picked in window.arrives_rows,
                      "and it comes back when the removal is switched off")
                window.older_rows[picked].set_active(True)
                check(picked not in window.arrives_rows,
                      "and goes again when it is switched back on")
            else:
                print("  --   nothing on this drive is superseded; tie not driven")
            window._settling_packages = True
            try:
                for key, was in ticked.items():
                    window.package_rows[key].set_active(was)
            finally:
                window._settling_packages = was_settling
            window.quick_hdf.set_path("")
            window._refresh_what_arrives()
        else:
            print("  --   ClassicWB is not on this machine; tie not driven")

        # ------------------------------------- icons on the Workbench desktop
        print("\nicons on the Workbench desktop")
        window.quick_hdf.set_path(str(CLUTTER_IMAGE))
        window._refresh_desktop()
        rows = window.desktop_rows
        check("Tools/Commodities/CXHandler" in rows,
              f"the desktop list is read: {sorted(rows)}")
        check(all(r.get_active() for r in rows.values()),
              "everything the drive put there stays until somebody says otherwise")
        check("also in Tools/Commodities" in
              rows["Tools/Commodities/CXHandler"].get_subtitle(),
              "and it says where the icon can be found anyway")
        rows["Tools/Commodities/CXHandler"].set_active(False)
        cfg = window.gather()
        check(cfg.off_desktop == ["Tools/Commodities/CXHandler"],
              f"turning one off reaches the build: {cfg.off_desktop}")
        #  The distinction that matters: off the desktop, not off the card.
        check("Tools/Commodities/CXHandler" not in cfg.leave_out,
              "and it is not confused with leaving the program out")
        rows["Tools/Commodities/CXHandler"].set_active(True)
        window.quick_hdf.set_path("")
        window._refresh_desktop()
        check(not window.desktop_group.get_visible(),
              "and the group hides with no drive chosen")

        check(window.quick_pimiga.path == "" and window.quick_hdf.get_visible(),
              "choosing an image drops the PiMiga folder")
        #  A drive built for another machine is warned about. The check that
        #  says so existed for weeks without ever being called, so this asks
        #  whether the warning reaches the screen, not merely that it exists.
        from pistorm_imager.core import presets as _presets
        original = _presets.check_image_for_machine
        _presets.check_image_for_machine = \
            lambda *a, **k: ["installs display modes this machine cannot produce"]
        try:
            window.quick_hdf.set_path(str(HDF_IMAGE))
            said = window.quick_hdf_info.get_subtitle()
        finally:
            _presets.check_image_for_machine = original
        check("cannot produce" in said,
              f"an image built for another machine is warned about ({said!r})")

        window.quick_primary.set_selected(0)
        check(window.quick_hdf.path == "" and window.quick_pimiga.path == "",
              "going back to Default drops both")
        state = window.interface_state()
        check(state["primary_source"] == "default",
              "the primary source is saved with the session")
        window.apply_interface_state({"system_source": "image",
                                      "hdf_source": str(HDF_IMAGE)})
        check(window._primary() == "image",
              "a session saved before the split still picks the right source")

        #  A tree can hold more than this machine can run - the AGA games on
        #  an OCS A500 - so what to leave out is editable per partition.
        from pistorm_imager.ui.window import PartitionRow as _PR  # noqa: PLC0415
        from pistorm_imager.core import machines as _m  # noqa: PLC0415

        #  A tree divided into categories, some of which an A500 cannot run.
        tree = SCRATCH / "GamesTree" / "WHDLOAD"
        for name in ("AGA", "CD32", "OCS", "Cinemaware"):
            (tree / name / "Something").mkdir(parents=True, exist_ok=True)

        row = _PR(builder.AmigaPartitionSpec("DH1", None, "PFS3",
                                             volume_name="Games"),
                  on_remove=lambda _r: None, on_change=None,
                  machine=lambda: _m.MACHINES_BY_KEY["a500"])
        check(row.spec().exclude == [],
              "a partition with no content leaves nothing out")
        row.hdf_row.set_path(str(SCRATCH / "GamesTree"))
        found = sorted(row._category_rows)
        check(len(found) == 4, f"the tree's categories are listed ({found})")
        check(sorted(row.spec().exclude) == ["WHDLOAD/AGA", "WHDLOAD/CD32"],
              f"an A500 leaves out what it cannot run ({row.spec().exclude})")
        row._category_rows["WHDLOAD/AGA"].set_active(False)
        check(row.spec().exclude == ["WHDLOAD/CD32"],
              "the default can be overridden per category")

        aga = _PR(builder.AmigaPartitionSpec("DH2", None, "PFS3"),
                  on_remove=lambda _r: None, on_change=None,
                  machine=lambda: next(m for m in _m.MACHINES if m.aga))
        aga.hdf_row.set_path(str(SCRATCH / "GamesTree"))
        check(aga.spec().exclude == [],
              f"an AGA machine leaves nothing out ({aga.spec().exclude})")

        kept = _PR(builder.AmigaPartitionSpec("DH3", None, "PFS3",
                                              exclude=["WHDLOAD/Nowhere"]),
                   on_remove=lambda _r: None, on_change=None,
                   machine=lambda: _m.MACHINES_BY_KEY["a500"])
        kept.hdf_row.set_path(str(SCRATCH / "GamesTree"))
        check("WHDLOAD/Nowhere" in kept.spec().exclude,
              "an exclusion the tree cannot explain is kept, not dropped")

        #  Applying the quick setup must not throw away partitions that have
        #  been arranged by hand.
        window._derived_partitions = [r.spec() for r in window.partition_rows]
        check(window._hand_edited_partitions() is None,
              "an untouched layout is not treated as hand-edited")
        window.partition_rows[0].volume_row.set_text("MyOwnName")
        edited = window._hand_edited_partitions()
        check(edited is not None and edited[0].volume_name == "MyOwnName",
              "an edited layout is noticed and would be kept")

        #  The first screen is the choice of task, and is the whole window
        #  until one is chosen. Each task then shows its own steps, in the
        #  order their choices gate one another, front to back.
        from pistorm_imager.core import builder as _bt          # noqa: PLC0415
        from pistorm_imager.ui.window import TASK_STEPS         # noqa: PLC0415
        window._leave_task()
        pump()

        def shown_steps() -> list:
            order, page = [], window.stack.get_pages()
            for index in range(page.get_n_items()):
                item = page.get_item(index)
                if item.get_visible():
                    order.append(item.get_name())
            return order

        check(shown_steps() == ["quick"],
              f"the choice of task is the only page to begin with "
              f"({shown_steps()})")
        check(not window.bottom_bar.get_visible(),
              "with nothing to go back to, summarise or write yet")
        for task in _bt.Task:
            window._start_task(task)
            pump()
            check(shown_steps() == list(TASK_STEPS[task])
                  and window.stack.get_visible_child_name()
                  == TASK_STEPS[task][0],
                  f"{task.name} takes its own steps, in its order "
                  f"({shown_steps()})")
        check(TASK_STEPS[_bt.Task.NEW_CARD][0] == "amiga"
              and TASK_STEPS[_bt.Task.REBUILD][0] == "target",
              "the machine comes first, or the card where it already exists")

        #  Next and Back walk the steps; Write is only on the last.
        window._start_task(_bt.Task.NEW_CARD)
        pump()
        check(window.next_button.get_visible()
              and not window.write_button.get_visible(),
              "the first step offers Next, not Write")
        #  Each step is saved as it is left, so a window that has to be
        #  killed does not take the setup with it.
        from pistorm_imager.core import jobs as _jobs           # noqa: PLC0415
        _jobs.session_file().unlink(missing_ok=True)
        for _ in TASK_STEPS[_bt.Task.NEW_CARD][1:]:
            window._go_next()
        pump()
        check(_jobs.have_session(), "moving between steps saves the session")
        check(window.stack.get_visible_child_name() == "review"
              and window.write_button.get_visible()
              and not window.next_button.get_visible(),
              "the last step is Review, and offers Write")
        window._go_back()
        check(window.stack.get_visible_child_name() == "target",
              "Back goes one step back")
        window.stack.set_visible_child_name("amiga")
        window._go_back()
        pump()
        check(window._task is None and shown_steps() == ["quick"],
              "and from the first step, back to the choice of task")

        #  Settings belong on the page they are about.
        window._start_task(_bt.Task.NEW_CARD)
        for group, page_name in ((window.group_hardware, "amiga"),
                                 (window.group_primary, "source"),
                                 (window.os_group, "source"),
                                 (window.group_sizes, "storage"),
                                 (window.emu68_group, "options"),
                                 (window.group_plan, "review")):
            holder = group.get_ancestor(Adw.PreferencesPage)
            found = holder is window.stack.get_child_by_name(page_name)
            check(found, f"a group lives on the {page_name} page")

        #  Write follows the choices themselves - there is no separate Apply
        #  to forget - and a missing Kickstart is not a gap: Emu68 uses the
        #  ROM chip in the Amiga, as a card set up by hand does.
        window.file_row.set_path(str(SCRATCH / "gate.img"))
        window.rom_row.set_path("")
        from pistorm_imager.core import emu68 as _e
        window.releases = [_e.Release(                # as if the list had loaded
            tag="v1.0.7", name="1.0.7", prerelease=False, published="2024-01-01",
            assets=[f"v1.0.7-Emu68-{v.key}.zip" for v in _e.VARIANTS])]
        if window.adf_row.path:
            wait_for(lambda: getattr(window, "_adf_disks", None),
                     "the Workbench disks to be identified")
        window._update_summary()
        missing = window._missing_choices()
        check(not [m for m in missing if "Kickstart" in m],
              f"no Kickstart is asked for ({missing})")
        check(window.write_button.get_sensitive() == (not missing),
              f"Write is offered exactly when nothing is missing ({missing})")
        window.stack.set_visible_child_name("review")
        pump()
        check(window.missing_group.get_visible() == bool(missing),
              "and Review lists whatever still is")

        #  Editing storage has to show up in the plan the user reads before
        #  pressing Write; it used to describe the quick settings alone.
        window.file_row.set_path(str(SCRATCH / "plan.img"))
        window._update_summary()
        before = window.quick_plan.get_text()
        window.partition_rows[0].volume_row.set_text("PlanCheck")
        window._update_summary()
        after = window.quick_plan.get_text()
        check(before != after and "PlanCheck" in after,
              "a storage change shows up in the plan")

        #  Software ticked on the Amiga page has to reach the build.  It used
        #  to be carried only by the quick setup, so ticking a package and
        #  pressing Write from the pages themselves built a card without it.
        window.mode_row.set_selected(0)                   # a fresh card
        window.quick_system_source.set_selected(0)        # from floppies
        window.adf_row.set_path(str(ADF_FOLDER))
        window._refresh_packages()
        for key in ("whdload", "fblit"):
            if key in window.package_rows:
                window.package_rows[key].set_active(True)
        chosen = window._chosen_packages()
        config = window.gather()
        check(set(config.package_keys) == set(chosen) and bool(chosen),
              f"chosen software reaches the build ({chosen})")
        check(config.package_chipset and config.package_display,
              "the machine and display travel with it")
        close_dialogs(window)

        #  A folder is genuinely hard to pick in the GTK dialog - you have to
        #  highlight it from its parent, and once inside it nothing is
        #  selected and Open greys out - so a path can be typed or pasted.
        window.quick_pimiga.set_text("/mnt/pimiga/home/pi/pimiga")
        check(window.quick_pimiga.path == "/mnt/pimiga/home/pi/pimiga",
              "a typed path is taken as the choice")
        window.quick_pimiga.set_text("'/mnt/pimiga/home/pi/pimiga'")
        check(window.quick_pimiga.path == "/mnt/pimiga/home/pi/pimiga",
              "a quoted path pastes cleanly")
        window.quick_pimiga.set_text("file:///mnt/pimiga/home/pi/pimiga")
        check(window.quick_pimiga.path == "/mnt/pimiga/home/pi/pimiga",
              "a file:// URI from a file manager pastes cleanly")
        window.quick_pimiga.set_path("")

        #  A partition can take its contents from an image of its own, so a
        #  drive out of an .hdf can be added to a PiMiga card rather than
        #  replacing it.
        from pistorm_imager.ui.window import PartitionRow  # noqa: PLC0415
        extra = PartitionRow(
            builder.AmigaPartitionSpec("DH4", None, "PFS\\3",
                                       content_folder="/somewhere/Games"),
            on_remove=lambda _r: None, on_change=None)
        #  Which software a drive keeps survives being built and edited -
        #  and the row is built with a source, whose callbacks read it.
        keeper = PartitionRow(
            builder.AmigaPartitionSpec("DH1", None, "PFS\\3",
                                       content_folder="/somewhere/Programs",
                                       software=["Internet"]),
            on_remove=lambda _r: None, on_change=None)
        check(keeper.spec().software == ["Internet"],
              "a drive's software survives being shown")
        system = PartitionRow(
            builder.AmigaPartitionSpec("DH0", 4095 * 1024 * 1024, "PFS\\3",
                                       bootable=True),
            on_remove=lambda _r: None, on_change=None)
        check(system.spec().size == 4095 * 1024 * 1024,
              f"a drive's size survives being shown exactly "
              f"({system.size_row.get_text()})")
        keeper._software_rows["Tools"].set_active(True)
        check(set(keeper.spec().software) == {"Internet", "Tools"},
              "ticking a kind keeps it on that drive")
        check(keeper.software_group.get_visible(),
              "a drive other than the boot drive offers to keep software")
        keeper.boot_row.set_active(True)
        check(not keeper.software_group.get_visible(),
              "the boot drive does not: it keeps what no other drive is given")
        check("Libraries (ticked for you)" not in keeper._software_rows,
              "libraries are AmigaOS's and are never offered")

        #  Either a folder or an image is a valid answer for a partition's
        #  contents - PiMiga's Games and Demos drives are folders - so the row
        #  offers both and works out which was chosen.
        folder = SCRATCH / "GamesTree"
        folder.mkdir(exist_ok=True)
        extra.hdf_row.set_path(str(folder))
        spec = extra.spec()
        check(spec.content_folder == str(folder) and spec.content_hdf == "",
              "a folder fills the partition from a tree of files")

        extra.hdf_row.set_path(str(HDF_IMAGE))
        listed = [extra.hdf_part_row.get_model().get_string(i)
                  for i in range(extra.hdf_part_row.get_model().get_n_items())]
        check(any("DH0" in text for text in listed)
              and any("DH1" in text for text in listed),
              f"the drives in the image are offered by name ({len(listed)} entries)")
        extra.choose_drive("dh1")
        check(extra.spec().content_hdf == str(HDF_IMAGE)
              and extra.spec().content_hdf_partition == "DH1"
              and extra.spec().content_folder == "",
              "an image replaces the folder source rather than joining it")

        #  The display choice lives on the Quick setup page but decides what
        #  happens to a copied system's graphics setup.  gather() is what a
        #  build actually reads, so it has to carry it: without this, applying
        #  a quick setup and pressing Write removed the emulator's RTG driver
        #  instead of replacing it, however the display was set.
        displays = list(machines.Display)
        window.quick_display.set_selected(displays.index(machines.Display.RTG_HDMI))
        window._sync_visibility()
        check(window.gather().rtg_display,
              "an RTG display reaches the build")
        check(not window.quick_workbench_screen.get_visible(),
              "one output leaves no screen to choose between")
        window.quick_display.set_selected(displays.index(machines.Display.BOTH))
        window._sync_visibility()
        check(window.quick_workbench_screen.get_visible(),
              "two outputs offer a choice of where Workbench opens")
        both = window.gather()
        check(both.rtg_display and both.native_display,
              "both outputs reach the build")
        check(both.workbench_on_rtg, "Workbench defaults to the RTG screen")
        window.quick_workbench_screen.set_selected(1)
        check(not window.gather().workbench_on_rtg,
              "choosing the Amiga's own output reaches the build")
        state = window.interface_state()
        check(state["workbench_screen"] == "native",
              "where Workbench opens is saved with the session")
        window.quick_display.set_selected(displays.index(machines.Display.NATIVE))
        window._sync_visibility()
        check(not window.gather().rtg_display
              and not window.gather().workbench_on_rtg,
              "a native-only display cannot put Workbench on RTG")

        #  The Quick setup page builds a whole configuration from the machine
        #  and the card.  Everything chosen on another page - the WiFi network,
        #  the volume name, the boot switches - used to come back at its
        #  default the moment Apply was pressed, and the session was then saved
        #  in that state, so those settings could not be kept at all.
        window.mode_row.set_selected(0)
        window._sync_visibility()
        window.quick_primary.set_selected(0)
        window.target_row.set_selected(1)
        window.target_row.set_selected(1)
        window.file_row.set_path(str(SCRATCH / "quick.img"))
        window.file_row.set_path(str(SCRATCH / "quick.img"))
        window.file_size_row.set_text("8G")
        window.ssid_row.set_text("Amiga")
        window.psk_row.set_text("hunter2")
        window.country_row.set_text("IE")
        window.volume_row.set_text("PiMiga")
        window.overclock_row.set_selected(1)
        window.swapdf_row.set_active(True)
        window.unit0_row.set_active(True)
        window.extra_row.set_text("sd.verbose=1")
        window.install_emu_row.set_active(False)

        quick = window._quick_config()
        check(quick.wifi_ssid == "Amiga" and quick.wifi_password == "hunter2"
              and quick.wifi_country == "IE",
              f"the quick setup keeps the WiFi settings ({quick.wifi_ssid!r})")
        check(quick.amiga_volume_name == "PiMiga",
              f"it keeps the volume name ({quick.amiga_volume_name!r})")
        check(quick.boot_options.overclock == "mild"
              and quick.boot_options.swap_df0_with_df1
              and quick.boot_options.sd_unit0_rw,
              "it keeps the boot switches only a person can set")
        check(not quick.install_emu68, "it keeps Emu68 installation turned off")

        #  The machine's own cmdline options share one field with whatever was
        #  typed there, so neither may swallow the other - and the machine's
        #  have to go away again when the switch behind them does.
        a500 = next(i for i, m in enumerate(machines.MACHINES) if m.key == "a500")
        window.quick_machine.set_selected(a500)
        window.quick_trapdoor.set_active(True)
        words = window._quick_config().boot_options.extra_cmdline.split()
        check("move_slow_to_chip" in words and "sd.verbose=1" in words,
              f"both sets of cmdline options survive ({words})")
        window.quick_trapdoor.set_active(False)
        words = window._quick_config().boot_options.extra_cmdline.split()
        check("move_slow_to_chip" not in words and "sd.verbose=1" in words,
              f"turning the switch off removes only its own option ({words})")

        #  Every menu item must be reachable as an action, or choosing it does
        #  nothing and the menu stays open.
        for name in ("save-settings", "load-settings", "export-settings",
                     "forget-session",
                     "inspect-target", "check-updates", "about"):
            check(window.lookup_action(name) is not None,
                  f"menu action {name} exists")

        _check_application_updates(window)
        _check_amipi603(window)

        #  A combo row cuts its value off on the right and its items at the
        #  popup's width, which hid the end of every card name in the split
        #  build's drives chooser. Every one on the window shows them whole.
        cut = sorted(name for name, value in vars(window).items()
                     if isinstance(value, Adw.ComboRow)
                     and not value.get_use_subtitle())
        check(not cut, f"every combo row shows its value in full ({cut})")

        #  Loading a setup on the first screen goes into its task, at the
        #  first step that still wants something - or Review, when nothing
        #  does - rather than leaving the setup applied out of sight.
        from pistorm_imager.ui.window import step_for            # noqa: PLC0415
        routed = {
            "a card or an image file to write to, on the Target step": "target",
            "The boot partition must be at least 64 MiB": "target",
            "Kickstart ROM not found: /x.rom": "amiga",
            "Folder of Kickstarts for WHDLoad not found: /x": "packages",
            "an Emu68 release - still looking, or choose a local archive on "
            "the Emu68 step": "options",
            "A WiFi network was given without a password": "options",
            "No folder of Workbench disk images was given": "source",
            "a CD image this recognises as AmigaOS": "source",
            "Hard disk image not found: /x.hdf": "source",
            "Define at least one Amiga partition": "storage",
            "DH1: folder not found: /x": "storage",
            "AmigaOS is installed onto DH0, which must use FFS or PFS3 (it "
            "is set to FAT95)": "storage",
            "The drives add up to 9 GiB, 1 GiB more than the 8 GiB card":
                "storage",
        }
        wrong = {m: (step_for(m), want) for m, want in routed.items()
                 if step_for(m) != want}
        check(not wrong, f"each still-needed item is sent to its step ({wrong})")
        saved = window.gather(require_target=False)
        state = window.interface_state()
        window._leave_task()
        pump()
        window._apply_saved(saved, state)
        window._take_up_loaded_setup()
        pump()
        landed = window.stack.get_visible_child_name()
        check(window._task is not None and landed in window._steps
              and landed == window._first_step_needing_attention(),
              f"loading from the first screen lands in the task, at the "
              f"first step needing attention ({window._task}, {landed}, "
              f"missing {window._missing_choices()[:2]})")
        if landed == "review":
            import dataclasses as _dc                            # noqa: PLC0415
            window._leave_task()
            window._apply_saved(_dc.replace(saved, target=""), state)
            window._take_up_loaded_setup()
            pump()
            check(window.stack.get_visible_child_name() == "target",
                  f"and one with no card chosen lands on Target "
                  f"({window.stack.get_visible_child_name()})")
            window._apply_saved(saved, state)

        #  The task is saved with the setup and comes back with it - a split
        #  build came back as a plain new card, its drives' target lost.
        from pistorm_imager.core import jobs as _jobs2           # noqa: PLC0415
        split_file = SCRATCH / "split-setup.json"
        window._start_task(builder.Task.SPLIT)
        window.drives_kind_row.set_selected(1)               # an image file
        window.drives_file_row.set_path(str(SCRATCH / "drives.hdf"))
        window.drives_size_row.set_text("4GB")
        window.target_row.set_selected(1)
        window.file_row.set_path("")                         # no card yet
        _jobs2.save_session(window.gather(require_target=False),
                            window.interface_state(), split_file)
        for drives in (True, False):
            if not drives:
                window._start_task(builder.Task.SPLIT)
                window.drives_file_row.set_path("")
                _jobs2.save_session(window.gather(require_target=False),
                                    window.interface_state(), split_file)
            window._start_task(builder.Task.NEW_CARD)
            window._leave_task()
            config, state, _r = _jobs2.load_session(split_file)
            window._apply_saved(config, state)
            window._take_up_loaded_setup(state)
            pump()
            check(window._task is builder.Task.SPLIT
                  and (not drives or window._drives_target()[:2]
                       == (str(SCRATCH / "drives.hdf"), False)),
                  f"a split build loads as one, its drives' target "
                  f"{'with' if drives else 'not yet'} chosen "
                  f"({window._task}, {window._drives_target()})")
        _jobs2.session_file().unlink(missing_ok=True)
        window._remember_session()
        check(_jobs2.have_session(),
              "a setup with no card chosen yet is still remembered")
        window._start_task(builder.Task.NEW_CARD)
        window._apply_saved(saved, state)

        #  The PiMiga card: its tile is first on the second row, and taking
        #  it up fixes what the card is built around and the screen PiMiga
        #  was laid out for.
        tiles = list(window.task_tiles)
        check(tiles.index(builder.Task.PIMIGA) == 3,
              f"the PiMiga card is first on the second row "
              f"({tiles.index(builder.Task.PIMIGA)})")
        select_matching(window.quick_display, machines.Display,
                        lambda display: display is machines.Display.NATIVE)
        window._start_task(builder.Task.PIMIGA)
        pump()
        check(window._primary() == "pimiga"
              and not window.quick_primary.get_sensitive(),
              "the PiMiga card is built around PiMiga, and that is fixed")
        check(window._display().uses_rtg,
              f"and on an RTG screen ({window._display().name})")
        check(builder.Task.PIMIGA in window.task_tiles
              and window.quick_pimiga._filters,
              "PiMiga can be chosen as its image as well as a folder")
        window._start_task(builder.Task.NEW_CARD)
        pump()
        check(window.quick_primary.get_sensitive()
              and window._primary() == "default",
              "and on a new card the choice is the user's again, starting "
              "from a drive of its own rather than the PiMiga tile's")

        #  WHDLoad's Kickstarts are asked for under the software, and only
        #  while WHDLoad is ticked.
        from pistorm_imager.core import packages as _pk          # noqa: PLC0415
        whdload = next(p.key for p in _pk.CATALOGUE if p.kickstart_drawer)
        page = window.whdload_rom_group.get_ancestor(Adw.PreferencesPage)
        check(page is window._step_pages["packages"],
              "the WHDLoad Kickstart folder is on the Software step")
        was = window.package_rows[whdload].get_active()
        for ticked in (True, False):
            window.package_rows[whdload].set_active(ticked)
            window._count_software()
            check(window.whdload_rom_group.get_visible() is ticked,
                  f"and shown only while WHDLoad is ticked ({ticked})")
        window.package_rows[whdload].set_active(was)
        window._count_software()
        close_dialogs(window)

        #  A package's questions are rows under the software, shown only while
        #  it is ticked, and what is picked is stored in the setup.
        asker = next(p for p in _pk.CATALOGUE if p.choices)
        question = asker.choices[0]
        other = next(o for o in question.values if o != question.default)
        row = window.choice_rows[(asker.key, question.key)]
        page = window.choice_group.get_ancestor(Adw.PreferencesPage)
        check(page is window._step_pages["packages"],
              "the software choices are on the Software step")
        was = window.package_rows[asker.key].get_active()
        for ticked in (True, False):
            window.package_rows[asker.key].set_active(ticked)
            window._count_software()
            check(row.get_visible() is ticked
                  and window.choice_group.get_visible() is ticked,
                  f"a package's choice is shown only while it is ticked "
                  f"({ticked})")
        window.package_rows[asker.key].set_active(True)
        window._count_software()
        check(row.get_selected() == question.values.index(question.default),
              "the choice starts on its default")
        check(window.gather().package_choices == {},
              "and a default is not stored")
        row.set_selected(question.values.index(other))
        gathered = window.gather()
        check(gathered.package_choices == {asker.key: {question.key: other}},
              f"a picked option is stored ({gathered.package_choices})")
        option = next(o for o in question.options if o.value == other)
        check(row.get_subtitle() == GLib.markup_escape_text(
            option.help or question.help),
              "and its help is shown")
        row.set_selected(question.values.index(question.default))
        window.apply(gathered)
        check(row.get_selected() == question.values.index(other),
              "a loaded setup restores the pick")
        row.set_selected(question.values.index(question.default))
        window.package_rows[asker.key].set_active(was)
        window._count_software()
        close_dialogs(window)

        #  One tile writes any image; the file decides whether it is a card
        #  written as it is or a drive with a boot partition built round it.
        check(builder.Task.DRIVE_IMAGE not in window.task_tiles
              and builder.Task.PREPARED in window.task_tiles,
              "one tile for writing an image, card or drive")
        window.task_tiles[builder.Task.PREPARED].emit("clicked")
        window.image_row.set_path(str(HDF_IMAGE))
        window.file_row.set_path(str(SCRATCH / "quick.img"))
        window._sync_visibility()
        check(window._task is builder.Task.DRIVE_IMAGE
              and window.hdf_row.path == str(HDF_IMAGE),
              f"a drive image makes the task a drive's ({window._task})")
        check(window.hdf_group.get_visible(), "HDF mode reveals the hard disk chooser")
        check(not window.partition_group.get_visible(),
              "HDF mode hides the partition editor (the RDB comes from the image)")
        problems = window.gather().validate()
        check(problems == [], f"HDF mode config is valid ({problems})")
        #  The plan used to walk the partition list, which this task does not
        #  use, and so announced an empty DH0 on a card whose whole point was
        #  the drive in the image.
        window._describe_plan()
        plan = window.quick_plan.get_text()
        check("left empty" not in plan and HDF_IMAGE.name in plan,
              "the plan describes the drives inside the image")

        #  A prepared system is chosen by downloading its image: the entry
        #  names it, says where to get it, and follows what the file is.
        import zipfile as _zipfile                          # noqa: PLC0415
        from test_distributions import TestIdentify         # noqa: PLC0415
        helper = TestIdentify("test_the_match_ignores_case")
        os.environ["XDG_CACHE_HOME"] = str(SCRATCH / "cache")
        caffeine = SCRATCH / "caffeine.zip"
        with _zipfile.ZipFile(caffeine, "w") as archive:
            archive.write(helper.card_with_volume("CaffeineOS"),
                          "CaffeineOS/system.img")
        helper.doCleanups()
        notes = SCRATCH / "notes.zip"
        with _zipfile.ZipFile(notes, "w") as archive:
            archive.writestr("readme.txt", "hello")
        window.task_tiles[builder.Task.PREPARED].emit("clicked")
        window.image_row.set_path("")
        window.system_row.set_selected(0)
        window.system_row.set_selected(1)
        window._sync_visibility()
        check(window._picked_system().key == "caffeineos"
              and window.system_steps.get_visible()
              and "download" in window.system_steps.get_subtitle().lower(),
              "the CaffeineOS entry shows how to get it")
        window.image_row.set_path(str(notes))
        settle(0.5)
        check("holds no disk image" in window.image_info.get_subtitle(),
              "a zip with no image says so")
        window.system_row.set_selected(0)
        window.image_row.set_path(str(caffeine))
        for _ in range(100):
            settle(0.1)
            if window._image_system:
                break
        check(window.system_row.get_selected() == 1
              and "CaffeineOS" in window.image_info.get_subtitle(),
              "a zipped CaffeineOS image selects its entry")
        window.system_row.set_selected(0)
        window.image_row.set_path(str(SOURCE_IMAGE))
        settle(0.5)
        window.system_row.set_selected(1)
        check("not CaffeineOS" in window.system_steps.get_subtitle(),
              "another image is said not to be CaffeineOS")
        window.system_row.set_selected(0)
        window.image_row.set_path("")

        #  A card built from floppies has to be able to be pointed at the
        #  floppies.  The quick start reported what it had found and offered
        #  no way to correct it, because the choosers live on pages it does
        #  not show - so "build a new card, install from my floppy images"
        #  led to a screen with nowhere to select them.
        from gi.repository import Adw as _Adw
        from pistorm_imager.ui.window import FRESH_SOURCES as _SOURCES

        def group_of(row):
            g = row.get_ancestor(_Adw.PreferencesGroup)
            return g.get_title() if g is not None else "nowhere"

        window._start_task(builder.Task.NEW_CARD)
        pump()
        check(group_of(window.adf_row) == "Workbench floppy images"
              and window.os_group.get_ancestor(_Adw.PreferencesPage)
              is window.page_source,
              "a new card offers the ADF chooser on its System step")
        check(group_of(window.rom_row) == "Kickstart ROM",
              "and the Kickstart chooser on its Machine step")
        #  An earlier check left an .hdf selected, and an .hdf source
        #  correctly rules a floppy install out - so start from a clean one.
        window.quick_hdf.set_path("")
        window.quick_system_source.set_selected(_SOURCES.index("adf"))
        pump()
        check(window.adf_row.get_visible(),
              "choosing a floppy install shows the folder chooser")

        #  And the workflow must get them back, or its own pages come up
        #  with nothing to choose a Kickstart or the disks with.
        window._set_customising(True)
        pump()
        check(group_of(window.rom_row) == "Kickstart ROM",
              f"the Kickstart chooser returns to its page "
              f"(it is on {group_of(window.rom_row)!r})")
        check(group_of(window.adf_row) == "Workbench floppy images",
              f"the ADF chooser returns to its page "
              f"(it is on {group_of(window.adf_row)!r})")
        #  A drive imported from an image can need the Workbench disks as
        #  well - ClassicWB's brings no Workbench of its own - and nothing
        #  asked for them: the demand was made only once a folder had already
        #  been chosen, so a card that needs the disks and has none said
        #  nothing at all and built, unbootable.
        from pistorm_imager.core import presets as _presets
        from pistorm_imager.ui.window import PRIMARY_SOURCES as _PRIMARY
        real_inspect = _presets.inspect_image_system
        _presets.inspect_image_system = lambda path, partition="": (
            _presets.ImageSystem(label="Workbench", found={"bootable": True}))
        try:
            window._floppy_need = {}
            window.adf_row.set_path("")
            window.mode_row.set_selected(
                next(i for i, m in enumerate(MODES)
                     if m[1] is builder.BuildMode.FRESH))
            window.quick_primary.set_selected(_PRIMARY.index("image"))
            window.quick_hdf.set_path(str(HDF_IMAGE))
            pump()
            check(window._imported_needs_floppies(),
                  "a drive that brings no Workbench is recognised")
            wanted = [m for m in window._missing_choices()
                      if "floppy images" in m]
            check(bool(wanted),
                  f"importing such a drive asks for the disks ({wanted})")
            check(group_of(window.adf_row) == "Primary installation",
                  "and the chooser is beside the drive that needs them "
                  f"(it is on {group_of(window.adf_row)!r})")
            window.adf_row.set_path(str(ADF_FOLDER))
            pump()
            check(not [m for m in window._missing_choices()
                       if "floppy images" in m],
                  "and stops asking once they are pointed at")
        finally:
            _presets.inspect_image_system = real_inspect
            window._floppy_need = {}
            window.quick_hdf.set_path("")
            window.quick_primary.set_selected(_PRIMARY.index("default"))
            pump()

        window._set_customising(False)
        pump()

        #  The build log is a window of its own now, not a page of this one:
        #  as a page it inherited whatever size the setup wanted and had to be
        #  resized by hand for every build.
        print("\nthe build log is its own window")
        check(hasattr(window, "progress_window"), "there is a progress window")
        pw = window.progress_window
        check(pw.get_modal(), "it is modal")
        check(pw.get_transient_for() is window, "and belongs to the main window")
        check(pw.get_default_size()[1] >= 600,
              f"sized for reading a log ({pw.get_default_size()})")
        check("progress" not in [window.outer.get_page(c).get_name()
                                 for c in window.outer.observe_children()],
              "and the main window has no progress page left")
        #  It must refuse to close while a build is running.
        window.cancel_button.set_visible(True)
        check(window._on_progress_close(pw) is True,
              "closing is refused while the build runs")
        window.cancel_button.set_visible(False)
        check(window._on_progress_close(pw) is False,
              "and allowed once it has finished")

        #  The suggested load must both tick and untick, for whatever the
        #  machine and screen happen to be now.
        print("\nthe suggested load follows the conditions")
        from pistorm_imager.core import machines as _mm, packages as _pk  # noqa: PLC0415
        for want_rtg in (True, False):
            index = next(i for i, d in enumerate(_mm.Display)
                         if d.uses_rtg == want_rtg)
            window.quick_display.set_selected(index)
            pump()
            #  Tick something the suggestion will not want, to prove it is
            #  turned back off rather than merely left alone.
            noise = [k for k, r in window.package_rows.items()
                     if r.get_sensitive() and not r.get_active()]
            if noise:
                window.package_rows[noise[0]].set_active(True)
                pump()
            window._apply_suggested_packages()
            pump()
            wanted = set(_pk.suggested(
                window._machine(), window._display(),
                networking=bool(window.ssid_row.get_text().strip()),
                #  Nothing advised against on the AmigaOS being installed.
                release=window._os_release()))
            chosen = set(window._chosen_packages())
            #  Everything suggested is on...
            short = sorted(k for k in wanted if k not in chosen)
            check(not short, f"rtg={want_rtg}: nothing suggested is left off "
                             f"({short})")
            #  ...and anything extra is there because something needs it, or
            #  because the display holds it on.
            extra = sorted(k for k in chosen - wanted
                           if not any(k in _pk.expand([w]) for w in wanted)
                           and not _pk.CATALOGUE_BY_KEY[k].essential)
            check(not extra, f"rtg={want_rtg}: nothing unwanted is left on "
                             f"({extra})")

        #  A switch that is on and cannot be moved has to say why, at the
        #  front: Picasso96 is held on by choosing an RTG display, and the
        #  reason used to arrive after three hundred characters of notes.
        print("\na locked package says why")
        from pistorm_imager.core import machines as _m           # noqa: PLC0415
        rtg = next(i for i, d in enumerate(_m.Display) if d.uses_rtg)
        was_display = window.quick_display.get_selected()
        window.quick_display.set_selected(rtg)
        pump()
        locked = [(k, r) for k, r in window.package_rows.items()
                  if not r.get_sensitive() and r.get_active()]
        check(bool(locked),
              f"something is held on by this display ({[k for k, _ in locked]})")
        for key, row in locked:
            check(row.get_subtitle().startswith("Required by the display"),
                  f"{key} says why first: {row.get_subtitle()[:60]!r}")
        window.quick_display.set_selected(was_display)
        pump()

        #  What the drive already carries, offered one at a time.
        print("\nsoftware the drive arrives with")
        window.quick_hdf.set_path(str(HDF_IMAGE))
        pump()
        check(not window.arrives_rows,
              f"an empty drive offers nothing ({sorted(window.arrives_rows)})")
        check(not window.arrives_group.get_visible(),
              "and the group stays hidden")
        real = Path.home()/"Downloads/ClassicWB_FULL_v28/System.hdf"
        if real.exists():
            window.quick_hdf.set_path(str(real))
            pump()
            check(len(window.arrives_rows) > 20,
                  f"ClassicWB's own software is listed "
                  f"({len(window.arrives_rows)} programs)")
            check(any(k.endswith("/FinalWriter") for k in window.arrives_rows),
                  "FinalWriter among them")
            check(not any(k.startswith("Tools/") or k.startswith("Utilities/")
                          for k in window.arrives_rows),
                  "and Workbench's own tools are not offered for deletion")
            #  One program, one row. FMSsys was in both lists at once - on
            #  here meaning keep it, on in the other meaning remove it.
            both = set(window.arrives_rows) & set(window.broken_rows)
            check(not both, f"nothing is in both lists at once ({sorted(both)})")
            check(any("FMSsys" in k for k in window.broken_rows),
                  "FMSsys is in the one that removes it")
            check(not any("FMSsys" in k for k in window.arrives_rows),
                  "and not in the one that keeps it")
            check(any("FMSsys" in k for k in window.gather().leave_out),
                  "so the build is told to leave it out")
            key = next(k for k in window.arrives_rows
                       if k.endswith("/FinalWriter"))
            window.arrives_rows[key].set_active(False)
            pump()
            #  Not the only entry: software that cannot work here is in the
            #  same list, switched on by itself.
            check(key in window.gather().leave_out,
                  f"unticking one leaves it out ({window.gather().leave_out})")
            window.arrives_rows[key].set_active(True)
            window.quick_hdf.set_path("")
            pump()
            check(not window.arrives_rows, "and clearing the drive clears it")

        #  Older copies the drive already carries, offered one at a time.
        print("\nolder copies on the drive")
        window.quick_hdf.set_path(str(HDF_IMAGE))
        pump()
        for key in ("sysinfo",):
            row = window.package_rows.get(key)
            if row is not None:
                row.set_active(True)
        pump()
        #  The test drive is an empty one, so nothing should be offered: a
        #  drawer that is not there must never be listed for removal.
        check(not window.older_rows,
              f"nothing offered for a drive that carries none of it "
              f"({sorted(window.older_rows)})")
        check(not window.older_group.get_visible(),
              "and the group stays out of the way")
        gathered = window.gather()
        check(list(gathered.leave_out) == [],
              f"nothing is removed when nothing was offered "
              f"({gathered.leave_out})")
        #  Software the drive carries that cannot work here at all.
        print("\nsoftware that cannot work")
        real0 = Path.home()/"Downloads/ClassicWB_FULL_v28/System.hdf"
        if real0.exists():
            window.quick_hdf.set_path(str(real0))
            pump()
            check(bool(window.broken_rows),
                  f"the check found something ({sorted(window.broken_rows)})")
            check(any("FMSsys" in k for k in window.broken_rows),
                  "FMSsys among it, which cannot mount anything as it ships")
            for key, row in window.broken_rows.items():
                check(row.get_active(), f"{key} defaults to being removed")
                check(len(row.get_subtitle()) > 20,
                      f"and says why: {row.get_subtitle()[:70]!r}")
                break
            out = window.gather().leave_out
            check(all(k in out for k in window.broken_rows),
                  "and they all reach the build")
            first = sorted(window.broken_rows)[0]
            window.broken_rows[first].set_active(False)
            pump()
            check(first not in window.gather().leave_out,
                  "turning one back on keeps it")
            window.broken_rows[first].set_active(True)
            window.quick_hdf.set_path("")
            pump()
            check(not window.broken_rows, "and clearing the drive clears it")

        #  Both lists mean the same thing and must reach the same place: a
        #  drawer of the drive's software switched OFF, and an older copy
        #  switched ON. The second was written to a config field nobody read,
        #  so the whole list did nothing while looking as though it worked.
        real = Path.home()/"Downloads/ClassicWB_FULL_v28/System.hdf"
        if real.exists():
            window.quick_hdf.set_path(str(real))
            for key in ("sysinfo",):
                row = window.package_rows.get(key)
                if row is not None:
                    row.set_active(True)
            pump()
            if window.older_rows:
                drawer, row = sorted(window.older_rows.items())[0]
                row.set_active(True)
                pump()
                check(drawer in window.gather().leave_out,
                      f"a ticked older copy reaches the build ({drawer})")
                row.set_active(False)
                pump()
                check(drawer not in window.gather().leave_out,
                      "and unticking it takes it back out again")
            else:
                check(False, "nothing was offered to compare against")
            window.quick_hdf.set_path("")
            pump()

        window.quick_hdf.set_path("")
        pump()

        #  The size box, which cost a written card. A 64 GB card was shown as
        #  "59.48 GiB", building an image file read that back as 1.6 MB more
        #  than the card holds, and the box was locked so it could not be
        #  corrected.
        print("\nthe card size box")
        from types import SimpleNamespace                        # noqa: PLC0415
        from pistorm_imager.core.util import exact_size_text     # noqa: PLC0415
        from pistorm_imager.ui.window import parse_size          # noqa: PLC0415
        real_size = 63864569856
        from pistorm_imager.ui.window import SELECT_CARD, combo  # noqa: PLC0415
        #  ``path`` is what gather() writes to; without it the stand-in
        #  proved the box was locked but never that the write goes anywhere.
        card = SimpleNamespace(path="/dev/sdz", name="/dev/sdz", size=real_size,
                               label="Test card", model="Test",
                               description="Test card (59.48 GiB)",
                               removable=True)
        window.device_list = [card]
        window.device_row.set_model(combo([SELECT_CARD, card.description]))
        window.device_row.set_model(combo([SELECT_CARD, card.description]))
        #  Chosen the way the quick setup does it, which is what mirrors onto
        #  the Target page.
        window.target_row.set_selected(0)            # write to a card
        window.device_row.set_selected(1)            # the one above
        pump()
        shown = window.file_size_row.get_text()
        check(parse_size(shown) == real_size,
              f"a card's size reads back as exactly itself ({shown!r} -> "
              f"{parse_size(shown):,} of {real_size:,})")
        check(not window.file_size_row.get_sensitive(),
              "and is locked while that card is the target")

        #  The user's move that lost a card: switching to an image file on the
        #  Target page itself, which used only to re-lay out the page.
        window.target_row.set_selected(1)              # ...now an image file
        pump()
        check(window.file_size_row.get_sensitive(),
              "switching to an image file on the Target page unlocks it again")
        check(parse_size(window.file_size_row.get_text()) <= real_size,
              "and the size it is left holding still fits the card")

        #  Now genuinely building an image file, with that card still in the
        #  reader, and a size a megabyte over what it holds.
        window.target_row.set_selected(1)
        pump()
        window.file_size_row.set_text(exact_size_text(real_size + 1024 * 1024))
        pump()
        check("too big" in window.quick_size_info.get_subtitle(),
              "a size just over a card in the reader is called out: "
              f"{window.quick_size_info.get_subtitle()[-90:]!r}")
        window.device_list = []
        window.target_row.set_selected(1)
        window.file_size_row.set_text("32GB")
        pump()

        #  Choosing a card on the Target page has to survive being chosen.
        #  The mirror between Quick setup and the Target page ran one way,
        #  and selecting a card wrote the card's size into Quick setup's size
        #  box, whose changed handler ran the mirror, which put the card row
        #  back to the placeholder and the "Write to" row back to "SD card
        #  image file". The card was deselected by its own side effect one
        #  signal later, and the build went to a file - on the one path that
        #  destroys a disk, which is the worst place for a control that looks
        #  honoured and is not.
        print("\nchoosing a card actually writes to the card")
        window.device_list = [card]
        labels = [SELECT_CARD] + [c.description for c in window.device_list]
        for row in (window.device_row,):
            row.set_model(combo(labels))
            row.set_selected(0)
        pump()
        #  Start where a person starts when no card was in at launch.
        window.target_row.set_selected(1)
        pump()
        window.target_row.set_selected(0)
        pump()
        window.device_row.set_selected(1)
        pump()
        check(window.device_row.get_selected() == 1,
              "the card stays selected on the Target page")
        check(window.target_row.get_selected() == 0,
              "and 'Write to' stays on SD card")
        chosen = window.gather()
        check(chosen.target_is_device and chosen.target == "/dev/sdz",
              f"and the build goes to the card: {chosen.target!r} "
              f"(is_device={chosen.target_is_device})")
        #  The choice has to survive the next thing touched on Quick setup.
        window._target_settled()
        pump()
        check(window.gather().target_is_device,
              "and it survives a later Quick setup change")
        #  Picking on Quick setup still works, and so does going back.
        window.target_row.set_selected(1)
        pump()
        check(not window.gather().target_is_device,
              "switching back to an image file still writes a file")
        #  There used to be a third choice here, "Amiga hard disk image
        #  (.hdf)", which wrote the build's output as one bare drive. A card
        #  carries four, so it could not say which drive it was. It is gone,
        #  and reading drives back out is its own task now.
        check(window.target_row.get_model().get_n_items() == 2,
              "the bare .hdf output option is gone, not merely hidden")
        check(not window.gather(require_target=False).output_hdf,
              "and nothing still asks for one")
        window.target_row.set_selected(1)
        pump()
        check(not window.gather().target_is_device,
              "and the two that remain still survive the mirror")
        window.target_row.set_selected(1)
        window.device_list = []
        pump()
        # ------------------------------- rebuilding one drive on a card
        #  Asked for as "choose to overwrite a partition on the target and
        #  only write that partition out". The drives are read off the card,
        #  and only the one that boots is offered a system and software.
        print("\nrebuilding one drive")
        was_customising = window._task is not None
        was_mode = window.mode_row.get_selected()
        window._choose_rewrite()
        pump()
        check(window._mode() is builder.BuildMode.REWRITE,
              "the task can be chosen from the first screen")
        pages = {n: window.stack.get_page(window.stack.get_child_by_name(n))
                 for n in ("storage", "options", "target", "packages")}
        check(not pages["storage"].get_visible()
              and not pages["options"].get_visible(),
              "there is no layout and no boot partition to set")
        check(pages["target"].get_visible() and pages["packages"].get_visible(),
              "but the card and the software are still asked for")
        window.target_row.set_selected(1)
        window.file_row.set_path(str(EXPORT_IMAGE))
        pump()
        check(window.rewrite_group.get_visible()
              and [d.name for d in window._rewrite_drives] == ["DH0", "DH1"],
              f"the card's drives are listed "
              f"({[d.name for d in window._rewrite_drives]})")
        check(window._rewrite_drive_name() == "DH0",
              "the one that boots is chosen to start with")
        check(window.os_group.get_visible(),
              "and it is offered a system")
        window.rewrite_drive_row.set_selected(1)
        pump()
        settings = window.gather()
        check(settings.mode is builder.BuildMode.REWRITE
              and settings.rewrite_drive == "DH1"
              and [p.name for p in settings.amiga_partitions] == ["DH1"],
              f"choosing DH1 reaches the build ({settings.rewrite_drive}, "
              f"{[p.name for p in settings.amiga_partitions]})")
        check(not settings.install_amigaos and not settings.os_cd
              and not window.os_group.get_visible(),
              "a drive that does not boot is offered no system")
        check(not [p for p in settings.validate() if "drive" in p.lower()],
              f"and the job is complete ({settings.validate()})")
        window.rewrite_drive_row.set_selected(0)
        window.mode_row.set_selected(was_mode)
        window._set_customising(was_customising)
        window._sync_visibility()
        window.file_row.set_path("")
        pump()
        # ------------------------------- exporting drives out of an image
        #  The old answer wrote the build's output as one bare .hdf, which
        #  cannot describe the four drives a PiStorm card carries. This is
        #  the replacement, and it has to reach the job like anything else.
        print("\nexporting drives as .hdf")
        #  Put the window back exactly as it was afterwards: this task hides
        #  every other page while it is chosen, and the checks that follow
        #  are about the quick start.
        was_customising = window._task is not None
        was_mode = window.mode_row.get_selected()
        window._start_task(builder.Task.EXPORT)
        pump()
        check(window._mode() is builder.BuildMode.EXPORT, "the task can be chosen")
        pages = {n: window.stack.get_page(window.stack.get_child_by_name(n))
                 for n in ("export", "amiga", "packages", "target")}
        check(pages["export"] is not None and pages["export"].get_visible(),
              "its own page is shown")
        check(not any(pages[n].get_visible() for n in ("amiga", "packages", "target")),
              "and the pages about building a card are not")

        window.export_source.set_path(str(EXPORT_IMAGE))
        pump()
        names = sorted(window.export_rows)
        check(names == ["DH0", "DH1"],
              f"the drives are read out of the image, not guessed: {names}")

        #  Nothing is exported because nobody said otherwise: these write new
        #  files, and a games drive is twenty gigabytes.
        check(not any(r.get_active() for r in window.export_rows.values()),
              "every drive starts unticked")
        window.export_dir.set_path(str(SCRATCH / "exported"))
        pump()
        check(not window.write_button.get_sensitive(),
              "and Export is disabled with none of them chosen")
        window.export_rows["DH1"].set_active(True)
        pump()
        check(window.write_button.get_sensitive(),
              "choosing one enables it")
        window.export_rows["DH0"].set_active(True)
        pump()
        check(window.write_button.get_sensitive(), "and two keep it enabled")
        window.export_rows["DH0"].set_active(False)
        window.export_rows["DH1"].set_active(False)
        pump()
        check(not window.write_button.get_sensitive(),
              "unticking them all disables it again")
        window.export_rows["DH1"].set_active(True)
        pump()
        subtitle = window.export_rows["DH1"].get_subtitle()
        check(".hdf" in subtitle, f"and each says what file it becomes: {subtitle}")

        out = SCRATCH / "exported"
        window.export_dir.set_path(str(out))
        pump()
        job = window.gather()
        check(job.export_drives == ["DH1"],
              f"only the ticked drives reach the job: {job.export_drives}")
        check(job.export_dir == str(out), "and so does where they go")
        check(job.source_image == str(EXPORT_IMAGE),
              "the image comes from this page, not the Source page")
        check(job.validate() == [], f"the job is runnable: {job.validate()}")

        #  The bar carries Back, the summary and the button that runs the
        #  export. Without it the task could be chosen and then neither left
        #  nor performed, which is how it first shipped.
        check(window.bottom_bar.get_visible(), "the bottom bar is on this page")
        check(window.back_button.get_visible(), "with a way back")
        check(window.write_button.get_sensitive(),
              "and the button is usable without applying a setup first")
        check(window.write_button.get_label() == "Export",
              f"and says what it does: {window.write_button.get_label()!r}")
        #  Including before the task is ready: the label names the task, not
        #  the state of it, and an export with no image still said "Write
        #  card" because the label was set after the early return.
        window.export_source.set_path("")
        pump()
        check(window.write_button.get_label() == "Export",
              f"even with nothing chosen yet: {window.write_button.get_label()!r}")
        window.export_source.set_path(str(EXPORT_IMAGE))
        pump()
        #  Choosing an image rebuilds the rows, and they come back unticked -
        #  which is the point of the default, so say so again here.
        window.export_rows["DH1"].set_active(True)
        pump()
        summary = window.summary.get_text()
        check("DH1" in summary and "Export" in summary,
              f"the summary describes the export: {summary!r}")

        #  And it really writes them: the whole point is a file that mounts.
        builder.run_build(job, QUIET_PROGRESS)
        made = sorted(q.name for q in out.glob("*.hdf"))
        check(made == ["DH1.hdf"], f"one self-contained file per drive: {made}")
        from pistorm_imager.core import export as export_mod
        back = export_mod.drives(out / "DH1.hdf")
        check([d.name for d in back] == ["DH1"],
              "and it reads back as the drive it came from")

        #  Back has to leave the task, not just the page: the mode is what
        #  hides everything else.
        window._go_back()
        pump()
        check(window._task is None, "Back leaves the export task")
        export_page = window.stack.get_page(window.stack.get_child_by_name("export"))
        check(not export_page.get_visible(), "and its page with it")
        quick_page = window.stack.get_page(window.stack.get_child_by_name("quick"))
        check(quick_page.get_visible(), "landing back on the first screen")

        window.mode_row.set_selected(was_mode)
        window._sync_visibility()
        window._set_customising(was_customising)
        pump()

        # ------------------------------ a way back from everywhere but the start
        #  The rule: the first screen is a choice and needs no Back, and
        #  every step of every task has one, in a bar that also carries
        #  Next or Write. Walked here rather than reasoned about.
        print("\na way back from everywhere but the first screen")
        window._leave_task()
        pump()
        check(not window.bottom_bar.get_visible(),
              "the first screen is a choice, and needs no Back or bar")
        from pistorm_imager.ui.window import TASK_STEPS as _steps
        elsewhere = []
        for task in builder.Task:
            window._start_task(task)
            for name in _steps[task]:
                window.stack.set_visible_child_name(name)
                pump()
                elsewhere.append((f"{task.name}/{name}",
                                  window.back_button.get_visible(),
                                  window.bottom_bar.get_visible()))
        check(len(elsewhere) >= 30,
              f"every step of every task was visited: {len(elsewhere)}")
        without = [n for n, back, _bar in elsewhere if not back]
        check(not without, f"and every one of them has a Back: missing {without}")
        barless = [n for n, _back, bar in elsewhere if not bar]
        check(not barless, f"and a bar to put it in: missing {barless}")
        #  A restored session opens on the choice, whatever task it was in.
        window._start_task(builder.Task.EXPORT)
        window._leave_task()
        pump()
        check(window.stack.get_visible_child_name() == "quick"
              and not window.bottom_bar.get_visible(),
              "leaving a task lands on the first screen, with no bar")

        _task_rules_checks(window)
        _software_task_checks(window)
        _card_copy_checks(window)

    except Exception as error:  # noqa: BLE001
        import traceback
        traceback.print_exc()
        failures.append(f"exception: {error}")

    finally:
        app.quit()


def _card_copy_checks(window) -> None:
    """Backing a card up and restoring it, from the task list to the helper."""
    import json                                             # noqa: PLC0415
    import unittest.mock as mock                            # noqa: PLC0415
    from pistorm_imager.core import backup, devices         # noqa: PLC0415
    from pistorm_imager.ui import window as window_mod      # noqa: PLC0415
    print("\nbacking a card up and restoring it")
    window._leave_task()
    check(builder.Task.BACKUP in window.task_tiles
          and builder.Task.RESTORE in window.task_tiles,
          "both are tasks on the first screen")

    card = devices.Device("/dev/sdz", "sdz", 64 << 20, "Card", "", "usb",
                          True, True, False, [])
    small = devices.Device("/dev/sdy", "sdy", 1 << 20, "Tiny", "", "usb",
                           True, True, False, [])
    with mock.patch.object(devices, "list_devices",
                           return_value=[card, small]):
        window._refresh_devices()
    pump()
    labels = [window.backup_device_row.get_model().get_string(i)
              for i in range(window.backup_device_row.get_model().get_n_items())]
    check(len(labels) == 3 and "sdz" in labels[1] + labels[2],
          f"both pages list the cards found: {labels}")

    # ----------------------------------------------------------- backup
    window._start_task(builder.Task.BACKUP)
    pump()
    visible = [n for n in ("backup", "restore", "amiga", "target", "export")
               if window.stack.get_page(
                   window.stack.get_child_by_name(n)).get_visible()]
    check(visible == ["backup"], f"only its own page is shown: {visible}")
    check(window.write_button.get_label() == "Back up",
          f"the button says what it does: {window.write_button.get_label()!r}")
    check(not window.write_button.get_sensitive(),
          "and is off until a card and a file are chosen")
    said = " ".join(window._missing_choices())
    check("Backup step" in said, f"what is missing names the step: {said}")

    window.backup_device_row.set_selected(1)
    window.backup_file_row.set_path(str(SCRATCH / "card-backup"))
    window.backup_format_row.set_selected(1)
    window.backup_used_row.set_active(True)
    pump()
    job = window.gather()
    check(job.mode is builder.BuildMode.BACKUP and job.target == "/dev/sdz"
          and job.target_is_device and job.backup_format == "zst"
          and job.backup_used_only,
          "the card, the format and the extent reach the job")
    check(job.validate() == [] and window.write_button.get_sensitive(),
          "which is runnable, and the button is on")
    check("Back up /dev/sdz" in window.summary.get_text(),
          f"the summary says so: {window.summary.get_text()!r}")

    window.backup_from_row.set_selected(1)
    pump()
    check(window.backup_image_row.get_visible()
          and not window.backup_device_row.get_visible(),
          "a card image can be read instead, with its own chooser")
    image = SCRATCH / "tobackup.img"
    with open(image, "w+b") as handle:
        from pistorm_imager.core import mbr                 # noqa: PLC0415
        handle.truncate(8 << 20)
        mbr.write_table(handle, [mbr.MbrPartition(
            0, 0x80, mbr.TYPE_FAT32_LBA, 2048, 4096)])
    window.backup_image_row.set_path(str(image))
    pump()
    job = window.gather()
    check(job.target == str(image) and not job.target_is_device,
          "and that reaches the job as a file")

    #  A file is read in this process; a card needs the helper.
    started = []
    close_dialogs(window)
    with mock.patch.object(window, "_start", side_effect=started.append):
        window._on_write(None)
        pump()
        check(len(started) == 1 and window.get_visible_dialog() is None,
              f"backing up asks nothing: reading destroys nothing "
              f"({len(started)} started, dialog "
              f"{window.get_visible_dialog()})")
    window.backup_used_row.set_active(True)
    pump()
    window._run_in_process(window.gather())
    pump()
    made = SCRATCH / "card-backup.img.zst"
    check(made.is_file() and backup.sidecar(made).is_file()
          and backup.verify(made, _Progress()) == backup.read_sidecar(made),
          "running it leaves the backup and a checksum that matches")
    info = backup.inspect_backup(made)
    check(info.extent == 4096 * 512 + 2048 * 512,
          f"used extent only stops after the last partition: {info.extent}")

    #  Cancelled part way, it leaves nothing: the window's own Cancel.
    before = sorted(p.name for p in SCRATCH.iterdir())
    window.cancel_flag.clear()
    original = backup._Compressor.write

    def cancel_on_first_write(self, data):
        window._on_cancel(None)
        return original(self, data)
    with mock.patch.object(backup._Compressor, "write", cancel_on_first_write):
        window._run_in_process(dataclasses.replace(
            window.gather(), backup_file=str(SCRATCH / "never")))
    pump()
    check(sorted(p.name for p in SCRATCH.iterdir()) == before,
          "cancelling leaves no partial file behind")
    check("Failed" in window.step_label.get_text(),
          "and the window reports it stopped")
    window.cancel_flag.clear()

    # ---------------------------------------------------------- restore
    window._leave_task()
    window._start_task(builder.Task.RESTORE)
    pump()
    check(window.write_button.get_label() == "Restore"
          and not window.write_button.get_sensitive(),
          "restore says what it does, and waits for a backup")
    window.restore_file_row.set_path(str(made))
    pump()
    sub = window.restore_info_row.get_subtitle()
    check("checksum file found" in sub, f"the backup is described: {sub}")
    window.restore_device_row.set_selected(2)
    pump()
    said = " ".join(window._missing_choices())
    check("at least" in said and "/dev/sdy" in said,
          f"a card too small for it is said before anything runs: {said}")
    check(not window.write_button.get_sensitive(), "and cannot be written")
    window.restore_device_row.set_selected(1)
    pump()
    check(window.write_button.get_sensitive()
          and window._missing_choices() == [],
          "a card big enough for it can")

    started = []
    with mock.patch.object(window, "_start", side_effect=started.append):
        window._on_write(None)
        pump()
        check(started == [] and window.get_visible_dialog() is not None,
              "restoring onto a card asks first, and has not started")
        close_dialogs(window)
        config = window.gather()
        window._on_confirm(None, "cancel", config)
        check(started == [], "declining writes nothing")
        window._on_confirm(None, "write", config)
        check(len(started) == 1 and started[0].restore_confirmed,
              "agreeing starts it, confirmed")

    #  The privileged helper is mocked: what matters is what it is given.
    seen = {}

    class FakeHelper:
        def __init__(self, argv, **_kw):
            seen["argv"] = argv
            job_path = argv[argv.index("--job") + 1]
            seen["job"] = json.load(open(job_path))["config"]
            self.stdout = iter([json.dumps(
                {"type": "fraction", "value": 0.5}) + "\n"])
            self.stderr = None
            self.returncode = 0

        def wait(self):
            return 0

    window.cancel_flag.clear()
    running = dataclasses.replace(window.gather(), restore_confirmed=True)
    window._running = running
    with mock.patch.object(window_mod.subprocess, "Popen", FakeHelper):
        window._write_as_root(running, window._progress(), SCRATCH)
    pump()
    check(seen["argv"][0] == "pkexec" and "build" in seen["argv"],
          "a card is written through the privileged helper")
    check(seen["job"]["mode"] == "restore"
          and seen["job"]["restore_confirmed"] is True
          and seen["job"]["source_image"] == str(made),
          "with the restore and its confirmation in the job")
    check("Finished - the backup is written" in window.step_label.get_text(),
          f"and the window says it is done: {window.step_label.get_text()!r}")

    window.restore_to_row.set_selected(1)
    pump()
    check(window.restore_target_row.get_visible()
          and not window.restore_device_row.get_visible(),
          "an image file can be the target instead")
    window.restore_target_row.set_path(str(SCRATCH / "restored.img"))
    pump()
    job = window.gather()
    check(not job.target_is_device and job.validate() == [],
          "which needs no helper and no confirmation")
    started = []
    with mock.patch.object(window, "_start", side_effect=started.append):
        window._on_write(None)
    check(len(started) == 1, "and starts at once")
    window._run_in_process(job)
    pump()
    check((SCRATCH / "restored.img").stat().st_size == 4096 * 512 + 2048 * 512,
          "writing exactly the used extent of the backup")

    #  A session saved on these pages comes back on them.
    window.apply(dataclasses.replace(window.gather(),
                                     restore_skip_checksum=True))
    pump()
    check(window.restore_skip_row.get_active()
          and window.restore_file_row.path == str(made),
          "a saved restore comes back onto its page")
    window._leave_task()


def _software_card_image() -> Path:
    """A small card image with one FFS drive and the imager's record on it."""
    from pistorm_imager.core import amigafs, rdb
    table = rdb.Rdb(partitions=[rdb.Partition("DH0", 2, 40,
                                              rdb.DOSTYPE_FFS_INTL)],
                    cylinders=64)
    part = table.partitions[0]
    start = part.byte_offset(table.geometry)
    blocks = part.blocks(table.geometry)
    image = SCRATCH / "software-card.img"
    source = SCRATCH / "software-src" / "One"
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_bytes(b"1" * 2000)
    pair = (str(source.parent), "Programs/One")
    with open(image, "w+b") as handle:
        handle.truncate((part.high_cyl + 2) * table.geometry.cyl_blocks * 512)
        handle.write(table.to_bytes())
        volume = amigafs.VolumeWriter.format(handle, start, blocks, "Test")
        volume.makedirs("S")
        landings = builder.Landings()
        builder._apply_overlays(volume, builder.AmigaPartitionSpec(
            overlays=[pair]), None, _Progress(), landings)
        builder._write_manifest_now(
            volume, builder.BuildConfig(target=str(image),
                                        package_keys=["lha"]),
            [pair], {pair: "lha"}, _Progress(), landings)
        volume.close()
    return image


def _software_task_checks(window) -> None:
    """Change software: the card's own software is ticked, and the window's
    ticks become what goes on and what comes off."""
    from pistorm_imager.ui.window import TASK_STEPS, TASKS     # noqa: PLC0415
    _b = builder
    tiles = [task for task, *_rest in TASKS]
    check(_b.Task.SOFTWARE in tiles
          and TASK_STEPS[_b.Task.SOFTWARE] == ("target", "packages", "review"),
          "Change software has a tile and its three steps")
    image = _software_card_image()
    window._start_task(_b.Task.SOFTWARE)
    window.target_row.set_selected(1)
    window.file_row.set_path(str(image))
    window._target_settled()
    check(window.software_group.get_visible(),
          "Change software says what is on the card")
    check(window.package_rows["lha"].get_active()
          and "DH0" in window.software_label.get_text(),
          f"the card's own software is ticked "
          f"({window.software_label.get_text()!r})")
    config = window.gather(require_target=False)
    check(config.task is _b.Task.SOFTWARE and config.package_keys == []
          and config.software_remove == [],
          "ticks as they stand change nothing")
    window.package_rows["lha"].set_active(False)
    window.package_rows["cardpatch"].set_active(True)
    config = window.gather(require_target=False)
    check(config.package_keys == ["cardpatch"]
          and config.software_remove == ["lha"],
          f"unticked comes off, ticked goes on "
          f"({config.package_keys}, {config.software_remove})")
    check(config.validate() == [], f"and it validates: {config.validate()}")
    window.package_rows["cardpatch"].set_active(False)
    window.package_rows["lha"].set_active(True)
    window._leave_task()


def _task_rules_checks(window) -> None:
    """What each task asks for, and what it leaves alone."""
    _b = builder
    #  A task that never shows the System step does not ask for a system.
    window._leave_task()
    for task in (_b.Task.BOOT_CARD, _b.Task.UPDATE):
        window._start_task(task)
        window.adf_row.set_path("")
        window.quick_system_source.set_selected(FRESH_SOURCES.index("adf"))
        asked = " ".join(window._missing_choices())
        check("floppy" not in asked and "CD image" not in asked,
              f"{task.name} does not ask for Workbench disks: {asked}")
        window.quick_system_source.set_selected(FRESH_SOURCES.index("cd"))
        asked = " ".join(window._missing_choices())
        check("CD image" not in asked,
              f"{task.name} does not ask for a CD image: {asked}")
        window.quick_system_source.set_selected(FRESH_SOURCES.index("adf"))
    #  Updating leaves the drives alone, whatever an earlier task left on.
    window._start_task(_b.Task.DRIVE_IMAGE)
    window.expand_row.set_active(True)
    window.repair_row.set_active(True)
    window.patch_display_row.set_active(True)
    window._start_task(_b.Task.UPDATE)
    window._sync_visibility()
    config = window.gather(require_target=False)
    check(not (config.expand_to_fill or config.repair_rdb
               or config.patch_display),
          "Update does not grow, repair or adapt the drives")
    check(not window.display_group.get_visible(),
          "Update does not offer to adapt the display")
    #  Rebuilding a drive offers no PiMiga or image source it would ignore.
    window._start_task(_b.Task.PIMIGA)
    window._start_task(_b.Task.REBUILD)
    check(window._primary() == "default"
          and not window.quick_primary.get_visible(),
          "Rebuild does not offer a PiMiga or image to build around")
    window._sync_visibility()
    window._quick_preview()
    check(not any(row.get_visible() for row in (
        window.quick_pimiga, window.quick_pimiga_info,
        window.quick_hdf, window.quick_hdf_info)),
        "Rebuild offers no PiMiga or image row")
    window.quick_pimiga.set_path(str(SCRATCH / "pimiga-left-over"))
    window.quick_hdf.set_path(str(SCRATCH / "left-over.hdf"))
    from unittest import mock
    from pistorm_imager.core import presets
    with mock.patch.object(presets, "machine_setup",
                           wraps=presets.machine_setup) as setup:
        window._quick_config()
    kw = setup.call_args.kwargs
    check(not kw["hdf_source"] and not kw["pimiga_folder"],
          "Rebuild ignores a PiMiga folder or image left in the rows")
    window.quick_pimiga.set_path("")
    window.quick_hdf.set_path("")
    window._start_task(_b.Task.NEW_CARD)
    check(window.quick_primary.get_visible(),
          "a new card still offers what to build around")
    #  Declining an alternative after advice puts back what it displaced.
    window._start_task(_b.Task.NEW_CARD)
    rows = window.package_rows
    for first, second in (("neptune", "poseidon"), ("warppng", "lumipng")):
        if first not in rows or second not in rows:
            continue
        window._leave_task()
        window._start_task(_b.Task.NEW_CARD)
        rows[second].set_active(False)
        rows[first].set_active(True)
        rows[second].set_active(True)
        check(rows[first].get_active() is False
              and rows[second].get_active(),
              f"{second} takes {first} off")
        if second in window._advice_pending:
            window._answer_advice(leave=[second])
            check(rows[first].get_active() and not rows[second].get_active(),
                  f"leaving {second} off puts {first} back")
        else:
            check(second not in window._displaced,
                  f"{second} needs no advice, so {first} is not held back")
            rows[first].set_active(True)
        rows[first].set_active(False)
        #  Unticked by hand, the newcomer's displaced entry is dropped.
        rows[second].set_active(True)
        rows[second].set_active(False)
        check(second not in window._displaced,
              f"unticking {second} forgets what it displaced")
        rows[first].set_active(False)
    #  Emu68 is on when Update starts, whatever the task before left.
    for first in (_b.Task.REBUILD, _b.Task.AMIGA_DRIVE):
        window._start_task(first)
        window._start_task(_b.Task.UPDATE)
        check(window.install_emu_row.get_active(),
              f"Update starts with Emu68 on after {first.name}")
    window.install_emu_row.set_active(False)
    window.target_row.set_selected(1)
    (SCRATCH / "update.img").write_bytes(b"x")
    window.file_row.set_path(str(SCRATCH / "update.img"))
    window._update_summary()
    check("keeping the Emu68" in window.summary.get_text(),
          "Update says it keeps the Emu68 already on the card")
    window._start_task(_b.Task.NEW_CARD)
    window.adf_row.set_path("")
    check(any("floppy" in m for m in window._missing_choices()),
          "a new card still asks for Workbench disks")
    #  Backing out of PiMiga leaves nothing of it in the next task.
    window._start_task(_b.Task.PIMIGA)
    window._leave_task()
    window._start_task(_b.Task.NEW_CARD)
    check(window._primary() == "default"
          and window._system_source() != "pimiga",
          "a new card after PiMiga is not built around PiMiga")
    #  A task with no Software or System step ignores what was ticked before.
    window._leave_task()
    window._start_task(_b.Task.NEW_CARD)
    if "lha" in window.package_rows:
        window.package_rows["lha"].set_active(True)
    window._start_task(_b.Task.UPDATE)
    config = window.gather(require_target=False)
    check(not config.package_keys and not config.os_cd
          and not config.os_cd_options,
          "Update carries no software or disc left by an earlier task")
    #  Rebuilding a drive that does not boot has no Workbench or software
    #  page, and asks no question about them.
    window._leave_task()
    window._start_task(_b.Task.REBUILD)
    from unittest import mock
    drive = _b.Drive("DH1", "Work", 1 << 30, "PFS3", False)
    with mock.patch.object(window, "_rewrite_drive", return_value=drive):
        window.quick_system_source.set_selected(FRESH_SOURCES.index("adf"))
        window.adf_row.set_path("")
        window._on_rewrite_drive()
        check("source" not in window._task_steps()
              and "packages" not in window._task_steps()
              and not window.stack.get_page(
                  window._step_pages["source"]).get_visible(),
              "rebuilding a drive that does not boot lists no source or "
              "software step")
        check(not any("floppy" in m for m in window._missing_choices(
            dataclasses.replace(window.gather(require_target=False),
                                mode=_b.BuildMode.REWRITE))),
              "rebuilding a drive that does not boot asks for no floppies")
    window._leave_task()
    #  A machine with no Amiga hardware is watched on the Pi's HDMI.
    window._start_task(_b.Task.NEW_CARD)
    keys = [m.key for m in machines.MACHINES]
    window.quick_display.set_selected(
        list(machines.Display).index(machines.Display.NATIVE))
    window.quick_machine.set_selected(keys.index("raspi"))
    check(window._display() is machines.Display.RTG_HDMI
          and not window.quick_display.get_sensitive(),
          "a bare Raspberry Pi is set to the Pi's HDMI and cannot change it")
    check(window.quick_display.get_model().get_n_items() == 1
          and window._display_choices == [machines.Display.RTG_HDMI],
          "a bare Raspberry Pi is not offered a display with Amiga video")
    window.quick_machine.set_selected(keys.index("a500"))
    check(window.quick_display.get_sensitive(),
          "the display can be chosen again on an Amiga")
    check(window._display_choices == list(machines.Display),
          "and every display is listed again")
    window._leave_task()
    #  AmiSSL 6 sits on AmiSSL 5, and a program built for 5 is fine beside it.
    window._leave_task()
    window._start_task(_b.Task.NEW_CARD)
    rows = window.package_rows
    if all(k in rows for k in ("amissl", "amissl6", "yam")):
        for key in ("amissl", "amissl6", "yam"):
            rows[key].set_active(False)
        rows["amissl6"].set_active(True)
        check(rows["amissl"].get_active(), "ticking AmiSSL 6 ticks AmiSSL 5")
        rows["yam"].set_active(True)
        check(rows["yam"].get_active() and rows["amissl6"].get_active()
              and rows["amissl"].get_active(),
              "YAM is accepted beside AmiSSL 6")
        for key in ("yam", "amissl6", "amissl"):
            rows[key].set_active(False)
    window._leave_task()


def main() -> int:
    #  Never share the running application's id, or this test hands its
    #  activation to that instance and silently checks nothing.
    app = ImagerApplication("org.pistorm.ImagerSmokeTest", unique=False)
    app.connect_after("activate", on_activate)  # after do_activate has built the window
    app.run([])
    print()
    sys.stdout.flush()
    if failures:
        print(f"{len(failures)} check(s) failed")
        return 1
    print("all GUI checks passed")
    return 0


if __name__ == "__main__":
    #  Leave without tearing GTK down: its teardown can crash after every
    #  check has run, which hid a pass behind a signal.
    code = main()
    #  os._exit skips atexit, so remove the scratch folders here.
    shutil.rmtree(SCRATCH, ignore_errors=True)
    shutil.rmtree(CONFIG_HOME, ignore_errors=True)
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(code)
