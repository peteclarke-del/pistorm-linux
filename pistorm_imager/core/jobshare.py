"""Preparing a job to be handed to someone else, and a blank one to start from.

A saved job names files and devices on the machine that wrote it.  Shared as
it stands it points nowhere on the next machine, and says where the first one
keeps its ROMs.  An export strips those out and records what the importer must
supply, so loading it can say what is missing instead of failing later on a
path that does not exist.
"""
from __future__ import annotations

import dataclasses
import json
from pathlib import Path

from . import builder, jobs


def local_fields() -> dict[str, str]:
    """The settings that name something on the author's machine, by label.

    BuildConfig marks them where they are declared, so a new one is covered
    by being marked and cannot be missed by a list kept somewhere else.  An
    empty label is a local setting the importer is not asked for.
    """
    return {f.name: f.metadata["local"]
            for f in dataclasses.fields(builder.BuildConfig)
            if "local" in f.metadata}


#  What a drive's content sources are called, by field of its spec.
PARTITION_SOURCES = {
    "content_folder": "folder",
    "content_hdf": "drive image",
}

NEEDS_KEY = "needs"


def _blank(config: builder.BuildConfig, name: str):
    """What ``name`` holds in a configuration nobody has filled in."""
    field = next(f for f in dataclasses.fields(config) if f.name == name)
    if field.default is not dataclasses.MISSING:
        return field.default
    return field.default_factory()


def needs(config: builder.BuildConfig) -> list[str]:
    """What someone loading this job must supply for it to build."""
    said = [label for name, label in local_fields().items()
            if label and getattr(config, name) != _blank(config, name)]
    for spec in list(config.amiga_partitions) + list(config.extra_partitions):
        for name, what in PARTITION_SOURCES.items():
            if getattr(spec, name):
                said.append(f"{what} for {spec.name}")
        if spec.overlays:
            said.append(f"files laid over {spec.name}")
    if config.wifi_ssid:
        said.append("WiFi password")
    return said


def stripped(config: builder.BuildConfig) -> builder.BuildConfig:
    """The job without its secrets or anything local to this machine."""
    changes = {name: _blank(config, name) for name in local_fields()}
    for name in jobs.SECRET_FIELDS:
        changes[name] = _blank(config, name)

    def clean(spec):
        return dataclasses.replace(
            spec, content_folder="", content_hdf="", content_hdf_partition="",
            overlays=[])

    changes["amiga_partitions"] = [clean(s) for s in config.amiga_partitions]
    changes["extra_partitions"] = [clean(s) for s in config.extra_partitions]
    return dataclasses.replace(config, **changes)


def export_dict(config: builder.BuildConfig) -> dict:
    payload = jobs.to_dict(stripped(config))
    payload[NEEDS_KEY] = needs(config)
    return payload


def export(config: builder.BuildConfig, path: str | Path) -> list[str]:
    """Write a shareable copy of the job; return what its reader must supply."""
    payload = export_dict(config)
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return payload[NEEDS_KEY]


def needs_in(path: str | Path) -> list[str]:
    """What an exported job says its loader must supply; empty for any other."""
    payload = json.loads(Path(path).read_text(encoding="utf-8"))
    return [str(item) for item in payload.get(NEEDS_KEY) or []]


def template() -> dict:
    """A job with every setting at its default."""
    return jobs.to_dict(builder.BuildConfig(), secrets=True)
