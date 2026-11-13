from casambi_bridge.http_origin import fib_trie_locals, host_is_ours, inet6_locals, origin_matches_host

HOSTNAME = "casambi-controller"
IPS = frozenset({"192.0.2.10", "2001:db8::10"})


def ours(host: str | None, hostname: str | None = HOSTNAME, extra: tuple[str, ...] = ()) -> bool:
    return host_is_ours(host, hostname, IPS, extra)


def test_the_names_this_device_answers_to_are_accepted() -> None:
    assert ours("casambi-controller")
    assert ours("casambi-controller.local")
    assert ours("192.0.2.10")


# Phones that cannot resolve .local reach the host by the name the router's DNS gives it.
def test_a_router_name_in_a_zone_no_one_can_register_is_accepted() -> None:
    assert ours("casambi-controller.lan")
    assert ours("casambi-controller.home")
    assert ours("casambi-controller.home.arpa")
    assert ours("casambi-controller.internal")
    assert ours("casambi-controller.localdomain:80")


def test_a_fully_qualified_name_may_end_in_a_dot() -> None:
    assert ours("casambi-controller.local.")
    assert ours("192.0.2.10.")
    assert ours("casambi-controller.lan.:80")
    assert not ours("casambi-controller.local..")
    assert not ours(".")


def test_a_port_is_not_part_of_the_name() -> None:
    assert ours("192.0.2.10:80")
    assert ours("casambi-controller.local:80")


# Hostnames are case-insensitive, and a browser is free to send any casing.
def test_casing_does_not_matter() -> None:
    assert ours("Casambi-Controller.LOCAL")
    assert ours("CASAMBI-CONTROLLER")


# The rebinding case: the attacker's name resolves to this host's address.
def test_a_name_this_device_does_not_answer_to_is_refused() -> None:
    assert not ours("attacker.example")
    assert not ours("casambi-controller.attacker.example")
    assert not ours("casambi-controller.box")  # a public TLD
    assert not ours("casambi-controller.lan.attacker.example")
    assert not ours("casambi-controller.arpa")
    assert not ours("xcasambi-controller.lan")
    assert not ours("casambi-controllerlan")
    assert not ours(".lan", "")
    assert not ours("")
    assert not ours(None)


def test_an_origin_authority_must_be_the_host() -> None:
    assert origin_matches_host("http://casambi-controller.local", "casambi-controller.local")
    assert origin_matches_host("https://192.0.2.10:80", "192.0.2.10:80")
    assert not origin_matches_host("http://attacker.example", "casambi-controller.local")


# No "//" at all: treated as a bare authority rather than silently accepted.
def test_an_origin_without_a_scheme_is_compared_whole() -> None:
    assert origin_matches_host("casambi-controller.local", "casambi-controller.local")
    assert not origin_matches_host("attacker.example", "casambi-controller.local")
    assert not origin_matches_host("null", "casambi-controller.local")  # sandboxed frames send it


def test_loopback_every_own_address_and_the_extra_names_are_accepted() -> None:
    assert ours("localhost:8097")
    assert ours("127.0.0.1")
    assert ours("[::1]:8097")
    assert ours("[2001:DB8:0:0::10]")
    assert ours("lights.example.net", extra=("lights.example.net",))
    assert ours("Lights.Example.Net.:8097", extra=("lights.example.net",))
    assert not ours("lights.example.net")
    assert not ours("[2001:db8::11]")
    assert not ours("[::1")
    assert not ours("[::1]x")
    assert not ours("localhost.attacker.example")
    assert not ours("127.0.0.1.attacker.example")


# Only ASCII folds: a Kelvin sign is not a k.
def test_casing_is_folded_in_ascii_only() -> None:
    assert ours("KITCHEN.lan", "kitchen")
    assert not ours("Kitchen.lan", "kitchen")


FIB_TRIE = """Main:
  +-- 0.0.0.0/0 3 0 5
     |-- 0.0.0.0
        /0 universe UNICAST
     +-- 192.0.2.0/24 2 0 2
        |-- 192.0.2.0
           /24 link UNICAST
        |-- 192.0.2.10
           /32 host LOCAL
Local:
  +-- 192.0.2.0/24 2 0 2
     |-- 127.0.0.1
        /32 host LOCAL
     |-- 192.0.2.255
        /32 link BROADCAST
"""

IF_INET6 = """00000000000000000000000000000001 01 80 10 80       lo
20010db8000000000000000000000010 02 40 00 80     eth0
"""


def test_the_own_addresses_come_from_the_kernel_tables() -> None:
    assert fib_trie_locals(FIB_TRIE) == {"192.0.2.10", "127.0.0.1"}
    assert inet6_locals(IF_INET6) == {"::1", "2001:db8::10"}
