#!/usr/bin/env python3
"""
commit-changer — MCP-сервер для Claude, который переписывает сообщения коммитов.

Как это работает:
  1. prepare_repo        — клонирует (или обновляет) ваш репозиторий.
  2. list_commits        — Claude смотрит историю коммитов.
  3. get_commit_details  — Claude читает дифф конкретного коммита.
  4. set_commit_messages — Claude сохраняет новые описания в план (ничего ещё не меняется).
  5. rewrite_history     — локально пересоздаёт коммиты с новыми сообщениями.
                           Содержимое файлов, авторы и даты сохраняются 1:1.
  6. push_rewritten      — force push (--force-with-lease) на GitHub.

ВАЖНО: в git хеш коммита зависит от его сообщения, поэтому после смены
сообщений меняются SHA этого коммита и всех следующих. Код, авторы, даты,
порядок и структура (включая merge-коммиты) остаются прежними.
"""
from __future__ import annotations

import base64
import json
import os
import re
import subprocess
import time
import urllib.request
from pathlib import Path

try:  # mcp 2.x
    from mcp.server.mcpserver import MCPServer as FastMCP
except ImportError:  # mcp 1.x
    from mcp.server.fastmcp import FastMCP

WORKDIR = Path(os.environ.get("COMMIT_CHANGER_HOME", Path.home() / ".commit-changer"))
GITHUB_TOKEN = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")

mcp = FastMCP("commit-changer")


# ───────────────────────────── helpers ─────────────────────────────

def _run(args: list[str], cwd: Path | None = None, input: str | None = None,
         env: dict | None = None, check: bool = True) -> str:
    full_env = os.environ.copy()
    full_env["GIT_TERMINAL_PROMPT"] = "0"
    if env:
        full_env.update(env)
    r = subprocess.run(
        args, cwd=str(cwd) if cwd else None, input=input, env=full_env,
        capture_output=True, text=True, encoding="utf-8", errors="surrogateescape",
    )
    if check and r.returncode != 0:
        raise RuntimeError(f"{' '.join(args[:4])}…: {r.stderr.strip() or r.stdout.strip()}")
    return r.stdout


def git(repo: Path, *args: str, input: str | None = None, env: dict | None = None,
        check: bool = True) -> str:
    return _run(["git", *args], cwd=repo, input=input, env=env, check=check)


def _auth_args(url: str) -> list[str]:
    """Токен передаётся заголовком, а не в URL — чтобы он не попал в .git/config."""
    if GITHUB_TOKEN and "github.com" in url and url.startswith("https://"):
        basic = base64.b64encode(f"x-access-token:{GITHUB_TOKEN}".encode()).decode()
        return ["-c", f"http.https://github.com/.extraheader=AUTHORIZATION: basic {basic}"]
    return []


def _remote_url(repo: Path) -> str:
    return git(repo, "remote", "get-url", "origin", check=False).strip()


def _slug(repo: str) -> str:
    s = repo.rstrip("/").removesuffix(".git")
    s = re.sub(r"^(https?://|git@)[^/:]+[/:]", "", s)
    return s.replace("/", "__").replace(":", "_")


def _resolve(repo: str) -> Path:
    p = Path(repo).expanduser()
    if p.is_dir() and (p / ".git").exists():
        return p.resolve()
    local = WORKDIR / "repos" / _slug(repo)
    if local.is_dir():
        return local
    raise RuntimeError(f"Репозиторий '{repo}' не подготовлен. Сначала вызовите prepare_repo.")


def _git_dir(repo: Path) -> Path:
    d = Path(git(repo, "rev-parse", "--git-dir").strip())
    return d if d.is_absolute() else (repo / d)


def _plan_file(repo: Path) -> Path:
    return _git_dir(repo) / "commit-changer-plan.json"


def _state_file(repo: Path) -> Path:
    return _git_dir(repo) / "commit-changer-state.json"


def _load(path: Path, default):
    return json.loads(path.read_text("utf-8")) if path.exists() else default


def _save(path: Path, data) -> None:
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), "utf-8")


def _default_branch(repo: Path) -> str:
    out = git(repo, "symbolic-ref", "--short", "refs/remotes/origin/HEAD", check=False).strip()
    if out:
        return out.split("/", 1)[1]
    return git(repo, "rev-parse", "--abbrev-ref", "HEAD").strip()


def _ensure_branch(repo: Path, branch: str | None) -> str:
    branch = branch or _default_branch(repo)
    if not git(repo, "rev-parse", "--verify", "-q", f"refs/heads/{branch}", check=False).strip():
        git(repo, "branch", "--track", branch, f"origin/{branch}")
    return branch


def _full_sha(repo: Path, rev: str) -> str:
    return git(repo, "rev-parse", "--verify", f"{rev}^{{commit}}").strip()


_IDENT = re.compile(r"^(.*?) ?<(.*)> (\d+ [+-]\d{4})$")


def _ident_env(prefix: str, ident: str) -> dict:
    m = _IDENT.match(ident)
    if not m:
        raise RuntimeError(f"Не удалось разобрать подпись: {ident!r}")
    name, email, date = m.groups()
    return {f"GIT_{prefix}_NAME": name, f"GIT_{prefix}_EMAIL": email,
            f"GIT_{prefix}_DATE": "@" + date}


# ───────────────────────────── tools ─────────────────────────────

@mcp.tool()
def list_my_repos(limit: int = 50) -> list[dict]:
    """Список ваших репозиториев на GitHub (нужен GITHUB_TOKEN), последние по дате пуша."""
    if not GITHUB_TOKEN:
        raise RuntimeError("Задайте переменную окружения GITHUB_TOKEN в конфиге MCP-сервера.")
    url = (f"https://api.github.com/user/repos?per_page={min(limit, 100)}"
           "&sort=pushed&affiliation=owner")
    req = urllib.request.Request(url, headers={
        "Authorization": f"Bearer {GITHUB_TOKEN}", "Accept": "application/vnd.github+json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        data = json.load(r)
    return [{"full_name": d["full_name"], "private": d["private"],
             "default_branch": d["default_branch"], "pushed_at": d["pushed_at"],
             "description": d.get("description")} for d in data[:limit]]


@mcp.tool()
def prepare_repo(repo: str, branch: str | None = None) -> dict:
    """
    Клонирует репозиторий (или делает fetch, если уже склонирован).
    repo: "owner/name", полный URL (https/ssh) или путь к локальному клону.
    """
    p = Path(repo).expanduser()
    if p.is_dir() and (p / ".git").exists():
        path = p.resolve()
        if _remote_url(path):
            git(path, *_auth_args(_remote_url(path)), "fetch", "origin", "--prune", "--tags")
    else:
        url = repo if ("://" in repo or repo.startswith("git@")) else f"https://github.com/{repo}.git"
        path = WORKDIR / "repos" / _slug(repo)
        if path.exists():
            git(path, *_auth_args(url), "fetch", "origin", "--prune", "--tags")
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            _run(["git", *_auth_args(url), "clone", url, str(path)])
    branch = _ensure_branch(path, branch)
    local = git(path, "rev-parse", f"refs/heads/{branch}").strip()
    remote = git(path, "rev-parse", "--verify", "-q", f"origin/{branch}", check=False).strip()
    return {
        "path": str(path),
        "branch": branch,
        "branches": [b for b in git(path, "branch", "-a", "--format=%(refname:short)").split()
                     if b not in ("origin", "origin/HEAD")],
        "commit_count": int(git(path, "rev-list", "--count", f"refs/heads/{branch}").strip()),
        "local_equals_remote": local == remote,
        "planned_messages": len(_load(_plan_file(path), {})),
    }


@mcp.tool()
def list_commits(repo: str, branch: str | None = None, offset: int = 0, limit: int = 50,
                 oldest_first: bool = True) -> dict:
    """
    Список коммитов ветки: sha, автор, дата, тема, длина тела, есть ли уже новое описание в плане.
    Используйте offset/limit для постраничного просмотра.
    """
    path = _resolve(repo)
    branch = _ensure_branch(path, branch)
    shas = git(path, "rev-list", "--topo-order", f"refs/heads/{branch}").split()
    if oldest_first:
        shas.reverse()
    page = shas[offset:offset + limit]
    plan = _load(_plan_file(path), {})
    commits = []
    if page:
        out = git(path, "log", "--no-walk=unsorted",
                  "--format=%H%x1f%an%x1f%aI%x1f%P%x1f%s%x1f%b%x1e", *page)
        for rec in out.split("\x1e"):
            rec = rec.strip("\n")
            if not rec:
                continue
            sha, author, date, parents, subject, body = rec.split("\x1f")
            commits.append({
                "sha": sha, "short": sha[:8], "author": author, "date": date,
                "is_merge": len(parents.split()) > 1, "subject": subject,
                "body_chars": len(body.strip()), "planned": sha in plan,
            })
    return {"branch": branch, "total": len(shas), "offset": offset, "commits": commits}


@mcp.tool()
def get_commit_details(repo: str, sha: str, max_diff_chars: int = 15000) -> dict:
    """Полная информация о коммите: исходное сообщение, статистика файлов и дифф (обрезанный)."""
    path = _resolve(repo)
    sha = _full_sha(path, sha)
    info = git(path, "show", "-s", "--format=%an <%ae>%x1f%aI%x1f%P%x1f%B", sha).split("\x1f", 3)
    is_merge = len(info[2].split()) > 1
    diff_opts = ["--diff-merges=first-parent"] if is_merge else []
    stat = git(path, "show", "--format=", "--stat=200", *diff_opts, sha).strip()
    diff = git(path, "show", "--format=", "-M", "--patch", *diff_opts, sha)
    truncated = len(diff) > max_diff_chars
    plan = _load(_plan_file(path), {})
    return {
        "sha": sha, "author": info[0], "date": info[1], "parents": info[2].split(),
        "is_merge": is_merge, "original_message": info[3].strip(),
        "planned_message": plan.get(sha), "stat": stat,
        "diff": diff[:max_diff_chars] + ("\n…[дифф обрезан]" if truncated else ""),
        "diff_truncated": truncated, "diff_total_chars": len(diff),
    }


@mcp.tool()
def set_commit_messages(repo: str, messages: dict[str, str]) -> dict:
    """
    Сохраняет новые сообщения в план: {sha: "Тема\\n\\nТело"}. История пока не меняется.
    Пустая строка в качестве сообщения удаляет коммит из плана.
    """
    path = _resolve(repo)
    plan = _load(_plan_file(path), {})
    saved, removed = [], []
    for sha, msg in messages.items():
        full = _full_sha(path, sha)
        msg = (msg or "").strip()
        if not msg:
            plan.pop(full, None)
            removed.append(full[:8])
        else:
            plan[full] = msg + "\n"
            saved.append(full[:8])
    _save(_plan_file(path), plan)
    return {"saved": saved, "removed": removed, "planned_total": len(plan)}


@mcp.tool()
def get_plan(repo: str) -> dict:
    """Показывает план: исходное и новое сообщение для каждого запланированного коммита."""
    path = _resolve(repo)
    plan = _load(_plan_file(path), {})
    items = []
    for sha, new in plan.items():
        old = git(path, "show", "-s", "--format=%B", sha, check=False).strip()
        items.append({"sha": sha[:8], "old": old, "new": new.strip()})
    return {"count": len(items), "items": items}


@mcp.tool()
def clear_plan(repo: str) -> dict:
    """Очищает план новых сообщений."""
    path = _resolve(repo)
    _plan_file(path).unlink(missing_ok=True)
    return {"cleared": True}


@mcp.tool()
def rewrite_history(repo: str, branch: str | None = None, dry_run: bool = True,
                    keep_original: bool = False, update_tags: bool = True) -> dict:
    """
    Локально пересоздаёт коммиты ветки с сообщениями из плана.
    Дерево файлов, авторы, коммиттеры и даты сохраняются; меняются только сообщения (и, как
    следствие, SHA). Перед изменением создаётся ветка-бэкап backup/<branch>-<время>.
    dry_run=True (по умолчанию) — только показать, что будет сделано.
    keep_original=True — дописать исходное сообщение в конец нового.
    update_tags=True — перенести теги на новые коммиты (аннотированные сохраняют автора и дату).
    """
    path = _resolve(repo)
    branch = _ensure_branch(path, branch)
    plan = _load(_plan_file(path), {})
    if not plan:
        raise RuntimeError("План пуст — сначала вызовите set_commit_messages.")

    old_head = git(path, "rev-parse", f"refs/heads/{branch}").strip()
    lines = git(path, "rev-list", "--reverse", "--topo-order", "--parents", old_head).splitlines()
    in_branch = {ln.split()[0] for ln in lines}
    not_in_branch = [s[:8] for s in plan if s not in in_branch]

    mapping: dict[str, str] = {}
    rewritten, signed_lost = 0, 0
    for ln in lines:
        sha, *parents = ln.split()
        new_parents = [mapping.get(p, p) for p in parents]
        if sha not in plan and new_parents == parents:
            mapping[sha] = sha  # коммит до первого изменения — остаётся как есть
            continue
        rewritten += 1
        if dry_run:
            mapping[sha] = "dry:" + sha
            continue

        raw = git(path, "cat-file", "commit", sha)
        header, _, msg = raw.partition("\n\n")
        fields = {}
        for h in header.split("\n"):
            if h.startswith(" "):
                continue
            k, _, v = h.partition(" ")
            fields.setdefault(k, v)
        if "gpgsig" in fields:
            signed_lost += 1

        if sha in plan:
            new_msg = plan[sha]
            if keep_original:
                new_msg = new_msg.rstrip("\n") + "\n\nИсходное сообщение:\n" + msg.strip() + "\n"
        else:
            new_msg = msg

        env = {**_ident_env("AUTHOR", fields["author"]), **_ident_env("COMMITTER", fields["committer"])}
        args = ["commit-tree", fields["tree"]]
        for p in new_parents:
            args += ["-p", p]
        mapping[sha] = git(path, *args, input=new_msg, env=env).strip()

    result = {
        "branch": branch, "dry_run": dry_run, "total_commits": len(lines),
        "commits_with_new_message": len(plan) - len(not_in_branch),
        "commits_recreated": rewritten,
        "plan_entries_not_in_branch": not_in_branch,
    }

    # теги, указывающие на переписанные коммиты
    tags = []
    for ln in git(path, "for-each-ref", "refs/tags",
                  "--format=%(refname)%09%(objecttype)%09%(objectname)%09%(*objectname)").splitlines():
        ref, otype, obj, peeled = ln.split("\t")
        target = peeled if otype == "tag" else obj
        if target in mapping and mapping[target] != target:
            tags.append((ref, otype, obj, target))
    result["affected_tags"] = [t[0].removeprefix("refs/tags/") for t in tags]

    other = []
    for ln in git(path, "for-each-ref", "refs/heads", "--format=%(refname:short)").splitlines():
        if ln != branch and not ln.startswith("backup/"):
            base = git(path, "merge-base", ln, old_head, check=False).strip()
            if base and mapping.get(base, base) != base:
                other.append(ln)
    if other:
        result["warning_other_branches"] = (
            f"Ветки {other} разделяют переписанную историю и не будут изменены — "
            "они будут указывать на старые коммиты.")

    if dry_run:
        result["note"] = "Ничего не изменено. Вызовите с dry_run=false, чтобы применить."
        return result

    new_head = mapping[old_head]
    if git(path, "rev-parse", f"{old_head}^{{tree}}").strip() != git(path, "rev-parse", f"{new_head}^{{tree}}").strip():
        raise RuntimeError("Проверка не прошла: дерево файлов изменилось. Ничего не применено.")

    ts = time.strftime("%Y%m%d-%H%M%S")
    backup = f"backup/{branch}-{ts}"
    git(path, "update-ref", f"refs/heads/{backup}", old_head)
    git(path, "update-ref", f"refs/heads/{branch}", new_head, old_head)

    moved_tags = []
    if update_tags:
        for ref, otype, obj, target in tags:
            new_target = mapping[target]
            if otype == "tag":
                raw_tag = git(path, "cat-file", "tag", obj)
                raw_tag = re.sub(r"^object [0-9a-f]+", f"object {new_target}", raw_tag, count=1)
                new_obj = git(path, "mktag", input=raw_tag).strip()
            else:
                new_obj = new_target
            git(path, "update-ref", f"refs/backup-tags/{ts}/{ref.removeprefix('refs/tags/')}", obj)
            git(path, "update-ref", ref, new_obj)
            moved_tags.append(ref.removeprefix("refs/tags/"))

    gd = _git_dir(path)
    _save(gd / f"commit-changer-map-{ts}.json", {k: v for k, v in mapping.items() if k != v})
    _plan_file(path).rename(gd / f"commit-changer-plan-applied-{ts}.json")
    _save(_state_file(path), {"branch": branch, "old_head": old_head, "new_head": new_head,
                              "backup": backup, "tags": moved_tags, "ts": ts, "pushed": False})

    result.update({"old_head": old_head, "new_head": new_head, "backup_branch": backup,
                   "moved_tags": moved_tags, "trees_identical": True})
    if signed_lost:
        result["warning_signatures"] = f"{signed_lost} подписанных (GPG) коммитов потеряют подпись."
    result["next"] = "Проверьте `git log` и вызовите push_rewritten(confirm=true)."
    return result


@mcp.tool()
def push_rewritten(repo: str, confirm: bool = False, push_backup: bool = False) -> dict:
    """
    Force push переписанной ветки (--force-with-lease: не затрёт чужие новые коммиты на сервере)
    и перенесённых тегов. Без confirm=true только показывает, что будет отправлено.
    push_backup=True — также отправить ветку-бэкап со старой историей на сервер.
    """
    path = _resolve(repo)
    st = _load(_state_file(path), None)
    if not st:
        raise RuntimeError("Нет переписанной истории — сначала rewrite_history(dry_run=false).")
    b = st["branch"]
    cmd = ["push", f"--force-with-lease=refs/heads/{b}:{st['old_head']}", "origin",
           f"refs/heads/{b}:refs/heads/{b}"]
    if push_backup:
        cmd.append(f"refs/heads/{st['backup']}:refs/heads/{st['backup']}")
    tag_cmd = ["push", "--force", "origin", *[f"refs/tags/{t}:refs/tags/{t}" for t in st["tags"]]]
    plan = {"branch": b, "from": st["old_head"][:8], "to": st["new_head"][:8],
            "tags": st["tags"], "push_backup": push_backup}
    if not confirm:
        return {**plan, "note": "Это предпросмотр. Вызовите с confirm=true для force push."}
    auth = _auth_args(_remote_url(path))
    out = git(path, *auth, *cmd)
    if st["tags"]:
        out += git(path, *auth, *tag_cmd)
    st["pushed"] = True
    _save(_state_file(path), st)
    return {**plan, "pushed": True, "output": out.strip()}


@mcp.tool()
def undo_rewrite(repo: str) -> dict:
    """Возвращает ветку и теги к состоянию до последнего rewrite_history (только если ещё не запушено)."""
    path = _resolve(repo)
    st = _load(_state_file(path), None)
    if not st:
        raise RuntimeError("Нечего отменять.")
    if st.get("pushed"):
        raise RuntimeError(
            f"Уже запушено. Для отката на сервере: git push --force origin {st['backup']}:{st['branch']}")
    git(path, "update-ref", f"refs/heads/{st['branch']}", st["old_head"], st["new_head"])
    for t in st["tags"]:
        old = git(path, "rev-parse", f"refs/backup-tags/{st['ts']}/{t}").strip()
        git(path, "update-ref", f"refs/tags/{t}", old)
    gd = _git_dir(path)
    applied = gd / f"commit-changer-plan-applied-{st['ts']}.json"
    if applied.exists():
        applied.rename(_plan_file(path))
    _state_file(path).unlink()
    return {"restored": st["branch"], "head": st["old_head"], "plan_restored": True}


@mcp.tool()
def rebuild_from_source(repo: str, source: str, branch: str, messages: list[str],
                        tag_texts_dir: str | None = None, tags_glob: str = "*",
                        apply: bool = False) -> dict:
    """
    Пакетная пересборка для больших историй (десятки тысяч коммитов): ветка branch заново
    строится из нетронутой ветки source с сообщениями из *.jsonl ({"sha": исходный SHA или
    уникальный префикс, "message": ...}). Заголовки коммитов копируются побайтно, объекты пишутся
    напрямую, результат сверяется с source (дерево, авторы, даты каждого коммита).
    Теги на коммиты source переносятся; tag_texts_dir/<тег>.md заменяет текст аннотированного тега.
    apply=False — только посчитать. Старые значения ссылок сохраняются в refs/backup/<время>/.
    Пуш — отдельно (force), после подтверждения пользователя.
    """
    from rebuild import load_messages, load_tag_texts, rebuild
    path = _resolve(repo)
    msgs = load_messages([Path(m) for m in messages])
    texts = load_tag_texts(Path(tag_texts_dir) if tag_texts_dir else None)
    return rebuild(path, source, branch, msgs, texts, tags_glob, apply, log=lambda s: None)


@mcp.prompt()
def improve_commit_messages(repo: str, language: str = "русский",
                            style: str = "Conventional Commits") -> str:
    """Готовый сценарий: пройти историю и написать подробные сообщения коммитов."""
    return f"""Улучши сообщения коммитов в репозитории {repo}.

1. prepare_repo("{repo}"), затем list_commits постранично (limit=50, от старых к новым).
2. Для каждого коммита со слабым сообщением (короткое, "fix", "wip", "update", без тела)
   вызови get_commit_details и прочитай дифф. Хорошие сообщения не трогай.
3. Напиши новое сообщение на языке: {language}, стиль: {style}.
   - Тема ≤ 72 символов, в повелительном наклонении, по сути изменения.
   - Пустая строка, затем тело: что изменено и зачем (по файлам/модулям, списком).
   - Описывай только то, что видно в диффе; не выдумывай причины и номера задач.
   - Сохрани ссылки на issue/PR и трейлеры (Co-authored-by и т.п.) из исходного сообщения.
   - Merge-коммиты: кратко, какая ветка влита и что она принесла.
4. Сохраняй пачками по 10–20 через set_commit_messages.
5. Покажи мне get_plan, затем rewrite_history(dry_run=true) и дождись моего подтверждения.
6. После подтверждения: rewrite_history(dry_run=false), потом push_rewritten(confirm=true).
"""


if __name__ == "__main__":
    mcp.run()
