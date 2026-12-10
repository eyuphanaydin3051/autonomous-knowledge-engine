"""Deterministic LaTeX/Markdown -> readable Unicode formatter for Telegram messages.

Converts raw LaTeX equations (`$...$`, `$$...$$`, `\\begin{bmatrix}`, `\\frac`,
subscripts/superscripts, Greek letters, operators) and `file:///` Markdown links
into clean, immediately readable plain-text + Unicode for Telegram.
"""

from __future__ import annotations

import re
from typing import Dict, List

_SUB_MAP = str.maketrans(
    "0123456789+-=()aeijkmnoprstuvx",
    "₀₁₂₃₄₅₆₇₈₉₊₋₌₍₎ₐₑᵢⱼₖₘₙₒₚᵣₛₜᵤᵥₓ",
)
_SUP_MAP = str.maketrans(
    "0123456789+-=()in",
    "⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻⁼⁽⁾ⁱⁿ",
)

_LATEX_SYMBOLS: Dict[str, str] = {
    r"\implies": "⇒",
    r"\Rightarrow": "⇒",
    r"\rightarrow": "→",
    r"\to": "→",
    r"\leftarrow": "←",
    r"\leftrightarrow": "↔",
    r"\iff": "⇔",
    r"\approx": "≈",
    r"\sim": "~",
    r"\simeq": "≃",
    r"\equiv": "≡",
    r"\neq": "≠",
    r"\ne": "≠",
    r"\leq": "≤",
    r"\le": "≤",
    r"\geq": "≥",
    r"\ge": "≥",
    r"\pm": "±",
    r"\mp": "∓",
    r"\times": "×",
    r"\cdot": "·",
    r"\div": "÷",
    r"\sum": "∑",
    r"\prod": "∏",
    r"\int": "∫",
    r"\partial": "∂",
    r"\nabla": "∇",
    r"\infty": "∞",
    r"\dots": "…",
    r"\ldots": "…",
    r"\cdots": "⋯",
    r"\forall": "∀",
    r"\exists": "∃",
    r"\in": "∈",
    r"\notin": "∉",
    r"\subset": "⊂",
    r"\cup": "∪",
    r"\cap": "∩",
    r"\degree": "°",
    r"\circ": "°",
    r"\alpha": "α",
    r"\beta": "β",
    r"\gamma": "γ",
    r"\delta": "δ",
    r"\epsilon": "ε",
    r"\varepsilon": "ε",
    r"\zeta": "ζ",
    r"\eta": "η",
    r"\theta": "θ",
    r"\kappa": "κ",
    r"\lambda": "λ",
    r"\mu": "μ",
    r"\nu": "ν",
    r"\xi": "ξ",
    r"\pi": "π",
    r"\rho": "ρ",
    r"\sigma": "σ",
    r"\tau": "τ",
    r"\phi": "φ",
    r"\varphi": "φ",
    r"\chi": "χ",
    r"\psi": "ψ",
    r"\omega": "ω",
    r"\Gamma": "Γ",
    r"\Delta": "Δ",
    r"\Theta": "Θ",
    r"\Lambda": "Λ",
    r"\Pi": "Π",
    r"\Sigma": "Σ",
    r"\Phi": "Φ",
    r"\Psi": "Ψ",
    r"\Omega": "Ω",
}

_SYMBOL_RE = re.compile(
    "|".join(re.escape(k) for k in sorted(_LATEX_SYMBOLS.keys(), key=len, reverse=True))
    + r"(?![A-Za-z])"
)


def _to_sub(s: str) -> str:
    clean = s.strip()
    if all(ch in "0123456789+-=()aeijkmnoprstuvx" for ch in clean):
        return clean.translate(_SUB_MAP)
    return f"_{clean}"


def _to_sup(s: str) -> str:
    clean = s.strip()
    if all(ch in "0123456789+-=()in" for ch in clean):
        return clean.translate(_SUP_MAP)
    return f"^({clean})" if len(clean) > 1 else f"^{clean}"


def _format_matrix(match: re.Match[str]) -> str:
    env = match.group(1)
    body = match.group(2).strip()
    left_b, right_b = ("[", "]")
    if env.startswith("p"):
        left_b, right_b = ("(", ")")
    elif env.startswith("B"):
        left_b, right_b = ("{", "}")
    elif env.startswith("v"):
        left_b, right_b = ("|", "|")

    raw_rows = [r.strip() for r in re.split(r"\\\\", body) if r.strip()]
    grid: List[List[str]] = []
    for rr in raw_rows:
        cells = [_clean_math_expr(c.strip()) for c in rr.split("&")]
        grid.append(cells)

    if not grid:
        return ""
    max_cols = max(len(r) for r in grid)
    col_widths = [0] * max_cols
    for r in grid:
        for idx, val in enumerate(r):
            col_widths[idx] = max(col_widths[idx], len(val))

    lines: List[str] = []
    for r in grid:
        padded = [
            (r[i] if i < len(r) else "").rjust(col_widths[i])
            for i in range(max_cols)
        ]
        lines.append(f"{left_b} {'  '.join(padded)} {right_b}")
    return "\n" + "\n".join(lines) + "\n"


def _replace_frac(expr: str) -> str:
    # Handle simple nested-free \frac{num}{den} iteratively
    pattern = re.compile(r"\\(?:d|t)?frac\s*\{([^{}]+)\}\s*\{([^{}]+)\}")
    for _ in range(5):
        new_expr = pattern.sub(r"(\1)/(\2)", expr)
        if new_expr == expr:
            break
        expr = new_expr
    return expr


def _replace_sqrt(expr: str) -> str:
    expr = re.sub(r"\\sqrt\s*\{([^{}]+)\}", r"√(\1)", expr)
    return expr


def _clean_math_expr(expr: str) -> str:
    s = expr.strip()
    # Replace matrix environments first
    s = re.sub(
        r"\\begin\{(bmatrix|pmatrix|Bmatrix|vmatrix|matrix)\}(.*?)\\end\{\1\}",
        _format_matrix,
        s,
        flags=re.DOTALL,
    )
    # Strip \left, \right, \text{...}, \mathrm{...}, \mathbf{...}
    s = re.sub(r"\\(?:left|right)\b", "", s)
    s = re.sub(r"\\(?:text|mathrm|mathbf|mathit|operatorname)\s*\{([^{}]*)\}", r"\1", s)
    # Escaped braces \{ and \}
    s = s.replace(r"\{", "{").replace(r"\}", "}")
    # Spacing macros
    s = re.sub(r"\\(?:qquad|quad|,|;|!|:|\s)", " ", s)
    # Fractions & roots
    s = _replace_frac(s)
    s = _replace_sqrt(s)
    # Symbols & Greek letters
    s = _SYMBOL_RE.sub(lambda m: _LATEX_SYMBOLS[m.group(0)], s)
    # Subscripts & superscripts: _{...}, _x, ^{...}, ^x
    s = re.sub(r"_\{([^{}]+)\}", lambda m: _to_sub(m.group(1)), s)
    s = re.sub(r"_([A-Za-z0-9])", lambda m: _to_sub(m.group(1)), s)
    s = re.sub(r"\^\{([^{}]+)\}", lambda m: _to_sup(m.group(1)), s)
    s = re.sub(r"\^([0-9in])", lambda m: _to_sup(m.group(1)), s)
    # Collapse excessive spaces on each line (preserve matrix newlines)
    lines = [re.sub(r"[ \t]{2,}", " ", ln).strip() if not ln.lstrip().startswith(("[", "(", "{", "|")) else ln.rstrip() for ln in s.splitlines()]
    return "\n".join(lines).strip()


def format_for_telegram(text: str) -> str:
    """Convert Markdown + LaTeX into clean, readable Unicode plain text for Telegram."""
    if not text:
        return ""
    s = str(text)

    # 1. Strip local file:/// Markdown links -> keep clean label only
    s = re.sub(r"\[([^\]]+)\]\(file:///[^)]+\)", r"\1", s)

    # 2. Convert display math blocks $$ ... $$ and \[ ... \]
    s = re.sub(
        r"\$\$(.*?)\$\$",
        lambda m: "\n" + _clean_math_expr(m.group(1)) + "\n",
        s,
        flags=re.DOTALL,
    )
    s = re.sub(
        r"\\\[(.*?)\\\]",
        lambda m: "\n" + _clean_math_expr(m.group(1)) + "\n",
        s,
        flags=re.DOTALL,
    )

    # 3. Convert inline math $ ... $ and \( ... \)
    s = re.sub(
        r"(?<!\$)\$(?!\$)([^$\r\n]+?)(?<!\$)\$(?!\$)",
        lambda m: _clean_math_expr(m.group(1)),
        s,
    )
    s = re.sub(
        r"\\\((.*?)\\\)",
        lambda m: _clean_math_expr(m.group(1)),
        s,
        flags=re.DOTALL,
    )

    # 4. Clean Markdown headings, bold/italic markers, and backticks
    s = re.sub(r"(?m)^#{1,3}\s+(.+)$", r"📌 \1", s)
    s = re.sub(r"(?m)^#{4,6}\s+(.+)$", r"▸ \1", s)
    s = re.sub(r"\*\*([^*]+)\*\*", r"\1", s)
    s = re.sub(r"(?<!\w)\*([^*\n]+)\*(?!\w)", r"\1", s)
    s = s.replace("`", "")

    # 5. Clean up excessive blank lines
    s = re.sub(r"\n{3,}", "\n\n", s)
    return s.strip()
