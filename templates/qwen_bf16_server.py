"""Standalone Transformers BF16 server for Qwen3.8-27B with OpenAI/Anthropic APIs and Web Chat UI."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
import argparse
import base64
import gc
import importlib
import json
import os
import re
import subprocess
import sys
import threading
import time
import traceback
import urllib.parse
import uuid

import torch
from PIL import Image

Image.MAX_IMAGE_PIXELS = 4096 * 4096 * 2
MAX_BODY_BYTES = 128 * 1024 * 1024
MAX_IMAGE_BYTES = 20 * 1024 * 1024
GPU_LOCK = threading.Lock()
MODEL_BUNDLE = None


def _ensure_torchaudio_compatible():
    try:
        import torchaudio  # noqa: F401
        return
    except (OSError, ImportError):
        for k in [m for m in list(sys.modules.keys()) if m == 'torchaudio' or m.startswith('torchaudio.')]:
            sys.modules.pop(k, None)
        ver_raw = getattr(torch, '__version__', '')
        base_ver, plus, local_tag = ver_raw.partition('+')
        cu_tag = local_tag if plus and local_tag.startswith('cu') else ''
        repaired = False
        if base_ver and cu_tag:
            rc = subprocess.call([
                sys.executable, '-m', 'pip', 'install', '-q', '--no-deps', '--force-reinstall',
                '--index-url', f'https://download.pytorch.org/whl/{cu_tag}', f'torchaudio=={base_ver}',
            ])
            if rc == 0:
                try:
                    import torchaudio  # noqa: F401
                    repaired = True
                except Exception:
                    for k in [m for m in list(sys.modules.keys()) if m == 'torchaudio' or m.startswith('torchaudio.')]:
                        sys.modules.pop(k, None)
        if not repaired:
            try:
                import transformers.utils.import_utils as _iu
                _iu._torchaudio_available = False
            except Exception:
                pass


def _register_triton_causal_conv1d_shim():
    if 'causal_conv1d' in sys.modules:
        return
    try:
        import types
        import torch.nn.functional as F
        import triton
        import triton.language as tl

        @triton.jit
        def _triton_conv1d_update_k4(x_ptr, state_ptr, w_ptr, b_ptr, out_ptr, D, STATE_LEN: tl.constexpr, HAS_BIAS: tl.constexpr, APPLY_SILU: tl.constexpr, BLOCK_D: tl.constexpr):
            pid_b = tl.program_id(0)
            pid_d = tl.program_id(1)
            offs_d = pid_d * BLOCK_D + tl.arange(0, BLOCK_D)
            mask = offs_d < D
            x_idx = pid_b * D + offs_d
            x_raw = tl.load(x_ptr + x_idx, mask=mask, other=0.0)
            x0 = x_raw.to(tl.float32)
            st_base = (pid_b * D + offs_d) * STATE_LEN
            st_proto = tl.load(state_ptr + st_base, mask=mask, other=0.0)
            s0 = tl.load(state_ptr + st_base + (STATE_LEN - 3), mask=mask, other=0.0).to(tl.float32)
            s1 = tl.load(state_ptr + st_base + (STATE_LEN - 2), mask=mask, other=0.0).to(tl.float32)
            s2 = tl.load(state_ptr + st_base + (STATE_LEN - 1), mask=mask, other=0.0).to(tl.float32)
            if STATE_LEN == 4:
                tl.store(state_ptr + st_base + 0, s0.to(st_proto.dtype), mask=mask)
                tl.store(state_ptr + st_base + 1, s1.to(st_proto.dtype), mask=mask)
                tl.store(state_ptr + st_base + 2, s2.to(st_proto.dtype), mask=mask)
                tl.store(state_ptr + st_base + 3, x0.to(st_proto.dtype), mask=mask)
            elif STATE_LEN == 3:
                tl.store(state_ptr + st_base + 0, s1.to(st_proto.dtype), mask=mask)
                tl.store(state_ptr + st_base + 1, s2.to(st_proto.dtype), mask=mask)
                tl.store(state_ptr + st_base + 2, x0.to(st_proto.dtype), mask=mask)
            w_base = offs_d * 4
            w0 = tl.load(w_ptr + w_base + 0, mask=mask, other=0.0).to(tl.float32)
            w1 = tl.load(w_ptr + w_base + 1, mask=mask, other=0.0).to(tl.float32)
            w2 = tl.load(w_ptr + w_base + 2, mask=mask, other=0.0).to(tl.float32)
            w3 = tl.load(w_ptr + w_base + 3, mask=mask, other=0.0).to(tl.float32)
            acc = s0 * w0 + s1 * w1 + s2 * w2 + x0 * w3
            if HAS_BIAS:
                acc += tl.load(b_ptr + offs_d, mask=mask, other=0.0).to(tl.float32)
            if APPLY_SILU:
                acc = acc * tl.sigmoid(acc)
            tl.store(out_ptr + x_idx, acc.to(x_raw.dtype), mask=mask)

        def _shim_causal_conv1d_update(x, conv_state, weight, bias=None, activation=None, cache_seqlens=None, conv_state_indices=None):
            act_silu = activation in ('silu', 'swish')
            if x.is_cuda and cache_seqlens is None and conv_state_indices is None and x.ndim == 3 and x.shape[2] == 1 and weight.ndim == 2 and weight.shape[1] == 4 and conv_state.ndim == 3 and conv_state.shape[2] in (3, 4) and conv_state.is_contiguous() and (activation is None or act_silu):
                x_c = x if x.is_contiguous() else x.contiguous()
                w_c = weight if weight.is_contiguous() else weight.contiguous()
                b_c = (bias if bias.is_contiguous() else bias.contiguous()) if bias is not None else w_c
                out = torch.empty_like(x_c)
                B, D, _ = x_c.shape
                _triton_conv1d_update_k4[(B, triton.cdiv(D, 256))](x_c, conv_state, w_c, b_c, out, D, STATE_LEN=conv_state.shape[2], HAS_BIAS=bias is not None, APPLY_SILU=act_silu, BLOCK_D=256)
                return out
            _, hidden_size, seq_len = x.shape
            state_len = conv_state.shape[-1]
            h_new = torch.cat([conv_state, x], dim=-1).to(weight.dtype)
            conv_state.copy_(h_new[:, :, -state_len:])
            out = F.conv1d(h_new, weight.unsqueeze(1), bias, padding=0, groups=hidden_size)[:, :, -seq_len:]
            return F.silu(out).to(x.dtype) if act_silu else out.to(x.dtype)

        def _shim_causal_conv1d_fn(x, weight, bias=None, activation=None, **kwargs):
            _, hidden_size, seq_len = x.shape
            out = F.conv1d(x.to(weight.dtype), weight=weight.unsqueeze(1), bias=bias, padding=weight.shape[-1] - 1, groups=hidden_size)[:, :, :seq_len]
            return (F.silu(out) if activation in ('silu', 'swish') else out).to(x.dtype)

        mod = types.ModuleType('causal_conv1d')
        mod.__version__ = '1.5.0+triton'
        mod.causal_conv1d_update = _shim_causal_conv1d_update
        mod.causal_conv1d_fn = _shim_causal_conv1d_fn
        sys.modules['causal_conv1d'] = mod
    except Exception:
        pass


def _ensure_qwen_fast_kernels():
    if torch.cuda.is_available():
        torch.backends.cuda.matmul.allow_tf32 = True
        torch.backends.cudnn.allow_tf32 = True
    need_rebind = False
    try:
        from fla.ops.gated_delta_rule import chunk_gated_delta_rule, fused_recurrent_gated_delta_rule  # noqa: F401
    except Exception:
        subprocess.call([sys.executable, '-m', 'pip', 'install', '-q', 'einops'])
        subprocess.call([sys.executable, '-m', 'pip', 'install', '-q', '--no-deps', '--force-reinstall', 'fla-core', 'flash-linear-attention'])
        need_rebind = True
    try:
        import causal_conv1d  # noqa: F401
    except ImportError:
        _register_triton_causal_conv1d_shim()
        need_rebind = True
    if need_rebind and 'transformers.models.qwen3_5.modeling_qwen3_5' in sys.modules:
        try:
            importlib.reload(sys.modules['transformers.models.qwen3_5.modeling_qwen3_5'])
        except Exception:
            pass


def _optimize_qwen35_for_fast_inference(mdl, max_context_len=32768):
    try:
        import torch.nn as nn
        import torch.nn.functional as F
        import triton
        import triton.language as tl
        import transformers.models.qwen3_5.modeling_qwen3_5 as mq
        from transformers import StaticCache
        from transformers.modeling_outputs import BaseModelOutputWithPast
        from fla.ops.gated_delta_rule import chunk_gated_delta_rule, fused_recurrent_gated_delta_rule
        from fla.modules.activations import swiglu

        text_model = getattr(getattr(mdl, 'model', None), 'language_model', None)
        if text_model is None:
            return
        try:
            from accelerate.hooks import remove_hook_from_submodules
            remove_hook_from_submodules(mdl)
        except Exception:
            pass

        @triton.jit
        def _qwen35_rmsnorm_gated_silu(x_ptr, z_ptr, w_ptr, out_ptr, D, BLOCK_D: tl.constexpr, eps):
            row = tl.program_id(0)
            offs = tl.arange(0, BLOCK_D)
            mask = offs < D
            x_raw = tl.load(x_ptr + row * D + offs, mask=mask, other=0.0)
            x = x_raw.to(tl.float32)
            z = tl.load(z_ptr + row * D + offs, mask=mask, other=0.0).to(tl.float32)
            w = tl.load(w_ptr + offs, mask=mask, other=0.0).to(tl.float32)
            rstd = tl.rsqrt(tl.sum(x * x, axis=0) / D + eps)
            y = (x * rstd * w) * (z * tl.sigmoid(z))
            tl.store(out_ptr + row * D + offs, y.to(x_raw.dtype), mask=mask)

        @triton.jit
        def _qwen35_g_beta_fused(ba_ptr, neg_exp_A_ptr, dt_bias_ptr, g_ptr, beta_ptr, H, BLOCK_H: tl.constexpr):
            row = tl.program_id(0)
            offs = tl.arange(0, BLOCK_H)
            mask = offs < H
            b_raw = tl.load(ba_ptr + row * (2 * H) + offs, mask=mask, other=0.0)
            b = b_raw.to(tl.float32)
            a = tl.load(ba_ptr + row * (2 * H) + H + offs, mask=mask, other=0.0).to(tl.float32)
            neg_exp_A = tl.load(neg_exp_A_ptr + offs, mask=mask, other=0.0).to(tl.float32)
            dt_b = tl.load(dt_bias_ptr + offs, mask=mask, other=0.0).to(tl.float32)
            x = a + dt_b
            sp = tl.where(x > 20.0, x, tl.log(1.0 + tl.exp(x)))
            tl.store(beta_ptr + row * H + offs, tl.sigmoid(b).to(b_raw.dtype), mask=mask)
            tl.store(g_ptr + row * H + offs, neg_exp_A * sp, mask=mask)

        for mod in text_model.modules():
            if isinstance(mod, mq.Qwen3_5RMSNorm):
                mod._w1 = (1.0 + mod.weight.detach().float()).to(mod.weight.dtype).contiguous()
                mod._norm_shape = (mod.weight.shape[0],)
                mod.forward = (lambda self, x: F.rms_norm(x, self._norm_shape, self._w1, self.eps)).__get__(mod, type(mod))
            elif isinstance(mod, mq.Qwen3_5MLP) and isinstance(mod.gate_proj, nn.Linear) and mod.gate_proj.bias is None and mod.up_proj.bias is None and mod.gate_proj.weight.dtype in (torch.bfloat16, torch.float16):
                mod._inter = mod.gate_proj.out_features
                mod._gate_up_w = torch.cat([mod.gate_proj.weight.detach(), mod.up_proj.weight.detach()], dim=0).contiguous()
                mod.gate_proj = mod.up_proj = None
                def _fast_mlp(self, x):
                    g, u = F.linear(x, self._gate_up_w).split(self._inter, dim=-1)
                    return self.down_proj(swiglu(g, u))
                mod.forward = _fast_mlp.__get__(mod, type(mod))
            elif isinstance(mod, mq.Qwen3_5GatedDeltaNet) and isinstance(mod.in_proj_qkv, nn.Linear) and mod.in_proj_qkv.bias is None and mod.in_proj_qkv.weight.dtype in (torch.bfloat16, torch.float16):
                qkv_d, z_d, b_d, a_d = mod.in_proj_qkv.out_features, mod.in_proj_z.out_features, mod.in_proj_b.out_features, mod.in_proj_a.out_features
                mod._qkvzba_w = torch.cat([mod.in_proj_qkv.weight.detach(), mod.in_proj_z.weight.detach(), mod.in_proj_b.weight.detach(), mod.in_proj_a.weight.detach()], dim=0).contiguous()
                mod.in_proj_qkv = mod.in_proj_z = mod.in_proj_b = mod.in_proj_a = None
                mod._splits = (qkv_d, z_d, b_d + a_d)
                mod._neg_exp_A = (-mod.A_log.detach().float().exp()).contiguous()
                mod._dt_bias_f32 = mod.dt_bias.detach().float().contiguous()
                mod._block_h = triton.next_power_of_2(b_d)
                mod._block_d = triton.next_power_of_2(mod.head_v_dim)
                def _fast_gdn(self, hidden_states, cache_params=None, attention_mask=None, **kwargs):
                    if attention_mask is not None:
                        hidden_states = mq.apply_mask_to_padding_states(hidden_states, attention_mask)
                    B, L, _ = hidden_states.shape
                    conv_state = cache_params.get_conv_state(self.layer_idx, state_idx=0) if (cache_params and hasattr(cache_params, 'get_conv_state')) else None
                    rec_state = cache_params.get_recurrent_state(self.layer_idx, state_idx=0) if (cache_params and hasattr(cache_params, 'get_recurrent_state')) else None
                    rec_past = cache_params.is_recording_past(self.layer_idx) if (cache_params and hasattr(cache_params, 'is_recording_past')) else False
                    mixed_qkv, z, ba = torch.split(F.linear(hidden_states, self._qkvzba_w), self._splits, dim=-1)
                    mixed_qkv = mixed_qkv.transpose(1, 2)
                    if conv_state is not None and L == 1 and not rec_past:
                        if not callable(getattr(mq, 'causal_conv1d_update', None)):
                            raise RuntimeError('causal_conv1d_update unavailable')
                        mixed_qkv = mq.causal_conv1d_update(mixed_qkv, conv_state, self.conv1d.weight.squeeze(1), self.conv1d.bias, self.activation)
                    else:
                        if not callable(getattr(mq, 'causal_conv1d_fn', None)):
                            raise RuntimeError('causal_conv1d_fn unavailable')
                        if cache_params is not None and hasattr(cache_params, 'update_conv_state'):
                            mixed_qkv = cache_params.update_conv_state(mixed_qkv, self.layer_idx, conv_kernel_size=self.conv_kernel_size)
                        mixed_qkv = mq.causal_conv1d_fn(mixed_qkv, self.conv1d.weight.squeeze(1), self.conv1d.bias, activation=self.activation)[:, :, -L:]
                    mixed_qkv = mixed_qkv.transpose(1, 2)
                    q, k, v = torch.split(mixed_qkv, [self.key_dim, self.key_dim, self.value_dim], dim=-1)
                    q, k, v = q.view(B, L, -1, self.head_k_dim), k.view(B, L, -1, self.head_k_dim), v.view(B, L, -1, self.head_v_dim)
                    H = self.num_v_heads
                    g_t = torch.empty((B, L, H), device=hidden_states.device, dtype=torch.float32)
                    beta_t = torch.empty((B, L, H), device=hidden_states.device, dtype=hidden_states.dtype)
                    _qwen35_g_beta_fused[(B * L,)](ba.contiguous(), self._neg_exp_A, self._dt_bias_f32, g_t, beta_t, H, BLOCK_H=self._block_h)
                    if self.num_v_heads // self.num_k_heads > 1:
                        rep = self.num_v_heads // self.num_k_heads
                        q, k = q.repeat_interleave(rep, dim=2), k.repeat_interleave(rep, dim=2)
                    if rec_state is not None and L == 1:
                        core_out, last_state = fused_recurrent_gated_delta_rule(q, k, v, g=g_t, beta=beta_t, initial_state=rec_state, output_final_state=True, use_qk_l2norm_in_kernel=True)
                    else:
                        core_out, last_state = chunk_gated_delta_rule(q, k, v, g=g_t, beta=beta_t, initial_state=rec_state, output_final_state=cache_params is not None, use_qk_l2norm_in_kernel=True)
                    if cache_params is not None and hasattr(cache_params, 'update_recurrent_state'):
                        cache_params.update_recurrent_state(last_state, self.layer_idx)
                    rows = B * L * H
                    normed = torch.empty((rows, self.head_v_dim), device=hidden_states.device, dtype=hidden_states.dtype)
                    _qwen35_rmsnorm_gated_silu[(rows,)](core_out.contiguous(), z.contiguous(), self.norm.weight, normed, self.head_v_dim, BLOCK_D=self._block_d, eps=self.norm.variance_epsilon)
                    return self.out_proj(normed.view(B, L, -1))
                mod.forward = _fast_gdn.__get__(mod, type(mod))
        gc.collect()
        if torch.cuda.is_available():
            torch.cuda.empty_cache()
        _ = (StaticCache, BaseModelOutputWithPast, max_context_len)
    except Exception as exc:
        print(f'[Qwen3.8 BF16] Fast kernel fusion skipped: {exc}', flush=True)


def _decode_image_src(src):
    if not src or not isinstance(src, str):
        return None
    if src.startswith('http://') or src.startswith('https://'):
        raise ValueError('External image URLs are disabled; pass a data: URI or base64 image')
    b64 = src.split(',', 1)[1] if src.startswith('data:') and ',' in src else src
    if len(b64) > (MAX_IMAGE_BYTES * 4) // 3 + 64:
        raise ValueError('Image payload exceeds limit')
    raw = base64.b64decode(b64, validate=True)
    if len(raw) > MAX_IMAGE_BYTES:
        raise ValueError('Decoded image exceeds 20 MB limit')
    return Image.open(BytesIO(raw)).convert('RGB')


def _extract_tool_calls(raw_text):
    if '<tool_call>' not in raw_text:
        return raw_text, []
    calls = []
    pat = re.compile(r'<tool_call>\s*(.*?)\s*</tool_call>', re.DOTALL)
    for m in pat.finditer(raw_text):
        inner = m.group(1).strip()
        name, args = None, {}
        try:
            obj = json.loads(inner)
            if isinstance(obj, dict) and 'name' in obj:
                name = str(obj['name'])
                ra = obj.get('arguments', obj.get('parameters', {}))
                args = json.loads(ra) if isinstance(ra, str) else (ra if isinstance(ra, dict) else {})
        except Exception:
            fn_m = re.search(r'<function=([^>\s]+)>\s*(.*?)\s*</function>', inner, re.DOTALL)
            if fn_m:
                name = fn_m.group(1).strip()
                for pm in re.finditer(r'<parameter=([^>\s]+)>\s*(.*?)\s*</parameter>', fn_m.group(2), re.DOTALL):
                    try:
                        args[pm.group(1).strip()] = json.loads(pm.group(2).strip())
                    except Exception:
                        args[pm.group(1).strip()] = pm.group(2).strip()
        if name:
            calls.append({'id': f'toolu_{uuid.uuid4().hex[:16]}', 'name': name, 'arguments': args})
    return pat.sub('', raw_text).strip(), calls


class _StreamParser:
    def __init__(self, start_in_thinking):
        self.in_thinking = start_in_thinking
        self.in_tool = False
        self.saw_content_after_think = not start_in_thinking
        self.buf = ''
        self.tool_raw = ''

    def feed(self, piece):
        events = []
        self.buf += piece
        while self.buf:
            if self.in_tool:
                end_tc = self.buf.find('</tool_call>')
                if end_tc != -1:
                    self.tool_raw += self.buf[:end_tc + 12]
                    self.buf = self.buf[end_tc + 12:].lstrip('\n')
                    self.in_tool = False
                    continue
                lt = self.buf.rfind('<')
                if lt != -1 and len(self.buf) - lt < 14 and '</tool_call>'.startswith(self.buf[lt:]):
                    if lt > 0:
                        self.tool_raw += self.buf[:lt]
                    self.buf = self.buf[lt:]
                    break
                self.tool_raw += self.buf
                self.buf = ''
                break
            if self.in_thinking:
                if self.buf.lstrip().startswith('<think>'):
                    self.buf = self.buf[self.buf.find('<think>') + 7:]
                    continue
                end_i = self.buf.find('</think>')
                if end_i != -1:
                    if end_i > 0:
                        events.append(('thinking', self.buf[:end_i]))
                    self.buf = self.buf[end_i + 8:].lstrip('\n')
                    self.in_thinking = False
                    self.saw_content_after_think = False
                    continue
                lt = self.buf.rfind('<')
                if lt != -1 and len(self.buf) - lt < 12 and '</think>'.startswith(self.buf[lt:]):
                    if lt > 0:
                        events.append(('thinking', self.buf[:lt]))
                    self.buf = self.buf[lt:]
                    break
                events.append(('thinking', self.buf))
                self.buf = ''
            else:
                if not self.saw_content_after_think and self.buf.lstrip().startswith('<think>'):
                    idx = self.buf.find('<think>')
                    if idx > 0:
                        events.append(('text', self.buf[:idx]))
                    self.buf = self.buf[idx + 7:]
                    self.in_thinking = True
                    continue
                tc_i = self.buf.find('<tool_call>')
                if tc_i != -1:
                    if tc_i > 0:
                        events.append(('text', self.buf[:tc_i]))
                        self.saw_content_after_think = True
                    self.tool_raw += self.buf[tc_i:tc_i + 11]
                    self.buf = self.buf[tc_i + 11:]
                    self.in_tool = True
                    continue
                lt = self.buf.rfind('<')
                check_think = (not self.saw_content_after_think) and '<think>'.startswith(self.buf[lt:])
                if lt != -1 and len(self.buf) - lt < 14 and ('<tool_call>'.startswith(self.buf[lt:]) or check_think):
                    if lt > 0:
                        events.append(('text', self.buf[:lt]))
                        if self.buf[:lt].strip():
                            self.saw_content_after_think = True
                    self.buf = self.buf[lt:]
                    break
                if self.buf.strip():
                    self.saw_content_after_think = True
                events.append(('text', self.buf))
                self.buf = ''
        return events

    def finish(self):
        events = []
        if self.buf:
            if self.in_tool:
                self.tool_raw += self.buf
            elif self.in_thinking:
                events.append(('thinking', self.buf))
            else:
                events.append(('text', self.buf))
            self.buf = ''
        _, calls = _extract_tool_calls(self.tool_raw) if self.tool_raw else ('', [])
        return events, calls


CHAT_HTML = """<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Qwen3.8-27B BF16</title>
<style>body{font:14px/1.6 system-ui;max-width:880px;margin:24px auto;padding:0 16px;background:#f7f9f8;color:#1d2b24}h1{font-size:18px;margin:0 0 12px}.box{background:#fff;border:1px solid #dbe4de;border-radius:10px;padding:14px;min-height:360px;max-height:62vh;overflow:auto}.msg{margin:10px 0;padding:10px 12px;border-radius:8px;white-space:pre-wrap}.u{background:#eaf4ee}.a{background:#f4f6f5}.th{font-size:12px;color:#5c6c63;border-left:2px solid #9ec2ad;padding-left:8px;margin-bottom:6px}form{display:flex;gap:8px;margin-top:12px}textarea{flex:1;min-height:64px;padding:10px;border:1px solid #cfd9d2;border-radius:8px;font:inherit}button{padding:0 18px;border:0;border-radius:8px;background:#287553;color:#fff;font:inherit;cursor:pointer}</style>
<h1>Qwen3.8-27B · BF16 原生多模态推理</h1>
<div id="log" class="box"></div>
<form id="f"><textarea id="p" placeholder="输入问题（支持思考模式）..."></textarea><button type="submit">发送</button></form>
<script>
const log=document.getElementById('log'),hist=[];
document.getElementById('f').onsubmit=async e=>{
 e.preventDefault();const p=document.getElementById('p'),txt=p.value.trim();if(!txt)return;p.value='';
 hist.push({role:'user',content:txt});const u=document.createElement('div');u.className='msg u';u.textContent=txt;log.append(u);
 const a=document.createElement('div');a.className='msg a';const th=document.createElement('div');th.className='th';const ans=document.createElement('div');a.append(th,ans);log.append(a);log.scrollTop=log.scrollHeight;
 const res=await fetch('/v1/chat/completions',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({model:'Qwen/Qwen3.8-27B',messages:hist,stream:true})});
 const rd=res.body.getReader(),dec=new TextDecoder();let buf='',full='';
 while(true){const {value,done}=await rd.read();buf+=value?dec.decode(value,{stream:!done}):'';const lines=buf.split('\\n');buf=done?'':lines.pop();for(const ln of lines){if(!ln.startsWith('data:'))continue;const d=ln.slice(5).trim();if(!d||d==='[DONE]')continue;try{const j=JSON.parse(d),dl=j.choices?.[0]?.delta||{};if(dl.reasoning_content)th.textContent+=dl.reasoning_content;if(dl.content){full+=dl.content;ans.textContent=full}log.scrollTop=log.scrollHeight}catch(_){}}if(done)break}
 hist.push({role:'assistant',content:full});
};
</script></html>"""


def load_model(model_dir):
    _ensure_torchaudio_compatible()
    _ensure_qwen_fast_kernels()
    from transformers import AutoModelForCausalLM, AutoModelForImageTextToText, AutoProcessor, AutoTokenizer

    try:
        processor = AutoProcessor.from_pretrained(model_dir, trust_remote_code=True)
    except Exception:
        tok = AutoTokenizer.from_pretrained(model_dir, trust_remote_code=True)
        processor = tok
    try:
        mdl = AutoModelForImageTextToText.from_pretrained(model_dir, dtype=torch.bfloat16, attn_implementation='sdpa', device_map='cuda', trust_remote_code=True)
    except Exception:
        mdl = AutoModelForCausalLM.from_pretrained(model_dir, torch_dtype=torch.bfloat16, attn_implementation='sdpa', device_map='auto', trust_remote_code=True)
    mdl.eval()
    _optimize_qwen35_for_fast_inference(mdl)
    return mdl, processor


def _build_hf_messages(raw_msgs, pil_images=None):
    if pil_images is None:
        pil_images = []
    hf_msgs = []
    for m in raw_msgs or []:
        if not isinstance(m, dict):
            continue
        role = m.get('role') or 'user'
        content = m.get('content', '')
        entry = {'role': role}
        if isinstance(content, str):
            entry['content'] = content if role != 'user' else [{'type': 'text', 'text': content}]
        elif isinstance(content, list):
            blocks = []
            for p in content:
                if not isinstance(p, dict):
                    continue
                if p.get('type') == 'text':
                    blocks.append({'type': 'text', 'text': str(p.get('text') or '')})
                elif p.get('type') == 'image_url':
                    u = (p.get('image_url') or {}).get('url', '') if isinstance(p.get('image_url'), dict) else str(p.get('image_url') or '')
                    im = _decode_image_src(u)
                    if im is not None:
                        pil_images.append(im)
                        blocks.append({'type': 'image', 'image': im})
            if blocks:
                entry['content'] = blocks
        elif content is None:
            entry['content'] = ''
        else:
            entry['content'] = str(content)

        if role == 'assistant' and m.get('tool_calls'):
            tc_out = []
            for tc in m.get('tool_calls') or []:
                if not isinstance(tc, dict):
                    continue
                fn = tc.get('function') if isinstance(tc.get('function'), dict) else {}
                raw_args = fn.get('arguments', {})
                if isinstance(raw_args, str):
                    try:
                        parsed_args = json.loads(raw_args) if raw_args.strip() else {}
                    except Exception:
                        parsed_args = {'raw': raw_args}
                elif isinstance(raw_args, dict):
                    parsed_args = raw_args
                else:
                    parsed_args = {}
                tc_out.append({
                    'id': tc.get('id') or f'call_{uuid.uuid4().hex[:12]}',
                    'type': 'function',
                    'function': {
                        'name': str(fn.get('name') or tc.get('name') or ''),
                        'arguments': parsed_args,
                    },
                })
            if tc_out:
                entry['tool_calls'] = tc_out
                if 'content' not in entry:
                    entry['content'] = ''
        if role == 'tool':
            if m.get('name'):
                entry['name'] = str(m['name'])
            if m.get('tool_call_id'):
                entry['tool_call_id'] = str(m['tool_call_id'])

        if 'content' in entry or 'tool_calls' in entry:
            hf_msgs.append(entry)
    return hf_msgs


def run_chat_generation(body, model, processor, max_ctx):
    from transformers import StoppingCriteria, StoppingCriteriaList, TextIteratorStreamer
    raw_msgs = body.get('messages') or []
    pil_images = []
    hf_msgs = _build_hf_messages(raw_msgs, pil_images)

    ctk = body.get('chat_template_kwargs') if isinstance(body.get('chat_template_kwargs'), dict) else {}
    enable_thinking = bool(body.get('enable_thinking', ctk.get('enable_thinking', True)))
    tpl_kw = {'tokenize': False, 'add_generation_prompt': True, 'enable_thinking': enable_thinking}
    if body.get('tools'):
        tpl_kw['tools'] = body['tools']
    try:
        prompt_text = processor.apply_chat_template(hf_msgs, **tpl_kw)
    except TypeError:
        tpl_kw.pop('enable_thinking', None)
        prompt_text = processor.apply_chat_template(hf_msgs, **tpl_kw)

    tok = getattr(processor, 'tokenizer', processor)
    start_think = enable_thinking and ('<think>' in prompt_text[-24:]) and not prompt_text.rstrip().endswith('</think>')
    streamer = TextIteratorStreamer(tok, skip_prompt=True, skip_special_tokens=True, timeout=180.0)
    max_toks = max(16, min(65536, int(body.get('max_completion_tokens') or body.get('max_tokens') or 16384)))
    temp = float(body.get('temperature') if body.get('temperature') is not None else (1.0 if enable_thinking else 0.7))
    top_p = float(body.get('top_p') if body.get('top_p') is not None else (0.95 if enable_thinking else 0.80))
    top_k = int(body.get('top_k') if body.get('top_k') is not None else 20)
    raw_stop = body.get('stop')
    stop_strs = [raw_stop] if isinstance(raw_stop, str) and raw_stop else ([str(s) for s in raw_stop if s] if isinstance(raw_stop, list) else [])
    err_box = [None]
    meta = {'prompt_tokens': max(1, len(tok.encode(prompt_text))), 'eff_max': max_toks, 'gen_tokens': 0, 'hit_length': False}
    cancel_event = threading.Event()

    if not GPU_LOCK.acquire(timeout=30.0):
        raise TimeoutError('GPU inference queue busy; please retry shortly')

    class _CancelCriteria(StoppingCriteria):
        def __call__(self, input_ids, scores, **kwargs):
            return cancel_event.is_set()

    def worker():
        inputs = None
        out_ids = None
        try:
            if pil_images and hasattr(processor, 'image_processor'):
                inputs = processor(text=[prompt_text], images=pil_images, padding=True, return_tensors='pt').to(model.device)
            else:
                inputs = tok(prompt_text, return_tensors='pt').to(model.device)
            in_len = int(inputs['input_ids'].shape[-1])
            meta['prompt_tokens'] = in_len
            if in_len >= max_ctx:
                raise ValueError(f'Prompt length {in_len} exceeds context limit {max_ctx}')
            eff_max = min(max_toks, max_ctx - in_len)
            meta['eff_max'] = eff_max
            gen_kw = dict(
                **inputs,
                streamer=streamer,
                max_new_tokens=eff_max,
                do_sample=temp > 0.01,
                stopping_criteria=StoppingCriteriaList([_CancelCriteria()]),
            )
            if temp > 0.01:
                gen_kw.update(temperature=max(0.05, min(2.0, temp)), top_p=max(0.05, min(1.0, top_p)))
                if top_k > 0:
                    gen_kw['top_k'] = top_k
            with torch.inference_mode():
                out_ids = model.generate(**gen_kw)
            if out_ids is not None and hasattr(out_ids, 'shape'):
                gen_len = max(0, int(out_ids.shape[-1]) - in_len)
                meta['gen_tokens'] = gen_len
                meta['hit_length'] = gen_len >= eff_max and not cancel_event.is_set()
        except Exception as exc:
            err_box[0] = f'{type(exc).__name__}: {exc}'
            if exc.__traceback__ is not None:
                traceback.clear_frames(exc.__traceback__)
            try:
                streamer.end()
            except Exception:
                pass
        finally:
            if out_ids is not None:
                del out_ids
            if inputs is not None:
                del inputs
            gc.collect()
            if torch.cuda.is_available():
                torch.cuda.empty_cache()
            GPU_LOCK.release()

    t = threading.Thread(target=worker, daemon=True)
    try:
        t.start()
    except Exception:
        GPU_LOCK.release()
        raise
    return streamer, start_think, t, err_box, meta, cancel_event, stop_strs


class ReusableThreadingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


def _apply_stop_strings(text, stop_strs):
    if not stop_strs or not text:
        return text, False
    earliest = len(text)
    hit = False
    for s in stop_strs:
        idx = text.find(s)
        if idx != -1 and idx < earliest:
            earliest = idx
            hit = True
    return (text[:earliest], True) if hit else (text, False)


def make_handler(model, processor, max_ctx):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = 'HTTP/1.1'

        def _send_json(self, status, data):
            raw = json.dumps(data, ensure_ascii=False).encode('utf-8')
            self.send_response(status)
            self.send_header('Content-Type', 'application/json; charset=utf-8')
            self.send_header('Content-Length', str(len(raw)))
            self.end_headers()
            if self.command != 'HEAD':
                self.wfile.write(raw)

        def do_HEAD(self):
            self.do_GET()

        def do_GET(self):
            path = urllib.parse.urlsplit(self.path).path
            if path == '/health':
                return self._send_json(200, {'status': 'ok'})
            if path in {'/v1/models', '/models'}:
                return self._send_json(200, {'object': 'list', 'data': [{'id': 'Qwen/Qwen3.8-27B', 'object': 'model', 'owned_by': 'qwen'}]})
            if path == '/':
                raw = CHAT_HTML.encode('utf-8')
                self.send_response(200)
                self.send_header('Content-Type', 'text/html; charset=utf-8')
                self.send_header('Content-Length', str(len(raw)))
                self.end_headers()
                if self.command != 'HEAD':
                    self.wfile.write(raw)
                return
            self._send_json(404, {'error': 'Not found'})

        def do_POST(self):
            path = urllib.parse.urlsplit(self.path).path
            try:
                n = int(self.headers.get('Content-Length') or 0)
            except ValueError:
                return self._send_json(400, {'error': {'message': 'Invalid Content-Length', 'type': 'invalid_request_error'}})
            if n < 0 or n > MAX_BODY_BYTES:
                return self._send_json(413, {'error': {'message': 'Request body too large', 'type': 'invalid_request_error'}})
            raw = self.rfile.read(n) if n > 0 else b'{}'
            try:
                body = json.loads(raw.decode('utf-8')) if raw else {}
                if not isinstance(body, dict):
                    raise ValueError('JSON body must be an object')
            except Exception as exc:
                return self._send_json(400, {'error': {'message': f'Invalid JSON body: {exc}', 'type': 'invalid_request_error'}})
            if path == '/tokenize':
                tok = getattr(processor, 'tokenizer', processor)
                return self._send_json(200, {'tokens': tok.encode(str(body.get('content') or ''))})
            if path not in {'/v1/chat/completions', '/chat/completions'}:
                return self._send_json(404, {'error': 'Unsupported path'})

            try:
                streamer, start_think, thread, err_box, meta, cancel_event, stop_strs = run_chat_generation(body, model, processor, max_ctx)
            except TimeoutError as exc:
                return self._send_json(503, {'error': {'message': str(exc), 'type': 'server_error'}})
            except (ValueError, TypeError) as exc:
                return self._send_json(400, {'error': {'message': str(exc), 'type': 'invalid_request_error'}})

            cmpl_id = f'chatcmpl-{uuid.uuid4().hex[:16]}'
            created = int(time.time())
            req_model = str(body.get('model') or 'Qwen/Qwen3.8-27B')
            parser = _StreamParser(start_think)

            if not body.get('stream'):
                try:
                    th_p, txt_p = [], []
                    for piece in streamer:
                        for k, v in parser.feed(piece):
                            (th_p if k == 'thinking' else txt_p).append(v)
                    tail, calls = parser.finish()
                    for k, v in tail:
                        (th_p if k == 'thinking' else txt_p).append(v)
                    thread.join(timeout=5)
                finally:
                    cancel_event.set()
                if err_box[0] is not None:
                    status_code = 400 if err_box[0].startswith('ValueError:') else 500
                    return self._send_json(status_code, {'error': {'message': err_box[0], 'type': 'invalid_request_error' if status_code == 400 else 'server_error'}})
                raw_ans, _ = _apply_stop_strings(''.join(txt_p).strip(), stop_strs)
                ans, extra = _extract_tool_calls(raw_ans)
                all_calls = calls + extra
                msg = {'role': 'assistant', 'content': ans if (ans or not all_calls) else None}
                if th_p:
                    msg['reasoning_content'] = ''.join(th_p).strip()
                if all_calls:
                    msg['tool_calls'] = [{'id': c['id'], 'type': 'function', 'function': {'name': c['name'], 'arguments': json.dumps(c['arguments'], ensure_ascii=False)}} for c in all_calls]
                comp_toks = meta['gen_tokens'] or max(1, (len(ans) + sum(len(x) for x in th_p)) // 3)
                fin_reason = 'tool_calls' if all_calls else ('length' if meta['hit_length'] else 'stop')
                return self._send_json(200, {
                    'id': cmpl_id, 'object': 'chat.completion', 'created': created, 'model': req_model,
                    'choices': [{'index': 0, 'message': msg, 'finish_reason': fin_reason}],
                    'usage': {'prompt_tokens': meta['prompt_tokens'], 'completion_tokens': comp_toks, 'total_tokens': meta['prompt_tokens'] + comp_toks},
                })

            self.send_response(200)
            self.send_header('Content-Type', 'text/event-stream; charset=utf-8')
            self.send_header('Cache-Control', 'no-cache')
            self.send_header('Connection', 'close')
            self.end_headers()
            self.close_connection = True
            stop_buf = ''
            max_stop_tail = max((len(s) for s in (stop_strs or [])), default=0) - 1
            try:
                self.wfile.write(f"data: {json.dumps({'id': cmpl_id, 'object': 'chat.completion.chunk', 'created': created, 'model': req_model, 'choices': [{'index': 0, 'delta': {'role': 'assistant', 'content': ''}, 'finish_reason': None}]})}\n\n".encode('utf-8'))
                self.wfile.flush()
                for piece in streamer:
                    for k, v in parser.feed(piece):
                        if not v:
                            continue
                        if k == 'text' and stop_strs:
                            stop_buf += v
                            cut, hit = _apply_stop_strings(stop_buf, stop_strs)
                            if hit:
                                if cut:
                                    self.wfile.write(f"data: {json.dumps({'id': cmpl_id, 'object': 'chat.completion.chunk', 'created': created, 'model': req_model, 'choices': [{'index': 0, 'delta': {'content': cut}, 'finish_reason': None}]}, ensure_ascii=False)}\n\n".encode('utf-8'))
                                    self.wfile.flush()
                                stop_buf = ''
                                cancel_event.set()
                                break
                            if max_stop_tail > 0:
                                if len(stop_buf) <= max_stop_tail:
                                    continue
                                emit = stop_buf[:-max_stop_tail]
                                stop_buf = stop_buf[-max_stop_tail:]
                                v = emit
                            else:
                                v = stop_buf
                                stop_buf = ''
                        elif k == 'thinking' and stop_buf:
                            self.wfile.write(f"data: {json.dumps({'id': cmpl_id, 'object': 'chat.completion.chunk', 'created': created, 'model': req_model, 'choices': [{'index': 0, 'delta': {'content': stop_buf}, 'finish_reason': None}]}, ensure_ascii=False)}\n\n".encode('utf-8'))
                            self.wfile.flush()
                            stop_buf = ''
                        delta = {'reasoning_content': v} if k == 'thinking' else {'content': v}
                        self.wfile.write(f"data: {json.dumps({'id': cmpl_id, 'object': 'chat.completion.chunk', 'created': created, 'model': req_model, 'choices': [{'index': 0, 'delta': delta, 'finish_reason': None}]}, ensure_ascii=False)}\n\n".encode('utf-8'))
                        self.wfile.flush()
                    if cancel_event.is_set():
                        break
                if stop_buf and not cancel_event.is_set():
                    self.wfile.write(f"data: {json.dumps({'id': cmpl_id, 'object': 'chat.completion.chunk', 'created': created, 'model': req_model, 'choices': [{'index': 0, 'delta': {'content': stop_buf}, 'finish_reason': None}]}, ensure_ascii=False)}\n\n".encode('utf-8'))
                    stop_buf = ''
                tail, calls = parser.finish()
                for k, v in tail:
                    if not v:
                        continue
                    if k == 'text' and stop_strs and not cancel_event.is_set():
                        v, hit = _apply_stop_strings(v, stop_strs)
                        if hit:
                            cancel_event.set()
                    if v:
                        delta = {'reasoning_content': v} if k == 'thinking' else {'content': v}
                        self.wfile.write(f"data: {json.dumps({'id': cmpl_id, 'object': 'chat.completion.chunk', 'created': created, 'model': req_model, 'choices': [{'index': 0, 'delta': delta, 'finish_reason': None}]}, ensure_ascii=False)}\n\n".encode('utf-8'))
                thread.join(timeout=5)
                if err_box[0] is not None:
                    print(f'[Qwen3.8 BF16] Stream inference error: {err_box[0]}', flush=True)
                    self.wfile.write(f"data: {json.dumps({'error': {'message': err_box[0], 'type': 'server_error'}}, ensure_ascii=False)}\n\n".encode('utf-8'))
                else:
                    if calls:
                        tcd = [{'index': i, 'id': c['id'], 'type': 'function', 'function': {'name': c['name'], 'arguments': json.dumps(c['arguments'], ensure_ascii=False)}} for i, c in enumerate(calls)]
                        self.wfile.write(f"data: {json.dumps({'id': cmpl_id, 'object': 'chat.completion.chunk', 'created': created, 'model': req_model, 'choices': [{'index': 0, 'delta': {'tool_calls': tcd}, 'finish_reason': None}]}, ensure_ascii=False)}\n\n".encode('utf-8'))
                    fin_reason = 'tool_calls' if calls else ('length' if meta['hit_length'] else 'stop')
                    self.wfile.write(f"data: {json.dumps({'id': cmpl_id, 'object': 'chat.completion.chunk', 'created': created, 'model': req_model, 'choices': [{'index': 0, 'delta': {}, 'finish_reason': fin_reason}]})}\n\n".encode('utf-8'))
                self.wfile.write(b'data: [DONE]\n\n')
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                pass
            finally:
                cancel_event.set()

    return Handler


if __name__ == '__main__':
    ap = argparse.ArgumentParser()
    ap.add_argument('--model-dir', required=True)
    ap.add_argument('--ctx', type=int, default=131072)
    ap.add_argument('--port', type=int, default=8090)
    args = ap.parse_args()
    mdl, proc = load_model(args.model_dir)
    srv = ReusableThreadingHTTPServer(('127.0.0.1', args.port), make_handler(mdl, proc, args.ctx))
    srv.serve_forever()
