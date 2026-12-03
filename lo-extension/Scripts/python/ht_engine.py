# -*- coding: utf-8 -*-
"""
Hover Translate · LibreOffice 扩展 —— 翻译引擎

复用浏览器扩展 hover-translate/background.js 的翻译能力与接口，引擎优先级一致：
  1. 智谱 GLM-4-Flash（OpenAI 兼容协议，免费、国内直连、质量最好，需 API Key）
  2. MyMemory（免 Key，国内可直连，长句偏生硬）
  3. Google gtx（免 Key，国内基本连不通，首次失败后本次会话内不再重试）

本模块只依赖 Python 标准库，不 import uno，因此可以直接用 LibreOffice 自带的
python.exe 单独运行自检：

    "C:\\Program Files\\LibreOffice\\program\\python.exe" ht_engine.py selftest

可选：通过环境变量 HOVER_TRANSLATE_CONFIG 指定设置文件位置。
"""

import json
import os
import re
import ssl
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

# 与浏览器扩展保持一致的默认设置
DEFAULTS = {
    # 目标语言
    "targetLang": "zh-CN",
    # 译文显示方式：bilingual 原文下方追加译文 / replace 覆盖原文
    "displayMode": "bilingual",
    # 单次最多翻译多少字符，超出截断（避免接口报错）
    "maxChars": 4000,
    # 智谱开放平台 API Key（glm-4-flash 免费）。默认留空，未填则用免 Key 引擎
    "zhipuApiKey": "",
    # 引擎策略：auto 自动选择 / glm 仅智谱 / free 仅免 Key
    "engineMode": "auto",
    # 选区变化后自动翻译（划词即译）
    "autoTranslate": False,
    # 流式输出：auto 默认流式 / on 总是 / off 从不
    "streamOutput": "auto",
    # 模型名，接口下线该别名时可换成 glm-4-flash-250414
    "glmModel": "glm-4-flash",
    # 端点覆盖（留空用官方地址），便于换代理或私有部署
    "glmEndpoint": "",
}

# 目标语言显示名
LANG_NAME = {
    "zh-CN": "简体中文",
    "zh-TW": "繁体中文",
    "en": "English",
    "ja": "日语",
    "ko": "韩语",
    "ru": "俄语",
    "fr": "法语",
    "de": "德语",
    "es": "西班牙语",
}

# 设置对话框里的语言下拉项：(语言代码, 显示名)
LANG_CHOICES = [
    ("zh-CN", "简体中文"),
    ("zh-TW", "繁體中文"),
    ("en", "English"),
    ("ja", "日语"),
    ("ko", "韩语"),
    ("ru", "俄语"),
    ("fr", "法语"),
    ("de", "德语"),
    ("es", "西班牙语"),
]

GLM_ENDPOINT = "https://open.bigmodel.cn/api/paas/v4/chat/completions"
GLM_MODEL = "glm-4-flash"

# 极短文本走流式握手不划算，与浏览器扩展一致
STREAM_MIN_CHARS = 12
# MyMemory 匿名额度单次请求上限约 500 字符
MM_CHUNK = 480
# 译文缓存条数
CACHE_LIMIT = 800

_CACHE = {}          # key -> 译文
_CACHE_ORDER = []    # 简单 FIFO 淘汰
_INFLIGHT = {}       # key -> _Job，同一文本并发请求去重
_LOCK = threading.RLock()

# 引擎状态：谷歌是否可用（首次失败后不再试）、智谱 Key 是否被判定无效
_STATE = {"googleOK": None, "glmBadKey": False}


class HtError(Exception):
    """翻译错误。fatal=True 表示 Key 本身无效（401/403），后续不再重试。"""

    def __init__(self, message, fatal=False):
        Exception.__init__(self, message)
        self.fatal = fatal


class _Job(object):
    """一次进行中的翻译任务，供并发调用方复用同一结果。"""

    def __init__(self):
        self.event = threading.Event()
        self.result = None
        self.error = None


# ---------------------------------------------------------------------------
# 设置读写
# ---------------------------------------------------------------------------

def load_settings(path):
    """读取 JSON 设置文件，缺失或损坏时用默认值补齐。"""
    settings = dict(DEFAULTS)
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            for key in DEFAULTS:
                if key in data:
                    settings[key] = data[key]
    except Exception:
        pass
    return settings


def save_settings(path, settings):
    """保存设置到 JSON 文件（先写临时文件再替换，避免写坏）。"""
    try:
        folder = os.path.dirname(path)
        if folder and not os.path.isdir(folder):
            os.makedirs(folder)
        payload = dict((key, settings.get(key, DEFAULTS[key])) for key in DEFAULTS)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
        return True
    except Exception:
        return False


def reset_engine_state():
    """重置引擎状态（用户更新 Key 后调用，解除 401/403 锁定）。"""
    _STATE["glmBadKey"] = False
    _STATE["googleOK"] = None


def should_stream(text, mode):
    """判断这段文本是否走流式输出。"""
    if mode in ("off", False):
        return False
    if mode in ("on", True):
        return True
    return len(str(text or "")) >= STREAM_MIN_CHARS


# ---------------------------------------------------------------------------
# 通用工具
# ---------------------------------------------------------------------------

def _ssl_context():
    """返回默认 SSL 上下文（Windows 下自动使用系统根证书）。"""
    return ssl.create_default_context()


def _lang_name(tl):
    """目标语言的显示名，用于提示词。"""
    return LANG_NAME.get(tl, tl)


_PROMPT_CACHE = {}


def _system_prompt(tl):
    """生成翻译提示词，同一目标语言只拼一次。"""
    if tl in _PROMPT_CACHE:
        return _PROMPT_CACHE[tl]
    name = _lang_name(tl)
    prompt = (
        "你是专业的文档翻译引擎。把用户给出的文本翻译成" + name + "。\n"
        "硬性要求：\n"
        "1. 只输出译文本身，不要任何解释、前缀、引号或“译文：”之类字样；\n"
        "2. 保留原文中的专有名词、代码、链接、数字与变量名原样；\n"
        "3. 如果原文已经是" + name + "，原样输出，不要改写；\n"
        "4. 译文要符合目标语言的表达习惯，通顺自然，不要逐词硬译。"
    )
    _PROMPT_CACHE[tl] = prompt
    return prompt


def clean_model_output(text):
    """清理模型偶尔加上的代码围栏、前缀和包裹引号。"""
    t = str(text or "").strip()
    t = re.sub(r"^```[a-zA-Z]*\n?", "", t)
    t = re.sub(r"\n?```$", "", t).strip()
    t = re.sub(r"^(译文|翻译|Translation)\s*[:：]\s*", "", t, flags=re.I).strip()
    if len(t) > 1 and t[0] in "\"“‘'" and t[-1] in "\"”’'":
        t = t[1:-1].strip()
    return t


def _decode_body(data):
    """把响应字节解码成字符串（优先 UTF-8）。"""
    try:
        return data.decode("utf-8")
    except Exception:
        return data.decode("latin-1", "replace")


def _http_error_message(resp, prefix):
    """把 HTTPError 的响应体整理成可读错误信息。"""
    try:
        body = _decode_body(resp.read())
        data = json.loads(body)
        err = data.get("error") if isinstance(data, dict) else None
        if isinstance(err, dict):
            detail = err.get("message") or str(err.get("code") or "")
            if detail:
                return prefix + " " + str(resp.code) + " " + detail
        if body.strip():
            return prefix + " " + str(resp.code) + " " + body.strip()[:160]
    except Exception:
        pass
    return prefix + " " + str(resp.code)


# ---------------------------------------------------------------------------
# 智谱 GLM-4-Flash（首选引擎）
# ---------------------------------------------------------------------------

def glm_translate(text, tl, api_key, timeout=15, stream=False, on_delta=None, settings=None):
    """调用智谱 GLM-4-Flash 翻译。

    stream=True 时按 SSE 增量解析，每个分片回调 on_delta(累计译文)；
    最终返回 {"text": 完整译文, "detected": ""}。
    """
    if not api_key:
        raise HtError("未配置智谱 API Key")

    settings = settings or {}
    endpoint = (settings.get("glmEndpoint") or "").strip() or GLM_ENDPOINT
    model = (settings.get("glmModel") or "").strip() or GLM_MODEL

    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": _system_prompt(tl)},
            {"role": "user", "content": text},
        ],
        # 翻译不需要发散，尽量确定性
        "temperature": 0.2,
        "top_p": 0.7,
        # 译文长度一般不超过原文 2 倍
        "max_tokens": min(4096, max(256, len(text) * 3)),
        "stream": bool(stream),
    }
    req = urllib.request.Request(
        endpoint,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": "Bearer " + api_key,
        },
        method="POST",
    )

    try:
        resp = urllib.request.urlopen(req, timeout=timeout, context=_ssl_context())
    except urllib.error.HTTPError as e:
        tip = ""
        if e.code in (401, 403):
            tip = "，请检查 Key 是否完整复制"
        elif e.code == 429:
            tip = "，请求过于频繁或免费额度用尽"
        elif e.code == 404:
            tip = "，模型名可能已下线"
        err = HtError(_http_error_message(e, "智谱") + tip, fatal=e.code in (401, 403))
        raise err
    except Exception as e:
        raise HtError("智谱请求失败：" + str(e))

    # ---------- 流式：逐行读 SSE ----------
    if stream:
        acc = ""
        try:
            for raw in resp:
                line = raw.decode("utf-8", "replace").strip()
                if not line or line.startswith(":"):
                    continue
                if not line.startswith("data:"):
                    continue
                chunk = line[5:].strip()
                if chunk == "[DONE]":
                    break
                try:
                    data = json.loads(chunk)
                except Exception:
                    continue  # 半包或心跳，跳过
                if isinstance(data, dict) and data.get("error"):
                    raise HtError("智谱流式错误 " + str(data["error"]))
                choices = data.get("choices") or []
                if not choices:
                    continue
                piece = (choices[0].get("delta") or {}).get("content")
                if piece:
                    acc += piece
                    if on_delta:
                        try:
                            on_delta(clean_model_output(acc))
                        except Exception:
                            pass
        except HtError:
            raise
        except Exception as e:
            raise HtError("智谱流式读取失败：" + str(e))
        finally:
            try:
                resp.close()
            except Exception:
                pass

        if not acc.strip():
            raise HtError("智谱返回空译文")
        return {"text": clean_model_output(acc), "detected": ""}

    # ---------- 非流式 ----------
    try:
        data = json.loads(_decode_body(resp.read()))
    except Exception as e:
        raise HtError("智谱返回内容无法解析：" + str(e))
    finally:
        try:
            resp.close()
        except Exception:
            pass

    choices = data.get("choices") or []
    content = (choices[0].get("message") or {}).get("content") if choices else None
    if not content or not str(content).strip():
        raise HtError("智谱返回空译文")
    return {"text": clean_model_output(content), "detected": ""}


# ---------------------------------------------------------------------------
# 谷歌免费接口（兜底，国内多数网络不通）
# ---------------------------------------------------------------------------

def google_translate(text, tl):
    """调用谷歌 gtx 免费接口翻译；国内网络通常直接超时。"""
    url = (
        "https://translate.googleapis.com/translate_a/single"
        "?client=gtx&dt=t&sl=auto&tl=" + urllib.parse.quote(tl) +
        "&q=" + urllib.parse.quote(text)
    )
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    try:
        resp = urllib.request.urlopen(req, timeout=8, context=_ssl_context())
        data = json.loads(_decode_body(resp.read()))
        resp.close()
    except urllib.error.HTTPError as e:
        raise HtError("Google " + str(e.code))
    except Exception as e:
        raise HtError("Google 请求失败：" + str(e))

    if not isinstance(data, list) or not data or not isinstance(data[0], list):
        raise HtError("Google 返回格式异常")
    out = "".join(seg[0] for seg in data[0] if isinstance(seg, list) and seg and isinstance(seg[0], str))
    if not out.strip():
        raise HtError("Google 译文为空")
    detected = data[2] if len(data) > 2 and isinstance(data[2], str) else ""
    return {"text": out, "detected": detected}


# ---------------------------------------------------------------------------
# MyMemory 免费引擎（无需 Key，长文本按句切块）
# ---------------------------------------------------------------------------

def mm_chunk_text(text):
    """按句子边界把长文本切成不超过 MM_CHUNK 的块，尽量不劈开句子。"""
    chunks = []
    cur = ""
    parts = re.split(r"(?<=[.!?。！？])\s+", text)
    for part in parts:
        if len((cur + " " + part).strip()) > MM_CHUNK:
            if cur.strip():
                chunks.append(cur.strip())
            if len(part) > MM_CHUNK:
                for i in range(0, len(part), MM_CHUNK):
                    chunks.append(part[i:i + MM_CHUNK])
                cur = ""
            else:
                cur = part
        else:
            cur = (cur + " " + part) if cur else part
    if cur.strip():
        chunks.append(cur.strip())
    return chunks


def mymemory_translate(text, tl):
    """调用 MyMemory 免 Key 接口翻译，超长文本分块后拼接。"""
    outs = []
    detected = ""
    for chunk in mm_chunk_text(text):
        url = (
            "https://api.mymemory.translated.net/get?q=" + urllib.parse.quote(chunk) +
            "&langpair=Autodetect|" + urllib.parse.quote(tl) +
            "&de=hover-translate@example.com"
        )
        try:
            resp = urllib.request.urlopen(
                urllib.request.Request(url), timeout=10, context=_ssl_context()
            )
            data = json.loads(_decode_body(resp.read()))
            resp.close()
        except urllib.error.HTTPError as e:
            raise HtError("MyMemory " + str(e.code))
        except Exception as e:
            raise HtError("MyMemory 请求失败：" + str(e))

        if data.get("responseStatus") != 200:
            raise HtError("MyMemory " + str(data.get("responseDetails") or "返回异常"))
        result = data.get("responseData") or {}
        translated = result.get("translatedText") or ""
        if re.search(r"MYMEMORY WARNING", translated, re.I):
            raise HtError("MyMemory 额度受限")
        if translated.strip():
            outs.append(translated)
        if not detected and result.get("detectedLanguage"):
            detected = result.get("detectedLanguage")

    out = " ".join(outs)
    if not out.strip():
        raise HtError("MyMemory 译文为空")
    return {"text": out, "detected": detected}


# ---------------------------------------------------------------------------
# 引擎链与降级
# ---------------------------------------------------------------------------

def _engine_chain(settings, fast, stream, on_delta):
    """按优先级组装引擎链：智谱为主引擎，免 Key 引擎为兜底。"""
    key = str(settings.get("zhipuApiKey") or "").strip()
    mode = settings.get("engineMode") or "auto"

    primary = []
    if key and not _STATE["glmBadKey"]:
        timeout = 9 if fast else 20
        primary.append({
            "name": "GLM-4-Flash",
            "premium": True,
            "fn": lambda t, tl: glm_translate(t, tl, key, timeout, stream, on_delta, settings),
        })

    if mode == "glm":
        # 只用智谱；没有 Key 就直接报错，不偷偷降级
        return primary, []

    fallback = [{"name": "MyMemory", "fn": mymemory_translate}]
    # 谷歌只在没失败过时尝试一次，失败后整个会话不再拖慢速度
    if mode == "auto" and _STATE["googleOK"] is not False:
        fallback.append({"name": "Google", "fn": google_translate})
    return primary, fallback


def _translate_with_fallback(text, tl, settings, fast, stream, on_delta, on_status):
    """依次尝试引擎链，返回第一个成功的结果；全部失败时抛出汇总错误。"""
    primary, fallback = _engine_chain(settings, fast, stream, on_delta)
    errors = []

    for engine in primary:
        try:
            result = engine["fn"](text, tl)
            result["engine"] = engine["name"]
            return result
        except Exception as e:
            message = str(e)
            errors.append(engine["name"] + "：" + message)
            if getattr(e, "fatal", False):
                _STATE["glmBadKey"] = True
            if on_status:
                try:
                    on_status({"phase": "fallback", "engine": engine["name"], "error": message})
                except Exception:
                    pass

    if (settings.get("engineMode") or "auto") == "glm" and not primary:
        raise HtError("未配置智谱 API Key（当前引擎策略为「仅智谱 GLM」）")

    for engine in fallback:
        try:
            result = engine["fn"](text, tl)
            result["engine"] = engine["name"]
            if engine["name"] == "Google":
                _STATE["googleOK"] = True
            return result
        except Exception as e:
            message = str(e)
            errors.append(engine["name"] + "：" + message)
            if engine["name"] == "Google" and re.search(
                r"timed out|timeout|请求失败|Network|Connection", message, re.I
            ):
                # 网络层失败 → 本次会话内不再尝试，避免每次多等 8 秒
                _STATE["googleOK"] = False

    if not errors:
        raise HtError("没有可用的翻译引擎，请先在设置中填入智谱 API Key")
    raise HtError("翻译失败（" + "；".join(errors) + "）")


# ---------------------------------------------------------------------------
# 缓存
# ---------------------------------------------------------------------------

def _cache_get(key):
    """读取译文缓存，命中返回译文，未命中返回 None。"""
    with _LOCK:
        return _CACHE.get(key)


def _cache_set(key, value):
    """写入译文缓存，超出上限按先进先出淘汰。"""
    with _LOCK:
        if key in _CACHE:
            return
        if len(_CACHE) >= CACHE_LIMIT:
            oldest = _CACHE_ORDER.pop(0)
            _CACHE.pop(oldest, None)
        _CACHE[key] = value
        _CACHE_ORDER.append(key)


def clear_cache():
    """清空译文缓存。"""
    with _LOCK:
        _CACHE.clear()
        del _CACHE_ORDER[:]


# ---------------------------------------------------------------------------
# 对外入口
# ---------------------------------------------------------------------------

def translate(text, tl, settings=None, fast=True, stream=False, on_delta=None, on_status=None):
    """翻译入口：缓存 + 并发去重 + 引擎降级。

    返回 {"text", "engine", "detected", "cached"}；失败抛 HtError。
    """
    settings = settings or dict(DEFAULTS)
    clean = re.sub(r"\s+", " ", str(text or "")).strip()
    if not clean:
        return {"text": "", "engine": "", "detected": "", "cached": False}
    clean = clean[: int(settings.get("maxChars") or DEFAULTS["maxChars"])]

    key = tl + "::" + clean
    cached = _cache_get(key)
    if cached is not None:
        return {"text": cached, "engine": "", "detected": "", "cached": True}

    with _LOCK:
        job = _INFLIGHT.get(key)
        leader = job is None
        if leader:
            job = _Job()
            _INFLIGHT[key] = job

    if not leader:
        # 同一文本已有请求在飞：等它的结果，避免重复消耗额度
        job.event.wait(60)
        if job.error is not None:
            raise job.error
        return dict(job.result or {})

    try:
        result = _translate_with_fallback(clean, tl, settings, fast, stream, on_delta, on_status)
        _cache_set(key, result["text"])
        job.result = result
        return result
    except Exception as e:
        job.error = e
        raise
    finally:
        job.event.set()
        with _LOCK:
            _INFLIGHT.pop(key, None)


def probe(settings):
    """引擎自检：用一句短文本调用智谱，返回状态字典。"""
    key = str(settings.get("zhipuApiKey") or "").strip()
    if not key:
        return {
            "ok": False,
            "engine": "none",
            "message": "未配置智谱 API Key，当前使用免 Key 引擎（MyMemory）",
        }
    start = time.time()
    try:
        result = glm_translate("Hello, world.", "zh-CN", key, 20, False, None, settings)
        _STATE["glmBadKey"] = False
        return {
            "ok": True,
            "engine": "GLM-4-Flash",
            "ms": int((time.time() - start) * 1000),
            "sample": result.get("text", ""),
        }
    except Exception as e:
        if getattr(e, "fatal", False):
            _STATE["glmBadKey"] = True
        return {"ok": False, "engine": "GLM-4-Flash", "message": str(e)}


# ---------------------------------------------------------------------------
# 命令行自检（不依赖 UNO）
# ---------------------------------------------------------------------------

def _main(argv):
    """命令行自检：selftest / probe / translate 文本。"""
    config = os.environ.get("HOVER_TRANSLATE_CONFIG") or os.path.join(
        os.path.expanduser("~"), ".hover-translate", "settings.json"
    )
    settings = load_settings(config)

    cmd = argv[1] if len(argv) > 1 else "selftest"
    if cmd == "probe":
        print(json.dumps(probe(settings), ensure_ascii=False, indent=2))
        return 0

    text = " ".join(argv[2:]) if len(argv) > 2 else "Hello, world."
    try:
        result = translate(text, settings.get("targetLang") or "zh-CN", settings, fast=True)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except Exception as e:
        print(json.dumps({"ok": False, "error": str(e)}, ensure_ascii=False, indent=2))
        return 1


if __name__ == "__main__":
    sys.exit(_main(sys.argv))
