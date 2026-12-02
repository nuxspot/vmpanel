from .. import config


def _lxc():
    """Contenedores si hay Incus/LXD (VMAGENT_LXC=0 los desactiva)."""
    import os
    if os.environ.get("VMAGENT_LXC", "auto") == "0":
        return None
    from .lxc_driver import LxcDriver, cli
    return LxcDriver() if cli() else None


def get_driver():
    if config.DRIVER == "mock":
        from .mock_driver import MockDriver
        return MockDriver()
    from .hybrid import HybridDriver
    if config.DRIVER == "lxc":  # solo contenedores (nodos sin KVM)
        lxc = _lxc()
        if lxc is None:
            raise RuntimeError("VMAGENT_DRIVER=lxc pero no está instalado Incus ni LXD")
        return HybridDriver(None, lxc)
    from .libvirt_driver import LibvirtDriver
    return HybridDriver(LibvirtDriver(), _lxc())
