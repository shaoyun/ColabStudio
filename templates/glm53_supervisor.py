"""ColabStudio-owned supervisor for GLM-5.3-Flash Uncensored via Project Maya on Colab G4."""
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
    'service_type': 'glm53',
    'stage': 'installing',
    'message': 'Preparing GLM-5.3-Flash environment',
    'busy': True,
}
MUTEX = threading.RLock()
PROCS = {}
CANCEL = threading.Event()
DRAIN = ROOT / 'draining'
DEPLOYING = True
PROGRESS = ProgressReporter(ROOT)
TUNNEL_LOG_POS = 0

MAYA_ROOT = pathlib.Path('/content/project-maya')
MODELS_ROOT = pathlib.Path('/content/models')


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


def wait_http(url, timeout_s=600, proc_name=None):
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


def build_maya_config(tier, ctx_len, maya_root=MAYA_ROOT, models_root=MODELS_ROOT, tiers=None):
    tier = str(tier or '2.51')
    ctx = int(ctx_len or 131072)
    tier_map = tiers or LOCK.get('tiers') or {}
    tinfo = tier_map.get(tier) or {
        'dir': f'MikeRoz-{tier}bpw-uncensored',
        'spec_min_p': '0.90' if tier == '3.05' else '0.95',
    }
    model_dir = tinfo['dir']
    spec_p = str(tinfo['spec_min_p'])
    pack = str(pathlib.Path(models_root) / model_dir / 'pack')
    dflash_name = str((LOCK.get('dflash') or {}).get('file') or 'GLM-5.3-Flash-DFlash2-Q4_K_M.gguf')
    dflash_path = str(pathlib.Path(models_root) / 'dflash2' / dflash_name)
    args = [
        '--glm-pack', pack,
        '--max-context', str(ctx),
        '--vram-reserve-mib', '200',
        '--glm-ram-resident',
        '--dflash', dflash_path,
        '--spec-min-p', spec_p,
    ]
    if ctx <= 131072:
        args += ['--kv', 'k8v4']
    else:
        args += ['--kv', 'int8', '--kv-resident', '20480']
    model_id = f'glm-5.3-flash-uncensored-{tier}bpw'
    return {
        'exe': str(pathlib.Path(maya_root) / 'build' / 'maya'),
        'pack': pack,
        'tokenizer': f'{pack}/tokenizer',
        'model': model_id,
        'model_name': model_id,
        'host': '127.0.0.1',
        'port': 8090,
        'max_context': ctx,
        'args': args,
        'env': {
            'CUDA_DEVICE_ORDER': 'PCI_BUS_ID',
            'CUDA_VISIBLE_DEVICES': '0',
            'MAYA_GLM_PCIE_SHARE': '0.00',
            'MAYA_GLM_CPU_LANE': '18',
            'MAYA_GLM_NGRAM_DRAFT': '1',
            'MAYA_GLM_DSA_GRAPHS': '1',
        },
    }


def cuda_env():
    env = os.environ.copy()
    path = env.get('PATH', '')
    prefix = '/usr/local/cuda/bin:/usr/local/bin:/usr/bin:/bin'
    env['PATH'] = prefix + (':' + path if path else '')
    env['HF_XET_HIGH_PERFORMANCE'] = '1'
    return env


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


def deploy():
    global DEPLOYING
    try:
        env = cuda_env()
        tier = str(CFG.get('variant') or '2.51')
        ctx_len = int(CFG.get('context_length') or 131072)
        tinfo = LOCK['tiers'][tier]
        model_dir = MODELS_ROOT / tinfo['dir']
        pack_ok = model_dir / 'pack' / '.packed_ok'
        dflash_cfg = LOCK['dflash']
        dflash_path = MODELS_ROOT / 'dflash2' / dflash_cfg['file']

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

        if not pack_ok.exists():
            min_gib = int(tinfo.get('min_disk_gib', 112))
            check_code = (
                f"import torch,shutil; assert torch.cuda.is_available(),'GPU missing'; "
                f"cap=torch.cuda.get_device_capability(0); assert cap>=(8,0),f'Unsupported GPU {{cap}}'; "
                f"total=torch.cuda.get_device_properties(0).total_memory; assert total>=70*2**30,'GLM-5.3 requires Colab G4 (96 GB VRAM)'; "
                f"assert shutil.disk_usage('/content').free>={min_gib}*2**30,'Need {min_gib} GiB free disk'"
            )
            run([sys.executable, '-c', check_code], env=env)

        PROGRESS.set(phase='dependencies')
        update(message='Checking build tools and Python dependencies')
        if not shutil.which('ninja', path=env['PATH']) or not shutil.which('cmake', path=env['PATH']):
            run(['apt-get', '-qq', 'update'], env=env)
            run(['apt-get', '-qq', 'install', '-y', 'aria2', 'ninja-build', 'cmake', 'build-essential'], env=env)

        need_pkgs = [
            'huggingface_hub', 'hf_xet', 'jinja2', 'regex', 'yaml', 'tqdm',
            'requests', 'PIL', 'psutil', 'jsonschema',
        ]
        chk = subprocess.run([sys.executable, '-c', 'import ' + ','.join(need_pkgs)], env=env, capture_output=True)
        if chk.returncode != 0:
            run([
                sys.executable, '-m', 'pip', 'install', '-q', '-U',
                'huggingface_hub', 'hf-xet', 'jinja2', 'regex', 'pyyaml', 'tqdm',
                'requests', 'pillow', 'psutil', 'jsonschema>=4.18,<5',
            ], env=env)

        PROGRESS.set(phase='building')
        update(message='Preparing Project Maya engine (CUDA sm_120)')
        maya_exe = MAYA_ROOT / 'build' / 'maya'
        maya_commit = LOCK['maya_commit']
        need_clone = not (MAYA_ROOT / '.git').is_dir()
        if not need_clone:
            try:
                head = subprocess.check_output(['git', '-C', str(MAYA_ROOT), 'rev-parse', 'HEAD'], stderr=subprocess.DEVNULL, text=True).strip()
                if head != maya_commit:
                    need_clone = True
            except Exception:
                need_clone = True
        if need_clone:
            if not (MAYA_ROOT / '.git').is_dir():
                shutil.rmtree(MAYA_ROOT, ignore_errors=True)
                run(['git', 'init', str(MAYA_ROOT)], env=env)
                run(['git', '-C', str(MAYA_ROOT), 'remote', 'add', 'origin', f'https://github.com/{LOCK["maya_repo"]}.git'], env=env)
            run(['git', '-C', str(MAYA_ROOT), 'fetch', '--depth', '1', 'origin', maya_commit], env=env)
            run(['git', '-C', str(MAYA_ROOT), 'checkout', '--detach', maya_commit], env=env)
        if not maya_exe.is_file() or need_clone:
            cap_out = subprocess.check_output(
                [sys.executable, '-c', 'import torch; m,n=torch.cuda.get_device_capability(0); print(f"{m}{n}")'],
                env=env,
                text=True,
            ).strip()
            cuda_arch = cap_out if cap_out.isdigit() else '120'
            run([sys.executable, '-c', 'import setup as S; S.get_llama_cpp()'], cwd=MAYA_ROOT, env=env)
            run([
                'cmake', '-G', 'Ninja', '-S', '.', '-B', 'build',
                '-DCMAKE_BUILD_TYPE=Release',
                '-DSTRATA_ENABLE_CUDA=ON',
                f'-DCMAKE_CUDA_ARCHITECTURES={cuda_arch}',
                '-DSTRATA_NATIVE_EXPERTS=ON',
                '-DSTRATA_BUILD_TESTS=OFF',
                '-DCMAKE_CUDA_COMPILER=/usr/local/cuda/bin/nvcc',
                '-DCUDAToolkit_ROOT=/usr/local/cuda',
                f'-DSTRATA_GGML_DIR={MAYA_ROOT}/third_party/llama.cpp',
            ], cwd=MAYA_ROOT, env=env)
            jobs = str(min(24, max(4, os.cpu_count() or 8)))
            run(['cmake', '--build', 'build', '--target', 'maya', '-j', jobs], cwd=MAYA_ROOT, env=env)

        # Download DFlash2 drafter + EXL3 quant weights with ProgressReporter
        dflash_path.parent.mkdir(parents=True, exist_ok=True)
        model_dir.mkdir(parents=True, exist_ok=True)
        if not pack_ok.exists():
            for d in MODELS_ROOT.glob('MikeRoz-*'):
                if d.is_dir() and d.name != model_dir.name:
                    shutil.rmtree(d, ignore_errors=True)

            from huggingface_hub import HfApi, hf_hub_download
            from tqdm.auto import tqdm

            api = HfApi()
            info = api.model_info(repo_id=tinfo['repo'], revision=tinfo['revision'], files_metadata=True)
            siblings = [s for s in (info.siblings or []) if getattr(s, 'rfilename', None) and getattr(s, 'size', None)]
            tasks = []
            dflash_ok = dflash_path.is_file() and dflash_path.stat().st_size == dflash_cfg['size'] and digest(dflash_path) == dflash_cfg['sha256']
            if not dflash_ok:
                tasks.append(('dflash', dflash_cfg['repo'], dflash_cfg['revision'], dflash_cfg['file'], dflash_cfg['size'], dflash_path, dflash_cfg['sha256']))
            for sib in siblings:
                dst = model_dir / sib.rfilename
                lfs = getattr(sib, 'lfs', None) or {}
                exp_sha = lfs.get('sha256') if isinstance(lfs, dict) else getattr(lfs, 'sha256', None)
                tasks.append(('model', tinfo['repo'], tinfo['revision'], sib.rfilename, int(sib.size), dst, str(exp_sha).lower() if exp_sha else None))

            total_bytes = sum(t[4] for t in tasks)
            reporter = ProgressReporter(ROOT, len(tasks), total_bytes)
            completed = 0
            update(message=f'Downloading GLM-5.3-Flash ({tier} bpw) & DFlash2 drafter')
            for idx, (kind, repo, rev, rfile, size, dst, sha256_exp) in enumerate(tasks, 1):
                if CANCEL.is_set():
                    raise RuntimeError('Cancelled during download')
                dst.parent.mkdir(parents=True, exist_ok=True)
                reporter.begin_file(idx, pathlib.Path(rfile).name, size, completed)
                print('MODEL', idx, len(tasks), rfile, flush=True)
                if not (dst.is_file() and dst.stat().st_size == size):
                    hf_hub_download(
                        repo_id=repo,
                        filename=rfile,
                        revision=rev,
                        local_dir=str(dflash_path.parent if kind == 'dflash' else model_dir),
                        tqdm_class=download_tqdm(tqdm, reporter, cancel_event=CANCEL),
                    )
                if not dst.is_file() or dst.stat().st_size != size:
                    dst.unlink(missing_ok=True)
                    raise RuntimeError(f'File size mismatch: {rfile}')
                if sha256_exp:
                    reporter.set(phase='verifying', currentBytes=0, speedBytes=0, etaSeconds=None)
                    if digest(dst, reporter=reporter, cancel_event=CANCEL) != sha256_exp:
                        dst.unlink(missing_ok=True)
                        raise RuntimeError(f'Checksum mismatch: {rfile}')
                completed += size
                reporter.set(currentBytes=size, completedBytes=completed, verifiedFiles=idx, speedBytes=0, etaSeconds=None)
            reporter.set(phase='download_complete', speedBytes=0, etaSeconds=None)
            PROGRESS.value.update(reporter.value)

            PROGRESS.set(phase='packing')
            update(message='Packing EXL3 weights (zero-copy)')
            pack_dir = model_dir / 'pack'
            shutil.rmtree(pack_dir, ignore_errors=True)
            run([sys.executable, str(MAYA_ROOT / 'tools' / 'exl3_pack.py'), '--model', str(model_dir)], env=env)
            pack_ok.touch()
        else:
            if not (dflash_path.is_file() and dflash_path.stat().st_size == dflash_cfg['size']):
                from huggingface_hub import hf_hub_download
                hf_hub_download(repo_id=dflash_cfg['repo'], filename=dflash_cfg['file'], revision=dflash_cfg['revision'], local_dir=str(dflash_path.parent))
                if not dflash_path.is_file() or dflash_path.stat().st_size != dflash_cfg['size'] or digest(dflash_path) != dflash_cfg['sha256']:
                    dflash_path.unlink(missing_ok=True)
                    raise RuntimeError('DFlash2 checksum mismatch')
            PROGRESS.set(phase='download_complete')

        tunnel_changed = ensure_cloudflared()
        maya_cfg_path = ROOT / 'maya-glm53.json'
        maya_cfg = build_maya_config(tier, ctx_len, maya_root=MAYA_ROOT, models_root=MODELS_ROOT)
        cfg_changed = True
        if maya_cfg_path.is_file():
            try:
                cfg_changed = json.loads(maya_cfg_path.read_text(encoding='utf-8')) != maya_cfg
            except Exception:
                cfg_changed = True
        atomic(maya_cfg_path, maya_cfg)

        engine_changed = cfg_changed or installed_meta.get('version') != LOCK.get('version') or installed_meta.get('variant') != tier or installed_meta.get('context_length') != ctx_len
        PROGRESS.set(phase='starting_engine')
        update(stage='starting', message=f'Loading GLM-5.3-Flash ({tier} bpw) into GPU')
        if already_installed and engine_changed:
            stop_proc('engine')
        spawn('engine', [sys.executable, str(MAYA_ROOT / 'serve' / 'server.py'), '--engine', 'maya', '--config', str(maya_cfg_path), '--host', '127.0.0.1', '--port', '8090'], cwd=MAYA_ROOT, env=env)
        wait_http('http://127.0.0.1:8090/v1/models', timeout_s=600, proc_name='engine')

        PROGRESS.set(phase='starting_web')
        web_sig_file = ROOT / 'web.sig'
        prev_web_sig = web_sig_file.read_text(encoding='utf-8').strip() if web_sig_file.exists() else None
        web_sig = compute_web_sig()
        if already_installed and (installed_meta.get('version') != LOCK.get('version') or prev_web_sig != web_sig):
            stop_proc('gateway')
        web_sig_file.write_text(web_sig, encoding='utf-8')
        spawn('gateway', [sys.executable, str(ROOT / 'llm_gateway.py')], cwd=ROOT, env=dict(env, COLABSTUDIO_UPSTREAM_PORT='8090', COLABSTUDIO_GATEWAY_PORT='8190'))
        wait_http('http://127.0.0.1:8190/_studio/status', timeout_s=60, proc_name='gateway')

        atomic(installed_file, {'version': LOCK.get('version', ''), 'service_type': 'glm53', 'variant': tier, 'context_length': ctx_len})
        start_tunnel(force_restart=tunnel_changed)
        PROGRESS.set(phase='ready')
        update(stage='online', message='GLM-5.3-Flash service is ready')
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
                    env = cuda_env()
                    if _should_restart_dead('engine', PROCS.get('engine')):
                        spawn('engine', [sys.executable, str(MAYA_ROOT / 'serve' / 'server.py'), '--engine', 'maya', '--config', str(ROOT / 'maya-glm53.json'), '--host', '127.0.0.1', '--port', '8090'], cwd=MAYA_ROOT, env=env)
                    if _should_restart_dead('gateway', PROCS.get('gateway')):
                        spawn('gateway', [sys.executable, str(ROOT / 'llm_gateway.py')], cwd=ROOT, env=dict(env, COLABSTUDIO_UPSTREAM_PORT='8090', COLABSTUDIO_GATEWAY_PORT='8190'))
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
