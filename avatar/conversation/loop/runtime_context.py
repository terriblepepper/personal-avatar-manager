"""Typed state shared by tool providers and the loop for one authorized turn."""
from collections.abc import Callable
from dataclasses import dataclass, field

from pydantic import BaseModel


MEDIA_LIMITS = {'images': 5, 'audio': 1}


@dataclass
class MaterialLedger:
    keys: set = field(default_factory=set)
    patch: dict | None = None

    def record(self, sources, revisions):
        self.keys.update(revisions)
        self.patch = {'sources': list(sources), 'revisions': list(revisions.items())}

    @property
    def original_ids(self):
        return {identifier for source, identifier in self.keys if source == 'profile'}


@dataclass
class TurnMediaBuffer:
    step: int | None = None
    entries: dict = field(default_factory=dict)

    @property
    def tool(self):
        return {kind:[item for item, _ in items] for kind, items in self.entries.items()}

    @property
    def references(self):
        refs = []
        for items in self.entries.values():
            for _, ref in items:
                if ref is not None and ref not in refs:
                    refs.append(ref)
        return refs

    def add(self, media, reference, *, step, explicit):
        capacity = {kind:limit - len(explicit.get(kind, ())) for kind, limit in MEDIA_LIMITS.items()}
        if any(capacity[kind] > 0 and any(item not in explicit.get(kind, ()) for item in media.get(kind, ()))
               for kind in MEDIA_LIMITS) and step != self.step:
            self.entries.clear()
            self.step = step
        for kind, remaining in capacity.items():
            if remaining <= 0:
                continue
            for item in media.get(kind, ()):
                if item not in explicit.get(kind, ()):
                    entries = self.entries.setdefault(kind, [])
                    entries[:] = [(value, ref) for value, ref in entries if value != item]
                    entries.append((item, reference))
                    del entries[:-remaining]
        return any(item not in explicit.get(kind, ()) and item not in self.tool.get(kind, ())
                   for kind in MEDIA_LIMITS for item in media.get(kind, ()))


@dataclass(frozen=True)
class EntryTool:
    definition: dict
    parameters: type[BaseModel]
    execute: Callable


@dataclass
class TurnContext:
    checkpoint: dict | None = None
    material: MaterialLedger = field(default_factory=MaterialLedger)
    media: TurnMediaBuffer = field(default_factory=TurnMediaBuffer)
    file_reads: dict = field(default_factory=dict)
    tools: dict[str, EntryTool] = field(default_factory=dict)
    browse_materials: Callable | None = None
    public_visible: set | None = None
    public_exports: list = field(default_factory=list)
    session_files: object | None = None
    promote_sandbox: bool = False

    def register(self, definition, parameters, execute):
        self.tools[definition['name']] = EntryTool(definition, parameters, execute)

    def checkpoint_patch(self):
        patch = dict(self.file_reads, tool_media_refs=self.media.references, tool_media_step=self.media.step)
        if self.material.patch is not None:
            patch['entry_material'] = self.material.patch
        if self.public_visible is not None:
            patch.update(public_visible=sorted(self.public_visible), public_files=list(self.public_exports))
        return patch


def turn_context(config):
    if '_tool_turn' not in config:
        config['_tool_turn'] = TurnContext()
    return config['_tool_turn']


def public_exports(config):
    turn = config.get('_tool_turn')
    return turn.public_exports if turn else ()
