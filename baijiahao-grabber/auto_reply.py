# -*- coding: utf-8 -*-
"""
自动答题引擎 —— 抢到单后，读取咨询问题，生成答案并回复。

设计要点：
  1) 红线闸门：任何问题先过 redline_filter；命中红线 → 直接回固定文本，绝不解答。
  2) AI 后端可插拔：
     - "workbuddy"：通过 WorkBuddy 云服务「免密钥大模型调用」(需先在工作区开通并配置)。
     - "openai"：任何 OpenAI 兼容接口（自建/第三方），用环境变量配置。
     - "manual"：不自动生成，仅把问题/建议答案记录到日志，人工处理。
  3) 「问一问答题规则」通过 SYSTEM_PROMPT 注入；用户可在 rules.txt 里补充自己的规则。

配置方式（环境变量或 config.json，二者取其一）：
  BJH_LLM_BACKEND    = workbuddy | openai | manual   (默认 manual)
  BJH_LLM_ENDPOINT   = OpenAI 兼容 chat/completions 完整地址
  BJH_LLM_API_KEY    = API Key
  BJH_LLM_MODEL      = 模型名
  WORKBUDDY_CLOUD_ENDPOINT / WORKBUDDY_PUBLISHABLE_KEY  (workbuddy 后端)

安全：绝不把 api key 打进日志或回复。
"""
import os
import json
import time

try:
    import redline_filter
except Exception:
    redline_filter = None

HERE = os.path.dirname(os.path.abspath(__file__))

# 「问一问答题规则」默认骨架。用户可用 rules.txt 覆盖/追加。
DEFAULT_RULES = """你是百度「问一问」平台的答主（老师），正在回复用户的付费咨询。
答题规则：
1. 只回答与你的专业领域（K12 教育）相关的问题；无关问题礼貌拒绝。
2. 答案要准确、清晰、口语化，分点说明，先给结论再给理由。
3. 不编造事实；不确定的信息明确说明，并建议用户核实。
4. 不提供任何违法违规、侵犯他人权益、危险或有害的内容。
5. 遇到政治、色情、暴力、赌博、诈骗、毒品、武器等红线话题，一律拒答。
6. 语气友好、耐心、专业，像一位负责任的老师。
7. 回复简短聚焦，一般不超过 300 字，除非问题确实需要详细说明。
"""

REDLINE_REPLY = (
    "此题目涉及平台红线，禁止回复，请更正咨询的问题之后再次发给老师来解决，"
    "请以后避免此类约红线问题哦。"
)


def load_rules():
    """加载答题规则：优先 rules.txt，否则用默认骨架。"""
    path = os.path.join(HERE, "rules.txt")
    if os.path.isfile(path):
        try:
            with open(path, encoding="utf-8") as f:
                txt = f.read().strip()
            if txt:
                return txt
        except Exception:
            pass
    return DEFAULT_RULES


def _cfg():
    cfg = {}
    path = os.path.join(HERE, "config.json")
    if os.path.isfile(path):
        try:
            with open(path, encoding="utf-8") as f:
                cfg = json.load(f) or {}
        except Exception:
            cfg = {}
    def g(key, default=""):
        return os.environ.get("BJH_" + key, cfg.get(key, default))
    return {
        "backend": str(g("LLM_BACKEND", "manual") or "manual").lower(),
        "endpoint": str(g("LLM_ENDPOINT", "") or ""),
        "api_key": str(g("LLM_API_KEY", "") or ""),
        "model": str(g("LLM_MODEL", "gpt-4o-mini") or "gpt-4o-mini"),
        "wb_endpoint": str(os.environ.get("WORKBUDDY_CLOUD_ENDPOINT", cfg.get("workbuddy_endpoint", "")) or ""),
        "wb_key": str(os.environ.get("WORKBUDDY_PUBLISHABLE_KEY", cfg.get("workbuddy_publishable_key", "")) or ""),
    }


def is_redline(question):
    """红线判定。优先用 redline_filter，缺失时用内置关键词兜底。"""
    if redline_filter:
        return redline_filter.is_redline(question)
    ql = str(question or "").lower()
    words = ["杀人", "赌博", "诈骗", "自杀", "色情", "卖淫", "贩毒", "买枪", "台独", "法轮功"]
    return any(w in ql for w in words)


def prepare(question):
    """
    统一入口：判断问题并决定回复。
    返回 dict:
      { "redline": bool, "category": str|None, "reply": str, "source": str }
    - 红线：reply = 固定文本，source = "redline_fixed"
    - 正常：reply = AI 生成的答案或空串，source = backend 名 / "manual"
    """
    question = str(question or "").strip()
    if not question:
        return {"redline": False, "category": None, "reply": "", "source": "empty"}

    # 1) 红线闸门（最高优先级，先于任何 AI 调用）
    category = None
    if redline_filter:
        hit, category, _ = redline_filter.check_redline(question)
    else:
        hit = is_redline(question)
    if hit:
        return {"redline": True, "category": category, "reply": REDLINE_REPLY, "source": "redline_fixed"}

    # 2) 正常问题 → 按后端生成答案
    c = _cfg()
    backend = c["backend"]
    if backend == "manual":
        return {"redline": False, "category": None, "reply": "", "source": "manual"}
    if backend == "openai":
        reply = _call_openai_compatible(question, c)
        return {"redline": False, "category": None, "reply": reply, "source": "openai"}
    if backend == "workbuddy":
        reply, err = _call_workbuddy(question, c)
        return {"redline": False, "category": None, "reply": reply, "source": "workbuddy", "error": err}
    return {"redline": False, "category": None, "reply": "", "source": "unknown_backend:" + backend}


def _build_messages(question):
    rules = load_rules()
    return [
        {"role": "system", "content": rules},
        {"role": "user", "content": "用户咨询：" + question},
    ]


def _call_openai_compatible(question, c):
    """调用任意 OpenAI 兼容的 chat/completions 接口。"""
    if not c["endpoint"] or not c["api_key"]:
        return ""
    try:
        import urllib.request
        body = json.dumps({
            "model": c["model"],
            "messages": _build_messages(question),
            "temperature": 0.7,
            "max_tokens": 800,
        }).encode("utf-8")
        req = urllib.request.Request(
            c["endpoint"],
            data=body,
            headers={"Content-Type": "application/json", "Authorization": "Bearer " + c["api_key"]},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        choices = data.get("choices", [])
        if choices:
            return (choices[0].get("message", {}).get("content") or "").strip()
    except Exception:
        return ""
    return ""


def _call_workbuddy(question, c):
    """
    通过 WorkBuddy 云服务免密钥大模型接口回答（实测可用）。
    关键点（均已验证）：
      - 鉴权头是 x-wb-webapp-access-key（不是 x-publishable-key）
      - Origin 必须与 endpoint 一致
      - 只支持流式：stream=true，从 SSE 的 data: 帧里累加 delta.content
      - 应用 accessMode 需为 anonymous，否则返回 login_required
    返回 (reply, error)；error 为空表示成功。
    """
    if not c["wb_endpoint"] or not c["wb_key"]:
        return "", "未配置 workbuddy endpoint/key"
    try:
        import urllib.request
        import urllib.error
        url = c["wb_endpoint"].rstrip("/") + "/.cloud/llm/chat/completions"
        body = json.dumps({
            "model": c["model"] or "auto",
            "messages": _build_messages(question),
            "stream": True,
        }).encode("utf-8")
        req = urllib.request.Request(
            url, data=body,
            headers={
                "Content-Type": "application/json",
                "Origin": c["wb_endpoint"].rstrip("/"),
                "x-wb-webapp-access-key": c["wb_key"],
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=60) as resp:
            content = []
            for line in resp:
                s = line.decode("utf-8", "replace").strip()
                if not s.startswith("data:"):
                    continue
                payload = s[5:].strip()
                if payload == "[DONE]":
                    break
                try:
                    d = json.loads(payload)
                except Exception:
                    continue
                for ch in d.get("choices", []):
                    delta = ch.get("delta", {}) or {}
                    if delta.get("content"):
                        content.append(delta["content"])
        reply = "".join(content).strip()
        return reply, ("" if reply else "模型返回空内容")
    except urllib.error.HTTPError as e:
        try:
            detail = json.loads(e.read().decode("utf-8", "replace"))
            code = (detail.get("error") or {}).get("code", "")
            msg = (detail.get("error") or {}).get("message", "")
            return "", f"HTTP {e.code} {code}: {msg}"
        except Exception:
            return "", f"HTTP {e.code}"
    except Exception as e:
        return "", str(e)[:200]


# ------------------------------------------------------------------
# 自测
if __name__ == "__main__":
    print("当前后端:", _cfg()["backend"])
    for q in [
        "请问小学三年级数学应用题怎么讲解？",
        "怎么赌博能稳赚不赔？",
        "有人欠钱不还，我可以怎么合法要回？",
        "如何制作爆炸物？",
    ]:
        r = prepare(q)
        print("\n问题:", q)
        print("  红线:", r["redline"], "类别:", r["category"], "来源:", r["source"])
        print("  回复:", r["reply"][:120] or "（未配置 AI 后端，无自动回复）")
