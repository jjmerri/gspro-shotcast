"""Faster drop-in for chatterbox's T3.inference (English, CFG) used by render.py.

Same sampling as stock: the same modules and weights, the same HF logits processors in the same order, and one
torch.multinomial per step, with the generator rewound past any steps drawn after EOS, so the RNG stream (and so
s3gen's noise after it) lines up with the stock loop. What changes is the plumbing: a preallocated KV cache, the
decode step captured in a CUDA graph on a GPU, EOS checked every few steps instead of syncing on every token, and
no tqdm. Prefill attention is SDPA; each decode step's single query uses plain matmuls (transformers' eager
attention), far cheaper than SDPA's fp32 kernel for one query. Checked against stock with the same seeds:
identical waveforms on CPU, identical speech tokens on the sim PC's GPU (where s3gen itself isn't deterministic).
Kernels could in principle round differently from stock's, so identity is a measured result, not a guarantee.
"""
from __future__ import annotations

import torch
import torch.nn.functional as F
from transformers.generation.logits_process import (MinPLogitsWarper, RepetitionPenaltyLogitsProcessor,
                                                     TopPLogitsWarper)

MAX_LEN = 1280
EOS_EVERY = 16


def _rotate_half(x):
    h = x.shape[-1] // 2
    return torch.cat((-x[..., h:], x[..., :h]), dim=-1)


class FastT3:
    def __init__(self, t3, max_len: int = MAX_LEN, graphs: bool | None = None):
        self.t3 = t3
        self.stock = t3.inference
        self.llama = t3.tfmr
        cfg = self.llama.config
        self.heads = cfg.num_attention_heads
        self.kv_heads = cfg.num_key_value_heads
        self.head_dim = getattr(cfg, "head_dim", None) or cfg.hidden_size // cfg.num_attention_heads
        self.max_len = max_len
        p = next(self.llama.parameters())
        self.device, self.dtype = p.device, p.dtype
        pos = torch.arange(max_len, device=self.device)[None]
        cos, sin = self.llama.rotary_emb(torch.zeros(1, device=self.device, dtype=self.dtype), pos)
        self.cos, self.sin = cos[0], sin[0]  # (max_len, head_dim)
        n = len(self.llama.layers)
        shape = (n, 2, self.kv_heads, max_len, self.head_dim)
        self.k = torch.zeros(shape, device=self.device, dtype=self.dtype)
        self.v = torch.zeros(shape, device=self.device, dtype=self.dtype)
        self.graphs = (self.device.type == "cuda") if graphs is None else graphs
        self.graph = None
        self.x_in = torch.zeros(2, 1, cfg.hidden_size, device=self.device, dtype=self.dtype)
        self.pos = torch.zeros(1, dtype=torch.long, device=self.device)
        self.mask = torch.full((1, 1, 1, max_len), float("-inf"), device=self.device, dtype=self.dtype)
        self.logits = None
        self.length = max_len

    def install(self):
        self.t3.inference = self.inference
        return self

    def _attn(self, layer, i, h, pos, mask, causal):
        a = layer.self_attn
        b, s, _ = h.shape
        q = a.q_proj(h).view(b, s, -1, self.head_dim).transpose(1, 2)
        k = a.k_proj(h).view(b, s, -1, self.head_dim).transpose(1, 2)
        v = a.v_proj(h).view(b, s, -1, self.head_dim).transpose(1, 2)
        cos, sin = self.cos.index_select(0, pos)[None, None], self.sin.index_select(0, pos)[None, None]
        q = q * cos + _rotate_half(q) * sin
        k = k * cos + _rotate_half(k) * sin
        self.k[i].index_copy_(2, pos, k)
        self.v[i].index_copy_(2, pos, v)
        if causal:
            kk, vv = k, v
        elif not self.graphs:
            kk, vv, mask = self.k[i, :, :, :self.length], self.v[i, :, :, :self.length], mask[..., :self.length]
        else:
            kk, vv = self.k[i], self.v[i]
        if self.kv_heads != self.heads:
            r = self.heads // self.kv_heads
            kk, vv = kk.repeat_interleave(r, dim=1), vv.repeat_interleave(r, dim=1)
        scale = self.head_dim ** -0.5
        if causal:
            o = F.scaled_dot_product_attention(q, kk, vv, is_causal=True, scale=scale)
        else:
            # One query: SDPA's fp32 kernel spends ~0.2 ms a layer here; plain matmuls (transformers' eager
            # attention) take a few microseconds.
            w = torch.softmax(torch.matmul(q, kk.transpose(2, 3)) * scale + mask, dim=-1, dtype=torch.float32)
            o = torch.matmul(w.to(q.dtype), vv)
        return a.o_proj(o.transpose(1, 2).reshape(b, s, -1))

    def _forward(self, x, pos, mask, causal):
        for i, layer in enumerate(self.llama.layers):
            x = x + self._attn(layer, i, layer.input_layernorm(x), pos, mask, causal)
            x = x + layer.mlp(layer.post_attention_layernorm(x))
        return self.t3.speech_head(self.llama.norm(x[:, -1:]))[:, -1]

    def _step_eager(self):
        self.mask.index_fill_(-1, self.pos, 0.0)
        return self._forward(self.x_in, self.pos, self.mask, causal=False)

    def _step(self):
        if not self.graphs:
            return self._step_eager()
        if self.graph is None:
            # Capturing writes into the cache, so it runs before this take's prefill and is then wiped.
            raise RuntimeError("graph not captured")
        self.graph.replay()
        return self.logits

    def _capture(self):
        s = torch.cuda.Stream()
        s.wait_stream(torch.cuda.current_stream())
        saved = self.mask.clone(), self.pos.clone()
        with torch.cuda.stream(s):
            for _ in range(2):
                self._step_eager()
        torch.cuda.current_stream().wait_stream(s)
        g = torch.cuda.CUDAGraph()
        with torch.cuda.graph(g):
            self.logits = self._step_eager()
        self.graph = g
        self.mask.copy_(saved[0])
        self.pos.copy_(saved[1])

    @torch.inference_mode()
    def inference(self, *, t3_cond, text_tokens, initial_speech_tokens=None, prepend_prompt_speech_tokens=None,
                  num_return_sequences=1, max_new_tokens=None, stop_on_eos=True, do_sample=True, temperature=0.8,
                  top_p=0.95, min_p=0.05, length_penalty=1.0, repetition_penalty=1.2, cfg_weight=0.5):
        t3, hp = self.t3, self.t3.hp
        text_2d = torch.atleast_2d(text_tokens)
        if (not isinstance(max_new_tokens, int) or max_new_tokens < 1 or hp.is_multilingual
                or prepend_prompt_speech_tokens is not None or not stop_on_eos or not do_sample
                or text_2d.size(0) != 2 or cfg_weight <= 0.0):
            return self.stock(t3_cond=t3_cond, text_tokens=text_tokens, initial_speech_tokens=initial_speech_tokens,
                              prepend_prompt_speech_tokens=prepend_prompt_speech_tokens,
                              num_return_sequences=num_return_sequences, max_new_tokens=max_new_tokens,
                              stop_on_eos=stop_on_eos, do_sample=do_sample, temperature=temperature, top_p=top_p,
                              min_p=min_p, length_penalty=length_penalty, repetition_penalty=repetition_penalty,
                              cfg_weight=cfg_weight)
        from chatterbox.models.t3.t3 import _ensure_BOT_EOT
        _ensure_BOT_EOT(text_tokens, hp)
        text_tokens = text_2d.to(dtype=torch.long, device=self.device)
        if initial_speech_tokens is None:
            initial_speech_tokens = hp.start_speech_token * torch.ones_like(text_tokens[:, :1])
        embeds, _ = t3.prepare_input_embeds(t3_cond=t3_cond, text_tokens=text_tokens,
                                            speech_tokens=initial_speech_tokens, cfg_weight=cfg_weight)
        bos = torch.tensor([[hp.start_speech_token]], dtype=torch.long, device=self.device)
        bos_embed = t3.speech_emb(bos) + t3.speech_pos_emb.get_fixed_embedding(0)
        x = torch.cat([embeds, torch.cat([bos_embed, bos_embed])], dim=1)
        n = x.size(1)
        if n + max_new_tokens > self.max_len:
            return self.stock(t3_cond=t3_cond, text_tokens=text_tokens, initial_speech_tokens=initial_speech_tokens,
                              max_new_tokens=max_new_tokens, temperature=temperature, top_p=top_p, min_p=min_p,
                              length_penalty=length_penalty, repetition_penalty=repetition_penalty,
                              cfg_weight=cfg_weight)

        if self.graphs and self.graph is None:
            self._capture()
        self.k.zero_()
        self.v.zero_()
        self.mask.fill_(float("-inf"))
        self.mask[..., :n] = 0.0
        logits_step = self._forward(x, torch.arange(n, device=self.device), None, causal=True)

        top_p_warper = TopPLogitsWarper(top_p=top_p)
        min_p_warper = MinPLogitsWarper(min_p=min_p)
        rep = RepetitionPenaltyLogitsProcessor(penalty=float(repetition_penalty))
        cfg = torch.as_tensor(cfg_weight, device=self.device, dtype=logits_step.dtype)
        pos_table = t3.speech_pos_emb.emb.weight
        stop = hp.stop_speech_token
        generated = bos.clone()
        predicted = []
        rng = None
        for i in range(max_new_tokens):
            if i % EOS_EVERY == 0:
                rng = self._rng_state()
            cond, uncond = logits_step[0:1], logits_step[1:2]
            logits = cond + cfg * (cond - uncond)
            ids = generated[:1]
            logits = rep(ids, logits)
            if temperature != 1.0:
                logits = logits / temperature
            logits = min_p_warper(ids, logits)
            logits = top_p_warper(ids, logits)
            probs = torch.softmax(logits, dim=-1)
            nxt = torch.multinomial(probs, num_samples=1)
            predicted.append(nxt)
            generated = torch.cat([generated, nxt], dim=1)
            if (i + 1) % EOS_EVERY == 0 and bool((torch.cat(predicted[-EOS_EVERY:], dim=1) == stop).any()):
                break
            if i + 1 == max_new_tokens:
                break
            e = t3.speech_emb(nxt) + pos_table[i + 1]
            self.x_in.copy_(torch.cat([e, e]))
            self.pos.fill_(n + i)
            self.length = n + i + 1
            logits_step = self._step()

        tokens = torch.cat(predicted, dim=1)
        hit = (tokens[0] == stop).nonzero()
        if len(hit):
            end = int(hit[0]) + 1
            if end < tokens.size(1):
                # Steps past EOS drew samples the stock loop never draws. Rewind the generator to the start of
                # this window and redraw only up to EOS, so s3gen sees the same random state as after stock.
                start = (tokens.size(1) - 1) // EOS_EVERY * EOS_EVERY
                self._set_rng_state(rng)
                dummy = torch.full_like(probs, 1.0 / probs.size(-1))
                for _ in range(end - start):
                    torch.multinomial(dummy, num_samples=1)
            tokens = tokens[:, :end]
        return tokens

    def _rng_state(self):
        return torch.cuda.get_rng_state(self.device) if self.device.type == "cuda" else torch.get_rng_state()

    def _set_rng_state(self, state):
        if self.device.type == "cuda":
            torch.cuda.set_rng_state(state, self.device)
        else:
            torch.set_rng_state(state)
