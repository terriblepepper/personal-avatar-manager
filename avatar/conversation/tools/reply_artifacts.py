"""Keep executable source in attachments or the execution log, outside final prose."""
import re

FENCE = re.compile(
    r'(?ms)^ {0,3}(?P<marker>(?P<char>`|~)(?P=char){2,})(?P<info>[^\r\n]*)\r?\n'
    r'(?P<code>.*?)(?P<close>^ {0,3}(?P=marker)(?P=char)*[ \t]*(?:\r?\n|$)|\Z)'
)
PAGE_START = re.compile(r'(?i)<!doctype\s+html\b|<html(?=[\s>])')
HTML_LANGUAGES = {'html', 'htm'}
SHELL_LANGUAGES = {'bash', 'sh', 'shell', 'zsh'}
PYTHON_LANGUAGES = {'python', 'python3', 'py', 'py3'}
HTML_SOURCE_LANGUAGES = HTML_LANGUAGES | PYTHON_LANGUAGES | {'css', 'javascript', 'js', 'typescript', 'ts'}
RAW_PAGE = re.compile(r'(?ims)^ {0,3}(?=<!doctype\s+html\b|<html(?=[\s>])).*?(?:</html\s*>|\Z)')


def without_source_footer(text):
    """Remove the generated RAG citation block while retaining prose and delivery markers."""
    footer = re.search(r'(?m)^> 引用来源[：:][ \t]*\r?\n(?:> [^\r\n]+ · (?:RAG|源文件)[ \t]*(?:\r?\n|\Z))+\s*\Z', text)
    if footer and not any(block.start() <= footer.start() < block.end() for block in FENCE.finditer(text)):
        return text[:footer.start()].rstrip()
    return text


def is_html_output(item):
    return not item.get('public_material_id') and item['filename'].lower().endswith(('.html', '.htm'))


def reply_with_artifacts(text, outputs, events, *, saved=(), sources=()):
    html_files = [item for item in [*saved, *outputs] if is_html_output(item)]
    sandbox = [event for event in events if event.get('group') == 'sandbox']
    scripts = {source.strip() for source in sources if source.strip()}
    for event in sandbox:
        details = event.get('input')
        if isinstance(details, dict):
            scripts.update(value.strip() for k in ('code', 'command')
                           if isinstance(value := details.get(k), str) and value.strip())
    removed = False

    def drop_code(match):
        nonlocal removed
        info = match['info'].strip().lower().split()
        language = info[0] if info else ''
        code = match['code'].strip()
        if language == 'mermaid':
            return match[0]
        if language in HTML_LANGUAGES or PAGE_START.search(code):
            removed = True
            return '\n'
        elif not (html_files and language in HTML_SOURCE_LANGUAGES
                  or (sandbox or scripts) and (language in PYTHON_LANGUAGES | SHELL_LANGUAGES
                                  or code and any(code in script or script in code for script in scripts))):
            return match[0]
        removed = True
        return '\n'

    def drop_raw_page(match):
        nonlocal removed
        removed = True
        return '\n'

    if '<' in text or sandbox or scripts or html_files or re.search(r'(?im)^ {0,3}(?:`{3,}|~{3,})\s*html?\b', text):
        text = FENCE.sub(drop_code, text)
        text = RAW_PAGE.sub(drop_raw_page, text)
        for script in sorted(scripts, key=len, reverse=True):
            if '\n' in script and script in text:
                text = text.replace(script, '')
                removed = True
            elif '\n' not in script:
                escaped = re.escape(script)
                text, count = re.subn(r'(?m)^ {0,3}' + escaped + r'[ \t]*$|`+' + escaped + r'`+', '', text)
                removed |= bool(count)

    markers = []
    for file in html_files:
        marker = '[[attachment:' + file['id'] + ']]'
        if not re.search(r'(?m)^ {0,3}' + re.escape(marker) + r'[ \t]*\r?$', text):
            markers.append(marker)
    if markers:
        return '\n\n'.join([*markers, text.strip()]).strip()
    if removed:
        return text.strip() or '本轮没有可展示的正文，请查看执行过程。'
    return text
