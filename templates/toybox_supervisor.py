"""ColabStudio-owned supervisor. Executed only inside an explicitly allocated Colab VM."""
import fcntl, hashlib, importlib.util, json, os, pathlib, re, shutil, subprocess, sys, tarfile, threading, time, urllib.request
from studio_progress import ProgressReporter
ROOT = pathlib.Path(__file__).resolve().parent
CFG = json.loads((ROOT / 'deployment.json').read_text())
LOCK = json.loads((ROOT / 'lock.json').read_text())
DATA = ROOT / 'data'
DATA.mkdir(exist_ok=True)
STATE = {'owner': CFG['id'], 'binding': CFG['binding'], 'version': LOCK['toybox'], 'stage': 'installing', 'message': 'Preparing environment', 'busy': True}
MUTEX = threading.RLock()
PROCS = {}
CANCEL = threading.Event()
DRAIN = ROOT / 'draining'
COMFY = ROOT / 'ComfyUI'
APP = ROOT / 'minimax-h3-colab' / 'toybox'
DEPLOYING = True
PROGRESS=ProgressReporter(ROOT)
TUNNEL_LOG_POS = 0

H3_CHUNK_FFN_SRC = '''"""Lossless feed-forward chunking node for MiniMax H3.

Splits the token sequence in each DiT block's SwiGLU MLP along dim=-2 when the
token count exceeds `seq_threshold`. Because MLP layers are point-wise across
tokens, the output is mathematically identical to unchunked execution while
cutting peak activation VRAM by ~chunks x on high-resolution (e.g. 1080P) runs.
"""
import functools
import torch


def _make_chunked_forward(orig_forward, chunks, seq_threshold):
    base_forward = getattr(orig_forward, "_orig_forward", orig_forward)

    @functools.wraps(base_forward)
    def _chunked_forward(*args, **kwargs):
        if args:
            x = args[0]
            rest = args[1:]
            use_kw = False
        elif "x" in kwargs:
            x = kwargs["x"]
            rest = ()
            use_kw = True
        else:
            return base_forward(*args, **kwargs)

        if not isinstance(x, torch.Tensor) or x.ndim < 2:
            return base_forward(*args, **kwargs)

        seq_len = x.shape[-2]
        if chunks <= 1 or seq_len <= seq_threshold:
            return base_forward(*args, **kwargs)

        step = ((seq_len + chunks - 1) // chunks + 63) // 64 * 64
        step = max(64, step)
        if step >= seq_len:
            return base_forward(*args, **kwargs)

        def call_slice(x_slice):
            if use_kw:
                kw = dict(kwargs)
                kw["x"] = x_slice
                return base_forward(**kw)
            return base_forward(x_slice, *rest, **kwargs)

        first_len = min(step, seq_len)
        y0 = call_slice(x.narrow(-2, 0, first_len).contiguous())
        out_shape = list(y0.shape)
        out_shape[-2] = seq_len
        out = torch.empty(out_shape, dtype=y0.dtype, device=y0.device)
        out.narrow(-2, 0, first_len).copy_(y0)
        del y0

        for start in range(first_len, seq_len, step):
            length = min(step, seq_len - start)
            yi = call_slice(x.narrow(-2, start, length).contiguous())
            out.narrow(-2, start, length).copy_(yi)
            del yi
        return out

    _chunked_forward._is_h3_chunk_ffn = True
    _chunked_forward._orig_forward = base_forward
    return _chunked_forward


def _should_enable_chunk_ffn(max_vram_gib=28.0):
    try:
        if torch.cuda.is_available():
            total = torch.cuda.get_device_properties(0).total_memory
            if total >= max_vram_gib * (1024 ** 3):
                return False
    except Exception:
        pass
    return True


class MiniMaxChunkFeedForward:
    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "model": ("MODEL",),
                "chunks": ("INT", {"default": 2, "min": 1, "max": 64, "step": 1}),
                "seq_threshold": ("INT", {"default": 24576, "min": 0, "max": 1000000, "step": 64}),
            }
        }

    RETURN_TYPES = ("MODEL",)
    FUNCTION = "patch"
    CATEGORY = "minimax"

    def patch(self, model, chunks=2, seq_threshold=24576):
        chunks = int(chunks)
        seq_threshold = int(seq_threshold)
        if chunks <= 1 or not _should_enable_chunk_ffn():
            return (model,)
        m = model.clone()
        diffusion_model = m.get_model_object("diffusion_model")
        blocks = getattr(diffusion_model, "blocks", None)
        if blocks is None:
            return (m,)
        for i, block in enumerate(blocks):
            mlp = getattr(block, "mlp", None)
            orig_forward = getattr(mlp, "forward", None)
            if orig_forward is None:
                continue
            m.add_object_patch(
                f"diffusion_model.blocks.{i}.mlp.forward",
                _make_chunked_forward(orig_forward, chunks, seq_threshold),
            )
        return (m,)


_already_registered = False
try:
    import nodes  # type: ignore
    _already_registered = "MiniMaxChunkFeedForward" in getattr(nodes, "NODE_CLASS_MAPPINGS", {})
except Exception:
    pass

if _already_registered:
    NODE_CLASS_MAPPINGS = {}
    NODE_DISPLAY_NAME_MAPPINGS = {}
else:
    NODE_CLASS_MAPPINGS = {
        "MiniMaxChunkFeedForward": MiniMaxChunkFeedForward,
    }
    NODE_DISPLAY_NAME_MAPPINGS = {
        "MiniMaxChunkFeedForward": "MiniMax H3 Chunk FeedForward",
    }
'''

def ensure_chunk_ffn_node():
    if not (COMFY / 'main.py').is_file():
        return False
    src_file = APP.parent / 'tools' / 'h3_chunk_ffn.py'
    src = src_file.read_text(encoding='utf-8') if src_file.is_file() else H3_CHUNK_FFN_SRC
    dest = COMFY / 'custom_nodes' / 'h3_chunk_ffn' / '__init__.py'
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.is_file():
        try:
            if dest.read_text(encoding='utf-8') == src:
                return False
        except OSError:
            pass
    tmp = dest.with_suffix('.tmp')
    tmp.write_text(src, encoding='utf-8')
    tmp.replace(dest)
    return True

def comfy_env():
    env = os.environ.copy()
    cur = [p.strip() for p in env.get('PYTORCH_CUDA_ALLOC_CONF', '').split(',') if p.strip()]
    if not any(p.startswith('expandable_segments:') for p in cur):
        cur.append('expandable_segments:True')
    env['PYTORCH_CUDA_ALLOC_CONF'] = ','.join(cur)
    return env

def update(**kw):
    with MUTEX:
        STATE.update(kw)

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

_RESTART_BACKOFF = {}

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

def process_signature(pid):
    try:
        stat = pathlib.Path('/proc/%d/stat' % pid).read_text().rsplit(')', 1)[1].split()
        if stat[0] == 'Z':
            return None
        command = pathlib.Path('/proc/%d/cmdline' % pid).read_bytes().hex()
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
            signature = process_signature(proc.pid)
            if signature:
                records[name] = {'pid': proc.pid, 'signature': signature}
        atomic(ROOT / 'processes.json', records)

def adopt_processes():
    path = ROOT / 'processes.json'
    if not path.exists():
        return
    with MUTEX:
        for name, entry in json.loads(path.read_text()).items():
            if name in {'installer','comfyui','toybox','tunnel'} and process_signature(entry['pid']) == entry['signature']:
                PROCS[name] = AdoptedProcess(entry['pid'], entry['signature'])

def fetch(url):
    with urllib.request.urlopen(url, timeout=8) as r:
        return json.load(r)

def run(args, cwd=None):
    if CANCEL.is_set():
        raise RuntimeError('Deployment cancelled for shutdown')
    p = subprocess.Popen(args, cwd=cwd)
    with MUTEX:
        PROCS['installer'] = p
    persist_processes()
    result = p.wait()
    with MUTEX:
        PROCS.pop('installer', None)
    persist_processes()
    if result:
        raise RuntimeError('Installation command failed (exit %d)' % result)
    if CANCEL.is_set():
        raise RuntimeError('Deployment cancelled for shutdown')

def clone(repo, dest):
    dest = pathlib.Path(dest)
    if not (dest / '.git').is_dir():
        run(['git', 'init', str(dest)])
        run(['git', '-C', str(dest), 'remote', 'add', 'origin', 'https://github.com/' + repo + '.git'])
    run(['git', '-C', str(dest), 'fetch', '--depth', '1', 'origin', LOCK['repos'][repo]])
    run(['git', '-C', str(dest), 'checkout', '--detach', LOCK['repos'][repo]])

def repo_matches(dest, commit):
    dest = pathlib.Path(dest)
    if not (dest / '.git').is_dir():
        return False
    try:
        head = subprocess.check_output(['git', '-C', str(dest), 'rev-parse', 'HEAD'], stderr=subprocess.DEVNULL, text=True).strip()
        return head == commit
    except Exception:
        return False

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
        with open(ROOT / (name + '.log'), 'a') as log_fp:
            PROCS[name] = subprocess.Popen(args, cwd=cwd, env=env, stdout=log_fp, stderr=subprocess.STDOUT, start_new_session=True)
        _reset_restart_backoff(name)
    persist_processes()

def wait_http(url):
    for _ in range(180):
        if CANCEL.is_set():
            raise RuntimeError('Deployment cancelled for shutdown')
        try:
            fetch(url)
            return
        except Exception:
            time.sleep(2)
    raise RuntimeError('Service readiness timed out')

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

def digest(path, kind='sha256'):
    h = hashlib.new(kind)
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(4 * 1024 * 1024), b''):
            h.update(chunk)
    return h.hexdigest()

def compute_web_sig():
    """Hash toybox version and wrapper scripts so same-version tunnel switches keep toybox running."""
    h = hashlib.sha256()
    h.update(str(LOCK.get('toybox', '')).encode('utf-8'))
    for name in ('web_runner.py', 'toybox_auth.py', 'toybox_openai.py'):
        p = ROOT / name
        h.update(b'\0' + name.encode('utf-8') + b'\0')
        if p.is_file():
            h.update(p.read_bytes())
    return h.hexdigest()

def restore():
    meta = ROOT / 'restore.json'
    if not meta.exists():
        return
    record = json.loads(meta.read_text())
    archive = ROOT / 'restore.tar.gz'
    with archive.open('wb') as out:
        for i in range(record['parts']):
            part = ROOT / ('restore.part%06d' % i)
            with part.open('rb') as f:
                shutil.copyfileobj(f, out)
    if digest(archive, 'md5') != record['md5']:
        raise RuntimeError('Restore checksum mismatch')
    with tarfile.open(archive, 'r:gz') as t:
        for member in t.getmembers():
            target = (DATA / member.name).resolve()
            if DATA.resolve() not in target.parents or not (member.isfile() or member.isdir()):
                raise RuntimeError('Unsafe archive member')
        t.extractall(DATA, filter='data')
    archive.unlink()
    for i in range(record['parts']):
        (ROOT / ('restore.part%06d' % i)).unlink(missing_ok=True)
    meta.unlink()

def deploy():
    global DEPLOYING
    try:
        PROGRESS.set(phase='preparing')
        previous = PROCS.get('installer')
        while previous and previous.poll() is None:
            if CANCEL.is_set():
                raise RuntimeError('Cancelled while recovering installer')
            time.sleep(2)
        # Probe in a child so installing a new torch does not leave stale modules loaded.
        check = "import torch,shutil,subprocess; assert torch.cuda.is_available(),'GPU missing'; assert torch.cuda.get_device_capability(0)>=(8,0),'Unsupported GPU'; assert int(subprocess.check_output(['nvidia-smi','--query-gpu=driver_version','--format=csv,noheader']).decode().split('.')[0])>=580,'Driver needs 580+'; assert shutil.disk_usage('/content').free>=72*2**30,'Need 72 GiB free'"
        installed_file = ROOT / 'installed.json'
        already_installed = installed_file.exists()
        installed_version = ''
        if already_installed:
            try:
                installed_version = json.loads(installed_file.read_text()).get('version', '')
            except Exception:
                installed_version = ''
        comfy_changed = False
        toybox_changed = False
        tunnel_changed = False
        if not already_installed:
            run([sys.executable, '-c', check])
            PROGRESS.set(phase='repositories')
            update(message='Installing pinned ComfyUI and extensions')
            clone('Comfy-Org/ComfyUI', COMFY)
            for repo, name in [('T8mars/comfyui-minimax-h3-audio-T8', 'minimax-h3-audio-t8'), ('facok/comfyui-SelfLift', 'comfyui-SelfLift'), ('NikoDemon80/ComfyUI-H3-Motion-Context', 'ComfyUI-H3-Motion-Context')]:
                clone(repo, COMFY / 'custom_nodes' / name)
            clone('T8mars/comfyui-minimax-h3-prompt-enhancer-T8', ROOT / 'enhancer')
            clone('shaoyun/minimax-h3-colab', APP.parent)
            PROGRESS.set(phase='dependencies')
            pip = LOCK['pip']
            run([sys.executable, '-m', 'pip', 'install', 'torch==' + pip['torch'], 'torchvision==' + pip['torchvision'], 'torchaudio==' + pip['torchaudio'], '--index-url', 'https://download.pytorch.org/whl/cu130'])
            constraints = ROOT / 'constraints.txt'
            constraints.write_text('\n'.join(k + '==' + v for k, v in pip.items()) + '\n')
            run([sys.executable, '-m', 'pip', 'install', '-c', str(constraints), '-r', str(COMFY / 'requirements.txt'), 'huggingface-hub==' + pip['huggingface-hub'], 'hf-xet==' + pip['hf-xet']])
            # Downloads happen in a separate process after pip, with immutable HF revisions.
            downloader = ROOT / 'download.py'
            update(message='Downloading and verifying 16 model files; see deployment log')
            run([sys.executable, '-u', str(downloader)])
            PROGRESS.value.update(json.loads((ROOT/'progress.json').read_text()))
            PROGRESS.set(phase='tunnel_setup')
            cf = ROOT / 'cloudflared'
            expected_cf = LOCK['cloudflared'].get('sha256')
            if not expected_cf:
                raise RuntimeError('cloudflared checksum missing')
            download_file_atomic(LOCK['cloudflared']['url'], cf, expected_sha256=expected_cf, executable=True)
            atomic(installed_file, {'version': LOCK['toybox']})
        else:
            for repo, dest in [
                ('Comfy-Org/ComfyUI', COMFY),
                ('T8mars/comfyui-minimax-h3-audio-T8', COMFY / 'custom_nodes' / 'minimax-h3-audio-t8'),
                ('facok/comfyui-SelfLift', COMFY / 'custom_nodes' / 'comfyui-SelfLift'),
                ('NikoDemon80/ComfyUI-H3-Motion-Context', COMFY / 'custom_nodes' / 'ComfyUI-H3-Motion-Context'),
            ]:
                if not repo_matches(dest, LOCK['repos'][repo]):
                    PROGRESS.set(phase='repositories')
                    update(stage='installing', message='Updating pinned repositories')
                    clone(repo, dest)
                    comfy_changed = True
            for repo, dest in [
                ('T8mars/comfyui-minimax-h3-prompt-enhancer-T8', ROOT / 'enhancer'),
                ('shaoyun/minimax-h3-colab', APP.parent),
            ]:
                if not repo_matches(dest, LOCK['repos'][repo]):
                    PROGRESS.set(phase='repositories')
                    update(stage='installing', message='Updating Toybox to pinned version')
                    clone(repo, dest)
                    toybox_changed = True
            cf = ROOT / 'cloudflared'
            expected_cf = LOCK['cloudflared'].get('sha256')
            if not cf.exists() or not expected_cf or digest(cf) != expected_cf:
                PROGRESS.set(phase='tunnel_setup')
                if not expected_cf:
                    raise RuntimeError('cloudflared checksum missing')
                download_file_atomic(LOCK['cloudflared']['url'], cf, expected_sha256=expected_cf, executable=True)
                tunnel_changed = True
            if installed_version != LOCK['toybox']:
                toybox_changed = True
                atomic(installed_file, {'version': LOCK['toybox']})
        PROGRESS.set(phase='restoring')
        restore()
        (DATA / 'output' / 'H3Toybox').mkdir(parents=True, exist_ok=True)
        (COMFY / 'input').mkdir(exist_ok=True)
        cfg_path = DATA / 'config.json'
        cfg = json.loads(cfg_path.read_text()) if cfg_path.exists() else {}
        cfg.update(comfy_url='http://127.0.0.1:8188', comfy_input_dir=str(COMFY / 'input'), skills_dir=str(ROOT / 'enhancer/directional_skills'), free_after_rewrite=True)
        cfg['image'] = dict(cfg.get('image') or {}, engine='ph3', installed=True)
        cfg['agent'] = dict(cfg.get('agent') or {}, provider=(cfg.get('agent') or {}).get('provider', 'gemini'))
        atomic(cfg_path, cfg)
        if ensure_chunk_ffn_node():
            comfy_changed = True
        PROGRESS.set(phase='starting_engine')
        update(stage='starting', message='Starting ComfyUI')
        if comfy_changed:
            stop_proc('comfyui')
        spawn('comfyui', [sys.executable, 'main.py', '--listen', '127.0.0.1', '--port', '8188', '--output-directory', str(DATA / 'output')], cwd=COMFY, env=comfy_env())
        wait_http('http://127.0.0.1:8188/system_stats')
        PROGRESS.set(phase='starting_web')
        web_sig_file = ROOT / 'web.sig'
        prev_web_sig = web_sig_file.read_text(encoding='utf-8').strip() if web_sig_file.exists() else None
        web_sig = compute_web_sig()
        if already_installed and (toybox_changed or (prev_web_sig is not None and prev_web_sig != web_sig)):
            stop_proc('toybox')
        web_sig_file.write_text(web_sig, encoding='utf-8')
        spawn('toybox', [sys.executable, str(ROOT / 'web_runner.py')], cwd=APP, env=dict(os.environ, H3TOYBOX_PORT='8190', H3TOYBOX_DATA=str(DATA), H3TOYBOX_SECRETS=str(ROOT / 'secrets.json')))
        wait_http('http://127.0.0.1:8190/api/config')
        start_tunnel(force_restart=tunnel_changed)
        PROGRESS.set(phase='ready')
        update(stage='online', message='Services are ready')
    except Exception as exc:
        # Do not include exception strings with potentially sensitive URLs or credentials.
        PROGRESS.set(phase='error')
        print('Deployment failed:', type(exc).__name__, flush=True)
        update(stage='failed', message='Deployment failed; inspect deployment log')
    finally:
        DEPLOYING = False

def proc_start_epoch(name):
    """Return Unix epoch seconds when a running managed child started, or None when unavailable."""
    proc = PROCS.get(name)
    if not proc or proc.poll() is not None:
        return None
    try:
        btime = None
        for line in pathlib.Path('/proc/stat').read_text().splitlines():
            if line.startswith('btime '):
                btime = int(line.split()[1])
                break
        if btime is None:
            return None
        stat = pathlib.Path('/proc/%d/stat' % proc.pid).read_text().rsplit(')', 1)[1].split()
        clk = os.sysconf('SC_CLK_TCK')
        if clk <= 0:
            return None
        return btime + int(stat[19]) / float(clk)
    except Exception:
        return None

def is_busy():
    jobs = fetch('http://127.0.0.1:8190/api/jobs')
    q = fetch('http://127.0.0.1:8188/queue')
    agents = fetch('http://127.0.0.1:8190/api/agent/runs')
    if not isinstance(q, dict) or not isinstance(q.get('queue_running'), list) or not isinstance(q.get('queue_pending'), list) or not isinstance(jobs, list) or not isinstance(agents, list):
        raise RuntimeError('Unknown queue schema')
    if q['queue_running'] or q['queue_pending']:
        return True
    comfy_ids = {item[1] for item in (q['queue_running'] + q['queue_pending']) if isinstance(item, list) and len(item) > 1 and isinstance(item[1], str)}
    now = time.time()
    toybox_started = proc_start_epoch('toybox')
    job_done = {'done', 'error', 'cancelled', 'stopped'}
    agent_done = {'done', 'error', 'stopped', 'cancelled'}
    agent_active = {'queued', 'planning', 'rewriting', 'generating', 'revising'}
    for j in jobs:
        if not isinstance(j, dict):
            return True
        st = j.get('status')
        if st in job_done:
            continue
        if st in {'queued', 'running'}:
            if j.get('id') in comfy_ids:
                return True
            created = j.get('created')
            if not isinstance(created, (int, float)) or isinstance(created, bool) or now - created < 120:
                return True
            continue
        if st == 'joining':
            finished = j.get('finished')
            if not isinstance(finished, (int, float)) or isinstance(finished, bool):
                return True
            if toybox_started is not None and finished < toybox_started - 5:
                continue
            if now - finished < 900:
                return True
            continue
        return True
    for a in agents:
        if not isinstance(a, dict):
            return True
        st = a.get('status')
        if st in agent_done:
            continue
        # Active agent threads live only in toybox memory; records older than process start are orphans.
        if st in agent_active and toybox_started is not None:
            ts_values = []
            created = a.get('created')
            if isinstance(created, (int, float)) and not isinstance(created, bool):
                ts_values.append(float(created))
            for entry in a.get('log') or []:
                if isinstance(entry, (list, tuple)) and entry and isinstance(entry[0], (int, float)) and not isinstance(entry[0], bool):
                    ts_values.append(float(entry[0]))
            if ts_values and max(ts_values) < toybox_started - 5:
                continue
        return True
    return False

def clean_config(v):
    if isinstance(v, dict):
        return {k: clean_config(val) for k, val in v.items() if not re.search(r'(api.?key|token|secret|password)', k, re.I)}
    if isinstance(v, list):
        return [clean_config(x) for x in v]
    return v

def snapshot(nonce):
    (ROOT / 'frozen').touch()
    try:
        with open(ROOT / 'admission.lock', 'a') as admission:
            fcntl.flock(admission, fcntl.LOCK_EX)
            if STATE['stage'] != 'failed' and is_busy():
                raise RuntimeError('Queue changed during shutdown; keep waiting')
            return snapshot_locked(nonce)
    except Exception:
        (ROOT / 'frozen').unlink(missing_ok=True)
        raise

def snapshot_locked(nonce):
    path = ROOT / ('backup-' + nonce + '.tar.gz')
    update(stage='backing_up', message='Creating consistent backup')
    # The web wrapper blocks all mutation while snapshotting, queue was checked idle.
    (ROOT / 'frozen').touch()
    tmp_config = ROOT / 'safe-config.json'
    cfg = json.loads((DATA / 'config.json').read_text()) if (DATA / 'config.json').exists() else {}
    atomic(tmp_config, clean_config(cfg))
    with tarfile.open(path.with_suffix('.partial'), 'w:gz') as tar:
        for p in sorted(DATA.rglob('*')):
            rel = p.relative_to(DATA)
            if p.is_symlink() or not p.is_file() or any(re.search(r'(secret|token|password|api.?key)', x, re.I) for x in rel.parts) or str(rel) == 'config.json':
                continue
            tar.add(p, arcname=str(rel), recursive=False)
        tar.add(tmp_config, arcname='config.json')
    path.with_suffix('.partial').replace(path)
    update(stage='backup_ready', backup={'file': path.name, 'size': path.stat().st_size, 'md5': digest(path, 'md5'), 'nonce': nonce}, message='Waiting for verified Google Drive upload')

if __name__ == '__main__':
    # An advisory lock prevents duplicate supervisors if a bootstrap response is lost.
    import fcntl
    lockfile = open(ROOT / 'supervisor.lock', 'a')
    try:
        fcntl.flock(lockfile, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        sys.exit(0)
    adopt_processes()
    threading.Thread(target=deploy, daemon=True).start()
    last_command = ''
    snapshot_nonce = ''
    stop_requested = False
    try:
        initial_cmd = json.loads((ROOT / 'command.json').read_text()) if (ROOT / 'command.json').exists() else {}
        if initial_cmd.get('action') == 'stop_supervisor':
            last_command = initial_cmd.get('nonce', '')
    except Exception:
        pass
    while True:
        try:
            command_file = ROOT / 'command.json'
            cmd = json.loads(command_file.read_text()) if command_file.exists() else {}
            if cmd.get('nonce') != last_command:
                last_command = cmd.get('nonce')
                if cmd.get('action') == 'drain':
                    DRAIN.touch()
                    if DEPLOYING:
                        CANCEL.set()
                        p = PROCS.get('installer')
                        if p and p.poll() is None:
                            p.terminate()
                elif cmd.get('action') == 'backup':
                    DRAIN.touch()
                elif cmd.get('action') == 'resume':
                    if CANCEL.is_set():
                        raise RuntimeError('Cancelled deployment cannot resume automatically')
                    DRAIN.unlink(missing_ok=True)
                    (ROOT / 'frozen').unlink(missing_ok=True)
                    snapshot_nonce = ''
                    update(backup=None)
                elif cmd.get('action') == 'stop_supervisor':
                    if DEPLOYING:
                        CANCEL.set()
                        p = PROCS.get('installer')
                        if p and p.poll() is None:
                            p.terminate()
                        stop_requested = True
                    else:
                        sys.exit(0)
                elif cmd.get('action') == 'reload_tunnel':
                    if not DEPLOYING and not DRAIN.exists():
                        start_tunnel(force_restart=True)
                        check_tunnel_url()
            if not DEPLOYING:
                if stop_requested:
                    sys.exit(0)
                if STATE['stage'] == 'failed':
                    # Failed partial installs can contain outputs after restore; drain stops running procs.
                    if DRAIN.exists():
                        for k in ('comfyui', 'toybox'):
                            stop_proc(k)
                    with MUTEX:
                        busy = any(p.poll() is None for k, p in PROCS.items() if k in {'comfyui', 'toybox'})
                    update(busy=busy)
                else:
                    try:
                        busy = is_busy()
                        update(busy=busy, health=True)
                    except Exception:
                        busy = True
                        update(busy=True, health=False, message='Service health unknown; shutdown blocked')
                if DRAIN.exists() and not busy:
                    if STATE['stage'] != 'backup_ready':
                        update(stage='draining')
                    if cmd.get('action') == 'backup' and cmd.get('nonce') != snapshot_nonce:
                        snapshot(cmd['nonce'])
                        snapshot_nonce = cmd['nonce']
                elif not DRAIN.exists() and STATE['stage'] not in {'failed'}:
                    # Only restart owned processes when a healthy, installed deployment exists.
                    if not CANCEL.is_set():
                        if _should_restart_dead('comfyui', PROCS.get('comfyui')):
                            spawn('comfyui', [sys.executable, 'main.py', '--listen', '127.0.0.1', '--port', '8188', '--output-directory', str(DATA/'output')], cwd=COMFY, env=comfy_env())
                        if _should_restart_dead('toybox', PROCS.get('toybox')):
                            spawn('toybox', [sys.executable, str(ROOT / 'web_runner.py')], cwd=APP, env=dict(os.environ,H3TOYBOX_PORT='8190',H3TOYBOX_DATA=str(DATA),H3TOYBOX_SECRETS=str(ROOT/'secrets.json')))
                        if _should_restart_dead('tunnel', PROCS.get('tunnel')):
                            start_tunnel(force_restart=False)
            check_tunnel_url()
        except Exception as exc:
            print('Supervisor operation failed:', type(exc).__name__, flush=True)
            update(message='Supervisor operation failed; shutdown blocked', busy=True)
        update(heartbeat=time.time())
        with MUTEX:
            atomic(ROOT / 'state.json', dict(STATE))
        time.sleep(5)
