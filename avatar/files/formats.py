"""Upload formats shared with the browser and their processing capabilities."""
import json
from pathlib import Path

_formats = json.loads(Path(__file__).with_suffix('.json').read_text(encoding='utf-8'))
TYPES = {item['suffix']: item['mime'] for item in _formats}
MEDIA = {ext: mime for ext, mime in TYPES.items() if mime.startswith(('audio/', 'video/'))}
SOUL_SUFFIXES = frozenset(item['suffix'] for item in _formats if item.get('soul'))
METADATA_ONLY_SUFFIXES = frozenset(item['suffix'] for item in _formats if item.get('metadataOnly'))
