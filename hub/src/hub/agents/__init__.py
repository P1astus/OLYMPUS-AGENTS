"""Registration for the hub's built-in agents."""

from hub.core.plugin import Registry


def load_plugins(registry: Registry) -> None:
    from .athena import AthenaPlugin
    from .hermes import HermesPlugin
    from .kairos import KairosPlugin
    from .linkedin import LinkedInPlugin
    from .odysseus.plugin import OdysseusPlugin

    registry.register(LinkedInPlugin())
    registry.register(HermesPlugin())
    registry.register(AthenaPlugin())
    registry.register(KairosPlugin())
    registry.register(OdysseusPlugin())
