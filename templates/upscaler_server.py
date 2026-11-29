"""Authenticated Real-ESRGAN zero-disk-buffer video upscaler & enhancer server."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import email.parser
import email.policy
import fcntl
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import uuid

from toybox_auth import AccessGuard, OPENAI_CORS_HEADERS

ROOT = pathlib.Path(__file__).resolve().parent
MODELS_DIR = pathlib.Path('/content/.colabstudio-models/realesrgan')
JOBS_DIR = ROOT / 'upscale_jobs'
LISTEN_PORT = int(os.environ.get('COLABSTUDIO_GATEWAY_PORT', '8190'))
MAX_UPLOAD_BYTES = 1024 * 1024 * 1024
_SAFE_ID_RE = re.compile(r'^[A-Za-z0-9_-]{4,64}$')
_SAFE_SUFFIX_RE = re.compile(r'[^A-Za-z0-9.]')
_BOUNDARY_RE = re.compile(r'boundary=(?:"([^"]+)"|([^\s;]+))', re.I)
_RANGE_RE = re.compile(r'^bytes=(\d*)-(\d*)$')


class ReusableThreadingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


def _load_deployment():
    dep = ROOT / 'deployment.json'
    if dep.is_file():
        try:
            d = json.loads(dep.read_text(encoding='utf-8'))
            if isinstance(d, dict):
                return d
        except Exception:
            pass
    return {}


def _sanitize_suffix(filename, default='.mp4'):
    raw = pathlib.Path(str(filename or '')).suffix
    clean = _SAFE_SUFFIX_RE.sub('', raw)[:12]
    if not clean.startswith('.'):
        return default
    return clean if len(clean) >= 2 else default


def _parse_multipart_stream(content_type, rfile, length, prefix='upscale_in_', default_suffix='.mp4'):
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
    tmp_path = None
    file_name = 'video' + default_suffix
    file_size = 0

    spooled = tempfile.SpooledTemporaryFile(max_size=2 * 1024 * 1024, mode='w+b')
    try:
        remaining = length
        while remaining > 0:
            chunk = rfile.read(min(65536, remaining))
            if not chunk:
                raise ValueError('Unexpected EOF reading request body')
            spooled.write(chunk)
            remaining -= len(chunk)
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
            name = msg_hdr.get_param('name', header='content-disposition')
            fname = msg_hdr.get_filename()

            if fname:
                if tmp_path is not None:
                    tmp_path.unlink(missing_ok=True)
                    tmp_path = None
                file_name = pathlib.Path(str(fname)).name or ('video' + default_suffix)
                suffix = _sanitize_suffix(file_name, default_suffix)
                fd, raw_tmp = tempfile.mkstemp(prefix=prefix, suffix=suffix)
                tmp_path = pathlib.Path(raw_tmp)
                file_size = 0
                with os.fdopen(fd, 'wb') as out_fp:
                    while True:
                        pos = buf.find(delim)
                        if pos != -1:
                            out_fp.write(buf[:pos])
                            file_size += pos
                            buf = buf[pos + len(delim):]
                            break
                        safe_len = len(buf) - (len(delim) + 2)
                        if safe_len > 0:
                            out_fp.write(buf[:safe_len])
                            file_size += safe_len
                            buf = buf[safe_len:]
                        if eof:
                            raise ValueError('Unterminated multipart part')
                        chunk = spooled.read(65536)
                        if not chunk:
                            eof = True
                        else:
                            buf += chunk
            else:
                field_chunks = []
                total_field = 0
                while True:
                    pos = buf.find(delim)
                    if pos != -1:
                        total_field += pos
                        if total_field > 1024 * 1024:
                            raise ValueError('Form field too large')
                        field_chunks.append(buf[:pos])
                        buf = buf[pos + len(delim):]
                        break
                    safe_len = len(buf) - (len(delim) + 2)
                    if safe_len > 0:
                        total_field += safe_len
                        if total_field > 1024 * 1024:
                            raise ValueError('Form field too large')
                        field_chunks.append(buf[:safe_len])
                        buf = buf[safe_len:]
                    if eof:
                        raise ValueError('Unterminated multipart part')
                    chunk = spooled.read(65536)
                    if not chunk:
                        eof = True
                    else:
                        buf += chunk
                if name:
                    fields[str(name)] = b''.join(field_chunks).decode('utf-8', 'replace').strip()
        if tmp_path is None or file_size == 0:
            if tmp_path is not None:
                tmp_path.unlink(missing_ok=True)
            raise ValueError('Missing uploaded video file')
        return fields, file_name, tmp_path
    except Exception:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)
        raise
    finally:
        spooled.close()


def _probe_video(ffprobe, path):
    cmd = [
        ffprobe, '-v', 'error', '-select_streams', 'v:0',
        '-show_entries', 'stream=width,height,r_frame_rate',
        '-of', 'json', str(path),
    ]
    out = subprocess.check_output(cmd, text=True)
    data = json.loads(out)
    streams = data.get('streams') or []
    if not streams:
        raise RuntimeError('No video stream found in uploaded file')
    st = streams[0]
    w = int(st['width'])
    h = int(st['height'])
    fps_raw = str(st.get('r_frame_rate') or '30/1')
    return w, h, fps_raw


def _nvenc_available(ffmpeg):
    try:
        res = subprocess.run(
            [
                ffmpeg, '-hide_banner', '-loglevel', 'error',
                '-f', 'lavfi', '-i', 'color=c=black:s=64x64:d=0.04',
                '-frames:v', '1', '-c:v', 'h264_nvenc', '-f', 'null', '-',
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=10,
        )
        return res.returncode == 0
    except Exception:
        return False


def build_srvgg_net(torch, nn, num_in_ch=3, num_out_ch=3, num_feat=64, num_conv=32, upscale=4):
    """Minimal self-contained Real-ESRGAN SRVGGNetCompact (no basicsr dependency required)."""
    class SRVGGNetCompact(nn.Module):
        def __init__(self):
            super().__init__()
            self.upscale = upscale
            self.body = nn.ModuleList()
            self.body.append(nn.Conv2d(num_in_ch, num_feat, 3, 1, 1))
            self.body.append(nn.PReLU(num_parameters=num_feat))
            for _ in range(num_conv):
                self.body.append(nn.Conv2d(num_feat, num_feat, 3, 1, 1))
                self.body.append(nn.PReLU(num_parameters=num_feat))
            self.body.append(nn.Conv2d(num_feat, num_out_ch * upscale * upscale, 3, 1, 1))
            self.upsampler = nn.PixelShuffle(upscale)

        def forward(self, x):
            out = x
            for layer in self.body:
                out = layer(out)
            out = self.upsampler(out)
            base = torch.nn.functional.interpolate(x, scale_factor=self.upscale, mode='nearest')
            return out + base

    return SRVGGNetCompact()


def _extract_state_dict(raw):
    if isinstance(raw, dict):
        return raw.get('params_ema') or raw.get('params') or raw
    return raw


class UpscalerRuntime:
    def __init__(self, variant='x4v3'):
        self.variant = variant
        self.lock = threading.Lock()
        self.gpu_lock = threading.Lock()
        self.jobs = {}
        self._cached_key = None
        self._cached_bundle = None

    def snapshot_active(self):
        with self.lock:
            return sum(1 for j in self.jobs.values() if j.get('status') in {'queued', 'running'})

    def _load_model(self, variant, denoise_strength):
        import torch
        import torch.nn as nn
        dni = max(0.0, min(1.0, float(denoise_strength)))
        key = (variant, round(dni, 3))
        if self._cached_key == key and self._cached_bundle is not None:
            return self._cached_bundle

        device = 'cuda' if torch.cuda.is_available() else 'cpu'
        if variant == 'anime':
            net = build_srvgg_net(torch, nn, num_conv=16, upscale=4)
            sd = _extract_state_dict(torch.load(str(MODELS_DIR / 'realesr-animevideov3.pth'), map_location='cpu', weights_only=True))
        else:
            net = build_srvgg_net(torch, nn, num_conv=32, upscale=4)
            sd_main = _extract_state_dict(torch.load(str(MODELS_DIR / 'realesr-general-x4v3.pth'), map_location='cpu', weights_only=True))
            wdn_path = MODELS_DIR / 'realesr-general-wdn-x4v3.pth'
            if dni < 1.0 and wdn_path.is_file():
                sd_wdn = _extract_state_dict(torch.load(str(wdn_path), map_location='cpu', weights_only=True))
                sd = {k: dni * sd_main[k] + (1.0 - dni) * sd_wdn[k] for k in sd_main}
            else:
                sd = sd_main
        net.load_state_dict(sd, strict=True)
        net.eval().to(device)
        if device == 'cuda':
            net = net.half()
        self._cached_key = key
        self._cached_bundle = (torch, device, net)
        return self._cached_bundle

    def start_job(self, input_path, variant, target='1080p', denoise=0.5, sample_seconds=0):
        dep = _load_deployment()
        chosen_variant = (variant or str(dep.get('variant') or self.variant or 'x4v3')).strip().lower()
        if chosen_variant not in {'x4v3', 'anime'}:
            raise ValueError('Unsupported variant; choose x4v3 or anime')
        chosen_target = (target or '1080p').strip().lower()
        if chosen_target not in {'1080p', '4k', '2x', '4x'}:
            raise ValueError('Unsupported target; choose 1080p, 4k, 2x, or 4x')
        denoise_val = float(denoise)
        if not (0.0 <= denoise_val <= 1.0):
            raise ValueError('denoise must be between 0.0 and 1.0')
        sample_val = int(sample_seconds or 0)
        if sample_val < 0 or sample_val > 3600:
            raise ValueError('sample_seconds out of range')

        jid = uuid.uuid4().hex[:16]
        JOBS_DIR.mkdir(parents=True, exist_ok=True)
        out_path = JOBS_DIR / f'{jid}_upscaled.mp4'
        job = {
            'id': jid,
            'status': 'queued',
            'variant': chosen_variant,
            'target': chosen_target,
            'denoise': denoise_val,
            'sample_seconds': sample_val,
            'frames_done': 0,
            'output_file': str(out_path),
            'created': int(time.time()),
            'error': '',
        }
        with self.lock:
            self.jobs[jid] = job
            if len(self.jobs) > 40:
                oldest = sorted(self.jobs.values(), key=lambda x: x['created'])[:-40]
                for old in oldest:
                    if old.get('status') not in {'queued', 'running'}:
                        pathlib.Path(old.get('output_file', '')).unlink(missing_ok=True)
                        self.jobs.pop(old['id'], None)

        threading.Thread(
            target=self._run_job,
            args=(jid, pathlib.Path(input_path), out_path, chosen_variant, chosen_target, denoise_val, sample_val),
            daemon=True,
        ).start()
        return dict(job)

    def _run_job(self, jid, in_path, out_path, variant, target, denoise, sample_seconds):
        with self.lock:
            self.jobs[jid]['status'] = 'running'
        t0 = time.time()
        enc_err_path = None
        torch_mod = None
        device = 'cpu'
        try:
            ffmpeg = shutil.which('ffmpeg') or 'ffmpeg'
            ffprobe = shutil.which('ffprobe') or 'ffprobe'
            w, h, fps_str = _probe_video(ffprobe, in_path)
            if w <= 0 or h <= 0:
                raise RuntimeError('Unable to probe input video dimensions')
            scale = 4
            up_w, up_h = w * scale, h * scale
            out_w, out_h = up_w, up_h
            if target == '1080p':
                out_h = 1080
                out_w = max(2, int(round(up_w * (1080 / up_h) / 2)) * 2)
            elif target == '4k':
                out_h = 2160
                out_w = max(2, int(round(up_w * (2160 / up_h) / 2)) * 2)
            elif target == '2x':
                out_w, out_h = (w * 2) & ~1, (h * 2) & ~1

            with self.gpu_lock:
                torch_mod, device, net = self._load_model(variant, denoise)
                import numpy as np

                in_cmd = [ffmpeg, '-y', '-nostats', '-loglevel', 'error']
                if sample_seconds > 0:
                    in_cmd += ['-t', str(sample_seconds)]
                in_cmd += ['-i', str(in_path), '-f', 'rawvideo', '-pix_fmt', 'rgb24', 'pipe:1']

                use_nvenc = out_w <= 4096 and out_h <= 4096 and _nvenc_available(ffmpeg)
                out_cmd = [
                    ffmpeg, '-y', '-nostats', '-loglevel', 'error',
                    '-f', 'rawvideo', '-pix_fmt', 'rgb24', '-s', f'{up_w}x{up_h}', '-r', fps_str, '-i', 'pipe:0',
                ]
                if sample_seconds > 0:
                    out_cmd += ['-t', str(sample_seconds)]
                out_cmd += ['-i', str(in_path), '-map', '0:v:0', '-map', '1:a?', '-vf', f'scale={out_w}:{out_h}:flags=lanczos']
                if use_nvenc:
                    out_cmd += ['-c:v', 'h264_nvenc']
                else:
                    out_cmd += ['-c:v', 'libx264', '-preset', 'fast', '-crf', '18']
                out_cmd += ['-pix_fmt', 'yuv420p', '-c:a', 'aac', '-b:a', '192k', str(out_path)]

                err_fd, raw_err_path = tempfile.mkstemp(prefix='upscale_fferr_', suffix='.log')
                enc_err_path = pathlib.Path(raw_err_path)
                dec = subprocess.Popen(in_cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
                with os.fdopen(err_fd, 'wb') as err_fp:
                    enc = subprocess.Popen(out_cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=err_fp)
                frame_bytes = w * h * 3
                frames = 0
                try:
                    with torch_mod.inference_mode():
                        while True:
                            raw = dec.stdout.read(frame_bytes)
                            if not raw or len(raw) < frame_bytes:
                                break
                            arr = np.frombuffer(raw, dtype=np.uint8).reshape(h, w, 3).copy()
                            ten = torch_mod.from_numpy(arr).permute(2, 0, 1).unsqueeze(0).to(device)
                            ten = (ten.half() if device == 'cuda' else ten.float()) / 255.0
                            out = net(ten).clamp(0.0, 1.0)
                            out_np = (out.squeeze(0).permute(1, 2, 0).float().cpu().numpy() * 255.0).round().astype(np.uint8)
                            enc.stdin.write(out_np.tobytes())
                            frames += 1
                            if frames % 10 == 0:
                                with self.lock:
                                    self.jobs[jid]['frames_done'] = frames
                finally:
                    if dec.stdout:
                        try:
                            dec.stdout.close()
                        except Exception:
                            pass
                    if enc.stdin:
                        try:
                            enc.stdin.close()
                        except Exception:
                            pass
                    for p_sub, t_wait in ((dec, 30), (enc, 120)):
                        try:
                            p_sub.wait(timeout=t_wait)
                        except Exception:
                            try:
                                p_sub.kill()
                                p_sub.wait(timeout=5)
                            except Exception:
                                pass
                if enc.returncode != 0 or not out_path.is_file():
                    tail_err = ''
                    if enc_err_path and enc_err_path.is_file():
                        tail_err = enc_err_path.read_text(encoding='utf-8', errors='replace')[-400:]
                    raise RuntimeError(tail_err.strip() or 'ffmpeg encode failed')

            with self.lock:
                self.jobs[jid]['frames_done'] = frames
                self.jobs[jid]['elapsed'] = round(time.time() - t0, 2)
                self.jobs[jid]['status'] = 'done'
        except Exception as exc:
            with self.lock:
                self.jobs[jid]['status'] = 'failed'
                self.jobs[jid]['error'] = str(exc)
        finally:
            if torch_mod is not None and device == 'cuda':
                try:
                    torch_mod.cuda.empty_cache()
                except Exception:
                    pass
            if enc_err_path is not None:
                enc_err_path.unlink(missing_ok=True)
            in_path.unlink(missing_ok=True)


WEB_HTML = """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Real-ESRGAN 视频超分修复工作台</title>
<style>
body{font:14px/1.6 -apple-system,BlinkMacSystemFont,"PingFang SC",sans-serif;max-width:920px;margin:32px auto;padding:0 18px;color:#1f2d26;background:#f5f7f6}
.card{background:#fff;border:1px solid #e1e9e4;border-radius:12px;padding:20px;margin-bottom:16px}
h1{font-size:20px;margin:0 0 6px} .muted{color:#68776e;font-size:12px;margin:0 0 14px}
.row{display:flex;gap:12px;flex-wrap:wrap;align-items:center;margin:10px 0}
select,input,button{padding:8px 12px;border-radius:8px;border:1px solid #d4dfd8;background:#fff;font:inherit}
button.primary{background:#287553;border-color:#287553;color:#fff;cursor:pointer;font-weight:600}
button:disabled{opacity:.5;cursor:default}
video{width:100%;max-height:420px;border-radius:10px;background:#000;margin-top:10px}
</style></head><body>
<div class="card"><h1>Real-ESRGAN 零落盘视频超分修复</h1>
<p class="muted">ffmpeg 逐帧直入 GPU 显存推理后管道编码并保留原音轨，自动启用 batch=1 保守显存策略，建议先跑 2 秒试看再出全片。</p>
<div class="row"><input id="file" type="file" accept="video/*">
<select id="target"><option value="1080p" selected>输出 1080p（推荐）</option><option value="4k">输出 4K</option><option value="2x">放大 2x</option><option value="4x">放大 4x</option></select>
<select id="denoise"><option value="0.0">轻度降噪 0.0（保留细节）</option><option value="0.5" selected>均衡降噪 0.5（写实推荐）</option><option value="1.0">强力降噪 1.0</option></select>
<label><input id="sample" type="checkbox" checked> 先只试跑 2 秒</label>
<button id="go" class="primary">提交超分任务</button></div>
<p id="st" class="muted">等待上传视频。</p>
<div class="row"><a id="dl" hidden download="upscaled.mp4"><button type="button">下载修复后视频</button></a></div>
<video id="vid" controls hidden></video></div>
<script>
document.getElementById('go').onclick=async()=>{
 const f=document.getElementById('file').files[0]; if(!f){alert('请先选择视频');return}
 const btn=document.getElementById('go'), st=document.getElementById('st'), dl=document.getElementById('dl'), vid=document.getElementById('vid');
 btn.disabled=true; dl.hidden=true; vid.hidden=true; st.textContent='正在上传视频并启动超分任务…';
 try{
  const fd=new FormData();
  fd.append('file',f); fd.append('target',document.getElementById('target').value);
  fd.append('denoise',document.getElementById('denoise').value);
  if(document.getElementById('sample').checked)fd.append('sample_seconds','2');
  const res=await fetch('/v1/upscale/jobs',{method:'POST',body:fd});
  const j=await res.json(); if(!res.ok)throw new Error(j.error?.message||JSON.stringify(j));
  while(true){
   await new Promise(r=>setTimeout(r,2000));
   const pr=await fetch('/v1/upscale/jobs/'+j.id); const pj=await pr.json();
   if(pj.status==='done'){
    st.textContent='超分完成！共处理 '+pj.frames_done+' 帧，耗时 '+pj.elapsed+' 秒。';
    const url='/v1/upscale/jobs/'+j.id+'/download';
    dl.href=url; dl.hidden=false; vid.src=url; vid.hidden=false; break;
   }
   if(pj.status==='failed')throw new Error(pj.error||'任务失败');
   st.textContent='GPU 推理编码中… 已处理 '+(pj.frames_done||0)+' 帧';
  }
 }catch(e){st.textContent='失败：'+e.message}finally{btn.disabled=false}
};
</script></body></html>"""


def make_handler(root, access, runtime):
    root = pathlib.Path(root)

    class Handler(BaseHTTPRequestHandler):
        protocol_version = 'HTTP/1.1'

        def setup(self):
            super().setup()
            try:
                self.connection.settimeout(120)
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

        def _send_file_stream(self, path, content_type='video/mp4', cors=False):
            total = path.stat().st_size
            rng_hdr = (self.headers.get('Range') or '').strip()
            start = 0
            end = max(0, total - 1)
            status = 200
            if rng_hdr and total > 0:
                m = _RANGE_RE.match(rng_hdr)
                if not m or (m.group(1) == '' and m.group(2) == ''):
                    self.send_response(416)
                    self.send_header('Content-Range', f'bytes */{total}')
                    self.send_header('Connection', 'close')
                    self.end_headers()
                    self.close_connection = True
                    return
                if m.group(1) == '':
                    suffix_len = int(m.group(2))
                    start = max(0, total - suffix_len)
                else:
                    start = int(m.group(1))
                    if m.group(2) != '':
                        end = min(total - 1, int(m.group(2)))
                if start >= total or end < start:
                    self.send_response(416)
                    self.send_header('Content-Range', f'bytes */{total}')
                    self.send_header('Connection', 'close')
                    self.end_headers()
                    self.close_connection = True
                    return
                status = 206

            length = (end - start + 1) if total > 0 else 0
            self.send_response(status)
            self.send_header('Content-Type', content_type)
            self.send_header('Cache-Control', 'no-store')
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.send_header('Accept-Ranges', 'bytes')
            if status == 206:
                self.send_header('Content-Range', f'bytes {start}-{end}/{total}')
            if cors:
                for k, v in OPENAI_CORS_HEADERS.items():
                    self.send_header(k, v)
            self.send_header('Content-Length', str(length))
            self.send_header('Connection', 'close')
            self.end_headers()
            if self.command != 'HEAD' and length > 0:
                with path.open('rb') as fp:
                    fp.seek(start)
                    rem = length
                    while rem > 0:
                        blk = fp.read(min(65536, rem))
                        if not blk:
                            break
                        self.wfile.write(blk)
                        rem -= len(blk)
            self.close_connection = True

        def _is_local_status(self, path):
            if self.command != 'GET' or path != '/_studio/status':
                return False
            if any(self.headers.get(k) for k in ('CF-Connecting-IP', 'X-Forwarded-For', 'X-Forwarded-Proto', 'Forwarded')):
                return False
            host = (self.headers.get('Host') or '').strip()
            return self.client_address[0] in {'127.0.0.1', '::1'} and host in {f'127.0.0.1:{LISTEN_PORT}', f'localhost:{LISTEN_PORT}', ''}

        def _read_body_length(self):
            try:
                length = int(self.headers.get('Content-Length', '0'))
            except ValueError:
                length = -1
            if length <= 0 or length > MAX_UPLOAD_BYTES:
                raise ValueError('Invalid Content-Length')
            return length

        def do_OPTIONS(self):
            if (self.headers.get('X-Forwarded-Proto') or '').lower() == 'http':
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

        def _check_web_or_api(self, allow_session=True):
            try:
                cfg = access.load()
            except Exception:
                access.send_openai_error(self, 503, 'Access configuration unavailable', 'server_error', 'auth_unavailable')
                return False, ''
            if (self.headers.get('X-Forwarded-Proto') or '').lower() == 'http':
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

        def _dispatch(self):
            path = urllib.parse.urlsplit(self.path).path
            if self._is_local_status(path):
                auth_ok = True
                try:
                    access.load()
                except Exception:
                    auth_ok = False
                dep = _load_deployment()
                active = runtime.snapshot_active()
                self._send_json(200, {
                    'ok': True,
                    'auth_ok': auth_ok,
                    'service_type': dep.get('service_type') or 'upscaler',
                    'model': dep.get('model_name') or 'realesr-general-x4v3',
                    'active_requests': active,
                    'busy': active > 0,
                    'upstream_healthy': True,
                })
                return

            if path in {'/v1/models', '/models'}:
                ok, _ = access.check_api(self)
                if not ok:
                    return
                self._send_json(200, {
                    'object': 'list',
                    'data': [
                        {'id': 'realesr-general-x4v3', 'object': 'model', 'owned_by': 'colabstudio'},
                        {'id': 'realesr-animevideov3', 'object': 'model', 'owned_by': 'colabstudio'},
                    ],
                }, cors=True)
                return

            if path == '/v1/upscale/jobs':
                if self.command != 'POST':
                    access.send_openai_error(self, 405, 'Method not allowed', 'invalid_request_error', 'method_not_allowed')
                    return
                ok, _ = self._check_web_or_api(allow_session=True)
                if not ok:
                    return
                tmp_in = None
                handed_off = False
                try:
                    length = self._read_body_length()
                    with open(root / 'admission.lock', 'a', encoding='utf-8') as adm:
                        fcntl.flock(adm, fcntl.LOCK_SH)
                        if (root / 'frozen').exists() or (root / 'draining').exists():
                            access.send_openai_error(self, 409, 'Service is shutting down; new requests are disabled.', 'invalid_request_error', 'draining')
                            return
                    fields, _fname, tmp_in = _parse_multipart_stream(
                        self.headers.get('Content-Type', ''),
                        self.rfile,
                        length,
                        prefix='upscale_in_',
                        default_suffix='.mp4',
                    )
                    variant = str(fields.get('variant', '')).strip().lower()
                    if variant and variant not in {'x4v3', 'anime'}:
                        raise ValueError('Unsupported variant; choose x4v3 or anime')
                    target = str(fields.get('target', '1080p')).strip().lower()
                    if target not in {'1080p', '4k', '2x', '4x'}:
                        raise ValueError('Unsupported target; choose 1080p, 4k, 2x, or 4x')
                    denoise = float(fields.get('denoise') or 0.5)
                    if not (0.0 <= denoise <= 1.0):
                        raise ValueError('denoise must be between 0.0 and 1.0')
                    sample_seconds = int(fields.get('sample_seconds') or 0)
                    if sample_seconds < 0 or sample_seconds > 3600:
                        raise ValueError('sample_seconds out of range')

                    job = runtime.start_job(
                        str(tmp_in),
                        variant=variant,
                        target=target,
                        denoise=denoise,
                        sample_seconds=sample_seconds,
                    )
                    handed_off = True
                    self._send_json(202, {k: v for k, v in job.items() if k != 'output_file'}, cors=True)
                except ValueError as exc:
                    access.send_openai_error(self, 400, str(exc), 'invalid_request_error', 'invalid_request')
                except Exception as exc:
                    print(f'[Upscaler] Job submission error: {type(exc).__name__}: {exc}', file=sys.stderr, flush=True)
                    access.send_openai_error(self, 500, f'Upscale error: {type(exc).__name__}', 'server_error', 'internal_error')
                finally:
                    if not handed_off and tmp_in is not None:
                        tmp_in.unlink(missing_ok=True)
                return

            if path.startswith('/v1/upscale/jobs/'):
                if self.command not in {'GET', 'HEAD'}:
                    access.send_openai_error(self, 405, 'Method not allowed', 'invalid_request_error', 'method_not_allowed')
                    return
                ok, _ = self._check_web_or_api(allow_session=True)
                if not ok:
                    return
                parts = path[len('/v1/upscale/jobs/'):].strip('/').split('/')
                jid = parts[0] if parts else ''
                if not _SAFE_ID_RE.fullmatch(jid):
                    self._send_json(404, {'error': 'Job not found'}, cors=True)
                    return
                with runtime.lock:
                    job = dict(runtime.jobs.get(jid) or {})
                if not job:
                    self._send_json(404, {'error': 'Job not found'}, cors=True)
                    return
                if len(parts) == 2 and parts[1] == 'download':
                    out_p = pathlib.Path(job.get('output_file') or '')
                    if job.get('status') != 'done' or not out_p.is_file():
                        self._send_json(409, {'error': 'Result not ready'}, cors=True)
                        return
                    self._send_file_stream(out_p, 'video/mp4', cors=True)
                    return
                if len(parts) > 1:
                    self._send_json(404, {'error': 'Job endpoint not found'}, cors=True)
                    return
                self._send_json(200, {k: v for k, v in job.items() if k != 'output_file'}, cors=True)
                return

            if not access.check(self):
                return
            if self.command == 'GET' and path == '/':
                self._send_bytes(200, WEB_HTML.encode('utf-8'), 'text/html; charset=utf-8')
                return
            self._send_json(404, {'error': 'Not found'})

    return Handler


def main():
    access = AccessGuard(ROOT, '视频超分修复')
    dep = _load_deployment()
    runtime = UpscalerRuntime(str(dep.get('variant') or 'x4v3'))
    srv = ReusableThreadingHTTPServer(('127.0.0.1', LISTEN_PORT), make_handler(ROOT, access, runtime))
    srv.serve_forever()


if __name__ == '__main__':
    main()
