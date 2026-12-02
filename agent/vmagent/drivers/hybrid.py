"""Un nodo con VMs KVM y contenedores LXC: cada operación va al driver de esa VM.

Las operaciones con uuid van al de contenedores si la instancia «ct-<uuid>» existe; las que crean algo (create,
reinstall, define_imported, live_prepare) miran spec.virt. El resto (ISOs, plantillas, red enrutada...) son de KVM.
"""
from .base import DriverError

BY_SPEC = {"create", "reinstall", "define_imported", "live_prepare"}
MERGED = {"all_stats", "raw_traffic"}


class HybridDriver:
    def __init__(self, kvm, lxc):
        self.kvm, self.lxc = kvm, lxc

    def _for_uuid(self, uuid):
        if self.lxc is not None and self.lxc.owns(uuid):
            return self.lxc
        if self.kvm is None:
            raise DriverError("VM no encontrada en el nodo")
        return self.kvm

    def _for_spec(self, spec):
        if getattr(spec, "virt", "kvm") == "lxc":
            if self.lxc is None:
                raise DriverError("este nodo no tiene contenedores LXC (instala Incus: install-agent.sh con LXC=1)")
            return self.lxc
        if self.kvm is None:
            raise DriverError("este nodo no tiene KVM")
        return self.kvm

    def node_info(self):
        info = self.kvm.node_info() if self.kvm is not None else {"driver": "lxc"}
        if self.lxc is not None:
            info.update(self.lxc.node_info())
        else:
            info["lxc"] = False
        info["kvm"] = self.kvm is not None
        return info

    def all_stats(self, *a):
        out = {}
        for d in (self.kvm, self.lxc):
            if d is not None and hasattr(d, "all_stats"):
                out.update(d.all_stats(*a))
        return out

    def raw_traffic(self, only_uuid=None):
        out = {}
        for d in (self.kvm, self.lxc):
            if d is not None:
                out.update(d.raw_traffic(only_uuid))
        return out

    def chunked_ok(self, uuid) -> bool:
        """¿Admite backups incrementales por bloques? (los contenedores: exportación completa)"""
        return self._for_uuid(uuid) is not self.lxc

    def __getattr__(self, attr):
        if attr in BY_SPEC:
            return lambda spec, *a, **k: getattr(self._for_spec(spec), attr)(spec, *a, **k)
        kvm_attr = getattr(self.kvm, attr, None) if self.kvm is not None else None
        lxc_attr = getattr(self.lxc, attr, None) if self.lxc is not None else None
        if kvm_attr is None and lxc_attr is None:
            raise AttributeError(attr)
        if not callable(kvm_attr or lxc_attr):
            return kvm_attr if kvm_attr is not None else lxc_attr

        def call(*a, **k):
            uuid = a[0] if a and isinstance(a[0], str) and len(a[0]) == 36 else None
            target = self._for_uuid(uuid) if uuid else (self.kvm if self.kvm is not None else self.lxc)
            fn = getattr(target, attr, None)
            if fn is None:
                raise DriverError(f"operación no disponible para este tipo de servidor ({attr})")
            return fn(*a, **k)
        return call
