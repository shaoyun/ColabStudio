"""Unified security + OpenAI/Anthropic reverse-proxy gateway for GLM-5.3-Flash and Qwen3.8-27B."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import fcntl
import http.client
import json
import os
import pathlib
import re
import sys
import threading
import time
import urllib.parse
import uuid

from toybox_auth import AccessGuard, OPENAI_CORS_HEADERS

ROOT = pathlib.Path(__file__).resolve().parent
GATEWAY_PORT = int(os.environ.get('COLABSTUDIO_GATEWAY_PORT', '8190'))
UPSTREAM_HOST = os.environ.get('COLABSTUDIO_UPSTREAM_HOST', '127.0.0.1')
UPSTREAM_PORT = int(os.environ.get('COLABSTUDIO_UPSTREAM_PORT', '8090'))
MAX_BODY_BYTES = 128 * 1024 * 1024

_SECRET_QUERY_RE = re.compile(r'([?&](?:api_key|token|key)=)[^&\s#]+', re.I)
_TOYBOX_TOKEN_RE = re.compile(r'\bsk-toybox-[A-Za-z0-9_-]+\b')

_API_EXACT_PATHS = frozenset({
    '/v1/models', '/models',
    '/v1/chat/completions', '/chat/completions',
    '/v1/completions', '/completions',
    '/v1/responses', '/responses',
    '/v1/messages', '/messages', '/v1/v1/messages',
    '/v1/messages/count_tokens', '/messages/count_tokens', '/v1/v1/messages/count_tokens',
    '/tokenize', '/detokenize',
})
_API_MODEL_RE = re.compile(r'^/(?:v1/)?models/[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)?$')
_ANTHROPIC_PATHS = frozenset({
    '/v1/messages', '/messages', '/v1/v1/messages',
    '/v1/messages/count_tokens', '/messages/count_tokens', '/v1/v1/messages/count_tokens',
})
_MUTATING_INFERENCE_PATHS = frozenset({
    '/v1/chat/completions', '/chat/completions',
    '/v1/completions', '/completions',
    '/v1/responses', '/responses',
    '/v1/messages', '/messages', '/v1/v1/messages',
})
_HOP_BY_HOP_HEADERS = frozenset({
    'connection', 'keep-alive', 'proxy-authenticate', 'proxy-authorization',
    'te', 'trailers', 'transfer-encoding', 'upgrade',
})


def redact_text(val):
    s = _TOYBOX_TOKEN_RE.sub('[REDACTED]', str(val or ''))
    return _SECRET_QUERY_RE.sub(r'\1[REDACTED]', s)


def _split_clean_path(raw_target):
    raw = str(raw_target or '')
    if '#' in raw or '\\' in raw:
        return None
    raw_path = urllib.parse.urlsplit(raw).path
    if not raw_path.startswith('/') or '//' in raw_path:
        return None
    lowered = raw_path.lower()
    if '..' in raw_path or '%2e' in lowered or '%2f' in lowered or '%5c' in lowered:
        return None
    if len(raw_path) > 1 and raw_path.endswith('/'):
        raw_path = raw_path.rstrip('/')
    return raw_path


def is_api_path(raw_target):
    raw_path = _split_clean_path(raw_target)
    if not raw_path:
        return False
    if raw_path in _API_EXACT_PATHS:
        return True
    return bool(_API_MODEL_RE.fullmatch(raw_path))


def is_anthropic_path(raw_target):
    raw_path = _split_clean_path(raw_target)
    if not raw_path:
        return False
    return raw_path in _ANTHROPIC_PATHS


def _extract_deployment_meta(root):
    dep_path = pathlib.Path(root) / 'deployment.json'
    if dep_path.is_file():
        try:
            data = json.loads(dep_path.read_text(encoding='utf-8'))
            if isinstance(data, dict):
                return data
        except Exception:
            pass
    return {}


def _service_title(dep):
    stype = str(dep.get('service_type') or '').strip().lower()
    if stype == 'glm53':
        return 'GLM-5.3-Flash'
    if stype == 'qwen38':
        return 'Qwen3.8-27B'
    if stype == 'qwen4':
        return 'Qwen4-35B-A3B'
    if stype == 'inkling2':
        return 'Inkling-2-Mini'
    return str(dep.get('model_name') or 'ColabStudio LLM')


def _anthropic_to_openai_payload(body, default_model):
    messages = []
    sys_prompt = body.get('system')
    if isinstance(sys_prompt, str) and sys_prompt.strip():
        messages.append({'role': 'system', 'content': sys_prompt})
    elif isinstance(sys_prompt, list):
        txt = '\n'.join(str(b.get('text') or '') for b in sys_prompt if isinstance(b, dict) and b.get('type') == 'text').strip()
        if txt:
            messages.append({'role': 'system', 'content': txt})

    for m in body.get('messages') or []:
        if not isinstance(m, dict):
            continue
        role = m.get('role') or 'user'
        content = m.get('content')
        if isinstance(content, str):
            messages.append({'role': role, 'content': content})
            continue
        if not isinstance(content, list):
            messages.append({'role': role, 'content': ''})
            continue

        parts = []
        thinking_parts = []
        tool_calls = []
        tool_results = []
        for b in content:
            if not isinstance(b, dict):
                continue
            btype = b.get('type')
            if btype == 'thinking':
                th = str(b.get('thinking') or '')
                if th:
                    thinking_parts.append(th)
            elif btype == 'text':
                parts.append({'type': 'text', 'text': str(b.get('text') or '')})
            elif btype == 'image':
                src = b.get('source') or {}
                if isinstance(src, dict):
                    if src.get('type') == 'base64' and src.get('data'):
                        mt = src.get('media_type') or 'image/png'
                        parts.append({'type': 'image_url', 'image_url': {'url': f'data:{mt};base64,{src["data"]}'}})
                    elif src.get('type') == 'url' and src.get('url'):
                        img_url = str(src['url']).strip()
                        if not img_url.lower().startswith('data:'):
                            raise ValueError('External image URLs are disabled; send base64 or data: URI images')
                        parts.append({'type': 'image_url', 'image_url': {'url': img_url}})
            elif btype == 'tool_use':
                tool_calls.append({
                    'id': b.get('id') or ('call_' + uuid.uuid4().hex[:12]),
                    'type': 'function',
                    'function': {
                        'name': str(b.get('name') or ''),
                        'arguments': json.dumps(b.get('input') or {}, ensure_ascii=False),
                    },
                })
            elif btype == 'tool_result':
                rc = b.get('content')
                rc_parts = []
                if isinstance(rc, list):
                    for x in rc:
                        if not isinstance(x, dict):
                            continue
                        xt = x.get('type')
                        if xt == 'image':
                            rsrc = x.get('source') or {}
                            if isinstance(rsrc, dict) and rsrc.get('type') == 'base64' and rsrc.get('data'):
                                mt = rsrc.get('media_type') or 'image/png'
                                rc_parts.append({'type': 'image_url', 'image_url': {'url': f'data:{mt};base64,{rsrc["data"]}'}})
                            elif isinstance(rsrc, dict) and rsrc.get('type') == 'url' and rsrc.get('url'):
                                img_url = str(rsrc['url']).strip()
                                if not img_url.lower().startswith('data:'):
                                    raise ValueError('External image URLs are disabled; send base64 or data: URI images')
                                rc_parts.append({'type': 'image_url', 'image_url': {'url': img_url}})
                        elif x.get('text') is not None:
                            rc_parts.append({'type': 'text', 'text': str(x.get('text') or '')})
                    if rc_parts and all(p.get('type') == 'text' for p in rc_parts):
                        rc_val = '\n'.join(p['text'] for p in rc_parts)
                    else:
                        rc_val = rc_parts if rc_parts else ''
                else:
                    rc_val = '' if rc is None else str(rc)
                if b.get('is_error'):
                    if isinstance(rc_val, str):
                        rc_val = f'[Tool Error] {rc_val}' if rc_val else '[Tool Error]'
                    elif isinstance(rc_val, list):
                        rc_val = [{'type': 'text', 'text': '[Tool Error]'}] + rc_val
                tool_results.append({
                    'role': 'tool',
                    'tool_call_id': b.get('tool_use_id') or 'call_0',
                    'content': rc_val,
                })

        if tool_results:
            messages.extend(tool_results)
        if parts or tool_calls or thinking_parts:
            msg_out = {'role': role}
            if parts and all(p.get('type') == 'text' for p in parts):
                msg_out['content'] = '\n'.join(p['text'] for p in parts)
            elif parts:
                msg_out['content'] = parts
            else:
                msg_out['content'] = '' if not tool_calls else None
            if thinking_parts and role == 'assistant':
                msg_out['reasoning_content'] = '\n'.join(thinking_parts)
            if tool_calls:
                msg_out['tool_calls'] = tool_calls
            messages.append(msg_out)

    thinking = body.get('thinking')
    enable_thinking = True
    if isinstance(thinking, dict) and thinking.get('type') == 'disabled':
        enable_thinking = False

    stream = bool(body.get('stream', False))
    oai = {
        'model': body.get('model') or default_model,
        'messages': messages,
        'max_tokens': int(body.get('max_tokens') or 8192),
        'stream': stream,
        'chat_template_kwargs': {'enable_thinking': enable_thinking},
    }
    if stream:
        oai['stream_options'] = {'include_usage': True}
    tc_in = body.get('tool_choice')
    if isinstance(tc_in, dict):
        tctype = tc_in.get('type')
        if tctype == 'auto':
            oai['tool_choice'] = 'auto'
        elif tctype == 'any':
            oai['tool_choice'] = 'required'
        elif tctype == 'none':
            oai['tool_choice'] = 'none'
        elif tctype == 'tool' and tc_in.get('name'):
            oai['tool_choice'] = {'type': 'function', 'function': {'name': str(tc_in['name'])}}
    for key in ('temperature', 'top_p', 'top_k', 'stop_sequences'):
        if body.get(key) is not None:
            oai['stop' if key == 'stop_sequences' else key] = body[key]
    if body.get('tools'):
        tools_out = []
        for t in body['tools']:
            if isinstance(t, dict) and t.get('name'):
                tools_out.append({
                    'type': 'function',
                    'function': {
                        'name': t['name'],
                        'description': t.get('description', ''),
                        'parameters': t.get('input_schema') or {'type': 'object', 'properties': {}},
                    },
                })
        if tools_out:
            oai['tools'] = tools_out
    return oai


def _openai_to_anthropic_response(oai_obj, req_model):
    choices = oai_obj.get('choices') or []
    msg = choices[0].get('message', {}) if choices else {}
    finish = choices[0].get('finish_reason') if choices else 'stop'
    content = []
    reasoning = msg.get('reasoning_content') or msg.get('reasoning')
    if reasoning:
        content.append({'type': 'thinking', 'thinking': str(reasoning)})
    text = msg.get('content')
    if text:
        content.append({'type': 'text', 'text': str(text)})
    for tc in msg.get('tool_calls') or []:
        fn = tc.get('function') or {}
        raw_args = fn.get('arguments') or '{}'
        try:
            inp = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
        except Exception:
            inp = {'raw': str(raw_args)}
        content.append({
            'type': 'tool_use',
            'id': tc.get('id') or ('toolu_' + uuid.uuid4().hex[:16]),
            'name': str(fn.get('name') or ''),
            'input': inp if isinstance(inp, dict) else {'value': inp},
        })
    if not content:
        content.append({'type': 'text', 'text': ''})
    stop_reason = 'tool_use' if finish == 'tool_calls' else ('max_tokens' if finish == 'length' else 'end_turn')
    usage = oai_obj.get('usage') or {}
    return {
        'id': 'msg_' + uuid.uuid4().hex[:20],
        'type': 'message',
        'role': 'assistant',
        'model': req_model or oai_obj.get('model') or '',
        'content': content,
        'stop_reason': stop_reason,
        'stop_sequence': None,
        'usage': {
            'input_tokens': int(usage.get('prompt_tokens') or 0),
            'output_tokens': int(usage.get('completion_tokens') or 0),
        },
    }


class GatewayState:
    def __init__(self, root, upstream_host, upstream_port):
        self.root = pathlib.Path(root)
        self.upstream_host = upstream_host
        self.upstream_port = int(upstream_port)
        self.lock = threading.Lock()
        self.active_requests = 0

    def inc_active(self):
        with self.lock:
            self.active_requests += 1

    def dec_active(self):
        with self.lock:
            self.active_requests = max(0, self.active_requests - 1)

    def snapshot_active(self):
        with self.lock:
            return self.active_requests

    def upstream_healthy(self):
        conn = None
        try:
            conn = http.client.HTTPConnection(self.upstream_host, self.upstream_port, timeout=2.5)
            conn.request('GET', '/v1/models')
            resp = conn.getresponse()
            resp.read()
            return 200 <= resp.status < 300
        except Exception:
            return False
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass


def make_handler(root, access, state):
    root = pathlib.Path(root)

    class GatewayHandler(BaseHTTPRequestHandler):
        protocol_version = 'HTTP/1.1'

        def setup(self):
            super().setup()
            self._headers_sent = False
            try:
                self.request.settimeout(120)
            except Exception:
                pass

        def send_response(self, code, message=None):
            self._headers_sent = True
            super().send_response(code, message)

        def log_message(self, fmt, *args):
            safe_args = tuple(redact_text(a) if isinstance(a, str) else a for a in args)
            sys.stderr.write('%s - - [%s] %s\n' % (self.address_string(), self.log_date_time_string(), redact_text(fmt) % safe_args))
            sys.stderr.flush()

        def _send_json(self, status, data, cors=False):
            raw = json.dumps(data, ensure_ascii=False).encode('utf-8')
            self.send_response(status)
            self.send_header('Content-Type', 'application/json; charset=utf-8')
            self.send_header('Cache-Control', 'no-store')
            self.send_header('X-Content-Type-Options', 'nosniff')
            if cors:
                for k, v in OPENAI_CORS_HEADERS.items():
                    self.send_header(k, v)
            self.send_header('Content-Length', str(len(raw)))
            self.end_headers()
            if self.command != 'HEAD':
                self.wfile.write(raw)

        def _is_local_status_request(self, path):
            if self.command != 'GET' or path not in {'/_studio/status', '/api/config'}:
                return False
            host = self.headers.get('Host', '')
            forwarded = any(self.headers.get(k) for k in ('CF-Connecting-IP', 'X-Forwarded-For', 'X-Forwarded-Proto', 'Forwarded'))
            expected_hosts = {f'127.0.0.1:{GATEWAY_PORT}', f'localhost:{GATEWAY_PORT}', '127.0.0.1:8190', 'localhost:8190'}
            return host in expected_hosts and self.client_address[0] in {'127.0.0.1', '::1'} and not forwarded

        def _read_body(self):
            te = (self.headers.get('Transfer-Encoding') or '').lower()
            if 'chunked' in te:
                return None, 'Chunked request body is not supported'
            raw_len = self.headers.get('Content-Length')
            if not raw_len:
                return b'', None
            try:
                length = int(raw_len)
            except ValueError:
                return None, 'Invalid Content-Length'
            if length < 0 or length > MAX_BODY_BYTES:
                return None, 'Request body too large'
            if length == 0:
                return b'', None
            return self.rfile.read(length), None

        def _authorize_api_request(self):
            protocol = 'anthropic' if is_anthropic_path(self.path) else 'openai'
            has_api_header = bool(access.extract_api_token(self, allow_query=False))
            if has_api_header:
                ok, _ = access.check_api_protocol(self, protocol=protocol, allow_query=False)
                return ok
            try:
                cfg = access.load()
            except Exception:
                access.send_openai_error(self, 503, 'Access configuration unavailable', 'server_error', 'auth_unavailable', protocol=protocol)
                return False
            if self.headers.get('X-Forwarded-Proto', '').lower() == 'http':
                access.send_openai_error(self, 403, 'HTTPS required', 'invalid_request_error', 'https_required', protocol=protocol)
                return False
            if access.valid(self.headers.get('Cookie'), cfg):
                if self.command in {'POST', 'PUT', 'PATCH', 'DELETE'}:
                    origin = urllib.parse.urlsplit(self.headers.get('Origin', ''))
                    if origin.scheme not in {'http', 'https'} or origin.netloc != self.headers.get('Host', ''):
                        access.send_openai_error(self, 403, 'Origin rejected', 'invalid_request_error', 'origin_rejected', protocol=protocol)
                        return False
                return True
            access.send_openai_error(self, 401, 'Invalid API Key', 'authentication_error' if protocol == 'anthropic' else 'invalid_request_error', 'invalid_api_key', protocol=protocol)
            return False

        def _forward_headers(self, body_len):
            out = {}
            strip_headers = {
                'host', 'content-length', 'cookie', 'authorization', 'x-api-key', 'x-goog-api-key',
                'origin', 'referer', 'x-forwarded-host', 'x-forwarded-proto', 'x-forwarded-for', 'forwarded',
                'cf-connecting-ip', 'cf-ray', 'cf-visitor', 'cf-ipcountry',
                'sec-fetch-site', 'sec-fetch-mode', 'sec-fetch-dest', 'sec-fetch-user',
            }
            for k, v in self.headers.items():
                kl = k.lower()
                if kl in _HOP_BY_HOP_HEADERS or kl in strip_headers:
                    continue
                out[k] = v
            out['Host'] = f'{state.upstream_host}:{state.upstream_port}'
            out['Content-Length'] = str(body_len)
            out['Connection'] = 'close'
            return out

        def _proxy_upstream(self, method, target_path, body_bytes, headers, add_cors=False):
            conn = http.client.HTTPConnection(state.upstream_host, state.upstream_port, timeout=900)
            try:
                conn.request(method, target_path, body=body_bytes if method in {'POST', 'PUT', 'PATCH'} else None, headers=headers)
                resp = conn.getresponse()
                ct = (resp.getheader('Content-Type') or '').lower()
                is_sse = 'text/event-stream' in ct
                self.send_response(resp.status)
                has_ct = False
                for hk, hv in resp.getheaders():
                    hl = hk.lower()
                    if hl in _HOP_BY_HOP_HEADERS or hl == 'content-length':
                        continue
                    if add_cors and hl.startswith('access-control-'):
                        continue
                    if is_sse and hl == 'cache-control':
                        continue
                    if hl == 'content-type':
                        has_ct = True
                    self.send_header(hk, hv)
                if not has_ct:
                    self.send_header('Content-Type', 'application/octet-stream')
                if add_cors:
                    for ck, cv in OPENAI_CORS_HEADERS.items():
                        self.send_header(ck, cv)
                if is_sse:
                    self.send_header('Cache-Control', 'no-cache')
                    self.send_header('X-Accel-Buffering', 'no')
                    self.send_header('Connection', 'close')
                    self.end_headers()
                    self.close_connection = True
                    if method != 'HEAD':
                        while True:
                            chunk = resp.read1(4096) if hasattr(resp, 'read1') else resp.read(1024)
                            if not chunk:
                                break
                            self.wfile.write(chunk)
                            self.wfile.flush()
                else:
                    payload = resp.read() if method != 'HEAD' else b''
                    self.send_header('Content-Length', str(len(payload)))
                    self.end_headers()
                    if method != 'HEAD' and payload:
                        self.wfile.write(payload)
                        self.wfile.flush()
            finally:
                try:
                    conn.close()
                except Exception:
                    pass

        def _try_upstream_json(self, method, target_path, body_bytes, headers):
            conn = http.client.HTTPConnection(state.upstream_host, state.upstream_port, timeout=900)
            try:
                conn.request(method, target_path, body=body_bytes, headers=headers)
                resp = conn.getresponse()
                if resp.status in (404, 405, 501):
                    resp.read()
                    return None
                ct = (resp.getheader('Content-Type') or '').lower()
                if 'text/event-stream' in ct:
                    self.send_response(resp.status)
                    for hk, hv in resp.getheaders():
                        hl = hk.lower()
                        if hl in _HOP_BY_HOP_HEADERS or hl == 'content-length' or hl == 'cache-control' or hl.startswith('access-control-'):
                            continue
                        self.send_header(hk, hv)
                    for ck, cv in OPENAI_CORS_HEADERS.items():
                        self.send_header(ck, cv)
                    self.send_header('Cache-Control', 'no-cache')
                    self.send_header('X-Accel-Buffering', 'no')
                    self.send_header('Connection', 'close')
                    self.end_headers()
                    self.close_connection = True
                    while True:
                        chunk = resp.read1(4096) if hasattr(resp, 'read1') else resp.read(1024)
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        self.wfile.flush()
                    return 'streamed'
                raw = resp.read()
                self.send_response(resp.status)
                for hk, hv in resp.getheaders():
                    hl = hk.lower()
                    if hl in _HOP_BY_HOP_HEADERS or hl == 'content-length' or hl.startswith('access-control-'):
                        continue
                    self.send_header(hk, hv)
                for ck, cv in OPENAI_CORS_HEADERS.items():
                    self.send_header(ck, cv)
                self.send_header('Content-Length', str(len(raw)))
                self.end_headers()
                if raw:
                    self.wfile.write(raw)
                    self.wfile.flush()
                return 'sent'
            finally:
                try:
                    conn.close()
                except Exception:
                    pass

        def _handle_anthropic_fallback(self, body_bytes, path):
            if self.command != 'POST':
                access.send_openai_error(self, 405, 'Method not allowed', 'invalid_request_error', 'method_not_allowed', protocol='anthropic')
                return
            try:
                body = json.loads(body_bytes.decode('utf-8')) if body_bytes else {}
                if not isinstance(body, dict):
                    raise ValueError('JSON body must be an object')
            except Exception:
                access.send_openai_error(self, 400, 'Invalid JSON body', 'invalid_request_error', 'invalid_json', protocol='anthropic')
                return

            if path.endswith('/count_tokens'):
                token_payload = {
                    'system': body.get('system'),
                    'tools': body.get('tools'),
                    'messages': body.get('messages', []),
                }
                raw_txt = json.dumps(token_payload, ensure_ascii=False)
                tok_res = None
                conn = http.client.HTTPConnection(state.upstream_host, state.upstream_port, timeout=15)
                try:
                    req_b = json.dumps({'content': raw_txt}).encode('utf-8')
                    conn.request('POST', '/tokenize', body=req_b, headers={'Content-Type': 'application/json', 'Content-Length': str(len(req_b))})
                    r = conn.getresponse()
                    if r.status == 200:
                        obj = json.loads(r.read().decode('utf-8'))
                        if isinstance(obj.get('tokens'), list):
                            tok_res = max(1, len(obj['tokens']))
                except Exception:
                    pass
                finally:
                    try:
                        conn.close()
                    except Exception:
                        pass
                if tok_res is None:
                    tok_res = max(1, len(raw_txt) // 3)
                self._send_json(200, {'input_tokens': tok_res}, cors=True)
                return

            dep = _extract_deployment_meta(root)
            try:
                oai_payload = _anthropic_to_openai_payload(body, dep.get('model_name') or 'model')
            except (TypeError, ValueError) as exc:
                access.send_openai_error(self, 400, f'Invalid Anthropic payload: {exc}', 'invalid_request_error', 'invalid_request', protocol='anthropic')
                return
            req_bytes = json.dumps(oai_payload, ensure_ascii=False).encode('utf-8')
            conn = http.client.HTTPConnection(state.upstream_host, state.upstream_port, timeout=900)
            try:
                conn.request('POST', '/v1/chat/completions', body=req_bytes, headers={'Content-Type': 'application/json', 'Content-Length': str(len(req_bytes)), 'Connection': 'close'})
                resp = conn.getresponse()
                if resp.status >= 400:
                    raw_err = resp.read().decode('utf-8', 'replace')
                    ant_err_type = {
                        400: 'invalid_request_error',
                        401: 'authentication_error',
                        403: 'permission_error',
                        404: 'not_found_error',
                        429: 'rate_limit_error',
                        503: 'overloaded_error',
                        529: 'overloaded_error',
                    }.get(resp.status, 'api_error')
                    access.send_openai_error(self, resp.status, raw_err[:400] or 'Upstream error', ant_err_type, 'upstream_error', protocol='anthropic')
                    return

                if not oai_payload.get('stream'):
                    raw = resp.read()
                    oai_obj = json.loads(raw.decode('utf-8'))
                    ant_obj = _openai_to_anthropic_response(oai_obj, str(body.get('model') or oai_payload['model']))
                    self._send_json(200, ant_obj, cors=True)
                    return

                self.send_response(200)
                self.send_header('Content-Type', 'text/event-stream; charset=utf-8')
                self.send_header('Cache-Control', 'no-cache')
                self.send_header('X-Accel-Buffering', 'no')
                self.send_header('Connection', 'close')
                for ck, cv in OPENAI_CORS_HEADERS.items():
                    self.send_header(ck, cv)
                self.end_headers()
                self.close_connection = True

                msg_id = 'msg_' + uuid.uuid4().hex[:20]
                model_label = str(body.get('model') or oai_payload['model'])
                def emit(ev, data_obj):
                    line = f'event: {ev}\ndata: {json.dumps(data_obj, ensure_ascii=False)}\n\n'.encode('utf-8')
                    self.wfile.write(line)
                    self.wfile.flush()

                emit('message_start', {'type': 'message_start', 'message': {'id': msg_id, 'type': 'message', 'role': 'assistant', 'model': model_label, 'content': [], 'stop_reason': None, 'stop_sequence': None, 'usage': {'input_tokens': 0, 'output_tokens': 0}}})
                block_idx = -1
                cur_type = None
                out_tokens = 0
                in_tokens = 0
                finish_reason = 'stop'
                tc_acc = {}

                while True:
                    raw_line = resp.readline()
                    if not raw_line:
                        break
                    s = raw_line.decode('utf-8', 'replace').strip()
                    if not s.startswith('data:'):
                        continue
                    data_str = s[5:].strip()
                    if data_str == '[DONE]':
                        break
                    try:
                        chunk = json.loads(data_str)
                    except Exception:
                        continue
                    usage = chunk.get('usage') or {}
                    if usage.get('prompt_tokens'):
                        in_tokens = int(usage['prompt_tokens'])
                    if usage.get('completion_tokens'):
                        out_tokens = max(out_tokens, int(usage['completion_tokens']))
                    choices = chunk.get('choices') or []
                    if not choices:
                        continue
                    if choices[0].get('finish_reason'):
                        finish_reason = choices[0]['finish_reason']
                    delta = choices[0].get('delta') or {}
                    r_txt = delta.get('reasoning_content') or delta.get('reasoning')
                    if r_txt:
                        if cur_type != 'thinking':
                            if cur_type is not None:
                                emit('content_block_stop', {'type': 'content_block_stop', 'index': block_idx})
                            block_idx += 1
                            cur_type = 'thinking'
                            emit('content_block_start', {'type': 'content_block_start', 'index': block_idx, 'content_block': {'type': 'thinking', 'thinking': ''}})
                        emit('content_block_delta', {'type': 'content_block_delta', 'index': block_idx, 'delta': {'type': 'thinking_delta', 'thinking': str(r_txt)}})
                    c_txt = delta.get('content')
                    if c_txt:
                        if cur_type != 'text':
                            if cur_type is not None:
                                emit('content_block_stop', {'type': 'content_block_stop', 'index': block_idx})
                            block_idx += 1
                            cur_type = 'text'
                            emit('content_block_start', {'type': 'content_block_start', 'index': block_idx, 'content_block': {'type': 'text', 'text': ''}})
                        emit('content_block_delta', {'type': 'content_block_delta', 'index': block_idx, 'delta': {'type': 'text_delta', 'text': str(c_txt)}})
                    for tc in delta.get('tool_calls') or []:
                        idx = int(tc.get('index', 0))
                        slot = tc_acc.setdefault(idx, {'id': tc.get('id') or ('toolu_' + uuid.uuid4().hex[:16]), 'name': '', 'arguments': ''})
                        fn = tc.get('function') or {}
                        if fn.get('name'):
                            slot['name'] += str(fn['name'])
                        if fn.get('arguments'):
                            slot['arguments'] += str(fn['arguments'])

                if cur_type is not None:
                    emit('content_block_stop', {'type': 'content_block_stop', 'index': block_idx})
                for idx in sorted(tc_acc):
                    slot = tc_acc[idx]
                    block_idx += 1
                    emit('content_block_start', {'type': 'content_block_start', 'index': block_idx, 'content_block': {'type': 'tool_use', 'id': slot['id'], 'name': slot['name'], 'input': {}}})
                    emit('content_block_delta', {'type': 'content_block_delta', 'index': block_idx, 'delta': {'type': 'input_json_delta', 'partial_json': slot['arguments'] or '{}'}})
                    emit('content_block_stop', {'type': 'content_block_stop', 'index': block_idx})

                stop_reason = 'tool_use' if (tc_acc or finish_reason == 'tool_calls') else ('max_tokens' if finish_reason == 'length' else 'end_turn')
                emit('message_delta', {'type': 'message_delta', 'delta': {'stop_reason': stop_reason, 'stop_sequence': None}, 'usage': {'input_tokens': in_tokens, 'output_tokens': out_tokens}})
                emit('message_stop', {'type': 'message_stop'})
            finally:
                try:
                    conn.close()
                except Exception:
                    pass

        def _handle_request(self):
            clean_path = _split_clean_path(self.path)
            path = clean_path or urllib.parse.urlsplit(self.path).path
            if self._is_local_status_request(path):
                auth_ok = True
                try:
                    access.load()
                except Exception:
                    auth_ok = False
                dep = _extract_deployment_meta(root)
                active = state.snapshot_active()
                self._send_json(200, {
                    'ok': True,
                    'auth_ok': auth_ok,
                    'service_type': dep.get('service_type') or '',
                    'model': dep.get('model_name') or '',
                    'active_requests': active,
                    'busy': active > 0,
                    'upstream_healthy': state.upstream_healthy(),
                })
                return

            api_route = is_api_path(self.path)
            if self.command == 'OPTIONS':
                if api_route or access.check(self):
                    self.send_response(204)
                    for k, v in OPENAI_CORS_HEADERS.items():
                        self.send_header(k, v)
                    self.send_header('Content-Length', '0')
                    self.end_headers()
                return

            if api_route:
                if not self._authorize_api_request():
                    self.close_connection = True
                    return
                body_bytes, err = self._read_body()
                if err:
                    self.close_connection = True
                    access.send_openai_error(self, 400, err, 'invalid_request_error', 'invalid_request', protocol='anthropic' if is_anthropic_path(self.path) else 'openai')
                    return
                is_mutating = self.command == 'POST' and path in _MUTATING_INFERENCE_PATHS
                if is_mutating:
                    with open(root / 'admission.lock', 'a', encoding='utf-8') as adm:
                        fcntl.flock(adm, fcntl.LOCK_SH)
                        if (root / 'frozen').exists() or (root / 'draining').exists():
                            self.close_connection = True
                            access.send_openai_error(self, 409, 'Service is shutting down; new requests are disabled.', 'invalid_request_error', 'draining', protocol='anthropic' if is_anthropic_path(self.path) else 'openai')
                            return
                        state.inc_active()
                else:
                    state.inc_active()
                try:
                    fwd_headers = self._forward_headers(len(body_bytes))
                    if is_anthropic_path(self.path):
                        up_path = self.path[3:] if path.startswith('/v1/v1/') else self.path
                        res = self._try_upstream_json(self.command, up_path, body_bytes, fwd_headers)
                        if res is None:
                            self._handle_anthropic_fallback(body_bytes, path)
                    else:
                        self._proxy_upstream(self.command, self.path, body_bytes, fwd_headers, add_cors=True)
                except (BrokenPipeError, ConnectionResetError):
                    self.close_connection = True
                    return
                except Exception as exc:
                    self.close_connection = True
                    if not getattr(self, '_headers_sent', False):
                        access.send_openai_error(self, 502, f'Upstream inference unavailable: {type(exc).__name__}', 'server_error', 'upstream_unavailable', protocol='anthropic' if is_anthropic_path(self.path) else 'openai')
                    else:
                        self.log_message('Upstream mid-stream error (%s): %s', type(exc).__name__, redact_text(exc))
                finally:
                    state.dec_active()
                return

            if not access.check(self):
                return

            body_bytes, err = self._read_body()
            if err:
                self._send_json(400, {'error': err})
                return
            with open(root / 'admission.lock', 'a', encoding='utf-8') as adm:
                fcntl.flock(adm, fcntl.LOCK_SH)
                if (root / 'frozen').exists() or (root / 'draining').exists():
                    self.close_connection = True
                    self._send_json(409, {'error': 'Service is shutting down; new requests are disabled.'})
                    return
                state.inc_active()
            try:
                fwd_headers = self._forward_headers(len(body_bytes))
                self._proxy_upstream(self.command, self.path, body_bytes, fwd_headers, add_cors=False)
            except (BrokenPipeError, ConnectionResetError):
                self.close_connection = True
                return
            except Exception as exc:
                self.close_connection = True
                if not getattr(self, '_headers_sent', False):
                    self._send_json(502, {'error': f'Upstream web UI unavailable: {type(exc).__name__}'})
                else:
                    self.log_message('Upstream UI mid-stream error (%s): %s', type(exc).__name__, redact_text(exc))
            finally:
                state.dec_active()

        def do_GET(self):
            self._handle_request()

        def do_HEAD(self):
            self._handle_request()

        def do_POST(self):
            self._handle_request()

        def do_DELETE(self):
            self._handle_request()

        def do_OPTIONS(self):
            self._handle_request()

    return GatewayHandler


def create_gateway_server(root, upstream_host=UPSTREAM_HOST, upstream_port=UPSTREAM_PORT, listen_host='127.0.0.1', listen_port=GATEWAY_PORT):
    root = pathlib.Path(root)
    dep = _extract_deployment_meta(root)
    access = AccessGuard(root, title=_service_title(dep))
    state = GatewayState(root, upstream_host, upstream_port)
    handler = make_handler(root, access, state)

    class QuietServer(ThreadingHTTPServer):
        daemon_threads = True
        allow_reuse_address = True

        def handle_error(self, request, client_address):
            if isinstance(sys.exc_info()[1], (BrokenPipeError, ConnectionResetError)):
                return
            super().handle_error(request, client_address)

    return QuietServer((listen_host, int(listen_port)), handler)


if __name__ == '__main__':
    srv = create_gateway_server(ROOT)
    srv.serve_forever()
