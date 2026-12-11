"""Conservative, non-executing inspection of Java GradleRIO projects.

Project declarations are evidence of intent, never of dependency resolution or
runtime behavior. This module does not evaluate Gradle, properties, or scripts.
"""

import hashlib
import json
import os
from pathlib import Path
import re


_MAX_FILE_BYTES = 2 * 1024 * 1024
_SKIP_DIRS = {".git", ".gradle", "build", "node_modules", ".idea", ".venv", ".omp", ".agents", ".claude", "__pycache__", ".evaluation-runs"}
_CONFIG_NAMES = {"build.gradle", "build.gradle.kts", "settings.gradle", "settings.gradle.kts", "gradle.properties"}


def _issue(path, message, line=None):
    item = {"path": path, "message": message}
    if line is not None:
        item["line"] = line
    return item


def _tokens(text):
    """Lex enough Gradle syntax to ignore comments and quoted example code.

    Tokens retain line/offset evidence. Interpolated, multiline and slashy strings
    are deliberately not usable as exact versions. No code is evaluated.
    """
    result = []
    i, line = 0, 1
    while i < len(text):
        ch = text[i]
        if ch.isspace():
            line += ch == "\n"
            i += 1
            continue
        if text.startswith("$/", i):
            stop = text.find("/$", i + 2)
            stop = len(text) if stop < 0 else stop + 2
            result.append(("dynamic_string", text[i:stop], line, i, stop))
            line += text.count("\n", i, stop)
            i = stop
            continue
        if text.startswith("//", i):
            stop = text.find("\n", i)
            i = len(text) if stop < 0 else stop
            continue
        if text.startswith("/*", i):
            stop, depth = i + 2, 1
            while stop < len(text) and depth:
                if text.startswith("/*", stop):
                    depth += 1
                    stop += 2
                elif text.startswith("*/", stop):
                    depth -= 1
                    stop += 2
                else:
                    stop += 1
            line += text.count("\n", i, stop)
            i = stop
            continue
        start, start_line = i, line
        if ch in "\"'":
            triple = text.startswith(ch * 3, i)
            quote = ch * (3 if triple else 1)
            i += len(quote)
            while i < len(text):
                if text.startswith(quote, i):
                    i += len(quote)
                    break
                if text[i] == "\\":
                    i += 2
                else:
                    i += 1
            raw = text[start:i]
            line += raw.count("\n")
            closed = raw.endswith(quote) and len(raw) >= 2 * len(quote)
            value = raw[len(quote):-len(quote)] if closed else raw[len(quote):]
            kind = "string" if closed and not triple and "\\" not in value and not (ch == '"' and "$" in value) else "dynamic_string"
            result.append((kind, value, start_line, start, i))
            continue
        # Groovy slashy strings can contain convincing-looking declarations.
        if ch == "/" and (not result or result[-1][1] in {"=", "(", ",", ":", "return"}):
            i += 1
            while i < len(text):
                if text[i] == "\\":
                    i += 2
                elif text[i] == "/":
                    i += 1
                    break
                else:
                    i += 1
            line += text.count("\n", start, i)
            result.append(("dynamic_string", text[start:i], start_line, start, i))
            continue
        if ch.isalpha() or ch in "_$":
            i += 1
            while i < len(text) and (text[i].isalnum() or text[i] in "_$"):
                i += 1
            kind = "identifier"
        elif ch.isdigit():
            i += 1
            while i < len(text) and (text[i].isdigit() or text[i] == "."):
                i += 1
            kind = "number"
        else:
            i += 1
            kind = "symbol"
        result.append((kind, text[start:i], start_line, start, i))
    return result


def _evidence(path, text, token):
    lines = text.splitlines()
    return {"path": path, "line": token[2], "text": lines[token[2] - 1].strip() if lines else ""}


def _expression(tokens, start):
    """Consume one declaration expression, retaining unknown expressions."""
    if start >= len(tokens):
        return []
    found, depth = [], 0
    first_line = tokens[start][2]
    for token in tokens[start:]:
        value = token[1]
        if depth == 0 and (value in {";", "}"} or (token[2] > first_line and found)):
            break
        # Groovy's `version 'x' apply false` suffix is not part of the version.
        if depth == 0 and value == "apply" and found:
            break
        if value in {"(", "[", "{"}:
            depth += 1
        elif value in {")", "]", "}"}:
            if depth == 0:
                break
            depth -= 1
        found.append(token)
    return found


def _unwrap(tokens):
    while len(tokens) >= 2 and tokens[0][1] == "(" and tokens[-1][1] == ")":
        depth = 0
        for i, token in enumerate(tokens):
            depth += token[1] == "("
            depth -= token[1] == ")"
            if depth == 0 and i != len(tokens) - 1:
                return tokens
        tokens = tokens[1:-1]
    return tokens


def _fact(path, text, token, expression, kind, plugin_id=None, *, applied=False):
    simple = _unwrap(expression)
    value = None
    if len(simple) == 1 and simple[0][0] in {"string", "number"}:
        value = simple[0][1]
    if kind == "GradleRIO" and value is not None and not re.fullmatch(r"[0-9]+(?:\.[0-9A-Za-z_-]+)+", value):
        value = None
    if kind != "GradleRIO" and value is None:
        joined = "".join(t[1] for t in simple)
        match = re.fullmatch(r"JavaVersion\.VERSION_(\d+)(?:_(\d+))?", joined)
        if match:
            value = match[1] + ("." + match[2] if match[2] else "")
        match = re.fullmatch(r"JavaLanguageVersion\.of\((\d+)\)", joined)
        if match:
            value = match[1]
    if kind != "GradleRIO" and value is not None and not re.fullmatch(r"\d+(?:\.\d+)?", value):
        value = None
    fact = {"kind": kind, "version": value, "confidence": "declared" if value is not None else "unknown",
            "resolved": False, "expression": text[expression[0][3]:expression[-1][4]] if expression else "",
            "evidence": _evidence(path, text, token)}
    if kind == "GradleRIO":
        fact["plugin_id"] = plugin_id
        fact["applied"] = bool(applied)
    return fact


def _plugin_blocks(tokens):
    """Return token ranges belonging to top-level ``plugins { ... }`` blocks."""
    blocks, depth = [], 0
    for index, token in enumerate(tokens):
        value = token[1]
        if (token[0] == "identifier" and value == "plugins" and depth == 0 and index + 1 < len(tokens) and
                tokens[index + 1][0] == "symbol" and tokens[index + 1][1] == "{"):
            block_depth, end = 1, index + 2
            while end < len(tokens) and block_depth:
                if tokens[end][0] == "symbol" and tokens[end][1] == "{":
                    block_depth += 1
                elif tokens[end][0] == "symbol" and tokens[end][1] == "}":
                    block_depth -= 1
                end += 1
            blocks.append((index + 2, end - 1))
        if token[0] == "symbol" and value == "{":
            depth += 1
        elif token[0] == "symbol" and value == "}":
            depth = max(0, depth - 1)
    return blocks


def _apply_false(tokens, start):
    depth = 0
    for index in range(start, len(tokens)):
        value = tokens[index][1]
        if depth == 0 and value in {";", "}"}:
            return False
        if depth == 0 and value == "id":
            return False
        if value == "apply" and index + 1 < len(tokens) and tokens[index + 1][1] == "false":
            return True
        if value in {"(", "[", "{"}:
            depth += 1
        elif value in {")", "]", "}"}:
            depth = max(0, depth - 1)
    return False


def _gradle_facts(path, text):
    tokens = _tokens(text)
    blocks = _plugin_blocks(tokens)
    gradlerio, java, tasks = [], [], []
    for i, token in enumerate(tokens):
        if token[0] != "identifier":
            continue
        value = token[1]
        if value == "id":
            cursor = i + 1
            if cursor < len(tokens) and tokens[cursor][1] == "(":
                cursor += 1
            if (cursor >= len(tokens) or tokens[cursor][0] != "string" or
                    tokens[cursor][1] not in {"edu.wpi.first.GradleRIO", "org.wpilib.GradleRIO"}):
                continue
            plugin_id = tokens[cursor][1]
            cursor += 1
            if cursor < len(tokens) and tokens[cursor][1] == ")":
                cursor += 1
            if cursor < len(tokens) and tokens[cursor][1] == "version":
                expression = _expression(tokens, cursor + 1)
            else:
                expression = []
            applied = (_in_plugin_block(i, blocks) and bool(expression) and
                       not _apply_false(tokens, cursor))
            gradlerio.append(_fact(path, text, token, expression, "GradleRIO", plugin_id=plugin_id, applied=applied))
        if value in {"sourceCompatibility", "targetCompatibility", "languageVersion", "release"}:
            cursor = i + 1
            if cursor < len(tokens) and tokens[cursor][1] == "=":
                cursor += 1
            elif cursor + 1 < len(tokens) and tokens[cursor][1] == "." and tokens[cursor + 1][1] == "set":
                cursor += 2
            else:
                continue
            java.append(_fact(path, text, token, _expression(tokens, cursor), value))
        if value == "task":
            cursor = i + 1
            if cursor < len(tokens) and tokens[cursor][1] == "(":
                cursor += 1
            if cursor < len(tokens) and tokens[cursor][0] in {"identifier", "string"}:
                tasks.append({"name": tokens[cursor][1], "kind": "declaration", "verified": False,
                              "safe_to_execute": "unknown", "evidence": _evidence(path, text, token)})
        if value == "tasks" and i + 3 < len(tokens) and tokens[i + 1][1] == "." and tokens[i + 2][1] in {"register", "create", "named"}:
            cursor = i + 3
            # Kotlin generic task registration: tasks.register<Jar>("name").
            if tokens[cursor][1] == "<":
                while cursor < len(tokens) and tokens[cursor][1] != ">":
                    cursor += 1
                cursor += 1
            if cursor + 1 < len(tokens) and tokens[cursor][1] == "(" and tokens[cursor + 1][0] == "string":
                tasks.append({"name": tokens[cursor + 1][1], "kind": "configuration" if tokens[i + 2][1] == "named" else "declaration",
                              "verified": False, "safe_to_execute": "unknown", "evidence": _evidence(path, text, token)})
    return gradlerio, java, tasks


def _in_plugin_block(index, blocks):
    return any(start <= index < end for start, end in blocks)


def _manifest(path, data, issues):
    record = {"path": path, "sha256": hashlib.sha256(data).hexdigest(), "name": None,
              "uuid": None, "version": None, "frcYear": None, "wpilibYear": None,
              "javaDependencies": [], "jniDependencies": [], "mavenUrls": [], "jsonUrl": None,
              "status": "valid", "issues": []}

    def problem(message):
        item = _issue(path, message)
        record["issues"].append(item)
        issues.append(item)
        record["status"] = "malformed"

    def unique_pairs(pairs):
        obj = {}
        for key, value in pairs:
            if key in obj:
                raise ValueError("duplicate JSON key: " + key)
            obj[key] = value
        return obj

    try:
        content = json.loads(data.decode("utf-8-sig"), object_pairs_hook=unique_pairs,
                             parse_constant=lambda value: (_ for _ in ()).throw(ValueError("invalid JSON constant: " + value)))
    except (UnicodeError, ValueError) as exc:
        problem("Cannot parse vendor manifest: " + str(exc))
        return record
    if not isinstance(content, dict):
        problem("Vendor manifest must be a JSON object")
        return record
    for field in ("name", "uuid", "version"):
        value = content.get(field)
        if not isinstance(value, str) or not value.strip():
            problem("Missing or invalid string field: " + field)
        else:
            record[field] = value
    year = content.get("frcYear")
    wpilib_year = content.get("wpilibYear")
    year_valid = isinstance(year, (str, int)) and not isinstance(year, bool) and re.fullmatch(r"\d{4}", str(year))
    wpilib_valid = (isinstance(wpilib_year, (str, int)) and not isinstance(wpilib_year, bool) and
                    re.fullmatch(r"\d{4}(?:_alpha\d+)?", str(wpilib_year)))
    if year is not None and not year_valid:
        problem("Invalid frcYear; expected YYYY")
    if wpilib_year is not None and not wpilib_valid:
        problem("Invalid wpilibYear; expected YYYY or YYYY_alphaN")
    if year_valid and wpilib_valid and str(wpilib_year).split("_", 1)[0] != str(year):
        problem("Conflicting frcYear and wpilibYear declarations")
    if not year_valid and not wpilib_valid:
        problem("Missing or invalid frcYear or wpilibYear; no year inferred from filename")
    if year_valid:
        record["frcYear"] = year
    if wpilib_valid:
        record["wpilibYear"] = wpilib_year
    for field in ("mavenUrls", "javaDependencies"):
        value = content.get(field)
        if not isinstance(value, list):
            problem("Missing or invalid list field: " + field)
            continue
        for index, item in enumerate(value):
            if field == "mavenUrls":
                if isinstance(item, str) and item.strip():
                    record[field].append(item)
                else:
                    problem("Invalid mavenUrls entry at index " + str(index))
            elif isinstance(item, dict):
                dependency = {}
                for key in ("groupId", "artifactId", "version"):
                    val = item.get(key)
                    if not isinstance(val, str) or not val.strip():
                        problem("Invalid javaDependencies[%d].%s" % (index, key))
                        dependency[key] = None
                    else:
                        dependency[key] = val
                record[field].append(dependency)
            else:
                problem("Invalid javaDependencies entry at index " + str(index))
    for field in ("jniDependencies",):
        value = content.get(field, [])
        if not isinstance(value, list):
            problem("Invalid list field: " + field)
            continue
        for index, item in enumerate(value):
            if not isinstance(item, dict):
                problem("Invalid %s entry at index %d" % (field, index))
                continue
            dependency = {}
            for key in ("groupId", "artifactId", "version"):
                val = item.get(key)
                if not isinstance(val, str) or not val.strip():
                    problem("Invalid %s[%d].%s" % (field, index, key))
                    dependency[key] = None
                else:
                    dependency[key] = val
            record[field].append(dependency)
    url = content.get("jsonUrl")
    if url is None or isinstance(url, str):
        record["jsonUrl"] = url
    else:
        problem("Invalid jsonUrl; expected string")
    return record


def inspect_project(root):
    """Return JSON-serializable declared facts with evidence and explicit gaps."""
    root = Path(root).expanduser().resolve()
    if not root.is_dir():
        raise ValueError("Project root is not a directory: " + str(root))
    profile = {"root": str(root), "gradlerio": [], "java": [], "vendors": [], "wrappers": [],
               "tasks": [], "configuration_files": [], "properties": [], "issues": [],
               "limitations": ["Static declarations only; Gradle and project code were not executed.",
                               "Declared versions are not resolved dependency versions or proof of installation.",
                               "Dynamic expressions, convention plugins, included builds and external scripts are not evaluated.",
                               "Task and wrapper candidates are not verified safe commands.",
                               "Project documentation and robot source are not behavioral authority.",
                               "Symlinks, build outputs, dependency caches, agent integration directories and virtual environments are not traversed."]}
    issues = profile["issues"]
    for directory, dirs, files in os.walk(root, followlinks=False):
        dirs[:] = sorted(d for d in dirs if d not in _SKIP_DIRS and not Path(directory, d).is_symlink())
        for filename in sorted(files):
            file = Path(directory, filename)
            relative = file.relative_to(root)
            path = relative.as_posix()
            vendor = "vendordeps" in relative.parts[:-1] and file.suffix.lower() == ".json"
            wrapper = relative.as_posix() in {"gradlew", "gradlew.bat", "gradle/wrapper/gradle-wrapper.properties"}
            if filename not in _CONFIG_NAMES and not vendor and not wrapper:
                continue
            if file.is_symlink():
                issues.append(_issue(path, "Symlink skipped; external content is not inspected"))
                continue
            try:
                if file.stat().st_size > _MAX_FILE_BYTES:
                    issues.append(_issue(path, "File exceeds static inspection size limit"))
                    if vendor:
                        profile["vendors"].append({"path": path, "status": "unreadable", "sha256": None,
                                                  "name": None, "version": None, "uuid": None,
                                                  "frcYear": None, "wpilibYear": None,
                                                  "javaDependencies": [], "jniDependencies": [],
                                                  "mavenUrls": [], "jsonUrl": None,
                                                  "issues": [_issue(path, "File exceeds static inspection size limit")]})
                    continue
                data = file.read_bytes()
            except OSError as exc:
                issues.append(_issue(path, "Cannot read file: " + str(exc)))
                if vendor:
                    profile["vendors"].append({"path": path, "status": "unreadable", "sha256": None,
                                              "name": None, "version": None, "uuid": None,
                                              "frcYear": None, "wpilibYear": None,
                                              "javaDependencies": [], "jniDependencies": [],
                                              "mavenUrls": [], "jsonUrl": None,
                                              "issues": [_issue(path, "Cannot read file: " + str(exc))]})
                continue
            if vendor:
                profile["vendors"].append(_manifest(path, data, issues))
                continue
            entry = {"path": path, "sha256": hashlib.sha256(data).hexdigest()}
            if wrapper:
                profile["wrappers"].append(dict(entry, verified=False, safe_to_execute="unknown"))
            else:
                profile["configuration_files"].append(entry)
            if filename in {"gradlew", "gradlew.bat"}:
                continue
            try:
                text = data.decode("utf-8-sig")
            except UnicodeError as exc:
                issues.append(_issue(path, "Cannot decode configuration as UTF-8: " + str(exc)))
                continue
            if filename.endswith((".gradle", ".gradle.kts")):
                gradlerio, java, tasks = _gradle_facts(path, text)
                profile["gradlerio"].extend(gradlerio)
                profile["java"].extend(java)
                profile["tasks"].extend(tasks)
            elif filename == "gradle.properties":
                for line, value in enumerate(text.splitlines(), 1):
                    if not value.strip() or value.lstrip().startswith(("#", "!")):
                        continue
                    match = re.match(r"\s*([^\s=:]+)\s*(?:[=:]\s*|\s+)(.*?)\s*$", value)
                    if match:
                        profile["properties"].append({"name": match[1], "value": match[2],
                                                      "confidence": "declared", "resolved": False,
                                                      "evidence": {"path": path, "line": line, "text": value.strip()}})
            elif filename == "gradle-wrapper.properties":
                for line, value in enumerate(text.splitlines(), 1):
                    match = re.match(r"\s*distributionUrl\s*[=:]\s*(.*?)\s*$", value)
                    if match:
                        profile["wrappers"][-1]["distributionUrl"] = match[1].replace("\\:", ":")
                        profile["wrappers"][-1]["evidence"] = {"path": path, "line": line, "text": value.strip()}
    if not profile["gradlerio"]:
        issues.append(_issue(".", "No explicit GradleRIO plugin declaration found; version remains unknown"))
    if not profile["java"]:
        issues.append(_issue(".", "No supported Java version declaration found; Java version remains unknown"))
    return profile
