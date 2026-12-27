#!/usr/bin/env python3
"""Command line front end - also how the GUI performs privileged writes.

When the target is a real SD card the GUI re-runs ``build`` under ``pkexec`` with
``--progress-json``, and reads progress back off stdout one JSON object per line.
The same commands are perfectly usable by hand for a headless build.
"""
from __future__ import annotations

import argparse
import dataclasses
import itertools
import json
import os
import signal
import sys
from pathlib import Path

if __package__ in (None, ""):  # allow "python3 cli.py", which pkexec needs
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pistorm_imager.core import (backup, builder, devices, emu68,  # noqa: E402
                                 hdfcheck, jobs, jobshare, kickstart, plan)
from pistorm_imager.core.util import Cancelled, Progress, console_progress, human_size  # noqa: E402


def json_progress() -> Progress:
    def emit(kind: str, value) -> None:
        sys.stdout.write(json.dumps({"type": kind, "value": value}) + "\n")
        sys.stdout.flush()

    return Progress(
        on_step=lambda text: emit("step", text),
        on_fraction=lambda frac: emit("fraction", frac),
        on_log=lambda text: emit("log", text),
    )


NO_VERIFY_HELP = ("do not read a card back after writing it to check that "
                  "it holds what was written")


def cmd_list_devices(args) -> int:
    found = devices.list_devices(only_removable=not args.all)
    if args.json:
        print(json.dumps([{
            "path": d.path, "size": d.size, "description": d.description,
            "removable": d.likely_sd_card, "holds_system": d.holds_system,
            "read_only": d.read_only, "mounts": d.mounted_paths,
        } for d in found], indent=2))
        return 0
    if not found:
        print("No removable devices found. Use --all to list every disk.")
        return 1
    for device in found:
        flag = "  [SYSTEM DISK - refused]" if device.holds_system else ""
        print(f"{device.description}{flag}")
    return 0


def cmd_releases(args) -> int:
    for release in emu68.fetch_releases(args.limit):
        assets = ", ".join(v.key for v in emu68.VARIANTS
                           if emu68.has_variant(release, v.key))
        print(f"{release.tag:<22} {release.published}  {release.display()}")
        print(f"{'':<22} boards: {assets or 'none'}")
    return 0


def cmd_inspect(args) -> int:
    config = builder.BuildConfig(
        mode=builder.BuildMode.CUSTOMISE,   # inspect never creates anything
        target=args.target,
        target_is_device=devices.is_block_device(args.target),
    )
    print(builder.describe_target(config))
    return 0


def cmd_software_list(args) -> int:
    """What the imager installed on a card, and whether it can be changed."""
    config = builder.BuildConfig(
        mode=builder.BuildMode.SOFTWARE, target=args.target,
        target_is_device=devices.is_block_device(args.target),
        software_drive=args.drive or "")
    try:
        card = builder.inspect_software_card(config)
    except OSError as error:
        return _fail(str(error), False)
    held = [{"key": p.key, "label": p.label, "installed": p.when,
             "files": len(p.files), "startup_lines": len(p.startup)}
            for p in card.record.packages.values()]
    if args.json:
        print(json.dumps({
            "drive": card.drive, "filesystem": card.filesystem,
            "writable": card.writable, "refusal": card.refusal,
            "packages": held,
            "unrecorded": card.record.legacy_labels}, indent=2))
        return 0
    print(f"{card.drive or args.target}  {card.filesystem}".rstrip())
    for item in held:
        print(f"  {item['key']:<14} {item['label']}  {item['installed']}  "
              f"{item['files']} file(s)")
    for label in card.record.legacy_labels:
        print(f"  (old record) {label}")
    if not held and not card.record.legacy_labels:
        print("  nothing the imager can remove")
    print("Software can be changed here." if card.writable else card.refusal)
    return 0


def cmd_identify(args) -> int:
    for path in args.roms:
        info = kickstart.identify(path, args.key)
        status = "usable" if info.usable else "NOT USABLE"
        print(f"{Path(path).name}: {info.name} [{status}] "
              f"{human_size(info.size)} sha1={info.sha1[:12]}")
        if info.note:
            print(f"    {info.note}")
        if info.version and info.aga is False:
            print("    warning: not an AGA/A1200 ROM - Emu68 expects an A1200 Kickstart")
    return 0


def cmd_check(args) -> int:
    """Report - and optionally repair - PiStorm compatibility of an image."""
    info = builder.inspect_hdf(args.image)
    print(info.description)
    if info.table is None:
        if info.bare_dostype is not None:
            print("No Rigid Disk Block. This is a single bare partition; the "
                  "imager will build an RDB around it when writing a card.")
            return 0
        print("No RDB and no recognisable Amiga file system: this is not an "
              "Amiga hard disk image.", file=sys.stderr)
        return 1

    print()
    print(info.table.describe())
    print()
    capacity = args.capacity and int(args.capacity) or (info.source_length or info.size)
    findings = hdfcheck.analyse(info.table, capacity)
    for finding in findings:
        print(f"  {finding}")
    print(hdfcheck.summarise(findings))

    if not args.fix:
        return 1 if hdfcheck.blocking(findings) or findings else 0

    donors: list = []
    if args.donor:
        with open(args.donor, "rb") as handle:
            located = builder.find_rdb(handle)
        if located:
            donors = located[1].filesystems
            print(f"\n{len(donors)} handler(s) available from "
                  f"{Path(args.donor).name}")

    actions = hdfcheck.repair(info.table, capacity, donors)
    if not actions:
        print("\nNothing to repair.")
        return 0
    for action in actions:
        print(f"  fixed: {action}")
    with open(args.image, "r+b") as handle:
        info.table.write(handle, info.source_offset)
    print(f"\nRewrote the RDB in {args.image} with {len(actions)} correction"
          f"{'s' if len(actions) != 1 else ''}.")
    remaining = hdfcheck.analyse(info.table, capacity)
    if remaining:
        print("\nStill outstanding:")
        for finding in remaining:
            print(f"  {finding}")
        return 1
    return 0


def _give_the_cache_back(config) -> None:
    """Hand what a privileged build made in the cache back to its owner.

    A card is written under pkexec, with the user's cache, so anything the
    build fetched or staged there was root's afterwards - and the next build
    run as the user could neither clear nor write into it, and stopped on
    "File exists". pkexec says whose request it was in PKEXEC_UID.
    """
    uid = os.environ.get("PKEXEC_UID")
    if os.geteuid() != 0 or not uid or not uid.isdigit() \
            or not config.cache_root:
        return
    import pwd                                              # noqa: PLC0415
    try:
        gid = pwd.getpwuid(int(uid)).pw_gid
    except KeyError:
        return
    root = Path(config.cache_root)
    for path in itertools.chain([root], root.rglob("*")):
        try:
            if path.lstat().st_uid == 0:
                os.lchown(path, int(uid), gid)
        except OSError:
            continue


def cmd_dry_run(config) -> int:
    """Print what the build would write; write, unmount and fetch nothing."""
    made = plan.build_plan(config)
    print(made.text())
    return 0 if made.ok else 1


def _stop_on_terminate() -> None:
    """Turn the signal a cancelling window sends into a cancel.

    A backup or a restore writes under temporary names and tidies them up on
    ``Cancelled``; the default action of SIGTERM would leave them behind.
    """
    def stop(_signo, _frame):
        raise Cancelled()
    signal.signal(signal.SIGTERM, stop)


def _fail(message: str, progress_json: bool) -> int:
    if progress_json:
        sys.stdout.write(json.dumps({"type": "error", "value": message}) + "\n")
        sys.stdout.flush()
    else:
        print(f"\nError: {message}", file=sys.stderr)
    return 1


def run_job(config, progress_json: bool) -> int:
    """Run a job and report how it ended, in the form the caller reads."""
    progress = json_progress() if progress_json else console_progress()
    if config.mode in builder.COPY_MODES:
        _stop_on_terminate()
    try:
        try:
            builder.run_build(config, progress)
        finally:
            _give_the_cache_back(config)
    except (Cancelled, KeyboardInterrupt):
        print("Cancelled.", file=sys.stderr)
        return 130
    except Exception as error:  # noqa: BLE001 - the GUI needs the message, not a trace
        return _fail(str(error), progress_json)
    if progress_json:
        sys.stdout.write(json.dumps({"type": "done", "value": True}) + "\n")
        sys.stdout.flush()
    return 0


def parse_choices(entries: list[str]) -> dict[str, dict[str, str]]:
    """``package.choice=value`` entries as {package: {choice: value}}."""
    out: dict[str, dict[str, str]] = {}
    for entry in entries:
        name, equals, value = entry.partition("=")
        package, dot, choice = name.partition(".")
        if not (equals and dot and package and choice and value):
            raise ValueError(f"{entry!r} is not package.choice=value, as in "
                             f"zorro.start=window.")
        out.setdefault(package, {})[choice] = value
    return out


def cmd_build(args) -> int:
    config = jobs.load(args.job)
    if args.choice:
        try:
            given = parse_choices(args.choice)
        except ValueError as error:
            return _fail(str(error), args.progress_json)
        merged = {key: dict(answers)
                  for key, answers in config.package_choices.items()}
        for key, answers in given.items():
            merged.setdefault(key, {}).update(answers)
        config = dataclasses.replace(config, package_choices=merged)
    if args.no_verify:
        config = dataclasses.replace(config, verify_write=False)
    if args.dry_run:
        return cmd_dry_run(config)
    return run_job(config, args.progress_json)


def cmd_backup(args) -> int:
    """Read a card or image into a compressed file, with its checksum."""
    config = builder.Task.BACKUP.shape(builder.BuildConfig(
        target=args.source,
        target_is_device=devices.is_block_device(args.source),
        backup_file=args.output, backup_format=args.format,
        backup_used_only=args.used_only))
    if args.dry_run:
        return cmd_dry_run(config)
    return run_job(config, args.progress_json)


def _confirmed_by_typing(target: str) -> bool:
    """Ask for the device's name before it is erased; no terminal, no."""
    if not sys.stdin.isatty():
        print(f"{target} would be erased. Pass --yes to say that is meant.",
              file=sys.stderr)
        return False
    print(f"Everything on {target} will be erased.", file=sys.stderr)
    answer = input(f"Type {target} to go ahead: ")
    return answer.strip() == target


def cmd_restore(args) -> int:
    """Write a backup to a card, or to an image file."""
    on_device = devices.is_block_device(args.target)
    config = builder.Task.RESTORE.shape(builder.BuildConfig(
        source_image=args.image, target=args.target,
        target_is_device=on_device,
        restore_skip_checksum=args.skip_checksum,
        verify_write=not args.no_verify))
    if args.dry_run:
        return cmd_dry_run(config)
    problems = config.validate()
    if problems:
        return _fail("; ".join(problems), args.progress_json)
    if on_device and not (args.yes or _confirmed_by_typing(args.target)):
        print("Nothing was written.", file=sys.stderr)
        return 1
    config = dataclasses.replace(config, restore_confirmed=on_device)
    return run_job(config, args.progress_json)


def cmd_install_desktop(args) -> int:
    """Put the launcher where the desktop looks for it.

    Installing from a published tag - `pipx install git+...@v0.5.0` - puts the
    Python package in a virtual environment and nothing anywhere else, so the
    application had no menu entry and no icon. This is the step that was
    missing, and it is one command rather than the pair of `install -Dm644`
    lines the README used to give, which only worked from a checkout.
    """
    from . import desktopentry                                # noqa: PLC0415
    root = Path(args.prefix) if args.prefix else desktopentry.data_home()
    print(f"Installing into {root}")
    try:
        desktopentry.install(root)
    except OSError as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1
    print("Done. The entry may take a moment to appear, and a desktop that "
          "caches its grid may need you to log out and back in.")
    return 0


def cmd_export_job(args) -> int:
    """Write a copy of a job that is safe to share, and say what it lacks."""
    config = jobs.load(args.job)
    if args.output:
        wanted = jobshare.export(config, args.output)
    else:
        payload = jobshare.export_dict(config)
        print(json.dumps(payload, indent=2))
        wanted = payload[jobshare.NEEDS_KEY]
    if wanted:
        print("The importer must supply: " + ", ".join(wanted), file=sys.stderr)
    return 0


def cmd_choices(args) -> int:
    """List the questions packages ask, with their options and defaults."""
    from .core import packages                                # noqa: PLC0415
    asking = [p for p in packages.CATALOGUE if p.choices
              and (not args.package or p.key == args.package)]
    if not asking:
        print(f"{args.package} is not a package that asks anything."
              if args.package else "No package asks anything.",
              file=sys.stderr)
        return 1
    for package in asking:
        print(f"{package.key}  {package.label}")
        for choice in package.choices:
            print(f"  {package.key}.{choice.key}  {choice.label}")
            for option in choice.options:
                mark = " (default)" if option.value == choice.default else ""
                print(f"    {option.value}  {option.label}{mark}"
                      + (f" - {option.help}" if option.help else ""))
    return 0


def cmd_job_template(_args) -> int:
    print(json.dumps(jobshare.template(), indent=2))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="pistorm-imager",
        description="Prepare a PiStorm/Emu68 SD card on Linux.")
    sub = parser.add_subparsers(dest="command", required=True)

    devices_parser = sub.add_parser("list-devices", help="list candidate SD cards")
    devices_parser.add_argument("--all", action="store_true",
                                help="include non-removable disks")
    devices_parser.add_argument("--json", action="store_true")
    devices_parser.set_defaults(func=cmd_list_devices)

    releases_parser = sub.add_parser("releases", help="list Emu68 releases")
    releases_parser.add_argument("--limit", type=int, default=10)
    releases_parser.set_defaults(func=cmd_releases)

    inspect_parser = sub.add_parser("inspect", help="show a card's partitions and RDB")
    inspect_parser.add_argument("target")
    inspect_parser.set_defaults(func=cmd_inspect)

    identify_parser = sub.add_parser("identify", help="identify Kickstart ROM files")
    identify_parser.add_argument("roms", nargs="+")
    identify_parser.add_argument("--key", help="path to a Cloanto rom.key")
    identify_parser.set_defaults(func=cmd_identify)

    check_parser = sub.add_parser(
        "check", help="check an .hdf or card image for PiStorm compatibility")
    check_parser.add_argument("image")
    check_parser.add_argument("--fix", action="store_true",
                              help="apply the safe repairs to the image in place")
    check_parser.add_argument("--donor",
                              help="an .hdf or card image to take missing file "
                                   "system handlers from")
    check_parser.add_argument("--capacity", type=int,
                              help="bytes the drive will occupy (default: its "
                                   "own size)")
    check_parser.set_defaults(func=cmd_check)

    software_parser = sub.add_parser(
        "software", help="what the imager installed on a card")
    software_sub = software_parser.add_subparsers(dest="software_command",
                                                  required=True)
    list_parser = software_sub.add_parser(
        "list", help="list the software on a card; changes are made with a "
                     "job whose task is software")
    list_parser.add_argument("target", help="the card, or an image of one")
    list_parser.add_argument("--drive", help="the drive to read (default: the "
                                             "one the Amiga boots from)")
    list_parser.add_argument("--json", action="store_true")
    list_parser.set_defaults(func=cmd_software_list)

    desktop_parser = sub.add_parser(
        "install-desktop",
        help="put the menu entry and icon where the desktop can find them")
    desktop_parser.add_argument(
        "--prefix", help="install under this data directory instead of "
                         "$XDG_DATA_HOME (~/.local/share)")
    desktop_parser.set_defaults(func=cmd_install_desktop)

    build_parser = sub.add_parser("build", help="run a saved build job")
    build_parser.add_argument("--job", required=True, help="job JSON written by the GUI")
    build_parser.add_argument("--progress-json", action="store_true",
                              help="emit machine readable progress on stdout")
    build_parser.add_argument(
        "--dry-run", action="store_true",
        help="print what would be written and exit; the exit status is "
             "non-zero when the job has problems that would stop the build")
    build_parser.add_argument(
        "--choice", action="append", default=[], metavar="PKG.CHOICE=VALUE",
        help="answer a package's question, over the job's own answer, as in "
             "zorro.start=window; repeatable (see the choices command)")
    build_parser.add_argument("--no-verify", action="store_true",
                              help=NO_VERIFY_HELP)
    build_parser.set_defaults(func=cmd_build)

    choices_parser = sub.add_parser(
        "choices", help="list the questions packages ask and their options")
    choices_parser.add_argument("package", nargs="?",
                                help="only this package")
    choices_parser.set_defaults(func=cmd_choices)

    backup_parser = sub.add_parser(
        "backup", help="read a card or image into a compressed .img.xz or "
                       ".img.zst, with a SHA-256 beside it")
    backup_parser.add_argument("source", help="a device such as /dev/sdb, or "
                                              "a card image")
    backup_parser.add_argument("-o", "--output", required=True,
                               help="the file to make; the format's suffix "
                                    "is added if it is missing")
    backup_parser.add_argument("--format", choices=backup.FORMATS,
                               default="xz")
    backup_parser.add_argument("--used-only", action="store_true",
                               help="stop after the last partition rather "
                                    "than copying the empty rest of the card")
    backup_parser.add_argument("--progress-json", action="store_true")
    backup_parser.add_argument("--dry-run", action="store_true")
    backup_parser.set_defaults(func=cmd_backup)

    restore_parser = sub.add_parser(
        "restore", help="write a backup to a card or an image file, after "
                        "checking its checksum")
    restore_parser.add_argument("image", help="a .img.xz or .img.zst backup "
                                              "with its .sha256 beside it")
    restore_parser.add_argument("target", help="a device such as /dev/sdb, or "
                                               "an image file")
    restore_parser.add_argument("--yes", action="store_true",
                                help="erase a device without asking")
    restore_parser.add_argument("--skip-checksum", action="store_true",
                                help="write a backup that has no checksum "
                                     "file")
    restore_parser.add_argument("--no-verify", action="store_true",
                                help=NO_VERIFY_HELP)
    restore_parser.add_argument("--progress-json", action="store_true")
    restore_parser.add_argument("--dry-run", action="store_true")
    restore_parser.set_defaults(func=cmd_restore)

    export_parser = sub.add_parser(
        "export-job",
        help="copy a job without its secrets or local paths, to share")
    export_parser.add_argument("job", help="job JSON to copy")
    export_parser.add_argument("-o", "--output",
                               help="file to write (default: standard output)")
    export_parser.set_defaults(func=cmd_export_job)

    template_parser = sub.add_parser(
        "job-template", help="print a job with every setting at its default")
    template_parser.set_defaults(func=cmd_job_template)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
