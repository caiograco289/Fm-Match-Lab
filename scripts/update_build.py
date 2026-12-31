"""Map a new FM27 build in one command, starting from the last build that worked.

  .venv/bin/python scripts/update_build.py            # after a game update (or now, to archive the working build)

It archives the installed build's x86_64 game_plugin slice outside the repository. If the build is already supported
it stops there. If not, it maps the new build from the newest archived supported one: function and data addresses
(port/map/update_rvas.py, exec_locate.py), then every record offset the host uses, as compiled (offset_carry.py).
The sources are edited only if every check passes; otherwise nothing changes and the report says what moved.
Needs: pip install capstone==5.0.9 numpy. Then run scripts/setup.py (FM27 closed) and replay a saved match.
"""
import argparse
import collections
import json
import os
import plistlib
import re
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MAP, HOST = ROOT / 'port/map', ROOT / 'port/mac_host'
for folder in (ROOT / 'src', ROOT / 'scripts', MAP): sys.path.insert(0, str(folder))
import build_native_mac  # noqa: E402
import desktop_platform  # noqa: E402
from workdir import WORK_DIR  # noqa: E402

SLICE = 'game_plugin_x86_64'
MIN_VOTES, MIN_SHARE = 3, 0.7
FIELD = re.compile(r'^(m|t|mg|av|p|match)_\w+$')


def dashed(u): return f'{u[:8]}-{u[8:12]}-{u[12:16]}-{u[16:20]}-{u[20:]}'


def slice_uuid(path):
    from update_rvas import Image
    return dashed(Image(str(path)).uuid)


def installed(game_root):
    """(plugin path, '27.2.1+2536568') of the Steam install."""
    game = desktop_platform.mac_resources(game_root) if game_root else desktop_platform.find_game_root()
    if game is None: raise SystemExit('FM27 for macOS not found; pass --game-root.')
    game = Path(game)
    info = plistlib.loads((game.parents[3] / 'Info.plist').read_bytes())
    m = re.fullmatch(r'(\d+\.\d+\.\d+)\.(\d+)', info['CFBundleShortVersionString'])
    if not m: raise SystemExit(f'unexpected version string {info["CFBundleShortVersionString"]!r}; pass --slice and --version')
    return game.parent / 'MacOS/game_plugin', f'{m[1]}+{m[2]}'


def archive(source, version, thin):
    target = WORK_DIR / 'mac' / version.replace('+', '-') / SLICE
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix('.new')
    if thin: subprocess.run(['lipo', '-thin', 'x86_64', str(source), '-output', str(tmp)], check=True)
    else: shutil.copyfile(source, tmp)
    tmp.replace(target)
    return target


def reference(new_build):
    """Newest archived build that the repository supports, checked by its own LC_UUID."""
    known = {b: (u, v) for u, (b, v, _) in build_native_mac.BUILDS.items()}
    for path in sorted((WORK_DIR / 'mac').glob(f'*/{SLICE}'), key=lambda p: -int(p.parent.name.rpartition('-')[2])):
        build = int(path.parent.name.rpartition('-')[2])
        if build != new_build and build in known and (HOST / f'fm27_mac_x86_64_{build}.h').is_file():
            if slice_uuid(path) != known[build][0]: raise SystemExit(f'{path}: LC_UUID is not build {build}')
            return build, path
    raise SystemExit(f'No archived slice of a supported build in {WORK_DIR / "mac"}.\nPut the last working build\'s x86_64 '
                     f'slice at {WORK_DIR}/mac/<version>-<build>/{SLICE} and run this again.')


def preprocess(build):
    """This build's compiled view of the host headers (our own lines only, system headers dropped)."""
    cxx = shutil.which('clang++') or shutil.which('g++')
    arch = ['-arch', 'x86_64'] if sys.platform == 'darwin' else []
    text = subprocess.run([cxx, *arch, '-std=c++17', '-E', '-x', 'c++', f'-DFM27_MAC_BUILD={build}', '-I', str(HOST), '-'],
                          input='#include "fm27_mac_x86_64.h"\n#include "fm27_mac_scenario.h"\n#include "fm27_mac_results.h"\n',
                          capture_output=True, text=True, check=True).stdout
    keep, out = False, []
    for line in text.splitlines():
        m = re.match(r'# \d+ "([^"]+)"', line)
        if m: keep = '/fm27_mac_' in m[1]
        elif keep: out.append(line)
    return '\n'.join(out)


def shifts(text, name):
    """[(threshold, delta), ...] highest threshold first, from `constexpr uintptr_t P_(uintptr_t o) { return ...; }`."""
    body = re.search(rf'constexpr uintptr_t {name}\(uintptr_t o\) {{ return (.*?); }}', text)[1]
    steps = [(int(t, 16), int(d.replace(' ', ''), 0)) for t, d in re.findall(r'o >= (0x[0-9a-f]+|\d+) \? o ([+-] (?:0x[0-9a-f]+|\d+))', body)]
    if f'{expression(steps)}' != body: raise SystemExit(f'{name}() has a form this script does not know: {body}')
    return steps


def expression(steps):
    return ''.join(f'o >= {t:#x} ? o {"-" if d < 0 else "+"} {abs(d):#x} : ' for t, d in steps) + 'o'


def bucket(steps, o): return next((i for i, (t, _) in enumerate(steps) if o >= t), len(steps))


def fields(build):
    """[(name, kind, bucket, compiled offset)] for every record offset the host uses on this build."""
    text = preprocess(build)
    steps = {k: shifts(text, k) for k in ('P_', 'MG_')}
    real = lambda k, o: o + (steps[k] + [(0, 0)])[bucket(steps[k], o)][1]
    found = {}
    for name, expr in re.findall(r'(\w+)\s*=\s*([^,{}=;]+?)\s*(?=[,}])', text):
        if not FIELD.match(name): continue
        if m := re.fullmatch(r'(P_|MG_)\((0x[0-9a-f]+)\)', expr):
            o = int(m[2], 16); found[name] = (m[1], bucket(steps[m[1]], o), real(m[1], o))
        elif re.fullmatch(r'0x[0-9a-f]+', expr): found[name] = ('plain', 0, int(expr, 16))
    for hexed in set(re.findall(r'(?<!M)P_\((0x[0-9a-f]+)\)', text)):    # player fields used inline by the editor
        o = int(hexed, 16)
        if ('P_', bucket(steps['P_'], o), real('P_', o)) not in found.values():
            found[f'P_({hexed})'] = ('P_', bucket(steps['P_'], o), real('P_', o))
    vector = re.search(r'routine_vector\(.*?offsets\[\] = {([^}]+)}', text, re.S)
    for i, o in enumerate(vector[1].split(',')): found[f'routine_vector[{i}]'] = ('plain', 0, int(o, 16))
    return steps, [(n, *v) for n, v in found.items()]


def judge(rows, votes, steps):
    """New shift tables, report lines and the reasons not to continue."""
    lines, problems, moved = [], [], collections.defaultdict(dict)
    for name, kind, where, off in sorted(rows, key=lambda r: (r[1], r[2], r[3])):
        seen = {int(k, 16): n for k, n in votes.get(hex(off), {}).items()}
        total = sum(seen.values()); best = max(seen, key=seen.get) if seen else None
        strong = total >= MIN_VOTES and seen[best] >= MIN_SHARE * total
        if off < 0x100: state = 'too common to vote'
        elif strong: state = 'unchanged' if best == off else f'moved {best - off:+#x}'
        elif total: state = 'weak'
        else: state = 'no votes'
        lines.append(f'  {name:22} {kind:5} {off:#8x}  {state:20} {({hex(k): n for k, n in seen.items()}) if off >= 0x100 else ""}')
        if off < 0x100: continue
        if strong:
            if kind == 'plain' and best != off: problems.append(f'{name}: {off:#x} moved to {best:#x}')
            if kind != 'plain': moved[kind, where].setdefault(best - off, []).append(name)
        elif total and seen.get(off, 0) < seen[best]: lines[-1] += '  <- check'
    new = {}
    for kind, table in steps.items():
        new[kind] = []
        for i in range(len(table) + 1):
            deltas = moved.get((kind, i), {})
            if len(deltas) > 1: problems.append(f'{kind} range {i}: fields moved by different amounts {deltas}')
            if not deltas and any(r[1] == kind and r[2] == i and r[3] >= 0x100 for r in rows): problems.append(f'{kind} range {i}: no reliable votes')
            delta = next(iter(deltas), 0)
            if i < len(table): new[kind].append((table[i][0], table[i][1] + delta))
            elif delta: problems.append(f'{kind} fields below {table[-1][0]:#x} moved by {delta:+#x}')
    return new, lines, problems


def edit(path, change, backup):
    old = path.read_text(encoding='utf8'); new = change(old)
    if new == old: raise SystemExit(f'{path}: expected text not found; originals are in {backup}')
    (backup / path.name).write_text(old, encoding='utf8'); path.write_text(new, encoding='utf8')
    print('  edited', path.relative_to(ROOT))


def apply(old_build, build, version, uuid, word, new_steps, backup):
    guard = f'FM27_MAC_BUILD == {old_build}'
    both = f'(FM27_MAC_BUILD == {old_build} || FM27_MAC_BUILD == {build})'

    def header(text):
        lines, out, i = text.split('\n'), [], 0
        while i < len(lines):
            line = lines[i]
            end = next((j for j in range(i + 1, len(lines)) if lines[j].startswith('#')), len(lines))
            block = lines[i + 1:end]
            if line.startswith('#') and guard in line and any('uintptr_t P_(' in b for b in block):
                out += [line, *block, f'#elif FM27_MAC_BUILD == {build}',
                        f'// {version}: carried from {old_build} by scripts/update_build.py (offset_carry.py votes on the compiled offsets).',
                        *(f'constexpr uintptr_t {k}(uintptr_t o) {{ return {expression(new_steps[k])}; }}' for k in ('P_', 'MG_'))]
                i = end; continue
            if guard in line and i + 1 < len(lines) and lines[i + 1].startswith('#include'):
                out += [line, lines[i + 1]]
                if f'x86_64_{old_build}.h' in lines[i + 1]: out += [f'#elif FM27_MAC_BUILD == {build}', f'#include "fm27_mac_x86_64_{build}.h"']
                i += 2; continue
            out.append(line if line.lstrip().startswith('//') else line.replace(guard, both)); i += 1
        return '\n'.join(out)
    for path in sorted([*HOST.glob('*.h'), *HOST.glob('*.cpp')]):
        if guard in path.read_text(encoding='utf8'): edit(path, header, backup)
    old_uuid = next(u for u, v in build_native_mac.BUILDS.items() if v[0] == old_build)
    edit(ROOT / 'scripts/build_native_mac.py', lambda t: re.sub(rf"(          )?'{old_uuid}': \([^)]*\)",
         lambda m: f"{m[0]},\n          '{uuid}': ({build}, '{version}', 0x{word:08x})", t, count=1), backup)
    server = ROOT / 'src/fm27_tactics_server.py'
    if f"'{old_uuid}'" in server.read_text(encoding='utf8'):
        edit(server, lambda t: t.replace(f"'{old_uuid}'", f"'{old_uuid}','{uuid}'", 1), backup)
    saved = ROOT / 'src/desktop_saved_matches.py'
    if f'0x{word:08x}:' not in saved.read_text(encoding='utf8'):
        edit(saved, lambda t: re.sub(r'(GAME_VERSIONS = {[^}]*)}', rf"\g<1>, 0x{word:08x}: '{version.partition('+')[0]}'}}", t, count=1), backup)
    edit(ROOT / 'docs/MACOS.md', lambda t: re.sub(rf'(  \| [^\n]*`{old_uuid}`[^\n]*\n)', rf'\g<1>  | {version} | `{uuid}` | 0x{word:08x} |\n', t, count=1), backup)


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument('--game-root', type=Path)
    p.add_argument('--slice', type=Path, help='x86_64 game_plugin slice to map, instead of the installed game')
    p.add_argument('--version', help='with --slice: e.g. 27.2.1+2536568')
    p.add_argument('--dry-run', action='store_true', help='report only; edit nothing')
    a = p.parse_args()
    try: import capstone, numpy  # noqa: F401,E401
    except ImportError: raise SystemExit('Run first: .venv/bin/pip install capstone==5.0.9 numpy')
    if bool(a.slice) != bool(a.version): p.error('--slice and --version go together')
    if a.version and not re.fullmatch(r'\d+\.\d+\.\d+\+\d+', a.version): p.error('--version looks like 27.2.1+2536568')
    source, version = (a.slice, a.version) if a.slice else installed(a.game_root)
    new = archive(source, version, thin=not a.slice); build = int(version.partition('+')[2]); uuid = slice_uuid(new)
    print(f'FM27 {version}, x86_64 {uuid}\narchived at {new}')
    if uuid in build_native_mac.BUILDS: print('This build is already supported; nothing to map.'); return
    old_build, old = reference(build); work = new.parent
    print(f'mapping from build {old_build} (several minutes) ...', flush=True)
    old_header = HOST / f'fm27_mac_x86_64_{old_build}.h'
    address = dict(re.findall(r'#define FM27_RVA_(fn_exec_\w+) (0x[0-9a-f]+)', old_header.read_text()))
    steps, rows = fields(old_build)
    env = {**os.environ, 'FM27_WORK_DIR': str(WORK_DIR)}
    offsets = ','.join(sorted({hex(r[3]) for r in rows if r[3] >= 0x100}))
    jobs = {'rva_update.json': ['update_rvas.py', old, new, old_header],
            'exec_locate.json': ['exec_locate.py', old, new, address['fn_exec_build'], address['fn_exec_sample']],
            'offset_carry.log': ['offset_carry.py', old, new, '--offsets', offsets, '--json', work / 'offset_carry.json']}
    running = {}
    for name, (script, *args) in jobs.items():
        with open(work / name, 'w') as out, open(work / f'{name}.err', 'w') as err:
            running[name] = subprocess.Popen([sys.executable, str(MAP / script), *map(str, args)], stdout=out, stderr=err, env=env)
    failed = [n for n, job in running.items() if job.wait()]
    if failed: raise SystemExit(f'failed: {failed}; see the .err files in {work}')
    table = json.loads((work / 'rva_update.json').read_text())
    located = json.loads((work / 'exec_locate.json').read_text())
    new_steps, lines, problems = judge(rows, json.loads((work / 'offset_carry.json').read_text()), steps)
    for name, entry in table.items():
        if name.startswith(('_', 'segment')): continue
        if entry.get('conflict') or not entry.get('new'): problems.append(f'{name}: address not resolved')
    for name, entry in located.items():
        if entry['new'] and table[name].get('new') and int(entry['new'], 16) != int(table[name]['new'], 16): problems.append(f'{name}: the two address checks disagree')
    report = [f'{old_build} -> {version}', f'addresses: {sum("method" in v for v in table.values() if isinstance(v, dict))}', 'record offsets:', *lines,
              *(f'{k}: {expression(steps[k])}   ->   {expression(new_steps[k])}' for k in steps), 'problems:', *(f'  {x}' for x in problems or ['none'])]
    (work / 'report.txt').write_text('\n'.join(report) + '\n')
    print('\n'.join(report))
    if problems: raise SystemExit(f'\nNot applied; no source was changed. Send {work}/report.txt and both slices to whoever maps it by hand.')
    if a.dry_run: print('\nDry run: no source was changed.'); return
    done = subprocess.run([sys.executable, str(MAP / 'write_build_header.py'), str(work / 'rva_update.json'), str(new), str(build), version],
                          capture_output=True, text=True)
    if done.returncode: raise SystemExit(f'Not applied; no source was changed.\n{done.stderr}')
    word = int(re.search(r'FM27_MAC_ENGINE_VERSION (0x[0-9a-f]+)', (HOST / f'fm27_mac_x86_64_{build}.h').read_text())[1], 16)
    backup = work / 'before'; backup.mkdir(exist_ok=True)
    apply(old_build, build, version, uuid, word, new_steps, backup)
    preprocess(build)
    print(f'\nMapped FM27 {version}. Originals of the edited files: {backup}\nNow, with FM27 closed: .venv/bin/python scripts/setup.py\n'
          'Then run Exact replay on a match saved by THIS version; score, xG, shots and goal minutes must match the game.')


if __name__ == '__main__':
    main()
