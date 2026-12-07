"""Read account-scoped EverOS Markdown without starting a worker."""
import hashlib
import json
import re
from pathlib import Path

from fastapi import HTTPException


PROJECT = re.compile(r'(?:learning|build-[a-f0-9]{32})')
MAX_MARKDOWN = 20 * 1024**2


def project_directory(root, owner, project):
    root = Path(root).resolve()
    if not PROJECT.fullmatch(project) or not re.fullmatch(r'[0-9a-f]{64}', owner):
        raise HTTPException(409, '记忆项目归属异常')
    path = root / 'avatar-soul' / project / 'users' / owner
    if path.resolve() != path:
        raise HTTPException(409, '记忆目录归属异常')
    return path


def parse_file(path, owner):
    from everos.core.persistence.markdown.reader import MarkdownReader

    if path.resolve() != path:
        raise HTTPException(409, '记忆文件归属异常')
    with path.open(encoding='utf-8') as handle:
        text = handle.read(MAX_MARKDOWN + 1)
    if len(text.encode()) > MAX_MARKDOWN:
        raise HTTPException(409, '记忆文件超过读取上限')
    parsed = MarkdownReader.parse(text)
    if parsed.frontmatter.get('user_id', owner) != owner:
        raise HTTPException(409, '记忆原件归属异常')
    return parsed


def read_episodes(directory, owner):
    episodes = directory / 'episodes'
    if episodes.resolve() != episodes:
        raise HTTPException(409, '记忆目录归属异常')
    for path in sorted(episodes.glob('episode-*.md')):
        parsed = parse_file(path, owner)
        deprecated = parsed.frontmatter.get('deprecated_entries', {})
        for entry in parsed.entries:
            if entry.id in deprecated:
                continue
            structured = entry.as_structured()
            yield path, entry.id, structured


def tree_nodes(directory, owner):
    from avatar.core.db import dump

    nodes = []
    for path, entry_id, entry in read_episodes(directory, owner):
        sections = entry.sections
        nodes.append({'id':hashlib.sha256((path.name+'#'+entry_id).encode()).hexdigest(),
                      'entry_id':entry_id,'group':path.stem.removeprefix('episode-'),
                      'title':sections.get('Subject',entry_id),'summary':sections.get('Summary',''),
                      'content':sections.get('Content','')})
        if len(nodes) > 1000:
            raise HTTPException(409, '记忆树超过读取上限')
    if len(dump(nodes).encode()) > MAX_MARKDOWN:
        raise HTTPException(409, '记忆树超过读取上限')
    return sorted(nodes,key=lambda n:(n['group'],n['id']),reverse=True)


def project_for_build(row):
    tree = row.get('memory_tree') or {}
    if isinstance(tree, str):
        tree = json.loads(tree)
    project = tree.get('project')
    if project or row['origin'] == 'learning':
        return project or 'learning'
    return 'build-' + hashlib.sha256(row['id'].encode()).hexdigest()[:32]
