from __future__ import annotations

import hashlib
from dataclasses import asdict, fields
from pathlib import Path

from .guarded_io import hash_regular, private_copy, read_regular


class PluginRuntimeError(RuntimeError):
    pass


def _registry():
    try:
        from sovereign_plugins import default_registry
    except ImportError as exc:
        raise PluginRuntimeError(
            "Plugin pack is not installed; install the Workbench 'plugins' extra"
        ) from exc
    return default_registry()


def list_plugins() -> list[dict]:
    return [asdict(manifest) for manifest in _registry().manifests()]


def _run(plugin_id: str, plugin, request):
    """Use the pack's own limited worker when it has one (packs before it run in this process)."""
    if type(plugin).__module__.startswith("sovereign_plugins."):
        try:
            from sovereign_plugins.isolation import run_isolated
        except ImportError:
            pass
        else:
            return run_isolated(plugin_id, request)
    return plugin.run(request)


def run_plugin(plugin_id: str, path: Path, *, max_bytes: int = 100 * 1024 * 1024) -> dict:
    """Read the input once, then give the plugin only those bytes.

    The plugin works on a private copy that nothing else is told about, so replacing the
    original afterwards cannot change what is analysed. A plugin pack whose request carries
    ``content`` also receives the bytes directly and checks them against the hash itself.
    """
    from sovereign_plugins.contracts import PluginRequest

    plugin = _registry().get(plugin_id)
    path = path.absolute()
    resolved = path.parent.resolve(strict=True) / path.name  # a link as the final part is refused
    if resolved.suffix.casefold() not in plugin.manifest.accepted_suffixes:
        raise PluginRuntimeError("Plugin does not accept this file type")
    if resolved.stat(follow_symlinks=False).st_size > max_bytes:
        raise ValueError("Input exceeds configured size limit")
    data, _ = read_regular(resolved, max_bytes)
    digest = hashlib.sha256(data).hexdigest()
    carries_content = "content" in {item.name for item in fields(PluginRequest)}
    with private_copy(data, resolved.name) as copy:
        request = PluginRequest(copy, digest, **({"content": data} if carries_content else {}))
        value = _run(plugin_id, plugin, request).to_dict()
        if hash_regular(copy, len(data))[0] != digest:
            raise PluginRuntimeError("Plugin input changed while it was being read")
    if (
        value.get("contract_version") != "sovereign.plugin.result.v1"
        or value.get("authority") != "none"
        or value.get("status") != "candidate"
        or value.get("input_sha256") != digest
    ):
        raise PluginRuntimeError("Plugin result failed identity or authority binding")
    return value
