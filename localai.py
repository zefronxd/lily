# ============================================================
# Local AI brain: a GGUF model that runs on the VPS itself (no API key, no internet needed
# after the first start). Default: Qwen2.5-7B-Instruct Q4_K_M (~4.7 GB file, ~6 GB RAM) - much better Hinglish than 3B.
# For a weak VPS set LOCAL_MODEL_FILE/URL to the 3B model. The model file is downloaded automatically on the first run into ./models/
# ============================================================

import logging
import os
import threading

import requests

log = logging.getLogger("lily.localai")

MODEL_DIR = os.environ.get("LOCAL_MODEL_DIR", "models")
MODEL_FILE = os.environ.get("LOCAL_MODEL_FILE", "google_gemma-3-4b-it-Q4_K_M.gguf")
MODEL_URL = os.environ.get(
    "LOCAL_MODEL_URL",
    "https://huggingface.co/bartowski/google_gemma-3-4b-it-GGUF/resolve/main/google_gemma-3-4b-it-Q4_K_M.gguf",
)
N_CTX = int(os.environ.get("LOCAL_CTX", "2048"))             # smaller = less RAM
N_THREADS = int(os.environ.get("LOCAL_THREADS", "4") or 0) or (os.cpu_count() or 2)
MAX_TOKENS = int(os.environ.get("LOCAL_MAX_TOKENS", "64"))  # Lily replies are short anyway
TEMPERATURE = float(os.environ.get("LOCAL_TEMPERATURE", "0.7"))
QUEUE_WAIT = float(os.environ.get("LOCAL_QUEUE_WAIT", "90"))  # seconds a message waits for its turn

_llm = None
_load_lock = threading.Lock()
_run_lock = threading.Lock()       # the model answers one message at a time
_failed = ""                       # reason the model could not be loaded (so we don't retry on every message)


def model_path() -> str:
    return os.path.join(MODEL_DIR, MODEL_FILE)


def _download():
    os.makedirs(MODEL_DIR, exist_ok=True)
    path = model_path()
    tmp = path + ".part"
    log.info("Downloading model %s (one time only) ...", MODEL_FILE)
    with requests.get(MODEL_URL, stream=True, timeout=60) as r:
        r.raise_for_status()
        total = int(r.headers.get("content-length", 0))
        done, next_log = 0, 0
        with open(tmp, "wb") as f:
            for chunk in r.iter_content(chunk_size=1024 * 1024):
                if not chunk:
                    continue
                f.write(chunk)
                done += len(chunk)
                if total and done >= next_log:
                    log.info("  model download %d%%", done * 100 // total)
                    next_log += total // 10
    os.replace(tmp, path)
    log.info("Model downloaded: %s", path)


def load():
    """Load the model (downloads it first if needed). Returns the model or None."""
    global _llm, _failed
    if _llm is not None:
        return _llm
    if _failed:
        return None
    with _load_lock:
        if _llm is not None:
            return _llm
        try:
            from llama_cpp import Llama
        except Exception as e:
            _failed = f"llama-cpp-python is not installed ({e}). Run: pip install -r requirements.txt"
            log.error(_failed)
            return None
        try:
            if not os.path.exists(model_path()):
                _download()
            _llm = Llama(
                model_path=model_path(),
                n_ctx=N_CTX,
                n_threads=N_THREADS,
                n_batch=512,
                n_threads_batch=N_THREADS,
                use_mmap=True,      # the OS can page the file in and out
                use_mlock=False,
                verbose=False,
            )
            try:   # keeps the processed prompt in RAM: repeated prefixes are not re-read (faster replies)
                from llama_cpp import LlamaRAMCache
                _llm.set_cache(LlamaRAMCache(capacity_bytes=512 * 1024 * 1024))
            except Exception:
                pass
            log.info("Local model ready: %s (ctx=%d, threads=%d)", MODEL_FILE, N_CTX, N_THREADS)
        except Exception as e:
            _failed = f"could not load local model: {e}"
            log.error(_failed, exc_info=True)
            return None
    return _llm


def preload():
    """Start loading in the background so the first chat message isn't slow."""
    threading.Thread(target=load, daemon=True, name="local-model-preload").start()


def _normalize(messages):
    """Gemma's chat template needs strictly alternating user/assistant turns (after the system prompt).
    Merge consecutive same-role messages and drop a leading assistant turn so history never breaks it."""
    system = [m for m in messages if m.get("role") == "system"]
    out = []
    for m in messages:
        role, content = m.get("role"), (m.get("content") or "").strip()
        if role == "system" or not content:
            continue
        if not out and role == "assistant":
            continue
        if out and out[-1]["role"] == role:
            out[-1] = {"role": role, "content": out[-1]["content"] + "\n" + content}
        else:
            out.append({"role": role, "content": content})
    return system[:1] + out


def ask_local(messages, temperature=None):
    """Same contract as chat.ask_groq: returns (answer or None, notes)."""
    messages = _normalize(messages)
    llm = load()
    if llm is None:
        return None, [_failed or "local model not loaded yet (still downloading?)"]
    if not _run_lock.acquire(timeout=QUEUE_WAIT):
        return None, ["local model busy"]
    try:
        for attempt in range(2):
            try:
                out = llm.create_chat_completion(
                    messages=messages,
                    max_tokens=MAX_TOKENS,
                    temperature=temperature or TEMPERATURE,
                    top_p=0.9,
                    top_k=40,
                    min_p=0.05,
                    repeat_penalty=1.08,
                )
                text = (out["choices"][0]["message"].get("content") or "").strip()
                if text:
                    return text, [f"{MODEL_FILE}: OK"]
                return None, [f"{MODEL_FILE}: empty reply"]
            except Exception as e:
                log.warning("local generation failed: %s", e)
                if attempt == 0 and len(messages) > 2:
                    # most likely the prompt was longer than the context: keep system + latest message only
                    messages = [messages[0], messages[-1]]
                    continue
                return None, [f"{MODEL_FILE}: error ({e})"]
    finally:
        _run_lock.release()
    return None, []
