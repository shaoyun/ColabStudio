"""ColabStudio Faster-Whisper supervisor: installs runtime, verifies web/API auth & tunnel."""
import fcntl
import hashlib
import json
import os
import pathlib
import re
import signal
import subprocess
import sys
import threading
import time
import urllib.request

from studio_progress import ProgressReporter

ROOT = pathlib.Path(__file__).resolve().parent
MODELS_ROOT = pathlib.Path('/content/.colabstudio-models') if os.path.exists('/content') else (ROOT / 'models')
TRY = re.compile(r'https://[a-z0-9-]+\.trycloudflare\.com')
_SECRET_QUERY_RE = re.compile(r'([?&](?:api_key|token|key)=)[^&\s#]+', re.I)
_TOYBOX_TOKEN_RE = re.compile(r'\bsk-toybox-[A-Za-z0-9_-]+\b')

CANCEL = threading.Event()
MUTEX = threading.RLock()
PROCS = {}
_RESTART_BACKOFF = {}
DRAIN = ROOT / 'draining'
DEPLOYING = True
TUNNEL_LOG_POS = 0
PROGRESS = ProgressReporter(ROOT)
LOGS = {
    'deployment': ROOT / 'deployment.log',
    'gateway': ROOT / 'gateway.log',
    'tunnel': ROOT / 'tunnel.log',
}


def _ensure_logs():
    for p in LOGS.values():
        p.parent.mkdir(parents=True, exist_ok=True)
        p.touch(exist_ok=True)


def _load_lock():
    lf = ROOT / 'lock.json'
    return json.loads(lf.read_text(encoding='utf-8')) if lf.exists() else {}


def _load_deployment():
    df = ROOT / 'deployment.json'
    if not df.exists():
        return {}
    try:
        return json.loads(df.read_text(encoding='utf-8'))
    except Exception:
        return {}


LOCK = _load_lock()
CFG = _load_deployment()
VERSION = LOCK.get('version', '')
STATE = {
    'owner': CFG.get('id', ''),
    'binding': CFG.get('binding', ''),
    'version': VERSION,
    'service_type': 'whisper',
    'stage': 'installing',
    'message': 'Preparing Faster-Whisper',
    'busy': True,
    'health': False,
    'url': '',
}


def redact_text(val):
    s = _TOYBOX_TOKEN_RE.sub('[REDACTED]', str(val or ''))
    return _SECRET_QUERY_RE.sub(r'\1[REDACTED]', s)


def atomic(path, data):
    path = pathlib.Path(path)
    tmp = path.with_name(f'.{path.name}.{os.getpid()}.{threading.get_ident()}.tmp')
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding='utf-8')
    tmp.replace(path)


def update(**kw):
    with MUTEX:
        STATE.update(kw)


def _flush_state():
    with MUTEX:
        dep = _load_deployment()
        lock = _load_lock()
        payload = dict(
            STATE,
            owner=dep.get('id', STATE.get('owner', '')),
            binding=dep.get('binding', STATE.get('binding', '')),
            version=lock.get('version', VERSION),
            service_type='whisper',
            heartbeat=time.time(),
        )
        atomic(ROOT / 'state.json', payload)


def _kill_proc_or_group(pid, sig):
    try:
        if os.getpgid(pid) == pid and pid != os.getpgid(0):
            os.killpg(pid, sig)
            return
    except OSError:
        pass
    os.kill(pid, sig)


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
            _kill_proc_or_group(self.pid, signal.SIGTERM)


def persist_processes():
    with MUTEX:
        records = {}
        for k, proc in list(PROCS.items()):
            sig = process_signature(proc.pid)
            if sig:
                records[k] = {'pid': proc.pid, 'signature': sig}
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
            if name in {'installer', 'gateway', 'tunnel'} and process_signature(entry.get('pid')) == entry.get('signature'):
                PROCS[name] = AdoptedProcess(entry['pid'], entry['signature'])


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


def stop_proc(name):
    with MUTEX:
        proc = PROCS.pop(name, None)
    if not proc or proc.poll() is not None:
        persist_processes()
        return
    try:
        if isinstance(proc, subprocess.Popen):
            _kill_proc_or_group(proc.pid, signal.SIGTERM)
        else:
            proc.terminate()
    except OSError:
        pass
    for _ in range(16):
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


def stop_all():
    for name in list(PROCS.keys()):
        stop_proc(name)


def spawn(name, cmd, cwd=ROOT, env=None):
    with MUTEX:
        old = PROCS.get(name)
        if old and old.poll() is None:
            return old
        LOGS[name].parent.mkdir(parents=True, exist_ok=True)
        with LOGS[name].open('a', encoding='utf-8') as fp:
            proc = subprocess.Popen(cmd, cwd=str(cwd), env=env or os.environ.copy(), stdout=fp, stderr=subprocess.STDOUT, start_new_session=True)
        PROCS[name] = proc
        _reset_restart_backoff(name)
    persist_processes()
    return proc


def run_step(args, cwd=None, env=None):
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


def digest(path):
    h = hashlib.sha256()
    with pathlib.Path(path).open('rb') as fd:
        for blk in iter(lambda: fd.read(4 * 1024 * 1024), b''):
            if CANCEL.is_set():
                raise RuntimeError('Cancelled during checksum verification')
            h.update(blk)
    return h.hexdigest()


def download_file_atomic(url, dst, expected_sha256=None, timeout=120, executable=False):
    dst = pathlib.Path(dst)
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(f'.{dst.name}.{os.getpid()}.{threading.get_ident()}.tmp')
    h = hashlib.sha256()
    req = urllib.request.Request(url, headers={'User-Agent': 'ColabStudio/1.0'})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp, tmp.open('wb') as fd:
            while True:
                if CANCEL.is_set():
                    raise RuntimeError('Cancelled during download')
                blk = resp.read(1024 * 1024)
                if not blk:
                    break
                fd.write(blk)
                h.update(blk)
        if expected_sha256 and h.hexdigest() != expected_sha256:
            raise RuntimeError(f'sha256 mismatch: {dst.name}')
        if executable:
            tmp.chmod(0o755)
        tmp.replace(dst)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise


def ensure_cloudflared():
    lock = _load_lock()
    cf = ROOT / 'cloudflared'
    expected = (lock.get('cloudflared') or {}).get('sha256')
    if not expected:
        raise RuntimeError('cloudflared checksum missing')
    if cf.is_file() and digest(cf) == expected:
        cf.chmod(0o755)
        return False
    PROGRESS.set(phase='tunnel_setup')
    update(stage='installing', message='Downloading cloudflared')
    download_file_atomic(lock['cloudflared']['url'], cf, expected_sha256=expected, executable=True)
    return True


def build_nvidia_ld_env():
    env = os.environ.copy()
    ld_dirs = []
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
        if not sp:
            continue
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
    if ld_dirs:
        env['LD_LIBRARY_PATH'] = ':'.join(ld_dirs)
    env['COLABSTUDIO_GATEWAY_PORT'] = '8190'
    env['HF_HOME'] = str(MODELS_ROOT / 'hf')
    env['COLABSTUDIO_MODELS_DIR'] = str(MODELS_ROOT / 'faster-whisper')
    return env


def compute_web_sig():
    lock = _load_lock()
    h = hashlib.sha256()
    h.update(str(lock.get('version', '')).encode('utf-8'))
    for name in ('whisper_server.py', 'toybox_auth.py'):
        p = ROOT / name
        h.update(b'\0' + name.encode('utf-8') + b'\0')
        if p.is_file():
            h.update(p.read_bytes())
    return h.hexdigest()


def load_tunnel_config():
    p = ROOT / 'tunnel.json'
    if p.exists():
        try:
            p.chmod(0o600)
        except OSError:
            pass
        try:
            d = json.loads(p.read_text(encoding='utf-8'))
            if isinstance(d, dict) and d.get('mode') == 'named':
                url = str(d.get('url') or '').strip()
                token = str(d.get('token') or '').strip()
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
    tunnel_log = LOGS['tunnel']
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
    tunnel_log = LOGS['tunnel']
    tail = ''
    if tunnel_log.exists():
        size = tunnel_log.stat().st_size
        start = max(TUNNEL_LOG_POS, size - 16384)
        if start < size:
            with tunnel_log.open('rb') as f:
                f.seek(start)
                tail = f.read().decode('utf-8', 'replace')
    proc = PROCS.get('tunnel')
    alive = bool(proc and proc.poll() is None)
    if tcfg['mode'] == 'named':
        sig_file = ROOT / 'tunnel.sig'
        sig_ok = sig_file.exists() and sig_file.read_text(encoding='utf-8').strip() == tunnel_signature(tcfg)
        if sig_ok and alive and (tunnel_metrics_ready() or 'Registered tunnel connection' in tail):
            update(url=tcfg['url'])
        else:
            update(url='')
        return
    if not alive:
        update(url='')
        return
    if tail:
        urls = TRY.findall(tail)
        if urls:
            update(url=urls[-1])


def ensure_deps():
    chk = subprocess.run([sys.executable, '-c', 'import faster_whisper, torch'], capture_output=True)
    if chk.returncode != 0:
        PROGRESS.set(phase='dependencies')
        update(stage='installing', message='Installing faster-whisper & runtime dependencies')
        run_step([sys.executable, '-m', 'pip', 'install', '-q', 'faster-whisper'])
    run_step([sys.executable, '-c', 'import torch'])


def wait_http(url, timeout_s=45, proc_name=None):
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        if CANCEL.is_set():
            raise RuntimeError('Cancelled')
        if proc_name:
            proc = PROCS.get(proc_name)
            if proc and proc.poll() is not None:
                raise RuntimeError(f'Process {proc_name} exited unexpectedly during startup')
        try:
            with urllib.request.urlopen(url, timeout=3) as resp:
                if 200 <= resp.status < 300:
                    return json.load(resp)
        except Exception:
            pass
        time.sleep(0.5)
    raise RuntimeError(f'Timeout waiting for {url}')


def is_busy():
    with urllib.request.urlopen('http://127.0.0.1:8190/_studio/status', timeout=3) as resp:
        st = json.load(resp)
    if not isinstance(st, dict) or not st.get('ok'):
        raise RuntimeError('Gateway status invalid')
    return bool(st.get('busy')) or int(st.get('active_requests') or 0) > 0


def deploy():
    global DEPLOYING
    try:
        dep = _load_deployment()
        lock = _load_lock()
        variant = dep.get('variant') or 'large-v3-turbo'
        PROGRESS.set(phase='preparing')

        previous = PROCS.get('installer')
        while previous and previous.poll() is None:
            if CANCEL.is_set():
                raise RuntimeError('Cancelled while recovering installer')
            time.sleep(1)

        installed_file = ROOT / 'installed.json'
        already_installed = installed_file.exists()
        installed_meta = {}
        if already_installed:
            try:
                installed_meta = json.loads(installed_file.read_text(encoding='utf-8'))
            except Exception:
                installed_meta = {}

        ensure_deps()
        tunnel_changed = ensure_cloudflared()
        env = build_nvidia_ld_env()

        web_sig_file = ROOT / 'web.sig'
        prev_web_sig = web_sig_file.read_text(encoding='utf-8').strip() if web_sig_file.exists() else None
        web_sig = compute_web_sig()
        if already_installed and (installed_meta.get('version') != lock.get('version') or prev_web_sig != web_sig):
            stop_proc('gateway')
        web_sig_file.write_text(web_sig, encoding='utf-8')

        PROGRESS.set(phase='starting_web')
        update(stage='starting', message=f'Starting Faster-Whisper ({variant})')
        spawn('gateway', [sys.executable, str(ROOT / 'whisper_server.py')], cwd=ROOT, env=env)
        wait_http('http://127.0.0.1:8190/_studio/status', timeout_s=45, proc_name='gateway')

        atomic(installed_file, {'version': lock.get('version', ''), 'service_type': 'whisper', 'variant': variant})
        start_tunnel(force_restart=tunnel_changed)
        check_tunnel_url()
        PROGRESS.set(phase='ready')
        update(stage='online', health=True, busy=False, message=f'Faster-Whisper ({variant}) 在线')
    except Exception as exc:
        PROGRESS.set(phase='error')
        safe_err = redact_text(exc)[:240]
        print('Faster-Whisper deployment failed:', type(exc).__name__, safe_err, flush=True)
        update(stage='failed', busy=False, health=False, message=f'Faster-Whisper failed: {type(exc).__name__}')
    finally:
        DEPLOYING = False


def run_supervisor_loop(poll_interval=5.0, max_iterations=None, deploy_fn=deploy):
    global DEPLOYING
    _ensure_logs()
    adopt_processes()
    if deploy_fn is not None:
        DEPLOYING = True
        threading.Thread(target=deploy_fn, daemon=True).start()
    else:
        DEPLOYING = False

    last_cmd = ''
    stop_requested = False
    try:
        initial_cmd = json.loads((ROOT / 'command.json').read_text(encoding='utf-8')) if (ROOT / 'command.json').exists() else {}
        if initial_cmd.get('action') == 'stop_supervisor':
            last_cmd = initial_cmd.get('nonce', '')
    except Exception:
        pass

    iterations = 0
    while max_iterations is None or iterations < max_iterations:
        iterations += 1
        try:
            cmd_path = ROOT / 'command.json'
            cmd = json.loads(cmd_path.read_text(encoding='utf-8')) if cmd_path.exists() else {}
            if cmd.get('nonce') != last_cmd:
                last_cmd = cmd.get('nonce', '')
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
                        _flush_state()
                        return
                elif action == 'reload_tunnel':
                    if not DEPLOYING and not DRAIN.exists():
                        start_tunnel(force_restart=True)
                        check_tunnel_url()

            if not DEPLOYING:
                if stop_requested:
                    _flush_state()
                    return
                dep = _load_deployment()
                variant = dep.get('variant') or 'large-v3-turbo'
                if STATE['stage'] == 'failed':
                    if DRAIN.exists():
                        stop_proc('gateway')
                    with MUTEX:
                        gw = PROCS.get('gateway')
                        busy = bool(gw and gw.poll() is None)
                    update(busy=busy)
                else:
                    try:
                        busy = is_busy()
                        update(busy=busy, health=True)
                    except Exception:
                        busy = True
                        update(busy=True, health=False, message='Service health unknown; shutdown blocked')
                if DRAIN.exists() and not busy:
                    update(stage='draining', busy=False, message='Faster-Whisper 已排空停止')
                elif not DRAIN.exists() and STATE['stage'] not in {'failed'} and not CANCEL.is_set():
                    env = build_nvidia_ld_env()
                    if _should_restart_dead('gateway', PROCS.get('gateway')):
                        spawn('gateway', [sys.executable, str(ROOT / 'whisper_server.py')], cwd=ROOT, env=env)
                    if _should_restart_dead('tunnel', PROCS.get('tunnel')):
                        start_tunnel(force_restart=False)
                    update(stage='online', message=f'Faster-Whisper ({variant}) 在线')
            check_tunnel_url()
        except Exception as exc:
            print('Supervisor operation failed:', type(exc).__name__, redact_text(exc)[:200], flush=True)
            update(busy=True, message='Supervisor operation failed; shutdown blocked')
        _flush_state()
        time.sleep(poll_interval)


def main():
    def _on_signal(_sig, _frame):
        CANCEL.set()
        sys.exit(0)

    signal.signal(signal.SIGTERM, _on_signal)
    signal.signal(signal.SIGINT, _on_signal)
    run_supervisor_loop()


if __name__ == '__main__':
    lockfile = open(ROOT / 'supervisor.lock', 'a')
    try:
        fcntl.flock(lockfile, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        sys.exit(0)
    main()
