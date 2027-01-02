"""Naming shared by the registry, which gives each mesh its own broker login, and the
MQTT bridge, which reads what the mesh's gateways publish with it."""
from common.sources import namespace


def username(mesh_id) -> str:
    """The EMQX user a mesh's gateways connect as."""
    return f"{namespace()}-mesh-{mesh_id}"


def mesh_id_from_username(name: str) -> str | None:
    prefix = f"{namespace()}-mesh-"
    return name[len(prefix):] if name.startswith(prefix) else None
