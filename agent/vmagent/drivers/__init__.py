from .. import config


def get_driver():
    if config.DRIVER == "mock":
        from .mock_driver import MockDriver
        return MockDriver()
    from .libvirt_driver import LibvirtDriver
    return LibvirtDriver()
