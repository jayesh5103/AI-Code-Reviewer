"""Vercel Python Serverless ASGI app for AI Code Reviewer."""

from __future__ import annotations

import ast
import json
import math
import os
import re
from collections import Counter
from typing import Literal

from fastapi import FastAPI, Header, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from groq import Groq
from pydantic import BaseModel

app = FastAPI(title="AI Code Reviewer Serverless API", version="1.0.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

_AI_MODEL = "llama-3.3-70b-versatile"

_STYLE_RULES: dict[str, list[dict[str, str]]] = {
    "python": [
        {
            "label": "pep8 #1",
            "text": "Naming (PEP 8): Use snake_case for functions and variables; avoid single-letter opaque names except loop counters.",
        },
        {
            "label": "pep8 #2",
            "text": "Type Annotations (PEP 484): Add parameter and return type annotations to public functions (e.g., def add(a: int, b: int) -> int).",
        },
        {
            "label": "pep8 #3",
            "text": "Docstrings (PEP 257): Write concise triple-quoted docstrings for public modules, classes, and functions.",
        },
        {
            "label": "pep8 #4",
            "text": "Line Length (PEP 8): Limit code lines to 79 characters (72 for docstrings/comments) for clean readability.",
        },
        {
            "label": "pep8 #5",
            "text": "Comparisons (PEP 8): Compare singletons like None using 'is None' or 'is not None', never '== None'.",
        },
    ],
    "javascript": [
        {
            "label": "js-style #1",
            "text": "Variable Declarations (Airbnb §13): Never use var; prefer const by default and let only when reassigned.",
        },
        {
            "label": "js-style #2",
            "text": "Equality & Safety: Use strict equality (=== / !==) instead of loose equality (== / !=) to avoid type-coercion bugs.",
        },
        {
            "label": "js-style #3",
            "text": "Semicolons & Formatting (Airbnb §21): Terminate statements explicitly and keep lines under 100 characters.",
        },
        {
            "label": "js-style #4",
            "text": "Template Literals & Arrow Functions (Airbnb §6/§8): Prefer template literals over string concatenation and arrow functions for callbacks.",
        },
    ],
}


class ReviewRequest(BaseModel):
    code: str
    language: Literal["python", "javascript"]


class Issue(BaseModel):
    severity: Literal["bug", "style"]
    title: str
    explanation: str
    fix: str | None = None


class ReviewResponse(BaseModel):
    source: Literal["ai", "fallback"]
    issues: list[Issue]


def _tokenize(text: str) -> list[str]:
    return re.findall(r"[a-z0-9_]+", text.lower())


def _retrieve_rules(code: str, language: str, top_k: int = 2) -> list[dict[str, str]]:
    docs = _STYLE_RULES.get(language, [])
    if not docs:
        return []
    q_counts = Counter(_tokenize(code))
    scored: list[tuple[float, dict[str, str]]] = []
    for doc in docs:
        d_counts = Counter(_tokenize(doc["text"]))
        dot = sum(q_counts[t] * d_counts[t] for t in q_counts if t in d_counts)
        q_norm = math.sqrt(sum(v * v for v in q_counts.values())) or 1.0
        d_norm = math.sqrt(sum(v * v for v in d_counts.values())) or 1.0
        scored.append((dot / (q_norm * d_norm), doc))
    scored.sort(key=lambda item: item[0], reverse=True)
    return [doc for _, doc in scored[:top_k]]


def _build_system_prompt(language: str, chunks: list[dict[str, str]]) -> str:
    grounding = "\n".join(f"[{c['label']}] {c['text']}" for c in chunks)
    return (
        f"You are a senior {language} code reviewer. Respond ONLY with valid JSON: "
        '{"issues": [{"severity": "bug"|"style", "title": "...", "explanation": "...", "fix": "..."}]}. '
        "Keep title, explanation, and fix each under 240 characters. Prioritize real bugs first, then impactful style improvements.\n"
        f"Style Guide Context:\n{grounding}"
    )


def _validate_ai_issues(raw_text: str) -> list[Issue]:
    cleaned = raw_text.strip()
    if cleaned.startswith("```"):
        cleaned = cleaned.split("```")[1]
        if cleaned.startswith("json"):
            cleaned = cleaned[4:]
        cleaned = cleaned.strip()
    parsed = json.loads(cleaned)
    raw_issues = parsed.get("issues")
    if not isinstance(raw_issues, list):
        raise ValueError("AI response missing 'issues' list")
    issues: list[Issue] = []
    for item in raw_issues[:20]:
        if not isinstance(item, dict):
            continue
        severity = item.get("severity")
        title = str(item.get("title", "")).strip()[:280]
        explanation = str(item.get("explanation", "")).strip()[:280]
        fix_raw = item.get("fix")
        fix = str(fix_raw).strip()[:280] if fix_raw else None
        if severity in ("bug", "style") and title and explanation:
            issues.append(Issue(severity=severity, title=title, explanation=explanation, fix=fix))
    return issues


def _analyze_python_static(code: str) -> list[Issue]:
    issues: list[Issue] = []
    try:
        tree = ast.parse(code)
    except SyntaxError as exc:
        line_info = f"Line {exc.lineno}: " if exc.lineno else ""
        issues.append(
            Issue(
                severity="bug",
                title="Python syntax error",
                explanation=f"{line_info}{exc.msg}",
                fix="Fix the syntax near the reported line before running.",
            )
        )
        return issues

    imported: list[tuple[str, int]] = []
    used_names: set[str] = set()

    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
            used_names.add(node.id)
        elif isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
            used_names.add(node.value.id)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                imported.append((alias.asname or alias.name.split(".")[0], node.lineno))
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.name != "*":
                    imported.append((alias.asname or alias.name, node.lineno))
        elif isinstance(node, ast.ExceptHandler) and node.type is None:
            issues.append(
                Issue(
                    severity="bug",
                    title="Bare except clause",
                    explanation=f"Line {node.lineno}: Bare 'except:' catches KeyboardInterrupt and SystemExit.",
                    fix="Catch specific exceptions (e.g. 'except ValueError as exc:').",
                )
            )
        elif isinstance(node, ast.FunctionDef):
            for default in list(node.args.defaults) + [d for d in node.args.kw_defaults if d is not None]:
                if isinstance(default, (ast.List, ast.Dict, ast.Set)):
                    issues.append(
                        Issue(
                            severity="bug",
                            title="Mutable default argument",
                            explanation=f"Line {node.lineno}: '{node.name}' uses a mutable default value shared across calls.",
                            fix="Default to None and initialize inside the function body.",
                        )
                    )
                    break
            missing_args = [
                a.arg for a in node.args.args if a.arg not in ("self", "cls") and a.annotation is None
            ]
            if missing_args or node.returns is None:
                issues.append(
                    Issue(
                        severity="style",
                        title="Missing type annotations (PEP 484)",
                        explanation=f"Line {node.lineno}: Function '{node.name}' is missing parameter or return type hints.",
                        fix=f"Annotate parameters and return type on '{node.name}'.",
                    )
                )
            if not ast.get_docstring(node) and not node.name.startswith("_"):
                issues.append(
                    Issue(
                        severity="style",
                        title="Missing function docstring (PEP 257)",
                        explanation=f"Line {node.lineno}: Public function '{node.name}' has no docstring.",
                        fix='Add a brief """Summary.""" docstring on the first line.',
                    )
                )
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in ("eval", "exec"):
            issues.append(
                Issue(
                    severity="bug",
                    title=f"Unsafe dynamic execution ({node.func.id})",
                    explanation=f"Line {node.lineno}: Using {node.func.id}() executes arbitrary code and creates security risks.",
                    fix="Replace with ast.literal_eval() or explicit parsing logic.",
                )
            )
        elif isinstance(node, ast.Compare):
            for op, comp in zip(node.ops, node.comparators):
                if isinstance(op, (ast.Eq, ast.NotEq)) and isinstance(comp, ast.Constant) and comp.value is None:
                    issues.append(
                        Issue(
                            severity="style",
                            title="Singleton comparison to None (PEP 8)",
                            explanation=f"Line {node.lineno}: Compare to None using 'is None' / 'is not None' instead of == / !=.",
                            fix="Replace '== None' with 'is None' (or 'is not None').",
                        )
                    )

    for name, lineno in imported:
        if name not in used_names:
            issues.append(
                Issue(
                    severity="style",
                    title="Unused import",
                    explanation=f"Line {lineno}: '{name}' is imported but never referenced.",
                    fix=f"Remove unused import '{name}'.",
                )
            )

    for idx, line in enumerate(code.splitlines(), start=1):
        if len(line) > 79:
            issues.append(
                Issue(
                    severity="style",
                    title="Line exceeds 79 characters (PEP 8)",
                    explanation=f"Line {idx}: Length is {len(line)} characters (recommended max 79).",
                    fix="Wrap the expression across multiple lines.",
                )
            )
            break

    return issues[:20]


def _analyze_js_static(code: str) -> list[Issue]:
    issues: list[Issue] = []
    pairs = {"(": ")", "{": "}", "[": "]"}
    stack: list[tuple[str, int]] = []
    in_sq = in_dq = in_bt = False
    i = 0
    line_no = 1
    while i < len(code):
        ch = code[i]
        if ch == "\n":
            line_no += 1
        elif ch == "\\":
            i += 2
            continue
        elif ch == "'" and not in_dq and not in_bt:
            in_sq = not in_sq
        elif ch == '"' and not in_sq and not in_bt:
            in_dq = not in_dq
        elif ch == "`" and not in_sq and not in_dq:
            in_bt = not in_bt
        elif not (in_sq or in_dq or in_bt):
            if ch in pairs:
                stack.append((ch, line_no))
            elif ch in pairs.values():
                if not stack or pairs[stack[-1][0]] != ch:
                    issues.append(
                        Issue(
                            severity="bug",
                            title="Unmatched closing delimiter",
                            explanation=f"Line {line_no}: Unexpected '{ch}' without matching opener.",
                            fix="Balance brackets/braces near this line.",
                        )
                    )
                    break
                stack.pop()
        i += 1
    if stack and not issues:
        opener, open_line = stack[-1]
        issues.append(
            Issue(
                severity="bug",
                title="Unclosed delimiter",
                explanation=f"Line {open_line}: '{opener}' is never closed.",
                fix=f"Add matching '{pairs[opener]}'.",
            )
        )

    for idx, line in enumerate(code.splitlines(), start=1):
        stripped = line.strip()
        if not stripped or stripped.startswith("//"):
            continue
        if re.search(r"\beval\s*\(", line):
            issues.append(
                Issue(
                    severity="bug",
                    title="Unsafe eval() call",
                    explanation=f"Line {idx}: eval() introduces code-injection risks and hurts optimization.",
                    fix="Use JSON.parse() or a structured lookup instead.",
                )
            )
        if re.search(r"\bvar\s+\w+", line):
            issues.append(
                Issue(
                    severity="style",
                    title="Avoid 'var' declaration (Airbnb §13)",
                    explanation=f"Line {idx}: 'var' is function-scoped and prone to hoisting bugs.",
                    fix="Use 'const' by default or 'let' if reassigned.",
                )
            )
        if re.search(r"(?<![=!<>])={2}(?!=)|(?<![!])!={1}(?!=)", line):
            issues.append(
                Issue(
                    severity="style",
                    title="Loose equality operator",
                    explanation=f"Line {idx}: Loose == / != performs implicit type coercion.",
                    fix="Use strict equality (=== / !==).",
                )
            )
        if re.search(r"catch\s*\([^)]*\)\s*\{\s*\}", line):
            issues.append(
                Issue(
                    severity="bug",
                    title="Empty catch block",
                    explanation=f"Line {idx}: Swallowing errors silently makes failures hard to diagnose.",
                    fix="Log, handle, or rethrow the caught error.",
                )
            )
        if len(line) > 100:
            issues.append(
                Issue(
                    severity="style",
                    title="Line exceeds 100 characters (Airbnb §19)",
                    explanation=f"Line {idx}: Length is {len(line)} characters (recommended max 100).",
                    fix="Break long expressions or chains across lines.",
                )
            )
            break

    return issues[:20]


def _static_fallback(code: str, language: str) -> list[Issue]:
    if language == "python":
        return _analyze_python_static(code)
    return _analyze_js_static(code)


@app.get("/api/health")
def health() -> dict[str, object]:
    return {
        "status": "ok",
        "mode": "groq+rag" if os.environ.get("GROQ_API_KEY") else "static-fallback",
    }


@app.post("/api/review", response_model=ReviewResponse)
def review_code(
    payload: ReviewRequest,
    x_groq_api_key: str | None = Header(default=None),
) -> ReviewResponse:
    lines = payload.code.splitlines()
    if len(lines) > 500 or len(payload.code) > 10000:
        raise HTTPException(
            status_code=400,
            detail="Code exceeds the 500-line / 10,000-character limit for this tool.",
        )
    if not payload.code.strip():
        raise HTTPException(status_code=400, detail="Code cannot be empty.")

    api_key = (x_groq_api_key or os.environ.get("GROQ_API_KEY") or "").strip()
    if api_key and "TRIGGER_FALLBACK" not in payload.code:
        try:
            rag_chunks = _retrieve_rules(payload.code, payload.language, top_k=2)
            client = Groq(api_key=api_key, timeout=12.0)
            completion = client.chat.completions.create(
                model=_AI_MODEL,
                max_tokens=1024,
                messages=[
                    {"role": "system", "content": _build_system_prompt(payload.language, rag_chunks)},
                    {"role": "user", "content": payload.code},
                ],
            )
            raw_text = completion.choices[0].message.content or ""
            issues = _validate_ai_issues(raw_text)
            return ReviewResponse(source="ai", issues=issues)
        except Exception:
            pass

    fallback = _static_fallback(payload.code, payload.language)
    return ReviewResponse(source="fallback", issues=fallback)
