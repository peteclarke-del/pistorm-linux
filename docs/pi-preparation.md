# Preparing the Raspberry Pi

The imager writes the card the Pi boots from. Two things about the Pi itself
sit outside it: the bootloader's boot order on a Pi 4, and getting a Compute
Module 4's eMMC to show up as a disk. Neither is needed on a Pi 3A+, 3B+ or
Zero 2 W, which boot from the SD card as shipped.

## Pi 4B, 400: boot from the SD card

The Pi 4 keeps its bootloader in an EEPROM on the board. The factory boot
order tries the SD card first, so a card written by the imager boots without
changes. It stops doing so if the EEPROM has been set to boot from USB or the
network only. Check from Raspberry Pi OS:

```
sudo rpi-eeprom-update            # is a newer bootloader waiting
sudo rpi-eeprom-config            # print the current settings
```

`BOOT_ORDER` is read from right to left, one digit per boot mode: `1` is the
SD card, `4` is USB mass storage, `2` is the network, `6` is NVMe, `f` restarts the
sequence. The default, `0xf41`, tries the SD card, then USB, then loops. To
change it:

```
sudo -E rpi-eeprom-config --edit  # opens the settings in $EDITOR
```

Set `BOOT_ORDER=0xf41`, save, and reboot to apply it. Raspberry Pi Imager can
also write a bootloader image to a spare card (Choose OS, Misc utility images,
Bootloader), which updates the EEPROM when that card is booted.

Emu68 starts from the firmware on the boot partition, so a current bootloader
is not required for it, but an old one is the usual reason a Pi 4 does not
find a card it should.

Reference:

* [Raspberry Pi 4 boot EEPROM](https://www.raspberrypi.com/documentation/computers/raspberry-pi.html#raspberry-pi-4-boot-eeprom)
* [Bootloader configuration, `BOOT_ORDER`](https://www.raspberrypi.com/documentation/computers/raspberry-pi.html#raspberry-pi-4-bootloader-configuration)

## Compute Module 4: write the eMMC from Linux

A CM4 with eMMC has no card slot, so the imager has nothing to write to until
the eMMC appears as a block device. `rpiboot` from
[usbboot](https://github.com/raspberrypi/usbboot) does that: it boots the
module into a small USB mass storage mode, and the eMMC shows up on the host
as `/dev/sdX`. A CM4 Lite boots from an SD card on the carrier and needs none
of this.

1. Power the carrier off. Set the carrier's boot-mode jumper to disable eMMC
   boot (`nRPIBOOT` pulled low; the jumper is labelled "Disable eMMC Boot"
   on the Compute Module 4 IO Board). Check your carrier's documentation for
   the equivalent.
2. Connect the carrier's USB client port (the micro-USB socket on the IO
   Board) to the host, then power it on.
3. Build and run `rpiboot`:

   ```
   sudo apt install git libusb-1.0-0-dev pkg-config build-essential
   git clone --depth=1 https://github.com/raspberrypi/usbboot
   cd usbboot
   make
   sudo ./rpiboot
   ```

4. When `rpiboot` reports that the device is up, find the new disk with
   `lsblk` or `pistorm-imager-cli list-devices --all` and write to it as you would
   to a card. The imager lists it under Target once it is attached.
5. Power off, put the jumper back, and disconnect the USB cable before
   booting the module.

Reference:

* [Flashing the Compute Module eMMC](https://www.raspberrypi.com/documentation/computers/compute-module.html#flashing-the-compute-module-emmc)
* [usbboot](https://github.com/raspberrypi/usbboot)

## Models that are not supported

The Pi 5 and Compute Module 5 are not supported by Emu68, so the imager does
not offer them.
