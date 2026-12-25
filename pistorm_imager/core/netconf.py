"""The Amiga's network settings: what is valid, and how each stack is told.

One address, mask, gateway, pair of name servers and host name describe the
machine whichever TCP/IP stack is on the card. Each stack reads them from its
own files in its own spelling, so this module turns the one description into
the lines of each, as placeholders a package's written files carry.

Static addressing is carried by one interface, the wired socket when the card
has one and the Pi's Wi-Fi otherwise: two interfaces cannot share an address.
"""
from __future__ import annotations

import ipaddress
import re

DHCP = "dhcp"
STATIC = "static"
MODES = (DHCP, STATIC)

#  Placeholders, one per spelling.  ``if`` is the addressing lines of an
#  interface file; the rest are whole or partial files.
IF_SANA = "net_if_sana"            # keys of an interface file, SANA-II style
IF_LWIP = "net_if_lwip"            # keys of an lwip-amiga interface file
IF_NETX = "net_if_netx"            # keys of an AmiNetXDuo interface file
ROUTES = "net_routes"              # DEVS:Internet/routes lines
NAMESERVERS = "net_nameservers"    # DEVS:Internet/name_resolution lines
RESOLVER_NETX = "net_resolver_netx"  # the same, with the host name
PREFS_LWIP = "net_prefs_lwip"      # lines for lwip-amiga's netstack.prefs

#  Every placeholder, so that a file naming one that is not filled can be
#  found without building a card.
PLACEHOLDERS = (IF_SANA, IF_LWIP, IF_NETX, ROUTES, NAMESERVERS,
                RESOLVER_NETX, PREFS_LWIP)

_LABEL = re.compile(r"[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?")


def _address(text: str) -> ipaddress.IPv4Address | None:
    try:
        return ipaddress.IPv4Address(text)
    except ValueError:
        return None


def _network(address: str, netmask: str) -> ipaddress.IPv4Network | None:
    """The network ``address`` is on, or None when either is not valid."""
    if _address(address) is None or _address(netmask) is None:
        return None
    try:
        net = ipaddress.IPv4Network(f"{address}/{netmask}", strict=False)
    except ValueError:
        return None
    return net if 8 <= net.prefixlen <= 30 else None


def problems(mode: str, address: str = "", netmask: str = "",
             gateway: str = "", dns: tuple[str, ...] = (),
             hostname: str = "") -> list[str]:
    """What is wrong with these settings, in words; empty when they are fit.

    The address and mask are required, and checked against each other, only
    for a static address. Name servers and the host name apply to either
    mode, so they are checked whenever they are given.
    """
    out: list[str] = []
    if mode not in MODES:
        out.append(f"The network address mode is {mode!r}; it has to be "
                   f"'dhcp' or 'static'.")
        return out
    if mode == STATIC:
        out += _static_problems(address, netmask, gateway)
    if len(dns) > 2:
        out.append("At most two DNS servers can be given.")
    for index, server in enumerate(dns[:2], start=1):
        if not server:
            if index == 1 and len(dns) > 1 and dns[1]:
                out.append("The second DNS server is set but the first is "
                           "empty.")
            continue
        ip = _address(server)
        if ip is None or ip.is_unspecified or ip.is_multicast \
                or ip.is_loopback:
            out.append(f"DNS server {index}, {server!r}, is not a unicast "
                       f"IPv4 address.")
    if hostname and not (_LABEL.fullmatch(hostname) and hostname.isascii()):
        out.append(f"The host name {hostname!r} is not a valid DNS label: "
                   f"up to 63 letters, digits and hyphens, not starting or "
                   f"ending with a hyphen.")
    return out


def _static_problems(address: str, netmask: str, gateway: str) -> list[str]:
    out: list[str] = []
    if not address:
        out.append("A static network address needs an IP address.")
    if not netmask:
        out.append("A static network address needs a netmask.")
    ip = _address(address) if address else None
    if address and (ip is None or ip.is_unspecified or ip.is_multicast
                    or ip.is_loopback or ip.is_link_local or ip.is_reserved):
        out.append(f"The IP address {address!r} is not a usable unicast "
                   f"IPv4 address.")
        ip = None
    if netmask and _address(netmask) is None:
        out.append(f"The netmask {netmask!r} is not an IPv4 address.")
    net = _network(address, netmask) if ip and netmask else None
    if ip and netmask and _address(netmask) is not None and net is None:
        out.append(f"The netmask {netmask!r} is not a mask of between 8 and "
                   f"30 leading bits.")
    if net is not None and ip in (net.network_address,
                                  net.broadcast_address):
        out.append(f"{address} is the network or broadcast address of "
                   f"{net}, not a host on it.")
    if gateway:
        gw = _address(gateway)
        if gw is None:
            out.append(f"The gateway {gateway!r} is not an IPv4 address.")
        elif net is not None:
            if gw not in net:
                out.append(f"The gateway {gateway} is not in the network "
                           f"{net} that {address} is on.")
            elif gw in (net.network_address, net.broadcast_address):
                out.append(f"The gateway {gateway} is the network or "
                           f"broadcast address of {net}.")
            elif gw == ip:
                out.append("The gateway is the Amiga's own address.")
    return out


def settings(mode: str = DHCP, address: str = "", netmask: str = "",
             gateway: str = "", dns: tuple[str, ...] = (),
             hostname: str = "") -> dict[str, str]:
    """The placeholders every stack's files are filled from.

    Addressing applies only to a static setup; with DHCP every one of the
    interface lines is the stack's own request for a lease, which is what
    each file said before any of this was settable.
    """
    static = mode == STATIC and address and netmask
    gateway = gateway if static else ""
    servers = [d for d in dns[:2] if d]
    out = {
        IF_SANA: "configure=dhcp\n",
        IF_LWIP: "ADDRESS=DHCP\n",
        IF_NETX: "CONFIGURE=DHCP\n",
        ROUTES: "",
    }
    if static:
        out[IF_SANA] = f"address={address}\nnetmask={netmask}\n"
        out[IF_LWIP] = (f"ADDRESS={address}\nNETMASK={netmask}\n"
                        + (f"GATEWAY={gateway}\n" if gateway else ""))
        out[IF_NETX] = (f"CONFIGURE=STATIC\nADDRESS={address}\n"
                        f"NETMASK={netmask}\n"
                        + (f"GATEWAY={gateway}\n" if gateway else ""))
        out[ROUTES] = f"default {gateway}\n" if gateway else ""
    names = "".join(f"nameserver {server}\n" for server in servers)
    out[NAMESERVERS] = names
    out[RESOLVER_NETX] = (f"hostname {hostname}\n" if hostname else "") + names
    out[PREFS_LWIP] = (
        (f"HOSTNAME = {hostname}\n" if hostname else "")
        + "".join(f"DNS{n} = {server}\n"
                  for n, server in enumerate(servers, start=1)))
    return out


def appended(text: bytes, lines: str, comment: str = "#") -> bytes:
    """``text``, a settings file the archive ships, with ``lines`` added.

    Nothing is added when there are no lines, so a card with no network
    settings keeps the archive's file byte for byte.
    """
    if not lines:
        return text
    body = text if text.endswith(b"\n") or not text else text + b"\n"
    return body + f"\n{comment} Written by the PiStorm imager.\n{lines}".encode("latin-1", "replace")
