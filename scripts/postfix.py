#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""转写后处理（两个引擎共用）：英文专名大小写还原 + 同音/连写纠错 + 中文词表。

为什么单独一个模块：
  transcribe_sherpa.py 和 transcribe_any.py 都要用同一套规则，
  否则「sherpa 修好、whisper 不修」——换引擎就退回旧水平（见 提速改造总结报告 待办 1）。

规则来源三处，按顺序叠加：
  1. DEFAULT_FIX   代码内置（电商/支付品牌，历史沉淀）
  2. zh_fix.txt    外置中文词表，一行一条 `正则 => 替换`，可用 ZH_FIX_FILE 指到别处
  3. SHERPA_FIX    环境变量，`;;` 分隔多条，用于临时补规则

环境变量:
  SHERPA_TERMS   英文术语表（空格分隔），只还原大小写，不改拼写
  ZH_FIX_FILE    中文词表路径（默认 scripts/zh_fix.txt）
  SHERPA_FIX     临时规则，`正则=>替换;;正则=>替换`
"""
import os
import re

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPTS = os.path.dirname(os.path.abspath(__file__))

DEFAULT_TERMS = ("Codex RPA SKU Shopify DeepSeek Obsidian Agent API AI GPT Claude "
                 "PayPal Mastercard Klarna Airwallex Stripe Visa")
TERMS = (os.environ.get("SHERPA_TERMS") or DEFAULT_TERMS).split()

# 同音/连写纠错表。两个引擎都会错，这里一次性纠掉。
# 格式：正则 -> 标准写法；按顺序执行，忽略大小写。
DEFAULT_FIX = [
    # ---- Shopify：Paraformer 两个尺寸都会把 "Shopify" 听成 shop/ping + five/by/fy ----
    # 必须排在 "Shopify Payments" 之前，先把品牌名还原，后面的 payments 规则才能接上。
    # 注意：不能用 \b —— 中文是 unicode word char，"five官方" 之间没有边界，用否定前瞻。
    (r"[Ss]hop{1,2}ing\s*(?:five|fiv|fy|by)(?:\s*(?:five|fiv|fy))?(?![A-Za-z])", "Shopify"),
    (r"[Ss]hop\s*(?:y\s*|i\s*)?(?:five|fiv|fy|by)(?:\s*(?:five|fiv|fy))?(?![A-Za-z])", "Shopify"),
    (r"[Ss]ho(?:b|p)y?\s*(?:five|fiv|fy)(?:\s*(?:five|fiv|fy))?(?![A-Za-z])", "Shopify"),
    (r"(?<![A-Za-z])[Ss]hoby(?![A-Za-z])", "Shopify"),
    (r"[Ss]hopify\s*(?:five|fiv|fy|by)(?![A-Za-z])", "Shopify"),
    # 残留碎片：手ffive / 烧p five / 设vifi / shop ffive —— 这些串本身不是任何合法词，可直接归一
    (r"[Ss]?hop?\s*ffive(?![A-Za-z])", "Shopify"),
    (r"(?<![A-Za-z])ffive(?![A-Za-z])", "Shopify"),
    (r"[Ss]?(?:et|设)\s*v?i[fF]i(?![A-Za-z])", "Shopify"),
    (r"(?<![A-Za-z])vifi(?![A-Za-z])", "Shopify"),
    (r"烧[^，。！？,.!?]{0,4}?(?:five|fiv|fy|fi|p\s*five)", "Shopify"),
    (r"手\s*ffive|手\s*five", "Shopify"),
    # ---- WordPress：word price / world press / worddpress / woroodprice / word preprice ----
    # 先吃掉 "word five"（实为 "WordPress 是五颗星"），再走通用拼写归并
    (r"[Ww]or(?:l|o{1,2})?d{1,3}\s*(?:five|fiv|fy)(?![A-Za-z])", "WordPress"),
    (r"[Ww]or(?:l|o{1,2})?d{1,3}\s*p(?:r|re|ree)?(?:ess|e?s{1,2}|ice|rice|price|eprice)(?![A-Za-z])",
     "WordPress"),
    # ---- 支付品牌 ----
    # PayPal 的各种听错（拍票/配票/pappal/papal）；"PayPay" 是 whisper 的系统性错
    # 拍票 / 配票 / 配p票 / kpl / paypay / papal —— 都是 PayPal 的听错
    (r"拍\s*票|配\s*p?\s*票|[Pp]ay[Pp]ay|[Pp]ap+al|(?<![A-Za-z])kpl(?![A-Za-z])", "PayPal"),
    # Shopify Payments：whisper 写成 “制服网关”，sherpa 写成 “shop five payments”
    (r"[Ss]hopify\s*Payment(?![sS])", "Shopify Payments"),
    # 孤立的小写 payments（上下文就是 Shopify Payments）
    (r"(?<![A-Za-z])payments(?![A-Za-z])", "Payments"),
    # Shop App
    (r"[Ss]hop\s*[Aa]pp(?![a-z])", "Shop App"),
    # Mastercard
    (r"(?<![A-Za-z])[Mm]asc\w*|master\s*card", "Mastercard"),
    # Airwallex：air wallix / air o lix / air llix / air wallex
    (r"air\s*(?:o\s*)?(?:l{1,2}i?x|wa?ll?[ei]x|wall?ex)(?![A-Za-z])", "Airwallex"),
    (r"air\s*llix|Airwallex", "Airwallex"),
    # Visa：lisa/weisa/viza —— 只在后面紧跟 Mastercard 或 "支付" 时才改，避免误伤人名 Lisa
    (r"(?<![A-Za-z])[Ll]is?a(?=\s*,?\s*Mastercard)", "Visa"),
    (r"(?<![A-Za-z])[Vv]i[sz]a(?![A-Za-z])", "Visa"),
    # Klarna：clan娜 / clana / klana
    (r"[Cc]lan\s*娜|[Cc]lan[ae]|[Kk]lan[ae]|klarna", "Klarna"),
    (r"(?<![A-Za-z])Lex(?=\u7684\u6536\u5355)", "Airwallex"),
    # 库存证明
    (r"\u987e\u5b58\u8bc1\u660e|\u5e93\u5b58\u8bc1\u660e", "\u5e93\u5b58\u8bc1\u660e"),
]
FIX = list(DEFAULT_FIX)
if os.environ.get("SHERPA_FIX"):
    for pair in os.environ["SHERPA_FIX"].split(";;"):
        if "=>" in pair:
            a, b = pair.split("=>", 1)
            FIX.append((a.strip(), b.strip()))


# ---- 外置中文词表：一行一条 `正则 => 替换`，# 开头是注释 ----
def load_zh_fix(path=None):
    path = path or os.environ.get("ZH_FIX_FILE") or os.path.join(SCRIPTS, "zh_fix.txt")
    pairs = []
    if not os.path.exists(path):
        return pairs
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=>" not in line:
                continue
            a, b = line.split("=>", 1)
            a, b = a.strip(), b.strip()
            if a:
                pairs.append((a, b))
    return pairs


FIX = list(DEFAULT_FIX) + load_zh_fix()
if os.environ.get("SHERPA_FIX"):
    for pair in os.environ["SHERPA_FIX"].split(";;"):
        if "=>" in pair:
            a, b = pair.split("=>", 1)
            FIX.append((a.strip(), b.strip()))


def merge_split_letters(text):
    """Paraformer 会把缩写拆成单字母：s k u -> sku。

    不能用 \b：中文在 Python 正则里算 word char，\bs\b 在 "设置s k u价格" 里根本不匹配。
    用 ASCII 前后视断言才正确。
    """
    return re.sub(r"(?<![A-Za-z])(?:[A-Za-z] ){1,5}[A-Za-z](?![A-Za-z])",
                  lambda m: m.group(0).replace(" ", ""), text)


def fix_terms(text):
    """英文专名还原标准大写；长词优先，避免 AI 抢走 AIAgent 的前两个字母。"""
    for t in sorted(TERMS, key=len, reverse=True):
        text = re.sub(rf"(?<![A-Za-z]){re.escape(t)}(?![A-Za-z])", t, text, flags=re.I)
    return text


def fix_aliases(text):
    """同音/连写纠错：拍票->PayPal、shop five payments->Shopify Payments 等。"""
    for pat, repl in FIX:
        try:
            text = re.sub(pat, repl, text)
        except re.error:
            continue
    return text


def polish_text(text):
    """不含标点的后处理（whisper 侧用；sherpa 侧再叠一层标点还原）。"""
    return fix_terms(fix_aliases(merge_split_letters(text))).strip()
