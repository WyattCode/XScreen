"""Execute the shipped NSIS hook instructions in a fail-closed offline VM.

Only Win32/COM/registry/filesystem boundaries are fake; branches, loops, macros,
directory policy, shortcut choice and generated uninstall list come from source.
No NSIS binary, application or real registry/shortcut is executed or modified.
"""
import argparse
import copy
import json
import ntpath
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
def tokens(line):
    return re.findall(r'"[^"]*"|\S+', line)
def key(path):
    return ntpath.normpath(path).casefold()
class Stopped(Exception): pass
class Returned(Exception): pass
class Broken(Exception): pass

class Program:
    def __init__(self, uninstall=False):
        self.uninstall = uninstall
        self.defines = {'XSCREEN_PREFIX': 'un.' if uninstall else '',
            'XSCREEN_BUILD_RESOURCES': str(ROOT / 'packaging'),
            'INSTALL_REGISTRY_KEY': 'Software\\XScreen-test', 'UNINSTALL_REGISTRY_KEY': 'Software\\XScreen-test-uninstall', 'NSIS_MAX_STRLEN': '1024'}
        if uninstall: self.defines['BUILD_UNINSTALLER'] = ''
        self.macros = {}
        source = (ROOT / 'packaging/installer.nsh').read_text(encoding='utf-8-sig')
        for match in re.finditer(r'(?m)^!macro (\w+)([^\n]*)\n(.*?)^!macroend', source, re.S):
            self.macros[match[1]] = (tokens(match[2]), match[3].splitlines())
        functions = self.preprocess((ROOT / 'packaging/functions.nsh').read_text(encoding='utf-8-sig').splitlines())
        self.functions = {}
        for match in re.finditer(r'(?m)^Function (\S+)\n(.*?)^FunctionEnd', '\n'.join(functions), re.S):
            self.functions[match[1]] = self.compile(match[2].splitlines())
    def subst(self, text, parameters=None):
        values = self.defines | (parameters or {})
        return re.sub(r'\$\{(\w+)\}', lambda m: values.get(m[1], m[0]), text)
    def preprocess(self, lines, parameters=None):
        output, active, frames = [], True, []
        for raw in lines:
            line = self.subst(raw.strip(), parameters)
            if not line or line.startswith((';','#')): continue
            t = tokens(line)
            if t[0] in ('!ifdef', '!ifndef'):
                yes = t[1] in self.defines
                if t[0] == '!ifndef': yes = not yes
                frames.append((active, yes)); active = active and yes
            elif t[0] == '!else':
                parent, yes = frames[-1]; active = parent and not yes
            elif t[0] == '!endif':
                active = frames.pop()[0]
            elif not active: continue
            elif t[0] == '!include':
                name = t[1].strip('"').replace('\\', '/')
                output.extend(self.preprocess(Path(name).read_text(encoding='utf-8-sig').splitlines()))
            elif t[0] == '!insertmacro':
                args, body = self.macros[t[1]]
                values = {name: value.strip('"') for name, value in zip(args, t[2:])}
                output.extend(self.preprocess(body, values))
            else: output.append(line)
        if frames: raise AssertionError('unclosed preprocessor condition')
        return output
    def macro(self, name):
        args, body = self.macros[name]
        assert not args
        return self.compile(self.preprocess(body))
    @staticmethod
    def compile(lines):
        code, frames, labels = [], [], {}
        control_names = {name.lower(): name for name in ('${If}', '${IfNot}', '${AndIf}', '${AndIfNot}', '${OrIf}', '${Else}', '${ElseIf}', '${EndIf}', '${Do}', '${DoWhile}', '${Break}', '${Loop}')}
        for line in lines:
            t = tokens(line)
            if not t: continue
            t[0] = control_names.get(t[0].lower(), t[0])
            cmd = t[0]
            if cmd in ('${If}', '${IfNot}'):
                pos = len(code); code.append(['branch', [(t[1:], cmd == '${IfNot}')], None])
                frames.append({'branch': pos, 'ends': []})
            elif cmd in ('${AndIf}', '${AndIfNot}', '${OrIf}'):
                code[frames[-1]['branch']][1].append((t[1:], cmd == '${AndIfNot}', cmd == '${OrIf}'))
            elif cmd in ('${Else}', '${ElseIf}'):
                frame = frames[-1]
                frame['ends'].append(len(code)); code.append(['jump', None])
                code[frame['branch']][2] = len(code)
                if cmd == '${ElseIf}':
                    frame['branch'] = len(code); code.append(['branch', [(t[1:], False)], None])
                else: frame['branch'] = None
            elif cmd == '${EndIf}':
                frame = frames.pop()
                if frame['branch'] is not None: code[frame['branch']][2] = len(code)
                for end in frame['ends']: code[end][1] = len(code)
            elif cmd in ('${Do}', '${DoWhile}'):
                frame = {'loop': len(code), 'breaks': []}; frames.append(frame)
                if cmd == '${DoWhile}':
                    frame['condition'] = len(code); code.append(['branch', [(t[1:], False)], None])
            elif cmd == '${Break}':
                frame = next(f for f in reversed(frames) if 'loop' in f)
                frame['breaks'].append(len(code)); code.append(['jump', None])
            elif cmd == '${Loop}':
                frame = frames.pop(); code.append(['jump', frame['loop']])
                if 'condition' in frame: code[frame['condition']][2] = len(code)
                for pos in frame['breaks']: code[pos][1] = len(code)
            elif line.endswith(':'): labels[line[:-1]] = len(code)
            else: code.append(['op', t])
        if frames: raise AssertionError('unclosed runtime condition')
        return code, labels

class VM:
    def __init__(self, program):
        self.p = program
        self.v = {'$INSTDIR': r'D:\Apps\XScreen', '$WINDIR': r'C:\Windows',
                  '$DESKTOP': r'C:\User\Desktop', '$SMPROGRAMS': r'C:\User\StartMenu',
                  '$TEMP': r'C:\Temp', '$APPDATA': r'C:\User\AppData\Roaming',
                  '$installMode': 'CurrentUser', '$DesktopChoice': '0', '$XScreenUninstallOrigin': r'D:\Apps\XScreen'}
        self.files, self.dirs, self.links, self.registry = {}, {}, {}, {}
        self.locked, self.denied_links = set(), set()
        self.stack, self.handles = [], {}
        self.error, self.exitcode, self.mutex = False, 0, 2
        self.windows_build = 26300
        self.operations, self.messages = [], []
        self.commandline = ''
        self.mutation_lock = False
        self.create_mutex_error = None
    def try_start_app(self):
        if self.mutation_lock or self.mutex == 0: return False
        self.mutex = 0; return True
    def value(self, value):
        value = value.strip('"')
        return re.sub(r'\$[A-Za-z_0-9]+', lambda m: str(self.v.get(m[0], '')), value)
    def addfile(self, path, value='payload'):
        self.files[key(path)] = value
        parent = ntpath.dirname(path)
        while parent and key(parent) not in self.dirs:
            self.dirs[key(parent)] = 0x10
            up = ntpath.dirname(parent)
            if up == parent: break
            parent = up
    def reg(self, path):
        self.registry[('HKCU', r'Software\XScreen-test', 'InstallLocation')] = path
        self.registry[('HKCU', r'Software\XScreen-test-uninstall', 'DisplayVersion')] = '0.3.30'
    def exists(self, path):
        return key(path) in self.files or key(path) in self.links or key(path) in self.dirs
    def condition(self, parts):
        if parts[0] == '${AtLeastBuild}': return self.windows_build >= int(parts[1])
        if parts[0] == '${Errors}': return self.error
        if parts[0] == '${FileExists}': return self.exists(self.value(parts[1]))
        a, op, b = self.value(parts[0]), parts[1], self.value(parts[2])
        if op in ('==', '!=', 'P<>'):
            same = a.casefold() == b.casefold()
            return same if op == '==' else not same
        if op == '>=': return int(a) >= int(b)
        raise AssertionError(parts)
    def run(self, compiled):
        code, labels = compiled; pc = 0; ticks = 0
        while pc < len(code):
            ticks += 1
            if ticks > 50000: raise AssertionError('runaway source loop')
            item = code[pc]; pc += 1
            if item[0] == 'jump': pc = item[1]; continue
            if item[0] == 'branch':
                yes = None
                for part in item[1]:
                    result = self.condition(part[0]) ^ part[1]
                    yes = result if yes is None else (yes or result if len(part) > 2 and part[2] else yes and result)
                if not yes: pc = item[2]
                continue
            t = item[1]; cmd = t[0]; a = [self.value(v) for v in t[1:]]
            if cmd == 'StrCpy':
                value = a[1]
                if len(a) > 3: value = value[int(a[3]):]
                if len(a) > 2 and a[2] != '': value = value[:int(a[2])]
                self.v[t[1]] = value
            elif cmd == 'GetFullPathName': self.v[t[1]] = ntpath.normpath(a[1]).rstrip('\\')
            elif cmd == '${GetFileName}': self.v[t[2]] = ntpath.basename(a[0])
            elif cmd == '${GetParent}': self.v[t[2]] = ntpath.dirname(a[0])
            elif cmd == 'IntOp': self.v[t[1]] = str(int(a[1], 0) & int(a[3], 0))
            elif cmd == 'ReadRegStr': self.v[t[1]] = self.registry.get(tuple(a[1:]), '')
            elif cmd == 'DeleteRegKey':
                self.registry = {k:v for k,v in self.registry.items() if k[:2] != tuple(a)}
            elif cmd == 'FindFirst':
                base = key(ntpath.dirname(a[2]))
                names = sorted({ntpath.basename(p) for p in self.files.keys() | self.dirs.keys() | self.links.keys() if key(ntpath.dirname(p)) == base})
                handle = str(len(self.handles)); self.handles[handle] = iter(names)
                self.v[t[1]] = handle; self.v[t[2]] = next(self.handles[handle], '')
            elif cmd == 'FindNext': self.v[t[2]] = next(self.handles[a[0]], '')
            elif cmd == 'FindClose': self.handles.pop(a[0], None)
            elif cmd == 'IfFileExists':
                dest = a[1] if self.exists(a[0]) else a[2]
                if dest != '0':
                    if dest.startswith('+'): pc += int(dest) - 1
                    else: pc = labels[dest]
            elif cmd == 'Call':
                if a[0].endswith('XScreenReadShortcut'):
                    # Fake the documented COM boundary; never use a real .lnk.
                    self.v['$XScreenLinkTarget'] = self.links.get(key(self.v['$XScreenLinkPath']), '')
                else: self.call(a[0])
            elif cmd == 'System::Call':
                api = ' '.join(t[1:])
                if 'OpenMutexW' in api:
                    self.v['$0'] = '1' if self.mutex == 0 else '0'; self.stack.append(str(self.mutex))
                elif 'CreateMutexW' in api:
                    error = self.create_mutex_error if self.create_mutex_error is not None else (183 if self.mutex == 0 else 0)
                    self.v['$0'] = '0' if error not in (0, 183) else '10'; self.stack.append(str(error))
                    if error == 0: self.mutation_lock = True
                elif 'CloseHandle' in api: pass
                elif 'GetFileAttributesW' in api:
                    path = self.value(re.search(r'\(w "([^"]+)"', api)[1])
                    out = re.search(r'\)\s*i\.r(\d)', api)
                    self.v['$' + (out[1] if out else '0')] = str(self.dirs.get(key(path), 0x80 if self.exists(path) else -1))
                else: raise AssertionError('Unmocked native call: '+api)
            elif cmd == 'Push': self.stack.append(a[0])
            elif cmd == 'Pop': self.v[t[1]] = self.stack.pop()
            elif cmd == 'MessageBox': self.messages.append(a[1])
            elif cmd == 'SetErrorLevel': self.exitcode = int(a[0])
            elif cmd == 'Abort': raise Stopped(self.messages[-1] if self.messages else 'Abort')
            elif cmd == 'Return': return
            elif cmd == 'ClearErrors': self.error = False
            elif cmd == 'Delete':
                path = key(a[0]); self.operations.append(('delete', path))
                if path in self.locked: self.error = True
                else: self.files.pop(path, None); self.links.pop(path, None)
            elif cmd == 'RMDir':
                recursive = a[0].lower() == '/r'
                path = key(a[1] if recursive else a[0]); self.operations.append(('rmdir', path))
                children = [p for p in self.files.keys() | self.dirs.keys() | self.links.keys() if p.startswith(path+'\\')]
                if recursive:
                    for collection in (self.files, self.dirs, self.links):
                        for p in list(collection):
                            if p==path or p.startswith(path+'\\'): del collection[p]
                elif children: self.error = True
                else: self.dirs.pop(path, None)
            elif cmd == 'CreateDirectory': self.dirs[key(a[0])] = 0x10
            elif cmd == 'CreateShortCut':
                self.operations.append(('shortcut', key(a[0])))
                if key(a[0]) in self.denied_links: self.error = True
                else: self.links[key(a[0])] = a[1]
            elif cmd == 'SetOutPath': pass
            elif cmd == 'SetShellVarContext' or cmd == 'Var': pass
            elif cmd == '${GetParameters}': self.v[t[1]] = self.commandline
            elif cmd == '${GetOptions}':
                self.error = a[1].casefold() not in a[0].casefold().split(); self.v[t[3]] = ''
            else: raise AssertionError('Unimplemented source instruction: '+str(t))
    def call(self, name): self.run(self.p.functions[name])
    def macro(self, name): self.run(self.p.macro(name))

def main(report):
    results = []
    def case(name, test):
        try: test(); results.append({'name': name, 'passed': True})
        except Exception as e: results.append({'name': name, 'passed': False, 'error': repr(e)})
    def stopped(test):
        try: test()
        except Stopped: return
        raise AssertionError('Expected operation to stop')
    inst, uninst = Program(), Program(True)
    generated_template=ROOT/'packaging/generated-uninstaller-template.nsh'
    lifecycle_template=(generated_template if generated_template.exists() else ROOT/'node_modules/app-builder-lib/templates/nsis/uninstaller.nsh').read_text(encoding='utf-8-sig')
    lifecycle_init=re.search(r'Function un.onInit\n(.*?)FunctionEnd',lifecycle_template,re.S)[1]
    per_user=(ROOT/'node_modules/app-builder-lib/templates/nsis/multiUser.nsh').read_text()
    per_user_body=re.search(r'!macro setInstallModePerUser\n(.*?)!macroend',per_user,re.S)[1]
    known_user_branch=per_user_body[:per_user_body.index('${else}')]+ '\n${endif}'
    def initialize_uninstaller(v, origin):
        v.v['$INSTDIR']=origin;v.v['$installMode']=''
        if '!insertmacro XScreenCaptureUninstallOrigin' in lifecycle_init: v.macro('XScreenCaptureUninstallOrigin')
        v.macro('customCheckAppRunning')
        v.run(Program.compile(v.p.preprocess(known_user_branch.splitlines())))
        v.macro('customUnInit')
    def stale_origin():
        v=VM(uninst);v.reg(r'D:\New\XScreen')
        stopped(lambda:initialize_uninstaller(v,r'D:\Old\XScreen'));assert not v.operations
    case('stale uninstaller cannot be redirected by initMultiUser to a different registered directory',stale_origin)
    def late_app_start():
        v=VM(uninst);v.reg(v.v['$INSTDIR']);v.addfile(v.v['$INSTDIR']+r'\XScreen.exe')
        initialize_uninstaller(v,v.v['$INSTDIR']);assert v.try_start_app()
        stopped(lambda:v.macro('customRemoveFiles'));assert not v.operations
    case('silent uninstall rechecks a process that starts after initialization',late_app_start)
    def cli_data_retention(flag):
        v=VM(uninst);v.commandline='/S '+flag
        v.p.defines.update(APP_FILENAME='XScreen',APP_PACKAGE_NAME='xscreen')
        retained=v.v['$APPDATA']+r'\XScreen\personal.json';v.addfile(retained,'keep')
        data_block=re.search(r'Var /GLOBAL isDeleteAppData\n(.*?)\n  DeleteRegKey SHELL_CONTEXT',lifecycle_template,re.S)
        if data_block: v.run(Program.compile(v.p.preprocess(data_block[0].rsplit('\n  DeleteRegKey',1)[0].splitlines())))
        assert v.files.get(key(retained))=='keep'
    case('normal silent uninstall keeps roaming user data',lambda:cli_data_retention(''))
    case('legacy delete-app-data flag cannot bypass the product retention policy',lambda:cli_data_retention('--delete-app-data'))
    case('legacy data-removal flag remains harmless with mixed casing',lambda:cli_data_retention('--DELETE-app-DATA'))
    def held_uninstall_gate():
        v=VM(uninst);v.reg(v.v['$INSTDIR']);v.addfile(v.v['$INSTDIR']+r'\XScreen.exe')
        initialize_uninstaller(v,v.v['$INSTDIR']);v.macro('customRemoveFiles')
        assert v.mutation_lock and not v.try_start_app()
    case('uninstall holds the application launch gate through mutation',held_uninstall_gate)
    def mutex_acquisition_failure(error):
        v=VM(uninst);v.reg(v.v['$INSTDIR']);v.addfile(v.v['$INSTDIR']+r'\XScreen.exe')
        initialize_uninstaller(v,v.v['$INSTDIR']);v.create_mutex_error=error
        stopped(lambda:v.macro('customRemoveFiles'))
        assert not v.operations and not v.mutation_lock and v.exitcode==2
    case('app start between final check and CreateMutex aborts before deletion',lambda:mutex_acquisition_failure(183))
    case('CreateMutex access failure aborts before deletion',lambda:mutex_acquisition_failure(5))
    def held_upgrade_gate():
        v=VM(inst);v.reg(v.v['$INSTDIR']);v.macro('customInit');v.macro('customCheckAppRunning')
        assert v.mutation_lock and not v.try_start_app()
        v.call('XScreenRemovePreviousVersion');assert v.v['$R0']=='0' and not v.try_start_app()
    case('upgrade holds one launch gate across validation and cleanup without rejecting its own handle',held_upgrade_gate)
    def wizard_does_not_lock():
        v=VM(inst);v.macro('customInit');v.call('XScreenValidateDirectory');v.call('XScreenCheckShortcutCollisions')
        assert not v.mutation_lock and v.try_start_app() and not v.operations
    case('non-mutating installer wizard pages do not block application launch',wizard_does_not_lock)
    def normal_lifecycle():
        v=VM(uninst);v.reg(v.v['$INSTDIR'])
        initialize_uninstaller(v,r'D:\Apps\XScreen\..\XScreen'+'\\')
        assert v.v['$INSTDIR']==r'D:\Apps\XScreen' and not v.operations
    case('correct uninstall origin accepts canonical aliases after real per-user initialization',normal_lifecycle)
    stock_uninstaller=(ROOT/'node_modules/app-builder-lib/templates/nsis/uninstaller.nsh').read_text()
    init_body=re.search(r'Function un.onInit\n(.*?)FunctionEnd',stock_uninstaller,re.S)[1]
    assert init_body.index('call un.checkAppRunning') < init_body.index('!insertmacro initMultiUser') < init_body.index('!insertmacro customUnInit')
    def silent_startup():
        v=VM(uninst);v.v['$installMode']='';v.reg(v.v['$INSTDIR'])
        v.macro('customCheckAppRunning');assert not v.operations and v.exitcode==0
        v.v['$installMode']='CurrentUser';v.macro('customUnInit');assert not v.operations
        v.v['$INSTDIR']=r'D:\Other\XScreen'
        stopped(lambda:v.macro('customUnInit'));assert not v.operations
    case('stock silent uninstaller pre-init check defers directory validation until initMultiUser',silent_startup)
    def early_mutex(state):
        v=VM(uninst);v.v['$installMode']='';v.mutex=state
        stopped(lambda:v.macro('customCheckAppRunning'));assert not v.operations
    case('silent pre-init still rejects running app',lambda:early_mutex(0))
    case('silent pre-init still rejects inaccessible mutex',lambda:early_mutex(5))
    def directory(path, reject=False, prepare=lambda v: None, uninstall=False):
        vm = VM(uninst if uninstall else inst); vm.v['$INSTDIR'] = path; prepare(vm)
        action = lambda: vm.call(('un.' if uninstall else '')+'XScreenValidateDirectory')
        if reject: stopped(action)
        else: action()
        assert not vm.operations
    for path in (r'D:\Apps\XScreen', r'D:\中文 软件\XScreen', 'd:\\apps\\xscreen\\', r'D:\Apps\XScreen\..\XScreen'):
        case('accept dedicated local path '+path, lambda p=path: directory(p))
    for path in ('D:\\', r'..\XScreen', r'\\server\share\XScreen', r'C:\Windows\Apps\XScreen', r'D:\Apps\MyXScreenTools'):
        case('reject unsafe/ambiguous path '+path, lambda p=path: directory(p, True))
    case('reject unregistered nonempty target', lambda: directory(r'D:\Apps\XScreen', True, lambda v:v.addfile(r'D:\Apps\XScreen\personal.txt')))
    case('accept directory holding only retained runtime-data', lambda: directory(r'D:\Apps\XScreen', prepare=lambda v:v.addfile(r'D:\Apps\XScreen\runtime-data\log.txt')))
    case('reject runtime-data that is a file, not a directory', lambda: directory(r'D:\Apps\XScreen', True, lambda v:v.addfile(r'D:\Apps\XScreen\runtime-data')))
    case('reject runtime-data beside a foreign entry', lambda: directory(r'D:\Apps\XScreen', True, lambda v:(v.addfile(r'D:\Apps\XScreen\runtime-data\log.txt'), v.addfile(r'D:\Apps\XScreen\foreign.txt'))))
    case('reject reparse-point runtime-data', lambda: directory(r'D:\Apps\XScreen', True, lambda v:v.dirs.update({key(r'D:\Apps\XScreen'):0x10, key(r'D:\Apps\XScreen\runtime-data'):0x410})))
    case('accept registered existing installation with logs', lambda: directory(r'D:\Apps\XScreen', prepare=lambda v:(v.reg(r'd:\apps\xscreen'), v.addfile(r'D:\Apps\XScreen\runtime-data\log.txt'))))
    case('reject junction ancestor', lambda: directory(r'D:\Apps\XScreen', True, lambda v:v.dirs.update({key(r'D:\Apps'):0x410})))
    case('reject nested payload junction', lambda: directory(r'D:\Apps\XScreen', True, lambda v:v.dirs.update({key(r'D:\Apps\Assets'):0x410, key(r'D:\Apps\XScreen\Assets'):0x410})))
    case('reject unregister/mismatched uninstall directory', lambda: directory(r'D:\Apps\XScreen', True, lambda v:v.reg(r'D:\Other\XScreen'), True))
    case('accept registered uninstall directory', lambda: directory(r'D:\Apps\XScreen', prepare=lambda v:v.reg(r'D:\Apps\XScreen'), uninstall=True))
    def legacy():
        v=VM(inst); v.addfile(r'D:\Apps\XScreen\XScreen.exe'); v.addfile(r'D:\Apps\XScreen\XScreen.Core.dll')
        v.registry[('HKCU',r'Software\XScreen\Install','InstallDir')] = r'D:\Apps\XScreen'
        v.call('XScreenValidateDirectory')
    case('accept matching handwritten installation', legacy)
    for state in (0, 5):
        def busy(s=state):
            v=VM(inst); v.mutex=s; stopped(lambda:v.macro('customInit')); assert v.exitcode==2
        case('running or inaccessible app mutex rejects mutation '+str(state),busy)
    def shortcuts(present, target, expected):
        v=VM(inst); v.reg(r'D:\Apps\XScreen')
        if present: v.links[key(r'C:\User\Desktop\XScreen.lnk')]=target
        v.macro('customInit'); assert v.v['$DesktopChoice']==str(expected)
    case('fresh desktop choice defaults off',lambda:shortcuts(False,'',0))
    case('upgrade preserves existing desktop choice',lambda:shortcuts(True,r'D:\Apps\XScreen\XScreen.exe',1))
    case('upgrade respects user-deleted desktop link',lambda:shortcuts(False,'',0))
    case('unrelated desktop link does not imply selection',lambda:shortcuts(True,r'D:\Other.exe',0))
    def collision(path):
        v=VM(inst); v.reg(r'D:\Old\XScreen'); v.v['$DesktopChoice']='1'
        v.links[key(path)]=r'D:\Other.exe'
        stopped(lambda:v.macro('customCheckAppRunning')); assert not v.operations
    case('reject start menu collision before old uninstall',lambda:collision(r'C:\User\StartMenu\XScreen\XScreen.lnk'))
    case('reject selected desktop collision before old uninstall',lambda:collision(r'C:\User\Desktop\XScreen.lnk'))
    def unchecked_legacy_collision():
        v=VM(inst); v.reg(r'D:\Old\XScreen'); v.v['$DesktopChoice']='0'
        v.links[key(r'C:\User\Desktop\XScreen.lnk')]=r'D:\Other.exe'
        stopped(lambda:v.macro('customCheckAppRunning')); assert not v.operations
    case('old uninstaller cannot delete unchecked unrelated desktop link',unchecked_legacy_collision)
    def old_junction():
        v=VM(inst); v.reg(r'D:\Old\XScreen'); v.dirs[key(r'D:\Old\XScreen\Assets')]=0x410
        stopped(lambda:v.macro('customCheckAppRunning')); assert not v.operations
    case('directory-changing upgrade validates old payload junctions too',old_junction)
    def link_reparse():
        v=VM(inst); v.dirs[key(r'C:\User\StartMenu\XScreen')]=0x410
        stopped(lambda:v.macro('customCheckAppRunning')); assert not v.operations
    case('reject redirected per-app shortcut folder',link_reparse)
    def wrong_mode():
        v=VM(inst); v.v['$installMode']='all'
        stopped(lambda:v.macro('customInit')); assert not v.operations
    case('reject machine-wide install before changing files',wrong_mode)
    def old_windows():
        v=VM(inst); v.windows_build=18363
        stopped(lambda:v.macro('customInit')); assert not v.operations
    case('reject unsupported Windows before changing files',old_windows)
    def install(choice):
        v=VM(inst); v.v['$DesktopChoice']=str(choice)
        v.links[key(r'C:\User\Desktop\XScreen.lnk')]=r'D:\Apps\XScreen\XScreen.exe'
        v.macro('customInstall')
        assert key(r'C:\User\StartMenu\XScreen\XScreen.lnk') in v.links
        assert (key(r'C:\User\Desktop\XScreen.lnk') in v.links)==bool(choice)
    case('install creates selected desktop and start menu links',lambda:install(1))
    case('unchecking desktop removes only owned old shortcut',lambda:install(0))
    def failed_link():
        v=VM(inst); v.denied_links.add(key(r'C:\User\StartMenu\XScreen\XScreen.lnk'))
        stopped(lambda:v.macro('customInstall')); assert v.exitcode==2
    case('shortcut creation failure is reported',failed_link)
    def legacy_migration(unrelated=False):
        v=VM(inst); path=v.v['$INSTDIR']; oldkey=r'Software\XScreen\Install'
        v.registry[('HKCU',oldkey,'InstallDir')]=path
        v.registry[('HKCU',r'Software\Microsoft\Windows\CurrentVersion\Uninstall\XScreen','DisplayName')]='XScreen'
        v.addfile(path+r'\Uninstall.exe')
        link=key(r'C:\User\StartMenu\XScreen\卸载 XScreen.lnk')
        v.links[link]=r'D:\Other.exe' if unrelated else path+r'\Uninstall.exe'
        v.macro('customInstall')
        assert key(path+r'\Uninstall.exe') not in v.files
        assert not any(k[1]==oldkey for k in v.registry)
        assert (link in v.links)==unrelated
    case('identical-path legacy migration removes obsolete registration and link',lambda:legacy_migration())
    case('legacy migration preserves unrelated uninstall shortcut',lambda:legacy_migration(True))
    version=json.loads((ROOT/'package.json').read_text(encoding='utf-8-sig'))['version']
    manifest=json.loads((ROOT/f'artifacts/releases/v{version}/XScreen-{version}-files.json').read_text(encoding='utf-8-sig'))
    upgrade_reference=json.loads((ROOT/'tests/Fixtures/installer-upgrade-reference.json').read_text())
    current_paths={f['path'][8:] for f in manifest['files']}
    assert set(upgrade_reference['ownedPaths']) <= current_paths
    source=(ROOT/'packaging/functions.nsh').read_text(encoding='utf-8-sig')
    approved=set(re.findall(r'\$0 != "(0\.3\.\d+)"',source))
    assert approved==set(upgrade_reference['supportedVersions'])
    def owned_upgrade(previous, moved=False, locked=None):
        v=VM(inst);target=v.v['$INSTDIR'];old=r'D:\Old\XScreen' if moved else target
        v.reg(old);v.registry[('HKCU',r'Software\XScreen-test-uninstall','DisplayVersion')]=previous
        for f in manifest['files']:v.addfile(old+'\\'+f['path'][8:].replace('/','\\'))
        v.addfile(old+r'\Uninstall XScreen.exe');v.addfile(old+r'\uninstallerIcon.ico')
        retained=[old+r'\runtime-data\log.json',old+r'\personal.txt',r'C:\User\AppData\Local\XScreen\hotkeys.json']
        for p in retained:v.addfile(p,'keep')
        v.links[key(r'C:\User\Desktop\XScreen.lnk')]=old+r'\XScreen.exe'
        v.macro('customInit');v.macro('customCheckAppRunning')
        if locked:
            v.locked.add(key(old+'\\'+locked));stopped(lambda:v.call('XScreenRemovePreviousVersion'))
            assert v.registry and v.exitcode==2
        else:
            v.call('XScreenRemovePreviousVersion')
            assert v.v['$INSTDIR']==target and v.v['$R0']=='0' and not v.error
            assert len(v.files)==len(retained) and not v.links and v.registry
            v.macro('customInstall');assert key(r'C:\User\Desktop\XScreen.lnk') in v.links
        assert all(v.files.get(key(p))=='keep' for p in retained)
    for previous in upgrade_reference['supportedVersions']:
        case('owned-file upgrade bypasses broken legacy uninstaller '+previous,lambda p=previous:owned_upgrade(p))
        case('directory-changing owned-file upgrade '+previous,lambda p=previous:owned_upgrade(p,True))
    case('upgrade aborts on locked payload and retains registration',lambda:owned_upgrade('0.3.30',locked='XScreen.Core.dll'))
    case('upgrade aborts on locked old uninstaller and retains registration',lambda:owned_upgrade('0.3.30',locked='Uninstall XScreen.exe'))
    def unknown_upgrade():
        v=VM(inst);v.reg(v.v['$INSTDIR']);v.registry[('HKCU',r'Software\XScreen-test-uninstall','DisplayVersion')]='9.9.9'
        stopped(lambda:v.call('XScreenRemovePreviousVersion'));assert not v.operations and v.registry
    case('unknown old version is rejected before mutation',unknown_upgrade)
    def fresh_upgrade():
        v=VM(inst);v.call('XScreenRemovePreviousVersion');assert not v.operations and v.v['$R0']=='0'
    case('fresh install skips previous-file removal',fresh_upgrade)
    def removal(locked=False, unrelated=False):
        v=VM(uninst); v.reg(v.v['$INSTDIR'])
        for item in manifest['files']: v.addfile(v.v['$INSTDIR']+'\\'+item['path'][8:].replace('/','\\'))
        v.addfile(v.v['$INSTDIR']+r'\uninstallerIcon.ico'); v.addfile(v.v['$INSTDIR']+r'\Uninstall XScreen.exe')
        retained=[v.v['$INSTDIR']+r'\runtime-data\log.json',v.v['$INSTDIR']+r'\personal.txt',r'C:\User\AppData\Local\XScreen\hotkeys.json']
        for p in retained: v.addfile(p,'keep')
        for p in (r'C:\User\Desktop\XScreen.lnk',r'C:\User\StartMenu\XScreen\XScreen.lnk'):
            v.links[key(p)] = r'D:\Other.exe' if unrelated else v.v['$INSTDIR']+r'\XScreen.exe'
        if locked:
            v.locked.add(key(v.v['$INSTDIR']+r'\XScreen.Core.dll'))
            stopped(lambda:v.macro('customRemoveFiles')); assert v.exitcode==2 and v.registry
            assert key(v.v['$INSTDIR']+r'\Uninstall XScreen.exe') in v.files
        else:
            v.macro('customRemoveFiles')
            assert all(v.files.get(key(p))=='keep' for p in retained)
            assert len(v.files)==len(retained)
            assert len(v.links)==(2 if unrelated else 0)
        assert all('runtime-data' not in p for op,p in v.operations)
    case('uninstall removes owned files/icon/links and preserves data',lambda:removal())
    def reinstall_with_retained_runtime_data():
        u=VM(uninst); u.reg(u.v['$INSTDIR'])
        for item in manifest['files']: u.addfile(u.v['$INSTDIR']+'\\'+item['path'][8:].replace('/','\\'))
        u.addfile(u.v['$INSTDIR']+r'\runtime-data\app.log','keep')
        u.macro('customRemoveFiles')
        i=VM(inst); i.v['$INSTDIR']=u.v['$INSTDIR']
        i.files,i.dirs,i.links=dict(u.files),dict(u.dirs),dict(u.links)
        i.call('XScreenValidateDirectory')
        assert i.files.get(key(u.v['$INSTDIR']+r'\runtime-data\app.log'))=='keep'
    case('reinstall accepts directory holding only retained runtime-data',reinstall_with_retained_runtime_data)
    case('uninstall preserves unrelated same-name shortcuts',lambda:removal(unrelated=True))
    case('locked payload stops uninstall before registry/shortcut removal',lambda:removal(locked=True))
    def repeated_removal():
        v=VM(uninst); v.reg(v.v['$INSTDIR'])
        v.macro('customRemoveFiles'); v.macro('customRemoveFiles')
        assert v.exitcode==0 and v.registry
    case('retry removal tolerates already missing payload files',repeated_removal)
    def moved_upgrade():
        v=VM(inst); old=r'D:\Old\XScreen'; v.reg(old)
        v.links[key(r'C:\User\Desktop\XScreen.lnk')]=old+r'\XScreen.exe'
        v.macro('customInit'); assert v.v['$DesktopChoice']=='1'
        v.macro('customCheckAppRunning')
        # Run the new uninstall hooks against the old path using the same fake OS.
        oldvm=VM(uninst); oldvm.reg(old); oldvm.v['$INSTDIR']=old
        if 'XScreenCaptureUninstallOrigin' in uninst.macros: oldvm.macro('XScreenCaptureUninstallOrigin')
        oldvm.links=copy.deepcopy(v.links); oldvm.macro('customRemoveFiles')
        v.links=oldvm.links; v.macro('customInstall')
        assert v.links[key(r'C:\User\Desktop\XScreen.lnk')]==r'D:\Apps\XScreen\XScreen.exe'
    case('directory-changing upgrade retains choice and retargets links',moved_upgrade)
    # Structural checks supplement execution at native/template boundaries.
    no_start=(ROOT/'packaging/no-start.nsh').read_text(encoding='utf-8-sig')
    assert not re.search(r'Exec|ExecShell|ExecWait',no_start)
    results.append({'name':'force-run macro has no executable launch instruction','passed':True})
    report.parent.mkdir(parents=True,exist_ok=True)
    failures=sum(not r['passed'] for r in results)
    report.write_text(json.dumps({'cases':len(results),'failures':failures,'mode':'NSIS source VM, mocked OS boundaries',
        'installerExecutions':0,'realRegistryWrites':0,'realMonitorReads':0,'realMonitorWrites':0,'results':results},ensure_ascii=False,indent=2),encoding='utf-8')
    print(f'Installer behavior regression: {len(results)} cases, {failures} failures; installer executions 0; monitor reads/writes 0/0')
    if failures: raise SystemExit(1)

if __name__=='__main__':
    parser=argparse.ArgumentParser();parser.add_argument('--report',type=Path,required=True)
    args=parser.parse_args()
    if args.report.exists(): raise RuntimeError('Use a fresh report path')
    main(args.report)
