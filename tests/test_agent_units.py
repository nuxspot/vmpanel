"""Piezas del agente que no necesitan KVM: configuración de red, filtros, backups por bloques, almacenamiento..."""
import hashlib
import json
import os
import shutil
import subprocess

import pytest

from conftest import TMP


def spec(**kw):
    from vmagent.drivers.base import VMSpec
    base = dict(uuid="11111111-2222-3333-4444-555555555555", hostname="web1.example.com", vcpus=1, ram_mb=512, disk_gb=10,
                template="ubuntu.img", mac="52:54:00:00:00:01", ip="95.217.1.50", prefix=32, gateway="169.254.0.1",
                network_mode="routed", password="Clave-Root-123")
    base.update(kw)
    return VMSpec(**base)


# ---------------- cloud-init y red dentro de la VM ----------------
def test_network_config_with_extra_ips():
    from vmagent.cloudinit import build_network_config
    s = spec(ip6="2a01:4f8::50", prefix6=128, gateway6="fe80::1", extra_ips=["95.217.1.51/32", "2a01:4f8::51/128"])
    eth = json.loads(build_network_config(s))["ethernets"]["eth0"]
    assert eth["addresses"] == ["95.217.1.50/32", "2a01:4f8::50/128", "95.217.1.51/32", "2a01:4f8::51/128"]
    assert {"to": "default", "via": "169.254.0.1", "on-link": True} in eth["routes"]  # IPv4 enrutada: gateway fuera de la red
    assert eth["match"] == {"macaddress": s.mac} and eth["set-name"] == "eth0"


def test_network_config_containers_match_by_name():
    """En un contenedor la veth no tiene MAC «permanente»: netplan no la reconocería por MAC."""
    from vmagent.cloudinit import build_network_config
    eth = json.loads(build_network_config(spec(), match_mac=False))["ethernets"]["eth0"]
    assert "match" not in eth and "set-name" not in eth


def test_user_data_restarts_ssh_on_any_distro():
    """«systemctl restart sshd» no existe en Ubuntu/Debian y hacía que cloud-init diera error."""
    import yaml
    from vmagent.cloudinit import build_user_data
    for guest_agent in (True, False):
        ud = build_user_data(spec(), guest_agent=guest_agent)
        assert ud.startswith("#cloud-config\n")
        data = yaml.safe_load(ud)
        cmds = [" ".join(c) if isinstance(c, list) else c for c in data["runcmd"]]
        assert not any(c.strip() in ("systemctl restart sshd", "systemctl restart ssh") for c in cmds)
        assert any("restart ssh" in c and "|| true" in c for c in cmds)
        assert ("packages" in data) == guest_agent  # el agente de QEMU solo en VMs
        assert data["users"][0]["hashed_passwd"].startswith("$6$")


@pytest.mark.parametrize("apply", [True, False])
def test_guest_network_script_is_valid_shell(apply):
    from vmagent import guestnet
    s = spec(extra_ips=["95.217.1.51/32"], mac="52:54:00:00:00:02")
    script = guestnet.build_script(s, old_mac="52:54:00:00:00:01", apply=apply)
    r = subprocess.run(["sh", "-n"], input=script, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    assert "ip -4 addr flush dev eth0 scope global" in script  # fuera las IPs viejas antes de aplicar
    eni = guestnet._eni(s)
    assert "post-up ip addr add 95.217.1.51/32 dev eth0" in eni


def test_nwfilter_allows_every_ip():
    from vmagent import nwfilters
    x = nwfilters.filterref_xml("95.217.1.50", "2a01::5", ["95.217.1.51"], ["2a01::6"])
    assert x.count("name='IP'") == 2 and x.count("name='IPV6'") == 2 and "vmpanel-clean-traffic" in x
    assert nwfilters.filterref_xml("95.217.1.50", None).startswith("<filterref filter='clean-traffic'>")
    assert nwfilters.filterref_xml(None, None) == ""


def test_routed_metadata_roundtrip():
    from vmagent import routing
    md = routing.metadata_xml("95.217.1.50", "169.254.0.1", "2a01::5", "fe80::1", ["95.217.1.51", "2a01::6"])
    xml = (f"<domain><metadata>{md}</metadata><devices><interface type='ethernet'><target dev='vr-0123456789'/>"
           "</interface></devices></domain>")
    cfg = routing.routed_config(xml)
    assert cfg == {"tap": "vr-0123456789", "ip": "95.217.1.50", "gateway": "169.254.0.1", "ip6": "2a01::5",
                   "gateway6": "fe80::1", "extra": ["95.217.1.51", "2a01::6"]}
    with pytest.raises(ValueError):
        routing.metadata_xml("95.217.1.50", None)  # sin gateway no hay modo enrutado
    assert routing.tap_name("abcdef01-2345-6789-abcd-ef0123456789") == "vr-abcdef0123"


# ---------------- backups incrementales ----------------
def _raw_disk(path, size_mb=2, seed=1):
    import random
    rnd = random.Random(seed)
    with open(path, "wb") as f:
        f.truncate(size_mb << 20)
        for off in (0, 300 << 10, (size_mb << 20) - (128 << 10)):  # datos en tres sitios; el resto, hueco
            f.seek(off)
            f.write(rnd.randbytes(64 << 10))


def test_chunkstore_incremental_roundtrip_and_gc():
    from vmagent import chunkstore as C
    uuid = "22222222-2222-3333-4444-555555555555"
    disk = f"{TMP}/cs-disk.raw"
    _raw_disk(disk)
    store = C.LocalStore(uuid)
    m1 = C.create(uuid, 1, disk, "raw", store)
    assert m1["new_chunks"] > 0 and m1["chunks"].count(None) > 0  # los huecos no se guardan
    with open(disk, "r+b") as f:  # cambia un bloque
        f.seek(310 << 10)
        f.write(b"x" * 1000)
    m2 = C.create(uuid, 2, disk, "raw", store)
    assert m2["new_chunks"] == 1  # solo el bloque cambiado
    out = f"{TMP}/cs-restored.raw"
    C.rebuild(store.get_manifest(2), C.chunk_getter(store, None), out)
    assert hashlib.sha256(open(out, "rb").read()).digest() == hashlib.sha256(open(disk, "rb").read()).digest()
    store.delete_manifest(1)
    assert store.gc() > 0  # el bloque que solo usaba el 1
    C.rebuild(store.get_manifest(2), C.chunk_getter(store, None), out)  # el 2 sigue entero
    assert open(out, "rb").read() == open(disk, "rb").read()


def test_chunkstore_detects_corruption():
    from vmagent import chunkstore as C
    from vmagent.drivers.base import DriverError
    uuid = "33333333-2222-3333-4444-555555555555"
    disk = f"{TMP}/cs-disk2.raw"
    _raw_disk(disk, seed=2)
    store = C.LocalStore(uuid)
    m = C.create(uuid, 1, disk, "raw", store)
    h = next(c for c in m["chunks"] if c)
    with open(store.path(C.chunk_rel(h)), "r+b") as f:
        f.seek(5)
        f.write(b"\x00\x01\x02")
    with pytest.raises(DriverError, match="dañado"):
        C.rebuild(m, C.chunk_getter(store, None), f"{TMP}/cs-bad.raw")


@pytest.mark.skipif(not shutil.which("qemu-img"), reason="sin qemu-img")
def test_chunkstore_reads_qcow2():
    from vmagent import chunkstore as C
    uuid = "44444444-2222-3333-4444-555555555555"
    q = f"{TMP}/cs.qcow2"
    subprocess.run(["qemu-img", "create", "-f", "qcow2", q, "8M"], check=True, capture_output=True)
    subprocess.run(["qemu-io", "-f", "qcow2", "-c", "write -P 0xab 1M 256k", q], check=True, capture_output=True)
    store = C.LocalStore(uuid)
    m = C.create(uuid, 1, q, "qcow2", store)
    out = f"{TMP}/cs-q.raw"
    C.rebuild(m, C.chunk_getter(store, None), out)
    r = subprocess.run(["qemu-img", "compare", "-f", "raw", "-F", "qcow2", out, q], capture_output=True, text=True)
    assert "identical" in r.stdout


# ---------------- almacenamiento ----------------
def test_storage_from_source():
    from vmagent import storage
    f = storage.from_source("u", "/var/lib/vmpanel/disks/u.qcow2", False)
    assert f.kind == "file" and f.fmt == "qcow2" and f.snapshots == "internal"
    z = storage.from_source("u", "/dev/zvol/tank/vmpanel/vm-u", True)
    assert z.kind == "zfs" and z.name == "tank/vmpanel/vm-u" and z.fmt == "raw"


def test_disk_xml_by_storage():
    from vmagent import storage
    assert "type='file'" in storage.FileDisk("u").disk_xml()
    z = storage.ZfsDisk("u", "tank/vm")
    assert "type='block'" in z.disk_xml() and "/dev/zvol/tank/vm/vm-u" in z.disk_xml()
    with pytest.raises(Exception):
        storage.ZfsDisk("u", "tank/../x y")  # nombres de dataset validados


# ---------------- contenedores ----------------
def test_lxc_nic_and_limits():
    from vmagent.drivers.lxc_driver import LxcDriver
    routed = LxcDriver._nic(spec(extra_ips=["95.217.1.51/32"], net_speed_mbps=100))
    assert routed["nictype"] == "routed" and routed["ipv4.address"] == "95.217.1.50,95.217.1.51"
    assert routed["host_name"].startswith("vr-") and routed["limits.ingress"] == "100Mbit"
    bridged = LxcDriver._nic(spec(network_mode="bridge", bridge="br0", ip="10.0.0.5", prefix=24, gateway="10.0.0.1"))
    assert bridged["nictype"] == "bridged" and bridged["security.ipv4_filtering"] == "true"
    with_extra = LxcDriver._nic(spec(network_mode="bridge", bridge="br0", ip="10.0.0.5", extra_ips=["10.0.0.6/24"]))
    assert "security.ipv4_filtering" not in with_extra and with_extra["security.mac_filtering"] == "true"
    lim = LxcDriver._limits(2, 1024, 50)
    assert lim == {"limits.cpu": "2", "limits.memory": "1024MiB", "limits.cpu.allowance": "100ms/100ms"}
    assert LxcDriver._mem_mb("2GiB") == 2048 and LxcDriver._mem_mb("512MiB") == 512


def test_hybrid_dispatch():
    from vmagent.drivers.base import DriverError
    from vmagent.drivers.hybrid import HybridDriver

    class K:
        def status(self, uuid):
            return "kvm"

        def create(self, spec):
            return "kvm-create"

        def node_info(self):
            return {"driver": "libvirt"}

        def raw_traffic(self, only=None):
            return {"a": 1}

    class L(K):
        def owns(self, uuid):
            return uuid.startswith("c")

        def status(self, uuid):
            return "lxc"

        def create(self, spec):
            return "lxc-create"

        def node_info(self):
            return {"lxc": True}

        def raw_traffic(self, only=None):
            return {"c": 2}

    h = HybridDriver(K(), L())
    assert h.status("c" * 36) == "lxc" and h.status("k" * 36) == "kvm"
    assert h.create(spec(virt="lxc")) == "lxc-create" and h.create(spec()) == "kvm-create"
    assert h.node_info() == {"driver": "libvirt", "lxc": True, "kvm": True}
    assert h.raw_traffic() == {"a": 1, "c": 2}
    with pytest.raises(DriverError, match="LXC"):
        HybridDriver(K(), None).create(spec(virt="lxc"))


# ---------------- migración en caliente: certificados ----------------
@pytest.mark.skipif(not shutil.which("openssl"), reason="sin openssl")
def test_agent_pki_refuses_foreign_files():
    from vmagent import livemig
    from vmagent.drivers.base import DriverError
    csr = livemig.csr("vmpanel-node-9")
    assert "BEGIN CERTIFICATE REQUEST" in csr
    assert os.stat(livemig.p(livemig.KEY)).st_mode & 0o077 == 0  # la clave, solo para root
    with pytest.raises(DriverError):
        livemig.csr("nombre con espacios")
