"""Immutable reviewed Git blobs, with the shared Pi full-profile v2 wire schema.

Validator aligned to Pi Hub profilebundle.py (2026-09-27). It only validates
bounded JSON: no local profile activation, package execution or secret reads.
"""

import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
from urllib.parse import urlsplit
from fastapi import HTTPException
from ..models.pi_hub import digest

PIN = re.compile(
    r"npm:(?:@[a-z0-9_-]+/)?[a-z0-9_-]+@(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)(?:-[a-zA-Z0-9.-]+)?"
)

FILE_LIMIT = 64 * 1024

TOTAL_LIMIT = 256 * 1024

ADAPTER_PIN = "npm:pi-mcp-adapter@2.37.0"

SHA = re.compile(r"[0-9a-f]{64}")

NAME = re.compile(r"[a-z][a-z0-9_-]{0,40}")

ENV = re.compile(r"[A-Z][A-Z0-9_]{0,63}")

PATH_REF = re.compile(r"\$\{path:([A-Z][A-Z0-9_]{0,63})\}")

ENV_REF = re.compile(r"\$\{[A-Z][A-Z0-9_]{0,63}\}")

RESERVED = {"con", "prn", "aux", "nul", "clock$", "conin$", "conout$"} | {
    f"{p}{i}" for p in ("com", "lpt") for i in range(1, 10)
}

THINKING = ("off", "minimal", "low", "medium", "high", "xhigh", "max")

SETTINGS = {
    "defaultProvider": str,
    "defaultModel": str,
    "defaultThinkingLevel": THINKING,
    "theme": str,
    "hideThinkingBlock": bool,
    "showCacheMissNotices": bool,
    "cacheWarming": ("off", "streaming", "idle"),
    "steeringMode": ("all", "one-at-a-time"),
    "followUpMode": ("all", "one-at-a-time"),
    "doubleEscapeAction": ("tree", "fork", "none"),
    "treeFilterMode": ("default", "no-tools", "user-only", "labeled-only", "all"),
    "defaultProjectTrust": ("ask", "never"),
    "defaultTools": [
        "read",
        "bash",
        "powershell",
        "edit",
        "write",
        "grep",
        "find",
        "ls",
    ],
    "enabledModels": [str],
    "thinkingBudgets": {k: (0, 2000000) for k in ("minimal", "low", "medium", "high")},
    "compaction": {
        "enabled": bool,
        "reserveTokens": (0, 2000000),
        "keepRecentTokens": (0, 2000000),
    },
    "branchSummary": {"reserveTokens": (0, 2000000), "skipPrompt": bool},
    "quietStartup": bool,
    "tuiMode": ("regular", "fullscreen"),
    "fullscreenExitOutput": ("transcript", "resume-hint"),
    "fullscreenScrollbar": ("auto", "always", "hidden"),
    "fullscreenCopyOnSelect": bool,
    "editorPaddingX": (0, 3),
    "outputPad": (0, 1),
    "autocompleteMaxVisible": (3, 20),
    "showHardwareCursor": bool,
    "terminal": {
        "showImages": bool,
        "imageWidthCells": (1, 1000),
        "clearOnShrink": bool,
        "showTerminalProgress": bool,
        "hyperlinks": (True, False, "auto"),
        "images": ("kitty", "iterm2", "auto", False),
        "trueColor": (True, False, "auto"),
    },
    "images": {"autoResize": bool, "blockImages": bool},
    "markdown": {"codeBlockIndent": str, "mermaid": ("off", "final", "streaming")},
    "transport": ("auto", "sse", "websocket", "websocket-cached"),
    "httpIdleTimeoutMs": (0, 3600000),
    "websocketConnectTimeoutMs": (0, 3600000),
    "retry": {
        "enabled": bool,
        "maxRetries": (0, 10),
        "baseDelayMs": (0, 60000),
        "maxAgentDelayMs": (0, 3600000),
        "provider": {
            "timeoutMs": (0, 3600000),
            "maxRetries": (0, 10),
            "maxRetryDelayMs": (0, 3600000),
        },
    },
    "enableSkillCommands": bool,
    "collapseChangelog": bool,
    "enableInstallTelemetry": (False,),
    "enableAnalytics": (False,),
    "warnings": {"anthropicExtraUsage": (True,)},
}

MCP_SETTINGS = {
    "hostConfigDiscovery": ("off",),
    "allowInstall": (False,),
    "approveTools": (True,),
    "autoAuth": (False,),
    "sampling": (False,),
    "samplingAutoApprove": (False,),
    "scriptMode": (False,),
    "jev": (False,),
    "toolPrefix": ("server", "short", "none", "mcp"),
    "showStatusIcon": bool,
    "mcpFooterStatus": ("full", "compact", "off"),
    "notifyOnStartupConnect": bool,
    "namespaceProxyTools": bool,
    "strictDirectToolArguments": bool,
    "warnOnLargeDirectTools": bool,
}


def _require(ok, message):
    if not ok:
        raise ValueError(message)


def _canonical(value):
    try:
        return json.dumps(
            value,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
            allow_nan=False,
        )
    except (TypeError, ValueError, RecursionError):
        raise ValueError("Expected bounded JSON data") from None


def _hash(text):
    return None if text is None else hashlib.sha256(text.encode("utf-8")).hexdigest()


def manifest_hash(manifest) -> str:
    _require(type(manifest) is dict, "Expected manifest object")
    return _hash(_canonical({k: v for k, v in manifest.items() if k != "sha256"}))


def _text(value, limit=200, empty=False):
    _require(
        type(value) is str
        and (empty or bool(value))
        and len(value) <= limit
        and all(c.isprintable() for c in value),
        "Invalid bounded printable text",
    )


def _schema(value, schema):
    if type(schema) is dict:
        _require(
            type(value) is dict and not set(value) - set(schema),
            "Unknown configuration fields",
        )
        for key, item in value.items():
            _schema(item, schema[key])
    elif schema is str:
        _text(value)
        _require(
            not any(c in value for c in ("$", "!", "`", "\\")),
            "Unsafe configuration text",
        )
    elif schema is bool:
        _require(type(value) is bool, "Expected boolean")
    elif type(schema) is list:
        _require(type(value) is list and len(value) <= 100, "Expected bounded list")
        for item in value:
            _schema(item, str if schema == [str] else tuple(schema))
        _require(
            len({_canonical(x) for x in value}) == len(value), "Duplicate list entries"
        )
    elif len(schema) == 2 and all(type(x) is int for x in schema):
        _require(
            type(value) is int and schema[0] <= value <= schema[1],
            "Invalid integer range",
        )
    else:
        _require(
            any(type(value) is type(x) and value == x for x in schema),
            "Invalid configuration choice",
        )


def _relative(name):
    _require(type(name) is str and 0 < len(name) <= 240, "Invalid relative path")
    parts = name.split("/")
    for part in parts:
        _require(
            bool(re.fullmatch(r"[A-Za-z0-9_@.-]+", part))
            and part not in (".", "..")
            and not part.endswith(".")
            and part.split(".")[0].lower() not in RESERVED,
            "Unsafe relative path or reserved name",
        )
    return parts


def _resource(name):
    parts = _relative(name)
    _require(
        all(not part.startswith(".") for part in parts),
        "Hidden resources are not auto-discovered; refused",
    )
    if name == "APPEND_SYSTEM.md":
        return
    _require(
        len(parts) >= 2 and parts[0] in ("skills", "prompts", "themes", "extensions"),
        "Unrecognized resource location",
    )
    suffix = Path(name).suffix
    if parts[0] == "prompts":
        _require(
            len(parts) == 2 and suffix == ".md",
            "Prompts must be direct Markdown resources",
        )
    elif parts[0] == "themes":
        _require(
            len(parts) == 2 and suffix == ".json",
            "Themes must be direct JSON resources",
        )
    elif parts[0] == "extensions":
        _require(
            suffix
            in (
                (".ts", ".js")
                if len(parts) == 2
                else (".ts", ".js", ".mjs", ".cjs", ".json")
            ),
            "Unsupported extension resource",
        )
    else:
        _require(
            len(parts) >= 3
            and suffix in (".md", ".txt", ".json", ".py", ".sh", ".ps1", ".js", ".ts"),
            "Unsupported skill resource",
        )
    _require(
        not any(
            p.lower()
            in ("auth.json", "settings.json", "mcp.json", "sessions", "node_modules")
            for p in parts[1:]
        ),
        "Private/configuration resources are refused",
    )


def _collisions(names):
    seen = {}
    files = set(names)
    for name in files:
        parts = _relative(name)
        for n in range(1, len(parts) + 1):
            prefix = "/".join(parts[:n])
            prior = seen.setdefault(prefix.casefold(), prefix)
            _require(prior == prefix, "Case-colliding paths")
            _require(
                n == len(parts) or prefix not in files, "File/directory path collision"
            )


def _package(pin):
    _require(
        type(pin) is str and len(pin) <= 200 and PIN.fullmatch(pin),
        "Packages require exact npm pins",
    )
    name, version = pin[4:].rsplit("@", 1)
    _relative(name)
    if "-" in version:
        _require(
            all(
                p and (not p.isdigit() or p == "0" or not p.startswith("0"))
                for p in version.split("-", 1)[1].split(".")
            ),
            "Invalid semver prerelease",
        )
    return name, version


def _mcp(recipe):
    _require(
        type(recipe) is dict and not set(recipe) - {"mcpServers", "settings"},
        "Unknown MCP recipe fields",
    )
    _schema(recipe.get("settings", {}), MCP_SETTINGS)
    servers = recipe.get("mcpServers", {})
    _require(type(servers) is dict and len(servers) <= 32, "Invalid MCP servers")
    names, used = set(), {}
    common = {
        "lifecycle",
        "idleTimeout",
        "requestTimeoutMs",
        "directTools",
        "includeTools",
        "excludeTools",
        "toolPrefix",
        "disabled",
        "exposeResources",
        "approveTools",
        "protocolVersion",
    }
    for name, server in servers.items():
        _require(
            type(name) is str
            and NAME.fullmatch(name)
            and name not in ("constructor", "prototype", "__proto__"),
            "Invalid MCP server name",
        )
        normalized = name.replace("-", "_")
        _require(normalized not in names, "Colliding MCP server names")
        names.add(normalized)
        _require(type(server) is dict, "Invalid MCP server")
        stdio = "command" in server
        allowed = common | (
            {"command", "args", "env", "inheritEnv", "cwd"}
            if stdio
            else {
                "url",
                "headers",
                "auth",
                "bearerTokenEnv",
                "bearerTokenStore",
                "oauth",
                "caFile",
            }
        )
        _require(not set(server) - allowed, "Unknown or unsafe MCP server fields")
        if stdio:
            _require(
                type(server["command"]) is str
                and re.fullmatch(
                    r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,79}", server["command"]
                ),
                "MCP command must be a literal executable name, not a path/placeholder/shell expression",
            )
            executable = re.sub(r"\.(?:exe|cmd|bat)$", "", server["command"].lower())
            _require(
                executable
                not in {
                    "npm",
                    "npx",
                    "pnpm",
                    "pnpx",
                    "yarn",
                    "bunx",
                    "uvx",
                    "pip",
                    "pip3",
                },
                "MCP package runners are refused; install separately and review a direct executable",
            )
            _require(
                server.get("inheritEnv") is False, "Stdio MCP requires inheritEnv=false"
            )
            args = server.get("args", [])
            _require(type(args) is list and len(args) <= 64, "Invalid MCP arguments")
            for arg in args:
                _text(arg, 1024, empty=True)
                _require(
                    not any(c in arg for c in ("$", "`", "%"))
                    and not arg.startswith(("~", "/", "\\"))
                    and not re.match(r"^[A-Za-z]:", arg),
                    "Use explicit path fields, not argument substitutions",
                )
            env = server.get("env", {})
            _require(type(env) is dict and len(env) <= 32, "Invalid MCP environment")
            for key, value in env.items():
                _require(
                    type(key) is str
                    and ENV.fullmatch(key)
                    and key
                    not in {
                        "PATH",
                        "NODE_OPTIONS",
                        "NODE_PATH",
                        "PYTHONPATH",
                        "PYTHONHOME",
                        "BASH_ENV",
                        "ENV",
                        "COMSPEC",
                    }
                    and not key.startswith(("LD_", "DYLD_")),
                    "Unsafe MCP environment name",
                )
                _require(
                    type(value) is str and ENV_REF.fullmatch(value),
                    "MCP environment values must be env references",
                )
        else:
            _require("url" in server, "MCP requires command or HTTPS URL")
            url = server["url"]
            _text(url, 2048)
            try:
                parsed = urlsplit(url)
                safe = (
                    parsed.scheme == "https"
                    and parsed.hostname
                    and not parsed.username
                    and not parsed.password
                    and not parsed.query
                    and not parsed.fragment
                    and parsed.port in (None, 443)
                    and not any(c in url for c in ("$", "%", "\\", " "))
                )
            except ValueError:
                safe = False
            _require(safe, "MCP requires a credential-free HTTPS endpoint")
            headers = server.get("headers", {})
            _require(
                type(headers) is dict
                and len(headers) <= 16
                and all(type(k) is str for k in headers),
                "Invalid MCP headers",
            )
            _require(
                len({k.lower() for k in headers}) == len(headers),
                "Duplicate MCP headers",
            )
            for key, value in headers.items():
                _require(
                    re.fullmatch(r"[A-Za-z][A-Za-z0-9-]{0,63}", key)
                    and key.lower()
                    not in {
                        "host",
                        "cookie",
                        "content-length",
                        "transfer-encoding",
                        "proxy-authorization",
                    },
                    "Unsafe MCP header",
                )
                _require(
                    type(value) is str
                    and re.fullmatch(r"(?:Bearer )?\$\{[A-Z][A-Z0-9_]{0,63}\}", value),
                    "MCP headers require env references, not literals/commands",
                )
            if "auth" in server:
                _schema(server["auth"], ("bearer", "oauth"))
            if "bearerTokenEnv" in server:
                _require(
                    type(server["bearerTokenEnv"]) is str
                    and ENV.fullmatch(server["bearerTokenEnv"]),
                    "Invalid bearer env reference",
                )
            if "bearerTokenStore" in server:
                _schema(server["bearerTokenStore"], (True,))
            if "oauth" in server:
                _require(
                    server.get("auth") == "oauth", "OAuth options require auth=oauth"
                )
                _schema(
                    server["oauth"],
                    {
                        "grantType": ("authorization_code",),
                        "scope": str,
                        "clientName": str,
                    },
                )
        for field, kind in (("cwd", "directory"), ("caFile", "pem")):
            if field in server:
                match = (
                    PATH_REF.fullmatch(server[field])
                    if type(server[field]) is str
                    else None
                )
                _require(
                    match is not None,
                    "Local MCP paths require a whole ${path:NAME} placeholder",
                )
                key = match[1]
                _require(
                    key not in used or used[key] == kind,
                    "Conflicting placeholder types",
                )
                used[key] = kind
        _schema(
            {k: v for k, v in server.items() if k in common},
            {
                "lifecycle": ("lazy", "lazy-keep-alive"),
                "idleTimeout": (0, 120),
                "requestTimeoutMs": (1, 300000),
                "directTools": bool,
                "includeTools": [str],
                "excludeTools": [str],
                "toolPrefix": ("server", "short", "none", "mcp"),
                "disabled": bool,
                "exposeResources": bool,
                "approveTools": (True,),
                "protocolVersion": ("legacy", "auto", "2026-07-28"),
            },
        )
    return used


def _theme(theme, name):
    # Installed Pi 0.87 theme-schema.json, without a JSON-schema dependency.
    required = set(
        (
            "accent border borderAccent borderMuted success error warning muted dim text "
            "thinkingText selectedBg userMessageBg userMessageText customMessageBg customMessageText "
            "customMessageLabel toolPendingBg toolSuccessBg toolErrorBg toolTitle toolOutput "
            "mdHeading mdLink mdLinkUrl mdCode mdCodeBlock mdCodeBlockBorder mdQuote mdQuoteBorder "
            "mdHr mdListBullet toolDiffAdded toolDiffRemoved toolDiffContext syntaxComment syntaxKeyword "
            "syntaxFunction syntaxVariable syntaxString syntaxNumber syntaxType syntaxOperator syntaxPunctuation "
            "thinkingOff thinkingMinimal thinkingLow thinkingMedium thinkingHigh thinkingXhigh bashMode"
        ).split()
    )
    optional = {
        "scrollbarTrack",
        "scrollbarThumb",
        "searchMatchBg",
        "searchMatchText",
        "thinkingMax",
    }
    _require(
        not set(theme) - {"$schema", "name", "vars", "colors", "export"}
        and theme.get("name") == name,
        "Invalid Pi theme fields/name",
    )
    colors, variables, export = (
        theme.get("colors"),
        theme.get("vars", {}),
        theme.get("export", {}),
    )
    _require(
        type(colors) is dict
        and required <= set(colors)
        and set(colors) <= required | optional
        and type(variables) is dict
        and len(variables) <= 256
        and type(export) is dict
        and not set(export) - {"pageBg", "cardBg", "infoBg"},
        "Invalid Pi theme colors",
    )
    if "$schema" in theme:
        _text(theme["$schema"], 300)
    for value in [*colors.values(), *variables.values(), *export.values()]:
        visited = set()
        while (
            type(value) is str and value and not re.fullmatch(r"#[0-9a-fA-F]{6}", value)
        ):
            _require(
                value in variables and value not in visited,
                "Missing or circular theme variable",
            )
            visited.add(value)
            value = variables[value]
        _require(
            type(value) is int
            and 0 <= value <= 255
            or type(value) is str
            and (value == "" or re.fullmatch(r"#[0-9a-fA-F]{6}", value)),
            "Invalid theme color value",
        )


def validate_manifest(manifest) -> dict:
    fields = {
        "schema",
        "name",
        "revision",
        "settings",
        "packages",
        "files",
        "mcp",
        "local_paths",
        "sha256",
    }
    _require(
        type(manifest) is dict and set(manifest) == fields, "Invalid manifest fields"
    )
    _require(
        type(manifest["schema"]) is int and manifest["schema"] == 2,
        "Unsupported manifest schema",
    )
    _require(
        type(manifest["name"]) is str and NAME.fullmatch(manifest["name"]),
        "Invalid profile name",
    )
    _require(
        type(manifest["revision"]) is str
        and re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", manifest["revision"]),
        "Invalid revision",
    )
    _schema(manifest["settings"], SETTINGS)
    for key in ("defaultProvider", "defaultModel"):
        if key in manifest["settings"]:
            _require(
                re.fullmatch(
                    r"[A-Za-z0-9_][A-Za-z0-9_./:*+-]{0,199}", manifest["settings"][key]
                ),
                "Invalid model/provider identifier",
            )
    if "theme" in manifest["settings"]:
        _require(
            re.fullmatch(
                r"[A-Za-z0-9_][A-Za-z0-9_.-]*(?:/[A-Za-z0-9_][A-Za-z0-9_.-]*)?",
                manifest["settings"]["theme"],
            ),
            "Theme must be a name or light-name/dark-name, not a path",
        )
    pins = manifest["packages"]
    _require(type(pins) is list and len(pins) <= 32, "Invalid package list")
    identities = [_package(pin)[0] for pin in pins]
    _require(len(set(identities)) == len(identities), "Duplicate package identity")
    files = manifest["files"]
    _require(type(files) is dict and len(files) <= 128, "Invalid resource list")
    _collisions(files)
    total = 0
    for name, entry in files.items():
        _resource(name)
        _require(
            type(entry) is dict
            and set(entry) == {"text", "sha256"}
            and type(entry["text"]) is str,
            "Invalid resource record",
        )
        text = entry["text"]
        try:
            size = len(text.encode("utf-8"))
        except UnicodeError:
            raise ValueError("Invalid Unicode resource") from None
        _require(
            size <= FILE_LIMIT
            and all(c.isprintable() or c in "\r\n\t" for c in text)
            and "${path:" not in text,
            "Invalid resource size/content or executable path substitution",
        )
        total += size
        _require(entry["sha256"] == _hash(text), "Resource hash mismatch")
        if name.startswith("themes/"):
            _theme(_json(text), Path(name).stem)
        if name.startswith("skills/"):
            _require(
                "skills/" + name.split("/")[1] + "/SKILL.md" in files,
                "Skill directory requires SKILL.md",
            )
        if name.startswith("extensions/") and len(name.split("/")) > 2:
            base = "/".join(name.split("/")[:2])
            _require(
                base + "/index.ts" in files or base + "/index.js" in files,
                "Extension directory requires an entry point",
            )
    _require(total <= TOTAL_LIMIT, "Total resources exceed 256KiB")
    used = _mcp(manifest["mcp"])
    paths = manifest["local_paths"]
    _require(
        type(paths) is list
        and len(paths) <= 16
        and all(type(p) is str and ENV.fullmatch(p) for p in paths)
        and len(set(paths)) == len(paths)
        and set(paths) == set(used),
        "Local paths must exactly declare used placeholders",
    )
    if manifest["mcp"]:
        _require(
            ADAPTER_PIN in pins,
            "MCP recipes require the reviewed pi-mcp-adapter@2.37.0 schema/pin",
        )
    _require(
        len(_canonical(manifest["settings"])) <= 16384
        and len(_canonical(manifest["mcp"])) <= 32768,
        "Configuration exceeds limits",
    )
    _require(
        type(manifest["sha256"]) is str
        and SHA.fullmatch(manifest["sha256"])
        and manifest["sha256"] == manifest_hash(manifest),
        "Manifest hash mismatch",
    )
    return json.loads(_canonical(manifest))


def _json(text):
    def pairs(items):
        result = {}
        for key, value in items:
            _require(
                key not in result
                and key not in ("__proto__", "constructor", "prototype"),
                "Duplicate/unsafe JSON key",
            )
            result[key] = value
        return result

    try:
        value = json.loads(
            text,
            object_pairs_hook=pairs,
            parse_constant=lambda _: (_ for _ in ()).throw(ValueError()),
        )
        _require(type(value) is dict, "Expected JSON object")
        _canonical(value)
        return value
    except (ValueError, TypeError, RecursionError):
        raise ValueError(
            "Invalid JSON object (duplicates and nonfinite values refused)"
        ) from None


REVISION = re.compile(r"(?:[a-f0-9]{40}|[a-f0-9]{64})\Z")


class PiProfileCatalog:
    def __init__(self, repo):
        if not repo:
            raise HTTPException(503, "Configure the reviewed Pi profile repository")
        self.repo = repo

    def git(self, *args):
        # Fixed commands/validated object IDs only, no shell, hooks, fetches or
        # credential helpers. Server operator controls repository location.
        result = subprocess.run(
            ["git", "--no-replace-objects", "-C", self.repo, *args],
            capture_output=True,
            timeout=10,
            env={
                "PATH": os.defpath,
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_CONFIG_GLOBAL": os.devnull,
            },
        )
        if result.returncode:
            raise HTTPException(404, "Reviewed profile revision not found")
        if len(result.stdout) > 1048576:
            raise HTTPException(413, "Profile catalog exceeds limit")
        return result.stdout

    def catalog(self):
        revision = self.git("rev-parse", "--verify", "HEAD^{commit}").decode().strip()
        entries = (
            self.git("ls-tree", "-r", "--name-only", revision, "--", "full/")
            .decode()
            .splitlines()
        )
        if len(entries) > 100:
            raise HTTPException(413, "Profile catalog exceeds limit")
        profiles = []
        for path in entries:
            name = path.removeprefix("full/").removesuffix(".json")
            if path == f"full/{name}.json" and NAME.fullmatch(name):
                manifest = self.manifest(name, revision)
                profiles.append(
                    {"name": name, "revision": revision, "sha256": manifest["sha256"]}
                )
        return profiles

    def manifest(self, name, revision):
        if not NAME.fullmatch(name) or not REVISION.fullmatch(revision):
            raise HTTPException(404, "Reviewed profile revision not found")
        self.git("merge-base", "--is-ancestor", revision, "HEAD")
        entry = (
            self.git("ls-tree", revision, "--", f"full/{name}.json").decode().split()
        )
        if (
            len(entry) != 4
            or entry[0] not in ("100644", "100755")
            or entry[1] != "blob"
        ):
            raise HTTPException(404, "Reviewed profile not found (links forbidden)")
        if int(self.git("cat-file", "-s", entry[2])) > 1048576:
            raise HTTPException(413, "Profile exceeds limit")
        try:
            manifest = validate_manifest(_json(self.git("cat-file", "blob", entry[2])))
            if manifest["name"] != name:
                raise ValueError("Profile name mismatch")
        except (ValueError, TypeError, KeyError, RecursionError):
            raise HTTPException(422, "Invalid reviewed full-profile recipe") from None
        manifest["revision"] = revision
        manifest.pop("sha256", None)
        manifest["sha256"] = digest(manifest)
        return manifest
