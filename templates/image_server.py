"""Authenticated unified image generation server (MiniMax-H3-Image, Qwen-Image-2.1, Z-Image-Turbo) with Web UI & OpenAI Images API."""
import base64
from datetime import datetime
import email.parser
import email.policy
import fcntl
import gc
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import math
import os
import pathlib
import re
import shutil
import sys
import tempfile
import threading
import time
import types
import urllib.parse
import uuid

from toybox_auth import AccessGuard, OPENAI_CORS_HEADERS

ROOT = pathlib.Path(__file__).resolve().parent
OUTPUTS_DIR = ROOT / 'outputs'
LISTEN_PORT = int(os.environ.get('COLABSTUDIO_GATEWAY_PORT', '8190'))
MAX_REQUEST_BYTES = 64 * 1024 * 1024
MAX_FIELD_BYTES = 1024 * 1024
MAX_REF_IMAGES = 4
MAX_QUEUED_JOBS = 8
MAX_JOB_HISTORY = 50
MAX_OUTPUT_FILES = 100
_SAFE_ID_RE = re.compile(r'^[A-Za-z0-9_-]{4,64}$')
_SAFE_IMG_NAME_RE = re.compile(r'^[A-Za-z0-9._-]+\.(?:png|jpg|jpeg|webp)$')
_BOUNDARY_RE = re.compile(r'boundary=(?:"([^"]+)"|([^\s;]+))', re.I)
_SIZE_RE = re.compile(r'^\s*(\d{2,4})\s*[x×*]\s*(\d{2,4})\s*$', re.I)
_H3_TE_SHARD_RE = re.compile(r'^text_encoder/model-(\d{5})-of-00014\.safetensors$')
_SAFE_HOST_RE = re.compile(r'^[A-Za-z0-9.-]+(?::\d{1,5})?$')
_SECRET_QUERY_RE = re.compile(r'([?&](?:api_key|token|key)=)[^&\s#]+', re.I)
_TOYBOX_TOKEN_RE = re.compile(r'\bsk-toybox-[A-Za-z0-9_-]+\b')


def _redact_error(val):
    s = _TOYBOX_TOKEN_RE.sub('[REDACTED]', str(val or ''))
    return _SECRET_QUERY_RE.sub(r'\1[REDACTED]', s)[:240]


def _configure_pil_limits():
    try:
        from PIL import Image
        Image.MAX_IMAGE_PIXELS = 4096 * 4096 * 2
    except Exception:
        pass


_configure_pil_limits()

MINIMAX_H3_IMAGE_REQUIRED_MARKERS = (
    'modular_model_index.json',
    'transformer_diffusers/config.json',
    'vae_diffusers/config.json',
    'text_encoder/config.json',
    'scheduler/scheduler_config.json',
    'tokenizer/tokenizer_config.json',
    'processor/preprocessor_config.json',
)


class ReusableThreadingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


def _load_json_file(path):
    p = pathlib.Path(path)
    if p.is_file():
        try:
            d = json.loads(p.read_text(encoding='utf-8'))
            if isinstance(d, dict):
                return d
        except Exception:
            pass
    return {}


def _load_deployment():
    return _load_json_file(ROOT / 'deployment.json')


def _load_lock():
    return _load_json_file(ROOT / 'lock.json')


def _get_models_root():
    override = (os.environ.get('COLABSTUDIO_MODELS_ROOT') or '').strip()
    if override:
        return pathlib.Path(override)
    if os.path.exists('/content'):
        return pathlib.Path('/content/models')
    return ROOT / 'models'


def _get_drive_model_roots():
    override = (os.environ.get('COLABSTUDIO_DRIVE_MODEL_ROOTS') or '').strip()
    if override:
        return [pathlib.Path(p) for p in override.split(os.pathsep) if p.strip()]
    roots = []
    for cand in ('/content/drive/MyDrive/EasyColab_Models', '/content/drive/MyDrive/Aevix_Models'):
        p = pathlib.Path(cand)
        if p.is_dir():
            roots.append(p)
    return roots


def _stage_drive_file_if_needed(src_path, dst_path, reserve_gib=22.0):
    src = pathlib.Path(src_path)
    dst = pathlib.Path(dst_path)
    if not str(src).startswith('/content/drive/') or not src.is_file():
        return str(src)
    try:
        src_sz = src.stat().st_size
        if dst.is_file() and dst.stat().st_size == src_sz:
            return str(dst)
        dst.parent.mkdir(parents=True, exist_ok=True)
        free_b = shutil.disk_usage(dst.parent).free
        if free_b <= src_sz + int(reserve_gib * (1024 ** 3)):
            return str(src)
        tmp = dst.with_name(f'.{dst.name}.{os.getpid()}.{threading.get_ident()}.staging')
        with src.open('rb') as rf, tmp.open('wb') as wf:
            shutil.copyfileobj(rf, wf, length=16 * 1024 * 1024)
        tmp.replace(dst)
        return str(dst)
    except Exception:
        return str(src)


def _find_weight(service_type, repo, rel_file, stage_nvme=False):
    mroot = _get_models_root()
    droots = _get_drive_model_roots()
    cands = [mroot / repo / rel_file]
    for dr in droots:
        cands.append(dr / repo / rel_file)
    if service_type == 'h3image' and _H3_TE_SHARD_RE.match(rel_file):
        for prefix in ('FL2VA', 'Ref2VA'):
            cands.append(mroot / 'MiniMaxAI' / 'MiniMax-H3' / prefix / rel_file)
            for dr in droots:
                cands.append(dr / 'MiniMaxAI' / 'MiniMax-H3' / prefix / rel_file)
    for c in cands:
        try:
            if c.is_file() and c.stat().st_size > 64 * 1024:
                if stage_nvme and str(c).startswith('/content/drive/'):
                    return _stage_drive_file_if_needed(c, mroot / repo / rel_file)
                return str(c)
        except OSError:
            continue
    raise RuntimeError(f'未找到必需权重分片: {rel_file}')


def _trim_linux_cpu_heap():
    gc.collect()
    if sys.platform.startswith('linux'):
        try:
            import ctypes
            ctypes.CDLL('libc.so.6').malloc_trim(0)
        except Exception:
            pass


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


def _align_h3image_dims(width, height):
    w = max(512, (int(width) // 32) * 32)
    h = max(512, (int(height) // 32) * 32)
    return w, h


def _align_mult16_dims(width, height):
    w = max(256, min(4096, (int(width) // 16) * 16))
    h = max(256, min(4096, (int(height) // 16) * 16))
    return w, h


def parse_image_size(size_str, service_type):
    default_w, default_h = (2048, 2048) if service_type == 'h3image' else (1024, 1024)
    s = (size_str or '').strip().lower()
    if not s:
        return default_w, default_h
    if service_type == 'h3image':
        presets = {
            '1:1': (2048, 2048),
            '2k': (2048, 2048),
            '4k': (4096, 4096),
            '16:9': (5472, 3072),
            '9:16': (3072, 5472),
            '4:3': (4736, 3552),
            '3:4': (3552, 4736),
        }
    else:
        presets = {
            '1:1': (1024, 1024),
            '16:9': (1344, 768),
            '9:16': (768, 1344),
            '3:2': (1536, 1024),
            '2:3': (1024, 1536),
        }
    if s in presets:
        return presets[s]
    m = _SIZE_RE.match(s)
    if m:
        w = max(256, min(6144, int(m.group(1))))
        h = max(256, min(6144, int(m.group(2))))
        return w, h
    return default_w, default_h


def run_h3image_inference(active_pipe, prompt, width, height, seed, ref_images=None, oom_cls=None, on_reclaim=None):
    """Run MiniMaxH3ImageModularPipeline 6-step distilled inference with strict 32px alignment & OOM tiling retry."""
    w, h = _align_h3image_dims(width, height)
    clean_prompt = (prompt or '').strip() or 'Ultra-detailed 4K commercial photography, natural lighting, sharp focus.'
    if oom_cls is None:
        try:
            import torch
            oom_cls = torch.cuda.OutOfMemoryError
        except Exception:
            oom_cls = RuntimeError

    def _invoke(seed_val):
        gen = None
        try:
            import torch
            if hasattr(torch, 'Generator'):
                gen = torch.Generator(device='cpu').manual_seed(int(seed_val))
        except Exception:
            gen = None
        # PDD 6-step distilled pipeline must NOT receive num_inference_steps / guidance_scale / negative_prompt.
        call_kw = {
            'prompt': clean_prompt,
            'height': h,
            'width': w,
            'output': 'images',
        }
        if gen is not None:
            call_kw['generator'] = gen
        valid_refs = [im.convert('RGB') if hasattr(im, 'convert') else im for im in (ref_images or []) if im is not None]
        if valid_refs:
            call_kw['image'] = valid_refs if len(valid_refs) > 1 else valid_refs[0]
        out = active_pipe(**call_kw)
        if isinstance(out, (list, tuple)):
            return out[0]
        if hasattr(out, 'images') and out.images:
            return out.images[0]
        return out

    try:
        return _invoke(int(seed))
    except oom_cls:
        if on_reclaim is not None:
            on_reclaim()
        else:
            try:
                import torch
                gc.collect()
                if torch.cuda.is_available():
                    torch.cuda.empty_cache()
            except Exception:
                pass
        vae_mod = getattr(active_pipe, 'vae', None)
        if vae_mod is not None and hasattr(vae_mod, 'enable_tiling'):
            vae_mod.enable_tiling()
        return _invoke(int(seed))


def _parse_generation_params(body, service_type):
    w, h = parse_image_size(body.get('size'), service_type)
    raw_n = body.get('n')
    try:
        n = 1 if (raw_n is None or str(raw_n).strip() == '') else int(raw_n)
    except (ValueError, TypeError) as exc:
        raise ValueError('Invalid parameter: n must be an integer') from exc
    if n < 1 or n > 4:
        raise ValueError('Invalid parameter: n must be between 1 and 4')

    default_steps = 6 if service_type == 'h3image' else (8 if service_type == 'zimage' else 40)
    raw_steps = body.get('steps') if body.get('steps') is not None else body.get('num_inference_steps')
    try:
        steps = default_steps if (raw_steps is None or str(raw_steps).strip() == '') else int(raw_steps)
    except (ValueError, TypeError) as exc:
        raise ValueError('Invalid parameter: steps must be an integer') from exc
    if steps < 1 or steps > 100:
        raise ValueError('Invalid parameter: steps must be between 1 and 100')

    raw_seed = body.get('seed')
    if raw_seed is None or str(raw_seed).strip() == '':
        seed = None
    else:
        try:
            seed_int = int(raw_seed)
        except (ValueError, TypeError) as exc:
            raise ValueError('Invalid parameter: seed must be an integer') from exc
        seed = None if seed_int < 0 else (seed_int % (2**31 - 4))

    raw_denoise = body.get('denoising_strength')
    if raw_denoise is None or str(raw_denoise).strip() == '':
        denoise = 0.70
    else:
        try:
            denoise = float(raw_denoise)
        except (ValueError, TypeError) as exc:
            raise ValueError('Invalid parameter: denoising_strength must be a float') from exc
        if not math.isfinite(denoise):
            raise ValueError('Invalid parameter: denoising_strength must be finite')
        denoise = max(0.15, min(1.0, denoise))

    return {
        'width': w,
        'height': h,
        'n': n,
        'steps': steps,
        'seed': seed,
        'denoising_strength': denoise,
        'negative_prompt': str(body.get('negative_prompt') or ''),
    }


def _decode_b64_image(raw_str):
    _configure_pil_limits()
    from PIL import Image
    s = str(raw_str or '').strip()
    if not s:
        return None
    if s.startswith('data:'):
        _, sep, payload = s.partition(',')
        if not sep:
            raise ValueError('Invalid image data URI')
        s = payload.strip()
    try:
        data = base64.b64decode(s, validate=True)
    except Exception:
        try:
            data = base64.b64decode(s)
        except Exception as exc:
            raise ValueError('Invalid base64 image data') from exc
    if not data:
        return None
    if len(data) > MAX_REQUEST_BYTES:
        raise ValueError('Encoded image exceeds size limit')
    try:
        return Image.open(io.BytesIO(data)).convert('RGB')
    except Exception as exc:
        raise ValueError('Invalid or corrupted image data') from exc


def _parse_multipart_images(content_type, rfile, length):
    _configure_pil_limits()
    ct_clean = re.sub(r'[\r\n]+', ' ', str(content_type or '')).strip()
    m = _BOUNDARY_RE.search(ct_clean)
    if not m or 'multipart/form-data' not in ct_clean.lower():
        raise ValueError('Expected multipart/form-data')
    boundary_str = (m.group(1) or m.group(2) or '').strip()
    if not boundary_str:
        raise ValueError('Missing multipart boundary')
    delim = b'\r\n--' + boundary_str.encode('latin-1')
    first_delim = b'--' + boundary_str.encode('latin-1')

    fields = {}
    image_bytes_list = []
    raw_img_strs = []

    spooled = tempfile.SpooledTemporaryFile(max_size=8 * 1024 * 1024, mode='w+b')
    try:
        rem = length
        while rem > 0:
            chunk = rfile.read(min(65536, rem))
            if not chunk:
                raise ValueError('Unexpected EOF reading request body')
            spooled.write(chunk)
            rem -= len(chunk)
        spooled.seek(0)

        buf = b''
        eof = False

        def fill(min_bytes=1):
            nonlocal buf, eof
            while len(buf) < min_bytes and not eof:
                chunk = spooled.read(65536)
                if not chunk:
                    eof = True
                else:
                    buf += chunk

        fill(len(first_delim) + 4)
        idx0 = buf.find(first_delim)
        if idx0 == -1:
            raise ValueError('Expected multipart/form-data')
        buf = buf[idx0 + len(first_delim):]

        while True:
            fill(4)
            if buf.startswith(b'--'):
                break
            if buf.startswith(b'\r\n'):
                buf = buf[2:]
            elif buf.startswith(b'\n'):
                buf = buf[1:]
            else:
                break

            while b'\r\n\r\n' not in buf:
                if eof or len(buf) > 65536:
                    raise ValueError('Malformed multipart headers')
                chunk = spooled.read(8192)
                if not chunk:
                    eof = True
                else:
                    buf += chunk
            hdr_end = buf.find(b'\r\n\r\n')
            if hdr_end == -1:
                raise ValueError('Malformed multipart headers')
            hdr_bytes = buf[:hdr_end]
            buf = buf[hdr_end + 4:]

            msg_hdr = email.parser.BytesHeaderParser(policy=email.policy.default).parsebytes(hdr_bytes)
            name = str(msg_hdr.get_param('name', header='content-disposition') or '').strip()
            fname = msg_hdr.get_filename()

            part_chunks = []
            part_size = 0
            limit_bytes = MAX_REQUEST_BYTES if fname else MAX_FIELD_BYTES
            while True:
                pos = buf.find(delim)
                if pos != -1:
                    part_chunks.append(buf[:pos])
                    part_size += pos
                    buf = buf[pos + len(delim):]
                    break
                safe_len = len(buf) - (len(delim) + 2)
                if safe_len > 0:
                    part_size += safe_len
                    if part_size > limit_bytes:
                        raise ValueError('Multipart part too large')
                    part_chunks.append(buf[:safe_len])
                    buf = buf[safe_len:]
                if eof:
                    raise ValueError('Unterminated multipart part')
                chunk = spooled.read(65536)
                if not chunk:
                    eof = True
                else:
                    buf += chunk

            raw_part = b''.join(part_chunks)
            if fname:
                if raw_part and name in {'image', 'image[]', 'images', 'ref_images', 'ref_image', 'file'}:
                    if len(image_bytes_list) + len(raw_img_strs) >= MAX_REF_IMAGES:
                        raise ValueError(f'Too many reference images (max {MAX_REF_IMAGES})')
                    image_bytes_list.append(raw_part)
            elif name:
                val = raw_part.decode('utf-8', 'replace').strip()
                if name in {'image', 'image[]', 'images', 'ref_images'}:
                    if len(image_bytes_list) + len(raw_img_strs) >= MAX_REF_IMAGES:
                        raise ValueError(f'Too many reference images (max {MAX_REF_IMAGES})')
                    if val:
                        raw_img_strs.append(val)
                else:
                    fields[name] = val
    finally:
        spooled.close()

    from PIL import Image
    pils = []
    try:
        for raw_b in image_bytes_list[:MAX_REF_IMAGES]:
            pils.append(Image.open(io.BytesIO(raw_b)).convert('RGB'))
        for s in raw_img_strs[:max(0, MAX_REF_IMAGES - len(pils))]:
            im = _decode_b64_image(s)
            if im is not None:
                pils.append(im)
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError('Invalid or corrupted uploaded image') from exc
    return fields, pils


def _enable_high_vram_diffsynth(pipe, total_vram_gb):
    import torch
    if total_vram_gb < 45.0:
        return
    try:
        def _is_prepared(mdl):
            if mdl is None:
                return False
            found = False
            for mod in mdl.modules():
                if hasattr(mod, 'state'):
                    found = True
                    if getattr(mod, 'state', 0) != 2:
                        return False
            if found:
                return True
            p = next(mdl.parameters(), None)
            return bool(p is not None and p.device.type == 'cuda')

        def _offload_sub(mdl):
            if mdl is None or not getattr(mdl, 'vram_management_enabled', False):
                return False
            has_active = any(hasattr(mod, 'state') and getattr(mod, 'state', 0) != 0 for mod in mdl.modules())
            if not has_active:
                return False
            if hasattr(mdl, 'offload'):
                mdl.offload()
            else:
                for mod in mdl.modules():
                    if hasattr(mod, 'offload'):
                        mod.offload()
            return True

        def _smart_load(self_pipe, model_names):
            if not getattr(self_pipe, 'vram_management_enabled', False):
                return
            tset = set(model_names or ())
            if not tset:
                return
            children = [(n, m) for n, m in self_pipe.named_children() if n in tset and m is not None]
            if children and all(_is_prepared(m) for _, m in children):
                return
            free_gb = torch.cuda.mem_get_info('cuda')[0] / (1024 ** 3)
            if free_gb < 24.0:
                offloaded = False
                for n, m in self_pipe.named_children():
                    if n not in tset and m is not None and _offload_sub(m):
                        offloaded = True
                if offloaded:
                    gc.collect()
                    torch.cuda.empty_cache()
            for _, model in children:
                if _is_prepared(model):
                    continue
                if getattr(model, 'vram_management_enabled', False):
                    if hasattr(model, 'onload'):
                        model.onload()
                    else:
                        for mod in model.modules():
                            if hasattr(mod, 'onload'):
                                mod.onload()
                    if torch.cuda.mem_get_info('cuda')[0] / (1024 ** 3) >= 22.0:
                        for mod in model.modules():
                            if hasattr(mod, 'preparing') and getattr(mod, 'state', 2) != 2:
                                try:
                                    mod.preparing()
                                except Exception:
                                    pass

        pipe.load_models_to_device = types.MethodType(_smart_load, pipe)
        for _attr_name, model in pipe.named_children():
            if model is None:
                continue
            if torch.cuda.mem_get_info('cuda')[0] / (1024 ** 3) < 22.0:
                break
            for mod in model.modules():
                if hasattr(mod, 'preparing') and getattr(mod, 'state', 2) != 2:
                    try:
                        mod.preparing()
                    except Exception:
                        pass
        _trim_linux_cpu_heap()
    except Exception as exc:
        print(f'[ImageServer] High-VRAM optimization skipped: {exc}', flush=True)


class ImageRuntime:
    def __init__(self, service_type, repo, lock):
        self.service_type = service_type
        self.repo = repo
        self.lock_cfg = lock
        self.gpu_lock = threading.Lock()
        self.jobs_lock = threading.Lock()
        self.load_lock = threading.Lock()
        self.jobs = {}
        self.active_api = 0
        self.pipe = None
        self.model_loaded = False
        self.loading = True
        self.load_error = None
        self.load_message = f'正在初始化 {repo}...'
        self.mode_label = repo

    def track_api_enter(self):
        with self.jobs_lock:
            self.active_api += 1

    def track_api_exit(self):
        with self.jobs_lock:
            self.active_api = max(0, self.active_api - 1)

    def snapshot_active(self):
        with self.jobs_lock:
            active_jobs = sum(1 for j in self.jobs.values() if j.get('status') in {'queued', 'running'})
            return active_jobs + self.active_api

    def start_background_load(self):
        threading.Thread(target=self.ensure_loaded, kwargs={'raise_on_error': False}, daemon=True).start()

    def ensure_loaded(self, raise_on_error=True):
        if self.model_loaded and self.pipe is not None:
            return self.pipe
        if self.load_error:
            if raise_on_error:
                raise RuntimeError(self.load_error)
            return None
        with self.load_lock:
            if self.model_loaded and self.pipe is not None:
                return self.pipe
            if self.load_error:
                if raise_on_error:
                    raise RuntimeError(self.load_error)
                return None
            self.loading = True
            try:
                pipe, label = self._load_pipeline()
                self.pipe = pipe
                self.mode_label = label
                self.model_loaded = True
                self.load_error = None
                self.load_message = label
                print(f'[ImageServer] Model loaded: {label}', flush=True)
                return self.pipe
            except Exception as exc:
                self.load_error = _redact_error(f'{type(exc).__name__}: {exc}')
                self.load_message = self.load_error
                print(f'[ImageServer] Load failed: {type(exc).__name__}: {exc}', file=sys.stderr, flush=True)
                if raise_on_error:
                    raise
                return None
            finally:
                self.loading = False

    def _stage_h3image_assembled_drive_symlinks(self, asm, mroot):
        for rel_fn in self.lock_cfg.get('files') or []:
            dst_link = asm / rel_fn
            if not dst_link.exists():
                raise RuntimeError(f'MiniMax-H3-Image 分片缺失或软链失效: {rel_fn}')
            real_p = os.path.realpath(dst_link)
            if real_p.startswith('/content/drive/'):
                staged = _stage_drive_file_if_needed(real_p, mroot / self.repo / rel_fn)
                if staged != real_p:
                    try:
                        dst_link.unlink(missing_ok=True)
                        os.symlink(os.path.abspath(staged), dst_link)
                    except OSError:
                        pass

    def _load_pipeline(self):
        import torch
        if not torch.cuda.is_available():
            raise RuntimeError('未检测到 CUDA GPU，无法加载图像生成模型')

        free_b, total_b = torch.cuda.mem_get_info('cuda')
        total_vram_gb = total_b / (1024 ** 3)
        vram_limit = max(8.0, total_vram_gb - 2.5)
        mroot = _get_models_root()

        if self.service_type == 'h3image':
            if total_vram_gb < 22.0:
                raise RuntimeError(f'当前显存 ({total_vram_gb:.1f} GB) 不足 22 GB，无法运行 MiniMax-H3-Image；请选用 L4/A100/H100/G4')
            from diffusers import ComponentsManager, ModularPipeline
            from diffusers.modular_pipelines.minimax_h3_image import MiniMaxH3ImageModularPipeline  # noqa: F401

            asm = mroot / '_assembled' / 'h3image'
            if not all((asm / m).exists() for m in MINIMAX_H3_IMAGE_REQUIRED_MARKERS):
                raise RuntimeError(f'MiniMax-H3-Image 组装目录未就绪: {asm}')
            self._stage_h3image_assembled_drive_symlinks(asm, mroot)

            _trim_linux_cpu_heap()
            tot_ram, avail_ram = _get_system_ram_gb()
            if total_vram_gb >= 65.0 and avail_ram >= 132.0:
                self.load_message = f'正在通过 ComponentsManager 装载 MiniMax-H3-Image ({tot_ram:.0f}GB 内存热备)...'
                mgr = ComponentsManager()
                mgr.enable_auto_cpu_offload(device='cuda')
                pipe = ModularPipeline.from_pretrained(str(asm), components_manager=mgr)
                pipe.load_components(dtype=torch.bfloat16)
                vae_mod = getattr(pipe, 'vae', None)
                if vae_mod is not None and total_vram_gb < 88.0 and hasattr(vae_mod, 'enable_tiling'):
                    vae_mod.enable_tiling()
                return pipe, 'MiniMax-H3-Image · BF16 原生 · ComponentsManager 内存热备'

            from diffusers.hooks import apply_group_offloading
            use_disk = avail_ram < 132.0
            offload_root = mroot / '_offload_cache' / 'h3image'
            shutil.rmtree(offload_root, ignore_errors=True)
            try:
                pipe = ModularPipeline.from_pretrained(str(asm))
                self.load_message = '正在加载 MiniMax-H3-Image 调度器与 Processor...'
                pipe.load_components(names=['scheduler', 'tokenizer', 'processor'])

                self.load_message = '正在分层装载 32B 多模态文本编码器 (1/3)...'
                pipe.load_components(names='text_encoder', dtype=torch.bfloat16)
                te_disk = str(offload_root / 'text_encoder') if use_disk else None
                if te_disk:
                    os.makedirs(te_disk, exist_ok=True)
                apply_group_offloading(
                    pipe.text_encoder,
                    onload_device=torch.device('cuda'),
                    offload_device=torch.device('cpu'),
                    offload_type='leaf_level',
                    use_stream=not use_disk,
                    low_cpu_mem_usage=True,
                    offload_to_disk_path=te_disk,
                )
                _trim_linux_cpu_heap()

                self.load_message = '正在分层装载 33B 图像 DiT 主干 (2/3)...'
                pipe.load_components(names='transformer', dtype=torch.bfloat16)
                dit_disk = str(offload_root / 'transformer') if use_disk else None
                if dit_disk:
                    os.makedirs(dit_disk, exist_ok=True)
                apply_group_offloading(
                    pipe.transformer,
                    onload_device=torch.device('cuda'),
                    offload_device=torch.device('cpu'),
                    offload_type='leaf_level',
                    use_stream=not use_disk,
                    low_cpu_mem_usage=True,
                    offload_to_disk_path=dit_disk,
                )
                _trim_linux_cpu_heap()

                self.load_message = '正在装载 4K 16MP VAE 并启用分块解码保护 (3/3)...'
                pipe.load_components(names='vae', dtype=torch.bfloat16)
                if hasattr(pipe.vae, 'enable_tiling'):
                    pipe.vae.enable_tiling()
                apply_group_offloading(
                    pipe.vae,
                    onload_device=torch.device('cuda'),
                    offload_device=torch.device('cpu'),
                    offload_type='leaf_level',
                    use_stream=False,
                )
                _trim_linux_cpu_heap()
                tag = 'NVMe 分层卸载' if use_disk else '流式分组卸载'
                return pipe, f'MiniMax-H3-Image · BF16 · {tag}'
            except Exception:
                shutil.rmtree(offload_root, ignore_errors=True)
                raise

        vram_cfg = {
            'offload_dtype': 'disk',
            'offload_device': 'disk',
            'onload_dtype': 'disk',
            'onload_device': 'disk',
            'preparing_dtype': torch.bfloat16,
            'preparing_device': 'cuda',
            'computation_dtype': torch.bfloat16,
            'computation_device': 'cuda',
        }

        if self.service_type == 'qwenimage':
            from diffsynth.pipelines.qwen_image_21 import QwenImage21Pipeline, ModelConfig
            self.load_message = '正在映射 Qwen-Image-2.1 权重并构建 GPU 管线...'
            dit_paths = [_find_weight('qwenimage', self.repo, f'transformer/diffusion_pytorch_model-{i:05d}-of-00002.safetensors', stage_nvme=True) for i in range(1, 3)]
            te_paths = [_find_weight('qwenimage', self.repo, f'text_encoder/model-{i:05d}-of-00004.safetensors', stage_nvme=True) for i in range(1, 5)]
            vae_path = _find_weight('qwenimage', self.repo, 'vae/diffusion_pytorch_model.safetensors', stage_nvme=True)
            pipe = QwenImage21Pipeline.from_pretrained(
                torch_dtype=torch.bfloat16,
                device='cuda',
                model_configs=[
                    ModelConfig(path=dit_paths, **vram_cfg),
                    ModelConfig(path=te_paths, **vram_cfg),
                    ModelConfig(path=vae_path, **vram_cfg),
                ],
                processor_config=ModelConfig(
                    model_id=self.repo,
                    origin_file_pattern='processor/',
                    download_source='huggingface',
                ),
                vram_limit=vram_limit,
            )
            _enable_high_vram_diffsynth(pipe, total_vram_gb)
            return pipe, 'Qwen-Image-2.1 · BF16 在线'

        from diffsynth.pipelines.z_image import ZImagePipeline, ModelConfig
        self.load_message = '正在映射 Z-Image-Turbo 权重并构建 8 步极速管线...'
        dit_paths = [_find_weight('zimage', self.repo, f'transformer/diffusion_pytorch_model-{i:05d}-of-00003.safetensors', stage_nvme=True) for i in range(1, 4)]
        te_paths = [_find_weight('zimage', self.repo, f'text_encoder/model-{i:05d}-of-00003.safetensors', stage_nvme=True) for i in range(1, 4)]
        vae_path = _find_weight('zimage', self.repo, 'vae/diffusion_pytorch_model.safetensors', stage_nvme=True)
        pipe = ZImagePipeline.from_pretrained(
            torch_dtype=torch.bfloat16,
            device='cuda',
            model_configs=[
                ModelConfig(path=dit_paths, **vram_cfg),
                ModelConfig(path=te_paths, **vram_cfg),
                ModelConfig(path=vae_path, **vram_cfg),
            ],
            tokenizer_config=ModelConfig(
                model_id=self.repo,
                origin_file_pattern='tokenizer/',
                download_source='huggingface',
            ),
            vram_limit=vram_limit,
        )
        _enable_high_vram_diffsynth(pipe, total_vram_gb)
        return pipe, 'Z-Image-Turbo · 8步极速 BF16 在线'

    def _prune_outputs(self):
        try:
            files = sorted(
                [p for p in OUTPUTS_DIR.iterdir() if p.is_file() and _SAFE_IMG_NAME_RE.fullmatch(p.name)],
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )
            for stale in files[MAX_OUTPUT_FILES:]:
                stale.unlink(missing_ok=True)
        except Exception:
            pass

    def _prune_jobs_locked(self):
        if len(self.jobs) <= MAX_JOB_HISTORY:
            return
        finished = sorted(
            [(k, v.get('created_at', 0)) for k, v in self.jobs.items() if v.get('status') in {'done', 'failed'}],
            key=lambda kv: kv[1],
        )
        excess = len(self.jobs) - MAX_JOB_HISTORY
        for jid, _ in finished[:excess]:
            self.jobs.pop(jid, None)

    def generate(self, prompt, width, height, steps=None, n=1, seed=None, negative_prompt='', ref_images=None, denoising_strength=0.70, include_b64=True):
        pipe = self.ensure_loaded(raise_on_error=True)
        OUTPUTS_DIR.mkdir(parents=True, exist_ok=True)
        ts = datetime.now().strftime('%Y%m%d_%H%M%S')
        tag_hex = uuid.uuid4().hex[:6]
        if seed is not None and str(seed).strip() != '':
            raw_seed = int(seed)
            base_seed = None if raw_seed < 0 else (raw_seed % (2**31 - 4))
        else:
            base_seed = None
        if denoising_strength is None or str(denoising_strength).strip() == '':
            denoise = 0.70
        else:
            denoise = max(0.15, min(1.0, float(denoising_strength)))
        mode_tag = 'edit' if ref_images else 't2i'
        count = max(1, min(4, int(n or 1)))
        results = []

        import torch
        with self.gpu_lock:
            try:
                for idx in range(count):
                    cur_seed = (base_seed + idx) if base_seed is not None else int(torch.randint(0, 2**31 - 1, (1,)).item())
                    if self.service_type == 'h3image':
                        img = run_h3image_inference(pipe, prompt, width, height, cur_seed, ref_images=ref_images)
                    elif self.service_type == 'zimage':
                        w, h = _align_mult16_dims(width, height)
                        st = max(1, min(100, int(steps or 8)))
                        kw = {
                            'prompt': prompt,
                            'width': w,
                            'height': h,
                            'num_inference_steps': st,
                            'seed': cur_seed,
                            'rand_device': 'cuda',
                        }
                        if negative_prompt:
                            kw['negative_prompt'] = negative_prompt
                        if ref_images:
                            kw['input_image'] = ref_images[0].resize((w, h))
                            kw['denoising_strength'] = denoise
                        img = pipe(**kw)
                    else:
                        w, h = _align_mult16_dims(width, height)
                        st = max(1, min(100, int(steps or 40)))
                        img = pipe(
                            prompt=prompt,
                            negative_prompt=(negative_prompt or '').strip() or ' ',
                            edit_image=ref_images if ref_images else None,
                            width=w,
                            height=h,
                            num_inference_steps=st,
                            seed=cur_seed,
                        )

                    if hasattr(img, 'images') and img.images:
                        img = img.images[0]
                    elif isinstance(img, (list, tuple)):
                        img = img[0]

                    filename = f'{self.service_type}_{mode_tag}_{ts}_{tag_hex}_{idx}_seed{cur_seed}.png'
                    out_path = OUTPUTS_DIR / filename
                    img.save(out_path, format='PNG')
                    item = {'filename': filename, 'seed': cur_seed}
                    if include_b64:
                        buf = io.BytesIO()
                        img.save(buf, format='PNG')
                        item['b64_json'] = base64.b64encode(buf.getvalue()).decode('ascii')
                    results.append(item)
                self._prune_outputs()
                return results
            finally:
                gc.collect()
                if torch.cuda.is_available():
                    torch.cuda.empty_cache()

    def start_job(self, params):
        jid = uuid.uuid4().hex[:12]
        job = {
            'id': jid,
            'status': 'queued',
            'created_at': time.time(),
            'elapsed': 0.0,
            'images': [],
            'error': '',
        }
        with self.jobs_lock:
            active_cnt = sum(1 for j in self.jobs.values() if j.get('status') in {'queued', 'running'})
            if active_cnt >= MAX_QUEUED_JOBS:
                raise RuntimeError(f'Queue full (max {MAX_QUEUED_JOBS} active jobs)')
            self.jobs[jid] = job
            self._prune_jobs_locked()

        def _worker():
            t0 = time.time()
            with self.jobs_lock:
                self.jobs[jid]['status'] = 'running'
            try:
                items = self.generate(
                    prompt=params['prompt'],
                    width=params['width'],
                    height=params['height'],
                    steps=params.get('steps'),
                    n=params.get('n', 1),
                    seed=params.get('seed'),
                    negative_prompt=params.get('negative_prompt', ''),
                    ref_images=params.get('ref_images'),
                    denoising_strength=params.get('denoising_strength', 0.70),
                    include_b64=False,
                )
                with self.jobs_lock:
                    self.jobs[jid].update({
                        'status': 'done',
                        'elapsed': round(time.time() - t0, 2),
                        'images': [
                            {'filename': it['filename'], 'seed': it['seed'], 'url': f'/v1/images/files/{it["filename"]}'}
                            for it in items
                        ],
                    })
            except Exception as exc:
                print(f'[ImageServer] Job {jid} failed: {type(exc).__name__}: {exc}', file=sys.stderr, flush=True)
                with self.jobs_lock:
                    self.jobs[jid].update({
                        'status': 'failed',
                        'elapsed': round(time.time() - t0, 2),
                        'error': _redact_error(f'{type(exc).__name__}: {exc}'),
                    })

        threading.Thread(target=_worker, daemon=True).start()
        return dict(job)

    def runtime_info(self):
        vram_used, vram_total = 0.0, 0.0
        try:
            import torch
            if torch.cuda.is_available():
                free_b, total_b = torch.cuda.mem_get_info('cuda')
                vram_total = round(total_b / (1024 ** 3), 1)
                vram_used = round((total_b - free_b) / (1024 ** 3), 1)
        except Exception:
            pass
        if self.service_type == 'h3image':
            resolutions = ['2048x2048', '4096x4096', '5472x3072', '3072x5472', '4736x3552', '3552x4736']
            default_steps = 6
            supports_neg = False
            supports_denoise = False
            max_refs = 2
            title = 'MiniMax-H3-Image (33B · 4K)'
        elif self.service_type == 'zimage':
            resolutions = ['1024x1024', '1344x768', '768x1344', '1536x1024']
            default_steps = 8
            supports_neg = True
            supports_denoise = True
            max_refs = 1
            title = 'Z-Image-Turbo'
        else:
            resolutions = ['1024x1024', '1344x768', '768x1344', '1536x1024']
            default_steps = 40
            supports_neg = True
            supports_denoise = False
            max_refs = 2
            title = 'Qwen-Image-2.1'
        return {
            'ok': True,
            'service_type': self.service_type,
            'title': title,
            'repo': self.repo,
            'model_loaded': self.model_loaded,
            'loading': self.loading,
            'mode_label': self.mode_label,
            'load_message': self.load_message,
            'load_error': self.load_error,
            'vram_used_gb': vram_used,
            'vram_total_gb': vram_total,
            'resolutions': resolutions,
            'default_steps': default_steps,
            'supports_negative_prompt': supports_neg,
            'supports_denoise': supports_denoise,
            'max_ref_images': max_refs,
        }


WEB_HTML = """<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>图像创作工作台 · Colab Studio</title>
<style>
:root{color-scheme:light;--bg:#f6f8f7;--card:#fff;--ink:#1b2d23;--muted:#5b6e63;--line:#dce5df;--accent:#287553;--soft:#edf5f0;--danger:#c93b3b}
body{margin:0;padding:24px;font:14px/1.6 system-ui,-apple-system,sans-serif;background:var(--bg);color:var(--ink)}
.wrap{max-width:980px;margin:0 auto}
.card{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:20px;box-shadow:0 2px 10px #0f241908;margin-bottom:16px}
.head{display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap;margin-bottom:12px}
h1{font-size:19px;margin:0}h2{font-size:15px;margin:0 0 10px}
.badge{padding:4px 10px;border-radius:999px;font-size:12px;font-weight:600;background:var(--soft);color:var(--accent)}
.badge.err{background:#fdeaea;color:var(--danger)}
.grid{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:12px;margin:12px 0}
@media(max-width:720px){.grid{grid-template-columns:1fr}}
label{display:block;font-size:12px;font-weight:600;margin-bottom:4px;color:var(--muted)}
input,select,textarea{width:100%;box-sizing:border-box;padding:9px 11px;border:1px solid var(--line);border-radius:8px;font:inherit;background:#fff;color:var(--ink)}
textarea{min-height:92px;resize:vertical}
button{padding:10px 18px;border:0;border-radius:8px;background:var(--accent);color:#fff;font:inherit;font-weight:600;cursor:pointer}
button:disabled{opacity:.55;cursor:not-allowed}
.ref-row{display:flex;gap:8px;align-items:center}.ref-row input{flex:1;min-width:0}
.clear-btn{background:var(--soft);color:var(--muted);padding:8px 10px;font-size:12px;flex-shrink:0}
.presets{display:flex;gap:8px;flex-wrap:wrap;margin-bottom:10px}
.presets button{background:var(--soft);color:var(--accent);padding:6px 12px;font-size:12px}
.status{margin-top:12px;font-size:13px;color:var(--muted)}
.gallery{display:grid;grid-template-columns:repeat(auto-fill,minmax(240px,1fr));gap:14px;margin-top:14px}
.img-card{border:1px solid var(--line);border-radius:10px;overflow:hidden;background:#fafcfb}
.img-card img{width:100%;display:block;aspect-ratio:1/1;object-fit:contain;background:#eff3f0}
.img-meta{padding:8px 10px;display:flex;justify-content:space-between;align-items:center;font-size:12px;color:var(--muted)}
.img-meta a{color:var(--accent);font-weight:600;text-decoration:none}
</style></head><body><div class="wrap">
<div class="card"><div class="head"><div><h1 id="title">图像创作工作台</h1><div id="sub" style="font-size:12px;color:var(--muted)">正在连接 GPU 运行时...</div></div><span id="badge" class="badge">检测中</span></div>
<div class="presets">
<button type="button" data-p="超清商业电影海报摄影，雨夜霓虹闪烁的未来上海外滩街道，身着机能风银色夹克的少女回眸凝视镜头，顶部现代发光字体“未来纪元 2026”，8K极致光影">赛博海报（含中文排版）</button>
<button type="button" data-p="Hasselblad medium format film photography, soft golden afternoon sunlight streaming into a minimalist Tokyo cafe, ceramic pour-over coffee with rising steam, natural film grain, sharp focus">哈苏胶片午后咖啡馆</button>
<button type="button" data-p="将 <Picture 1> 中的主体保留外观细节，置于温暖金色日落海滩背景中，电影级逆光氛围，自然投影">多图修图指令示例</button>
</div>
<label for="prompt">提示词（支持中英文；多参考图可用 &lt;Picture 1&gt; / &lt;Picture 2&gt; 指代）</label>
<textarea id="prompt" placeholder="输入画面描述或修图指令..."></textarea>
<div class="grid">
<div><label for="size">画幅分辨率</label><select id="size"></select></div>
<div><label for="n">生成张数 (n)</label><select id="n"><option value="1" selected>1 张</option><option value="2">2 张</option><option value="4">4 张</option></select></div>
<div><label for="seed">随机种子（留空随机）</label><input id="seed" type="number" placeholder="-1 或留空随机"></div>
</div>
<div class="grid">
<div id="stepsBox"><label for="steps">采样步数</label><input id="steps" type="number" min="1" max="100" value="8"></div>
<div id="h3StepsHint" hidden style="padding:10px 12px;border:1px solid var(--line);border-radius:8px;background:var(--soft);font-size:12px;color:var(--accent);align-self:end">固定 6 步 PDD 蒸馏直出（免设步数）</div>
<div id="denoiseBox" hidden><label for="denoise">重绘幅度 (0.15~1.0)</label><input id="denoise" type="number" step="0.05" min="0.15" max="1.0" value="0.70"></div>
<div id="negBox"><label for="neg">反向提示词（可选）</label><input id="neg" placeholder="低画质、模糊、畸变..."></div>
</div>
<div class="grid">
<div><label for="ref1">参考图 1（可选，传入即进入修图/参考模式）</label><div class="ref-row"><input id="ref1" type="file" accept="image/*"><button type="button" class="clear-btn" id="clearRef1">清空</button></div></div>
<div id="ref2Box"><label for="ref2">参考图 2（可选，支持双图融合）</label><div class="ref-row"><input id="ref2" type="file" accept="image/*"><button type="button" class="clear-btn" id="clearRef2">清空</button></div></div>
</div>
<button id="go" disabled>立即生成</button>
<div id="st" class="status">准备就绪</div>
</div>
<div class="card"><h2>最近产出画廊</h2><div id="gallery" class="gallery"></div></div>
</div>
<script>
const $=id=>document.getElementById(id);
let curRuntime=null,stepsInitialized=false,isGenerating=false;
function readFileB64(file){
 return new Promise((res,rej)=>{const fr=new FileReader();fr.onload=()=>res(fr.result);fr.onerror=rej;fr.readAsDataURL(file);});
}
function renderImages(items){
 const g=$('gallery');
 if(!items||!items.length){g.innerHTML='<div style="color:var(--muted);font-size:12px">暂无生成记录</div>';return;}
 g.replaceChildren(...items.map(it=>{
  const d=document.createElement('div');d.className='img-card';
  const img=document.createElement('img');img.src=it.url;img.loading='lazy';
  const meta=document.createElement('div');meta.className='img-meta';
  const sp=document.createElement('span');sp.textContent=(it.seed!==null&&it.seed!==undefined)?('Seed '+it.seed):it.filename;
  const a=document.createElement('a');a.href=it.url;a.download=it.filename;a.textContent='下载 PNG';
  meta.append(sp,a);d.append(img,meta);return d;
 }));
}
async function refreshRuntime(){
 try{
  const r=await fetch('/v1/image/runtime');
  if(r.status===401){$('badge').textContent='会话已过期';$('badge').classList.add('err');$('st').textContent='登录已过期，请刷新页面重新登录';return;}
  if(!r.ok)return;
  const d=await r.json();curRuntime=d;
  $('title').textContent=d.title||'图像创作工作台';
  $('sub').textContent=d.load_message||d.mode_label||d.repo||'';
  $('badge').textContent=d.model_loaded?(d.vram_total_gb?`已就绪 · 显存 ${d.vram_used_gb}/${d.vram_total_gb}G`:'模型已就绪'):(d.load_error?'加载失败':'正在加载显存...');
  $('badge').classList.toggle('err',Boolean(d.load_error));
  $('go').disabled=isGenerating||!d.model_loaded||Boolean(d.load_error);
  const sel=$('size');
  if(!sel.options.length&&Array.isArray(d.resolutions)){
   d.resolutions.forEach((sz,i)=>{const o=document.createElement('option');o.value=sz;o.textContent=sz;if(i===0)o.selected=true;sel.append(o);});
  }
  const isH3=d.service_type==='h3image';
  $('stepsBox').hidden=isH3;
  $('h3StepsHint').hidden=!isH3;
  if(!stepsInitialized&&d.default_steps){$('steps').value=String(d.default_steps);stepsInitialized=true;}
  $('negBox').hidden=!d.supports_negative_prompt;
  $('denoiseBox').hidden=!d.supports_denoise;
  $('ref2Box').hidden=(d.max_ref_images||1)<2;
 }catch(_){}
}
async function refreshHistory(){
 try{const r=await fetch('/v1/image/history');if(!r.ok)return;const d=await r.json();renderImages(d.data||[]);}catch(_){}
}
document.querySelectorAll('.presets button').forEach(b=>b.onclick=()=>{$('prompt').value=b.dataset.p;});
$('clearRef1').onclick=()=>{$('ref1').value='';};
$('clearRef2').onclick=()=>{$('ref2').value='';};
$('go').onclick=async()=>{
 const prompt=$('prompt').value.trim();if(!prompt){$('st').textContent='请输入提示词';return;}
 isGenerating=true;$('go').disabled=true;$('st').textContent='正在提交生图任务...';
 try{
  const refs=[];
  if($('ref1').files[0])refs.push(await readFileB64($('ref1').files[0]));
  if(!$('ref2Box').hidden&&$('ref2').files[0])refs.push(await readFileB64($('ref2').files[0]));
  const body={prompt,size:$('size').value,n:Number($('n').value||1),steps:Number($('steps').value||8),negative_prompt:$('neg').value,denoising_strength:Number($('denoise').value||0.7),images:refs};
  if($('seed').value.trim())body.seed=Number($('seed').value.trim());
  const r=await fetch('/v1/image/jobs',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
  const j=await r.json();if(!r.ok)throw new Error(j.error?.message||j.error||JSON.stringify(j));
  let pollErrs=0;
  while(true){
   await new Promise(ok=>setTimeout(ok,1500));
   let pr,pj;
   try{
    pr=await fetch('/v1/image/jobs/'+j.id);
    if(pr.status===401||pr.status===403)throw new Error('登录已过期，请刷新页面重新验证');
    if(pr.status===404)throw new Error('任务记录不存在（服务可能已重启）');
    if(!pr.ok){pollErrs++;if(pollErrs>5)throw new Error('状态查询失败 HTTP '+pr.status);continue;}
    pj=await pr.json();
    pollErrs=0;
   }catch(pollE){
    if(/过期|不存在|状态查询/.test(pollE.message))throw pollE;
    pollErrs++;if(pollErrs>5)throw pollE;continue;
   }
   if(pj.status==='done'){$('st').textContent=`生成完成！共 ${pj.images.length} 张，耗时 ${pj.elapsed}s`;await refreshHistory();break;}
   if(pj.status==='failed')throw new Error(pj.error||'生成失败');
   $('st').textContent='GPU 正在推理渲染中...';
  }
 }catch(e){$('st').textContent='失败：'+e.message;}finally{isGenerating=false;refreshRuntime();}
};
refreshRuntime();refreshHistory();setInterval(refreshRuntime,4000);
</script></body></html>"""


def _build_public_base_url(handler):
    raw_proto = (handler.headers.get('X-Forwarded-Proto') or 'https').split(',')[0].strip().lower()
    proto = raw_proto if raw_proto in {'http', 'https'} else 'https'
    raw_host = (handler.headers.get('Host') or '').split(',')[0].strip()
    if not raw_host or not _SAFE_HOST_RE.fullmatch(raw_host):
        return ''
    return f'{proto}://{raw_host}'


def make_handler(root, access, runtime):
    root = pathlib.Path(root)

    class Handler(BaseHTTPRequestHandler):
        protocol_version = 'HTTP/1.1'

        def setup(self):
            super().setup()
            try:
                self.connection.settimeout(300)
            except Exception:
                pass

        def log_message(self, fmt, *args):
            pass

        def _send_bytes(self, status, data, content_type='application/json; charset=utf-8', cors=False):
            self.send_response(status)
            self.send_header('Content-Type', content_type)
            self.send_header('Cache-Control', 'no-store')
            self.send_header('X-Content-Type-Options', 'nosniff')
            if cors:
                for k, v in OPENAI_CORS_HEADERS.items():
                    self.send_header(k, v)
            self.send_header('Content-Length', str(len(data)))
            self.send_header('Connection', 'close')
            self.end_headers()
            if self.command != 'HEAD':
                self.wfile.write(data)
            self.close_connection = True

        def _send_json(self, status, obj, cors=False):
            self._send_bytes(status, json.dumps(obj, ensure_ascii=False).encode('utf-8'), cors=cors)

        def _is_local_status(self, path):
            if self.command != 'GET' or path != '/_studio/status':
                return False
            if any(self.headers.get(k) for k in ('CF-Connecting-IP', 'X-Forwarded-For', 'X-Forwarded-Proto', 'Forwarded')):
                return False
            host = (self.headers.get('Host') or '').strip()
            return self.client_address[0] in {'127.0.0.1', '::1'} and host in {f'127.0.0.1:{LISTEN_PORT}', f'localhost:{LISTEN_PORT}', ''}

        def _forwarded_proto_is_http(self):
            return (self.headers.get('X-Forwarded-Proto') or '').split(',')[0].strip().lower() == 'http'

        def _read_body_length(self):
            te = (self.headers.get('Transfer-Encoding') or '').lower()
            if 'chunked' in te:
                raise ValueError('Transfer-Encoding: chunked is not supported')
            try:
                length = int(self.headers.get('Content-Length', '0'))
            except ValueError:
                length = -1
            if length <= 0 or length > MAX_REQUEST_BYTES:
                raise ValueError('Invalid Content-Length')
            return length

        def _check_web_or_api(self, allow_session=True):
            try:
                cfg = access.load()
            except Exception:
                access.send_openai_error(self, 503, 'Access configuration unavailable', 'server_error', 'auth_unavailable')
                return False, ''
            if self._forwarded_proto_is_http():
                access.send_openai_error(self, 403, 'HTTPS required', 'invalid_request_error', 'https_required')
                return False, ''
            if access.extract_api_token(self, allow_query=False):
                return access.check_api(self)
            if allow_session and access.valid(self.headers.get('Cookie'), cfg):
                if self.command in {'POST', 'PUT', 'PATCH', 'DELETE'}:
                    origin = urllib.parse.urlsplit(self.headers.get('Origin', ''))
                    if origin.scheme not in {'http', 'https'} or origin.netloc != self.headers.get('Host', ''):
                        access.send(self, 403, '{"error":"Origin rejected"}')
                        return False, ''
                return True, ''
            access.send_openai_error(self, 401, 'Authentication required', 'invalid_request_error', 'unauthorized')
            return False, ''

        def _acquire_admission_slot(self):
            with open(root / 'admission.lock', 'a', encoding='utf-8') as adm:
                fcntl.flock(adm, fcntl.LOCK_SH)
                if (root / 'frozen').exists() or (root / 'draining').exists():
                    access.send_openai_error(self, 409, 'Service is shutting down; new requests are disabled.', 'invalid_request_error', 'draining')
                    return False
                runtime.track_api_enter()
            return True

        def _parse_image_payload(self):
            length = self._read_body_length()
            ctype = (self.headers.get('Content-Type') or '').lower()
            if 'multipart/form-data' in ctype:
                return _parse_multipart_images(self.headers.get('Content-Type', ''), self.rfile, length)
            raw = self.rfile.read(length)
            body = json.loads(raw.decode('utf-8'))
            if not isinstance(body, dict):
                raise ValueError('JSON body must be an object')
            ref_pils = []
            for key_name in ('image', 'images', 'ref_images'):
                val = body.get(key_name)
                if isinstance(val, list):
                    for item in val:
                        if len(ref_pils) >= MAX_REF_IMAGES:
                            raise ValueError(f'Too many reference images (max {MAX_REF_IMAGES})')
                        im = _decode_b64_image(item)
                        if im is not None:
                            ref_pils.append(im)
                elif isinstance(val, str) and val.strip():
                    if len(ref_pils) >= MAX_REF_IMAGES:
                        raise ValueError(f'Too many reference images (max {MAX_REF_IMAGES})')
                    im = _decode_b64_image(val)
                    if im is not None:
                        ref_pils.append(im)
            return body, ref_pils

        def do_OPTIONS(self):
            if self._forwarded_proto_is_http():
                self._send_json(403, {'error': 'HTTPS required'}, cors=True)
                return
            self.send_response(204)
            for k, v in OPENAI_CORS_HEADERS.items():
                self.send_header(k, v)
            self.send_header('Connection', 'close')
            self.end_headers()
            self.close_connection = True

        def do_HEAD(self):
            self._dispatch()

        def do_GET(self):
            self._dispatch()

        def do_POST(self):
            self._dispatch()

        def _handle_openai_images(self, is_edit=False):
            ok, _ = access.check_api(self)
            if not ok:
                return
            if not self._acquire_admission_slot():
                return
            try:
                try:
                    body, ref_pils = self._parse_image_payload()
                    prompt = str(body.get('prompt') or '').strip()
                    if not prompt:
                        raise ValueError('prompt is required')
                    if is_edit and not ref_pils:
                        access.send_openai_error(self, 400, 'At least one reference image is required for /v1/images/edits', 'invalid_request_error', 'missing_image')
                        return
                    parsed = _parse_generation_params(body, runtime.service_type)
                    resp_fmt = str(body.get('response_format') or 'b64_json').strip().lower()
                    if resp_fmt not in {'b64_json', 'url'}:
                        raise ValueError('response_format must be b64_json or url')
                except ValueError as exc:
                    access.send_openai_error(self, 400, str(exc), 'invalid_request_error', 'invalid_request')
                    return
                except Exception:
                    access.send_openai_error(self, 400, 'Invalid request body', 'invalid_request_error', 'invalid_request')
                    return

                try:
                    items = runtime.generate(
                        prompt=prompt,
                        width=parsed['width'],
                        height=parsed['height'],
                        steps=parsed['steps'],
                        n=parsed['n'],
                        seed=parsed['seed'],
                        negative_prompt=parsed['negative_prompt'],
                        ref_images=ref_pils or None,
                        denoising_strength=parsed['denoising_strength'],
                        include_b64=(resp_fmt != 'url'),
                    )
                except Exception as exc:
                    print(f'[ImageServer] Inference failed: {type(exc).__name__}: {exc}', file=sys.stderr, flush=True)
                    access.send_openai_error(self, 503, _redact_error(f'{type(exc).__name__}: {exc}'), 'server_error', 'inference_failed')
                    return
            finally:
                runtime.track_api_exit()

            base = _build_public_base_url(self)
            out_data = []
            for it in items:
                file_url = f'{base}/v1/images/files/{it["filename"]}' if base else f'/v1/images/files/{it["filename"]}'
                if resp_fmt == 'url':
                    out_data.append({'url': file_url, 'revised_prompt': prompt})
                else:
                    out_data.append({'b64_json': it['b64_json'], 'url': file_url, 'revised_prompt': prompt})
            self._send_json(200, {'created': int(time.time()), 'data': out_data}, cors=True)

        def _matches_model_id(self, req_id):
            low = req_id.strip().lower()
            allowed = {runtime.repo.lower(), runtime.service_type.lower()}
            alias_map = {
                'h3image': {'minimax-h3-image', 'minimax_h3_image'},
                'qwenimage': {'qwen-image-2.1', 'qwen_image_21', 'qwen-image'},
                'zimage': {'z-image-turbo', 'z_image_turbo', 'z-image'},
            }
            allowed |= alias_map.get(runtime.service_type, set())
            return low in allowed

        def _dispatch(self):
            path = urllib.parse.urlsplit(self.path).path

            if self._is_local_status(path):
                auth_ok = True
                try:
                    access.load()
                except Exception:
                    auth_ok = False
                active = runtime.snapshot_active()
                self._send_json(200, {
                    'ok': True,
                    'auth_ok': auth_ok,
                    'service_type': runtime.service_type,
                    'model': runtime.repo,
                    'model_loaded': runtime.model_loaded,
                    'loading': runtime.loading,
                    'mode_label': runtime.mode_label,
                    'load_message': runtime.load_message,
                    'load_error': runtime.load_error,
                    'active_requests': active,
                    'busy': active > 0,
                    'upstream_healthy': runtime.load_error is None,
                })
                return

            if path in {'/v1/models', '/models'}:
                if self.command not in {'GET', 'HEAD'}:
                    access.send_openai_error(self, 405, 'Method not allowed', 'invalid_request_error', 'method_not_allowed')
                    return
                ok, _ = access.check_api(self)
                if not ok:
                    return
                self._send_json(200, {
                    'object': 'list',
                    'data': [{
                        'id': runtime.repo,
                        'object': 'model',
                        'created': int(time.time()),
                        'owned_by': 'colabstudio',
                        'modality': 'image',
                        'loaded': runtime.model_loaded,
                        'supported_endpoints': ['/v1/images/generations', '/v1/images/edits'],
                    }],
                }, cors=True)
                return

            if path.startswith('/v1/models/') or path.startswith('/models/'):
                if self.command not in {'GET', 'HEAD'}:
                    access.send_openai_error(self, 405, 'Method not allowed', 'invalid_request_error', 'method_not_allowed')
                    return
                ok, _ = access.check_api(self)
                if not ok:
                    return
                req_id = urllib.parse.unquote(path.split('/models/', 1)[1].strip('/'))
                if not req_id or not self._matches_model_id(req_id):
                    access.send_openai_error(self, 404, 'Model not found', 'invalid_request_error', 'model_not_found')
                    return
                self._send_json(200, {
                    'id': runtime.repo,
                    'object': 'model',
                    'created': int(time.time()),
                    'owned_by': 'colabstudio',
                    'modality': 'image',
                    'loaded': runtime.model_loaded,
                }, cors=True)
                return

            if path in {'/v1/images/generations', '/images/generations'}:
                if self.command != 'POST':
                    access.send_openai_error(self, 405, 'Method not allowed', 'invalid_request_error', 'method_not_allowed')
                    return
                self._handle_openai_images(is_edit=False)
                return

            if path in {'/v1/images/edits', '/images/edits'}:
                if self.command != 'POST':
                    access.send_openai_error(self, 405, 'Method not allowed', 'invalid_request_error', 'method_not_allowed')
                    return
                self._handle_openai_images(is_edit=True)
                return

            if path.startswith('/v1/images/files/') or path.startswith('/images/files/'):
                if self.command not in {'GET', 'HEAD'}:
                    access.send_openai_error(self, 405, 'Method not allowed', 'invalid_request_error', 'method_not_allowed')
                    return
                ok, _ = self._check_web_or_api(allow_session=True)
                if not ok:
                    return
                fname = urllib.parse.unquote(path.split('/images/files/', 1)[1])
                safe_name = os.path.basename(fname)
                if not safe_name or safe_name != fname or not _SAFE_IMG_NAME_RE.fullmatch(safe_name):
                    access.send_openai_error(self, 400, 'Invalid filename', 'invalid_request_error', 'invalid_filename')
                    return
                out_root = OUTPUTS_DIR.resolve()
                target = (out_root / safe_name).resolve()
                if not str(target).startswith(str(out_root) + os.sep) or not target.is_file():
                    access.send_openai_error(self, 404, 'Image file not found', 'invalid_request_error', 'not_found')
                    return
                ext = target.suffix.lower()
                mime = 'image/jpeg' if ext in {'.jpg', '.jpeg'} else ('image/webp' if ext == '.webp' else 'image/png')
                self._send_bytes(200, target.read_bytes(), mime, cors=True)
                return

            if path == '/v1/image/runtime':
                if self.command not in {'GET', 'HEAD'}:
                    access.send_openai_error(self, 405, 'Method not allowed', 'invalid_request_error', 'method_not_allowed')
                    return
                ok, _ = self._check_web_or_api(allow_session=True)
                if not ok:
                    return
                self._send_json(200, runtime.runtime_info(), cors=True)
                return

            if path == '/v1/image/history':
                if self.command not in {'GET', 'HEAD'}:
                    access.send_openai_error(self, 405, 'Method not allowed', 'invalid_request_error', 'method_not_allowed')
                    return
                ok, _ = self._check_web_or_api(allow_session=True)
                if not ok:
                    return
                OUTPUTS_DIR.mkdir(parents=True, exist_ok=True)
                files = sorted(
                    [p for p in OUTPUTS_DIR.iterdir() if p.is_file() and _SAFE_IMG_NAME_RE.fullmatch(p.name)],
                    key=lambda p: p.stat().st_mtime,
                    reverse=True,
                )[:24]
                self._send_json(200, {
                    'data': [{'filename': p.name, 'url': f'/v1/images/files/{p.name}'} for p in files],
                }, cors=True)
                return

            if path == '/v1/image/jobs':
                if self.command != 'POST':
                    access.send_openai_error(self, 405, 'Method not allowed', 'invalid_request_error', 'method_not_allowed')
                    return
                ok, _ = self._check_web_or_api(allow_session=True)
                if not ok:
                    return
                if not self._acquire_admission_slot():
                    return
                try:
                    body, ref_pils = self._parse_image_payload()
                    prompt = str(body.get('prompt') or '').strip()
                    if not prompt:
                        raise ValueError('prompt is required')
                    parsed = _parse_generation_params(body, runtime.service_type)
                    job = runtime.start_job({
                        'prompt': prompt,
                        'width': parsed['width'],
                        'height': parsed['height'],
                        'steps': parsed['steps'],
                        'n': parsed['n'],
                        'seed': parsed['seed'],
                        'negative_prompt': parsed['negative_prompt'],
                        'ref_images': ref_pils or None,
                        'denoising_strength': parsed['denoising_strength'],
                    })
                    self._send_json(202, job, cors=True)
                except ValueError as exc:
                    access.send_openai_error(self, 400, str(exc), 'invalid_request_error', 'invalid_request')
                except RuntimeError as exc:
                    if 'Queue full' in str(exc):
                        access.send_openai_error(self, 429, str(exc), 'server_error', 'rate_limit_exceeded')
                    else:
                        access.send_openai_error(self, 500, _redact_error(exc), 'server_error', 'internal_error')
                except Exception as exc:
                    print(f'[ImageServer] Job submission failed: {type(exc).__name__}: {exc}', file=sys.stderr, flush=True)
                    access.send_openai_error(self, 500, f'Image job error: {type(exc).__name__}', 'server_error', 'internal_error')
                finally:
                    runtime.track_api_exit()
                return

            if path.startswith('/v1/image/jobs/'):
                if self.command not in {'GET', 'HEAD'}:
                    access.send_openai_error(self, 405, 'Method not allowed', 'invalid_request_error', 'method_not_allowed')
                    return
                ok, _ = self._check_web_or_api(allow_session=True)
                if not ok:
                    return
                jid = path[len('/v1/image/jobs/'):].strip('/')
                if not _SAFE_ID_RE.fullmatch(jid):
                    self._send_json(404, {'error': 'Job not found'}, cors=True)
                    return
                with runtime.jobs_lock:
                    job = dict(runtime.jobs.get(jid) or {})
                if not job:
                    self._send_json(404, {'error': 'Job not found'}, cors=True)
                    return
                self._send_json(200, job, cors=True)
                return

            if not access.check(self):
                return
            if self.command == 'GET' and path == '/':
                self._send_bytes(200, WEB_HTML.encode('utf-8'), 'text/html; charset=utf-8')
                return
            self._send_json(404, {'error': 'Not found'})

    return Handler


def main():
    dep = _load_deployment()
    lock = _load_lock()
    service_type = dep.get('service_type') or lock.get('service_type') or 'h3image'
    repo = lock.get('repo') or dep.get('model_name') or 'MiniMaxAI/MiniMax-H3-Image'
    title_map = {
        'h3image': 'MiniMax-H3-Image (4K)',
        'qwenimage': 'Qwen-Image-2.1',
        'zimage': 'Z-Image-Turbo',
    }
    access = AccessGuard(ROOT, title_map.get(service_type, '图像创作工作台'))
    runtime = ImageRuntime(service_type, repo, lock)
    runtime.start_background_load()
    srv = ReusableThreadingHTTPServer(('127.0.0.1', LISTEN_PORT), make_handler(ROOT, access, runtime))
    srv.serve_forever()


if __name__ == '__main__':
    main()
