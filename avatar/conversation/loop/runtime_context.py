"""Typed state shared by tool providers and the loop for one authorized turn."""
from dataclasses import dataclass, field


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
    tool: dict = field(default_factory=dict)
    references: list = field(default_factory=list)


@dataclass
class TurnContext:
    checkpoint: dict | None = None
    material: MaterialLedger = field(default_factory=MaterialLedger)
    media: TurnMediaBuffer = field(default_factory=TurnMediaBuffer)
    file_reads: dict = field(default_factory=dict)

    def checkpoint_patch(self):
        patch = dict(self.file_reads, tool_media_refs=self.media.references)
        if self.material.patch is not None:
            patch['entry_material'] = self.material.patch
        return patch
