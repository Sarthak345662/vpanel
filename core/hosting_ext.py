"""Hosting extension pack for the Vizion panel.

Adds, without rewriting the rest of the monolith:

* AI assistant with admin-managed Grok / Gemini keys (web widget, API, bot).
* Background image upload and panel branding (name shown at the top).
* Proxmox-style VPS types: LXC, KVM and non-KVM (QEMU TCG), each with nesting.
* Node agent install / uninstall / status commands in the admin panel.

app.py calls :func:`register_hosting_extensions` once at import time.
"""
from __future__ import annotations

import hmac
import html as html_module
import io
import json
import re
import secrets
import subprocess
import uuid
from pathlib import Path

from flask import flash, jsonify, redirect, render_template, request, session, url_for

from . import ai, vps_types

MAX_IMAGE_BYTES = 8 * 1024 * 1024
IMAGE_MAGIC = {
    ".png": b"\x89PNG\r\n\x1a\n",
    ".jpg": b"\xff\xd8\xff",
    ".jpeg": b"\xff\xd8\xff",
    ".gif": b"GIF8",
    ".webp": b"RIFF",
}

SETTINGS_COLUMNS = [
    ("ai_enabled", "INTEGER DEFAULT 1"),
    ("ai_provider", "TEXT DEFAULT 'gemini'"),
    ("ai_api_key", "TEXT DEFAULT ''"),
    ("ai_model", "TEXT DEFAULT ''"),
    ("ai_system_prompt", "TEXT DEFAULT ''"),
    ("ai_max_tokens", "INTEGER DEFAULT 900"),
    ("gemini_api_key", "TEXT DEFAULT ''"),
    ("gemini_model", "TEXT DEFAULT ''"),
    ("grok_api_key", "TEXT DEFAULT ''"),
    ("grok_model", "TEXT DEFAULT ''"),
    ("brand_name", "TEXT DEFAULT 'SK Hosting'"),
    ("theme_primary", "TEXT DEFAULT '#a855f7'"),
    ("theme_secondary", "TEXT DEFAULT '#7c3aed'"),
    ("theme_bg", "TEXT DEFAULT '#0a0712'"),
    ("logo_url", "TEXT DEFAULT '/static/img/vizion-logo.svg'"),
    ("background_path", "TEXT DEFAULT ''"),
    ("background_dim", "INTEGER DEFAULT 55"),
    ("nonkvm_image", "TEXT DEFAULT ''"),
    ("node_enroll_key", "TEXT DEFAULT ''"),
]

VPS_COLUMNS = [
    ("vps_type", "TEXT DEFAULT 'lxc'"),
    ("nesting", "INTEGER DEFAULT 0"),
    ("ssh_port", "TEXT DEFAULT ''"),
]

IMAGE_CHOICES = [
    ("ubuntu-22.04", "Ubuntu 22.04 LTS"),
    ("ubuntu-24.04", "Ubuntu 24.04 LTS"),
    ("debian-12", "Debian 12"),
    ("debian-13", "Debian 13"),
    ("almalinux-9", "AlmaLinux 9"),
    ("rockylinux-9", "Rocky Linux 9"),
    ("alpine-3.22", "Alpine 3.22"),
]

EXTRA_CSS = """
.ext-page{padding:24px}
.x-head{display:flex;align-items:flex-start;justify-content:space-between;gap:16px;margin-bottom:20px;flex-wrap:wrap}
.x-head h1{font-size:22px;font-weight:700;letter-spacing:-.4px;margin:0}
.x-head p{color:var(--text-dim);font-size:13px;margin:6px 0 0}
.x-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(300px,1fr));gap:16px;margin-bottom:16px}
.x-card{background:var(--bg-card);border:1px solid var(--border);border-radius:12px;padding:18px;margin-bottom:16px}
.x-card h2{font-size:14px;font-weight:600;margin:0 0 14px;display:flex;align-items:center;gap:8px}
.x-field{margin-bottom:12px}
.x-field label{display:block;font-size:12px;font-weight:500;color:var(--text-muted);margin-bottom:6px}
.x-input,.x-select,.x-textarea{width:100%;padding:9px 12px;background:var(--bg-input);border:1px solid var(--border);border-radius:10px;color:var(--text);font:13px inherit;outline:none}
.x-input:focus,.x-select:focus,.x-textarea:focus{border-color:rgba(255,255,255,.2)}
.x-textarea{min-height:90px;resize:vertical;font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:12px}
.x-btn{display:inline-flex;align-items:center;gap:6px;padding:8px 14px;border:1px solid rgba(255,255,255,.12);border-radius:10px;background:rgba(255,255,255,.08);color:var(--text);font-size:13px;font-weight:500;cursor:pointer;text-decoration:none}
.x-btn:hover{background:rgba(255,255,255,.16)}
.x-btn.x-danger{background:rgba(239,68,68,.12);border-color:rgba(239,68,68,.3);color:#fca5a5}
.x-btn.x-ghost{background:transparent}
.x-badge{display:inline-flex;align-items:center;gap:6px;padding:4px 10px;border-radius:100px;font-size:11px;font-weight:600;border:1px solid var(--border)}
.x-badge.ok{background:rgba(34,197,94,.12);border-color:rgba(34,197,94,.3);color:#86efac}
.x-badge.off{background:rgba(239,68,68,.12);border-color:rgba(239,68,68,.3);color:#fca5a5}
.x-badge.warn{background:rgba(234,179,8,.12);border-color:rgba(234,179,8,.3);color:#fde68a}
.x-row{display:flex;align-items:center;justify-content:space-between;gap:10px;padding:8px 0;border-bottom:1px dashed var(--border);font-size:13px}
.x-row:last-child{border-bottom:none}
.x-row span:last-child{color:var(--text-muted);font-size:12px;text-align:right;overflow-wrap:anywhere}
.x-note{font-size:12px;color:var(--text-dim);line-height:1.6}
.x-tablewrap{overflow-x:auto;border:1px solid var(--border);border-radius:10px}
.x-table{width:100%;border-collapse:collapse;font-size:13px}
.x-table th{text-align:left;padding:10px 12px;background:var(--bg-elevated);color:var(--text-dim);font-size:11px;text-transform:uppercase;letter-spacing:.5px;border-bottom:1px solid var(--border)}
.x-table td{padding:10px 12px;border-bottom:1px solid var(--border);color:var(--text-muted);vertical-align:middle}
.x-table tr:last-child td{border-bottom:none}
.x-pre{background:#05080f;border:1px solid var(--border);border-radius:10px;padding:14px;font-size:12px;line-height:1.5;color:#cbd5e1;white-space:pre-wrap;overflow-wrap:anywhere;max-height:420px;overflow:auto}
.x-check{display:flex;align-items:center;gap:8px;font-size:13px;color:var(--text-muted)}
.x-check input{width:16px;height:16px;accent-color:#22c55e}
.x-bg-preview{width:100%;max-width:360px;border-radius:12px;border:1px solid var(--border);display:block}
.x-flash{padding:10px 14px;border-radius:10px;font-size:13px;margin-bottom:14px;border:1px solid var(--border)}
.x-flash.success{background:rgba(34,197,94,.1);border-color:rgba(34,197,94,.3);color:#86efac}
.x-flash.error{background:rgba(239,68,68,.1);border-color:rgba(239,68,68,.3);color:#fca5a5}
.omega-topbar-brand{font-size:11px;font-weight:700;letter-spacing:.6px;text-transform:uppercase;color:var(--text-muted);margin-right:8px}
.omega-topbar-sep{color:var(--text-dim);margin-right:8px}
.omega-ai{position:fixed;right:22px;bottom:22px;z-index:9000;font-family:inherit}
.omega-ai-toggle{width:52px;height:52px;border-radius:50%;border:1px solid rgba(255,255,255,.16);background:linear-gradient(145deg,#1c2a44,#0d1626);color:#dbeafe;font-size:22px;cursor:pointer;box-shadow:0 12px 34px rgba(0,0,0,.45)}
.omega-ai-panel{position:absolute;right:0;bottom:64px;width:min(360px,calc(100vw - 40px));background:#0b1220;border:1px solid rgba(255,255,255,.12);border-radius:16px;box-shadow:0 24px 60px rgba(0,0,0,.55);overflow:hidden}
.omega-ai-panel header{display:flex;align-items:center;gap:8px;padding:12px 14px;border-bottom:1px solid rgba(255,255,255,.08);font-size:13px;color:#e2e8f0}
.omega-ai-panel header small{margin-left:auto;color:#7c8ba1;font-size:10px;text-transform:uppercase;letter-spacing:.5px}
.omega-ai-close{background:none;border:none;color:#7c8ba1;font-size:18px;cursor:pointer;line-height:1}
.omega-ai-log{max-height:300px;overflow-y:auto;padding:12px 14px;display:flex;flex-direction:column;gap:10px}
.omega-ai-msg{font-size:12.5px;line-height:1.55;padding:9px 11px;border-radius:10px;white-space:pre-wrap;overflow-wrap:anywhere}
.omega-ai-msg.user{background:rgba(59,130,246,.16);border:1px solid rgba(59,130,246,.28);color:#dbeafe;align-self:flex-end;max-width:88%}
.omega-ai-msg.bot{background:rgba(255,255,255,.05);border:1px solid rgba(255,255,255,.08);color:#cbd5e1;max-width:92%}
.omega-ai-form{display:flex;gap:8px;padding:10px;border-top:1px solid rgba(255,255,255,.08)}
.omega-ai-form textarea{flex:1;background:#070d18;border:1px solid rgba(255,255,255,.12);border-radius:10px;color:#e2e8f0;font:12.5px inherit;padding:8px;resize:none;min-height:38px;max-height:110px}
.omega-ai-form button{background:#1d4ed8;border:none;border-radius:10px;color:#fff;padding:0 14px;font-size:12.5px;font-weight:600;cursor:pointer}
.x-tabs{display:flex;gap:8px;margin-bottom:12px;flex-wrap:wrap}
.x-tab{padding:8px 14px;border-radius:10px;border:1px solid var(--border);background:var(--bg-input);color:var(--text-muted);font-size:13px;cursor:pointer}
.x-tab.active{background:rgba(255,255,255,.14);color:var(--text);border-color:rgba(255,255,255,.22)}
.ai-log{min-height:260px;max-height:52vh;overflow-y:auto;display:flex;flex-direction:column;gap:10px;padding:6px 2px 12px}
.ai-log .msg{font-size:13px;line-height:1.6;padding:10px 12px;border-radius:12px;white-space:pre-wrap;overflow-wrap:anywhere;max-width:92%}
.ai-log .msg.user{align-self:flex-end;background:rgba(59,130,246,.16);border:1px solid rgba(59,130,246,.3);color:#dbeafe}
.ai-log .msg.bot{align-self:flex-start;background:rgba(255,255,255,.05);border:1px solid rgba(255,255,255,.1);color:#cbd5e1}
.ai-log .msg.hint{background:transparent;border:1px dashed var(--border);color:var(--text-dim);font-size:12px}
.ai-form{display:flex;gap:8px;align-items:flex-end}
.ai-form textarea{flex:1;min-height:46px;max-height:140px;resize:vertical;background:var(--bg-input);border:1px solid var(--border);border-radius:12px;color:var(--text);padding:10px 12px;font:13px inherit}
.x-switchrow{display:flex;gap:10px;flex-wrap:wrap}
.x-choice{display:flex;align-items:center;gap:8px;padding:10px 12px;border:1px solid var(--border);border-radius:10px;background:var(--bg-input);font-size:13px;cursor:pointer}
.x-choice input{accent-color:#22c55e}
"""


GLOBAL_CSS = """
.omega-topbar-brand{font-size:11px;font-weight:700;letter-spacing:.6px;text-transform:uppercase;color:var(--text-muted,#8ea2bc);margin-right:8px}
.omega-topbar-sep{color:var(--text-dim,#63738d);margin-right:8px}
.omega-ai{position:fixed;right:22px;bottom:22px;z-index:9000;font-family:inherit}
.omega-ai-toggle{width:52px;height:52px;border-radius:50%;border:1px solid rgba(255,255,255,.16);background:linear-gradient(145deg,#1c2a44,#0d1626);color:#dbeafe;font-size:22px;cursor:pointer;box-shadow:0 12px 34px rgba(0,0,0,.45)}
.omega-ai-panel{position:absolute;right:0;bottom:64px;width:min(360px,calc(100vw - 40px));background:#0b1220;border:1px solid rgba(255,255,255,.12);border-radius:16px;box-shadow:0 24px 60px rgba(0,0,0,.55);overflow:hidden}
.omega-ai-panel header{display:flex;align-items:center;gap:8px;padding:12px 14px;border-bottom:1px solid rgba(255,255,255,.08);font-size:13px;color:#e2e8f0}
.omega-ai-panel header small{margin-left:auto;color:#7c8ba1;font-size:10px;text-transform:uppercase;letter-spacing:.5px}
.omega-ai-close{background:none;border:none;color:#7c8ba1;font-size:18px;cursor:pointer;line-height:1}
.omega-ai-log{max-height:300px;overflow-y:auto;padding:12px 14px;display:flex;flex-direction:column;gap:10px}
.omega-ai-msg{font-size:12.5px;line-height:1.55;padding:9px 11px;border-radius:10px;white-space:pre-wrap;overflow-wrap:anywhere}
.omega-ai-msg.user{background:rgba(59,130,246,.16);border:1px solid rgba(59,130,246,.28);color:#dbeafe;align-self:flex-end;max-width:88%}
.omega-ai-msg.bot{background:rgba(255,255,255,.05);border:1px solid rgba(255,255,255,.08);color:#cbd5e1;max-width:92%}
.omega-ai-form{display:flex;gap:8px;padding:10px;border-top:1px solid rgba(255,255,255,.08)}
.omega-ai-form textarea{flex:1;background:#070d18;border:1px solid rgba(255,255,255,.12);border-radius:10px;color:#e2e8f0;font:12.5px inherit;padding:8px;resize:none;min-height:38px;max-height:110px}
.omega-ai-form button{background:#1d4ed8;border:none;border-radius:10px;color:#fff;padding:0 14px;font-size:12.5px;font-weight:600;cursor:pointer}
.x-tabs{display:flex;gap:8px;margin-bottom:12px;flex-wrap:wrap}
.x-tab{padding:8px 14px;border-radius:10px;border:1px solid var(--border);background:var(--bg-input);color:var(--text-muted);font-size:13px;cursor:pointer}
.x-tab.active{background:rgba(255,255,255,.14);color:var(--text);border-color:rgba(255,255,255,.22)}
.ai-log{min-height:260px;max-height:52vh;overflow-y:auto;display:flex;flex-direction:column;gap:10px;padding:6px 2px 12px}
.ai-log .msg{font-size:13px;line-height:1.6;padding:10px 12px;border-radius:12px;white-space:pre-wrap;overflow-wrap:anywhere;max-width:92%}
.ai-log .msg.user{align-self:flex-end;background:rgba(59,130,246,.16);border:1px solid rgba(59,130,246,.3);color:#dbeafe}
.ai-log .msg.bot{align-self:flex-start;background:rgba(255,255,255,.05);border:1px solid rgba(255,255,255,.1);color:#cbd5e1}
.ai-log .msg.hint{background:transparent;border:1px dashed var(--border);color:var(--text-dim);font-size:12px}
.ai-form{display:flex;gap:8px;align-items:flex-end}
.ai-form textarea{flex:1;min-height:46px;max-height:140px;resize:vertical;background:var(--bg-input);border:1px solid var(--border);border-radius:12px;color:var(--text);padding:10px 12px;font:13px inherit}
.x-switchrow{display:flex;gap:10px;flex-wrap:wrap}
.x-choice{display:flex;align-items:center;gap:8px;padding:10px 12px;border:1px solid var(--border);border-radius:10px;background:var(--bg-input);font-size:13px;cursor:pointer}
.x-choice input{accent-color:#22c55e}

/* --- Action animations: start / stop / restart / reinstall ------------- */
.omega-action-overlay{position:fixed;inset:0;z-index:9998;display:flex;align-items:center;justify-content:center;background:rgba(4,7,15,.68);backdrop-filter:blur(7px);opacity:0;pointer-events:none;transition:opacity .22s ease}
.omega-action-overlay.show{opacity:1;pointer-events:auto}
.omega-action-overlay .oao-card{min-width:272px;max-width:88vw;padding:26px 28px 22px;border-radius:18px;text-align:center;background:linear-gradient(160deg,rgba(255,255,255,.085),rgba(255,255,255,.02));border:1px solid rgba(168,85,247,.4);box-shadow:0 28px 70px rgba(0,0,0,.6),0 0 0 1px rgba(255,255,255,.04) inset;transform:translateY(8px) scale(.97);transition:transform .26s cubic-bezier(.2,.9,.3,1.2)}
.omega-action-overlay.show .oao-card{transform:translateY(0) scale(1)}
.omega-action-overlay h4{margin:14px 0 5px;font-size:15.5px;font-weight:600;color:#f5f2ff;letter-spacing:-.2px}
.omega-action-overlay p{margin:0 0 14px;font-size:12px;color:#a99fc4;line-height:1.45;min-height:16px}
.omega-action-overlay .oao-spin{width:84px;height:84px;margin:0 auto;position:relative}
.omega-action-overlay .oao-spin::before{content:"";position:absolute;inset:0;border-radius:50%;background:conic-gradient(from 0deg,#22d3ee,#a855f7,#f472b6,#22d3ee);-webkit-mask:radial-gradient(farthest-side,transparent calc(100% - 8px),#000 calc(100% - 7px));mask:radial-gradient(farthest-side,transparent calc(100% - 8px),#000 calc(100% - 7px));animation:oao-spin 1s linear infinite;filter:drop-shadow(0 0 12px rgba(168,85,247,.5))}
.omega-action-overlay .oao-spin::after{content:"";position:absolute;inset:30px;border-radius:50%;background:#22d3ee;box-shadow:0 0 18px #22d3ee;animation:oao-pulse .9s ease-in-out infinite}
.omega-action-overlay .oao-bar{height:6px;border-radius:99px;background:rgba(255,255,255,.09);overflow:hidden}
.omega-action-overlay .oao-bar i{display:block;height:100%;width:6%;border-radius:99px;background:linear-gradient(90deg,#22d3ee,#a855f7,#f472b6);background-size:220% 100%;transition:width .9s ease;animation:oao-flow 1.8s linear infinite}
.omega-action-overlay .oao-dots{display:flex;gap:7px;justify-content:center;margin-top:12px}
.omega-action-overlay .oao-dots i{width:8px;height:8px;border-radius:50%;background:#22d3ee;animation:oao-bounce 1s ease-in-out infinite}
.omega-action-overlay .oao-dots i:nth-child(2){animation-delay:.15s;background:#a78bfa}
.omega-action-overlay .oao-dots i:nth-child(3){animation-delay:.3s;background:#34d399}
@keyframes oao-spin{to{transform:rotate(360deg)}}
@keyframes oao-flow{0%{background-position:0 0}100%{background-position:220% 0}}
@keyframes oao-bounce{0%,100%{transform:translateY(0);opacity:.45}50%{transform:translateY(-5px);opacity:1}}
@keyframes oao-pulse{0%,100%{transform:scale(.6);opacity:.5}50%{transform:scale(1);opacity:1}}
#omega-mini-spin{position:fixed;top:16px;right:16px;z-index:9997;width:26px;height:26px;border-radius:50%;border:2px solid rgba(255,255,255,.14);border-top-color:#22d3ee;opacity:0;pointer-events:none}
#omega-mini-spin.show{opacity:1;animation:oao-spin .8s linear infinite}
@media (prefers-reduced-motion: reduce){.omega-action-overlay .oao-spin::before,.omega-action-overlay .oao-spin::after,#omega-mini-spin.show{animation-duration:3s}.omega-action-overlay .oao-spin::after{animation:none;transform:none}.omega-action-overlay .oao-bar i{animation:none}}
/* ===== Full-screen, large animation for SSH / SSHX / start / stop overlays ===== */
html .omega-action-overlay,html .vizion-overlay{position:fixed;inset:0;z-index:99990;display:flex;align-items:stretch;justify-content:stretch;padding:0;background:#05030d;-webkit-backdrop-filter:none;backdrop-filter:none;overflow:hidden;opacity:0;pointer-events:none;transition:opacity .3s ease}
html .omega-action-overlay.show,html .vizion-overlay.show{opacity:1;pointer-events:auto}
html .omega-action-overlay::before,html .vizion-overlay::before{content:"";position:absolute;inset:-10%;z-index:0;pointer-events:none;background:radial-gradient(42vmax 42vmax at 14% 18%,rgba(124,58,237,.6),transparent 62%),radial-gradient(48vmax 48vmax at 88% 86%,rgba(14,165,233,.5),transparent 62%),radial-gradient(30vmax 30vmax at 55% 48%,rgba(219,39,119,.3),transparent 62%);animation:fso-drift 14s ease-in-out infinite alternate}
html .omega-action-overlay::after,html .vizion-overlay::after{content:"";position:absolute;left:-50%;right:-50%;bottom:-14%;height:62%;z-index:0;pointer-events:none;background-image:linear-gradient(rgba(168,85,247,.24) 1px,transparent 1px),linear-gradient(90deg,rgba(34,211,238,.2) 1px,transparent 1px);background-size:56px 56px;transform:perspective(520px) rotateX(64deg);transform-origin:50% 100%;animation:fso-grid 4.5s linear infinite;-webkit-mask-image:linear-gradient(transparent,#000 55%);mask-image:linear-gradient(transparent,#000 55%)}
@keyframes fso-drift{0%{transform:translate(0,0) scale(1)}100%{transform:translate(4vmax,-3vmax) scale(1.12)}}
@keyframes fso-grid{to{background-position:0 56px}}
@keyframes fso-pulse{0%,100%{transform:scale(.92);opacity:.8}50%{transform:scale(1.06);opacity:1}}
html .omega-action-overlay .oao-card,html .vizion-overlay .vizion-overlay-card{position:relative;z-index:1;width:100%;max-width:none;height:100%;max-height:none;min-width:0;margin:0;border:0;border-radius:0;background:transparent;box-shadow:none;transform:none;transition:none;overflow-y:auto;-webkit-overflow-scrolling:touch;display:flex;flex-direction:column;align-items:center;justify-content:flex-start;padding:5vh 5vw;text-align:center;color:#f5f2ff}
html .omega-action-overlay .oao-card>:first-child,html .vizion-overlay .vizion-overlay-card>:first-child{margin-top:auto}
html .omega-action-overlay .oao-card>:last-child,html .vizion-overlay .vizion-overlay-card>:last-child{margin-bottom:auto}
html .omega-action-overlay .oao-spin,html .vizion-overlay .vizion-overlay-spin{width:clamp(130px,24vmin,230px);height:clamp(130px,24vmin,230px);margin:0 auto clamp(22px,5vh,48px);position:relative;flex:none;border:0;animation:none;background:none}
html .omega-action-overlay .oao-spin::before,html .vizion-overlay .vizion-overlay-spin::before{content:"";position:absolute;inset:0;border-radius:50%;background:conic-gradient(from 0deg,#22d3ee,#a855f7,#f472b6,#22d3ee);-webkit-mask:radial-gradient(farthest-side,transparent calc(100% - 12px),#000 calc(100% - 11px));mask:radial-gradient(farthest-side,transparent calc(100% - 12px),#000 calc(100% - 11px));animation:oao-spin 1.1s linear infinite;filter:drop-shadow(0 0 22px rgba(168,85,247,.65));border:0;box-shadow:none}
html .omega-action-overlay .oao-spin::after,html .vizion-overlay .vizion-overlay-spin::after{content:"";position:absolute;inset:26%;border-radius:50%;background:radial-gradient(circle,#67e8f9,#a855f7 70%,transparent 72%);box-shadow:0 0 40px rgba(34,211,238,.8);animation:fso-pulse 1.4s ease-in-out infinite;border:0}
html .vizion-overlay.done .vizion-overlay-spin::before{animation:none;background:conic-gradient(#34d399,#22d3ee,#34d399);filter:drop-shadow(0 0 22px rgba(52,211,153,.6))}
html .vizion-overlay.done .vizion-overlay-spin::after{content:"\\2713";inset:0;display:flex;align-items:center;justify-content:center;background:none;box-shadow:none;animation:none;color:#34d399;font-size:clamp(56px,11vmin,110px);font-weight:700}
html .vizion-overlay.error .vizion-overlay-spin::before{animation:none;background:conic-gradient(#fb7185,#f43f5e,#fb7185);filter:drop-shadow(0 0 22px rgba(244,63,94,.6))}
html .vizion-overlay.error .vizion-overlay-spin::after{content:"\\2715";inset:0;display:flex;align-items:center;justify-content:center;background:none;box-shadow:none;animation:none;color:#fb7185;font-size:clamp(56px,11vmin,110px);font-weight:700}
html .omega-action-overlay h4,html .vizion-overlay .vizion-overlay-card h4{margin:0 0 12px;font-size:clamp(26px,5.2vw,54px);line-height:1.15;font-weight:800;letter-spacing:-.8px;background:linear-gradient(90deg,#67e8f9,#c084fc,#f9a8d4);-webkit-background-clip:text;background-clip:text;color:transparent}
html .omega-action-overlay p,html .vizion-overlay .vizion-overlay-step{margin:0 0 clamp(18px,4vh,34px);max-width:min(820px,92vw);font-size:clamp(14px,2vw,21px);line-height:1.55;color:#cfc3ea;min-height:0;overflow-wrap:anywhere}
html .omega-action-overlay .oao-bar,html .vizion-overlay .vizion-overlay-bar{width:min(760px,92vw);height:12px;margin:0 0 18px;border-radius:99px;background:rgba(255,255,255,.09);overflow:hidden;flex:none}
html .omega-action-overlay .oao-dots{margin-top:6px}
html .omega-action-overlay .oao-dots i{width:12px;height:12px}
html .vizion-overlay .vizion-ssh-creds{width:min(760px,92vw);gap:10px;margin:6px 0 16px;padding:16px;border-radius:18px;background:rgba(255,255,255,.05);border:1px solid rgba(168,85,247,.3)}
html .vizion-overlay .vizion-cred{flex-wrap:wrap;gap:8px 10px;font-size:clamp(13px,1.7vw,17px)}
html .vizion-overlay .vizion-cred>span{min-width:86px;color:#b3a3c9}
html .vizion-overlay .vizion-cred code{font-size:clamp(13px,1.7vw,17px);padding:8px 12px;min-width:min(100%,180px)}
html .vizion-overlay .vizion-cred>button{padding:8px 14px;font-size:14px}
html .vizion-overlay .vizion-overlay-msg,html .omega-action-overlay .oao-msg{width:min(760px,92vw);max-width:100%;font-size:14px}
html .vizion-overlay .vizion-overlay-close,html .omega-action-overlay .oao-close{width:min(360px,90vw)!important;padding:14px!important;font-size:16px!important;border-radius:14px!important;margin-top:14px!important}
@media (max-width:600px){html .omega-action-overlay .oao-card,html .vizion-overlay .vizion-overlay-card{padding:4vh 4vw}html .vizion-overlay .vizion-cred{flex-direction:column;align-items:stretch}html .vizion-overlay .vizion-cred>span{min-width:0}html .vizion-overlay .vizion-cred>button{width:100%}}
@media (prefers-reduced-motion:reduce){html .omega-action-overlay::before,html .vizion-overlay::before,html .omega-action-overlay::after,html .vizion-overlay::after{animation:none}}

"""


def _esc(value) -> str:
    return html_module.escape(str(value or ""), quote=True)


def _page(title: str, heading: str, active: str, body: str) -> str:
    return (
        "<!DOCTYPE html><html lang=\"en\"><head><meta charset=\"utf-8\">"
        "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
        "<title>" + title + "</title>"
        "<link rel=\"stylesheet\" href=\"{{ url_for('static', filename='css/style.css') }}\">"
        "<style>" + EXTRA_CSS + "</style></head><body class=\"page-advanced\">"
        "{% include 'icons.html' %}"
        "{% from 'components.html' import sidebar, topbar, overlay %}"
        "<div class=\"app-layout\">{{ sidebar('" + active + "', settings, custom_icon) }}"
        "<div class=\"main-content\">{{ topbar('" + heading + "', '" + active + "') }}"
        "<div class=\"page ext-page\">" + body + "</div></div></div>{{ overlay() }}"
        "<script src=\"{{ url_for('static', filename='js/main.js') }}\"></script></body></html>"
    )


ADMIN_AI_BODY = """
{% with messages = get_flashed_messages(with_categories=true) %}{% for cat, msg in messages %}
<div class="x-flash {{ 'success' if cat == 'success' else 'error' }}">{{ msg }}</div>{% endfor %}{% endwith %}
<div class="x-head">
  <div><h1>AI assistant</h1>
    <p>Add a Google Gemini or xAI Grok key. The selected provider answers in the panel assistant, the Discord <code>/ask</code> command and the <code>!ai</code> prefix command.</p>
  </div>
  <span class="x-badge {{ 'ok' if settings['ai_enabled'] else 'off' }}">{{ 'Enabled' if settings['ai_enabled'] else 'Disabled' }}</span>
</div>
<div class="x-flash success" style="margin-bottom:14px">Save the key here; then the <b>&#10022;</b> button at the bottom-right of every page, Discord <code>/ask</code> and <code>!ai</code> all use it.</div>
<div class="x-grid">
  <div class="x-card">
    <h2>Provider status</h2>
    <div class="x-row"><span>Active provider</span><span>{{ config.provider_label }}</span></div>
    <div class="x-row"><span>Model</span><span>{{ config.model }}</span></div>
    <div class="x-row"><span>API key</span><span>{% if config.has_key %}<span class="x-badge ok">configured</span>{% else %}<span class="x-badge off">missing</span>{% endif %}</span></div>
    <div class="x-row"><span>Gemini key</span><span>{{ 'saved' if gemini_saved else 'not set' }}</span></div>
    <div class="x-row"><span>Grok key</span><span>{{ 'saved' if grok_saved else 'not set' }}</span></div>
    <p class="x-note">Keys are stored in the panel database and never printed back. Leave a key field empty to keep the saved value; use the clear checkbox to remove it.</p>
  </div>
  <div class="x-card">
    <h2>Assistant settings</h2>
    <form method="post" action="{{ url_for('ext_admin_ai') }}">
      <div class="x-field"><label>Provider</label>
        <select class="x-input" name="ai_provider">
          <option value="gemini" {% if settings['ai_provider'] != 'grok' %}selected{% endif %}>Google Gemini</option>
          <option value="grok" {% if settings['ai_provider'] == 'grok' %}selected{% endif %}>xAI Grok</option>
        </select></div>
      <div class="x-field"><label>Gemini model</label>
        <input class="x-input" name="gemini_model" value="{{ settings['gemini_model'] }}" placeholder="gemini-2.5-flash"></div>
      <div class="x-field"><label>Grok model</label>
        <input class="x-input" name="grok_model" value="{{ settings['grok_model'] }}" placeholder="grok-4.7"></div>
      <div class="x-field"><label>Max answer tokens</label>
        <input class="x-input" type="number" min="120" max="4000" name="ai_max_tokens" value="{{ settings['ai_max_tokens'] or 900 }}"></div>
      <div class="x-field"><label class="x-check"><input type="checkbox" name="ai_enabled" {{ 'checked' if settings['ai_enabled'] }}> AI assistant enabled</label></div>
      <div class="x-field"><label>System prompt (optional)</label>
        <textarea class="x-textarea" name="ai_system_prompt" placeholder="Leave empty to use the built-in hosting assistant prompt.">{{ settings['ai_system_prompt'] }}</textarea></div>
      <button class="x-btn" type="submit">Save settings</button>
    </form>
  </div>
</div>
<div class="x-card">
  <h2>API keys</h2>
  <form method="post" action="{{ url_for('ext_admin_ai_keys') }}">
    <div class="x-grid">
      <div class="x-field"><label>Google Gemini API key</label>
        <input class="x-input" type="password" name="gemini_api_key" autocomplete="off" placeholder="{{ 'saved - leave empty to keep' if gemini_saved else 'AIza...' }}">
        <label class="x-check" style="margin-top:8px"><input type="checkbox" name="clear_gemini"> Remove saved Gemini key</label>
        <p class="x-note">Create a key at <a href="https://aistudio.google.com/app/apikey" target="_blank" rel="noopener">Google AI Studio</a>.</p>
      </div>
      <div class="x-field"><label>xAI Grok API key</label>
        <input class="x-input" type="password" name="grok_api_key" autocomplete="off" placeholder="{{ 'saved - leave empty to keep' if grok_saved else 'xai-...' }}">
        <label class="x-check" style="margin-top:8px"><input type="checkbox" name="clear_grok"> Remove saved Grok key</label>
        <p class="x-note">Create a key at <a href="https://console.x.ai/" target="_blank" rel="noopener">xAI Console</a>.</p>
      </div>
    </div>
    <button class="x-btn" type="submit">Save keys</button>
  </form>
</div>
<div class="x-card">
  <h2>Test the configured provider</h2>
  <form method="post" action="{{ url_for('ext_admin_ai_test') }}">
    <div class="x-field"><label>Test prompt</label>
      <input class="x-input" name="prompt" value="Say hello and name the panel you are running inside."></div>
    <button class="x-btn" type="submit">Send test request</button>
  </form>
  {% if test_result %}
  <div class="x-flash {{ 'success' if test_result.ok else 'error' }}" style="margin-top:14px">
    {% if test_result.ok %}<strong>{{ test_result.provider }} · {{ test_result.model }}</strong><br>{% endif %}
    {{ test_result.text }}
  </div>
  {% endif %}
</div>
"""

ADMIN_BRANDING_BODY = """
{% with messages = get_flashed_messages(with_categories=true) %}{% for cat, msg in messages %}
<div class="x-flash {{ 'success' if cat == 'success' else 'error' }}">{{ msg }}</div>{% endfor %}{% endwith %}
<div class="x-head">
  <div><h1>Branding &amp; background</h1>
    <p>The hosting name is shown at the top of every panel page and in the browser title.</p>
  </div>
  <span class="x-badge {{ 'ok' if settings['background_path'] else 'off' }}">{{ 'Background set' if settings['background_path'] else 'No background' }}</span>
</div>
<div class="x-grid">
  <div class="x-card">
    <h2>Hosting name</h2>
    <form method="post" action="{{ url_for('ext_admin_branding') }}" enctype="multipart/form-data">
      <div class="x-field"><label>Panel / hosting name</label>
        <input class="x-input" name="site_name" value="{{ settings['site_name'] }}" placeholder="SK Hosting"></div>
      <div class="x-field"><label>Short brand shown in the top bar</label>
        <input class="x-input" name="brand_name" value="{{ settings['brand_name'] }}" placeholder="SK Hosting"></div>
      <div class="x-field"><label>Footer text</label>
        <input class="x-input" name="footer_text" value="{{ settings['footer_text'] }}"></div>
      <button class="x-btn" type="submit">Save name</button>
    </form>
  </div>
  <div class="x-card">
    <h2>Theme colours</h2>
    <form method="post" action="{{ url_for('ext_admin_branding') }}" enctype="multipart/form-data">
      <div class="x-grid">
        <div class="x-field"><label>Primary colour</label>
          <input class="x-input" type="color" name="theme_primary" value="{{ settings['theme_primary'] or '#a855f7' }}"></div>
        <div class="x-field"><label>Secondary colour</label>
          <input class="x-input" type="color" name="theme_secondary" value="{{ settings['theme_secondary'] or '#7c3aed' }}"></div>
        <div class="x-field"><label>Background colour</label>
          <input class="x-input" type="color" name="theme_bg" value="{{ settings['theme_bg'] or '#0a0712' }}"></div>
      </div>
      <div class="x-field"><label>Logo URL (https://… or /static/…)</label>
        <input class="x-input" name="logo_url" value="{{ settings['logo_url'] or '' }}" placeholder="/static/img/vizion-logo.svg"></div>
      <div class="x-field"><label>Or upload a logo (PNG, JPG, GIF or WebP, max 4 MB)</label>
        <input class="x-input" type="file" name="logo_file" accept="image/png,image/jpeg,image/gif,image/webp"></div>
      <div class="x-field"><label class="x-check"><input type="checkbox" name="remove_logo"> Reset to the default Vizion logo</label></div>
      <button class="x-btn" type="submit">Save theme</button>
    </form>
    <p class="x-note">The default logo ships with the panel (credit: SARTAHK &amp; SKA). Colours apply to every page, the sidebar logo and buttons.</p>
  </div>
  <div class="x-card">
    <h2>Background image</h2>
    {% if settings['background_path'] %}
      <img class="x-bg-preview" src="{{ settings['background_path'] }}" alt="Current background">
    {% endif %}
    <form method="post" action="{{ url_for('ext_admin_branding') }}" enctype="multipart/form-data" style="margin-top:14px">
      <div class="x-field"><label>Image / GIF link (https://…)</label>
        <input class="x-input" name="background_url" placeholder="https://example.com/background.gif"></div>
      <div class="x-field"><label>Or upload image (PNG, JPG, GIF or WebP, max 8 MB)</label>
        <input class="x-input" type="file" name="background_file" accept="image/png,image/jpeg,image/gif,image/webp"></div>
      <div class="x-field"><label>Dark overlay: {{ settings['background_dim'] or 55 }}%</label>
        <input class="x-input" type="range" min="0" max="90" step="5" name="background_dim" value="{{ settings['background_dim'] or 55 }}"></div>
      {% if settings['background_path'] %}
      <div class="x-field"><label class="x-check"><input type="checkbox" name="remove_background"> Remove the current background</label></div>
      {% endif %}
      <button class="x-btn" type="submit">Upload / apply</button>
    </form>
    <p class="x-note">The image is applied behind every panel page and is stored in <code>static/uploads/</code>.</p>
  </div>
</div>
"""

ADMIN_NODE_TOOLS_BODY = """
{% with messages = get_flashed_messages(with_categories=true) %}{% for cat, msg in messages %}
<div class="x-flash {{ 'success' if cat == 'success' else 'error' }}">{{ msg }}</div>{% endfor %}{% endwith %}
<div class="x-head">
  <div><h1>Node install / uninstall</h1>
    <p>These buttons run the node agent scripts on this host. They need the panel service to run as root (or use sudo in a terminal).</p>
  </div>
  <span class="x-badge {{ 'ok' if agent.active else 'off' }}">{{ agent.state }}</span>
</div>
<div class="x-grid">
  <div class="x-card">
    <h2>Agent status</h2>
    <div class="x-row"><span>systemd unit</span><span>{{ agent.unit_state }}</span></div>
    <div class="x-row"><span>Health endpoint</span><span>{{ agent.health }}</span></div>
    <div class="x-row"><span>Node token file</span><span>{{ agent.token }}</span></div>
    <div class="x-row"><span>Port</span><span>{{ agent.port }}</span></div>
    <div class="x-row"><span>Privileges</span><span>{{ agent.privileges }}</span></div>
    <p class="x-note">A healthy agent answers <code>http://127.0.0.1:{{ agent.port }}/api/health</code> and is used for every container/VM action the panel performs locally.</p>
  </div>
  <div class="x-card">
    <h2>Commands</h2>
    <form method="post" action="{{ url_for('ext_admin_node_tools') }}" style="display:flex;gap:8px;flex-wrap:wrap">
      <button class="x-btn" name="action" value="check" type="submit">Check status</button>
      <button class="x-btn" name="action" value="install" type="submit">Install / repair node</button>
      <button class="x-btn x-danger" name="action" value="uninstall" type="submit">Uninstall node</button>
    </form>
    <p class="x-note" style="margin-top:12px">Equivalent terminal commands:</p>
    <pre class="x-pre">sudo bash scripts/vizion-node-install.sh --type=lxc    # containers only
sudo bash scripts/vizion-node-install.sh --type=kvm    # QEMU/KVM + libvirt
sudo bash scripts/vizion-node-install.sh --type=incus  # containers + VMs
sudo bash scripts/vizion-node-install.sh --check       # stack + agent status
sudo bash scripts/vizion-node-uninstall.sh
sudo bash scripts/vizion-node-uninstall.sh --purge</pre>
  </div>
</div>
<div class="x-card">
  <h2>Connect a node by command</h2>
  <div class="x-row"><span>Enrollment key</span><span><code>{{ enroll_key or 'not generated yet' }}</code></span></div>
  <div class="x-row"><span>Panel URL</span><span>{{ panel_url }}</span></div>
  <p class="x-note">The easiest path is Admin &rarr; Nodes &rarr; Add Node: enter a name and the VPS IP, pick LXC / KVM / Incus and copy the generated one-line command. Manual equivalent:</p>
  <pre class="x-pre">sudo bash scripts/vizion-node-install.sh --type=lxc --bind=0.0.0.0
sudo bash scripts/vizion-node-connect.sh --panel {{ panel_url }} --key {{ enroll_key }} --name NODE-NAME --url http://NODE_IP:5001</pre>
  <p class="x-note">Or on the node run <code>sudo bash vizion.sh</code> and choose option 6 (Nodes) &rarr; 4 (Connect an installed node).</p>
</div>
{% if output %}
<div class="x-card">
  <h2>Output · {{ action }}</h2>
  <pre class="x-pre">{{ output }}</pre>
</div>
{% endif %}
"""

ADMIN_VPS_TYPES_BODY = """
{% with messages = get_flashed_messages(with_categories=true) %}{% for cat, msg in messages %}
<div class="x-flash {{ 'success' if cat == 'success' else 'error' }}">{{ msg }}</div>{% endfor %}{% endwith %}
<div class="x-head">
  <div><h1>VPS types</h1>
    <p>Create Proxmox-style LXC containers, KVM virtual machines or non-KVM (QEMU TCG) virtual machines, with nesting on or off. <a class="x-btn x-ghost" href="/features">Open VPS switches</a></p>
  </div>
</div>
<div class="x-grid">
  <div class="x-card">
    <h2>Host capabilities</h2>
    <div class="x-row"><span>Incus / LXD</span><span>{{ caps.incus_version if caps.incus else 'not installed' }}</span></div>
    <div class="x-row"><span>/dev/kvm</span><span>{{ 'available' if caps.kvm_device else 'not available' }}</span></div>
    <div class="x-row"><span>QEMU</span><span>{{ caps.qemu or 'not installed' }}</span></div>
    <div class="x-row"><span>cloud-localds</span><span>{{ caps.cloud_localds or 'not installed' }}</span></div>
    <div class="x-row"><span>LXC type</span><span><span class="x-badge {{ 'ok' if caps.types.lxc else 'off' }}">{{ 'ready' if caps.types.lxc else 'unavailable' }}</span></span></div>
    <div class="x-row"><span>KVM type</span><span><span class="x-badge {{ 'ok' if caps.types.kvm else 'off' }}">{{ 'ready' if caps.types.kvm else 'needs /dev/kvm' }}</span></span></div>
    <div class="x-row"><span>Non-KVM type</span><span><span class="x-badge {{ 'ok' if caps.types.nonkvm else 'off' }}">{{ 'ready' if caps.types.nonkvm else 'needs qemu + cloud-localds' }}</span></span></div>
  </div>
  <div class="x-card">
    <h2>Create VPS</h2>
    <form method="post" action="{{ url_for('ext_admin_create_typed_vps') }}">
      <div class="x-field"><label>Owner</label>
        <select class="x-select" name="user_id" required>
          {% for u in users %}<option value="{{ u['id'] }}">{{ u['username'] }}</option>{% endfor %}
        </select></div>
      <div class="x-field"><label>Node</label>
        <select class="x-select" name="node_id" required>
          {% for n in nodes %}<option value="{{ n['id'] }}">{{ n['name'] }}{{ ' (local)' if n['is_local'] else '' }}</option>{% endfor %}
        </select></div>
      <div class="x-field"><label>VPS type (KVM / Non-KVM / LXC switch)</label>
        <div class="x-switchrow">
          <label class="x-choice"><input type="radio" name="vps_type" value="lxc" checked> <span>LXC container</span></label>
          <label class="x-choice"><input type="radio" name="vps_type" value="kvm"> <span>KVM ON (VM)</span></label>
          <label class="x-choice"><input type="radio" name="vps_type" value="nonkvm"> <span>KVM OFF (Non-KVM)</span></label>
        </div></div>
      <div class="x-field"><label>Operating system</label>
        <select class="x-select" name="os_type">
          {% for value, label in images %}<option value="{{ value }}">{{ label }}</option>{% endfor %}
        </select></div>
      <div class="x-grid" style="grid-template-columns:repeat(3,1fr);gap:10px">
        <div class="x-field"><label>vCPU</label><input class="x-input" type="number" name="cpu" min="1" max="64" value="2"></div>
        <div class="x-field"><label>RAM (MB)</label><input class="x-input" type="number" name="ram" min="256" max="131072" step="256" value="2048"></div>
        <div class="x-field"><label>Disk (GB)</label><input class="x-input" type="number" name="disk" min="5" max="2000" value="25"></div>
      </div>
      <div class="x-field"><label class="x-check"><input type="checkbox" name="nesting"> Nesting enabled (Docker / nested VMs inside this VPS)</label></div>
      <button class="x-btn" type="submit">Create VPS</button>
      <p class="x-note">KVM creation needs <code>/dev/kvm</code> on the node; non-KVM creation needs qemu-system-x86_64, qemu-img and cloud-localds. Creation can take a few minutes.</p>
    </form>
  </div>
</div>
<div class="x-card">
  <h2>All VPS · type and nesting</h2>
  <div class="x-tablewrap"><table class="x-table">
    <thead><tr><th>ID</th><th>Name</th><th>Owner</th><th>Type</th><th>KVM</th><th>OS</th><th>Status</th><th>Nesting</th><th></th></tr></thead>
    <tbody>
    {% for v in vps_list %}
      <tr>
        <td>#{{ v['id'] }}</td>
        <td>{{ v['container_name'] }}</td>
        <td>{{ v['username'] }}</td>
        <td>{{ v['vps_type'] or 'lxc' }}</td>
        <td>{% if (v['vps_type'] or 'lxc') == 'kvm' %}<span class="x-badge ok">ON</span>{% elif (v['vps_type'] or 'lxc') == 'nonkvm' %}<span class="x-badge off">OFF</span>{% else %}<span class="x-badge">n/a</span>{% endif %}</td>
        <td>{{ v['os_type'] }}</td>
        <td>{{ v['status'] }}</td>
        <td><span class="x-badge {{ 'ok' if v['nesting'] else 'off' }}">{{ 'ON' if v['nesting'] else 'OFF' }}</span></td>
        <td>
          <form method="post" action="{{ url_for('ext_vps_nesting', vps_id=v['id']) }}" style="margin:0">
            <input type="hidden" name="enabled" value="{{ 0 if v['nesting'] else 1 }}">
            <button class="x-btn x-ghost" type="submit">{{ 'Disable' if v['nesting'] else 'Enable' }}</button>
          </form>
        </td>
      </tr>
    {% else %}
      <tr><td colspan="9">No VPS yet.</td></tr>
    {% endfor %}
    </tbody>
  </table></div>
</div>
"""


FEATURES_BODY = """
{% with messages = get_flashed_messages(with_categories=true) %}{% for cat, msg in messages %}
<div class="x-flash {{ 'success' if cat == 'success' else 'error' }}">{{ msg }}</div>{% endfor %}{% endwith %}
<div class="x-head">
  <div><h1>VPS switches</h1>
    <p>KVM ON = hardware-accelerated VM, KVM OFF = Non-KVM (QEMU TCG) VM, LXC = container. Switching the backend reinstalls the VPS from the same OS image, so its data is deleted - tick "wipe + reinstall" to confirm. Nesting and KVM access apply immediately and the VPS is restarted once. Docker note: KVM access needs <code>--device=/dev/kvm</code> and nesting needs <code>--privileged</code> at <code>docker run</code> time; Docker flags cannot be removed later, the container has to be recreated.</p>
  </div>
  <span class="x-badge {{ 'ok' if kvm_available else 'warn' }}">{{ 'KVM available' if kvm_available else 'KVM unavailable on host' }}</span>
</div>
<div class="x-card">
  <h2>Your VPS</h2>
  <div class="x-tablewrap"><table class="x-table">
    <thead><tr><th>ID</th><th>Name</th><th>Backend</th><th>Status</th><th>Switch backend</th><th>Nesting</th><th>KVM access</th></tr></thead>
    <tbody>
    {% for v in vps_list %}
      <tr>
        <td>#{{ v['id'] }}</td>
        <td>{{ v['container_name'] }}</td>
        <td><span class="x-badge {{ 'ok' if v['vps_type'] != 'nonkvm' else 'off' }}">{{ type_labels.get(v['vps_type'], v['vps_type']) }}</span></td>
        <td>{{ v['status'] }}</td>
        <td>
          <form method="post" action="{{ url_for('ext_vps_features', vps_id=v['id']) }}" style="display:flex;gap:8px;align-items:center;flex-wrap:wrap">
            <input type="hidden" name="feature" value="backend">
            <select class="x-select" name="target" style="max-width:200px">
              <option value="lxc" {{ 'selected' if v['vps_type'] == 'lxc' }}>LXC container</option>
              <option value="kvm" {{ 'selected' if v['vps_type'] == 'kvm' }}>KVM ON (VM)</option>
              <option value="nonkvm" {{ 'selected' if v['vps_type'] == 'nonkvm' }}>KVM OFF (Non-KVM)</option>
            </select>
            <label class="x-check"><input type="checkbox" name="confirm" value="1"> wipe + reinstall</label>
            <button class="x-btn" type="submit">Apply</button>
          </form>
        </td>
        <td>
          <form method="post" action="{{ url_for('ext_vps_nesting', vps_id=v['id']) }}" style="display:flex;gap:8px;align-items:center">
            <input type="hidden" name="enabled" value="{{ 0 if v['nesting'] else 1 }}">
            <span class="x-badge {{ 'ok' if v['nesting'] else 'off' }}">{{ 'ON' if v['nesting'] else 'OFF' }}</span>
            <button class="x-btn" type="submit">{{ 'Turn OFF' if v['nesting'] else 'Turn ON' }}</button>
          </form>
        </td>
        <td>
          {% if v['vps_type'] == 'nonkvm' %}
            <span class="x-badge off">n/a</span>
          {% elif session.get('is_admin') %}
            <form method="post" action="{{ url_for('ext_vps_kvm_access', vps_id=v['id']) }}" style="display:flex;gap:8px;align-items:center">
              <input type="hidden" name="enabled" value="{{ 0 if kvm_map.get(v['id']) else 1 }}">
              <span class="x-badge {{ 'ok' if kvm_map.get(v['id']) else 'off' }}">{{ 'ON' if kvm_map.get(v['id']) else 'OFF' }}</span>
              <button class="x-btn" type="submit">{{ 'Turn OFF' if kvm_map.get(v['id']) else 'Turn ON' }}</button>
            </form>
          {% else %}
            <span class="x-badge {{ 'ok' if kvm_map.get(v['id']) else 'off' }}">{{ 'ON' if kvm_map.get(v['id']) else 'OFF' }}</span>
          {% endif %}
        </td>
      </tr>
    {% else %}
      <tr><td colspan="7">No VPS assigned to you yet.</td></tr>
    {% endfor %}
    </tbody>
  </table></div>
  <p class="x-note">LXC-to-VM and VM-to-LXC conversion uses the same backend switch. The OS alias stays the same; the VPS gets a new disk, IP and root password. Only an administrator can turn KVM access on or off.</p>
</div>
"""


AI_PAGE_BODY = """
<div class="x-head">
  <div><h1>AI chat</h1>
    <p>Member chat answers questions about your own VPS. Admin chat covers the whole panel, nodes and every VPS - each has its own separate history.</p>
  </div>
  <span class="x-badge {{ 'ok' if ai_ready else 'off' }}">{{ 'AI ready' if ai_ready else 'Add an API key in AI Settings' }}</span>
</div>
{% if is_admin %}
<div class="x-tabs">
  <button class="x-tab active" type="button" data-mode="member">Member chat</button>
  <button class="x-tab" type="button" data-mode="admin">Admin chat</button>
</div>
{% endif %}
<div class="x-card">
  <div class="ai-log" id="ai-log"></div>
  <form class="ai-form" id="ai-form">
    <textarea id="ai-input" placeholder="Ask about your VPS: how it is running, how to enable nesting, or how to switch between KVM and non-KVM."></textarea>
    <button class="x-btn" type="submit">Send</button>
  </form>
  <p class="x-note">Provider: {{ ai_provider }} · Model: {{ ai_model }} · {{ 'Admin chat is visible to administrators only.' if is_admin else 'You are using the member chat.' }}</p>
</div>
<script>
(function(){
  var logEl=document.getElementById('ai-log'), form=document.getElementById('ai-form'),
      input=document.getElementById('ai-input'), tabs=document.querySelectorAll('.x-tab'),
      mode='member', history=[];
  function endpoint(){ return mode==='admin' ? '/ai/admin/chat' : '/ai/chat'; }
  function add(role,text){ var el=document.createElement('div'); el.className='msg '+role; el.textContent=text; logEl.appendChild(el); logEl.scrollTop=logEl.scrollHeight; return el; }
  function reset(){ logEl.innerHTML=''; history=[]; add('hint', mode==='admin' ? 'Admin chat: summary of the whole panel, nodes and every VPS.' : 'Member chat: ask anything about your own VPS.'); }
  Array.prototype.forEach.call(tabs, function(tab){ tab.addEventListener('click', function(){ Array.prototype.forEach.call(tabs, function(x){ x.classList.remove('active'); }); tab.classList.add('active'); mode=tab.getAttribute('data-mode'); reset(); }); });
  form.addEventListener('submit', function(event){
    event.preventDefault();
    var text=input.value.trim(); if(!text) return; input.value='';
    add('user', text); var pending=add('bot','Thinking…');
    fetch(endpoint(), {method:'POST', headers:{'Content-Type':'application/json'},
        body: JSON.stringify({message:text, history:history.slice(-10)})})
      .then(function(res){ return res.json().then(function(data){ return {ok:res.ok, data:data}; }); })
      .then(function(out){
        pending.textContent = out.data.reply || out.data.error || 'No reply was returned.';
        if (out.ok && out.data.reply) { history.push({role:'user',content:text}); history.push({role:'assistant',content:out.data.reply}); }
      })
      .catch(function(err){ pending.textContent='AI request failed: '+err; });
  });
  reset();
})();
</script>
"""


def _admin_context(get_db, capabilities=None) -> str:
    conn = get_db()
    try:
        totals = conn.execute(
            "SELECT COUNT(*) AS total, SUM(CASE WHEN status='running' THEN 1 ELSE 0 END) AS running FROM vps"
        ).fetchone()
        users = conn.execute("SELECT COUNT(*) AS n FROM users").fetchone()["n"]
        rows = conn.execute(
            """SELECT v.id, v.container_name, v.status, v.os_type,
                      COALESCE(v.vps_type,'lxc') AS vps_type, COALESCE(v.nesting,0) AS nesting,
                      u.username, n.name AS node_name
               FROM vps v LEFT JOIN users u ON u.id=v.user_id LEFT JOIN nodes n ON n.id=v.node_id
               ORDER BY v.id DESC LIMIT 40"""
        ).fetchall()
        nodes = conn.execute(
            "SELECT name, status, COALESCE(is_local,0) AS is_local, COALESCE(node_url,'') AS node_url FROM nodes ORDER BY id"
        ).fetchall()
    finally:
        conn.close()
    caps = capabilities or {}
    lines = [
        "Vizion hosting panel - ADMIN context.",
        f"- users: {users}; VPS: {totals['total'] or 0}; running: {totals['running'] or 0}",
        f"- host capabilities: incus={'yes' if caps.get('incus') else 'no'}, "
        f"kvm={'yes' if caps.get('kvm') else 'no'}, nonkvm={'yes' if caps.get('nonkvm') else 'no'}",
    ]
    for node in nodes:
        lines.append(f"- node {node['name']}: {node['status']}, local={'yes' if node['is_local'] else 'no'}, url={node['node_url'] or 'n/a'}")
    for row in rows:
        lines.append(
            f"- VPS #{row['id']} {row['container_name']} owner={row['username']} type={row['vps_type']} "
            f"status={row['status']} os={row['os_type']} nesting={'on' if row['nesting'] else 'off'} node={row['node_name']}"
        )
    lines.append("- Panel features: LXC/KVM/non-KVM VPS, backend + nesting switches (backend switch wipes disk), "
                 "port forwarding (socat), Discord bot commands, AI assistant, node install/connect.")
    return "\n".join(lines)


def _panel_context(get_db, user_id: int, is_admin: bool) -> str:
    conn = get_db()
    try:
        rows = conn.execute(
            """SELECT id, container_name, status, os_type, ram, cpu, disk,
                      COALESCE(vps_type,'lxc') AS vps_type, COALESCE(nesting,0) AS nesting
               FROM vps WHERE user_id=? ORDER BY id DESC LIMIT 20""",
            (int(user_id),),
        ).fetchall()
        lines = ["Live panel context (never invent values that are not listed here):"]
        if not rows:
            lines.append("- The user has no VPS yet.")
        for row in rows:
            lines.append(
                f"- VPS #{row['id']} {row['container_name']}: type={row['vps_type']}, "
                f"status={row['status']}, os={row['os_type']}, cpu={row['cpu']}, "
                f"ram={row['ram']}, disk={row['disk']}, nesting={'on' if row['nesting'] else 'off'}"
            )
        if is_admin:
            nodes = conn.execute(
                "SELECT name, status, COALESCE(is_local,0) AS is_local FROM nodes ORDER BY id LIMIT 30"
            ).fetchall()
            for node in nodes:
                lines.append(f"- Node {node['name']}: status={node['status']}, local={'yes' if node['is_local'] else 'no'}")
            totals = conn.execute(
                "SELECT COUNT(*) AS total, SUM(CASE WHEN status='running' THEN 1 ELSE 0 END) AS running FROM vps"
            ).fetchone()
            if totals:
                lines.append(f"- Panel totals: {totals['total'] or 0} VPS, {totals['running'] or 0} running.")
        return "\n".join(lines)
    finally:
        conn.close()


def _read_image(upload) -> tuple[bytes, str, str]:
    filename = str(getattr(upload, "filename", "") or "")
    suffix = Path(filename).suffix.lower()
    if suffix not in IMAGE_MAGIC:
        return b"", "", "Background must be a PNG, JPG, JPEG, GIF or WebP image."
    data = upload.stream.read(MAX_IMAGE_BYTES + 1)
    if not data or len(data) > MAX_IMAGE_BYTES:
        return b"", "", "The image is empty or larger than 8 MB."
    if not data.startswith(IMAGE_MAGIC[suffix]):
        return b"", "", "The uploaded file is not a valid image."
    if suffix == ".webp" and data[8:12] != b"WEBP":
        return b"", "", "The uploaded file is not a valid WebP image."
    try:
        from PIL import Image  # optional full decode
        Image.open(io.BytesIO(data)).verify()
    except ImportError:
        pass
    except Exception:
        return b"", "", "The uploaded file is not a valid image."
    return data, suffix, ""


def _agent_status(port: str) -> dict:
    state = {"active": False, "state": "unknown", "unit_state": "unknown",
             "health": "unreachable", "token": "missing", "port": port,
             "privileges": "non-root"}
    try:
        proc = subprocess.run(["systemctl", "is-active", "omega-node.service"],
                              text=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                              timeout=6, check=False)
        unit_state = (proc.stdout or "").strip() or "unknown"
        state["unit_state"] = unit_state
        state["active"] = unit_state == "active"
        state["state"] = "running" if state["active"] else unit_state
    except Exception:
        state["unit_state"] = "systemctl unavailable"
    try:
        import requests
        response = requests.get(f"http://127.0.0.1:{port}/api/health", timeout=3)
        if response.ok:
            state["health"] = json.dumps(response.json())[:200]
            state["active"] = True
            state["state"] = "healthy"
        else:
            state["health"] = f"HTTP {response.status_code}"
    except Exception as exc:
        state["health"] = f"unreachable ({type(exc).__name__})"
    if Path("/etc/omega-panel/node-token").is_file():
        state["token"] = "present"
    import os as _os
    state["privileges"] = "root" if hasattr(_os, "geteuid") and _os.geteuid() == 0 else "non-root (scripts need sudo)"
    return state


def register_hosting_extensions(app, deps) -> None:
    get_db = deps["get_db"]
    get_settings = deps["get_settings"]
    login_required = deps["login_required"]
    admin_required = deps["admin_required"]
    limiter = deps["limiter"]
    get_rate_limit = deps["get_rate_limit"]
    add_log = deps["add_log"]
    templates = deps["EMBEDDED_TEMPLATES"]
    call_node_api = deps["call_node_api"]
    get_node_for_vps = deps["get_node_for_vps"]
    os_image_alias = deps["os_image_alias"]
    generate_container_name = deps["generate_container_name"]

    upload_dir = Path(app.root_path) / "static" / "uploads"
    scripts_dir = Path(app.root_path) / "scripts"
    state = {"ready": False}

    def settings_row():
        return get_settings()

    def settings_dict() -> dict:
        row = settings_row()
        return dict(row) if row else {}

    def ensure_schema() -> None:
        if state["ready"]:
            return
        conn = get_db()
        try:
            columns = {row[1] for row in conn.execute("PRAGMA table_info(settings)").fetchall()}
            if not columns:
                conn.close()
                deps["init_db"]()
                conn = get_db()
                columns = {row[1] for row in conn.execute("PRAGMA table_info(settings)").fetchall()}
            for name, definition in SETTINGS_COLUMNS:
                if name not in columns:
                    conn.execute(f"ALTER TABLE settings ADD COLUMN {name} {definition}")
            vps_columns = {row[1] for row in conn.execute("PRAGMA table_info(vps)").fetchall()}
            for name, definition in VPS_COLUMNS:
                if name not in vps_columns:
                    conn.execute(f"ALTER TABLE vps ADD COLUMN {name} {definition}")
            conn.execute("UPDATE settings SET ai_provider='gemini' WHERE COALESCE(ai_provider,'')=''")
            conn.execute("UPDATE settings SET gemini_model=? WHERE COALESCE(gemini_model,'')=''",
                         (ai.default_model("gemini"),))
            conn.execute("UPDATE settings SET grok_model=? WHERE COALESCE(grok_model,'')=''",
                         (ai.default_model("grok"),))
            conn.execute("UPDATE settings SET ai_system_prompt=? WHERE COALESCE(ai_system_prompt,'')=''",
                         (ai.DEFAULT_SYSTEM_PROMPT,))
            conn.execute("UPDATE settings SET brand_name='SK Hosting' WHERE COALESCE(brand_name,'')=''")
            conn.execute("UPDATE settings SET site_name='Vizion Panel' WHERE COALESCE(site_name,'') IN ('','Omega Panel')")
            conn.execute("UPDATE vps SET vps_type='lxc' WHERE COALESCE(vps_type,'')=''")
            conn.commit()
            state["ready"] = True
        finally:
            try:
                conn.close()
            except Exception:
                pass

    try:
        ensure_schema()
    except Exception:
        app.logger.exception("Hosting extension schema could not be prepared yet")

    @app.before_request
    def _hosting_ext_ready():
        try:
            ensure_schema()
        except Exception:
            app.logger.exception("Hosting extension schema check failed")

    templates["admin_ai.html"] = _page("AI settings — {{ settings['site_name'] }}", "AI Settings", "admin", ADMIN_AI_BODY)
    templates["admin_branding.html"] = _page("Branding — {{ settings['site_name'] }}", "Branding", "admin", ADMIN_BRANDING_BODY)
    templates["admin_node_tools.html"] = _page("Node commands — {{ settings['site_name'] }}", "Node Commands", "admin", ADMIN_NODE_TOOLS_BODY)
    templates["admin_vps_types.html"] = _page("VPS types — {{ settings['site_name'] }}", "VPS Types", "admin", ADMIN_VPS_TYPES_BODY)
    templates["features.html"] = _page("VPS switches — {{ settings['site_name'] }}", "VPS Switches", "features", FEATURES_BODY)
    templates["ai_chat.html"] = _page("AI chat — {{ settings['site_name'] }}", "AI Chat", "ai_chat", AI_PAGE_BODY)

    # ------------------------------------------------------------------ AI
    @app.route("/admin/ai", methods=["GET", "POST"])
    @admin_required
    def ext_admin_ai():
        ensure_schema()
        if request.method == "POST":
            provider = ai.provider_slug(request.form.get("ai_provider"))
            try:
                max_tokens = max(120, min(4000, int(request.form.get("ai_max_tokens") or 900)))
            except (TypeError, ValueError):
                max_tokens = 900
            conn = get_db()
            try:
                row = conn.execute("SELECT id FROM settings LIMIT 1").fetchone()
                settings_id = row["id"] if row else 1
                conn.execute(
                    """UPDATE settings SET ai_enabled=?, ai_provider=?, ai_system_prompt=?,
                              ai_max_tokens=?, gemini_model=?, grok_model=? WHERE id=?""",
                    (1 if request.form.get("ai_enabled") else 0, provider,
                     (request.form.get("ai_system_prompt") or "").strip()[:4000],
                     max_tokens,
                     (request.form.get("gemini_model") or "").strip()[:120],
                     (request.form.get("grok_model") or "").strip()[:120],
                     settings_id),
                )
                conn.commit()
            finally:
                conn.close()
            add_log("info", "AI settings updated by administrator", "ai")
            flash("AI settings saved.", "success")
            return redirect(url_for("ext_admin_ai"))
        config = ai.configured(settings_dict())
        saved = settings_dict()
        return render_template("admin_ai.html", config=config, test_result=None,
                               gemini_saved=bool(saved.get("gemini_api_key")),
                               grok_saved=bool(saved.get("grok_api_key")))

    @app.route("/admin/ai/keys", methods=["POST"])
    @admin_required
    def ext_admin_ai_keys():
        ensure_schema()
        conn = get_db()
        try:
            row = conn.execute("SELECT id FROM settings LIMIT 1").fetchone()
            settings_id = row["id"] if row else 1
            for column, clear_field in (("gemini_api_key", "clear_gemini"), ("grok_api_key", "clear_grok")):
                if request.form.get(clear_field):
                    conn.execute(f"UPDATE settings SET {column}='' WHERE id=?", (settings_id,))
                value = (request.form.get(column) or "").strip()
                if value:
                    conn.execute(f"UPDATE settings SET {column}=? WHERE id=?", (value[:400], settings_id))
            conn.commit()
        finally:
            conn.close()
        add_log("info", "AI API keys updated by administrator", "ai")
        flash("API keys saved.", "success")
        return redirect(url_for("ext_admin_ai"))

    @app.route("/admin/ai/test", methods=["POST"])
    @admin_required
    def ext_admin_ai_test():
        ensure_schema()
        prompt = (request.form.get("prompt") or "Say hello and name the panel you are running inside.").strip()[:1000]
        current = settings_dict()
        try:
            result = ai.answer_with_settings(current, prompt)
            test_result = {"ok": True, "text": result["reply"],
                           "model": result["model"], "provider": ai.provider_meta(result["provider"])["label"]}
        except ai.AIError as exc:
            test_result = {"ok": False, "text": str(exc)}
        except Exception as exc:
            app.logger.exception("AI test request failed")
            test_result = {"ok": False, "text": f"Unexpected error: {exc}"}
        return render_template("admin_ai.html", config=ai.configured(current), test_result=test_result,
                               gemini_saved=bool(current.get("gemini_api_key")),
                               grok_saved=bool(current.get("grok_api_key")))

    @app.route("/ai/status")
    @login_required
    def ext_ai_status():
        ensure_schema()
        return jsonify(ai.configured(settings_dict()))

    @app.route("/ai/chat", methods=["POST"])
    @login_required
    @limiter.limit(lambda: get_rate_limit("api"))
    def ext_ai_chat():
        ensure_schema()
        body = request.get_json(silent=True) or {}
        message = str(body.get("message") or "").strip()
        history = body.get("history") if isinstance(body.get("history"), list) else []
        if not message:
            return jsonify({"error": "Message is required."}), 400
        try:
            context = _panel_context(get_db, session["user_id"], bool(session.get("is_admin")))
            result = ai.answer_with_settings(settings_dict(), message, history=history, context=context)
        except ai.AIError as exc:
            return jsonify({"error": str(exc)}), 400
        except Exception:
            app.logger.exception("AI assistant request failed")
            return jsonify({"error": "AI request failed. Check the server log."}), 500
        add_log("info", f"AI assistant answered a {len(message)}-character question", "ai")
        return jsonify(result)

    # ------------------------------------------------------------ branding
    @app.route("/admin/branding", methods=["GET", "POST"])
    @admin_required
    def ext_admin_branding():
        ensure_schema()
        if request.method == "POST":
            conn = get_db()
            try:
                row = conn.execute("SELECT id, background_path FROM settings LIMIT 1").fetchone()
                if not row:
                    flash("Settings row is missing.", "error")
                    return redirect(url_for("ext_admin_branding"))
                settings_id = row["id"]
                current_background = row["background_path"] or ""
                try:
                    dim = max(0, min(90, int(request.form.get("background_dim") or 55)))
                except (TypeError, ValueError):
                    dim = 55
                site_name = (request.form.get("site_name") or "").strip()[:120]
                brand_name = (request.form.get("brand_name") or "").strip()[:60]
                footer_text = (request.form.get("footer_text") or "").strip()[:200]
                if site_name or brand_name or footer_text:
                    conn.execute(
                        """UPDATE settings SET site_name=COALESCE(NULLIF(?,''),site_name),
                                  brand_name=COALESCE(NULLIF(?,''),brand_name),
                                  footer_text=COALESCE(NULLIF(?,''),footer_text) WHERE id=?""",
                        (site_name, brand_name, footer_text, settings_id),
                    )
                conn.execute("UPDATE settings SET background_dim=? WHERE id=?", (dim, settings_id))
                theme = {}
                for field in ("theme_primary", "theme_secondary", "theme_bg"):
                    value = (request.form.get(field) or "").strip()
                    if re.fullmatch(r"#[0-9a-fA-F]{6}", value):
                        theme[field] = value
                if theme:
                    conn.execute("UPDATE settings SET " + ", ".join(f"{name}=?" for name in theme) + " WHERE id=?",
                                 (*theme.values(), settings_id))
                logo_url = (request.form.get("logo_url") or "").strip()
                logo_upload = request.files.get("logo_file")
                if request.form.get("remove_logo"):
                    conn.execute("UPDATE settings SET logo_url='/static/img/vizion-logo.svg' WHERE id=?", (settings_id,))
                elif logo_url:
                    if not (logo_url.startswith("/static/") or logo_url.lower().startswith(("http://", "https://"))) \
                            or len(logo_url) > 500:
                        conn.commit()
                        flash("Logo link must start with https://, http:// or /static/", "error")
                        return redirect(url_for("ext_admin_branding"))
                    conn.execute("UPDATE settings SET logo_url=? WHERE id=?", (logo_url, settings_id))
                elif logo_upload and logo_upload.filename:
                    data, suffix, error = _read_image(logo_upload)
                    if error:
                        conn.commit()
                        flash(error, "error")
                        return redirect(url_for("ext_admin_branding"))
                    upload_dir.mkdir(parents=True, exist_ok=True)
                    filename = f"logo_{uuid.uuid4().hex[:12]}{suffix}"
                    (upload_dir / filename).write_bytes(data)
                    conn.execute("UPDATE settings SET logo_url=? WHERE id=?",
                                 (f"/static/uploads/{filename}", settings_id))
                background_url = (request.form.get("background_url") or "").strip()
                if background_url:
                    if not background_url.lower().startswith(("http://", "https://")) or len(background_url) > 500:
                        conn.commit()
                        flash("Background link must start with http:// or https://", "error")
                        return redirect(url_for("ext_admin_branding"))
                    conn.execute("UPDATE settings SET background_path=? WHERE id=?",
                                 (background_url, settings_id))
                    current_background = background_url
                upload = request.files.get("background_file")
                if upload and upload.filename:
                    data, suffix, error = _read_image(upload)
                    if error:
                        conn.commit()
                        flash(error, "error")
                        return redirect(url_for("ext_admin_branding"))
                    upload_dir.mkdir(parents=True, exist_ok=True)
                    filename = f"bg_{uuid.uuid4().hex[:12]}{suffix}"
                    (upload_dir / filename).write_bytes(data)
                    if current_background.startswith("/static/uploads/"):
                        try:
                            (Path(app.root_path) / current_background.lstrip("/")).unlink()
                        except OSError:
                            pass
                    current_background = f"/static/uploads/{filename}"
                    conn.execute("UPDATE settings SET background_path=? WHERE id=?",
                                 (current_background, settings_id))
                if request.form.get("remove_background") and current_background:
                    if current_background.startswith("/static/uploads/"):
                        try:
                            (Path(app.root_path) / current_background.lstrip("/")).unlink()
                        except OSError:
                            pass
                    conn.execute("UPDATE settings SET background_path='' WHERE id=?", (settings_id,))
                conn.commit()
            finally:
                conn.close()
            add_log("info", "Panel branding updated", "settings")
            flash("Branding saved.", "success")
            return redirect(url_for("ext_admin_branding"))
        return render_template("admin_branding.html")

    # ----------------------------------------------------------- node tools
    @app.route("/admin/node-tools", methods=["GET", "POST"])
    @admin_required
    def ext_admin_node_tools():
        port = str(__import__("os").environ.get("OMEGA_NODE_PORT", "5001"))
        output = ""
        action = ""
        if request.method == "POST":
            action = (request.form.get("action") or "check").strip()
            commands = {
                "check": (scripts_dir / "vizion-node-install.sh", ["--check"]),
                "install": (scripts_dir / "vizion-node-install.sh", []),
                "uninstall": (scripts_dir / "vizion-node-uninstall.sh", []),
            }
            if action not in commands:
                flash("Unknown action.", "error")
                return redirect(url_for("ext_admin_node_tools"))
            script, extra = commands[action]
            if not script.is_file():
                flash(f"Missing script: {script.name}", "error")
                return redirect(url_for("ext_admin_node_tools"))
            try:
                proc = subprocess.run(["bash", str(script), *extra], text=True,
                                      stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                      timeout=420, check=False)
                output = ((proc.stdout or "") + (f"\n[exit status {proc.returncode}]" if proc.returncode else ""))[-12000:]
                flash(f"{action.title()} command finished with exit status {proc.returncode}.",
                      "success" if proc.returncode == 0 else "error")
            except subprocess.TimeoutExpired:
                output = "The command timed out after 420 seconds."
                flash("Command timed out.", "error")
            except Exception as exc:
                output = f"Could not run the command: {exc}"
                flash("Command could not be started.", "error")
            add_log("warning", f"Node command '{action}' executed from the admin panel", "node")
        return render_template("admin_node_tools.html", output=output, action=action,
                               agent=_agent_status(port), enroll_key=_node_enroll_key(),
                               panel_url=_panel_url())

    # ----------------------------------------------------------- VPS types
    @app.route("/admin/vps-types")
    @admin_required
    def ext_admin_vps_types():
        ensure_schema()
        conn = get_db()
        try:
            users = conn.execute("SELECT id, username FROM users ORDER BY username").fetchall()
            nodes = conn.execute("SELECT id, name, is_local FROM nodes ORDER BY id").fetchall()
            vps_list = conn.execute(
                """SELECT v.id, v.container_name, v.os_type, v.status, v.user_id,
                          COALESCE(v.vps_type,'lxc') AS vps_type, COALESCE(v.nesting,0) AS nesting,
                          u.username
                   FROM vps v LEFT JOIN users u ON u.id=v.user_id ORDER BY v.id DESC LIMIT 200"""
            ).fetchall()
        finally:
            conn.close()
        return render_template("admin_vps_types.html", caps=vps_types.capabilities(),
                               users=users, nodes=nodes, vps_list=vps_list, images=IMAGE_CHOICES)

    @app.route("/admin/vps-types/create", methods=["GET", "POST"])
    @admin_required
    def ext_admin_create_typed_vps():
        ensure_schema()
        if request.method != "POST":
            flash("Use the create button on the form to add a VPS.", "info")
            return redirect(url_for("ext_admin_vps_types"))
        try:
            user_id = int(request.form.get("user_id") or 0)
            node_id = int(request.form.get("node_id") or 0)
            vps_type = vps_types.normalise_type(request.form.get("vps_type"))
            nesting = bool(request.form.get("nesting"))
            cpu = max(1, min(64, int(request.form.get("cpu") or 2)))
            ram_mb = max(256, min(131072, int(request.form.get("ram") or 2048)))
            disk_gb = max(5, min(2000, int(request.form.get("disk") or 25)))
            os_type = (request.form.get("os_type") or "ubuntu-22.04").strip()
        except (TypeError, ValueError):
            flash("CPU, RAM, disk and node values must be numbers.", "error")
            return redirect(url_for("ext_admin_vps_types"))

        conn = get_db()
        try:
            user = conn.execute("SELECT id, username FROM users WHERE id=?", (user_id,)).fetchone()
            node = conn.execute("SELECT * FROM nodes WHERE id=?", (node_id,)).fetchone()
        finally:
            conn.close()
        if not user or not node:
            flash("Select an existing user and node.", "error")
            return redirect(url_for("ext_admin_vps_types"))

        settings_now = settings_dict()
        name = generate_container_name()
        image_alias = os_image_alias(os_type)
        ssh_password = ""
        ssh_port = ""
        try:
            if node["is_local"]:
                result = vps_types.create_instance(
                    name, image_alias, vps_type, nesting, cpu, ram_mb, disk_gb,
                    image_path=str(settings_now.get("nonkvm_image") or ""),
                )
                container_id = name
                ssh_password = result.get("ssh_password") or ""
                ssh_port = result.get("ssh_port") or ""
            else:
                payload = {"name": name, "image": image_alias,
                           "ram": f"{ram_mb}MB", "cpu": f"{cpu} vCPU", "disk": f"{disk_gb}GB",
                           "vps_type": vps_type, "nesting": nesting}
                response, code = call_node_api(node["node_url"], node["api_key"],
                                               "/api/container/create", method="POST",
                                               data=payload, timeout=900)
                if code not in (200, 201) or not isinstance(response, dict) or response.get("error"):
                    message = response.get("error") if isinstance(response, dict) else str(response)
                    raise RuntimeError(message or f"Remote node returned HTTP {code}")
                container_id = response.get("container_id") or name
                ssh_password = response.get("ssh_password") or ""
                ssh_port = str(response.get("ssh_port") or "")
        except Exception as exc:
            app.logger.exception("Typed VPS creation failed")
            add_log("error", f"VPS creation failed ({vps_type}): {exc}", "vps")
            flash(f"VPS creation failed: {exc}", "error")
            return redirect(url_for("ext_admin_vps_types"))

        conn = get_db()
        try:
            conn.execute(
                """INSERT INTO vps (user_id, node_id, container_id, container_name, os_type,
                                    ram, cpu, disk, status, vps_type, nesting, ssh_password, ssh_port)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (user_id, node_id, container_id, name, os_type, f"{ram_mb}MB",
                 f"{cpu} vCPU", f"{disk_gb}GB", "running", vps_type, 1 if nesting else 0,
                 ssh_password or None, ssh_port or None),
            )
            conn.commit()
        finally:
            conn.close()
        add_log("info", f"{vps_types.type_meta(vps_type)['label']} created: {name} for {user['username']}", "vps")
        flash(f"{vps_types.type_meta(vps_type)['label']} {name} created "
              f"(nesting {'on' if nesting else 'off'}).", "success")
        return redirect(url_for("ext_admin_vps_types"))

    @app.route("/vps/<int:vps_id>/nesting", methods=["POST"])
    @login_required
    def ext_vps_nesting(vps_id):
        ensure_schema()
        vps_row, node = get_node_for_vps(vps_id)
        if not vps_row:
            if request.is_json:
                return jsonify({"error": "VPS not found"}), 404
            flash("VPS not found.", "error")
            return redirect(url_for("dashboard"))
        conn = get_db()
        try:
            shared = conn.execute("SELECT 1 FROM vps_shares WHERE vps_id=? AND shared_with=?",
                                  (vps_id, session["user_id"])).fetchone()
        finally:
            conn.close()
        if int(vps_row["user_id"]) != int(session["user_id"]) and not session.get("is_admin") and not shared:
            if request.is_json:
                return jsonify({"error": "Not allowed"}), 403
            flash("You do not have access to this VPS.", "error")
            return redirect(url_for("dashboard"))

        raw = request.form.get("enabled")
        if raw is None and request.is_json:
            raw = (request.get_json(silent=True) or {}).get("enabled")
        current = bool(vps_row["nesting"]) if "nesting" in vps_row.keys() else False
        enabled = current if raw is None else str(raw).strip().lower() in {"1", "true", "on", "yes"}

        vps_type = vps_row["vps_type"] if "vps_type" in vps_row.keys() else "lxc"
        container_id = vps_row["container_id"] or vps_row["container_name"]
        try:
            if node and not node["is_local"]:
                response, code = call_node_api(node["node_url"], node["api_key"],
                                               f"/api/container/{container_id}/nesting",
                                               method="POST", data={"nesting": enabled}, timeout=120)
                ok = code in (200, 201) and isinstance(response, dict) and not response.get("error")
                message = (response.get("error") if isinstance(response, dict) else "") or (
                    "Nesting updated" if ok else f"Node returned HTTP {code}")
            else:
                ok, message = vps_types.set_nesting(container_id, vps_type, enabled)
        except Exception as exc:
            ok, message = False, str(exc)

        if ok:
            conn = get_db()
            try:
                conn.execute("UPDATE vps SET nesting=? WHERE id=?", (1 if enabled else 0, vps_id))
                conn.commit()
            finally:
                conn.close()
            add_log("info", f"Nesting {'enabled' if enabled else 'disabled'} on {vps_row['container_name']}", "vps")
            if message is not None and (node is None or node["is_local"]):
                restarted, restart_out = vps_types.action(container_id, vps_type, "restart")
                message = ((message or "Nesting updated") +
                           (" and the VPS was restarted" if restarted else
                            f" but the restart failed: {restart_out}"))
        if request.is_json or request.args.get("format") == "json":
            return jsonify({"ok": ok, "nesting": enabled, "message": message})
        flash(("Nesting " + ("enabled" if enabled else "disabled") + " on " + str(vps_row["container_name"])
               + ("" if ok else f": {message}")), "success" if ok else "error")
        target = request.referrer or url_for("ext_admin_vps_types")
        return redirect(target)

    def _ram_to_mb(value, default=2048):
        text = str(value or "").strip().upper()
        try:
            if "GB" in text:
                return int(float(text.replace("GB", "").strip()) * 1024)
            if "MB" in text:
                return int(float(text.replace("MB", "").strip()))
            return int(float(text))
        except (TypeError, ValueError):
            return default

    def _cpu_to_count(value, default=2):
        match = re.search(r"\d+", str(value or ""))
        return int(match.group(0)) if match else default

    def _disk_to_gb(value, default=25):
        text = str(value or "").strip().upper()
        try:
            return int(float(text.replace("GB", "").strip()))
        except (TypeError, ValueError):
            return default

    def _migrate_backend(vps_row, node, target_type):
        """Recreate a VPS on the LXC, KVM or non-KVM backend. Destructive by design."""
        vps_types.require_supported(target_type)
        name = vps_row["container_name"]
        alias = os_image_alias(vps_row["os_type"])
        nesting = bool(vps_row["nesting"]) if "nesting" in vps_row.keys() else False
        ram_mb = _ram_to_mb(vps_row["ram"])
        cpu = _cpu_to_count(vps_row["cpu"])
        disk_gb = _disk_to_gb(vps_row["disk"])
        old_type = vps_row["vps_type"] if "vps_type" in vps_row.keys() else "lxc"
        if node and not node["is_local"]:
            response, code = call_node_api(node["node_url"], node["api_key"],
                                           f"/api/container/{vps_row['container_id']}/delete",
                                           method="POST", timeout=300)
            if code not in (200, 201, 202, 204, 404):
                raise RuntimeError(f"Old instance could not be deleted (HTTP {code})")
            payload = {"name": name, "image": alias, "ram": f"{ram_mb}MB", "cpu": f"{cpu} vCPU",
                       "disk": f"{disk_gb}GB", "vps_type": target_type, "nesting": nesting}
            response, code = call_node_api(node["node_url"], node["api_key"],
                                           "/api/container/create", method="POST",
                                           data=payload, timeout=900)
            if code not in (200, 201) or not isinstance(response, dict) or response.get("error"):
                message = response.get("error") if isinstance(response, dict) else str(response)
                raise RuntimeError(message or f"Recreate failed (HTTP {code})")
            container_id = response.get("container_id") or name
        else:
            ok, message = vps_types.remove(name, old_type)
            if not ok:
                raise RuntimeError(f"Could not remove the old instance: {message}")
            vps_types.create_instance(name, alias, target_type, nesting, cpu, ram_mb, disk_gb,
                                      image_path=str(settings_dict().get("nonkvm_image") or ""))
            container_id = name
        conn = get_db()
        try:
            conn.execute("UPDATE vps SET vps_type=?, nesting=?, container_id=?, status='running' WHERE id=?",
                         (target_type, 1 if nesting else 0, container_id, int(vps_row["id"])))
            conn.commit()
        finally:
            conn.close()
        add_log("warning", f"VPS {name} moved to the {target_type} backend (reinstalled from image)", "vps")

    @app.route("/vps/<int:vps_id>/kvm-access", methods=["POST"])
    @admin_required
    def ext_vps_kvm_access(vps_id):
        """Attach or remove /dev/kvm inside an instance, then restart it."""
        ensure_schema()
        vps_row, node = get_node_for_vps(vps_id)
        if not vps_row:
            flash("VPS not found.", "error")
            return redirect(url_for("ext_features"))
        vps_type = vps_row["vps_type"] if "vps_type" in vps_row.keys() else "lxc"
        container_id = vps_row["container_id"] or vps_row["container_name"]
        enabled = str(request.form.get("enabled", "")).strip().lower() in {"1", "true", "on", "yes"}
        if node and not node["is_local"]:
            flash("KVM access can only be changed from the node that runs this VPS.", "error")
            return redirect(url_for("ext_features"))
        ok, message = vps_types.kvm_access(container_id, vps_type, enabled)
        if ok:
            restarted, restart_out = vps_types.action(container_id, vps_type, "restart")
            message = message + ("" if restarted else f" (restart failed: {restart_out})")
            add_log("info", f"KVM access {'enabled' if enabled else 'disabled'} on {vps_row['container_name']}", "vps")
        flash(message or ("KVM access updated" if ok else "Could not change KVM access"),
              "success" if ok else "error")
        return redirect(url_for("ext_features"))

    @app.route("/features")
    @login_required
    def ext_features():
        ensure_schema()
        conn = get_db()
        try:
            rows = conn.execute(
                """SELECT v.id, v.container_name, v.status, v.os_type, v.ram, v.cpu, v.disk,
                          COALESCE(v.vps_type,'lxc') AS vps_type, COALESCE(v.nesting,0) AS nesting
                   FROM vps v WHERE v.user_id=? ORDER BY v.id DESC""",
                (session["user_id"],),
            ).fetchall()
        finally:
            conn.close()
        kvm_map = {}
        for row in rows:
            if (row["vps_type"] or "lxc") == "nonkvm":
                kvm_map[row["id"]] = False
                continue
            try:
                kvm_map[row["id"]] = vps_types.kvm_access_state(row["container_name"], row["vps_type"])
            except Exception:
                kvm_map[row["id"]] = False
        return render_template("features.html", vps_list=rows,
                               type_labels={"lxc": "LXC container", "kvm": "KVM VM",
                                            "nonkvm": "Non-KVM VM"},
                               kvm_map=kvm_map,
                               kvm_available=vps_types.capabilities()["kvm"])

    @app.route("/vps/<int:vps_id>/features", methods=["POST"])
    @login_required
    def ext_vps_features(vps_id):
        ensure_schema()
        vps_row, node = get_node_for_vps(vps_id)
        if not vps_row:
            flash("VPS not found.", "error")
            return redirect(url_for("ext_features"))
        conn = get_db()
        try:
            shared = conn.execute("SELECT 1 FROM vps_shares WHERE vps_id=? AND shared_with=?",
                                  (vps_id, session["user_id"])).fetchone()
        finally:
            conn.close()
        if int(vps_row["user_id"]) != int(session["user_id"]) and not session.get("is_admin") and not shared:
            flash("You do not have access to this VPS.", "error")
            return redirect(url_for("ext_features"))
        feature = (request.form.get("feature") or "").strip().lower()
        if feature not in {"kvm", "backend"}:
            flash("Unknown switch.", "error")
            return redirect(url_for("ext_features"))
        current = (vps_row["vps_type"] if "vps_type" in vps_row.keys() else "lxc") or "lxc"
        target = (request.form.get("target") or "").strip().lower()
        if target not in {"lxc", "kvm", "nonkvm"}:
            enabled = str(request.form.get("enabled", "")).strip().lower() in {"1", "true", "on", "yes"}
            target = "kvm" if enabled else "nonkvm"
        if target == current:
            flash("KVM is already " + ("ON" if enabled else "OFF") + " for this VPS.", "success")
            return redirect(url_for("ext_features"))
        if not request.form.get("confirm"):
            flash("Switching the backend reinstalls the VPS from its image and deletes its data. Tick \"wipe + reinstall\" first.", "error")
            return redirect(url_for("ext_features"))
        try:
            _migrate_backend(vps_row, node, target)
        except Exception as exc:
            app.logger.exception("Backend switch failed for VPS %s", vps_id)
            add_log("error", f"Backend switch failed on {vps_row['container_name']}: {exc}", "vps")
            flash(f"Backend switch failed: {exc}", "error")
            return redirect(url_for("ext_features"))
        labels = {"lxc": "LXC container", "kvm": "KVM ON (VM)", "nonkvm": "KVM OFF (non-KVM)"}
        flash(f"{vps_row['container_name']} is now a {labels[target]}. The new IP and password are shown on the VPS page.", "success")
        return redirect(url_for("ext_features"))

    @app.route("/ai")
    @login_required
    def ext_ai_page():
        ensure_schema()
        config = settings_dict()
        provider = ai.provider_slug(config.get("ai_provider"))
        default_model = ai.default_model(provider)
        has_key = bool(ai.provider_key(config, provider))
        enabled = str(config.get("ai_enabled", "1")).strip().lower() not in {"0", "false", "off", "no"}
        return render_template("ai_chat.html",
                               ai_ready=bool(has_key and enabled),
                               ai_model=config.get("ai_model") or default_model,
                               ai_provider=ai.provider_meta(provider)["label"],
                               is_admin=bool(session.get("is_admin")))

    @app.route("/ai/admin/chat", methods=["POST"])
    @login_required
    def ext_ai_admin_chat():
        ensure_schema()
        if not session.get("is_admin"):
            return jsonify({"error": "Admin access required."}), 403
        body = request.get_json(silent=True) or {}
        message = str(body.get("message") or "").strip()
        history = body.get("history") if isinstance(body.get("history"), list) else []
        if not message:
            return jsonify({"error": "Message is required."}), 400
        if len(message) > 4000:
            return jsonify({"error": "Message is too long (max 4000 characters)."}), 400
        context = _admin_context(get_db, vps_types.capabilities())
        config = settings_dict()
        try:
            try:
                reply = ai.answer_with_settings(config, message, history=history, context=context)
            except TypeError:
                reply = ai.answer_with_settings(config, message, history=history)
        except Exception as exc:
            app.logger.warning("Admin AI chat failed: %s", exc)
            return jsonify({"error": str(exc)}), 400
        return jsonify({"reply": reply})

    # ------------------------------------------------------ node enrollment
    def _node_enroll_key() -> str:
        conn = get_db()
        try:
            row = conn.execute("SELECT id, node_enroll_key FROM settings LIMIT 1").fetchone()
            if not row:
                return ""
            key = str(row["node_enroll_key"] or "").strip()
            if not key:
                key = secrets.token_hex(20)
                conn.execute("UPDATE settings SET node_enroll_key=? WHERE id=?", (key, row["id"]))
                conn.commit()
            return key
        finally:
            conn.close()

    def _panel_url() -> str:
        configured = str(settings_dict().get("panel_public_url") or "").strip().rstrip("/")
        return configured or request.url_root.rstrip("/")

    @app.route("/api/nodes/enroll", methods=["POST"])
    @limiter.limit("30/minute")
    def ext_node_enroll():
        ensure_schema()
        body = request.get_json(silent=True) or {}
        supplied = str(request.headers.get("X-Omega-Enroll") or body.get("enroll_key") or "").strip()
        expected = _node_enroll_key()
        if not expected or not hmac.compare_digest(supplied, expected):
            return jsonify({"error": "Invalid enrollment key"}), 403
        name = str(body.get("name") or "").strip()[:64]
        node_url = str(body.get("node_url") or "").strip().rstrip("/")[:300]
        token = str(body.get("token") or "").strip()[:200]
        hostname = str(body.get("hostname") or name).strip()[:200] or name
        if not re.fullmatch(r"[A-Za-z0-9._-]{2,64}", name):
            return jsonify({"error": "Invalid node name"}), 400
        if not re.match(r"^https?://", node_url):
            return jsonify({"error": "node_url must start with http:// or https://"}), 400
        if not token:
            return jsonify({"error": "token is required"}), 400
        conn = get_db()
        try:
            existing = conn.execute("SELECT id FROM nodes WHERE name=?", (name,)).fetchone()
            if existing:
                conn.execute(
                    "UPDATE nodes SET hostname=?, node_url=?, api_key=?, status='online', is_local=0 WHERE id=?",
                    (hostname, node_url, token, existing["id"]),
                )
                node_id = existing["id"]
            else:
                cur = conn.execute(
                    "INSERT INTO nodes(name,hostname,node_url,api_key,status,is_local) VALUES(?,?,?,?,'online',0)",
                    (name, hostname, node_url, token),
                )
                node_id = cur.lastrowid
            conn.commit()
        finally:
            conn.close()
        add_log("info", f"Node connected by command: {name} ({node_url})", "node")
        return jsonify({"ok": True, "node_id": node_id, "name": name, "node_url": node_url})

    @app.route("/api/nodes/enroll/key")
    @admin_required
    def ext_node_enroll_key():
        ensure_schema()
        return jsonify({"enroll_key": _node_enroll_key(), "panel_url": _panel_url()})

    # ------------------------------------------- global branding / AI widget
    @app.after_request
    def _hosting_ext_inject(response):
        try:
            if response.direct_passthrough or response.is_streamed or response.mimetype != "text/html":
                return response
            if request.endpoint in {"embedded_css", "embedded_js"}:
                return response
            raw = response.get_data()
            if len(raw) > 3_500_000:
                return response
            html = raw.decode("utf-8", "ignore")
            if "<!--omega-host-ext-->" in html:
                return response
            current = settings_dict()
            brand = _esc(current.get("brand_name") or current.get("site_name") or "SK Hosting")
            background = str(current.get("background_path") or "").strip()
            try:
                dim = max(0, min(90, int(current.get("background_dim") or 55))) / 100.0
            except (TypeError, ValueError):
                dim = 0.55
            css = ""
            remote_bg = background.lower().startswith(("http://", "https://"))
            if background.startswith("/static/") or remote_bg:
                css += (
                    "body{background-image:linear-gradient(rgba(3,7,18,%.2f),rgba(3,7,18,%.2f)),"
                    "url('%s') !important;background-size:cover !important;background-position:center !important;"
                    "background-attachment:fixed !important;background-repeat:no-repeat !important;}"
                    % (dim, dim, _esc(background))
                )
                # The sign-in page paints an opaque layer over the body, so the
                # configured background (including a linked GIF) goes there too.
                css += (
                    ".auth-bg{background-image:linear-gradient(rgba(3,7,18,%.2f),rgba(3,7,18,%.2f)),"
                    "url('%s') !important;background-size:cover !important;"
                    "background-position:center !important;background-repeat:no-repeat !important;}"
                    ".auth-grid{opacity:.25 !important;}"
                    % (dim, dim, _esc(background))
                )
            def _colour(value, fallback):
                text = str(value or "").strip()
                return text if re.fullmatch(r"#[0-9a-fA-F]{6}", text) else fallback
            primary = _colour(current.get("theme_primary"), "#a855f7")
            secondary = _colour(current.get("theme_secondary"), "#7c3aed")
            theme_bg = _colour(current.get("theme_bg"), "#0a0712")
            logo = "/logo"
            css += (
                ":root{--accent:%s !important;--accent-hover:%s !important;--accent2:%s !important;"
                "--brand:%s !important;--accent-glow:%s33 !important;--bg:%s !important;}"
                "body{background-color:%s !important;}"
                ".btn.primary,.btn-primary,.x-btn.primary{background:linear-gradient(135deg,%s,%s) !important;"
                "border-color:transparent !important;}"
                ".brand-mark,.logo-mark,.auth-logo{background-image:url('%s') !important;"
                "background-size:contain !important;background-repeat:no-repeat !important;"
                "background-position:center !important;font-size:0 !important;color:transparent !important;}"
                % (primary, secondary, secondary, primary, primary, theme_bg, theme_bg,
                   primary, secondary, logo)
            )
            css += (".brand-mark img,.sidebar-logo img,.logo-mark img{width:100%;height:100%;"
                    "object-fit:contain;border-radius:10px;}")
            widget = ""
            config = ai.configured(current)
            if session.get("user_id") and config["enabled"] and config["has_key"]:
                widget = (
                    '<div id="omega-ai" class="omega-ai">'
                    '<button type="button" id="omega-ai-toggle" class="omega-ai-toggle" aria-label="AI assistant">&#10022;</button>'
                    '<section id="omega-ai-panel" class="omega-ai-panel" hidden>'
                    "<header><strong>AI assistant</strong><small>" + _esc(config["model"]) + "</small>"
                    '<button type="button" class="omega-ai-close" id="omega-ai-close" aria-label="Close">&times;</button></header>'
                    '<div class="omega-ai-log" id="omega-ai-log"></div>'
                    '<form class="omega-ai-form" id="omega-ai-form">'
                    '<textarea id="omega-ai-input" rows="2" placeholder="Ask about your VPS, nesting, SSH, backups..."></textarea>'
                    "<button type=\"submit\">Send</button></form></section></div>"
                    "<script>(function(){var root=document.getElementById('omega-ai');if(!root)return;"
                    "var panel=document.getElementById('omega-ai-panel'),logEl=document.getElementById('omega-ai-log'),"
                    "form=document.getElementById('omega-ai-form'),input=document.getElementById('omega-ai-input'),history=[];"
                    "function add(role,text){var el=document.createElement('div');el.className='omega-ai-msg '+role;"
                    "el.textContent=text;logEl.appendChild(el);logEl.scrollTop=logEl.scrollHeight;return el;}"
                    "document.getElementById('omega-ai-toggle').addEventListener('click',function(){panel.hidden=!panel.hidden;"
                    "if(!panel.hidden&&!logEl.childElementCount){add('bot','Hi! Ask me about your VPS, nesting, SSH or panel settings.');}});"
                    "document.getElementById('omega-ai-close').addEventListener('click',function(){panel.hidden=true;});"
                    "form.addEventListener('submit',async function(event){event.preventDefault();var text=input.value.trim();"
                    "if(!text)return;input.value='';add('user',text);var pending=add('bot','Thinking...');"
                    "try{var res=await fetch('/ai/chat',{method:'POST',headers:{'Content-Type':'application/json'},"
                    "body:JSON.stringify({message:text,history:history.slice(-10)})});var data=await res.json();"
                    "pending.textContent=data.reply||data.error||'No answer.';if(data.reply){history.push({role:'user',content:text});"
                    "history.push({role:'assistant',content:data.reply});}}catch(err){pending.textContent='AI request failed: '+err;}});"
                    "})();</script>"
                )
            if brand and '<span class="topbar-title">' in html:
                html = html.replace(
                    '<span class="topbar-title">',
                    '<span class="topbar-title"><span class="omega-topbar-brand">' + brand +
                    '</span><span class="omega-topbar-sep">&bull;</span>', 1)
            style_block = '<style id="omega-host-ext-style">' + GLOBAL_CSS + css + "</style>"
            if "</head>" in html:
                html = html.replace("</head>", style_block + "</head>", 1)
            else:
                html = style_block + html
            if widget:
                if "</body>" in html:
                    html = html.replace("</body>", widget + "</body>", 1)
                else:
                    html += widget
            anim = ('<script src="/static/js/vizion.js" defer></script>'
                    if "/static/js/vizion.js" not in html else "")
            if "</body>" in html:
                html = html.replace("</body>", anim + "<!--omega-host-ext--></body>", 1)
            else:
                html += "<!--omega-host-ext-->"
            response.set_data(html)
        except Exception:
            app.logger.exception("Could not inject hosting extras into the page")
        return response
