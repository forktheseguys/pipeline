"""Conservative checkpoint-only TypeScript ownership lint (not a TS parser).

Recognizes literal string unions, Zod enum aliases, relative named imports/reexports and direct
Record<Alias, ...> consumers. Unknown syntax is deliberately left to checks.
"""
import io
import posixpath
import re
import subprocess
from environment import git_env


def validate_boundaries(repo, manifest, checkpoint, accepted=()):
    from common import ValidationError

    def git(*args, data=None):
        result = subprocess.run(['git', '-C', str(repo), *args], capture_output=True, env=git_env(), input=data)
        if result.returncode:
            raise ValidationError('boundary checkpoint cannot be read: ' + result.stderr.decode(errors='replace').strip())
        return result.stdout

    # Resolve first: neither working-tree edits nor a moving ref affect the scan.
    sha = git('rev-parse', '--verify', str(checkpoint) + '^{commit}').decode().strip()
    # Batch by blob ID, avoiding one Git process per file and keeping arbitrary
    # filenames out of the line-based cat-file protocol.
    blobs = []
    for entry in git('ls-tree', '-r', '-z', sha).split(b'\0'):
        if not entry:
            continue
        meta, raw = entry.split(b'\t', 1)
        mode, kind, oid = meta.split()
        path = raw.decode(errors='surrogateescape')
        if (kind == b'blob' and mode.startswith(b'100') and path.endswith(('.ts', '.tsx'))
                and not path.endswith('.d.ts') and 'node_modules/' not in path):
            blobs.append((path, oid))
    if not blobs:
        return manifest
    batch = io.BytesIO(git('cat-file', '--batch', data=b''.join(oid + b'\n' for _, oid in blobs)))
    sources = {}
    for path, oid in blobs:
        header = batch.readline().split()
        if len(header) != 3 or header[:2] != [oid, b'blob']:
            raise ValidationError('Cannot inspect TypeScript checkpoint blob')
        source = batch.read(int(header[2])).decode(errors='replace')
        batch.read(1)
        sources[path] = re.sub(r'/\*.*?\*/|//[^\n]*', '', source, flags=re.S)

    def resolve(path, module):
        if not module.startswith('.'):
            return None
        base = posixpath.normpath(posixpath.join(posixpath.dirname(path), module))
        candidates = [base, base + '.ts', base + '.tsx', base + '/index.ts', base + '/index.tsx']
        if base.endswith('.js'):
            candidates += [base[:-3] + '.ts', base[:-3] + '.tsx']
        return next((p for p in candidates if p in sources), None)

    schemas = {}
    exports, imports, stars = {}, {}, {}
    for path, source in sources.items():
        for symbol, schema in re.findall(r'export\s+type\s+(\w+)\s*=\s*z\.infer\s*<\s*typeof\s+(\w+)\s*>', source):
            if re.search(r'\b' + re.escape(schema) + r'\s*=\s*z\.enum\s*\(', source):
                exports[path, symbol] = (path, symbol)
                schemas[path, symbol] = schema
        for match in re.finditer(r'export\s+type\s+(\w+)\s*=\s*((?:[\'\"][^\'\"\n]+[\'\"]\s*\|\s*)+[\'\"][^\'\"\n]+[\'\"])(?=\s*[;\n])', source):
            exports[path, match[1]] = (path, match[1])
        for match in re.finditer(r'(import|export)\s+(?:type\s+)?\{([^}]+)\}\s+from\s*[\'\"]([^\'\"]+)[\'\"]', source):
            target = resolve(path, match[3])
            for item in match[2].split(','):
                names = re.fullmatch(r'\s*(?:type\s+)?(\w+)(?:\s+as\s+(\w+))?\s*', item)
                if target and names:
                    (imports if match[1] == 'import' else exports)[path, names[2] or names[1]] = (target, names[1])
        stars[path] = [resolve(path, m) for m in re.findall(r'export\s+(?:type\s+)?\*\s+from\s*[\'\"]([^\'\"]+)[\'\"]', source)]

    def origin(path, name, seen=None):
        seen = set() if seen is None else seen
        key = path, name
        if key in seen:
            return None
        seen = seen | {key}
        target = exports.get(key)
        if target == key:
            return key
        if target:
            return origin(*target, seen)
        found = {value for p in stars.get(path, []) if p for value in [origin(p, name, seen)] if value}
        return next(iter(found)) if len(found) == 1 else None

    tasks = manifest['tasks']
    by_id = {t['id']: t for t in tasks}
    def ancestors(task):
        result = set(task['dependencies'])
        for dep in task['dependencies']:
            result.update(ancestors(by_id[dep]))
        return result
    owners = lambda p: [t for t in tasks if p in t['expected_files'] or t['expected_files'] == ['*']]
    problems = set()
    for consumer, source in sources.items():
        # Partial<Record<...>> is explicitly non-exhaustive.
        source = re.sub(r'Partial\s*<\s*Record\s*<[^>]*>\s*>', '', source)
        for name in re.findall(r'\bRecord\s*<\s*(\w+)\s*,', source):
            imported = imports.get((consumer, name))
            union = origin(*imported) if imported else None
            if not union:
                continue
            provider, symbol = union
            for owner in owners(provider):
                if owner['id'] in accepted:
                    continue
                intent = owner['goal'] + ' ' + owner['acceptance']
                # File ownership alone does not imply a breaking type change.
                if not any(re.search(r'\b' + re.escape(n) + r'\b', intent) for n in (symbol, schemas.get(union, symbol))) or not re.search(r'\b(add|extend|expand|change|remove|rename|introduce|widen)\w*\b', intent, re.I):
                    continue
                if consumer in owner['expected_files'] or owner['expected_files'] == ['*']:
                    continue
                later = [t['id'] for t in owners(consumer) if t['id'] not in ancestors(owner)]
                if not owners(consumer):
                    later = ['no declared owner']
                if later:
                    problems.add(f"{owner['id']}: changing exported union {symbol} ({provider}) can break exhaustive Record in {consumer}, owned by {', '.join(later)}. Put the union and required mapping edits in one atomic task with ownership of both files and an independent typecheck; a later dependency or parallel owner cannot repair this task's checkpoint.")
    if problems:
        raise ValidationError('\n'.join(sorted(problems)))
    return manifest
