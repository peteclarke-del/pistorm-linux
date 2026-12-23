"""The Amiga's network settings: what is accepted, and what each stack gets."""
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pistorm_imager.core import builder, jobs, netconf, packages   # noqa: E402
from pistorm_imager.core.util import Progress                      # noqa: E402

STATIC = dict(mode=netconf.STATIC, address="192.168.1.50",
              netmask="255.255.255.0", gateway="192.168.1.1",
              dns=("9.9.9.9", "1.1.1.1"), hostname="bigbox")


class WhatIsAcceptedAsAnAddress(unittest.TestCase):
    def problems(self, **given):
        return netconf.problems(**{**STATIC, **given})

    def test_a_whole_static_setup_is_fit(self):
        self.assertEqual(self.problems(), [])

    def test_dhcp_needs_nothing(self):
        self.assertEqual(netconf.problems(netconf.DHCP), [])

    def test_a_static_address_needs_an_address_and_a_mask(self):
        said = " ".join(netconf.problems(netconf.STATIC))
        self.assertIn("IP address", said)
        self.assertIn("netmask", said)

    def test_an_address_is_a_dotted_quad(self):
        for bad in ("192.168.1", "192.168.1.256", "host", "192.168.01.5",
                    "::1", "0.0.0.0", "127.0.0.1", "224.0.0.1",
                    "169.254.1.1"):
            with self.subTest(bad):
                self.assertTrue(self.problems(address=bad), bad)

    def test_a_mask_is_contiguous_and_not_absurd(self):
        for bad in ("255.0.255.0", "0.0.0.0", "255.255.255.255",
                    "255.255.255.254", "128.0.0.0", "abc"):
            with self.subTest(bad):
                self.assertTrue(self.problems(netmask=bad), bad)
        self.assertEqual(self.problems(netmask="255.255.0.0",
                                       gateway="192.168.9.1"), [])

    def test_the_address_is_a_host_on_its_network(self):
        self.assertTrue(self.problems(address="192.168.1.0"))
        self.assertTrue(self.problems(address="192.168.1.255"))

    def test_the_gateway_is_on_the_same_subnet(self):
        self.assertIn("not in the network",
                      " ".join(self.problems(gateway="192.168.2.1")))
        self.assertTrue(self.problems(gateway="192.168.1.50"))
        self.assertTrue(self.problems(gateway="192.168.1.255"))
        self.assertTrue(self.problems(gateway="router"))

    def test_the_gateway_is_optional(self):
        self.assertEqual(self.problems(gateway=""), [])

    def test_name_servers_are_unicast_addresses_and_at_most_two(self):
        self.assertTrue(self.problems(dns=("example.com",)))
        self.assertTrue(self.problems(dns=("0.0.0.0",)))
        self.assertTrue(self.problems(dns=("", "9.9.9.9")))
        self.assertTrue(self.problems(dns=("1.1.1.1", "9.9.9.9", "8.8.8.8")))
        self.assertEqual(self.problems(dns=()), [])
        self.assertEqual(self.problems(dns=("9.9.9.9", "")), [])

    def test_name_servers_are_checked_on_dhcp_too(self):
        self.assertTrue(netconf.problems(netconf.DHCP, dns=("nope",)))

    def test_a_host_name_is_a_dns_label(self):
        for good in ("amiga", "A1200", "pi-storm", "a", "x" * 63):
            with self.subTest(good):
                self.assertEqual(self.problems(hostname=good), [])
        for bad in ("-amiga", "amiga-", "my amiga", "big.box", "x" * 64,
                    "amiga_1", "caf\u00e9"):
            with self.subTest(bad):
                self.assertTrue(self.problems(hostname=bad), bad)

    def test_an_unknown_mode_is_refused(self):
        self.assertTrue(netconf.problems("manual"))


class WhatEachStackIsTold(unittest.TestCase):
    def test_dhcp_is_what_every_file_said_before(self):
        values = netconf.settings()
        self.assertEqual(values[netconf.IF_SANA], "configure=dhcp\n")
        self.assertEqual(values[netconf.IF_LWIP], "ADDRESS=DHCP\n")
        self.assertEqual(values[netconf.IF_NETX], "CONFIGURE=DHCP\n")
        for key in (netconf.ROUTES, netconf.NAMESERVERS,
                    netconf.RESOLVER_NETX, netconf.PREFS_LWIP):
            self.assertEqual(values[key], "")

    def test_each_spelling(self):
        values = netconf.settings(**STATIC)
        self.assertEqual(values[netconf.IF_SANA],
                         "address=192.168.1.50\nnetmask=255.255.255.0\n")
        self.assertEqual(values[netconf.IF_LWIP],
                         "ADDRESS=192.168.1.50\nNETMASK=255.255.255.0\n"
                         "GATEWAY=192.168.1.1\n")
        self.assertEqual(values[netconf.IF_NETX],
                         "CONFIGURE=STATIC\nADDRESS=192.168.1.50\n"
                         "NETMASK=255.255.255.0\nGATEWAY=192.168.1.1\n")
        self.assertEqual(values[netconf.ROUTES], "default 192.168.1.1\n")
        self.assertEqual(values[netconf.NAMESERVERS],
                         "nameserver 9.9.9.9\nnameserver 1.1.1.1\n")
        self.assertEqual(values[netconf.RESOLVER_NETX],
                         "hostname bigbox\nnameserver 9.9.9.9\n"
                         "nameserver 1.1.1.1\n")
        self.assertEqual(values[netconf.PREFS_LWIP],
                         "HOSTNAME = bigbox\nDNS1 = 9.9.9.9\nDNS2 = 1.1.1.1\n")

    def test_dhcp_ignores_an_address_left_in_the_fields(self):
        values = netconf.settings(netconf.DHCP, "192.168.1.50",
                                  "255.255.255.0", "192.168.1.1")
        self.assertEqual(values, netconf.settings())

    def test_a_name_server_or_a_name_is_kept_with_dhcp(self):
        values = netconf.settings(netconf.DHCP, dns=("9.9.9.9",),
                                  hostname="bigbox")
        self.assertEqual(values[netconf.IF_LWIP], "ADDRESS=DHCP\n")
        self.assertEqual(values[netconf.PREFS_LWIP],
                         "HOSTNAME = bigbox\nDNS1 = 9.9.9.9\n")

    def test_a_shipped_file_is_untouched_when_there_is_nothing_to_add(self):
        self.assertEqual(netconf.appended(b"# a\n", ""), b"# a\n")
        self.assertEqual(netconf.appended(b"# a", "x\n"),
                         b"# a\n\n# Written by the PiStorm imager.\nx\n")


class _Cache(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cache = Path(self.tmp.name) / "cache"
        self.cache.mkdir()
        patch = unittest.mock.patch.object(packages, "cache_dir",
                                           lambda: self.cache)
        patch.start()
        self.addCleanup(patch.stop)

    def written(self, key, chosen, **given):
        """The files package ``key`` writes, by destination and name."""
        values = netconf.settings(**given)
        pairs = packages._written(packages.CATALOGUE_BY_KEY[key], Progress(),
                                  chosen, values)
        return {f"{dest}/{Path(src).name}": Path(src).read_text("latin-1")
                for src, dest in pairs}


class EachStacksInterfaceFiles(_Cache):
    def test_roadshow_gets_its_keys_on_the_cable(self):
        chosen = ["roadshow", "genet"]
        files = self.written("genet", chosen, **STATIC)
        text = files["Devs/NetInterfaces/genet"]
        self.assertIn("address=192.168.1.50\nnetmask=255.255.255.0\n", text)
        self.assertNotIn("configure=dhcp", text)
        self.assertNotIn("GATEWAY", text.upper().replace("DEFAULT", ""))

    def test_lwip_gets_its_own_keys_with_the_gateway(self):
        files = self.written("genet", ["lwip", "genet"], **STATIC)
        text = files["Devs/NetInterfaces/genet"]
        self.assertIn("ADDRESS=192.168.1.50\nNETMASK=255.255.255.0\n"
                      "GATEWAY=192.168.1.1\n", text)
        self.assertNotIn("ADDRESS=DHCP", text)

    def test_aminetxduo_gets_a_static_configuration_and_the_path(self):
        files = self.written("genet", ["aminetxduo", "genet"], **STATIC)
        text = files["Devs/NetInterfaces/genet"]
        self.assertIn("CONFIGURE=STATIC\nADDRESS=192.168.1.50\n", text)
        self.assertIn("GATEWAY=192.168.1.1\n", text)
        self.assertIn("DEVICE=DEVS:Networks/genet.device\n", text)

    def test_the_cable_takes_the_address_and_the_wifi_keeps_dhcp(self):
        for stack, dhcp in (("roadshow", "configure=dhcp\n"),
                            ("aminetxduo", "CONFIGURE=DHCP\n")):
            chosen = [stack, "genet", "wifipi"]
            with self.subTest(stack):
                wired = self.written("genet", chosen, **STATIC)
                wifi = self.written("wifipi", chosen, **STATIC)
                self.assertIn("192.168.1.50",
                              wired["Devs/NetInterfaces/genet"])
                text = wifi["Devs/NetInterfaces/wifipi"]
                self.assertIn(dhcp, text)
                self.assertNotIn("192.168.1.50", text)

    def test_the_wifi_takes_it_when_there_is_no_cable(self):
        for stack, expect in (("roadshow", "address=192.168.1.50\n"),
                              ("lwip", "ADDRESS=192.168.1.50\n"),
                              ("aminetxduo", "ADDRESS=192.168.1.50\n")):
            with self.subTest(stack):
                files = self.written("wifipi", [stack, "wifipi"], **STATIC)
                self.assertEqual(list(files), ["Devs/NetInterfaces/wifipi"])
                self.assertIn(expect, files["Devs/NetInterfaces/wifipi"])

    def test_one_interface_stack_with_both_cards_writes_only_the_cable(self):
        files = self.written("wifipi", ["lwip", "genet", "wifipi"], **STATIC)
        self.assertEqual(files, {})

    def test_nothing_set_means_dhcp_everywhere(self):
        for stack, dhcp in (("roadshow", "configure=dhcp"),
                            ("lwip", "ADDRESS=DHCP"),
                            ("aminetxduo", "CONFIGURE=DHCP")):
            with self.subTest(stack):
                text = self.written("genet", [stack, "genet"])[
                    "Devs/NetInterfaces/genet"]
                self.assertIn(dhcp, text)


class TheFilesTheStackAddsTo(_Cache):
    def archive(self, **files):
        root = Path(self.tmp.name) / "archive"
        for name, text in files.items():
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        return root

    def made(self, key, root, **given):
        values = netconf.settings(**given)
        pairs = packages._made(packages.CATALOGUE_BY_KEY[key], root,
                               Progress(), [key], values)
        return {f"{dest}/{Path(src).name}": Path(src).read_text("latin-1")
                for src, dest in pairs}

    def test_roadshow_routes_and_resolver(self):
        root = self.archive(**{
            "Workbench/Devs/Internet/routes": "# routes\n",
            "Workbench/Devs/Internet/name_resolution": "# resolver\n"})
        files = self.made("roadshow", root, **STATIC)
        self.assertEqual(files["Devs/Internet/routes"],
                         "# routes\n\n# Written by the PiStorm imager.\n"
                         "default 192.168.1.1\n")
        resolver = files["Devs/Internet/name_resolution"]
        self.assertTrue(resolver.startswith("# resolver\n"))
        self.assertIn("nameserver 9.9.9.9\nnameserver 1.1.1.1\n", resolver)
        self.assertNotIn("bigbox", resolver)

    def test_roadshow_files_are_the_archives_when_nothing_is_set(self):
        root = self.archive(**{
            "Workbench/Devs/Internet/routes": "# routes\n",
            "Workbench/Devs/Internet/name_resolution": "# resolver"})
        files = self.made("roadshow", root)
        self.assertEqual(files["Devs/Internet/routes"], "# routes\n")
        self.assertEqual(files["Devs/Internet/name_resolution"], "# resolver")

    def test_roadshows_own_copies_are_not_placed_beside_them(self):
        skipped = packages.CATALOGUE_BY_KEY["roadshow"].download.skip
        self.assertIn("Devs/Internet/routes", skipped)
        self.assertIn("Devs/Internet/name_resolution", skipped)

    def test_lwip_prefs_carry_the_name_and_the_servers(self):
        root = self.archive(**{"ENVARC/netstack.prefs.default": "; doc\n"})
        text = self.made("lwip", root, **STATIC)[
            "Prefs/Env-Archive/netstack.prefs"]
        self.assertTrue(text.startswith("; doc\n"))
        self.assertIn("HOSTNAME = bigbox\nDNS1 = 9.9.9.9\nDNS2 = 1.1.1.1\n",
                      text)

    def test_lwip_prefs_are_the_archives_when_nothing_is_set(self):
        root = self.archive(**{"ENVARC/netstack.prefs.default": "; doc\n"})
        self.assertEqual(
            self.made("lwip", root)["Prefs/Env-Archive/netstack.prefs"],
            "; doc\n")

    def test_aminetxduo_resolver_is_written_only_when_there_is_something(self):
        chosen = ["aminetxduo"]
        self.assertNotIn("Devs/Internet/name_resolution",
                         self.written("aminetxduo", chosen))
        files = self.written("aminetxduo", chosen, **STATIC)
        text = files["Devs/Internet/name_resolution"]
        self.assertIn("hostname bigbox\nnameserver 9.9.9.9\n", text)

    def test_a_nested_skip_leaves_the_rest_of_the_drawer(self):
        root = Path(self.tmp.name) / "drawer"
        (root / "Internet").mkdir(parents=True)
        for name in ("routes", "hosts"):
            (root / "Internet" / name).write_text("x")
        (root / "Other").write_text("x")
        pairs = packages._drawer(root, "Devs", {"devs/internet/routes"})
        self.assertEqual(sorted((Path(s).name, d) for s, d in pairs),
                         [("Other", "Devs"), ("hosts", "Devs/Internet")])


class TheJobCarriesTheNetwork(unittest.TestCase):
    def config(self, **given):
        return builder.BuildConfig(
            target="/tmp/card.img", variant="pistorm", machine_key="a1200",
            pi_model="pi4", package_keys=given.pop("keys", ["roadshow"]),
            **given)

    def test_the_default_is_dhcp_with_nothing_filled(self):
        config = builder.BuildConfig()
        self.assertEqual(config.net_mode, netconf.DHCP)
        for name in ("net_address", "net_netmask", "net_gateway", "net_dns1",
                     "net_dns2", "net_hostname"):
            self.assertEqual(getattr(config, name), "")
        self.assertEqual(config.network_settings(), netconf.settings())

    def test_it_survives_a_save_and_a_load(self):
        config = self.config(net_mode=netconf.STATIC,
                             net_address="192.168.1.50",
                             net_netmask="255.255.255.0",
                             net_gateway="192.168.1.1", net_dns1="9.9.9.9",
                             net_dns2="1.1.1.1", net_hostname="bigbox")
        with tempfile.TemporaryDirectory() as tmp:
            path = jobs.save(config, Path(tmp) / "job.json")
            loaded = jobs.load(path)
        self.assertEqual(loaded, config)
        self.assertEqual(loaded.network_settings(), config.network_settings())

    def test_a_job_from_before_the_settings_loads_as_dhcp(self):
        payload = jobs.to_dict(self.config())
        for name in [n for n in payload["config"] if n.startswith("net_")]:
            del payload["config"][name]
        self.assertEqual(jobs.from_dict(payload).net_mode, netconf.DHCP)

    def test_static_without_an_address_is_refused_when_a_stack_is_chosen(self):
        config = self.config(net_mode=netconf.STATIC)
        said = " ".join(config.validate())
        self.assertIn("needs an IP address", said)
        self.assertIn("needs a netmask", said)

    def test_the_settings_do_not_matter_where_no_stack_is_chosen(self):
        config = self.config(keys=[], net_mode=netconf.STATIC)
        self.assertEqual(config.network_problems(), [])

    def test_a_gateway_off_the_subnet_is_refused(self):
        config = self.config(net_mode=netconf.STATIC,
                             net_address="192.168.1.50",
                             net_netmask="255.255.255.0",
                             net_gateway="10.0.0.1")
        self.assertIn("not in the network", " ".join(config.validate()))

    def test_a_fit_static_setup_adds_nothing_to_the_problems(self):
        config = self.config(net_mode=netconf.STATIC,
                             net_address="192.168.1.50",
                             net_netmask="255.255.255.0",
                             net_gateway="192.168.1.1", net_hostname="amiga")
        self.assertEqual(config.network_problems(), [])

    def test_a_stack_the_job_gets_by_dependency_counts(self):
        config = self.config(keys=["genet"], net_mode=netconf.STATIC)
        self.assertTrue(config.has_network_stack())
        self.assertTrue(config.network_problems())

    def test_the_build_passes_the_settings_to_the_packages(self):
        config = self.config(net_dns1="9.9.9.9")
        seen = {}

        def fake(keys, **kw):
            seen.update(kw["network"])
            return []

        with unittest.mock.patch.object(packages, "overlays_by_package",
                                        fake):
            builder._package_overlays(config, [], Progress())
        self.assertEqual(seen[netconf.NAMESERVERS], "nameserver 9.9.9.9\n")


if __name__ == "__main__":
    unittest.main()
