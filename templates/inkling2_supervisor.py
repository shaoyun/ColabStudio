"""ColabStudio-owned supervisor for Inkling-2-Mini (Strata SQ-20/SQ-15 + DFlash2 & Unsloth GGUF+DSpark)."""
import fcntl
import hashlib
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.request

from studio_progress import ProgressReporter, download_tqdm

ROOT = pathlib.Path(__file__).resolve().parent
CFG = json.loads((ROOT / 'deployment.json').read_text(encoding='utf-8')) if (ROOT / 'deployment.json').exists() else {}
LOCK = json.loads((ROOT / 'lock.json').read_text(encoding='utf-8')) if (ROOT / 'lock.json').exists() else {}
STATE = {
    'owner': CFG.get('id', ''),
    'binding': CFG.get('binding', ''),
    'version': LOCK.get('version', ''),
    'service_type': 'inkling2',
    'stage': 'installing',
    'message': 'Preparing Inkling-2-Mini environment',
    'busy': True,
}
MUTEX = threading.RLock()
PROCS = {}
CANCEL = threading.Event()
DRAIN = ROOT / 'draining'
DEPLOYING = True
PROGRESS = ProgressReporter(ROOT)
TUNNEL_LOG_POS = 0
MODELS_ROOT = pathlib.Path('/content/models')
STRATA_RUNTIME_ROOT = pathlib.Path('/content/strata_runtime')


def update(**kw):
    with MUTEX:
        STATE.update(kw)


_SECRET_QUERY_RE = re.compile(r'([?&](?:api_key|token|key)=)[^&\s#]+', re.I)
_TOYBOX_TOKEN_RE = re.compile(r'\bsk-toybox-[A-Za-z0-9_-]+\b')
_RESTART_BACKOFF = {}


def redact_text(val):
    s = _TOYBOX_TOKEN_RE.sub('[REDACTED]', str(val or ''))
    return _SECRET_QUERY_RE.sub(r'\1[REDACTED]', s)


def atomic(path, value):
    tmp = path.with_name(f'.{path.name}.{os.getpid()}.{threading.get_ident()}.tmp')
    tmp.write_text(json.dumps(value), encoding='utf-8')
    tmp.replace(path)


def _kill_proc_or_group(pid, sig):
    import signal
    try:
        if os.getpgid(pid) == pid and pid != os.getpgid(0):
            os.killpg(pid, sig)
            return
    except OSError:
        pass
    os.kill(pid, sig)


def download_file_atomic(url, dst, expected_sha256=None, timeout=120, executable=False):
    dst = pathlib.Path(dst)
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(f'.{dst.name}.{os.getpid()}.{threading.get_ident()}.tmp')
    h = hashlib.sha256()
    req = urllib.request.Request(url, headers={'User-Agent': 'ColabStudio/1.0'})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp, tmp.open('wb') as fd:
            while True:
                chunk = resp.read(1024 * 1024)
                if not chunk:
                    break
                fd.write(chunk)
                h.update(chunk)
        if expected_sha256 and h.hexdigest() != expected_sha256:
            raise RuntimeError(f'Checksum mismatch: {dst.name}')
        if executable:
            tmp.chmod(0o700)
        tmp.replace(dst)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise


def _reset_restart_backoff(name):
    _RESTART_BACKOFF[name] = {'count': 0, 'next_at': 0.0, 'started_at': time.monotonic()}


def _should_restart_dead(name, proc):
    if not proc or proc.poll() is None:
        return False
    now = time.monotonic()
    info = _RESTART_BACKOFF.setdefault(name, {'count': 0, 'next_at': 0.0, 'started_at': now})
    if info.get('started_at') and now - info['started_at'] > 60:
        info['count'] = 0
    if now < info.get('next_at', 0.0):
        return False
    delays = (5, 10, 20, 40, 60)
    delay = delays[min(info['count'], len(delays) - 1)]
    info['count'] += 1
    info['next_at'] = now + delay
    info['started_at'] = now
    return True


def digest(path, kind='sha256', reporter=None, cancel_event=None):
    h = hashlib.new(kind)
    total = 0
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(4 * 1024 * 1024), b''):
            if cancel_event is not None and cancel_event.is_set():
                raise RuntimeError('Cancelled during checksum verification')
            h.update(chunk)
            total += len(chunk)
            if reporter is not None:
                reporter.advance(total)
    return h.hexdigest()


def safe_extract_tar(tar_path, dest_dir):
    import tarfile
    dest = pathlib.Path(dest_dir).resolve()
    dest.mkdir(parents=True, exist_ok=True)
    with tarfile.open(str(tar_path), 'r:gz') as tf:
        members = tf.getmembers()
        for member in members:
            target = (dest / member.name).resolve()
            if target != dest and not str(target).startswith(str(dest) + os.sep):
                raise RuntimeError(f'Unsafe tar member path: {member.name}')
        try:
            tf.extractall(path=str(dest), members=members, filter='data')
        except TypeError:
            safe_members = [m for m in members if not (m.issym() or m.islnk() or m.isdev())]
            tf.extractall(path=str(dest), members=safe_members)


def process_signature(pid):
    try:
        stat = pathlib.Path(f'/proc/{pid}/stat').read_text().rsplit(')', 1)[1].split()
        if stat[0] == 'Z':
            return None
        command = pathlib.Path(f'/proc/{pid}/cmdline').read_bytes().hex()
        return {'start': stat[19], 'command': command}
    except (OSError, IndexError):
        return None


class AdoptedProcess:
    def __init__(self, pid, signature):
        self.pid, self.signature = pid, signature

    def poll(self):
        return None if process_signature(self.pid) == self.signature else 0

    def terminate(self):
        if self.poll() is None:
            import signal
            _kill_proc_or_group(self.pid, signal.SIGTERM)


def persist_processes():
    with MUTEX:
        records = {}
        for name, proc in list(PROCS.items()):
            sig = process_signature(proc.pid)
            if sig:
                records[name] = {'pid': proc.pid, 'signature': sig}
        atomic(ROOT / 'processes.json', records)


def adopt_processes():
    path = ROOT / 'processes.json'
    if not path.exists():
        return
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
    except Exception:
        return
    with MUTEX:
        for name, entry in data.items():
            if name in {'installer', 'engine', 'gateway', 'tunnel'} and process_signature(entry['pid']) == entry['signature']:
                PROCS[name] = AdoptedProcess(entry['pid'], entry['signature'])


def fetch(url):
    with urllib.request.urlopen(url, timeout=8) as r:
        return json.load(r)


def run(args, cwd=None, env=None):
    if CANCEL.is_set():
        raise RuntimeError('Deployment cancelled for shutdown')
    p = subprocess.Popen(args, cwd=cwd, env=env)
    with MUTEX:
        PROCS['installer'] = p
    persist_processes()
    rc = p.wait()
    with MUTEX:
        PROCS.pop('installer', None)
    persist_processes()
    if rc:
        raise RuntimeError(f'Command failed (exit {rc})')
    if CANCEL.is_set():
        raise RuntimeError('Deployment cancelled for shutdown')


def stop_proc(name):
    with MUTEX:
        proc = PROCS.pop(name, None)
    if not proc or proc.poll() is not None:
        persist_processes()
        return
    import signal
    try:
        if isinstance(proc, subprocess.Popen):
            _kill_proc_or_group(proc.pid, signal.SIGTERM)
        else:
            proc.terminate()
    except OSError:
        pass
    for _ in range(20):
        if proc.poll() is not None:
            persist_processes()
            return
        time.sleep(0.5)
    try:
        if proc.poll() is None:
            _kill_proc_or_group(proc.pid, signal.SIGKILL)
        if isinstance(proc, subprocess.Popen):
            try:
                proc.wait(timeout=5)
            except Exception:
                pass
    except OSError:
        pass
    persist_processes()


def spawn(name, args, cwd=None, env=None):
    with MUTEX:
        old = PROCS.get(name)
        if old and old.poll() is None:
            return
        with open(ROOT / f'{name}.log', 'a') as log_fp:
            PROCS[name] = subprocess.Popen(
                args,
                cwd=cwd,
                env=env,
                stdout=log_fp,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        _reset_restart_backoff(name)
    persist_processes()


def wait_http(url, timeout_s=300, proc_name=None):
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        if CANCEL.is_set():
            raise RuntimeError('Deployment cancelled for shutdown')
        if proc_name:
            proc = PROCS.get(proc_name)
            if proc and proc.poll() is not None:
                raise RuntimeError(f'Process {proc_name} exited unexpectedly during startup')
        try:
            fetch(url)
            return
        except Exception:
            time.sleep(2)
    raise RuntimeError(f'Service readiness timed out: {url}')


def load_tunnel_config():
    cfg_path = ROOT / 'tunnel.json'
    if cfg_path.exists():
        try:
            cfg_path.chmod(0o600)
        except OSError:
            pass
        try:
            data = json.loads(cfg_path.read_text(encoding='utf-8'))
            if isinstance(data, dict) and data.get('mode') == 'named':
                url = str(data.get('url') or '').strip()
                token = str(data.get('token') or '').strip()
                if url and token:
                    return {'mode': 'named', 'url': url, 'token': token}
        except Exception:
            pass
    return {'mode': 'quick'}


def tunnel_signature(tcfg):
    if tcfg.get('mode') == 'named':
        raw = (tcfg.get('url', '') + '\n' + tcfg.get('token', '')).encode('utf-8')
        return 'named:' + hashlib.sha256(raw).hexdigest()
    return 'quick'


def tunnel_metrics_ready():
    try:
        with urllib.request.urlopen('http://127.0.0.1:20241/ready', timeout=2) as r:
            return getattr(r, 'status', 200) == 200
    except Exception:
        return False


def start_tunnel(force_restart=False):
    global TUNNEL_LOG_POS
    tcfg = load_tunnel_config()
    sig = tunnel_signature(tcfg)
    sig_file = ROOT / 'tunnel.sig'
    prev_sig = sig_file.read_text(encoding='utf-8').strip() if sig_file.exists() else None
    proc = PROCS.get('tunnel')
    running = bool(proc and proc.poll() is None)
    need_restart = bool(force_restart or (prev_sig is not None and prev_sig != sig) or (prev_sig is None and running and tcfg['mode'] == 'named'))
    tunnel_log = ROOT / 'tunnel.log'
    if need_restart:
        stop_proc('tunnel')
        tunnel_log.write_bytes(b'')
        TUNNEL_LOG_POS = 0
        update(url='', tunnel_mode=tcfg['mode'])
        running = False
    sig_file.write_text(sig, encoding='utf-8')
    update(tunnel_mode=tcfg['mode'])
    if not running:
        TUNNEL_LOG_POS = tunnel_log.stat().st_size if tunnel_log.exists() else 0
    if tcfg['mode'] == 'named':
        spawn('tunnel', [str(ROOT / 'cloudflared'), 'tunnel', '--no-autoupdate', '--metrics', '127.0.0.1:20241', 'run'], env=dict(os.environ, TUNNEL_TOKEN=tcfg['token']))
    else:
        spawn('tunnel', [str(ROOT / 'cloudflared'), 'tunnel', '--url', 'http://127.0.0.1:8190'])


def check_tunnel_url():
    tcfg = load_tunnel_config()
    update(tunnel_mode=tcfg['mode'])
    tunnel_log = ROOT / 'tunnel.log'
    tail = ''
    if tunnel_log.exists():
        size = tunnel_log.stat().st_size
        start = max(TUNNEL_LOG_POS, size - 16384)
        if start < size:
            with tunnel_log.open('rb') as f:
                f.seek(start)
                tail = f.read().decode('utf-8', 'replace')
    if tcfg['mode'] == 'named':
        sig_file = ROOT / 'tunnel.sig'
        sig_ok = sig_file.exists() and sig_file.read_text(encoding='utf-8').strip() == tunnel_signature(tcfg)
        proc = PROCS.get('tunnel')
        alive = bool(proc and proc.poll() is None)
        if sig_ok and alive and (tunnel_metrics_ready() or 'Registered tunnel connection' in tail):
            update(url=tcfg['url'])
        else:
            update(url='')
        return
    proc = PROCS.get('tunnel')
    alive = bool(proc and proc.poll() is None)
    if not alive:
        update(url='')
        return
    if tail:
        urls = re.findall(r'https://[a-z0-9-]+\.trycloudflare\.com', tail)
        if urls:
            update(url=urls[-1])


def compute_web_sig():
    h = hashlib.sha256()
    h.update(str(LOCK.get('version', '')).encode('utf-8'))
    for name in ('llm_gateway.py', 'toybox_auth.py'):
        p = ROOT / name
        h.update(b'\0' + name.encode('utf-8') + b'\0')
        if p.is_file():
            h.update(p.read_bytes())
    return h.hexdigest()


def ensure_cloudflared():
    cf = ROOT / 'cloudflared'
    expected = LOCK['cloudflared'].get('sha256')
    if cf.exists() and expected and digest(cf) == expected:
        return False
    if not expected:
        raise RuntimeError('cloudflared checksum missing')
    PROGRESS.set(phase='tunnel_setup')
    update(stage='installing', message='Downloading cloudflared')
    download_file_atomic(LOCK['cloudflared']['url'], cf, expected_sha256=expected, executable=True)
    return True


def ensure_python_hf_deps():
    chk = subprocess.run([sys.executable, '-c', 'import huggingface_hub, hf_xet, tqdm'], capture_output=True)
    if chk.returncode != 0:
        run([sys.executable, '-m', 'pip', 'install', '-q', '-U', 'huggingface_hub', 'hf-xet', 'tqdm'])


def detect_cuda_major():
    try:
        out = subprocess.check_output(['nvidia-smi'], text=True, stderr=subprocess.STDOUT, timeout=8)
        m = re.search(r'CUDA Version:\s*(\d+)\.', out)
        if m:
            return int(m.group(1))
    except Exception:
        pass
    try:
        import torch
        ver = str(getattr(torch.version, 'cuda', '') or '')
        if ver:
            return int(ver.split('.', 1)[0])
    except Exception:
        pass
    return 12


def _find_first_file(root_dir, target_names):
    targets = set(target_names) if isinstance(target_names, (list, tuple, set)) else {target_names}
    for r, _, files in os.walk(root_dir):
        for fn in files:
            if fn in targets:
                return pathlib.Path(r) / fn
    return None


def _collect_lib_dirs(*dirs):
    found = []
    for base in dirs:
        if not base or not os.path.isdir(base):
            continue
        for r, _, files in os.walk(base):
            if any('.so' in f for f in files):
                if r not in found:
                    found.append(r)
    return found


def build_strata_config(variant, ctx_len, exe_path, model_dir, lib_dirs=None, packs=None):
    variant = str(variant or 'sq20').lower()
    if variant not in {'sq20', 'sq15'}:
        variant = 'sq20'
    ctx = int(ctx_len or 65536)
    scfg = LOCK.get('strata') or {}
    pack_map = packs or scfg.get('packs') or {
        'sq20': {'file': 'Inkling-2-Mini-SQv2-20.strata', 'model_id': 'inkling-2-mini-sq-20'},
        'sq15': {'file': 'Inkling-2-Mini-SQ-15.strata', 'model_id': 'inkling-2-mini-sq-15'},
    }
    pinfo = pack_map[variant]
    mdir = pathlib.Path(model_dir)
    pack_path = mdir / pinfo['file']
    vision_file = (scfg.get('vision') or {}).get('file', 'Inkling-2-Mini-Vision-v2.strata')
    vision_path = mdir / vision_file
    model_id = pinfo.get('model_id') or f'inkling-2-mini-{variant}'
    args = [
        '--native', str(pack_path),
        '--max-context', str(ctx),
        '--vision', str(vision_path),
        '--vision-reader', 'auto',
    ]
    return {
        'arch': 'inkling2_loop',
        'exe': str(exe_path),
        'cwd': str(mdir),
        'tokenizer': str(mdir),
        'model_name': model_id,
        'host': '127.0.0.1',
        'port': 8090,
        'max_context': ctx,
        'drafting': 'dflash2',
        'draft_beam': 1,
        'draft_adapt': True,
        'api_key': 'none',
        'lib_dirs': list(lib_dirs or []),
        'args': args,
    }


def _download_and_extract_tar(url, expected_sha256, dest_dir):
    dest = pathlib.Path(dest_dir)
    marker = dest / '.archive.sha256'
    if marker.is_file() and marker.read_text(encoding='utf-8').strip() == expected_sha256:
        return False
    shutil.rmtree(dest, ignore_errors=True)
    dest.mkdir(parents=True, exist_ok=True)
    tar_path = dest.parent / (dest.name + '.tar.gz')
    download_file_atomic(url, tar_path, expected_sha256=expected_sha256, timeout=240)
    try:
        safe_extract_tar(tar_path, dest)
    finally:
        tar_path.unlink(missing_ok=True)
    marker.write_text(expected_sha256, encoding='utf-8')
    return True


def ensure_strata_binaries():
    base_dir = STRATA_RUNTIME_ROOT if os.path.exists('/content') else (ROOT / 'strata_runtime')
    ctrl_dir = base_dir / 'control'
    eng_dir = base_dir / 'engine'
    scfg = LOCK['strata']

    changed = _download_and_extract_tar(scfg['control']['url'], scfg['control']['sha256'], ctrl_dir)

    cuda_major = detect_cuda_major()
    candidates = [scfg['engine_cuda13'], scfg['engine_cuda12']] if cuda_major >= 13 else [scfg['engine_cuda12']]
    engine_exe = None
    last_err = None
    for spec in candidates:
        try:
            if _download_and_extract_tar(spec['url'], spec['sha256'], eng_dir):
                changed = True
            cand = _find_first_file(eng_dir, 'strata-inkling')
            if not cand:
                raise RuntimeError('strata-inkling binary missing in archive')
            cand.chmod(0o755)
            lib_dirs = _collect_lib_dirs(eng_dir, '/usr/lib64-nvidia', '/usr/local/nvidia/lib64', '/usr/local/cuda/lib64')
            test_env = os.environ.copy()
            if lib_dirs:
                prev_ld = test_env.get('LD_LIBRARY_PATH', '')
                test_env['LD_LIBRARY_PATH'] = ':'.join(lib_dirs + ([prev_ld] if prev_ld else []))
            res = subprocess.run([str(cand), '--version'], env=test_env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=15)
            if res.returncode != 0:
                raise RuntimeError(f'strata-inkling selfcheck failed: {res.stdout[:200]}')
            engine_exe = cand
            break
        except Exception as exc:
            last_err = exc
            shutil.rmtree(eng_dir, ignore_errors=True)
    if not engine_exe:
        raise RuntimeError(f'Unable to initialize strata-inkling: {last_err}')

    server_py = None
    for r, _, files in os.walk(ctrl_dir):
        if 'server.py' in files and pathlib.Path(r).name == 'serve':
            server_py = pathlib.Path(r) / 'server.py'
            break
    if not server_py:
        server_py = _find_first_file(ctrl_dir, 'server.py')
    if not server_py:
        raise RuntimeError('Strata serve/server.py missing in control archive')

    strata_py = None
    for r, _, files in os.walk(ctrl_dir):
        for fn in ('python3', 'python'):
            if fn in files:
                p = pathlib.Path(r) / fn
                if os.access(p, os.X_OK):
                    strata_py = p
                    break
        if strata_py:
            break
    if not strata_py:
        strata_py = pathlib.Path(sys.executable)
        chk = subprocess.run([str(strata_py), '-c', 'import jinja2, yaml, regex, psutil, requests, numpy, PIL'], capture_output=True)
        if chk.returncode != 0:
            run([str(strata_py), '-m', 'pip', 'install', '-q', 'jinja2', 'pyyaml', 'regex', 'psutil', 'requests', 'numpy', 'pillow'])

    lib_dirs = _collect_lib_dirs(eng_dir, '/usr/lib64-nvidia', '/usr/local/nvidia/lib64', '/usr/local/cuda/lib64')
    env = os.environ.copy()
    env['PYTHONPATH'] = str(server_py.parent.parent) + (':' + env['PYTHONPATH'] if env.get('PYTHONPATH') else '')
    env['HF_XET_HIGH_PERFORMANCE'] = '1'
    if lib_dirs:
        prev_ld = env.get('LD_LIBRARY_PATH', '')
        env['LD_LIBRARY_PATH'] = ':'.join(lib_dirs + ([prev_ld] if prev_ld else []))
    return engine_exe, strata_py, server_py, lib_dirs, env, changed


def deploy_strata(variant, ctx_len, installed_meta, already_installed):
    scfg = LOCK['strata']
    pinfo = scfg['packs'][variant]
    PROGRESS.set(phase='engine_setup')
    update(message='Installing Strata Inkling engine')
    ensure_python_hf_deps()
    engine_exe, strata_py, server_py, lib_dirs, env, strata_changed = ensure_strata_binaries()

    model_dir = MODELS_ROOT / 'inkling2-mini-strata'
    model_dir.mkdir(parents=True, exist_ok=True)

    from huggingface_hub import hf_hub_download
    from tqdm.auto import tqdm
    try:
        from download import aria2_hf_download
    except Exception:
        aria2_hf_download = None

    df_spec = scfg['dflash2']
    vis_spec = scfg['vision']
    downloads = [
        {
            'repo': scfg['repo'],
            'revision': scfg['revision'],
            'filename': pinfo['file'],
            'dest': model_dir / pinfo['file'],
            'size': pinfo['size'],
            'sha256': pinfo['sha256'],
        },
        {
            'repo': scfg['repo'],
            'revision': scfg['revision'],
            'filename': vis_spec['file'],
            'dest': model_dir / vis_spec['file'],
            'size': vis_spec['size'],
            'sha256': vis_spec['sha256'],
        },
        {
            'repo': df_spec['repo'],
            'revision': df_spec['revision'],
            'filename': df_spec['file'],
            'dest': model_dir / df_spec.get('dest_name', 'dflash2.safetensors'),
            'size': df_spec['size'],
            'sha256': df_spec['sha256'],
        },
    ]
    reporter = ProgressReporter(ROOT, len(downloads), sum(d['size'] for d in downloads))
    completed = 0
    update(message=f'Downloading Inkling-2-Mini Strata ({variant.upper()})')
    for idx, item in enumerate(downloads, 1):
        if CANCEL.is_set():
            raise RuntimeError('Cancelled during download')
        dst = item['dest']
        dst.parent.mkdir(parents=True, exist_ok=True)
        reporter.begin_file(idx, dst.name, item['size'], completed)
        print('MODEL', idx, len(downloads), dst.name, flush=True)
        if not (dst.is_file() and dst.stat().st_size == item['size']):
            ok_fast = bool(aria2_hf_download and aria2_hf_download(item['repo'], item['filename'], item['revision'], dst, expected_size=item['size'], reporter=reporter, cancel_event=CANCEL))
            if not ok_fast:
                downloaded = hf_hub_download(
                    repo_id=item['repo'],
                    filename=item['filename'],
                    revision=item['revision'],
                    local_dir=str(model_dir),
                    tqdm_class=download_tqdm(tqdm, reporter, cancel_event=CANCEL),
                )
                real_src = pathlib.Path(os.path.realpath(downloaded))
                if real_src != dst.resolve():
                    shutil.copy2(str(real_src), str(dst))
                    src_path = pathlib.Path(downloaded)
                    if src_path != dst and src_path.parent == model_dir and (src_path.is_file() or src_path.is_symlink()):
                        src_path.unlink(missing_ok=True)
        if not dst.is_file() or dst.stat().st_size != item['size']:
            dst.unlink(missing_ok=True)
            raise RuntimeError(f'Model size mismatch: {dst.name}')
        reporter.set(phase='verifying', currentBytes=0, speedBytes=0, etaSeconds=None)
        if digest(dst, reporter=reporter, cancel_event=CANCEL) != item['sha256']:
            dst.unlink(missing_ok=True)
            raise RuntimeError(f'Model checksum mismatch: {dst.name}')
        completed += item['size']
        reporter.set(currentBytes=item['size'], completedBytes=completed, verifiedFiles=idx, speedBytes=0, etaSeconds=None)

    for tok_file in scfg.get('tokenizer_files') or []:
        tok_dst = model_dir / tok_file
        if not tok_dst.is_file():
            hf_hub_download(
                repo_id=scfg['repo'],
                filename=tok_file,
                revision=scfg['revision'],
                local_dir=str(model_dir),
            )

    reporter.set(phase='download_complete', speedBytes=0, etaSeconds=None)
    PROGRESS.value.update(reporter.value)

    tunnel_changed = ensure_cloudflared()
    strata_cfg = build_strata_config(variant, ctx_len, engine_exe, model_dir, lib_dirs=lib_dirs, packs=scfg['packs'])
    cfg_path = ROOT / 'strata-inkling2.json'
    cfg_changed = True
    if cfg_path.is_file():
        try:
            cfg_changed = json.loads(cfg_path.read_text(encoding='utf-8')) != strata_cfg
        except Exception:
            cfg_changed = True
    atomic(cfg_path, strata_cfg)

    cmd = [
        str(strata_py), str(server_py),
        '--engine', 'strata',
        '--config', str(cfg_path),
        '--host', '127.0.0.1',
        '--port', '8090',
        '--no-api-key',
    ]
    engine_changed = (
        strata_changed
        or cfg_changed
        or installed_meta.get('version') != LOCK.get('version')
        or installed_meta.get('variant') != variant
        or installed_meta.get('context_length') != ctx_len
    )
    if already_installed and engine_changed:
        stop_proc('engine')

    atomic(ROOT / 'engine_cmd.json', {
        'cmd': cmd,
        'variant': variant,
        'context_length': ctx_len,
        'cwd': str(model_dir),
        'ld_library_path': env.get('LD_LIBRARY_PATH', ''),
        'pythonpath': env.get('PYTHONPATH', ''),
    })
    PROGRESS.set(phase='starting_engine')
    update(stage='starting', message=f'Starting Strata Inkling-2-Mini ({variant.upper()})')
    existing = PROCS.get('engine')
    if not (existing and existing.poll() is None):
        spawn('engine', cmd, cwd=model_dir, env=env)
    wait_http('http://127.0.0.1:8090/v1/models', timeout_s=300, proc_name='engine')
    return env, tunnel_changed


def build_llama_ld_env(install_dir):
    env = os.environ.copy()
    ld_dirs = []
    if os.path.isdir(install_dir):
        for r, _, files in os.walk(install_dir):
            if any(f == 'llama-server' or '.so' in f for f in files):
                if r not in ld_dirs:
                    ld_dirs.append(r)
    try:
        import site
        site_roots = list(site.getsitepackages()) + [site.getusersitepackages()]
    except Exception:
        site_roots = []
    try:
        import torch
        site_roots.append(os.path.dirname(os.path.dirname(torch.__file__)))
    except Exception:
        pass
    for sp in site_roots:
        nv_root = os.path.join(sp, 'nvidia')
        if os.path.isdir(nv_root):
            for sub in os.listdir(nv_root):
                lib_d = os.path.join(nv_root, sub, 'lib')
                if os.path.isdir(lib_d) and lib_d not in ld_dirs:
                    ld_dirs.append(lib_d)
    for sys_lib in ('/usr/lib64-nvidia', '/usr/local/nvidia/lib64', '/usr/local/cuda/lib64', '/usr/lib/x86_64-linux-gnu'):
        if os.path.isdir(sys_lib) and sys_lib not in ld_dirs:
            ld_dirs.append(sys_lib)
    prev_ld = env.get('LD_LIBRARY_PATH', '')
    if prev_ld:
        ld_dirs.append(prev_ld)
    env['LD_LIBRARY_PATH'] = ':'.join(ld_dirs)
    env['HF_XET_HIGH_PERFORMANCE'] = '1'
    return env


def ensure_llama_server_binary():
    install_dir = '/content/llama_cpp_cuda' if os.path.exists('/content') else str(ROOT / 'llama_cpp_cuda')
    os.makedirs(install_dir, exist_ok=True)

    def _find_bin():
        for r, _, files in os.walk(install_dir):
            if 'llama-server' in files:
                cand = os.path.join(r, 'llama-server')
                try:
                    os.chmod(cand, 0o755)
                except OSError:
                    pass
                return cand
        return None

    def _has_cudart12():
        for _, _, files in os.walk(install_dir):
            if any(f.startswith('libcudart.so.12') or f.startswith('libcublas.so.12') for f in files):
                return True
        return False

    def _verify(bin_p, env):
        try:
            p1 = subprocess.run([bin_p, '--version'], env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=15)
            if p1.returncode != 0:
                return False
            p_help = subprocess.run([bin_p, '--help'], env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=15)
            if p_help.returncode != 0 or 'draft-dspark' not in (p_help.stdout or ''):
                return False
            p2 = subprocess.run([bin_p, '--list-devices'], env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=15)
            return p2.returncode == 0 and 'CUDA0' in (p2.stdout or '')
        except Exception:
            return False

    existing = _find_bin()
    if existing and _has_cudart12():
        env = build_llama_ld_env(install_dir)
        if _verify(existing, env):
            return existing, env

    shutil.rmtree(install_dir, ignore_errors=True)
    os.makedirs(install_dir, exist_ok=True)
    lcfg = LOCK.get('llama_cpp') or {}
    cuda_prefix = lcfg.get('cuda_prefix', 'ubuntu-cuda-12.')
    fallback_tag = lcfg.get('fallback_tag', 'b12843')
    main_url = f'https://github.com/ggml-org/llama.cpp/releases/download/{fallback_tag}/llama-{fallback_tag}-bin-ubuntu-cuda-12.8-x64.tar.gz'
    cudart_url = f'https://github.com/ggml-org/llama.cpp/releases/download/{fallback_tag}/cudart-llama-{fallback_tag}-bin-ubuntu-cuda-12.8-x64.tar.gz'
    main_sha = None
    cudart_sha = None

    try:
        req = urllib.request.Request('https://api.github.com/repos/ggml-org/llama.cpp/releases?per_page=8', headers={'Accept': 'application/vnd.github+json', 'User-Agent': 'ColabStudio/1.0'})
        with urllib.request.urlopen(req, timeout=10) as resp:
            rels = json.loads(resp.read().decode('utf-8'))
        for rel in rels:
            tag = str(rel.get('tag_name') or '')
            if not tag.startswith('b'):
                continue
            found_m, found_m_sha, found_rt, found_rt_sha = None, None, None, None
            for asset in rel.get('assets') or []:
                aname = str(asset.get('name') or '')
                aurl = str(asset.get('browser_download_url') or '')
                adigest = str(asset.get('digest') or '')
                asha = adigest.split(':', 1)[1].lower() if adigest.startswith('sha256:') else None
                if not aurl or not aname.endswith('-x64.tar.gz'):
                    continue
                if aname.startswith('llama-') and cuda_prefix in aname:
                    found_m, found_m_sha = aurl, asha
                elif aname.startswith('cudart-llama-') and cuda_prefix in aname:
                    found_rt, found_rt_sha = aurl, asha
            if found_m and found_rt:
                main_url, main_sha = found_m, found_m_sha
                cudart_url, cudart_sha = found_rt, found_rt_sha
                break
    except Exception:
        pass

    tar_p = os.path.join(install_dir, 'llama_cuda_bin.tar.gz')
    try:
        download_file_atomic(main_url, tar_p, expected_sha256=main_sha, timeout=240)
        safe_extract_tar(tar_p, install_dir)
    finally:
        pathlib.Path(tar_p).unlink(missing_ok=True)
    if cudart_url:
        rt_p = os.path.join(install_dir, 'llama_cudart.tar.gz')
        try:
            download_file_atomic(cudart_url, rt_p, expected_sha256=cudart_sha, timeout=240)
            safe_extract_tar(rt_p, install_dir)
        finally:
            pathlib.Path(rt_p).unlink(missing_ok=True)

    bin_p = _find_bin()
    if not bin_p:
        raise RuntimeError('llama-server binary not found after extraction')
    env = build_llama_ld_env(install_dir)
    if not _verify(bin_p, env):
        raise RuntimeError('llama-server CUDA self-check failed')
    return bin_p, env


def plan_gguf_attempts(ctx_len, cur_free_gb, weights_gb=18.0, has_dspark=True):
    ctx_len = int(ctx_len or 65536)
    cur_free_gb = float(cur_free_gb or 22.0)
    weights_gb = float(weights_gb or 18.0)

    q8_kv_gb = (ctx_len / 262144.0) * 6.5
    q4_kv_gb = (ctx_len / 262144.0) * 3.4

    if cur_free_gb >= weights_gb + 1.5 + q8_kv_gb:
        primary_kv = 'q8_0'
        primary_kv_gb = q8_kv_gb
    else:
        primary_kv = 'q4_0'
        primary_kv_gb = q4_kv_gb

    if cur_free_gb >= weights_gb + 1.2 + primary_kv_gb:
        primary_ngl = 999
    else:
        avail = max(4.0, cur_free_gb - primary_kv_gb - 2.4)
        layer_unit = max(0.20, weights_gb / 48.0)
        primary_ngl = max(8, min(48, int(avail / layer_unit)))

    primary_dspark = bool(has_dspark and primary_ngl == 999 and (cur_free_gb >= weights_gb + 2.2 + primary_kv_gb))
    attempts = [(primary_kv, primary_ngl, primary_dspark)]

    if has_dspark and not primary_dspark and (cur_free_gb >= weights_gb + 2.2 + q4_kv_gb):
        attempts.insert(0, ('q4_0', 999, True))

    if primary_ngl == 999:
        if primary_dspark:
            attempts.append((primary_kv, 999, False))
        fallback_ngl = max(12, min(48, int(max(4.0, cur_free_gb - q4_kv_gb - 2.4) / max(0.20, weights_gb / 48.0))))
        attempts.append(('q4_0', fallback_ngl, False))
    elif primary_kv != 'q4_0':
        attempts.append(('q4_0', primary_ngl, False))

    dedup = []
    for item in attempts:
        if item not in dedup:
            dedup.append(item)
    return dedup


def build_llama_server_cmd(bin_path, gguf_path, mmproj_path, dspark_path, ctx_len, kv_type, ngl, use_dspark, port=8090):
    cmd = [
        str(bin_path),
        '-m', str(gguf_path),
        '--fit', 'off',
        '--host', '127.0.0.1',
        '--port', str(port),
        '-c', str(int(ctx_len)),
        '--kv-unified',
        '--parallel', '1',
        '--flash-attn', 'on',
        '--cache-reuse', '256',
        '--cache-type-k', str(kv_type),
        '--cache-type-v', str(kv_type),
        '-b', '2048',
        '-ub', '1024',
        '--backend-sampling',
        '--jinja',
        '-ngl', str(int(ngl)),
    ]
    if use_dspark and dspark_path:
        cmd.extend([
            '--model-draft', str(dspark_path),
            '-ngld', '999',
            '--spec-type', 'ngram-mod,draft-dspark',
            '--spec-ngram-mod-n-match', '12',
            '--spec-ngram-mod-n-min', '8',
            '--spec-ngram-mod-n-max', '16',
            '--cache-type-k-draft', str(kv_type),
            '--cache-type-v-draft', str(kv_type),
        ])
    else:
        cmd.extend([
            '--spec-type', 'ngram-mod',
            '--spec-ngram-mod-n-match', '12',
            '--spec-ngram-mod-n-min', '8',
            '--spec-ngram-mod-n-max', '16',
        ])
    if mmproj_path:
        cmd.extend(['--mmproj', str(mmproj_path), '--image-min-tokens', '1024'])
    return cmd


def deploy_gguf(ctx_len, installed_meta, already_installed):
    gcfg = LOCK['gguf']
    PROGRESS.set(phase='engine_setup')
    update(message='Installing llama.cpp CUDA 12 engine for Inkling-2-Mini')
    ensure_python_hf_deps()
    bin_path, env = ensure_llama_server_binary()

    model_dir = MODELS_ROOT / 'inkling2-mini-gguf'
    model_dir.mkdir(parents=True, exist_ok=True)

    from huggingface_hub import hf_hub_download
    from tqdm.auto import tqdm
    try:
        from download import aria2_hf_download
    except Exception:
        aria2_hf_download = None

    files = gcfg['files']
    reporter = ProgressReporter(ROOT, len(files), sum(f['size'] for f in files))
    completed = 0
    update(message='Downloading Inkling-2-Mini GGUF + DSpark weights')
    for idx, f in enumerate(files, 1):
        if CANCEL.is_set():
            raise RuntimeError('Cancelled during download')
        dst = model_dir / f['file']
        dst.parent.mkdir(parents=True, exist_ok=True)
        reporter.begin_file(idx, dst.name, f['size'], completed)
        print('MODEL', idx, len(files), dst.name, flush=True)
        if not (dst.is_file() and dst.stat().st_size == f['size']):
            ok_fast = bool(aria2_hf_download and aria2_hf_download(f.get('repo', gcfg['repo']), f['file'], f.get('revision', gcfg['revision']), dst, expected_size=f['size'], reporter=reporter, cancel_event=CANCEL))
            if not ok_fast:
                hf_hub_download(
                    repo_id=f.get('repo', gcfg['repo']),
                    filename=f['file'],
                    revision=f.get('revision', gcfg['revision']),
                    local_dir=str(model_dir),
                    tqdm_class=download_tqdm(tqdm, reporter, cancel_event=CANCEL),
                )
        if not dst.is_file() or dst.stat().st_size != f['size']:
            dst.unlink(missing_ok=True)
            raise RuntimeError(f'Model size mismatch: {f["file"]}')
        reporter.set(phase='verifying', currentBytes=0, speedBytes=0, etaSeconds=None)
        if digest(dst, reporter=reporter, cancel_event=CANCEL) != f['sha256']:
            dst.unlink(missing_ok=True)
            raise RuntimeError(f'Model checksum mismatch: {f["file"]}')
        completed += f['size']
        reporter.set(currentBytes=f['size'], completedBytes=completed, verifiedFiles=idx, speedBytes=0, etaSeconds=None)
    reporter.set(phase='download_complete', speedBytes=0, etaSeconds=None)
    PROGRESS.value.update(reporter.value)

    tunnel_changed = ensure_cloudflared()
    main_file = next((item['file'] for item in files if 'dspark' not in item['file'].lower() and 'mmproj' not in item['file'].lower()), 'Inkling-2-Mini-UD-Q4_K_XL.gguf')
    mmproj_file = next((item['file'] for item in files if 'mmproj' in item['file'].lower()), 'mmproj-F16.gguf')
    dspark_file = next((item['file'] for item in files if 'dspark' in item['file'].lower()), 'dspark-Inkling-2-Mini-Q8_0.gguf')
    gguf_path = model_dir / main_file
    mmproj_path = model_dir / mmproj_file
    dspark_path = model_dir / dspark_file

    engine_changed = (
        installed_meta.get('version') != LOCK.get('version')
        or installed_meta.get('variant') != 'gguf'
        or installed_meta.get('context_length') != ctx_len
    )
    if already_installed and engine_changed:
        stop_proc('engine')

    free_gb = float(subprocess.check_output(
        [sys.executable, '-c', 'import torch; print(torch.cuda.mem_get_info("cuda")[0]/(1024**3))'],
        text=True,
    ).strip())
    weights_gb = sum(p.stat().st_size for p in (gguf_path, mmproj_path, dspark_path) if p.is_file()) / (1024 ** 3)
    attempts = plan_gguf_attempts(ctx_len, free_gb, weights_gb=weights_gb, has_dspark=dspark_path.is_file())

    PROGRESS.set(phase='starting_engine')
    update(stage='starting', message='Loading Inkling-2-Mini GGUF into GPU')

    existing = PROCS.get('engine')
    if not (existing and existing.poll() is None):
        ready = False
        for kv_type, ngl, use_dspark in attempts:
            cmd = build_llama_server_cmd(bin_path, gguf_path, mmproj_path, dspark_path, ctx_len, kv_type, ngl, use_dspark, port=8090)
            atomic(ROOT / 'engine_cmd.json', {
                'cmd': cmd,
                'variant': 'gguf',
                'context_length': ctx_len,
                'cwd': str(model_dir),
                'ld_library_path': env.get('LD_LIBRARY_PATH', ''),
                'pythonpath': env.get('PYTHONPATH', ''),
            })
            spawn('engine', cmd, cwd=model_dir, env=env)
            try:
                wait_http('http://127.0.0.1:8090/health', timeout_s=240, proc_name='engine')
                ready = True
                break
            except Exception:
                stop_proc('engine')
        if not ready:
            raise RuntimeError('Failed to start llama-server for Inkling-2-Mini GGUF')
    else:
        wait_http('http://127.0.0.1:8090/health', timeout_s=240, proc_name='engine')

    return env, tunnel_changed


def deploy():
    global DEPLOYING
    try:
        variant = str(CFG.get('variant') or 'sq20').lower()
        if variant not in {'sq20', 'sq15', 'gguf'}:
            raise RuntimeError(f'Unsupported variant: {variant}')
        ctx_len = int(CFG.get('context_length') or 65536)

        PROGRESS.set(phase='preparing')
        previous = PROCS.get('installer')
        while previous and previous.poll() is None:
            if CANCEL.is_set():
                raise RuntimeError('Cancelled while recovering installer')
            time.sleep(2)

        installed_file = ROOT / 'installed.json'
        already_installed = installed_file.exists()
        installed_meta = {}
        if already_installed:
            try:
                installed_meta = json.loads(installed_file.read_text(encoding='utf-8'))
            except Exception:
                installed_meta = {}

        if not already_installed or installed_meta.get('variant') != variant:
            if already_installed:
                stop_proc('engine')
            if variant in {'sq20', 'sq15'}:
                pinfo = LOCK['strata']['packs'][variant]
                min_vram = float(pinfo['min_vram_gib'])
                min_disk = int(pinfo['min_disk_gib'])
            else:
                min_vram = 10.0
                min_disk = int(LOCK['gguf']['min_disk_gib'])
            check_code = (
                f"import torch,shutil; assert torch.cuda.is_available(),'GPU missing'; "
                f"assert torch.cuda.get_device_capability(0)>=(8,0),'Unsupported GPU'; "
                f"free_gb=torch.cuda.mem_get_info('cuda')[0]/(1024**3); assert free_gb>={min_vram},f'Insufficient VRAM ({{free_gb:.1f}} GB)'; "
                f"assert shutil.disk_usage('/content').free>={min_disk}*2**30,'Need {min_disk} GiB free disk'"
            )
            run([sys.executable, '-c', check_code])

        if variant == 'gguf':
            env, tunnel_changed = deploy_gguf(ctx_len, installed_meta, already_installed)
        else:
            env, tunnel_changed = deploy_strata(variant, ctx_len, installed_meta, already_installed)

        PROGRESS.set(phase='starting_web')
        web_sig_file = ROOT / 'web.sig'
        prev_web_sig = web_sig_file.read_text(encoding='utf-8').strip() if web_sig_file.exists() else None
        web_sig = compute_web_sig()
        if already_installed and (installed_meta.get('version') != LOCK.get('version') or prev_web_sig != web_sig):
            stop_proc('gateway')
        web_sig_file.write_text(web_sig, encoding='utf-8')
        spawn('gateway', [sys.executable, str(ROOT / 'llm_gateway.py')], cwd=ROOT, env=dict(env, COLABSTUDIO_UPSTREAM_PORT='8090', COLABSTUDIO_GATEWAY_PORT='8190'))
        wait_http('http://127.0.0.1:8190/_studio/status', timeout_s=60, proc_name='gateway')

        atomic(installed_file, {'version': LOCK.get('version', ''), 'service_type': 'inkling2', 'variant': variant, 'context_length': ctx_len})
        start_tunnel(force_restart=tunnel_changed)
        PROGRESS.set(phase='ready')
        update(stage='online', message=f'Inkling-2-Mini ({variant.upper()}) service is ready')
    except Exception as exc:
        PROGRESS.set(phase='error')
        print('Deployment failed:', type(exc).__name__, redact_text(str(exc))[:300], flush=True)
        update(stage='failed', message='Deployment failed; inspect deployment log')
    finally:
        DEPLOYING = False


def is_busy():
    st = fetch('http://127.0.0.1:8190/_studio/status')
    if not isinstance(st, dict) or not st.get('ok'):
        raise RuntimeError('Gateway status invalid')
    if not st.get('upstream_healthy'):
        raise RuntimeError('Upstream engine health check failed')
    return int(st.get('active_requests') or 0) > 0


def run_supervisor_loop(poll_interval=5.0, max_iterations=None):
    adopt_processes()
    threading.Thread(target=deploy, daemon=True).start()
    last_command = ''
    stop_requested = False
    try:
        initial_cmd = json.loads((ROOT / 'command.json').read_text(encoding='utf-8')) if (ROOT / 'command.json').exists() else {}
        if initial_cmd.get('action') == 'stop_supervisor':
            last_command = initial_cmd.get('nonce', '')
    except Exception:
        pass

    iterations = 0
    while max_iterations is None or iterations < max_iterations:
        iterations += 1
        try:
            command_file = ROOT / 'command.json'
            cmd = json.loads(command_file.read_text(encoding='utf-8')) if command_file.exists() else {}
            if cmd.get('nonce') != last_command:
                last_command = cmd.get('nonce')
                action = cmd.get('action')
                if action == 'drain':
                    DRAIN.touch()
                    if DEPLOYING:
                        CANCEL.set()
                        p = PROCS.get('installer')
                        if p and p.poll() is None:
                            p.terminate()
                elif action == 'resume':
                    if CANCEL.is_set():
                        raise RuntimeError('Cancelled deployment cannot resume automatically')
                    DRAIN.unlink(missing_ok=True)
                    (ROOT / 'frozen').unlink(missing_ok=True)
                elif action == 'stop_supervisor':
                    if DEPLOYING:
                        CANCEL.set()
                        p = PROCS.get('installer')
                        if p and p.poll() is None:
                            p.terminate()
                        stop_requested = True
                    else:
                        return
                elif action == 'reload_tunnel':
                    if not DEPLOYING and not DRAIN.exists():
                        start_tunnel(force_restart=True)
                        check_tunnel_url()

            if not DEPLOYING:
                if stop_requested:
                    return
                if STATE['stage'] == 'failed':
                    if DRAIN.exists():
                        for k in ('engine', 'gateway'):
                            stop_proc(k)
                    with MUTEX:
                        busy = any(p.poll() is None for k, p in PROCS.items() if k in {'engine', 'gateway'})
                    update(busy=busy)
                else:
                    try:
                        busy = is_busy()
                        update(busy=busy, health=True)
                    except Exception:
                        busy = True
                        update(busy=True, health=False, message='Service health unknown; shutdown blocked')
                if DRAIN.exists() and not busy:
                    update(stage='draining', message='Drained and ready to release')
                elif not DRAIN.exists() and STATE['stage'] not in {'failed'} and not CANCEL.is_set():
                    if _should_restart_dead('engine', PROCS.get('engine')) and (ROOT / 'engine_cmd.json').exists():
                        ecfg = json.loads((ROOT / 'engine_cmd.json').read_text(encoding='utf-8'))
                        e_cwd = pathlib.Path(ecfg['cwd']) if ecfg.get('cwd') else ROOT
                        e_env = os.environ.copy()
                        e_env['HF_XET_HIGH_PERFORMANCE'] = '1'
                        if ecfg.get('ld_library_path'):
                            prev_ld = e_env.get('LD_LIBRARY_PATH', '')
                            e_env['LD_LIBRARY_PATH'] = ecfg['ld_library_path'] + (':' + prev_ld if prev_ld else '')
                        if ecfg.get('pythonpath'):
                            prev_py = e_env.get('PYTHONPATH', '')
                            e_env['PYTHONPATH'] = ecfg['pythonpath'] + (':' + prev_py if prev_py else '')
                        spawn('engine', ecfg['cmd'], cwd=e_cwd, env=e_env)
                    if _should_restart_dead('gateway', PROCS.get('gateway')):
                        gw_env = dict(os.environ, COLABSTUDIO_UPSTREAM_PORT='8090', COLABSTUDIO_GATEWAY_PORT='8190')
                        spawn('gateway', [sys.executable, str(ROOT / 'llm_gateway.py')], cwd=ROOT, env=gw_env)
                    if _should_restart_dead('tunnel', PROCS.get('tunnel')):
                        start_tunnel(force_restart=False)
            check_tunnel_url()
        except Exception as exc:
            print('Supervisor operation failed:', type(exc).__name__, flush=True)
            update(message='Supervisor operation failed; shutdown blocked', busy=True)
        update(heartbeat=time.time())
        with MUTEX:
            atomic(ROOT / 'state.json', dict(STATE))
        time.sleep(poll_interval)


if __name__ == '__main__':
    lockfile = open(ROOT / 'supervisor.lock', 'a')
    try:
        fcntl.flock(lockfile, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        sys.exit(0)
    run_supervisor_loop()
