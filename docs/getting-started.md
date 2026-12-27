# Before you start

What to have to hand before opening PiStorm Imager.

**A PiStorm and a Raspberry Pi.** The imager supports a PiStorm board,
in the Amiga model you choose on the Machine step, with a Raspberry Pi 3A+,
3B+, Zero 2 W, 4B, 400 or Compute Module 4. The Pi 5 and Compute Module 5 are
not supported. A Pi 4 may need its boot order checked, and a Compute Module 4
needs its eMMC exposed before it can be written; see
[Preparing the Raspberry Pi](pi-preparation.md).

**An SD card, and a way to write it.** A card reader the computer can see as a
disk. The imager lays the Amiga drives out to fit the card it is pointed at;
16 GB or more leaves room for software and games. It lists only removable
disks by default and refuses the disk the system runs from. A Compute Module 4
takes the place of the card, once exposed.

**A Kickstart ROM you own, if you want one on the card.** Without a
`kick.rom` Emu68 uses the ROM chip in the Amiga, which is a valid setup. A ROM
on the boot partition lets the Pi supply a different version. The imager
identifies ROMs by their contents, so file names do not matter, and does not
supply one.

**AmigaOS media you own**, if the card is to run AmigaOS: Workbench floppy
images (ADF) for 3.1 or earlier, or the 3.2, 3.5 or 3.9 CD (`.iso`). A card
that only updates Emu68, or one written from a ready-made image such as
PiMiga, needs no installer media.

**The host packages.** From the release package they come with it. From a
checkout:

```
sudo apt install python3-gi gir1.2-gtk-4.0 gir1.2-adw-1 dosfstools 7zip
```

Writing to a card asks for your password through `pkexec`.

**Network access** the first time, to fetch Emu68 and the software you pick.

## Where next

* [Running it](../README.md#running-it) installs and starts the imager.
* [What it does](../README.md#what-it-does) lists the tasks on the first
  screen.
* [Software to add](../README.md#software-to-add) describes what the Software
  step can install.
* [Command line](../README.md#command-line) covers the same engine without the
  window.
