"""ColabStudio-owned supervisor for Qwen3.8-27B (GGUF llama-server & BF16 Transformers)."""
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
    'service_type': 'qwen38',
    'stage': 'installing',
    'message': 'Preparing Qwen3.8-27B environment',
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


def compute_bf16_sig():
    h = hashlib.sha256()
    h.update(str(LOCK.get('version', '')).encode('utf-8'))
    p = ROOT / 'qwen_bf16_server.py'
    if p.is_file():
        h.update(b'\0qwen_bf16_server.py\0' + p.read_bytes())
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
            if p_help.returncode != 0 or 'draft-dflash2' not in (p_help.stdout or ''):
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
        rt_p = os.path.join(install_dir, 'cudart_bin.tar.gz')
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


def plan_gguf_attempts(ctx_len, cur_free_gb, weights_gb=18.0, has_mtp=True):
    """Replicate EasyColab adaptive VRAM/KV/MTP planning for Qwen3.8-27B GGUF."""
    ctx_len = int(ctx_len or 131072)
    cur_free_gb = float(cur_free_gb or 22.0)
    weights_gb = float(weights_gb or 18.0)

    q8_kv_gb = (ctx_len / 262144.0) * 8.8
    q4_kv_gb = (ctx_len / 262144.0) * 4.6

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
        layer_unit = max(0.20, weights_gb / 64.0)
        primary_ngl = max(8, min(64, int(avail / layer_unit)))

    primary_mtp = bool(has_mtp and primary_ngl == 999 and (cur_free_gb >= weights_gb + 2.8 + primary_kv_gb))
    attempts = [(primary_kv, primary_ngl, primary_mtp)]

    if has_mtp and not primary_mtp and (cur_free_gb >= weights_gb + 2.8 + q4_kv_gb):
        attempts.insert(0, ('q4_0', 999, True))

    if primary_ngl == 999:
        if primary_mtp:
            attempts.append((primary_kv, 999, False))
        fallback_ngl = max(12, min(64, int(max(4.0, cur_free_gb - q4_kv_gb - 2.8) / max(0.20, weights_gb / 64.0))))
        attempts.append(('q4_0', fallback_ngl, False))
    elif primary_kv != 'q4_0':
        attempts.append(('q4_0', primary_ngl, False))

    dedup = []
    for item in attempts:
        if item not in dedup:
            dedup.append(item)
    return dedup


def build_llama_server_cmd(bin_path, gguf_path, mmproj_path, draft_path, ctx_len, kv_type, ngl, use_draft, port=8090):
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
        '--samplers', 'top_k;top_p;min_p;temperature',
        '--temp', '1.0',
        '--top-p', '0.95',
        '--top-k', '20',
        '--min-p', '0.0',
        '--repeat-penalty', '1.0',
        '--presence-penalty', '0.0',
        '--jinja',
        '--reasoning-format', 'deepseek',
        '-ngl', str(int(ngl)),
    ]
    if use_draft and draft_path:
        cmd.extend([
            '--model-draft', str(draft_path),
            '-ngld', '999',
            '--spec-type', 'ngram-mod,draft-dflash2',
            '--spec-draft-n-max', '7',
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


def ensure_python_hf_deps():
    chk = subprocess.run([sys.executable, '-c', 'import huggingface_hub, hf_xet, tqdm'], capture_output=True)
    if chk.returncode != 0:
        run([sys.executable, '-m', 'pip', 'install', '-q', '-U', 'huggingface_hub', 'hf-xet', 'tqdm'])


def deploy_gguf(ctx_len, installed_meta, already_installed):
    gcfg = LOCK['gguf']
    PROGRESS.set(phase='engine_setup')
    update(message='Installing and verifying llama.cpp CUDA 12 engine')
    ensure_python_hf_deps()
    bin_path, env = ensure_llama_server_binary()

    model_dir = MODELS_ROOT / 'qwen38-27b-gguf'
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
    update(message='Downloading and verifying Qwen3.8-27B GGUF weights')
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
    main_file = next((item['file'] for item in files if 'dflash' not in item['file'].lower() and 'mmproj' not in item['file'].lower()), 'Qwen3.8-27B-UD-Q4_K_M.gguf')
    mmproj_file = next((item['file'] for item in files if 'mmproj' in item['file'].lower()), 'mmproj-F16.gguf')
    draft_file = next((item['file'] for item in files if 'dflash' in item['file'].lower()), 'Qwen3.8-27B-DFlash2-Q4_K_M.gguf')
    gguf_path = model_dir / main_file
    mmproj_path = model_dir / mmproj_file
    draft_path = model_dir / draft_file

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
    weights_gb = sum(p.stat().st_size for p in (gguf_path, mmproj_path, draft_path) if p.is_file()) / (1024 ** 3)
    attempts = plan_gguf_attempts(ctx_len, free_gb, weights_gb=weights_gb, has_mtp=draft_path.is_file())

    PROGRESS.set(phase='starting_engine')
    update(stage='starting', message='Loading Qwen3.8-27B GGUF into GPU')

    existing = PROCS.get('engine')
    if not (existing and existing.poll() is None):
        ready = False
        for kv_type, ngl, use_draft in attempts:
            cmd = build_llama_server_cmd(bin_path, gguf_path, mmproj_path, draft_path, ctx_len, kv_type, ngl, use_draft, port=8090)
            atomic(ROOT / 'engine_cmd.json', {
                'cmd': cmd,
                'variant': 'gguf',
                'context_length': ctx_len,
                'cwd': str(model_dir),
                'ld_library_path': env.get('LD_LIBRARY_PATH', ''),
            })
            spawn('engine', cmd, cwd=model_dir, env=env)
            try:
                wait_http('http://127.0.0.1:8090/health', timeout_s=240, proc_name='engine')
                ready = True
                break
            except Exception:
                stop_proc('engine')
        if not ready:
            raise RuntimeError('Failed to start llama-server for Qwen3.8-27B GGUF')
    else:
        wait_http('http://127.0.0.1:8090/health', timeout_s=240, proc_name='engine')

    return env, tunnel_changed


def deploy_bf16(ctx_len, installed_meta, already_installed):
    bcfg = LOCK['bf16']
    PROGRESS.set(phase='dependencies')
    update(message='Installing Transformers and Qwen3.8 Triton acceleration kernels')
    ensure_python_hf_deps()
    chk = subprocess.run([sys.executable, '-c', 'import transformers, accelerate, fla, einops, PIL'], capture_output=True)
    if chk.returncode != 0:
        run([
            sys.executable, '-m', 'pip', 'install', '-q', '-U',
            'transformers', 'accelerate', 'qwen-vl-utils', 'sentencepiece',
            'tiktoken', 'protobuf', 'blobfile', 'einops', 'pillow',
        ])
        run([sys.executable, '-m', 'pip', 'install', '-q', '--no-deps', '--force-reinstall', 'fla-core', 'flash-linear-attention'])

    model_dir = MODELS_ROOT / 'qwen38-27b-bf16'
    model_dir.mkdir(parents=True, exist_ok=True)
    from huggingface_hub import HfApi, hf_hub_download
    from tqdm.auto import tqdm

    api = HfApi()
    info = api.model_info(repo_id=bcfg['repo'], revision=bcfg['revision'], files_metadata=True)
    siblings = [s for s in (info.siblings or []) if getattr(s, 'rfilename', None) and getattr(s, 'size', None)]
    reporter = ProgressReporter(ROOT, len(siblings), sum(int(s.size) for s in siblings))
    completed = 0
    update(message='Downloading Qwen3.8-27B BF16 weights')
    for idx, sib in enumerate(siblings, 1):
        if CANCEL.is_set():
            raise RuntimeError('Cancelled during download')
        dst = model_dir / sib.rfilename
        dst.parent.mkdir(parents=True, exist_ok=True)
        size = int(sib.size)
        reporter.begin_file(idx, dst.name, size, completed)
        print('MODEL', idx, len(siblings), dst.name, flush=True)
        if not (dst.is_file() and dst.stat().st_size == size):
            hf_hub_download(
                repo_id=bcfg['repo'],
                filename=sib.rfilename,
                revision=bcfg['revision'],
                local_dir=str(model_dir),
                tqdm_class=download_tqdm(tqdm, reporter, cancel_event=CANCEL),
            )
        if not dst.is_file() or dst.stat().st_size != size:
            dst.unlink(missing_ok=True)
            raise RuntimeError(f'Model size mismatch: {sib.rfilename}')
        lfs = getattr(sib, 'lfs', None) or {}
        exp_sha = lfs.get('sha256') if isinstance(lfs, dict) else getattr(lfs, 'sha256', None)
        if exp_sha:
            reporter.set(phase='verifying', currentBytes=0, speedBytes=0, etaSeconds=None)
            if digest(dst, reporter=reporter, cancel_event=CANCEL) != str(exp_sha).lower():
                dst.unlink(missing_ok=True)
                raise RuntimeError(f'Model checksum mismatch: {sib.rfilename}')
        completed += size
        reporter.set(currentBytes=size, completedBytes=completed, verifiedFiles=idx, speedBytes=0, etaSeconds=None)
    reporter.set(phase='download_complete', speedBytes=0, etaSeconds=None)
    PROGRESS.value.update(reporter.value)

    tunnel_changed = ensure_cloudflared()
    env = build_llama_ld_env(str(ROOT))
    cmd = [sys.executable, '-u', str(ROOT / 'qwen_bf16_server.py'), '--model-dir', str(model_dir), '--ctx', str(ctx_len), '--port', '8090']
    bf16_sig_file = ROOT / 'bf16.sig'
    prev_bf16_sig = bf16_sig_file.read_text(encoding='utf-8').strip() if bf16_sig_file.exists() else None
    bf16_sig = compute_bf16_sig()
    engine_changed = (
        installed_meta.get('version') != LOCK.get('version')
        or installed_meta.get('variant') != 'bf16'
        or installed_meta.get('context_length') != ctx_len
        or prev_bf16_sig != bf16_sig
    )
    if already_installed and engine_changed:
        stop_proc('engine')
    bf16_sig_file.write_text(bf16_sig, encoding='utf-8')
    atomic(ROOT / 'engine_cmd.json', {
        'cmd': cmd,
        'variant': 'bf16',
        'context_length': ctx_len,
        'cwd': str(ROOT),
        'ld_library_path': env.get('LD_LIBRARY_PATH', ''),
    })
    PROGRESS.set(phase='starting_engine')
    update(stage='starting', message='Loading Qwen3.8-27B BF16 into GPU')
    spawn('engine', cmd, cwd=ROOT, env=env)
    wait_http('http://127.0.0.1:8090/health', timeout_s=360, proc_name='engine')
    return env, tunnel_changed


def deploy():
    global DEPLOYING
    try:
        variant = str(CFG.get('variant') or 'gguf').lower()
        if variant not in {'gguf', 'bf16'}:
            raise RuntimeError(f'Unsupported variant: {variant}')
        ctx_len = int(CFG.get('context_length') or 131072)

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
            min_vram = float(LOCK['bf16']['min_vram_gib']) if variant == 'bf16' else 10.0
            min_disk = int(LOCK['bf16']['min_disk_gib']) if variant == 'bf16' else int(LOCK['gguf']['min_disk_gib'])
            check_code = (
                f"import torch,shutil; assert torch.cuda.is_available(),'GPU missing'; "
                f"assert torch.cuda.get_device_capability(0)>=(8,0),'Unsupported GPU'; "
                f"free_gb=torch.cuda.mem_get_info('cuda')[0]/(1024**3); assert free_gb>={min_vram},f'Insufficient VRAM ({{free_gb:.1f}} GB)'; "
                f"assert shutil.disk_usage('/content').free>={min_disk}*2**30,'Need {min_disk} GiB free disk'"
            )
            run([sys.executable, '-c', check_code])

        if variant == 'bf16':
            env, tunnel_changed = deploy_bf16(ctx_len, installed_meta, already_installed)
        else:
            env, tunnel_changed = deploy_gguf(ctx_len, installed_meta, already_installed)

        PROGRESS.set(phase='starting_web')
        web_sig_file = ROOT / 'web.sig'
        prev_web_sig = web_sig_file.read_text(encoding='utf-8').strip() if web_sig_file.exists() else None
        web_sig = compute_web_sig()
        if already_installed and (installed_meta.get('version') != LOCK.get('version') or prev_web_sig != web_sig):
            stop_proc('gateway')
        web_sig_file.write_text(web_sig, encoding='utf-8')
        spawn('gateway', [sys.executable, str(ROOT / 'llm_gateway.py')], cwd=ROOT, env=dict(env, COLABSTUDIO_UPSTREAM_PORT='8090', COLABSTUDIO_GATEWAY_PORT='8190'))
        wait_http('http://127.0.0.1:8190/_studio/status', timeout_s=60, proc_name='gateway')

        atomic(installed_file, {'version': LOCK.get('version', ''), 'service_type': 'qwen38', 'variant': variant, 'context_length': ctx_len})
        start_tunnel(force_restart=tunnel_changed)
        PROGRESS.set(phase='ready')
        update(stage='online', message=f'Qwen3.8-27B ({variant.upper()}) service is ready')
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
                    install_dir = '/content/llama_cpp_cuda' if os.path.exists('/content') else str(ROOT / 'llama_cpp_cuda')
                    env = build_llama_ld_env(install_dir)
                    if _should_restart_dead('engine', PROCS.get('engine')) and (ROOT / 'engine_cmd.json').exists():
                        ecfg = json.loads((ROOT / 'engine_cmd.json').read_text(encoding='utf-8'))
                        e_cwd = pathlib.Path(ecfg['cwd']) if ecfg.get('cwd') else ROOT
                        e_env = env.copy()
                        if ecfg.get('ld_library_path'):
                            e_env['LD_LIBRARY_PATH'] = ecfg['ld_library_path']
                        spawn('engine', ecfg['cmd'], cwd=e_cwd, env=e_env)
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
