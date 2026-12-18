#!/usr/bin/env python3
"""Heretic Web — dark-mode web UI that drives the Heretic CLI.

Architecture
------------
- Each *run* is a directory under ``runs/`` containing ``run.json`` (metadata),
  ``config.toml`` (heretic configuration), ``checkpoints/`` (optuna study
  journal), ``output/`` (saved models) and ``console.log`` (raw PTY stream).
- Heretic runs as a subprocess attached to a PTY. In ``preexec`` it calls
  ``setsid()`` + ``TIOCSCTTY`` so the PTY is its controlling terminal and a new
  process group; that makes ``\x03`` (Ctrl+C) deliver SIGINT and lets ``killpg``
  stop the whole tree. A pump thread streams output to WebSocket clients and
  ``console.log``; user input (prompts, chat, D-pad keys) is written to the PTY.
- Two-stage execution:
  1. *optimizing* — heretic runs the optuna study; when the journal marks the
     study ``finished`` we send Ctrl+C so the GPU is released, then parse the
     journal into a Pareto-sorted trial list (same ordering heretic's trial
     menu uses).
  2. *action* — a fresh heretic process with ``--checkpoint-action continue``
     and a patched study journal (appended ``op_code:2`` settings event) that
     injects ``trial_index`` / ``model_action`` / ``export_strategy`` etc.,
     which heretic's continue path would otherwise squash from the study.
     Fields that heretic excludes from the squash (``save_directory``,
     ``upload_repo_id``, ``benchmarks``, ``enable_shell``, mode flags, ...)
     are passed as CLI arguments instead.

The journal is event-sourced (one compact JSON object per line, replayed in
order, last write wins), so patching = appending a new settings event while
no heretic process holds the file lock.
"""
from __future__ import annotations

import asyncio
import fcntl
import json
import os
import pty
import re
import select
import shlex
import signal
import subprocess
import sys
import termios
import threading
import time
import uuid
from pathlib import Path
from typing import Any

try:
    import tomllib
except ModuleNotFoundError:  # pragma: no cover
    import tomli as tomllib  # type: ignore

import uvicorn
from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles

ROOT = Path(__file__).resolve().parent
RUNS_DIR = ROOT / "runs"
STATIC_DIR = ROOT / "static"
# Heretic source tree (gitignored — clone https://github.com/p-e-w/heretic
# into src/ before building).  Supplies the CLI install + the preset
# config.*.toml files listed by /api/presets.
REF_DIR = ROOT / "src"
VENV_HERETIC = ROOT / ".venv" / "bin" / "heretic"

HOST = os.environ.get("HERETIC_WEB_HOST", "127.0.0.1")
PORT = int(os.environ.get("HERETIC_WEB_PORT", "8285"))
# Root of the in-app file browser: a host directory bind-mounted here via
# compose (MODELS_DIR). Browsing can still walk anywhere in the container.
MODELS_DIR = Path(os.environ.get("MODELS_DIR", "/models"))

LOCK = threading.RLock()

# --------------------------------------------------------------------------
# small helpers
# --------------------------------------------------------------------------

_ANSI_RE = re.compile(
    r"\x1b\[[0-9;?]*[ -/]*[@-~]"      # CSI sequences
    r"|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)"  # OSC
    r"|\x1b[@-Z\\/_]"                 # Fe escapes
    r"|\r"
)


def strip_ansi(text: str) -> str:
    return _ANSI_RE.sub("", text)


def now() -> float:
    return time.time()


def heretic_cmd() -> list[str]:
    override = os.environ.get("HERETIC_WEB_COMMAND", "").strip()
    if override:
        return shlex.split(override)
    if VENV_HERETIC.exists():
        return [str(VENV_HERETIC)]
    return ["heretic"]


def gpu_info() -> dict[str, Any] | None:
    try:
        out = subprocess.run(
            ["nvidia-smi",
             "--query-gpu=name,memory.total,memory.used,utilization.gpu",
             "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=5,
        )
        if out.returncode != 0:
            return None
        rows = []
        for line in out.stdout.strip().splitlines():
            name, total, used, util = [x.strip() for x in line.split(",")]
            rows.append({"name": name, "memory_total_mb": int(total),
                         "memory_used_mb": int(used), "utilization_pct": int(util)})
        return rows or None
    except Exception:
        return None


def hf_token_status() -> dict[str, Any]:
    """Token state: in-memory override, or one cached on disk by huggingface_hub."""
    tok = SETTINGS.get("hf_token")
    if tok:
        return {"set": True, "source": "server-memory"}
    try:
        import huggingface_hub
        cached = huggingface_hub.get_token()
        if cached:
            return {"set": True, "source": "huggingface-cli-cache"}
    except Exception:
        pass
    return {"set": False, "source": None}


SETTINGS: dict[str, Any] = {}  # server-level settings (hf_token, ...)


# --------------------------------------------------------------------------
# run metadata
# --------------------------------------------------------------------------

def run_dir(run_id: str) -> Path:
    return RUNS_DIR / run_id


def meta_path(run_id: str) -> Path:
    return run_dir(run_id) / "run.json"


def load_meta(run_id: str) -> dict[str, Any]:
    with LOCK:
        p = meta_path(run_id)
        if not p.exists():
            raise HTTPException(404, f"run {run_id} not found")
        return json.loads(p.read_text())


def save_meta(run_id: str, meta: dict[str, Any]) -> None:
    with LOCK:
        meta["updated"] = now()
        tmp = meta_path(run_id).with_suffix(".json.tmp")
        tmp.write_text(json.dumps(meta, indent=2))
        tmp.replace(meta_path(run_id))


def update_meta(run_id: str, **fields: Any) -> dict[str, Any]:
    with LOCK:
        meta = load_meta(run_id)
        meta.update(fields)
        save_meta(run_id, meta)
        return meta


def list_runs() -> list[dict[str, Any]]:
    if not RUNS_DIR.exists():
        return []
    runs = []
    for d in sorted(RUNS_DIR.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True):
        mp = d / "run.json"
        if d.is_dir() and mp.exists():
            try:
                runs.append(json.loads(mp.read_text()))
            except Exception:
                continue
    return runs


def require_run(run_id: str) -> dict[str, Any]:
    return load_meta(run_id)


# --------------------------------------------------------------------------
# config.toml generation (comment-preserving line editor for simple scalars)
# --------------------------------------------------------------------------

def toml_render(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, str):
        return json.dumps(value)
    if isinstance(value, (int, float)):
        return repr(value)
    if isinstance(value, list):
        return "[" + ", ".join(toml_render(v) for v in value) + "]"
    if isinstance(value, dict):
        return "{" + ", ".join(f"{k} = {toml_render(v)}" for k, v in value.items()) + "}"
    raise TypeError(f"cannot render {value!r} as TOML")


_KEY_LINE = re.compile(r"^(\s*)([A-Za-z0-9_-]+)\s*=")


def toml_set(text: str, key: str, value: Any) -> tuple[str, bool]:
    """Set a top-level scalar key in TOML text, preserving comments.

    Returns (new_text, ok). ``ok=False`` when the key exists as a multi-line
    value (left untouched — use the raw editor for those).
    """
    rendered = toml_render(value)
    lines = text.split("\n")
    out: list[str] = []
    found = False
    # a table header starts with [[ or [ followed by a bare-key char; array
    # continuation lines like "    [" must NOT match
    first_table = next((i for i, ln in enumerate(lines)
                        if re.match(r"^\s*\[{1,2}[A-Za-z0-9_-]", ln)), len(lines))
    for i, ln in enumerate(lines):
        m = _KEY_LINE.match(ln)
        if m and m.group(2) == key and not found and i < first_table:
            rhs = ln[m.end():].strip()
            # multi-line value?  count brackets/braces on this line
            depth = 0
            for ch in rhs:
                if ch in "[{":
                    depth += 1
                elif ch in "]}":
                    depth -= 1
            if depth > 0:
                return text, False  # leave multi-line value alone
            indent = m.group(1)
            comment = ""
            cm = re.search(r"\s#.*$", rhs)
            if cm and rhs[0] not in "[{\"" "'" and rhs[: cm.start()].count('"') % 2 == 0:
                comment = "  " + cm.group(0).strip()
                rhs = rhs[: cm.start()].strip()
            out.append(f"{indent}{key} = {rendered}{comment}")
            found = True
            continue
        out.append(ln)
    if not found:
        # insert before the first table header (top-level keys must precede tables)
        insert = f"{key} = {rendered}"
        if first_table < len(lines):
            out.insert(first_table, insert)
        else:
            out.append(insert)
    return "\n".join(out), True


def config_path(run_id: str) -> Path:
    return run_dir(run_id) / "config.toml"


def read_config_text(run_id: str) -> str:
    p = config_path(run_id)
    return p.read_text() if p.exists() else ""


def write_config_text(run_id: str, text: str) -> None:
    try:
        tomllib.loads(text)
    except Exception as e:
        raise HTTPException(400, f"invalid TOML: {e}")
    config_path(run_id).write_text(text)


def preset_files() -> list[dict[str, Any]]:
    out = []
    if REF_DIR.exists():
        for p in sorted(REF_DIR.glob("*.toml")):
            out.append({"name": p.name, "path": str(p),
                        "size": p.stat().st_size})
    return out


def read_preset(name: str) -> str:
    p = (REF_DIR / name).resolve()
    if not p.is_file() or p.parent != REF_DIR.resolve() or p.suffix != ".toml":
        raise HTTPException(400, f"unknown preset {name!r}")
    return p.read_text()


# --------------------------------------------------------------------------
# optuna journal: parse / pareto / patch
# --------------------------------------------------------------------------

def sanitize_model(model: str) -> str:
    return "".join(c if (c.isalnum() or c in "_-") else "--" for c in model)


def journal_path(run_id: str, meta: dict[str, Any] | None = None) -> Path | None:
    meta = meta or load_meta(run_id)
    ckpt = Path(meta.get("study_checkpoint_dir") or run_dir(run_id) / "checkpoints")
    if not ckpt.is_dir():
        return None
    p = ckpt / (sanitize_model(meta["model"]) + ".jsonl")
    return p if p.exists() else None


def parse_journal(path: Path) -> dict[str, Any]:
    study_attrs: dict[str, Any] = {}
    trials: dict[int, dict[str, Any]] = {}
    directions: list[int] | None = None
    study_id = 0
    with path.open("r", encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                d = json.loads(line)
            except Exception:
                continue
            if not isinstance(d, dict):
                continue
            if "study_id" in d and "user_attr" in d and isinstance(d["user_attr"], dict):
                study_id = d["study_id"]
                study_attrs.update(d["user_attr"])
            elif "trial_id" in d and "user_attr" in d and isinstance(d["user_attr"], dict):
                trials.setdefault(d["trial_id"], {}).setdefault("user_attrs", {}).update(d["user_attr"])
            elif "trial_id" in d and ("state" in d or "values" in d):
                t = trials.setdefault(d["trial_id"], {})
                if "state" in d:
                    t["state"] = d["state"]
                if "values" in d:
                    t["values"] = d["values"]
                if "datetime_complete" in d:
                    t["datetime_complete"] = d["datetime_complete"]
            elif "directions" in d:
                directions = d["directions"]
    return {"study_id": study_id, "study_attrs": study_attrs,
            "directions": directions, "trials": trials}


def objective_names_from_config(cfg_text: str) -> list[str]:
    """Objective scorer names in canonical order (mirrors evaluator._objective_entries)."""
    try:
        cfg = tomllib.loads(cfg_text)
    except Exception:
        return []
    names = []
    for entry in cfg.get("scorers", []) or []:
        if not isinstance(entry, dict):
            continue
        if str(entry.get("optimization", "minimize")).lower() == "none":
            continue
        plugin = str(entry.get("plugin", ""))
        names.append(entry.get("instance_name") or plugin.rsplit(".", 1)[-1])
    return names


def _dominates(a: list[float | None], b: list[float | None], dirs: list[int]) -> bool:
    better = False
    for av, bv, d in zip(a, b, dirs):
        if av is None or bv is None:
            return False
        if d == 1:  # minimize
            if av > bv:
                return False
            if av < bv:
                better = True
        elif d == 2:  # maximize
            if av < bv:
                return False
            if av > bv:
                better = True
    return better


def compute_trials(run_id: str) -> dict[str, Any]:
    """Parse the journal and reproduce heretic's trial-menu ordering.

    heretic sorts ``study.best_trials`` (the Pareto front) by the tuple of raw
    score values in ``objective_names`` order, non-decreasing. ``position`` in
    the result is the index heretic's ``settings.trial_index`` refers to.
    """
    meta = load_meta(run_id)
    jp = journal_path(run_id, meta)
    empty = {"finished": False, "directions": None, "objective_names": [],
             "trials": [], "n_all_trials": 0, "error": None}
    if jp is None:
        return empty
    try:
        parsed = parse_journal(jp)
    except Exception as e:
        empty["error"] = str(e)
        return empty

    obj_names = objective_names_from_config(read_config_text(run_id))
    dirs = parsed["directions"] or []
    finished = bool(parsed["study_attrs"].get("finished", False))

    complete = []
    for tid, t in parsed["trials"].items():
        if t.get("state") != 1:  # TrialState.COMPLETE
            continue
        uattrs = t.get("user_attrs", {})
        scores = uattrs.get("scores") or []
        score_map = {}
        for s in scores:
            if isinstance(s, dict) and "name" in s:
                val = (s.get("score") or {}).get("value")
                disp = (s.get("score") or {}).get("rich_display", "")
                score_map[s["name"]] = {"value": val, "display": strip_ansi(str(disp))}
        values = [score_map.get(n, {}).get("value") for n in obj_names]
        complete.append({
            "trial_id": tid,
            "index": uattrs.get("index"),
            "parameters": uattrs.get("parameters"),
            "scores": scores,
            "score_map": score_map,
            "values": values,
            "optuna_values": t.get("values"),
        })

    # Pareto front over objective values using study directions
    n = len(complete)
    front = []
    for i in range(n):
        dominated = False
        for j in range(n):
            if i == j:
                continue
            if _dominates(complete[j]["values"], complete[i]["values"], dirs):
                dominated = True
                break
        if not dominated:
            front.append(i)
    front_trials = [complete[i] for i in front]

    def sort_key(t):
        return tuple((v is None, v if v is not None else 0.0) for v in t["values"])

    front_trials.sort(key=sort_key)
    for pos, t in enumerate(front_trials):
        t["position"] = pos
        t.pop("score_map", None)

    return {
        "finished": finished,
        "directions": dirs,
        "objective_names": obj_names,
        "trials": front_trials,
        "n_all_trials": n,
        "error": None,
    }


def patch_journal_settings(run_id: str, patch: dict[str, Any]) -> None:
    """Append a new study-settings event with ``patch`` applied (last-write-wins)."""
    meta = load_meta(run_id)
    jp = journal_path(run_id, meta)
    if jp is None:
        raise HTTPException(409, "no study journal to patch (run has not optimized yet)")
    with LOCK:
        text = jp.read_text(encoding="utf-8", errors="replace")
        if text and not text.endswith("\n"):
            text += "\n"
        last_settings = None
        study_id = 0
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                d = json.loads(line)
            except Exception:
                continue
            if (isinstance(d, dict) and d.get("op_code") == 2
                    and "study_id" in d and isinstance(d.get("user_attr"), dict)
                    and "settings" in d["user_attr"]):
                last_settings = d["user_attr"]["settings"]
                study_id = d["study_id"]
        if last_settings is None:
            raise HTTPException(409, "journal contains no serialized settings yet")
        settings = json.loads(last_settings)
        settings.update(patch)
        event = {"op_code": 2, "worker_id": str(uuid.uuid4()),
                 "study_id": study_id,
                 "user_attr": {"settings": json.dumps(settings)}}
        with jp.open("a", encoding="utf-8") as f:
            f.write(json.dumps(event, separators=(",", ":")) + "\n")


DEFAULT_BENCHMARKS = {
    "agieval": "AGIEval benchmark", "bbh": "BIG-Bench Hard",
    "commonsense_qa": "commonsense reasoning", "eq_bench": "EQ-Bench",
    "gsm8k": "grade school math", "hellaswag": "commonsense entailment",
    "ifeval": "instruction following", "mmlu": "massive multilingual multitask",
    "mmlu_pro": "MMLU-Pro", "piqa": "physical intuition QA",
    "winogrande": "winograd schema reasoning",
}


def benchmarks_from_config(run_id: str) -> list[dict[str, Any]]:
    """Benchmark choices from the run's config.toml, falling back to defaults."""
    defaults = DEFAULT_BENCHMARKS
    try:
        cfg = tomllib.loads(read_config_text(run_id))
        bench = cfg.get("benchmarks")
        if isinstance(bench, list) and bench:
            out = []
            for b in bench:
                if isinstance(b, dict) and b.get("name"):
                    out.append({"name": b["name"],
                                "description": b.get("description", defaults.get(b["name"], ""))})
            return out
    except Exception:
        pass
    return [{"name": k, "description": v} for k, v in defaults.items()]


# --------------------------------------------------------------------------
# process management (PTY + pump thread + watchers)
# --------------------------------------------------------------------------

class Proc:
    def __init__(self, run_id: str, phase: str, action: str | None,
                 proc: subprocess.Popen, fd: int, thread: threading.Thread):
        self.run_id = run_id
        self.phase = phase
        self.action = action
        self.proc = proc
        self.fd = fd
        self.thread = thread
        self.autokicked: set[str] = set()
        self.finished_sent = False


PROCS: dict[str, Proc] = {}

# WebSocket broadcast plumbing
LOOP: asyncio.AbstractEventLoop | None = None
WS_CLIENTS: dict[str, set[asyncio.Queue]] = {}


def broadcast(run_id: str, msg: dict[str, Any]) -> None:
    queues = list(WS_CLIENTS.get(run_id, ()))
    if not queues or LOOP is None:
        return
    for q in queues:
        try:
            LOOP.call_soon_threadsafe(_q_put, q, msg)
        except RuntimeError:
            pass


def _q_put(q: asyncio.Queue, msg: dict) -> None:
    try:
        q.put_nowait(msg)
    except Exception:
        pass


def log_path(run_id: str) -> Path:
    return run_dir(run_id) / "console.log"


def send_raw(run_id: str, data: str) -> bool:
    p = PROCS.get(run_id)
    if not p or p.proc.poll() is not None:
        return False
    try:
        os.write(p.fd, data.encode())
        return True
    except OSError:
        return False


KEYS = {
    "ctrlc": "\x03", "enter": "\r", "up": "\x1b[A", "down": "\x1b[B",
    "right": "\x1b[C", "left": "\x1b[D", "space": " ", "tab": "\t",
    "esc": "\x1b", "backspace": "\x7f", "delete": "\x1b[3~",
    "home": "\x1b[H", "end": "\x1b[F", "pageup": "\x1b[5~", "pagedown": "\x1b[6~",
    "ctrlc2": "\x03\x03", "c": "\x03", "d": "\x04", "z": "\x1a",
}


def send_keys(run_id: str, keys: list[str]) -> bool:
    data = "".join(KEYS.get(k, k) for k in keys)
    return send_raw(run_id, data)


def pump(run_id: str, fd: int, proc: subprocess.Popen) -> None:
    """Read PTY output until EOF; stream to log + websockets; run watchers."""
    logp = log_path(run_id)
    buf = ""          # rolling ANSI-stripped text for pattern matching
    tail_since_action = 0.0
    try:
        while True:
            try:
                r, _, _ = select.select([fd], [], [], 0.4)
            except (OSError, ValueError):
                break
            if r:
                try:
                    data = os.read(fd, 65536)
                except OSError:
                    break
                if not data:
                    break
                text = data.decode("utf-8", errors="replace")
                with LOCK:
                    with logp.open("ab") as f:
                        f.write(data)
                broadcast(run_id, {"t": "log", "d": text})
                buf = (buf + strip_ansi(text))[-4000:]
                check_prompts(run_id, buf, proc)
            else:
                # idle tick: journal watcher for optimization phases
                meta = safe_meta(run_id)
                if meta and meta.get("phase") in ("optimizing",):
                    maybe_finish_optimization(run_id, proc)
                if meta and meta.get("phase") == "action" and meta.get("action") in ("save", "upload", "benchmark"):
                    maybe_finish_action(run_id, proc, buf)
            if proc.poll() is not None and not r:
                # give a final chance to drain, then exit
                try:
                    r2, _, _ = select.select([fd], [], [], 0.3)
                    if not r2:
                        break
                except (OSError, ValueError):
                    break
        # drain remaining output after process exit
        while True:
            try:
                r, _, _ = select.select([fd], [], [], 0.2)
                if not r:
                    break
                data = os.read(fd, 65536)
                if not data:
                    break
                text = data.decode("utf-8", errors="replace")
                with LOCK:
                    with logp.open("ab") as f:
                        f.write(data)
                broadcast(run_id, {"t": "log", "d": text})
                buf = (buf + strip_ansi(text))[-4000:]
            except OSError:
                break
    finally:
        try:
            os.close(fd)
        except OSError:
            pass
        finalize(run_id, proc)


def safe_meta(run_id: str) -> dict[str, Any] | None:
    try:
        return load_meta(run_id)
    except Exception:
        return None


def maybe_finish_optimization(run_id: str, proc: subprocess.Popen) -> None:
    """When the journal says the study finished, Ctrl+C heretic to free the GPU."""
    p = PROCS.get(run_id)
    if not p or p.finished_sent or proc.poll() is not None:
        return
    try:
        info = compute_trials(run_id)
    except Exception:
        return
    if info["finished"]:
        p.finished_sent = True
        broadcast(run_id, {"t": "sys", "d": "study finished — releasing GPU"})
        threading.Timer(1.5, lambda: send_keys(run_id, ["ctrlc"])).start()


def maybe_finish_action(run_id: str, proc: subprocess.Popen, buf: str) -> None:
    """After save/upload/benchmark output completes, make sure the process exits."""
    p = PROCS.get(run_id)
    if not p or proc.poll() is not None:
        return
    action = p.action
    done = False
    if action == "save" and "Model saved to" in buf:
        done = True
    if action == "upload" and ("Viewable at" in buf or "Upload complete" in buf
                               or "https://hf.co/" in buf):
        done = True
    if done:
        # one-shot action: heretic should exit on its own; nudge if it lingers
        threading.Timer(3.0, lambda: send_keys(run_id, ["ctrlc"])).start()
        p.action = None  # only nudge once


def check_prompts(run_id: str, buf: str, proc: subprocess.Popen) -> None:
    """Auto-answer known interactive prompts based on run settings."""
    p = PROCS.get(run_id)
    meta = safe_meta(run_id)
    if not p or not meta or proc.poll() is not None:
        return
    opts = meta.get("launch_opts") or {}
    action = meta.get("action")

    # benchmark: select requested benchmarks, then scope
    if action == "benchmark" and "auto_bench" not in p.autokicked:
        if "Which benchmarks do you want to run?" in buf:
            p.autokicked.add("auto_bench")
            indices = opts.get("benchmark_indices") or [0]
            scope_both = bool(opts.get("benchmark_scope_both"))
            threading.Thread(target=auto_benchmark,
                             args=(run_id, indices, scope_both), daemon=True).start()

    # additional trials: pick "Run additional trials" in the trial menu
    if action == "more" and "auto_more" not in p.autokicked:
        if "Which trial do you want to use?" in buf:
            p.autokicked.add("auto_more")
            n = int(opts.get("n_pareto") or 0)
            threading.Thread(target=auto_more_trials, args=(run_id, n), daemon=True).start()

    # save without directory (shouldn't happen — pre-checked) or unexpected prompt:
    # leave to the user via console/D-pad.


def auto_benchmark(run_id: str, indices: list[int], scope_both: bool) -> None:
    time.sleep(0.5)
    pos = 0
    for i in sorted(set(int(x) for x in indices)):
        while pos < i:
            if not send_raw(run_id, "\x1b[B"):
                return
            pos += 1
            time.sleep(0.12)
        if not send_raw(run_id, " "):
            return
        time.sleep(0.12)
    if not send_raw(run_id, "\r"):
        return
    time.sleep(0.6)
    if scope_both:
        if not send_raw(run_id, "\x1b[B"):
            return
        time.sleep(0.15)
    send_raw(run_id, "\r")


def auto_more_trials(run_id: str, n_pareto: int) -> None:
    time.sleep(0.5)
    for _ in range(max(0, n_pareto)):
        if not send_raw(run_id, "\x1b[B"):
            return
        time.sleep(0.12)
    send_raw(run_id, "\r")


def finalize(run_id: str, proc: subprocess.Popen) -> None:
    """Process exited: decide the resulting phase and notify clients."""
    with LOCK:
        p = PROCS.pop(run_id, None)
    rc = proc.poll()
    if rc is None:
        try:
            proc.wait(timeout=2)
        except Exception:
            pass
        rc = proc.poll()
    meta = safe_meta(run_id)
    if meta is None:
        return
    phase = meta.get("phase")
    if phase in ("optimizing", "action"):
        info = compute_trials(run_id)
        if phase == "optimizing":
            new_phase = "ready" if info["finished"] else "stopped"
            note = None if info["finished"] else "interrupted or failed before finishing"
        else:
            new_phase = "ready"
            note = None
        update_meta(run_id, phase=new_phase, action=None,
                    last_rc=rc, last_note=note)
        broadcast(run_id, {"t": "phase", "phase": new_phase, "rc": rc,
                           "action": None})
        broadcast(run_id, {"t": "trials", "data": info})
    else:
        broadcast(run_id, {"t": "phase", "phase": meta.get("phase"), "rc": rc})


def launch(run_id: str, *, phase: str, action: str | None,
           extra_cli: list[str] | None = None,
           launch_opts: dict[str, Any] | None = None) -> Proc:
    meta = load_meta(run_id)
    if run_id in PROCS:
        existing = PROCS[run_id]
        if existing.proc.poll() is None:
            raise HTTPException(409, "a heretic process is already running for this run")
        PROCS.pop(run_id, None)

    rd = run_dir(run_id)
    (rd / "checkpoints").mkdir(parents=True, exist_ok=True)
    (rd / "output").mkdir(parents=True, exist_ok=True)

    cmd = heretic_cmd() + (extra_cli or [])
    env = os.environ.copy()
    env["HERETIC_CONFIG_FILE"] = str(config_path(run_id))
    env["PYTHONUNBUFFERED"] = "1"
    env["TERM"] = "xterm-256color"
    token = SETTINGS.get("hf_token")
    if token:
        env["HF_TOKEN"] = token

    master, slave = pty.openpty()

    def _child_preexec() -> None:
        # Become a session leader and make the PTY the controlling terminal so
        # ISIG characters written to the master (\x03 = Ctrl+C) are delivered as
        # SIGINT to this process group. Without a controlling terminal the line
        # discipline has no foreground process group to signal, and Ctrl+C (and
        # the graceful stop path) would be silently dropped.
        os.setsid()
        try:
            fcntl.ioctl(0, termios.TIOCSCTTY, 0)
        except OSError:
            pass

    try:
        proc = subprocess.Popen(
            cmd, stdin=slave, stdout=slave, stderr=slave,
            cwd=str(rd), env=env, preexec_fn=_child_preexec,
            close_fds=True,
        )
    finally:
        os.close(slave)

    update_meta(run_id, phase=phase, action=action, launch_opts=launch_opts or {},
                started=now(), last_rc=None, last_note=None)
    # truncate console log for the new phase (keep history in phase logs)
    logp = log_path(run_id)
    prev = rd / "console.prev.log"
    if logp.exists() and logp.stat().st_size > 0:
        try:
            prev.write_bytes(logp.read_bytes())
        except Exception:
            pass
        logp.write_bytes(b"")

    thread = threading.Thread(target=pump, args=(run_id, master, proc), daemon=True)
    p = Proc(run_id, phase, action, proc, master, thread)
    with LOCK:
        PROCS[run_id] = p
    thread.start()
    broadcast(run_id, {"t": "phase", "phase": phase, "action": action})
    return p


def stop_run(run_id: str, force: bool = False) -> None:
    p = PROCS.get(run_id)
    if not p or p.proc.poll() is not None:
        with LOCK:
            PROCS.pop(run_id, None)
        meta = safe_meta(run_id)
        if meta and meta.get("phase") in ("optimizing", "action"):
            update_meta(run_id, phase="stopped", action=None,
                        last_note="stopped by user")
            broadcast(run_id, {"t": "phase", "phase": "stopped", "action": None})
        return
    if not force:
        send_keys(run_id, ["ctrlc"])  # graceful: heretic shuts down cleanly
    deadline = now() + (10 if not force else 0)
    while now() < deadline and p.proc.poll() is None:
        time.sleep(0.2)
    if p.proc.poll() is None:
        try:
            os.killpg(os.getpgid(p.proc.pid), signal.SIGINT)
        except Exception:
            pass
        deadline = now() + 5
        while now() < deadline and p.proc.poll() is None:
            time.sleep(0.2)
    if p.proc.poll() is None:
        try:
            os.killpg(os.getpgid(p.proc.pid), signal.SIGKILL)
        except Exception:
            pass


# --------------------------------------------------------------------------
# app / routes
# --------------------------------------------------------------------------

app = FastAPI(title="Heretic Web")


@app.on_event("startup")
def _startup() -> None:
    global LOOP
    LOOP = asyncio.get_event_loop()
    RUNS_DIR.mkdir(exist_ok=True)
    # reconcile phases after a server restart
    for meta in list_runs():
        if meta.get("phase") in ("optimizing", "action"):
            info = compute_trials(meta["id"])
            phase = "ready" if (meta["phase"] == "action" or info["finished"]) else "stopped"
            update_meta(meta["id"], phase=phase, action=None,
                        last_note="server restarted; process gone")


@app.on_event("shutdown")
def _shutdown() -> None:
    for rid in list(PROCS):
        try:
            stop_run(rid, force=True)
        except Exception:
            pass


@app.get("/")
def index() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html")


app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.get("/api/status")
def api_status() -> dict[str, Any]:
    cmd = heretic_cmd()
    import shutil as _sh
    return {
        "heretic_cmd": cmd,
        "heretic_exists": bool(_sh.which(cmd[0])) if not os.path.isabs(cmd[0])
        else Path(cmd[0]).exists(),
        "gpu": gpu_info(),
        "hf_token": hf_token_status(),
        "runs_dir": str(RUNS_DIR),
        "models_dir": str(MODELS_DIR),
        "presets": preset_files(),
    }


@app.put("/api/settings")
def put_settings(body: dict[str, Any]) -> dict[str, Any]:
    if "hf_token" in body:
        tok = body["hf_token"]
        if tok in (None, ""):
            SETTINGS.pop("hf_token", None)
        else:
            SETTINGS["hf_token"] = str(tok)  # memory-only by design
    return {"ok": True, "hf_token": hf_token_status()}


@app.get("/api/presets")
def api_presets() -> dict[str, Any]:
    return {"presets": preset_files()}


@app.get("/api/presets/{name}")
def api_preset_content(name: str) -> PlainTextResponse:
    return PlainTextResponse(read_preset(name))


@app.get("/api/benchmarks")
def api_benchmarks() -> list[dict[str, Any]]:
    return [{"name": k, "description": v} for k, v in DEFAULT_BENCHMARKS.items()]


# ---- file browser -----------------------------------------------------------

def _fs_entry(name: str, full: str) -> dict[str, Any]:
    try:
        st = os.stat(full)          # follow symlinks
        is_dir = os.path.isdir(full)
    except OSError:
        # dangling symlink or vanished entry
        return {"name": name, "path": str(full), "is_dir": False,
                "size": None, "broken": True}
    entry: dict[str, Any] = {"name": name, "path": str(full),
                             "is_dir": is_dir, "size": st.st_size}
    if is_dir:
        try:
            entry["entries"] = len(os.listdir(full))
        except OSError:
            entry["entries"] = None
    return entry


@app.get("/api/fs")
def api_fs_browse(path: str | None = None) -> dict[str, Any]:
    """Directory listing for the in-app file browser.

    Defaults to MODELS_DIR (the mounted models folder); ``path`` may point
    anywhere in the container filesystem. Symlinks are followed, dangling
    links are reported with ``broken: true``.
    """
    raw = (path or "").strip() or str(MODELS_DIR)
    p = Path(os.path.realpath(raw))
    if not p.exists():
        raise HTTPException(404, f"path does not exist: {p}")
    if not p.is_dir():
        raise HTTPException(400, f"not a directory: {p}")
    try:
        names = os.listdir(p)
    except OSError as e:
        raise HTTPException(403, f"cannot read {p}: {e}") from e
    entries = [_fs_entry(n, str(p / n)) for n in names]
    entries.sort(key=lambda e: (not e["is_dir"], e["name"].lower()))
    return {
        "path": str(p),
        "parent": str(p.parent) if str(p) != "/" else None,
        "models_root": str(MODELS_DIR.resolve()),
        "entries": entries,
    }


# ---- runs -----------------------------------------------------------------

@app.get("/api/runs")
def api_list_runs() -> dict[str, Any]:
    runs = list_runs()
    for r in runs:
        try:
            info = compute_trials(r["id"])
            r["n_trials"] = info["n_all_trials"]
            r["n_pareto"] = len(info["trials"])
            r["finished"] = info["finished"]
        except Exception:
            pass
    return {"runs": runs}


@app.post("/api/runs")
def api_create_run(body: dict[str, Any]) -> dict[str, Any]:
    model = (body.get("model") or "").strip()
    if not model:
        raise HTTPException(400, "model is required (HF id or local path)")
    preset = body.get("preset") or "config.default.toml"
    text = read_preset(preset)

    run_id = body.get("id") or ("run-" + time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:6])
    rd = run_dir(run_id)
    if rd.exists():
        raise HTTPException(409, f"run {run_id} already exists")
    (rd / "checkpoints").mkdir(parents=True)
    (rd / "output").mkdir(parents=True)

    # patch top-level scalars, preserving preset comments
    text, _ = toml_set(text, "model", model)
    text, _ = toml_set(text, "study_checkpoint_dir", str(rd / "checkpoints"))
    config_path(run_id).write_text(text)

    meta = {
        "id": run_id,
        "name": body.get("name") or model.rsplit("/", 1)[-1],
        "model": model,
        "preset": preset,
        "mode": body.get("mode") or "modify",
        "phase": "configured",
        "action": None,
        "created": now(),
        "study_checkpoint_dir": str(rd / "checkpoints"),
        "extra": {
            "evaluate_model": body.get("evaluate_model"),
            "reproduce": body.get("reproduce"),
            "collect_reproducibles": body.get("collect_reproducibles"),
        },
    }
    save_meta(run_id, meta)
    return meta


@app.get("/api/runs/{run_id}")
def api_get_run(run_id: str) -> dict[str, Any]:
    meta = require_run(run_id)
    p = PROCS.get(run_id)
    meta["running"] = bool(p and p.proc.poll() is None)
    meta["config"] = read_config_text(run_id)
    meta["quick"] = quick_from_config(meta["config"])
    meta["trials"] = compute_trials(run_id)
    meta["benchmarks"] = benchmarks_from_config(run_id)
    meta["output_files"] = list_output_files(run_id)
    logp = log_path(run_id)
    meta["log_size"] = logp.stat().st_size if logp.exists() else 0
    return meta


@app.patch("/api/runs/{run_id}/config")
def api_patch_config(run_id: str, body: dict[str, Any]) -> dict[str, Any]:
    require_run(run_id)
    text = body.get("text")
    if not isinstance(text, str):
        raise HTTPException(400, "text required")
    meta = load_meta(run_id)
    if meta.get("phase") in ("optimizing", "action"):
        raise HTTPException(409, "cannot edit config while a run is active")
    write_config_text(run_id, text)
    # keep meta.model in sync if edited
    try:
        cfg = tomllib.loads(text)
        if cfg.get("model"):
            update_meta(run_id, model=str(cfg["model"]))
    except Exception:
        pass
    return {"ok": True}


@app.post("/api/runs/{run_id}/options")
def api_set_options(run_id: str, body: dict[str, Any]) -> dict[str, Any]:
    """Quick-form scalars → config.toml (comment-preserving)."""
    require_run(run_id)
    meta = load_meta(run_id)
    if meta.get("phase") in ("optimizing", "action"):
        raise HTTPException(409, "cannot change options while a run is active")
    text = read_config_text(run_id)
    skipped = []
    mapping = {
        "n_trials": "n_trials", "batch_size": "batch_size",
        "max_response_length": "max_response_length", "seed": "seed",
        "system_prompt": "system_prompt", "modified_model_type": "modified_model_type",
        "quantization": "quantization", "device_map": "device_map",
        "n_startup_trials": "n_startup_trials", "max_batch_size": "max_batch_size",
        "export_strategy": "export_strategy",
    }
    for key, cfg_key in mapping.items():
        if key in body and body[key] is not None:
            text, ok = toml_set(text, cfg_key, body[key])
            if not ok:
                skipped.append(cfg_key)
    config_path(run_id).write_text(text)
    return {"ok": True, "skipped": skipped}


@app.delete("/api/runs/{run_id}")
def api_delete_run(run_id: str) -> dict[str, Any]:
    require_run(run_id)
    stop_run(run_id, force=True)
    import shutil
    shutil.rmtree(run_dir(run_id), ignore_errors=True)
    return {"ok": True}


@app.post("/api/runs/{run_id}/start")
def api_start(run_id: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
    body = body or {}
    meta = require_run(run_id)
    if meta.get("phase") in ("optimizing", "action"):
        raise HTTPException(409, "already running")
    mode = meta.get("mode", "modify")
    extra = meta.get("extra") or {}
    cli: list[str] = []

    checkpoint_action = body.get("checkpoint_action") or meta.get("checkpoint_action")
    if mode == "modify":
        if checkpoint_action:
            cli += ["--checkpoint-action", str(checkpoint_action)]
        if extra.get("evaluate_model"):
            cli += ["--evaluate-model", str(extra["evaluate_model"])]
        launch(run_id, phase="optimizing", action=None, extra_cli=cli)
    elif mode == "evaluate":
        # evaluate mode swaps in the evaluate model but runs the same pipeline
        if extra.get("evaluate_model"):
            cli += ["--evaluate-model", str(extra["evaluate_model"])]
        if checkpoint_action:
            cli += ["--checkpoint-action", str(checkpoint_action)]
        launch(run_id, phase="optimizing", action="evaluate", extra_cli=cli)
    elif mode == "reproduce":
        if not extra.get("reproduce"):
            raise HTTPException(400, "reproduce mode requires a reproduce path/url")
        cli += ["--reproduce", str(extra["reproduce"])]
        launch(run_id, phase="action", action="reproduce", extra_cli=cli)
    elif mode == "collect":
        if not extra.get("collect_reproducibles"):
            raise HTTPException(400, "collect mode requires a directory")
        cli += ["--collect-reproducibles", str(extra["collect_reproducibles"])]
        launch(run_id, phase="action", action="collect", extra_cli=cli)
    else:
        raise HTTPException(400, f"unknown mode {mode!r}")
    return load_meta(run_id)


@app.post("/api/runs/{run_id}/stop")
def api_stop(run_id: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
    require_run(run_id)
    force = bool((body or {}).get("force"))
    stop_run(run_id, force=force)
    return load_meta(run_id)


@app.post("/api/runs/{run_id}/input")
def api_input(run_id: str, body: dict[str, Any]) -> dict[str, Any]:
    require_run(run_id)
    if "keys" in body:
        ok = send_keys(run_id, list(body["keys"]))
    elif "data" in body:
        ok = send_raw(run_id, str(body["data"]))
    else:
        raise HTTPException(400, "keys or data required")
    if not ok:
        raise HTTPException(409, "no process running")
    return {"ok": True}


@app.get("/api/runs/{run_id}/trials")
def api_trials(run_id: str) -> dict[str, Any]:
    require_run(run_id)
    return compute_trials(run_id)


@app.get("/api/runs/{run_id}/log")
def api_log(run_id: str, offset: int = 0, max_bytes: int = 2_000_000) -> dict[str, Any]:
    require_run(run_id)
    p = log_path(run_id)
    if not p.exists():
        return {"data": "", "offset": 0, "size": 0}
    size = p.stat().st_size
    with p.open("rb") as f:
        f.seek(max(0, min(offset, size)))
        data = f.read(max_bytes)
    return {"data": data.decode("utf-8", errors="replace"),
            "offset": offset, "size": size}


QUICK_KEYS = [
    "model", "n_trials", "n_startup_trials", "batch_size", "max_batch_size",
    "max_response_length", "seed", "system_prompt", "modified_model_type",
    "quantization", "device_map", "dtypes", "export_strategy",
    "checkpoint_action", "offload_outputs_to_cpu", "print_debug_information",
    "response_prefix", "max_shard_size", "upload_repo_private",
]


def quick_from_config(text: str) -> dict[str, Any]:
    try:
        cfg = tomllib.loads(text)
    except Exception:
        return {}
    return {k: cfg[k] for k in QUICK_KEYS if k in cfg}


def list_output_files(run_id: str) -> list[dict[str, Any]]:
    out = []
    od = run_dir(run_id) / "output"
    if not od.is_dir():
        return out
    for p in sorted(od.rglob("*")):
        if p.is_file():
            rel = p.relative_to(od)
            out.append({"path": str(rel), "size": p.stat().st_size,
                        "mtime": p.stat().st_mtime})
    return out


@app.get("/api/runs/{run_id}/files")
def api_files(run_id: str) -> dict[str, Any]:
    require_run(run_id)
    return {"files": list_output_files(run_id),
            "output_dir": str(run_dir(run_id) / "output")}


# ---- actions ---------------------------------------------------------------

@app.post("/api/runs/{run_id}/action")
def api_action(run_id: str, body: dict[str, Any]) -> dict[str, Any]:
    require_run(run_id)
    meta = load_meta(run_id)
    if meta.get("phase") in ("optimizing", "action"):
        raise HTTPException(409, "already running")
    action = body.get("action")
    if action not in ("save", "upload", "chat", "benchmark", "more"):
        raise HTTPException(400, "action must be save|upload|chat|benchmark|more")

    info = compute_trials(run_id)
    trials = info["trials"]
    if not trials and action != "more":
        raise HTTPException(409, "no completed trials to act on")

    cli: list[str] = ["--checkpoint-action", "continue"]
    opts: dict[str, Any] = {}

    if action == "more":
        n_extra = int(body.get("n_additional") or 0)
        if n_extra < 1:
            raise HTTPException(400, "n_additional must be >= 1")
        patch = {
            "trial_index": None,
            "model_action": None,
            "n_additional_trials": n_extra,
            "n_trials": info["n_all_trials"] + n_extra,
        }
        patch_journal_settings(run_id, patch)
        opts = {"n_pareto": len(trials)}
        launch(run_id, phase="action", action="more", extra_cli=cli, launch_opts=opts)
        return load_meta(run_id)

    position = body.get("trial")
    if position is None:
        position = 0
    position = int(position)
    if not (0 <= position < len(trials)):
        raise HTTPException(400, f"trial position out of range (0..{len(trials) - 1})")

    patch: dict[str, Any] = {"trial_index": position, "model_action": action}
    if action == "save":
        save_dir = body.get("save_directory") or str(run_dir(run_id) / "output")
        os.makedirs(save_dir, exist_ok=True)
        patch["export_strategy"] = body.get("export_strategy") or "merge"
        cli += ["--save-directory", str(save_dir)]
    elif action == "upload":
        repo_id = body.get("upload_repo_id")
        if not repo_id:
            raise HTTPException(400, "upload_repo_id is required")
        if not hf_token_status()["set"]:
            raise HTTPException(400, "no Hugging Face token available — set it in Settings")
        patch["export_strategy"] = body.get("export_strategy") or "merge"
        patch["upload_repo_private"] = bool(body.get("upload_repo_private", False))
        patch["upload_reproducibility_information"] = body.get(
            "upload_reproducibility_information") or "basic"
        tags = body.get("upload_tags") or []
        if tags:
            patch["upload_tags"] = [str(t) for t in tags]
        cli += ["--upload-repo-id", str(repo_id)]
    elif action == "benchmark":
        bench_names = body.get("benchmarks") or []
        all_bench = benchmarks_from_config(run_id)
        idxs = [i for i, b in enumerate(all_bench) if b["name"] in bench_names]
        if not idxs:
            raise HTTPException(400, "select at least one benchmark")
        opts["benchmark_indices"] = idxs
        opts["benchmark_scope_both"] = bool(body.get("benchmark_scope_both"))
    # chat: nothing extra

    if body.get("enable_shell"):
        cli += ["--enable-shell"]
    patch_journal_settings(run_id, patch)
    launch(run_id, phase="action", action=action, extra_cli=cli, launch_opts=opts)
    return load_meta(run_id)


# ---- websocket ---------------------------------------------------------------

@app.websocket("/ws/runs/{run_id}")
async def ws_run(ws: WebSocket, run_id: str) -> None:
    await ws.accept()
    q: asyncio.Queue = asyncio.Queue(maxsize=2000)
    WS_CLIENTS.setdefault(run_id, set()).add(q)
    try:
        meta = load_meta(run_id)
        await ws.send_json({"t": "hello", "meta": meta,
                            "trials": compute_trials(run_id)})
        # backlog so reconnecting clients see recent output
        logp = log_path(run_id)
        if logp.exists():
            size = logp.stat().st_size
            with logp.open("rb") as f:
                f.seek(max(0, size - 200_000))
                data = f.read()
            if data:
                await ws.send_json({"t": "log",
                                    "d": data.decode("utf-8", errors="replace"),
                                    "backlog": True})
        while True:
            msg = await q.get()
            await ws.send_json(msg)
    except (WebSocketDisconnect, RuntimeError):
        pass
    except Exception:
        pass
    finally:
        WS_CLIENTS.get(run_id, set()).discard(q)


if __name__ == "__main__":
    uvicorn.run(app, host=HOST, port=PORT, log_level="warning")