"""ColabStudio unified image generation supervisor for MiniMax-H3-Image, Qwen-Image-2.1, and Z-Image-Turbo."""
import fcntl
import hashlib
import json
import os
import pathlib
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request

from studio_progress import ProgressReporter
try:
    from download import aria2_hf_download
except ImportError:
    from toybox_download import aria2_hf_download

ROOT = pathlib.Path(__file__).resolve().parent
TRY = re.compile(r'https://[a-z0-9-]+\.trycloudflare\.com')
_SECRET_QUERY_RE = re.compile(r'([?&](?:api_key|token|key)=)[^&\s#]+', re.I)
_TOYBOX_TOKEN_RE = re.compile(r'\bsk-toybox-[A-Za-z0-9_-]+\b')
_H3_TE_SHARD_RE = re.compile(r'^text_encoder/model-(\d{5})-of-00014\.safetensors$')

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


def get_models_root():
    override = (os.environ.get('COLABSTUDIO_MODELS_ROOT') or '').strip()
    if override:
        return pathlib.Path(override)
    if os.path.exists('/content'):
        return pathlib.Path('/content/models')
    return ROOT / 'models'


def get_drive_model_roots():
    override = (os.environ.get('COLABSTUDIO_DRIVE_MODEL_ROOTS') or '').strip()
    if override:
        return [pathlib.Path(p) for p in override.split(os.pathsep) if p.strip()]
    roots = []
    for cand in ('/content/drive/MyDrive/EasyColab_Models', '/content/drive/MyDrive/Aevix_Models'):
        p = pathlib.Path(cand)
        if p.is_dir():
            roots.append(p)
    return roots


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
DEFAULT_SVC = LOCK.get('service_type') or CFG.get('service_type') or 'h3image'
STATE = {
    'owner': CFG.get('id', ''),
    'binding': CFG.get('binding', ''),
    'version': VERSION,
    'service_type': DEFAULT_SVC,
    'stage': 'installing',
    'message': f'Preparing {DEFAULT_SVC} environment',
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
        svc_type = dep.get('service_type') or lock.get('service_type') or STATE.get('service_type') or DEFAULT_SVC
        payload = dict(
            STATE,
            owner=dep.get('id', STATE.get('owner', '')),
            binding=dep.get('binding', STATE.get('binding', '')),
            version=lock.get('version', VERSION),
            service_type=svc_type,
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


def _get_system_ram_gb():
    try:
        meminfo = pathlib.Path('/proc/meminfo').read_text(encoding='utf-8')
        vals = {}
        for line in meminfo.splitlines():
            k, _, rest = line.partition(':')
            parts = rest.strip().split()
            if parts and parts[0].isdigit():
                vals[k] = int(parts[0]) * 1024
        tot = vals.get('MemTotal', 0) / (1024 ** 3)
        avail = vals.get('MemAvailable', vals.get('MemFree', 0)) / (1024 ** 3)
        return tot, avail
    except Exception:
        return 0.0, 0.0


def _detect_gpu_vram_gb():
    try:
        import torch
        if torch.cuda.is_available():
            return torch.cuda.mem_get_info('cuda')[1] / (1024 ** 3)
    except Exception:
        pass
    try:
        out = subprocess.check_output(
            ['nvidia-smi', '--query-gpu=memory.total', '--format=csv,noheader,nounits'],
            text=True,
            timeout=5,
        )
        first = (out.strip().splitlines() or [''])[0].strip()
        if first.isdigit():
            return int(first) / 1024.0
    except Exception:
        pass
    return None


def _gateway_env(models_root=None):
    mroot = str(models_root or get_models_root())
    env = dict(
        os.environ,
        COLABSTUDIO_GATEWAY_PORT='8190',
        COLABSTUDIO_MODELS_ROOT=mroot,
        DIFFSYNTH_MODEL_BASE_PATH=mroot,
    )
    tot_ram, _ = _get_system_ram_gb()
    if tot_ram >= 48.0:
        env['DIFFSYNTH_DISK_MAP_BUFFER_SIZE'] = str(80 * 10**9)
    return env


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


def digest(path, reporter=None):
    h = hashlib.sha256()
    count = 0
    with pathlib.Path(path).open('rb') as fd:
        for blk in iter(lambda: fd.read(4 * 1024 * 1024), b''):
            if CANCEL.is_set():
                raise RuntimeError('Cancelled during checksum verification')
            h.update(blk)
            count += len(blk)
            if reporter is not None:
                reporter.advance(count)
    return h.hexdigest()


def download_file_atomic(url, dst, expected_sha256, timeout=180, executable=False, reporter=None):
    if not expected_sha256:
        raise RuntimeError(f'Expected sha256 missing for {pathlib.Path(dst).name}')
    dst = pathlib.Path(dst)
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(f'.{dst.name}.{os.getpid()}.{threading.get_ident()}.tmp')
    h = hashlib.sha256()
    written = 0
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers={'User-Agent': 'ColabStudio/1.0'}), timeout=timeout) as resp:
            with tmp.open('wb') as fd:
                while True:
                    if CANCEL.is_set():
                        raise RuntimeError('Cancelled during download')
                    blk = resp.read(1024 * 1024)
                    if not blk:
                        break
                    fd.write(blk)
                    h.update(blk)
                    written += len(blk)
                    if reporter is not None:
                        reporter.advance(written)
        if h.hexdigest() != str(expected_sha256).lower():
            raise RuntimeError(f'sha256 mismatch for {dst.name}')
        if executable:
            tmp.chmod(0o755)
        tmp.replace(dst)
    finally:
        tmp.unlink(missing_ok=True)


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


def find_existing_weight(service_type, repo, rel_file, models_root=None, drive_roots=None):
    """Resolve existing model shard from local models root, shared MiniMax-H3 encoders, or Drive mirrors."""
    mroot = pathlib.Path(models_root) if models_root is not None else get_models_root()
    droots = [pathlib.Path(d) for d in drive_roots] if drive_roots is not None else get_drive_model_roots()

    candidates = [mroot / repo / rel_file]
    for droot in droots:
        candidates.append(droot / repo / rel_file)

    # Zero-copy encoder sharing between MiniMax-H3 (FL2VA/Ref2VA) and MiniMax-H3-Image (~66.7 GB saved).
    if service_type == 'h3image' and _H3_TE_SHARD_RE.match(rel_file):
        for prefix in ('FL2VA', 'Ref2VA'):
            candidates.append(mroot / 'MiniMaxAI' / 'MiniMax-H3' / prefix / rel_file)
            for droot in droots:
                candidates.append(droot / 'MiniMaxAI' / 'MiniMax-H3' / prefix / rel_file)

    for cand in candidates:
        try:
            if cand.is_file() and cand.stat().st_size > 64 * 1024:
                return str(cand)
        except OSError:
            continue
    return None


def _progress_file_label(rel_fn):
    """Sanitize lockfile relative path so progress.json CurrentFile never contains / or \\."""
    return str(rel_fn or '').replace('/', '_').replace('\\', '_').replace('\r', '').replace('\n', '')


def _probe_hf_repo_file_sizes(repo, token=''):
    base_headers = {'User-Agent': 'ColabStudio/1.0', 'Accept': 'application/json'}
    sizes = {}
    for host in ('https://huggingface.co', 'https://hf-mirror.com'):
        try:
            headers = dict(base_headers)
            if token and host == 'https://huggingface.co':
                headers['Authorization'] = f'Bearer {token}'
            req = urllib.request.Request(f'{host}/api/models/{repo}?blobs=true', headers=headers)
            with urllib.request.urlopen(req, timeout=12) as resp:
                data = json.loads(resp.read().decode('utf-8'))
            for sib in data.get('siblings') or []:
                if not isinstance(sib, dict):
                    continue
                fname = str(sib.get('rfilename') or '').strip()
                lfs = sib.get('lfs') if isinstance(sib.get('lfs'), dict) else {}
                sz = int(sib.get('size') or lfs.get('size') or 0)
                if fname and sz > 0:
                    sizes[fname] = sz
            if sizes:
                return sizes
        except Exception:
            continue
    return sizes


def preflight_vram_and_disk(lock, models_root, drive_roots=None, probe_sizes=None, vram_gb=None, free_disk_gib=None, avail_ram_gb=None):
    """Validate GPU VRAM and available local disk space before downloading 30-135 GB weights."""
    min_vram = float(lock.get('min_vram_gib') or 0.0)
    detected_vram = vram_gb if vram_gb is not None else _detect_gpu_vram_gb()
    if detected_vram is not None and min_vram > 0 and float(detected_vram) + 0.5 < min_vram:
        raise RuntimeError(
            f"当前 GPU 显存 ({float(detected_vram):.1f} GiB) 低于最低要求 ({min_vram:.1f} GiB)，已取消下载。"
        )

    service_type = str(lock.get('service_type') or DEFAULT_SVC)
    repo = str(lock.get('repo') or '')
    files = list(lock.get('files') or [])
    mroot = pathlib.Path(models_root)
    mroot.mkdir(parents=True, exist_ok=True)
    probe_sizes = probe_sizes or {}

    fallback_total = int(float(lock.get('approx_size_gb') or 30.0) * (1024 ** 3))
    per_file_fallback = max(1, fallback_total // max(1, len(files)))
    missing_bytes = 0
    for rel_fn in files:
        existing = find_existing_weight(service_type, repo, rel_fn, models_root=mroot, drive_roots=drive_roots)
        expected_sz = int(probe_sizes.get(rel_fn) or 0)
        if existing and (expected_sz <= 0 or os.path.getsize(existing) == expected_sz):
            continue
        missing_bytes += expected_sz or per_file_fallback

    if free_disk_gib is None:
        free_bytes = shutil.disk_usage(mroot).free
    else:
        free_bytes = int(float(free_disk_gib) * (1024 ** 3))

    reserve_gib = 8.0
    if avail_ram_gb is None:
        _, avail_ram_gb = _get_system_ram_gb()
    # Unshared H3-Image on <132 GB RAM needs extra local disk reserve for group offloading / runtime cache.
    if service_type == 'h3image' and avail_ram_gb > 0 and avail_ram_gb < 132.0:
        reserve_gib = max(reserve_gib, 12.0)

    needed_bytes = missing_bytes + int(reserve_gib * (1024 ** 3))
    if free_bytes < needed_bytes:
        raise RuntimeError(
            f"本地磁盘可用空间 ({free_bytes / (1024 ** 3):.1f} GiB) 不足以容纳待下载权重与安全余量 "
            f"(约需 {needed_bytes / (1024 ** 3):.1f} GiB)。"
        )


def ensure_runtime_deps(lock):
    engine = str(lock.get('engine') or '')
    PROGRESS.set(phase='dependencies')
    update(stage='installing', message='正在检查并安装图像推理运行时依赖...')

    if engine == 'diffusers_modular':
        check_code = (
            'from diffusers import ComponentsManager, ModularPipeline; '
            'from diffusers.modular_pipelines.minimax_h3_image import MiniMaxH3ImageModularPipeline; '
            'from PIL import Image; import huggingface_hub, accelerate, tqdm'
        )
        probe = subprocess.run([sys.executable, '-c', check_code], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if probe.returncode != 0:
            run_step([
                sys.executable, '-m', 'pip', 'install', '-q', '-U',
                'diffusers>=0.43.0', 'transformers>=4.57.0', 'accelerate', 'pillow', 'huggingface_hub', 'tqdm',
            ])
        run_step([sys.executable, '-c', check_code])
        return

    if engine == 'diffsynth_qwen_image_21':
        check_code = (
            'from diffsynth.pipelines.qwen_image_21 import QwenImage21Pipeline, ModelConfig; '
            'from PIL import Image; import huggingface_hub, transformers, accelerate, einops, tqdm'
        )
    else:
        check_code = (
            'from diffsynth.pipelines.z_image import ZImagePipeline, ModelConfig; '
            'from PIL import Image; import huggingface_hub, transformers, accelerate, einops, tqdm'
        )

    probe = subprocess.run([sys.executable, '-c', check_code], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if probe.returncode != 0:
        ds_dir = pathlib.Path('/content/DiffSynth-Studio') if os.path.exists('/content') else (ROOT / 'DiffSynth-Studio')
        if (ds_dir / '.git').exists():
            pull_res = subprocess.run(['git', '-C', str(ds_dir), 'pull', '--ff-only'], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            if pull_res.returncode != 0:
                shutil.rmtree(ds_dir, ignore_errors=True)
        if not (ds_dir / '.git').exists():
            shutil.rmtree(ds_dir, ignore_errors=True)
            run_step(['git', 'clone', '--depth', '1', 'https://github.com/modelscope/DiffSynth-Studio.git', str(ds_dir)])
        run_step([sys.executable, '-m', 'pip', 'install', '-q', '-e', str(ds_dir)])
        run_step([
            sys.executable, '-m', 'pip', 'install', '-q', '-U',
            'transformers>=4.57.0', 'accelerate', 'einops', 'qwen-vl-utils', 'modelscope', 'pillow', 'huggingface_hub', 'tqdm',
        ])
        run_step([sys.executable, '-c', check_code])


def prepare_h3image_assembled_dir(lock, models_root, assembled_dir=None, download_fn=None, drive_roots=None):
    """Build local zero-copy symlink dir for MiniMax-H3-Image, downloading only lightweight configs (~35 MB)."""
    mroot = pathlib.Path(models_root)
    asm = pathlib.Path(assembled_dir) if assembled_dir is not None else (mroot / '_assembled' / 'h3image')
    asm.mkdir(parents=True, exist_ok=True)
    droots = [pathlib.Path(d) for d in drive_roots] if drive_roots is not None else get_drive_model_roots()

    markers = list(lock.get('required_config_markers') or [])
    patterns = list(lock.get('config_patterns') or [])
    repo = str(lock.get('repo') or 'MiniMaxAI/MiniMax-H3-Image')

    def _complete(base):
        return bool(markers) and all((pathlib.Path(base) / m).exists() for m in markers)

    if not _complete(asm):
        for droot in droots:
            cfg_cache = pathlib.Path(droot) / repo / '_modular_configs'
            if _complete(cfg_cache):
                shutil.copytree(cfg_cache, asm, dirs_exist_ok=True)
                break
        if not _complete(asm):
            if download_fn is None:
                from huggingface_hub import snapshot_download
                tok = (os.environ.get('HF_TOKEN') or '').strip() or None
                snapshot_download(repo_id=repo, local_dir=str(asm), allow_patterns=patterns, token=tok)
            else:
                download_fn(repo_id=repo, local_dir=str(asm), allow_patterns=patterns)

    resolved_map = {}
    for rel_fn in lock.get('files') or []:
        found = find_existing_weight('h3image', repo, rel_fn, models_root=mroot, drive_roots=droots)
        if not found:
            raise RuntimeError(f'Missing required MiniMax-H3-Image shard: {rel_fn}')
        resolved_map[rel_fn] = found
        dst_link = asm / rel_fn
        dst_link.parent.mkdir(parents=True, exist_ok=True)
        abs_src = os.path.abspath(found)
        if os.path.lexists(dst_link):
            try:
                if os.path.islink(dst_link) and os.path.abspath(os.path.realpath(dst_link)) == abs_src and os.path.exists(dst_link):
                    continue
                dst_link.unlink()
            except OSError:
                pass
        os.symlink(abs_src, dst_link)
    return str(asm)


def ensure_weights_and_configs(lock):
    service_type = str(lock.get('service_type') or DEFAULT_SVC)
    repo = str(lock.get('repo') or '')
    files = list(lock.get('files') or [])
    if not repo or not files:
        raise RuntimeError('Invalid lock.json: missing repo or files')

    mroot = get_models_root()
    mroot.mkdir(parents=True, exist_ok=True)
    droots = get_drive_model_roots()
    hf_tok = (os.environ.get('HF_TOKEN') or '').strip()

    probe_sizes = _probe_hf_repo_file_sizes(repo, token=hf_tok)
    preflight_vram_and_disk(lock, mroot, drive_roots=droots, probe_sizes=probe_sizes)

    fallback_total = int(float(lock.get('approx_size_gb') or 30.0) * (1024 ** 3))
    per_file_fallback = max(1, fallback_total // len(files))

    resolved_sizes = []
    for rel_fn in files:
        expected_sz = int(probe_sizes.get(rel_fn) or 0)
        existing = find_existing_weight(service_type, repo, rel_fn, models_root=mroot, drive_roots=droots)
        if existing:
            ex_sz = os.path.getsize(existing)
            resolved_sizes.append(expected_sz or ex_sz)
        else:
            resolved_sizes.append(expected_sz or per_file_fallback)

    reporter = ProgressReporter(ROOT, len(files), sum(resolved_sizes))
    completed = 0
    try:
        for idx, (rel_fn, est_sz) in enumerate(zip(files, resolved_sizes), 1):
            if CANCEL.is_set():
                raise RuntimeError('Cancelled during weights download')
            safe_label = _progress_file_label(rel_fn)
            expected_sz = int(probe_sizes.get(rel_fn) or 0)
            reporter.begin_file(idx, safe_label, est_sz, completed)
            existing = find_existing_weight(service_type, repo, rel_fn, models_root=mroot, drive_roots=droots)
            if existing:
                actual_sz = os.path.getsize(existing)
                if expected_sz > 0 and actual_sz != expected_sz:
                    try:
                        pathlib.Path(existing).unlink(missing_ok=True)
                    except OSError:
                        pass
                    existing = None
                else:
                    if actual_sz != est_sz:
                        with reporter.lock:
                            reporter.value['totalBytes'] = max(1, reporter.value['totalBytes'] + (actual_sz - est_sz))
                    completed += actual_sz
                    reporter.set(
                        fileBytes=actual_sz,
                        currentBytes=actual_sz,
                        completedBytes=completed,
                        verifiedFiles=idx,
                        speedBytes=0,
                        etaSeconds=None,
                    )
                    update(stage='installing', message=f'[{idx}/{len(files)}] 复用已有权重 {safe_label}')
                    continue

            dst = mroot / repo / rel_fn
            dst.parent.mkdir(parents=True, exist_ok=True)
            update(stage='installing', message=f'[{idx}/{len(files)}] 正在下载 {safe_label}')
            ok_fast = aria2_hf_download(
                repo,
                rel_fn,
                'main',
                dst,
                expected_size=expected_sz,
                reporter=reporter,
                cancel_event=CANCEL,
            )
            if not ok_fast:
                if CANCEL.is_set():
                    raise RuntimeError('Cancelled during weights download')
                from huggingface_hub import hf_hub_download
                from tqdm.auto import tqdm
                from studio_progress import download_tqdm

                hf_hub_download(
                    repo_id=repo,
                    filename=rel_fn,
                    local_dir=str(mroot / repo),
                    token=hf_tok or None,
                    tqdm_class=download_tqdm(tqdm, reporter, cancel_event=CANCEL),
                )
            if not dst.is_file() or dst.stat().st_size <= 64 * 1024:
                dst.unlink(missing_ok=True)
                raise RuntimeError(f'Downloaded weight incomplete: {safe_label}')
            actual_sz = dst.stat().st_size
            if expected_sz > 0 and actual_sz != expected_sz:
                dst.unlink(missing_ok=True)
                raise RuntimeError(f'Downloaded weight size mismatch: {safe_label} ({actual_sz} != {expected_sz})')
            if actual_sz != est_sz:
                with reporter.lock:
                    reporter.value['totalBytes'] = max(1, reporter.value['totalBytes'] + (actual_sz - est_sz))
            completed += actual_sz
            reporter.set(
                fileBytes=actual_sz,
                currentBytes=actual_sz,
                completedBytes=completed,
                verifiedFiles=idx,
                speedBytes=0,
                etaSeconds=None,
            )

        reporter.set(phase='configs', currentFile='', currentBytes=0, fileBytes=0, speedBytes=0, etaSeconds=None)
        update(stage='installing', message=f'正在同步 {repo} 轻量配置与分词器文件...')
        if service_type == 'h3image':
            prepare_h3image_assembled_dir(lock, mroot, drive_roots=droots)
        else:
            from huggingface_hub import snapshot_download
            patterns = ['processor/*', 'scheduler/*', '*.json'] if service_type == 'qwenimage' else ['tokenizer/*', 'scheduler/*', '*.json']
            try:
                snapshot_download(
                    repo_id=repo,
                    local_dir=str(mroot / repo),
                    allow_patterns=patterns,
                    token=hf_tok or None,
                )
            except Exception:
                pass
        reporter.set(phase='download_complete', currentFile='', currentBytes=0, fileBytes=0, speedBytes=0, etaSeconds=None)
    except Exception:
        reporter.set(phase='error', currentFile='', speedBytes=0, etaSeconds=None)
        raise
    finally:
        PROGRESS.value.update(reporter.value)


def compute_web_sig():
    lock = _load_lock()
    h = hashlib.sha256()
    h.update(str(lock.get('version', '')).encode('utf-8'))
    for name in ('image_server.py', 'toybox_auth.py'):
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


def wait_http(url, timeout_s=60, proc_name=None):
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


def wait_model_loaded(url='http://127.0.0.1:8190/_studio/status', timeout_s=900, proc_name='gateway'):
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        if CANCEL.is_set():
            raise RuntimeError('Cancelled during model load')
        proc = PROCS.get(proc_name)
        if proc and proc.poll() is not None:
            raise RuntimeError('Image gateway exited during model load')
        try:
            with urllib.request.urlopen(url, timeout=5) as resp:
                if 200 <= resp.status < 300:
                    st = json.load(resp)
                    if st.get('load_error'):
                        raise RuntimeError(str(st['load_error']))
                    if st.get('model_loaded'):
                        return st
                    lbl = st.get('load_message') or st.get('mode_label')
                    if lbl:
                        update(stage='starting', message=str(lbl))
        except RuntimeError:
            raise
        except Exception:
            pass
        time.sleep(2.0)
    raise RuntimeError('Timeout waiting for image pipeline to finish loading into GPU')


def gateway_status():
    with urllib.request.urlopen('http://127.0.0.1:8190/_studio/status', timeout=3) as resp:
        st = json.load(resp)
    if not isinstance(st, dict) or not st.get('ok'):
        raise RuntimeError('Gateway status invalid')
    return st


def is_busy():
    st = gateway_status()
    return bool(st.get('busy')) or bool(st.get('loading')) or int(st.get('active_requests') or 0) > 0


def _existing_gateway_unhealthy(service_type):
    proc = PROCS.get('gateway')
    if not proc or proc.poll() is not None:
        return False
    try:
        st = gateway_status()
        if st.get('load_error'):
            return True
        if st.get('service_type') and st.get('service_type') != service_type:
            return True
        return False
    except Exception:
        return True


def deploy():
    global DEPLOYING
    try:
        dep = _load_deployment()
        lock = _load_lock()
        service_type = dep.get('service_type') or lock.get('service_type') or DEFAULT_SVC
        model_name = dep.get('model_name') or lock.get('repo') or service_type
        PROGRESS.set(phase='preparing', currentFile='')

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

        ensure_runtime_deps(lock)
        ensure_weights_and_configs(lock)
        tunnel_changed = ensure_cloudflared()
        env = _gateway_env()

        web_sig_file = ROOT / 'web.sig'
        prev_web_sig = web_sig_file.read_text(encoding='utf-8').strip() if web_sig_file.exists() else None
        web_sig = compute_web_sig()
        needs_gateway_restart = (
            prev_web_sig != web_sig
            or (already_installed and (
                installed_meta.get('version') != lock.get('version')
                or installed_meta.get('service_type') != service_type
            ))
            or _existing_gateway_unhealthy(service_type)
        )
        if needs_gateway_restart:
            stop_proc('gateway')
        web_sig_file.write_text(web_sig, encoding='utf-8')

        PROGRESS.set(phase='starting_web', currentFile='')
        update(stage='starting', message=f'正在启动 {model_name} 图像网关...')
        spawn('gateway', [sys.executable, str(ROOT / 'image_server.py')], cwd=ROOT, env=env)
        wait_http('http://127.0.0.1:8190/_studio/status', timeout_s=60, proc_name='gateway')

        PROGRESS.set(phase='loading_model', currentFile='')
        update(stage='starting', message=f'正在加载 {model_name} 至 GPU 显存...')
        st = wait_model_loaded('http://127.0.0.1:8190/_studio/status', timeout_s=900, proc_name='gateway')
        mode_label = st.get('mode_label') or f'{model_name} 在线'

        atomic(installed_file, {'version': lock.get('version', ''), 'service_type': service_type, 'model_name': model_name})
        start_tunnel(force_restart=tunnel_changed)
        check_tunnel_url()
        PROGRESS.set(phase='ready', currentFile='', speedBytes=0, etaSeconds=None)
        update(stage='online', health=True, busy=False, message=mode_label)
    except Exception as exc:
        PROGRESS.set(phase='error', currentFile='', speedBytes=0, etaSeconds=None)
        safe_err = redact_text(exc)[:240]
        print('Image service deployment failed:', type(exc).__name__, safe_err, flush=True)
        update(stage='failed', busy=False, health=False, message=f'Image service failed: {safe_err}')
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
                lock = _load_lock()
                model_name = dep.get('model_name') or lock.get('repo') or DEFAULT_SVC
                if STATE['stage'] == 'failed':
                    if DRAIN.exists():
                        stop_proc('gateway')
                    with MUTEX:
                        gw = PROCS.get('gateway')
                        busy = bool(gw and gw.poll() is None)
                    update(busy=busy)
                else:
                    gw_st = None
                    try:
                        gw_st = gateway_status()
                        req_busy = bool(gw_st.get('busy')) or bool(gw_st.get('loading')) or int(gw_st.get('active_requests') or 0) > 0
                        if gw_st.get('load_error'):
                            busy = req_busy
                            update(
                                stage='failed',
                                busy=busy,
                                health=False,
                                message=f"Model load failed: {redact_text(gw_st['load_error'])[:200]}",
                            )
                        elif gw_st.get('loading'):
                            busy = True
                            update(
                                stage='starting',
                                busy=True,
                                health=False,
                                message=str(gw_st.get('load_message') or f'正在重新加载 {model_name} 至显存...'),
                            )
                        else:
                            busy = req_busy
                            update(busy=busy, health=True)
                    except Exception:
                        with MUTEX:
                            gw = PROCS.get('gateway')
                            gw_alive = bool(gw and gw.poll() is None)
                        if DRAIN.exists() and not gw_alive:
                            busy = False
                            update(busy=False, health=False, message=f'{model_name} 网关已退出，可释放实例')
                        else:
                            busy = True
                            update(busy=True, health=False, message='Service health unknown; shutdown blocked')
                if DRAIN.exists() and not busy:
                    update(stage='draining', busy=False, message=f'{model_name} 已排空停止')
                elif not DRAIN.exists() and STATE['stage'] not in {'failed'} and not CANCEL.is_set():
                    env = _gateway_env()
                    if _should_restart_dead('gateway', PROCS.get('gateway')):
                        spawn('gateway', [sys.executable, str(ROOT / 'image_server.py')], cwd=ROOT, env=env)
                    if _should_restart_dead('tunnel', PROCS.get('tunnel')):
                        start_tunnel(force_restart=False)
                    if gw_st and not gw_st.get('loading') and not gw_st.get('load_error'):
                        update(stage='online', message=str(gw_st.get('mode_label') or f'{model_name} 在线'))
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
