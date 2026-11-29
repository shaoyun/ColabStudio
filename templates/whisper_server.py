"""Authenticated Faster-Whisper web studio and OpenAI-compatible audio transcription server."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import email.parser
import email.policy
import fcntl
import inspect
import json
import os
import pathlib
import re
import sys
import tempfile
import threading
import time
import urllib.parse
import uuid

from toybox_auth import AccessGuard, OPENAI_CORS_HEADERS

ROOT = pathlib.Path(__file__).resolve().parent
LISTEN_PORT = int(os.environ.get('COLABSTUDIO_GATEWAY_PORT', '8190'))
MAX_UPLOAD_BYTES = 512 * 1024 * 1024
_SAFE_ID_RE = re.compile(r'^[A-Za-z0-9_-]{4,64}$')
_SAFE_SUFFIX_RE = re.compile(r'[^A-Za-z0-9.]')
_BOUNDARY_RE = re.compile(r'boundary=(?:"([^"]+)"|([^\s;]+))', re.I)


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


def _models_cache_dir():
    explicit = os.environ.get('COLABSTUDIO_MODELS_DIR', '').strip()
    if explicit:
        return pathlib.Path(explicit)
    if os.path.exists('/content'):
        return pathlib.Path('/content/.colabstudio-models/faster-whisper')
    hf_home = os.environ.get('HF_HOME', '').strip()
    if hf_home:
        return pathlib.Path(hf_home).parent / 'faster-whisper'
    return ROOT / 'models' / 'faster-whisper'


def _format_ts_srt(seconds):
    ms = max(0, int(round(float(seconds or 0) * 1000)))
    h, rem = divmod(ms, 3600000)
    m, rem = divmod(rem, 60000)
    s, milli = divmod(rem, 1000)
    return f'{h:02d}:{m:02d}:{s:02d},{milli:03d}'


def _format_ts_vtt(seconds):
    return _format_ts_srt(seconds).replace(',', '.')


def _segments_to_srt(segments):
    lines = []
    for idx, seg in enumerate(segments, 1):
        lines.append(str(idx))
        lines.append(f"{_format_ts_srt(seg['start'])} --> {_format_ts_srt(seg['end'])}")
        lines.append(str(seg['text']).strip())
        lines.append('')
    return '\n'.join(lines)


def _segments_to_vtt(segments):
    lines = ['WEBVTT', '']
    for seg in segments:
        lines.append(f"{_format_ts_vtt(seg['start'])} --> {_format_ts_vtt(seg['end'])}")
        lines.append(str(seg['text']).strip())
        lines.append('')
    return '\n'.join(lines)


def _sanitize_suffix(filename, default='.bin'):
    raw = pathlib.Path(str(filename or '')).suffix
    clean = _SAFE_SUFFIX_RE.sub('', raw)[:12]
    if not clean.startswith('.'):
        return default
    return clean if len(clean) >= 2 else default


def _parse_multipart_stream(content_type, rfile, length, prefix='whisper_', default_suffix='.bin'):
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
    file_name = 'audio' + default_suffix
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

        # Stream parts by scanning the boundary markers without loading multi-hundred-MB bodies into bytes objects.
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
                file_name = pathlib.Path(str(fname)).name or ('audio' + default_suffix)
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
            raise ValueError('Missing uploaded audio/video file')
        return fields, file_name, tmp_path
    except Exception:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)
        raise
    finally:
        spooled.close()


class WhisperRuntime:
    def __init__(self, model_name='large-v3-turbo'):
        self.model_name = model_name
        self.state_lock = threading.Lock()
        self.gpu_lock = threading.Lock()
        self.model = None
        self.loaded_name = ''
        self.active_requests = 0
        self.history = []

    def begin_request(self):
        with self.state_lock:
            self.active_requests += 1

    def end_request(self):
        with self.state_lock:
            self.active_requests = max(0, self.active_requests - 1)

    def snapshot_active(self):
        with self.state_lock:
            return self.active_requests

    def snapshot_history(self):
        with self.state_lock:
            return list(self.history)

    def _ensure_model(self):
        dep = _load_deployment()
        wanted = str(dep.get('variant') or self.model_name or 'large-v3-turbo').strip()
        if self.model is not None and self.loaded_name == wanted:
            return self.model
        from faster_whisper import WhisperModel
        import torch
        device = 'cuda' if torch.cuda.is_available() else 'cpu'
        compute = 'float16' if device == 'cuda' else 'int8'
        cache_dir = _models_cache_dir()
        cache_dir.mkdir(parents=True, exist_ok=True)
        self.model = WhisperModel(wanted, device=device, compute_type=compute, download_root=str(cache_dir))
        self.loaded_name = wanted
        return self.model

    def transcribe(self, media_path, language=None, task='transcribe', vad_filter=True, counted=False):
        if not counted:
            self.begin_request()
        t0 = time.time()
        try:
            with self.gpu_lock:
                model = self._ensure_model()
                lang_arg = language.strip() if isinstance(language, str) and language.strip() and language.strip() != 'auto' else None
                seg_iter, info = model.transcribe(
                    str(media_path),
                    language=lang_arg,
                    task='translate' if task == 'translate' else 'transcribe',
                    vad_filter=bool(vad_filter),
                )
                segments = []
                for idx, seg in enumerate(seg_iter):
                    segments.append({
                        'id': idx,
                        'start': float(seg.start),
                        'end': float(seg.end),
                        'text': str(seg.text or '').strip(),
                    })
                text = ' '.join(s['text'] for s in segments if s['text']).strip()
                result = {
                    'id': uuid.uuid4().hex[:16],
                    'model': self.loaded_name or self.model_name,
                    'language': getattr(info, 'language', lang_arg or 'unknown'),
                    'duration': float(getattr(info, 'duration', 0.0) or 0.0),
                    'elapsed': round(time.time() - t0, 2),
                    'text': text,
                    'segments': segments,
                    'srt': _segments_to_srt(segments),
                    'vtt': _segments_to_vtt(segments),
                    'created': int(time.time()),
                }
            with self.state_lock:
                self.history.insert(0, {
                    'id': result['id'],
                    'language': result['language'],
                    'duration': result['duration'],
                    'elapsed': result['elapsed'],
                    'preview': text[:120],
                    'created': result['created'],
                })
                self.history = self.history[:20]
            return result
        finally:
            if not counted:
                self.end_request()


WEB_HTML = """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Faster-Whisper 批量音视频转写</title>
<style>
body{font:14px/1.6 -apple-system,BlinkMacSystemFont,"PingFang SC",sans-serif;max-width:920px;margin:32px auto;padding:0 18px;color:#1f2d26;background:#f5f7f6}
.card{background:#fff;border:1px solid #e1e9e4;border-radius:12px;padding:20px;margin-bottom:16px}
h1{font-size:20px;margin:0 0 6px} .muted{color:#68776e;font-size:12px;margin:0 0 14px}
.row{display:flex;gap:12px;flex-wrap:wrap;align-items:center;margin:10px 0}
select,input[type=file],button{padding:8px 12px;border-radius:8px;border:1px solid #d4dfd8;background:#fff;font:inherit}
button.primary{background:#287553;border-color:#287553;color:#fff;cursor:pointer;font-weight:600}
button:disabled{opacity:.5;cursor:default}
pre{background:#12251c;color:#e0ece4;padding:14px;border-radius:8px;overflow:auto;max-height:420px;white-space:pre-wrap}
</style></head><body>
<div class="card"><h1>Faster-Whisper 音视频转写工作台</h1>
<p class="muted">支持本地上传音视频一键生成带时间戳的 SRT / VTT 字幕或纯文本，也可通过 OpenAI 兼容接口 <code>POST /v1/audio/transcriptions</code> 远程批量调用。</p>
<div class="row"><input id="file" type="file" accept="audio/*,video/*">
<select id="lang"><option value="auto">自动检测语种</option><option value="zh">中文 (zh)</option><option value="en">英文 (en)</option><option value="ja">日语 (ja)</option></select>
<select id="fmt"><option value="srt">输出 SRT 字幕</option><option value="vtt">输出 VTT 字幕</option><option value="text">纯文本 TXT</option><option value="verbose_json">完整 JSON</option></select>
<button id="go" class="primary">开始转写</button></div>
<p id="st" class="muted">选择音视频文件后开始处理。</p>
<div class="row"><button id="dl" disabled>下载结果文件</button></div>
<pre id="out">转写结果将显示在这里。</pre></div>
<script>
let lastText='', lastExt='srt';
document.getElementById('go').onclick=async()=>{
 const f=document.getElementById('file').files[0]; if(!f){alert('请先选择音视频文件');return}
 const btn=document.getElementById('go'), st=document.getElementById('st'), out=document.getElementById('out'), dl=document.getElementById('dl');
 btn.disabled=true; dl.disabled=true; st.textContent='正在上传并转写，请稍候…';
 try{
  const fd=new FormData();
  fd.append('file',f); fd.append('language',document.getElementById('lang').value);
  const fmt=document.getElementById('fmt').value; fd.append('response_format',fmt);
  const res=await fetch('/api/transcribe',{method:'POST',body:fd});
  const txt=await res.text();
  if(!res.ok)throw new Error(txt);
  lastText=txt; lastExt=fmt==='verbose_json'?'json':(fmt==='text'?'txt':fmt);
  out.textContent=txt; st.textContent='转写完成！'; dl.disabled=false;
 }catch(e){st.textContent='转写失败：'+e.message}finally{btn.disabled=false}
};
document.getElementById('dl').onclick=()=>{
 const a=document.createElement('a');
 a.href=URL.createObjectURL(new Blob([lastText],{type:'text/plain;charset=utf-8'}));
 a.download='transcript.'+lastExt; a.click();
};
</script></body></html>"""


def make_handler(root, access, runtime):
    root = pathlib.Path(root)
    try:
        _supports_counted = 'counted' in inspect.signature(runtime.transcribe).parameters
    except Exception:
        _supports_counted = False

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
                    'service_type': dep.get('service_type') or 'whisper',
                    'model': dep.get('model_name') or ('faster-whisper-' + runtime.model_name),
                    'active_requests': active,
                    'busy': active > 0,
                    'upstream_healthy': True,
                })
                return

            if path in {'/v1/models', '/models', '/v1/audio/transcriptions', '/audio/transcriptions'}:
                ok, _ = access.check_api(self)
                if not ok:
                    return
                if self.command == 'GET' and path in {'/v1/models', '/models'}:
                    dep = _load_deployment()
                    mid = dep.get('model_name') or ('faster-whisper-' + runtime.model_name)
                    self._send_json(200, {
                        'object': 'list',
                        'data': [
                            {'id': mid, 'object': 'model', 'created': int(time.time()), 'owned_by': 'colabstudio'},
                            {'id': 'whisper-1', 'object': 'model', 'created': int(time.time()), 'owned_by': 'colabstudio'},
                        ],
                    }, cors=True)
                    return
                if self.command != 'POST':
                    access.send_openai_error(self, 405, 'Method not allowed', 'invalid_request_error', 'method_not_allowed')
                    return
                self._handle_transcribe(api_mode=True)
                return

            if not access.check(self):
                return
            if self.command == 'GET' and path == '/':
                self._send_bytes(200, WEB_HTML.encode('utf-8'), 'text/html; charset=utf-8')
                return
            if self.command == 'GET' and path == '/api/history':
                items = runtime.snapshot_history() if hasattr(runtime, 'snapshot_history') else list(getattr(runtime, 'history', []))
                self._send_json(200, {'items': items})
                return
            if self.command == 'POST' and path == '/api/transcribe':
                self._handle_transcribe(api_mode=False)
                return
            self._send_json(404, {'error': 'Not found'})

        def _handle_transcribe(self, api_mode=False):
            tmp_path = None
            began = False
            try:
                length = self._read_body_length()
                with open(root / 'admission.lock', 'a', encoding='utf-8') as adm:
                    fcntl.flock(adm, fcntl.LOCK_SH)
                    if (root / 'frozen').exists() or (root / 'draining').exists():
                        if api_mode:
                            access.send_openai_error(self, 409, 'Service is shutting down; new requests are disabled.', 'invalid_request_error', 'draining')
                        else:
                            self._send_json(409, {'error': 'Service is shutting down; new requests are disabled.'})
                        return
                    if hasattr(runtime, 'begin_request'):
                        runtime.begin_request()
                        began = True
                fields, _fname, tmp_path = _parse_multipart_stream(
                    self.headers.get('Content-Type', ''),
                    self.rfile,
                    length,
                    prefix='whisper_',
                    default_suffix='.bin',
                )
                kwargs = {'language': fields.get('language'), 'task': fields.get('task', 'transcribe')}
                if began and _supports_counted:
                    kwargs['counted'] = True
                res = runtime.transcribe(str(tmp_path), **kwargs)
                fmt = (fields.get('response_format') or 'json').lower()
                if fmt == 'srt':
                    self._send_bytes(200, res['srt'].encode('utf-8'), 'text/plain; charset=utf-8', cors=api_mode)
                elif fmt == 'vtt':
                    self._send_bytes(200, res['vtt'].encode('utf-8'), 'text/vtt; charset=utf-8', cors=api_mode)
                elif fmt == 'text':
                    self._send_bytes(200, res['text'].encode('utf-8'), 'text/plain; charset=utf-8', cors=api_mode)
                elif fmt == 'verbose_json':
                    self._send_json(200, res, cors=api_mode)
                else:
                    self._send_json(200, {'text': res['text'], 'language': res['language'], 'duration': res['duration']}, cors=api_mode)
            except ValueError as exc:
                if api_mode:
                    access.send_openai_error(self, 400, str(exc), 'invalid_request_error', 'invalid_request')
                else:
                    self._send_json(400, {'error': str(exc)})
            except Exception as exc:
                print(f'[Whisper] Transcription error: {type(exc).__name__}: {exc}', file=sys.stderr, flush=True)
                if api_mode:
                    access.send_openai_error(self, 500, f'Transcription failed: {type(exc).__name__}', 'server_error', 'internal_error')
                else:
                    self._send_json(500, {'error': f'Transcription failed ({type(exc).__name__})'})
            finally:
                if began and hasattr(runtime, 'end_request'):
                    runtime.end_request()
                if tmp_path is not None:
                    tmp_path.unlink(missing_ok=True)

    return Handler


def main():
    access = AccessGuard(ROOT, 'Faster-Whisper')
    dep = _load_deployment()
    runtime = WhisperRuntime(str(dep.get('variant') or 'large-v3-turbo'))
    srv = ReusableThreadingHTTPServer(('127.0.0.1', LISTEN_PORT), make_handler(ROOT, access, runtime))
    srv.serve_forever()


if __name__ == '__main__':
    main()
