"""
`lab-kit init` / `lab-kit update` の本体。

方針: 既存ファイルを壊さない。
- 無いファイルは作る。
- 同じ内容のファイルは何もしない。
- 内容が違うファイルは上書きせず、横に `*.lab-kit.new` を置いて差分を見せる。
- `.gitignore` と `CLAUDE.md` は、`lab-kit:begin` 〜 `lab-kit:end` の管理ブロックだけを追記・更新する。
- `.claude/settings.json` は、lab-kit のフックの項目だけを足す・更新する。他の設定には触らない。
- `.mcp.json` は `--arxiv` `--paper-search` のときだけ、その項目を足す。他のサーバーには触らない。
- `update` は、前回配ったときから変更されていないファイルだけを更新する。
"""

import difflib
import hashlib
import json
import os
from dataclasses import dataclass, field
from pathlib import Path

from lab_kit import __version__

SCAFFOLD_DIR = Path(__file__).parent / "scaffold"
MANIFEST_PATH = Path(".lab-kit") / "manifest.json"
NEW_SUFFIX = ".lab-kit.new"

# 管理ブロック: 配布先ファイル -> (開始マーカー, 終了マーカー, 元ファイル)
MANAGED_BLOCKS = {
    "CLAUDE.md": ("<!-- lab-kit:begin -->", "<!-- lab-kit:end -->", "blocks/CLAUDE.md.block"),
    ".gitignore": ("# lab-kit:begin", "# lab-kit:end", "blocks/gitignore.block"),
}

# 単独のファイル: 配布先 -> 元ファイル（scaffold/ からの相対）
SINGLE_FILES = {
    ".env.example": "env.example",
    "notebooks/_template.py": "notebook_template.py",
    "scripts/_run_template.sh": "run_experiment.sh",
}

# `.claude/settings.json` に登録するフック。command に HOOK_MARK を含むものを lab-kit の項目とみなす
HOOK_MARK = ".claude/hooks/summary_guard.py"
HOOK_COMMAND = 'python3 "$CLAUDE_PROJECT_DIR/.claude/hooks/summary_guard.py"'
HOOK_EVENTS = {
    "PostToolUse": "Bash|mcp__.*github.*",
    "Stop": None,
    "SessionStart": None,
}
SETTINGS_PATH = Path(".claude") / "settings.json"

# 論文の MCP サーバー(指定したときだけ `.mcp.json` に登録する)。版は固定する
# CLAUDE_PROJECT_DIR はサーバー側の環境にだけあるので、sh で展開する
# (`${...}` と書くと、Claude Code が起動前に自分の環境で展開してしまう)
_PROJECT = '"$(printenv CLAUDE_PROJECT_DIR || pwd)/data/raw/'
# https://github.com/blazickjp/arxiv-mcp-server
ARXIV_PACKAGE = "arxiv-mcp-server@0.8.2"
# https://github.com/openags/paper-search-mcp
PAPER_SEARCH_PACKAGE = "paper-search-mcp@0.1.4"


def _sh_entry(command: str) -> dict:
    return {"type": "stdio", "command": "sh", "args": ["-c", command]}


MCP_SERVERS = {
    "arxiv": _sh_entry(
        f'exec uvx --python 3.11 {ARXIV_PACKAGE} --storage-path {_PROJECT}arxiv"'
    ),
    # 保存先の指定が無く、既定が ./downloads なので、data/raw の下に移ってから起動する。
    # 0.1.4 は mcp 2 系では起動しないので、mcp<2 にする
    "paper-search": _sh_entry(
        f'd={_PROJECT}paper-search"; mkdir -p "$d" && cd "$d" && '
        f"exec uvx --python 3.11 --with 'mcp<2' {PAPER_SEARCH_PACKAGE}"
    ),
}
# Sci-Hub から取得するツールは使わせない。download_with_fallback は、既定で Sci-Hub を使う
MCP_DENY = {
    "paper-search": [
        "mcp__paper-search__download_scihub",
        "mcp__paper-search__download_with_fallback",
    ],
}
MCP_PATH = Path(".mcp.json")

# 空フォルダを git に残すための .gitkeep
KEEP_DIRS = ["data/raw", "data/interim", "data/processed", "results"]


@dataclass
class Report:
    """何をしたか（またはしようとしたか）の記録"""

    entries: list = field(default_factory=list)

    def add(self, action: str, path: str, note: str = ""):
        self.entries.append((action, path, note))

    def count(self, action: str) -> int:
        return sum(1 for a, _, _ in self.entries if a == action)

    def print(self, dry_run: bool):
        labels = {
            "create": "作成",
            "update": "更新",
            "skip": "変更なし",
            "conflict": "差分あり(上書きせず)",
            "block-add": "ブロック追記",
            "block-update": "ブロック更新",
            "block-skip": "ブロック変更なし",
            "link": "リンク作成",
            "hooks-add": "フック追加",
            "hooks-update": "フック更新",
            "hooks-skip": "フック変更なし",
            "mcp-add": "MCP 追加",
            "mcp-update": "MCP 更新",
            "mcp-skip": "MCP 変更なし",
            "deny-add": "ツール禁止",
            "warn": "注意",
        }
        prefix = "[dry-run] " if dry_run else ""
        for action, path, note in self.entries:
            line = f"{prefix}{labels.get(action, action):<12} {path}"
            print(f"{line}  {note}" if note else line)


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _scaffold_files() -> dict:
    """配布するファイルの一覧: 配布先(相対, POSIX表記) -> 内容(bytes)"""
    files = {}
    for dest, src in SINGLE_FILES.items():
        files[dest] = (SCAFFOLD_DIR / src).read_bytes()

    skills_dir = SCAFFOLD_DIR / "skills"
    for src in sorted(skills_dir.rglob("*")):
        if src.is_file() and "__pycache__" not in src.parts:
            rel = src.relative_to(skills_dir).as_posix()
            files[f".claude/skills/{rel}"] = src.read_bytes()

    hooks_dir = SCAFFOLD_DIR / "hooks"
    for src in sorted(hooks_dir.glob("*.py")):
        files[f".claude/hooks/{src.name}"] = src.read_bytes()

    for directory in KEEP_DIRS:
        files[f"{directory}/.gitkeep"] = b""
    return files


def _load_manifest(root: Path) -> dict:
    path = root / MANIFEST_PATH
    if not path.exists():
        return {"version": None, "files": {}}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return {"version": None, "files": {}}


def _save_manifest(root: Path, files: dict):
    path = root / MANIFEST_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    manifest = {"version": __version__, "files": dict(sorted(files.items()))}
    path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def _short_diff(old: bytes, new: bytes, name: str, max_lines: int = 20) -> str:
    try:
        old_lines = old.decode("utf-8").splitlines()
        new_lines = new.decode("utf-8").splitlines()
    except UnicodeDecodeError:
        return "(テキストではないため差分は表示しません)"
    diff = list(
        difflib.unified_diff(
            old_lines, new_lines, fromfile=f"{name} (いま)", tofile=f"{name} (lab-kit)", lineterm=""
        )
    )
    shown = diff[:max_lines]
    if len(diff) > max_lines:
        shown.append(f"... (残り {len(diff) - max_lines} 行)")
    return "\n".join(shown)


def _sync_files(root: Path, mode: str, dry_run: bool, report: Report, manifest_files: dict):
    """単独ファイル(Skill を含む)を配る。mode は "init" か "update"。"""
    old_hashes = _load_manifest(root)["files"]

    for dest, content in _scaffold_files().items():
        target = root / dest
        new_hash = _sha256(content)

        if not target.exists():
            report.add("create", dest)
            if not dry_run:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(content)
            manifest_files[dest] = new_hash
            continue

        current = target.read_bytes()
        current_hash = _sha256(current)

        if current_hash == new_hash:
            report.add("skip", dest)
            manifest_files[dest] = new_hash
            continue

        unmodified_by_user = old_hashes.get(dest) == current_hash
        if mode == "update" and unmodified_by_user:
            report.add("update", dest)
            if not dry_run:
                target.write_bytes(content)
            manifest_files[dest] = new_hash
            continue

        # 利用者が編集したか、init で既に別の内容がある: 上書きしない
        new_path = target.with_name(target.name + NEW_SUFFIX)
        report.add("conflict", dest, f"-> {new_path.relative_to(root).as_posix()}")
        if not dry_run:
            new_path.write_bytes(content)
        if dry_run:
            print(_short_diff(current, content, dest))
        if dest in old_hashes:
            manifest_files[dest] = old_hashes[dest]


def _block_text(begin: str, end: str, body: str) -> str:
    return f"{begin}\n{body.rstrip()}\n{end}\n"


def _sync_blocks(root: Path, mode: str, dry_run: bool, report: Report):
    """`.gitignore` と `CLAUDE.md` の管理ブロックを追記・更新する。"""
    for dest, (begin, end, src) in MANAGED_BLOCKS.items():
        body = (SCAFFOLD_DIR / src).read_text(encoding="utf-8")
        block = _block_text(begin, end, body)
        target = root / dest

        if not target.exists():
            report.add("create", dest, "(管理ブロックのみ)")
            if not dry_run:
                target.write_text(block, encoding="utf-8")
            continue

        text = target.read_text(encoding="utf-8")
        has_begin = begin in text
        has_end = end in text

        if has_begin != has_end:
            report.add(
                "warn",
                dest,
                "管理ブロックの開始/終了マーカーが片方しかありません。手で直してください",
            )
            continue

        if not has_begin:
            report.add("block-add", dest)
            if not dry_run:
                separator = "" if text == "" else ("\n" if text.endswith("\n") else "\n\n")
                target.write_text(text + separator + block, encoding="utf-8")
            continue

        start_idx = text.index(begin)
        end_idx = text.index(end, start_idx) + len(end)
        # 終了マーカーの直後の改行も、ブロックに含めて置き換える
        if text[end_idx : end_idx + 1] == "\n":
            end_idx += 1
        current_block = text[start_idx:end_idx]

        if current_block == block:
            report.add("block-skip", dest)
        elif mode == "update":
            report.add("block-update", dest)
            if not dry_run:
                target.write_text(text[:start_idx] + block + text[end_idx:], encoding="utf-8")
        else:
            report.add("block-skip", dest, "(既にブロックがあります。更新は `lab-kit update`)")


def _hook_entry(event: str) -> dict:
    entry = {"hooks": [{"type": "command", "command": HOOK_COMMAND}]}
    matcher = HOOK_EVENTS[event]
    if matcher:
        entry = {"matcher": matcher, **entry}
    return entry


def _is_ours(entry) -> bool:
    return isinstance(entry, dict) and any(
        HOOK_MARK in str(h.get("command", "")) for h in entry.get("hooks", []) if isinstance(h, dict)
    )


def _sync_settings(root: Path, mode: str, dry_run: bool, report: Report):
    """`.claude/settings.json` に、まとめの更新を確認するフックを登録する。"""
    dest = SETTINGS_PATH.as_posix()
    target = root / SETTINGS_PATH
    if target.exists():
        try:
            settings = json.loads(target.read_text(encoding="utf-8") or "{}")
        except json.JSONDecodeError:
            report.add("warn", dest, "JSON として読めません。フックを登録できませんでした")
            return
        if not isinstance(settings, dict) or not isinstance(settings.get("hooks", {}), dict):
            report.add("warn", dest, "想定と違う形です。フックを登録できませんでした")
            return
    else:
        settings = {}

    hooks = settings.setdefault("hooks", {})
    added, updated, kept = [], [], []
    for event in HOOK_EVENTS:
        wanted = _hook_entry(event)
        entries = hooks.setdefault(event, [])
        if not isinstance(entries, list):
            report.add("warn", dest, f"hooks.{event} が配列ではありません。手で直してください")
            return
        ours = [i for i, e in enumerate(entries) if _is_ours(e)]
        if not ours:
            entries.append(wanted)
            added.append(event)
        elif entries[ours[0]] == wanted:
            kept.append(event)
        elif mode == "update":
            entries[ours[0]] = wanted
            updated.append(event)
        else:
            kept.append(event)

    if added or updated:
        action = "hooks-update" if updated and not added else "hooks-add"
        report.add(action, dest, ", ".join(added + updated))
        if not dry_run:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(
                json.dumps(settings, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
            )
    else:
        note = "" if mode == "update" else "(既にあります。更新は `lab-kit update`)"
        report.add("hooks-skip", dest, note)


def _entry_hash(entry) -> str:
    return _sha256(json.dumps(entry, sort_keys=True, ensure_ascii=False).encode("utf-8"))


def _deny_tools(root: Path, rules: list, dry_run: bool, report: Report) -> bool:
    """`.claude/settings.json` の permissions.deny に足す。足せないときは False。"""
    dest = SETTINGS_PATH.as_posix()
    target = root / SETTINGS_PATH
    try:
        settings = json.loads(target.read_text(encoding="utf-8") or "{}") if target.exists() else {}
        deny = settings.setdefault("permissions", {}).setdefault("deny", [])
        missing = [r for r in rules if r not in deny]
        deny.extend(missing)
    except (json.JSONDecodeError, AttributeError):
        report.add("warn", dest, "読めないため、ツールの禁止を追加できませんでした")
        return False
    if missing:
        report.add("deny-add", dest, ", ".join(missing))
        if not dry_run:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(
                json.dumps(settings, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
            )
    return True


def _sync_mcp(
    root: Path, mode: str, dry_run: bool, report: Report, manifest_files: dict, add: tuple
):
    """`.mcp.json` の項目を足す・更新する。`add` に指定されたか、前回配ったものが対象。"""
    old_hashes = _load_manifest(root)["files"]
    dest = MCP_PATH.as_posix()
    target = root / MCP_PATH

    for name, wanted in MCP_SERVERS.items():
        key = f"{dest}#{name}"  # manifest に、配った項目のハッシュを残すキー
        old_hash = old_hashes.get(key)
        requested = name in add
        if not requested and old_hash is None:
            continue
        if old_hash:
            manifest_files[key] = old_hash

        config = {}
        if target.exists():
            try:
                config = json.loads(target.read_text(encoding="utf-8") or "{}")
            except json.JSONDecodeError:
                config = None
            if not isinstance(config, dict) or not isinstance(config.get("mcpServers", {}), dict):
                report.add("warn", dest, f"読めないか、想定と違う形です。{name} を登録できません")
                continue

        servers = config.setdefault("mcpServers", {})
        current = servers.get(name)
        if current is None and not requested:
            manifest_files.pop(key, None)  # 利用者が消した項目は、戻さない
            continue
        if current is None:
            action = "mcp-add"
        elif current == wanted:
            action = "mcp-skip"
        elif mode == "update" and _entry_hash(current) == old_hash:
            action = "mcp-update"
        else:
            report.add("warn", dest, f"{name} の項目が配布版と違うため、変えません")
            continue

        # 禁止を書けないときは、サーバーも登録しない
        if (requested or action != "mcp-skip") and name in MCP_DENY:
            if not _deny_tools(root, MCP_DENY[name], dry_run, report):
                continue

        report.add(action, dest, name)
        manifest_files[key] = _entry_hash(wanted)
        if action != "mcp-skip":
            servers[name] = wanted
            if not dry_run:
                target.write_text(
                    json.dumps(config, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
                )


def _link_agents(root: Path, dry_run: bool, report: Report):
    """.agents/skills/<name> から .claude/skills/<name> へのシンボリックリンクを作る。"""
    skills_dir = SCAFFOLD_DIR / "skills"
    for skill in sorted(p for p in skills_dir.iterdir() if p.is_dir()):
        link = root / ".agents" / "skills" / skill.name
        rel = f".agents/skills/{skill.name}"
        if link.exists() or link.is_symlink():
            report.add("skip", rel)
            continue
        report.add("link", rel, f"-> ../../.claude/skills/{skill.name}")
        if not dry_run:
            link.parent.mkdir(parents=True, exist_ok=True)
            os.symlink(f"../../.claude/skills/{skill.name}", link)


def run(
    root, mode: str = "init", dry_run: bool = False, agents: bool = False, mcp: tuple = ()
) -> Report:
    """
    足場を配る。

    Parameters:
    -----------
    root : str or Path
        配布先（自分のプロジェクトのルート）
    mode : str
        "init"（初回。既存ファイルは上書きしない）か
        "update"（変更されていないファイルと管理ブロックを最新にする）
    dry_run : bool
        True なら、何もせず予定だけ表示する
    agents : bool
        True なら `.agents/skills/` にもリンクを作る
    mcp : tuple
        `.mcp.json` に登録する MCP サーバーの名前("arxiv" "paper-search")
    """
    if mode not in {"init", "update"}:
        raise ValueError("mode は 'init' か 'update' です")

    root = Path(root).resolve()
    report = Report()

    if not any((root / marker).exists() for marker in (".git", "pyproject.toml")):
        report.add(
            "warn", str(root), "ここは .git も pyproject.toml もありません。正しいフォルダですか"
        )

    manifest_files: dict = {}
    _sync_files(root, mode, dry_run, report, manifest_files)
    _sync_blocks(root, mode, dry_run, report)
    _sync_settings(root, mode, dry_run, report)
    _sync_mcp(root, mode, dry_run, report, manifest_files, add=mcp)
    if agents:
        _link_agents(root, dry_run, report)

    if not dry_run:
        _save_manifest(root, manifest_files)
    return report
