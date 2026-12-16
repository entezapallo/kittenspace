#!/usr/bin/env python3
"""
kittenspace — "namespaces"/entornos con nombre para kitty: cada uno guarda
shell + working dir + variables de entorno propias, con historial real
de versiones vía git.

    kittenspace --new <name>|--init-on DIR [--dir DIR] [--persist] \
                [--shell S] [--env K=V]...
    kittenspace --add ktsp@<name> --dir DIR [--shell S] [--env K=V]... \
                [--tab|--window]
    kittenspace --remove ktsp@<name> --dir DIR
    kittenspace --goto ktsp@<name>|/ruta [--keep] [--force] \
                [--last-snap [--snap MATCH] [--clean] [--relaunch-cmds]]
    kittenspace --savesnap [ktsp@<name>] [--main [--save-env A,B]|--layout]
    kittenspace --rollback [ktsp@<name>]
    kittenspace --tuto [ktsp@<name>] [--nosave|--commit-all|--ask] \
                [--include-untracked] [--save-env A,B] [--close]
    kittenspace --kill ktsp@<name> [--yes]
    kittenspace --rename ktsp@<old> <new>
    kittenspace --scrub [ktsp@<name>|--all] [--keep-env A,B] [--dry-run] [--yes]
    kittenspace --doctor [--fix]
    kittenspace --list [-f|--fzf|--names]
    kittenspace --completions bash|zsh|fish

(--cwd es un alias silencioso de --dir.)

Alias @ (mismo binario, invocado con otro nombre vía symlink — ver el
commandfile 'kittenspace'):
    kittenspace@new  == kittenspace --new
    kittenspace@add  == kittenspace --add
    kittenspace@list == kittenspace --list
    kittenspace@goto == kittenspace --goto

ARQUITECTURA (100% git, sin JSON sueltos con timestamp en el nombre):

  ~/.local/kittenspaces/                  <- repo git PERSISTENTE, disco real
      .git/                               <- una rama huérfana por kittenspace
                                              creado con --persist. Sobrevive
                                              reinicios.

  ~/.local/tmp-litter/kittenspaces/       <- repo git EFÍMERO, vive en tmpfs
      .git/                               <- ramas de kittenspaces SIN --persist.
                                              Todo el repo (con su historia)
                                              desaparece solo al reiniciar.

  ~/.local/tmp-litter/kittenspaces-active/<name>/
                                           <- worktree "despierto" de la rama
                                              <name> (de cualquiera de los dos
                                              repos de arriba). Es la copia
                                              viva sobre la que corren
                                              --savesnap mientras el
                                              kittenspace está en uso.

  Dentro de cada rama <name>:
      metadata.json    <- {shell, cwd, env, windows}: definición/último estado
      snapshot.json    <- (solo si hubo --savesnap --layout) layout completo

  ENV: `env` contiene SOLO lo que el usuario declaró (--env) o pidió guardar
  explícitamente (--save-env). Nunca se vuelca el entorno completo, para no
  dejar tokens/API keys en un repo git (que con --persist vive en disco).

  ESTADO VIVO: --savesnap --main y --tuto leen el estado real del
  kittenspace con `kitty @ ls --match env:KITTENSPACE_NAME=<name>`, así que
  funcionan desde cualquier terminal. Si no hay ventanas vivas, se taggea la
  versión actual sin tocar metadata.json.

  Historial: cada --savesnap es un commit en la rama, marcado con un tag
  liviano:
      img/<name>/<timestamp>   -> commit de --savesnap --main
      snap/<name>/<timestamp>  -> commit de --savesnap --layout
  --rollback busca el tag img/<name>/* más reciente y restaura ESE contenido
  de metadata.json sobre la punta de la rama (como un nuevo commit "rollback").
  --goto --last-snap hace lo mismo pero con los tags snap/<name>/*, y puede
  recrear el layout completo (tabs/splits) en vez de una sola ventana.

  --kill borra la rama, sus tags, el worktree activo si lo hay, y corre
  `git gc --prune=now` en el repo correspondiente.

NOTA: además de la git-de-kittenspace (la de arriba, para SU propio storage),
--tuto puede detectar y operar sobre git repos AJENOS que vivan en los cwd de
las ventanas del kittenspace — eso es detect_git_info/collect_space_repos,
totalmente separado del storage propio.
"""

import argparse
import contextlib
import datetime
import fcntl
import json
import os
import re
import shutil
import subprocess
import sys
import time

HOME = os.path.expanduser("~")

PERSIST_ROOT = os.path.join(HOME, ".local", "kittenspaces")
EPHEMERAL_ROOT = os.path.join(HOME, ".local", "tmp-litter", "kittenspaces")
ACTIVE_ROOT = os.path.join(HOME, ".local", "tmp-litter", "kittenspaces-active")

LOCK_ROOT = os.path.join(HOME, ".local", "tmp-litter", "kittenspaces-locks")
LOCK_TIMEOUT = 10  # segundos esperando un lock ocupado

ENV_NAME_KEY = "KITTENSPACE_NAME"
MIN_GIT_VERSION = (2, 42)  # necesario para `git worktree add --orphan`

NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
ENVVAR_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
# Variables que nunca se reinyectan en --goto (ramas viejas guardaban el env
# completo, incluyendo estas).
ENV_SKIP_ON_GOTO = {"PWD", "OLDPWD", "SHLVL", "_", ENV_NAME_KEY}


# ---------------------------------------------------------------- utils --
def eprint(*a):
    print(*a, file=sys.stderr)


def die(msg, code=1):
    eprint(f"kittenspace: {msg}")
    sys.exit(code)


def load_json(path):
    with open(path) as f:
        return json.load(f)


def save_json(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f, indent=2, sort_keys=True)
    os.replace(tmp, path)


def strip_ktsp_prefix(ref):
    if ref.startswith("ktsp@"):
        return ref[len("ktsp@"):]
    return None


def shell_binary(name):
    path = shutil.which(name)
    if path is None:
        die(f"no se encontró el binario de shell '{name}' en PATH")
    return path


def active_dir(name):
    return os.path.join(ACTIVE_ROOT, name)


def current_space_name():
    return os.environ.get(ENV_NAME_KEY)


@contextlib.contextmanager
def space_lock(*names, timeout=LOCK_TIMEOUT):
    """Lock exclusivo (flock) por kittenspace para los comandos que escriben:
    dos comandos simultáneos sobre el mismo kittenspace se serializan. Espera
    hasta `timeout` s y luego falla con un mensaje claro. Con varios nombres
    (--rename) los toma en orden alfabético para evitar deadlocks. NO es
    reentrante: no anidar dos space_lock del mismo nombre en un proceso."""
    os.makedirs(LOCK_ROOT, exist_ok=True)
    fds = []
    try:
        for n in sorted({n for n in names if n}):
            fd = os.open(os.path.join(LOCK_ROOT, f"{n}.lock"),
                         os.O_CREAT | os.O_RDWR, 0o600)
            fds.append(fd)  # se agrega antes de bloquear: el finally lo cierra
            deadline = time.monotonic() + timeout
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        die(f"'{n}' está siendo modificado por otro comando kittenspace "
                            f"(esperé {timeout}s); reintenta en un momento")
                    time.sleep(0.1)
        yield
    finally:
        for fd in fds:
            os.close(fd)  # cerrar el fd libera el flock


# ---------------------------------------------------- names / args types --
def name_problem(name):
    """Devuelve un string con el problema, o None si el nombre es válido."""
    if not NAME_RE.match(name):
        return ("solo letras, dígitos, '.', '_' y '-'; debe empezar con letra o "
                "dígito; máximo 64 caracteres")
    if ".." in name or name.endswith(".") or name.endswith(".lock"):
        return "no puede contener '..', terminar en '.' ni en '.lock'"
    return None


def validate_name(name):
    problem = name_problem(name)
    if problem:
        die(f"nombre inválido '{name}': {problem}")
    return name


def slugify(text):
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", text)
    slug = re.sub(r"\.{2,}", ".", slug).strip("-._")
    slug = slug[:64].rstrip("-._")
    if slug.endswith(".lock"):
        slug = slug[: -len(".lock")].rstrip("-._")
    return slug


def space_name_from_ref(ref):
    """'ktsp@name' -> 'name' (validado); die si la forma no es ktsp@name."""
    name = strip_ktsp_prefix(ref)
    if name is None:
        die(f"se esperaba la forma ktsp@name, recibí: {ref}")
    return validate_name(name)


def kv_type(s):
    if "=" not in s:
        raise argparse.ArgumentTypeError(f"se esperaba K=V, recibí: {s}")
    k, v = s.split("=", 1)
    if not ENVVAR_RE.match(k):
        raise argparse.ArgumentTypeError(f"nombre de variable inválido: {k}")
    if k == ENV_NAME_KEY:
        raise argparse.ArgumentTypeError(f"{ENV_NAME_KEY} la gestiona kittenspace")
    return k, v


def csv_envnames(s):
    names = [n.strip() for n in s.split(",") if n.strip()]
    for n in names:
        if not ENVVAR_RE.match(n):
            raise argparse.ArgumentTypeError(f"nombre de variable inválido: {n}")
    return names


def make_parser(flag, description=None):
    return argparse.ArgumentParser(
        prog=f"kittenspace {flag}", description=description, allow_abbrev=False
    )


def add_dir_option(p, required=False, help_text="directorio de trabajo"):
    p.add_argument("--dir", dest="dir", metavar="DIR", required=required,
                   type=os.path.abspath, help=help_text)
    # alias silencioso, por compatibilidad
    p.add_argument("--cwd", dest="dir", metavar="DIR", type=os.path.abspath,
                   help=argparse.SUPPRESS)


# ------------------------------------------------------------- git raw ---
def _run_git(args, check=True, capture=False, cwd=None):
    cmd = ["git", *args]
    if capture:
        return subprocess.check_output(cmd, cwd=cwd, stderr=subprocess.DEVNULL).decode()
    subprocess.run(cmd, cwd=cwd, check=check,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def git_c(repo, *args, check=True, capture=False):
    """git -C <repo> <args...>"""
    return _run_git(["-C", repo, *args], check=check, capture=capture)


def git_c_or_die(repo, *args, hint=""):
    """Como git_c, pero si falla muestra el mensaje REAL de git (no un
    traceback de Python) y termina con die()."""
    cmd = ["git", "-C", repo, *args]
    result = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    if result.returncode != 0:
        msg = result.stderr.decode(errors="replace").strip()
        extra = f" ({hint})" if hint else ""
        die(f"git {' '.join(args)} falló: {msg}{extra}")


def check_git_version():
    try:
        out = subprocess.check_output(["git", "--version"]).decode()
        # "git version 2.43.0"
        parts = out.strip().split()[2].split(".")
        version = (int(parts[0]), int(parts[1]))
    except Exception:
        die("no pude determinar la versión de git instalada")
        return
    if version < MIN_GIT_VERSION:
        die(f"kittenspace necesita git >= {MIN_GIT_VERSION[0]}.{MIN_GIT_VERSION[1]} "
            f"(por 'worktree add --orphan'), tenés una más vieja")


def ensure_repo(repo):
    os.makedirs(repo, exist_ok=True)
    if not os.path.isdir(os.path.join(repo, ".git")):
        git_c(repo, "init", "-q")
        git_c(repo, "config", "user.email", "kittenspace@localhost")
        git_c(repo, "config", "user.name", "kittenspace")
    # limpia referencias de worktrees viejos que ya no existen en disco
    # (típico tras un reboot: el worktree vivía en tmpfs y se esfumó, pero
    # el repo persistente todavía se acuerda de la rama)
    git_c(repo, "worktree", "prune", check=False)


def branch_exists(repo, name):
    if not os.path.isdir(os.path.join(repo, ".git")):
        return False
    try:
        git_c(repo, "rev-parse", "--verify", f"refs/heads/{name}", capture=True)
        return True
    except subprocess.CalledProcessError:
        return False


def find_space_repo(name):
    """(repo_path, is_persistent) donde vive la rama <name>, o (None, None)."""
    for repo, persist in ((PERSIST_ROOT, True), (EPHEMERAL_ROOT, False)):
        if branch_exists(repo, name):
            return repo, persist
    return None, None


def read_branch_file(repo, branch, filename):
    """Contenido de <filename> en la punta de <branch> (o tag), o None."""
    try:
        return subprocess.check_output(
            ["git", "-C", repo, "show", f"{branch}:{filename}"],
            stderr=subprocess.DEVNULL,
        )
    except subprocess.CalledProcessError:
        return None


def ensure_active_worktree(name):
    """Garantiza que exista el worktree despierto de <name>, creándolo desde
    su repo si hace falta (revive un kittenspace dormido). Devuelve la ruta
    del worktree, o llama die() si <name> no existe en ningún repo."""
    ad = active_dir(name)
    if os.path.isdir(ad):
        return ad
    repo, _ = find_space_repo(name)
    if repo is None:
        die(f"no existe el kittenspace '{name}'")
    os.makedirs(ACTIVE_ROOT, exist_ok=True)
    # Poda referencias de worktrees fantasma ANTES de intentar el add: si
    # 'ad' vivía en tmp-litter (tmpfs) y se perdió (reboot, o un --tuto/
    # --kill anterior que no pudo desmontarlo), el repo persistente en disco
    # puede seguir pensando que la rama sigue "adjunta" a esa ruta muerta, y
    # git se niega a re-agregarla si no se poda primero.
    git_c(repo, "worktree", "prune", check=False)
    git_c_or_die(
        repo, "worktree", "add", ad, name,
        hint=f"si persiste, revisá 'git -C {repo} worktree list'",
    )
    return ad


# ------------------------------------------------------------ git pins ----
def detect_git_info(cwd):
    """Si cwd está dentro de un repo git AJENO, devuelve
    {repo_root, branch, commit, dirty}. Si no, None. Nunca lanza."""
    if not cwd:
        return None
    try:
        root = subprocess.check_output(
            ["git", "-C", cwd, "rev-parse", "--show-toplevel"],
            stderr=subprocess.DEVNULL,
        ).decode().strip()
    except Exception:
        return None
    try:
        branch = subprocess.check_output(
            ["git", "-C", root, "rev-parse", "--abbrev-ref", "HEAD"],
            stderr=subprocess.DEVNULL,
        ).decode().strip()
        commit = subprocess.check_output(
            ["git", "-C", root, "rev-parse", "HEAD"],
            stderr=subprocess.DEVNULL,
        ).decode().strip()
        status = subprocess.check_output(
            ["git", "-C", root, "status", "--porcelain"],
            stderr=subprocess.DEVNULL,
        ).decode()
        dirty = bool(status.strip())
    except Exception:
        return {"repo_root": root, "branch": None, "commit": None, "dirty": None}
    return {"repo_root": root, "branch": branch, "commit": commit, "dirty": dirty}


def repo_changes(root):
    """(tracked_changes, untracked) como listas de líneas de 'status --porcelain'."""
    try:
        out = subprocess.check_output(
            ["git", "-C", root, "status", "--porcelain"], stderr=subprocess.DEVNULL
        ).decode()
    except Exception:
        return [], []
    tracked, untracked = [], []
    for line in out.splitlines():
        (untracked if line.startswith("??") else tracked).append(line)
    return tracked, untracked


def git_commit_all(root, space_name, include_untracked=False):
    """Comitea cambios en un repo AJENO. Por defecto solo archivos ya
    trackeados (`add -u`): `add -A` podría subir .env, claves, etc."""
    subprocess.run(["git", "-C", root, "add", "-A" if include_untracked else "-u"],
                   check=False)
    ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    subprocess.run(
        ["git", "-C", root, "commit", "-q", "-m",
         f"kittenspace: autocommit al dormir '{space_name}' ({ts})"],
        check=False,
    )


# ------------------------------------------------------ kitty (remote) ----
def kitty_ls(match=None):
    cmd = ["kitty", "@", "ls"]
    if match:
        cmd += ["--match", match]
    try:
        out = subprocess.check_output(cmd, stderr=subprocess.DEVNULL)
        return json.loads(out)
    except (OSError, subprocess.CalledProcessError, ValueError):
        return None


def iter_windows(tree):
    for os_win in tree or []:
        for tab in os_win.get("tabs", []):
            for win in tab.get("windows", []):
                yield os_win, tab, win


def current_os_window_id():
    kw_id = os.environ.get("KITTY_WINDOW_ID")
    if kw_id is None:
        return None
    try:
        kw_id = int(kw_id)
    except ValueError:
        return None
    for os_win, _tab, win in iter_windows(kitty_ls()):
        if win.get("id") == kw_id:
            return os_win["id"]
    return None


def live_windows(name):
    """[(os_win, tab, win)] de las ventanas VIVAS que pertenecen al
    kittenspace <name> (marcadas con KITTENSPACE_NAME), sea cual sea la
    terminal desde la que se invoque este comando."""
    tree = kitty_ls(f"env:{ENV_NAME_KEY}={name}")
    result = []
    for os_win, tab, win in iter_windows(tree):
        env = win.get("env")
        if env is not None and env.get(ENV_NAME_KEY) != name:
            continue  # kitty devolvió algo que no matchea; filtramos igual
        result.append((os_win, tab, win))
    return result


def pick_primary_live(matches):
    """Entre las ventanas vivas, prefiere la desde la que se invocó el
    comando (si pertenece al kittenspace); si no, la primera."""
    if not matches:
        return None
    kw = os.environ.get("KITTY_WINDOW_ID")
    if kw is not None:
        for m in matches:
            if str(m[2].get("id")) == kw:
                return m
    return matches[0]


def find_space_os_window(name):
    """Id de la OS window del kittenspace: la de sus ventanas vivas, o (como
    respaldo) la OS window desde la que se invoca el comando."""
    m = pick_primary_live(live_windows(name))
    if m is not None:
        return m[0]["id"]
    return current_os_window_id()


def collect_space_repos(name, meta):
    """Repos git AJENOS detectados en los cwd del kittenspace (ventanas vivas
    + directorios registrados en metadata), deduplicados por repo_root."""
    dirs = [w[2].get("cwd") for w in live_windows(name)]
    dirs.append(meta.get("cwd"))
    dirs.extend(w.get("dir") for w in meta.get("windows", []))
    if current_space_name() == name:
        dirs.append(os.getcwd())
    repos = {}
    for d in dirs:
        info = detect_git_info(d)
        if info:
            repos.setdefault(info["repo_root"], info)
    return repos


def kitty_launch(kind, cwd, cmdline, env=None, match_id=None):
    """Lanza con `kitty @ launch` y devuelve el id de la ventana creada.
    `match_id` ancla la ventana/tab nueva a una ventana concreta (si no, kitty
    usa la ventana desde la que se ejecuta el comando — que en --goto es la
    que estamos por cerrar)."""
    cmd = ["kitty", "@", "launch", f"--type={kind}", f"--cwd={cwd or HOME}"]
    if match_id is not None and kind != "os-window":
        cmd.append(f"--match=id:{match_id}")
    for k, v in (env or {}).items():
        cmd.append(f"--env={k}={v}")
    cmd.extend(cmdline)
    out = subprocess.check_output(cmd).decode().strip()
    try:
        return int(out)
    except ValueError:
        return None


def _default_cmdline():
    return [os.environ.get("KITTY_SET_SHELL_DEFAULT", "bash")]


# -------------------------------------------------------------- --new -----
def cmd_new(args):
    p = make_parser("--new", "Crea un kittenspace nuevo con una ventana primaria.")
    p.add_argument("name", nargs="?")
    p.add_argument("--init-on", metavar="DIR", type=os.path.abspath,
                   help="infiere el nombre del basename de DIR y lo usa como directorio")
    add_dir_option(p, help_text="directorio de trabajo (por defecto, el actual)")
    p.add_argument("--persist", action="store_true",
                   help="sobrevive a reinicios (repo en disco)")
    p.add_argument("--shell",
                   default=os.environ.get("KITTY_SET_SHELL_DEFAULT", "bash"))
    p.add_argument("--env", action="append", default=[], type=kv_type, metavar="K=V")
    ns = p.parse_args(args)

    if ns.init_on is not None and ns.name is not None:
        p.error("--init-on infiere el nombre solo, no lo combines con un <name> explícito")
    if ns.init_on is not None and ns.dir is not None:
        p.error("--init-on ya fija el directorio, no lo combines con --dir")

    if ns.init_on is not None:
        if not os.path.isdir(ns.init_on):
            die(f"--init-on: no existe el directorio {ns.init_on}")
        raw = os.path.basename(os.path.normpath(ns.init_on))
        name = slugify(raw)
        if not name or name_problem(name):
            die(f"no pude derivar un nombre válido de '{raw}'; usa --new <name> --dir DIR")
        if name != raw:
            eprint(f"kittenspace: aviso: '{raw}' no es un nombre válido, usando '{name}'")
        cwd = ns.init_on
    else:
        if not ns.name:
            p.error("--new necesita un nombre (o --init-on DIR para inferirlo)")
        name = validate_name(ns.name)
        cwd = ns.dir or os.getcwd()

    with space_lock(name):
        check_git_version()
        if find_space_repo(name)[0] is not None:
            die(f"ya existe un kittenspace llamado '{name}'")

        shell_binary(ns.shell)

        repo = PERSIST_ROOT if ns.persist else EPHEMERAL_ROOT
        ensure_repo(repo)
        ad = active_dir(name)
        os.makedirs(ACTIVE_ROOT, exist_ok=True)
        git_c_or_die(repo, "worktree", "add", "--orphan", "-b", name, ad)

        data = {"shell": ns.shell, "cwd": cwd, "env": dict(ns.env), "windows": []}
        save_json(os.path.join(ad, "metadata.json"), data)
        _run_git(["-C", ad, "add", "metadata.json"])
        _run_git(["-C", ad, "commit", "-q", "-m", f"kittenspace: create '{name}'"])

    scope = "persistente" if ns.persist else "efímero (se pierde al reiniciar)"
    print(f"\u2714 kittenspace '{name}' creado ({scope}): shell={ns.shell} cwd={cwd}")


# --------------------------------------------------------- --add/--remove -
def cmd_add(args):
    p = make_parser("--add", "Agrega otra ventana a un kittenspace.")
    p.add_argument("ref", metavar="ktsp@name")
    add_dir_option(p, required=True, help_text="directorio de la ventana agregada")
    p.add_argument("--shell")
    p.add_argument("--env", action="append", default=[], type=kv_type, metavar="K=V")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--tab", dest="kind", action="store_const", const="tab",
                   help="abrir como tab nueva")
    g.add_argument("--window", dest="kind", action="store_const", const="window",
                   help="abrir como split en la tab principal (por defecto)")
    p.set_defaults(kind="window")
    ns = p.parse_args(args)

    name = space_name_from_ref(ns.ref)
    if not os.path.isdir(ns.dir):
        eprint(f"kittenspace: aviso: {ns.dir} no existe (todavía)")

    with space_lock(name):
        ad = ensure_active_worktree(name)
        meta_path = os.path.join(ad, "metadata.json")
        data = load_json(meta_path)
        data.setdefault("windows", [])
        if any(w["dir"] == ns.dir for w in data["windows"]):
            die(f"'{name}' ya tiene una ventana registrada en {ns.dir}")

        entry = {"dir": ns.dir, "shell": ns.shell or data.get("shell", "bash"),
                 "env": dict(ns.env), "kind": ns.kind}
        data["windows"].append(entry)
        save_json(meta_path, data)
        _run_git(["-C", ad, "add", "metadata.json"])
        _run_git(["-C", ad, "commit", "-q", "-m", f"kittenspace: add window {ns.dir} a '{name}'"])
    print(f"\u2714 agregado a '{name}': {ns.dir} (como {ns.kind})")


def cmd_remove(args):
    p = make_parser("--remove", "Quita una ventana agregada con --add.")
    p.add_argument("ref", metavar="ktsp@name")
    add_dir_option(p, required=True, help_text="directorio de la ventana a quitar")
    ns = p.parse_args(args)

    name = space_name_from_ref(ns.ref)
    with space_lock(name):
        ad = ensure_active_worktree(name)
        meta_path = os.path.join(ad, "metadata.json")
        data = load_json(meta_path)
        windows = data.get("windows", [])
        new_windows = [w for w in windows if w["dir"] != ns.dir]
        if len(new_windows) == len(windows):
            die(f"'{name}' no tenía ninguna ventana registrada en {ns.dir}")
        data["windows"] = new_windows
        save_json(meta_path, data)
        _run_git(["-C", ad, "add", "metadata.json"])
        _run_git(["-C", ad, "commit", "-q", "-m", f"kittenspace: remove window {ns.dir} de '{name}'"])
    print(f"\u2714 quitado de '{name}': {ns.dir}")


# -------------------------------------------------------------- --goto ----
def _clean_env(env):
    return {k: v for k, v in (env or {}).items()
            if k not in ENV_SKIP_ON_GOTO and not k.startswith("KITTY_")}


def cmd_goto(args):
    p = make_parser("--goto", "Abre un kittenspace en una ventana OS nueva.")
    p.add_argument("ref", metavar="ktsp@name|ruta")
    p.add_argument("--keep", action="store_true",
                   help="no cierra la ventana OS desde la que se invocó")
    p.add_argument("--force", action="store_true",
                   help="abre otra copia aunque el kittenspace ya tenga ventanas vivas "
                        "(por defecto se enfoca la existente)")
    p.add_argument("--last-snap", action="store_true",
                   help="recrea el último layout guardado (--savesnap --layout)")
    p.add_argument("--snap", metavar="MATCH",
                   help="con --last-snap: el snapshot más nuevo cuyo tag contenga MATCH")
    p.add_argument("--clean", action="store_true",
                   help="con --last-snap: borra los demás snapshots (irreversible)")
    p.add_argument("--relaunch-cmds", action="store_true",
                   help="con --last-snap: relanza también el comando que corría en cada "
                        "ventana (vim, ssh...); por defecto solo se abre la shell en el cwd")
    ns = p.parse_args(args)
    if (ns.snap or ns.clean or ns.relaunch_cmds) and not ns.last_snap:
        p.error("--snap, --clean y --relaunch-cmds requieren --last-snap")
    if ns.force and ns.last_snap:
        p.error("--force no aplica a --last-snap (que siempre recrea el layout)")

    name = strip_ktsp_prefix(ns.ref)
    if name is not None:
        validate_name(name)

    if ns.last_snap:
        _goto_last_snap(ns.ref, name, ns.snap, ns.keep, ns.clean, ns.relaunch_cmds)
        return

    if name is not None:
        with space_lock(name):
            check_git_version()
            ad = ensure_active_worktree(name)
            data = load_json(os.path.join(ad, "metadata.json"))
        if not ns.force:
            matches = live_windows(name)
            if matches:
                _focus_existing(name, matches, ns.keep)
                return
    else:
        if not os.path.exists(ns.ref):
            die(f"no existe el archivo: {ns.ref}")
        data = load_json(ns.ref)
        name = os.path.splitext(os.path.basename(ns.ref))[0]

    shell = data.get("shell", "bash")
    cwd = data.get("cwd", HOME)
    env = _clean_env(data.get("env"))
    windows = data.get("windows", [])
    shell_binary(shell)
    for w in windows:
        shell_binary(w.get("shell", shell))

    try:
        primary = kitty_launch("os-window", cwd, [shell],
                               env={**env, ENV_NAME_KEY: name})
        for w in windows:
            w_shell = w.get("shell", shell)
            w_env = {**_clean_env(w.get("env")), ENV_NAME_KEY: name}
            kitty_launch(w.get("kind", "window"), w.get("dir"), [w_shell],
                         env=w_env, match_id=primary)
    except subprocess.CalledProcessError as e:
        die(f"no se pudo lanzar la ventana ({e})")
    except FileNotFoundError:
        die("no encuentro el binario 'kitty' (¿allow_remote_control activo?)")

    if not ns.keep:
        subprocess.run(["kitty", "@", "close-os-window", "--self"], check=False)

    n_extra = len(windows)
    print(f"\u2714 kittenspace '{name}' abierto en ventana nueva"
          f"{f' + {n_extra} ventana(s) agregadas' if n_extra else ''}"
          f"{' (ventana anterior mantenida, --keep)' if ns.keep else ''}")


def _goto_last_snap(ref, name, snap_selector, keep, clean, relaunch=False):
    """--goto ... --last-snap: recrea el layout completo del último (o del
    que matchee --snap) snapshot guardado, en vez de abrir el estado 'main'."""
    if name is not None:
        repo, _ = find_space_repo(name)
        if repo is None:
            die(f"no existe el kittenspace '{name}'")
        tags = git_c(repo, "tag", "--list", f"snap/{name}/*", capture=True).splitlines()
        tags = [t for t in tags if t]
        if not tags:
            die(f"no hay snapshots guardados para '{name}' (usa --savesnap --layout primero)")
        if snap_selector:
            candidates = sorted(t for t in tags if snap_selector in t)
            if not candidates:
                die(f"ningún snapshot de '{name}' matchea '{snap_selector}'")
            chosen = candidates[-1]
        else:
            chosen = sorted(tags)[-1]
        raw = read_branch_file(repo, chosen, "snapshot.json")
        if raw is None:
            die(f"el tag {chosen} no tiene snapshot.json (¿repo corrupto?)")
        snap = json.loads(raw)
        label = chosen
    else:
        if not os.path.exists(ref):
            die(f"no existe el archivo: {ref}")
        snap = load_json(ref)
        label = os.path.splitext(os.path.basename(ref))[0]
        name = label

    tabs = [t for t in snap.get("tabs", []) if t.get("windows")]
    if not tabs:
        die("el snapshot está vacío, nada que restaurar")

    env = {ENV_NAME_KEY: name}

    # Por defecto cada ventana se abre con la shell del kittenspace en su cwd:
    # relanzar el cmdline guardado re-ejecutaría vim, ssh, etc. sin que se pida.
    shell_cmd = _default_cmdline()
    r_meta, _ = find_space_repo(name)
    raw_meta = read_branch_file(r_meta, name, "metadata.json") if r_meta else None
    if raw_meta:
        try:
            shell_cmd = [json.loads(raw_meta).get("shell") or shell_cmd[0]]
        except (ValueError, AttributeError):
            pass
    shell_base = os.path.basename(shell_cmd[0])
    skipped = []

    def cmdline_of(win):
        saved = win.get("cmdline") or []
        if relaunch and saved:
            return saved
        if saved and os.path.basename(saved[0]).lstrip("-") != shell_base:
            skipped.append(saved[0])
        return shell_cmd

    try:
        first_tab = tabs[0]
        first_win = first_tab["windows"][0]
        anchor = kitty_launch("os-window", first_win.get("cwd"), cmdline_of(first_win), env=env)
        for win in first_tab["windows"][1:]:
            kitty_launch("window", win.get("cwd"), cmdline_of(win), env=env, match_id=anchor)
        for tab in tabs[1:]:
            wins = tab["windows"]
            tab_anchor = kitty_launch("tab", wins[0].get("cwd"), cmdline_of(wins[0]),
                                      env=env, match_id=anchor)
            for win in wins[1:]:
                kitty_launch("window", win.get("cwd"), cmdline_of(win), env=env,
                             match_id=tab_anchor)
    except subprocess.CalledProcessError as e:
        die(f"falló recreando el layout a mitad de camino ({e}); "
            f"puede haber quedado parcialmente reconstruido")
    except FileNotFoundError:
        die("no encuentro el binario 'kitty' (¿allow_remote_control activo?)")

    if not keep:
        subprocess.run(["kitty", "@", "close-os-window", "--self"], check=False)

    if clean:
        repo, _ = find_space_repo(name)
        if repo is not None:
            tags = git_c(repo, "tag", "--list", f"snap/{name}/*", capture=True).splitlines()
            for t in tags:
                if t.strip() and t.strip() != label:
                    git_c(repo, "tag", "-d", t.strip(), check=False)

    n_tabs = len(tabs)
    n_wins = sum(len(t.get("windows", [])) for t in tabs)
    print(f"\u2714 layout restaurado desde '{label}' ({n_tabs} tab(s), {n_wins} ventana(s))"
          f"{' (los demás snapshots fueron borrados, --clean)' if clean else ''}"
          f"{' (ventana anterior mantenida, --keep)' if keep else ''}")
    if skipped:
        print(f"  {len(skipped)} ventana(s) corrían otro comando "
              f"({', '.join(sorted({os.path.basename(c) for c in skipped}))}); "
              f"se abrió la shell en su cwd (usa --relaunch-cmds para relanzarlos)")


# ------------------------------------------------------------ --savesnap --
def do_save_main(name, save_env=None):
    """Guarda una imagen --main. Devuelve (ts, meta, captured_live).

    Orden de fuentes para el estado vivo (shell/cwd/env pedido):
      1. ventanas vivas del kittenspace (kitty @ ls --match env:...)  <- funciona
         desde cualquier terminal;
      2. si el comando corre DENTRO del kittenspace, el proceso actual;
      3. si no hay estado vivo, NO se toca metadata.json: solo se taggea la
         versión actual (nunca se pisa con el estado de otra terminal)."""
    if not name:
        die("no se pudo determinar el nombre del kittenspace "
            "(usa: kittenspace --savesnap ktsp@name --main)")
    ad = active_dir(name)
    if not os.path.isdir(ad):
        die(f"'{name}' no está despierto (usa --goto primero)")

    save_env = save_env or []
    meta_path = os.path.join(ad, "metadata.json")
    try:
        meta = load_json(meta_path)
    except Exception:
        meta = {}
    meta.setdefault("env", {})
    meta.setdefault("windows", [])

    live_shell = live_cwd = None
    live_env = {}
    primary = pick_primary_live(live_windows(name))
    if primary is not None:
        win = primary[2]
        live_cwd = win.get("cwd")
        cmdline = win.get("cmdline") or []
        if cmdline and shutil.which(cmdline[0]):
            live_shell = os.path.basename(cmdline[0].lstrip("-"))
        live_env = win.get("env") or {}
    elif current_space_name() == name:
        live_cwd = os.getcwd()
        live_shell = os.path.basename(os.environ.get("SHELL", "")) or None
        live_env = dict(os.environ)

    captured = live_cwd is not None
    if captured:
        meta["cwd"] = live_cwd
        if live_shell:
            meta["shell"] = live_shell
        for k in save_env:
            if k in live_env:
                meta["env"][k] = live_env[k]
        meta["git"] = detect_git_info(live_cwd)

    ts = datetime.datetime.now().strftime("%Y%m%dT%H%M%S.%f")
    save_json(meta_path, meta)
    _run_git(["-C", ad, "add", "metadata.json"])
    _run_git(["-C", ad, "commit", "-q", "--allow-empty", "-m", f"savesnap --main {ts}"])
    _run_git(["-C", ad, "tag", f"img/{name}/{ts}"])
    return ts, meta, captured


def do_save_layout(name):
    if not name:
        die("no se pudo determinar el nombre del kittenspace "
            "(usa: kittenspace --savesnap ktsp@name --layout)")
    ad = active_dir(name)
    if not os.path.isdir(ad):
        die(f"'{name}' no está despierto (usa --goto primero)")

    os_window_id = find_space_os_window(name)
    if os_window_id is None:
        die("no se pudo determinar la ventana OS del kittenspace "
            "(¿allow_remote_control activo? ¿hay ventanas vivas de '" + name + "'?)")
    tree = kitty_ls()
    if tree is None:
        die("no se pudo consultar 'kitty @ ls'")
    os_win = next((w for w in tree if w.get("id") == os_window_id), None)
    if os_win is None:
        die("no encontré la ventana OS del kittenspace en 'kitty @ ls'")

    ts = datetime.datetime.now().strftime("%Y%m%dT%H%M%S.%f")
    snap = {"captured_at": ts, "tabs": []}
    for tab in os_win.get("tabs", []):
        t = {"title": tab.get("title"), "windows": []}
        for win in tab.get("windows", []):
            t["windows"].append({
                "cwd": win.get("cwd"),
                "title": win.get("title"),
                "cmdline": win.get("cmdline"),
                "git": detect_git_info(win.get("cwd")),
            })
        snap["tabs"].append(t)

    save_json(os.path.join(ad, "snapshot.json"), snap)
    _run_git(["-C", ad, "add", "snapshot.json"])
    _run_git(["-C", ad, "commit", "-q", "--allow-empty", "-m", f"savesnap --layout {ts}"])
    _run_git(["-C", ad, "tag", f"snap/{name}/{ts}"])
    return ts, snap


def cmd_savesnap(args):
    p = make_parser("--savesnap", "Guarda el estado actual como una nueva versión.")
    p.add_argument("ref", nargs="?", metavar="ktsp@name")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--main", dest="mode", action="store_const", const="main")
    g.add_argument("--layout", dest="mode", action="store_const", const="layout")
    p.add_argument("--save-env", type=csv_envnames, default=[], metavar="A,B",
                   help="con --main: guarda ESTAS variables del entorno vivo")
    p.set_defaults(mode="main")
    ns = p.parse_args(args)
    if ns.save_env and ns.mode != "main":
        p.error("--save-env solo aplica a --main")

    name = space_name_from_ref(ns.ref) if ns.ref else current_space_name()
    if name:
        validate_name(name)

    if ns.mode == "main":
        with space_lock(name):
            ts, _meta, captured = do_save_main(name, ns.save_env)
        extra = "" if captured else " (sin estado vivo: solo se taggeó la versión actual)"
        print(f"\u2714 imagen guardada para '{name}' --main (tag img/{name}/{ts}){extra}")
    else:
        with space_lock(name):
            ts, snap = do_save_layout(name)
        n_tabs = len(snap["tabs"])
        n_wins = sum(len(t["windows"]) for t in snap["tabs"])
        print(f"\u2714 layout guardado para '{name}' --layout ({n_tabs} tab(s), "
              f"{n_wins} ventana(s), tag snap/{name}/{ts})")


# --------------------------------------------------------- --rollback -----
def cmd_rollback(args):
    p = make_parser("--rollback", "Restaura metadata.json desde la última imagen --main.")
    p.add_argument("ref", nargs="?", metavar="ktsp@name")
    ns = p.parse_args(args)

    name = space_name_from_ref(ns.ref) if ns.ref else current_space_name()
    if not name:
        die("no se pudo determinar el nombre del kittenspace "
            "(usa: kittenspace --rollback ktsp@name)")
    validate_name(name)

    repo, _ = find_space_repo(name)
    if repo is None:
        die(f"no existe el kittenspace '{name}'")

    tags = git_c(repo, "tag", "--list", f"img/{name}/*", capture=True).splitlines()
    tags = [t for t in tags if t]
    if not tags:
        die(f"no hay imágenes guardadas para '{name}' (usa --savesnap --main primero)")
    latest = sorted(tags)[-1]

    raw = read_branch_file(repo, latest, "metadata.json")
    if raw is None:
        die(f"el tag {latest} no tiene metadata.json (¿repo corrupto?)")

    with space_lock(name):
        ad = ensure_active_worktree(name)
        with open(os.path.join(ad, "metadata.json"), "wb") as f:
            f.write(raw)
        _run_git(["-C", ad, "add", "metadata.json"])
        _run_git(["-C", ad, "commit", "-q", "--allow-empty", "-m", f"rollback to {latest}"])

    print(f"\u2714 '{name}' restaurado a la imagen {latest}")


# --------------------------------------------------------------- --tuto ---
def cmd_tuto(args):
    p = make_parser("--tuto", "Duerme un kittenspace (desmonta su worktree activo).")
    p.add_argument("ref", nargs="?", metavar="ktsp@name")
    p.add_argument("--nosave", action="store_true", help="duerme sin guardar imagen")
    p.add_argument("--commit-all", action="store_true",
                   help="comitea repos ajenos con cambios (pide confirmación)")
    p.add_argument("--ask", action="store_true",
                   help="por cada repo con cambios, pregunta qué hacer")
    p.add_argument("--include-untracked", action="store_true",
                   help="con --commit-all/--ask: incluye archivos untracked "
                        "(commit con add -A, stash con -u)")
    p.add_argument("--close", action="store_true",
                   help="al terminar, cierra también las ventanas vivas del kittenspace")
    p.add_argument("--save-env", type=csv_envnames, default=[], metavar="A,B",
                   help="guarda ESTAS variables del entorno vivo en la imagen")
    ns = p.parse_args(args)

    if ns.commit_all and ns.ask:
        p.error("--commit-all y --ask son mutuamente excluyentes")
    if ns.nosave and (ns.commit_all or ns.ask):
        p.error("--nosave no se puede combinar con --commit-all/--ask "
                "(no tiene sentido comitear y no guardar a la vez)")
    if ns.nosave and ns.save_env:
        p.error("--nosave no se puede combinar con --save-env")
    if ns.include_untracked and not (ns.commit_all or ns.ask):
        p.error("--include-untracked requiere --commit-all o --ask")

    name = space_name_from_ref(ns.ref) if ns.ref else current_space_name()
    if not name:
        die("no se pudo determinar el nombre del kittenspace "
            "(usa: kittenspace --tuto ktsp@name)")
    validate_name(name)

    if ns.commit_all or ns.ask:
        meta = {}
        ad = active_dir(name)
        repo_for_meta, _ = find_space_repo(name)
        try:
            if os.path.isdir(ad):
                meta = load_json(os.path.join(ad, "metadata.json"))
            elif repo_for_meta:
                raw = read_branch_file(repo_for_meta, name, "metadata.json")
                meta = json.loads(raw) if raw else {}
        except Exception:
            meta = {}
        repos = collect_space_repos(name, meta)

        # (root, tracked, untracked) solo para repos con algo que hacer
        work = {}
        for root in repos:
            tracked, untracked = repo_changes(root)
            actionable = bool(tracked) or (ns.include_untracked and bool(untracked))
            if actionable:
                work[root] = (tracked, untracked)
            elif untracked:
                eprint(f"kittenspace: aviso: {root} tiene {len(untracked)} archivo(s) "
                       f"untracked, no se tocan (usa --include-untracked)")

        if not work:
            print("no hay repos ajenos con cambios para comitear/guardar")
        elif ns.commit_all:
            print("Los siguientes repos tienen cambios sin commitear y se "
                  "comitearán automáticamente:")
            for root, (tr, un) in work.items():
                extra = f", {len(un)} untracked" if ns.include_untracked and un else ""
                print(f"  - {root} ({len(tr)} modificados{extra})")
            resp = input("¿Continuar? [y/N] ").strip().lower()
            if resp != "y":
                die("cancelado por el usuario, no se comiteó nada ni se durmió el kittenspace")
            for root in work:
                git_commit_all(root, name, ns.include_untracked)
        else:  # --ask
            for root, (tr, un) in work.items():
                print(f"\n{root} tiene cambios sin commitear "
                      f"({len(tr)} modificados, {len(un)} untracked):")
                print("  1) save-dirty        (comitear los cambios tal como están)")
                print("  2) save-and-delete    (git stash: guarda el diff y limpia el working tree)")
                print("  3) cancel             (dejar este repo tal como está, no tocar nada)")
                resp = input("Elegí [1-3]: ").strip()
                if resp == "1":
                    git_commit_all(root, name, ns.include_untracked)
                elif resp == "2":
                    cmd = ["git", "-C", root, "stash", "push"]
                    if ns.include_untracked:
                        cmd.append("-u")
                    cmd += ["-m", f"kittenspace tuto '{name}'"]
                    subprocess.run(cmd, check=False)
                # "3" o cualquier otra respuesta -> cancel, se deja tal cual

    with space_lock(name):
        if not ns.nosave:
            try:
                do_save_main(name, ns.save_env)
            except SystemExit:
                eprint("kittenspace: aviso: no se pudo guardar imagen automática, "
                       "sigo con --tuto igual")

        ad = active_dir(name)
        repo, _ = find_space_repo(name)
        if repo is not None and os.path.isdir(ad):
            git_c(repo, "worktree", "remove", ad, "--force", check=False)

    print(f"\u2714 '{name}' a tuto"
          f"{' (sin guardar imagen, --nosave)' if ns.nosave else ' (imagen guardada)'}")
    if ns.close:
        # último paso: si se invocó desde una ventana del kittenspace, cerrarla
        # puede terminar este proceso
        n = len(live_windows(name))
        if n:
            print(f"  cerrando {n} ventana(s) viva(s) de '{name}'...")
            sys.stdout.flush()
            _close_live_windows(name)
        else:
            print("  (no había ventanas vivas que cerrar)")


# ---------------------------------------------------------------- --fzf ---
def list_all_spaces():
    names = set()
    for repo in (PERSIST_ROOT, EPHEMERAL_ROOT):
        if os.path.isdir(os.path.join(repo, ".git")):
            out = git_c(repo, "branch", "--list", "--format=%(refname:short)", capture=True)
            names |= {n.strip() for n in out.splitlines() if n.strip()}
    return sorted(names)


def _do_fzf_pick(rest_args):
    names = list_all_spaces()
    if not names:
        die("no hay kittenspaces todavía (usa --new primero)")
    if shutil.which("fzf") is None:
        die("no encuentro 'fzf' en PATH (instálalo para usar --list -f)")

    try:
        proc = subprocess.run(
            ["fzf", "--prompt=kittenspace> "],
            input="\n".join(names) + "\n",
            capture_output=True,
            text=True,
        )
    except FileNotFoundError:
        die("no encuentro 'fzf' en PATH")

    chosen = proc.stdout.strip()
    if proc.returncode != 0 or not chosen:
        die("selección cancelada")

    cmd_goto([f"ktsp@{chosen}", *rest_args])


# --------------------------------------------------------------- helpers ---
def _space_tags(repo, name):
    tags = []
    for prefix in ("img", "snap"):
        out = git_c(repo, "tag", "--list", f"{prefix}/{name}/*", capture=True)
        tags += [t.strip() for t in out.splitlines() if t.strip()]
    return tags


def confirm(prompt, assume_yes=False):
    if assume_yes:
        return True
    if not sys.stdin.isatty():
        die("necesita confirmación interactiva; usa --yes para omitirla")
    try:
        return input(prompt).strip().lower() == "y"
    except EOFError:
        return False


def _human(n):
    for unit in ("B", "K", "M", "G"):
        if n < 1024 or unit == "G":
            return f"{n:.0f}{unit}" if unit == "B" else f"{n:.1f}{unit}"
        n /= 1024


def _close_live_windows(name):
    """Cierra las ventanas vivas del kittenspace. La ventana desde la que se
    invocó el comando (si pertenece al kittenspace) va al final: al cerrarla,
    este proceso puede morir."""
    kw = os.environ.get("KITTY_WINDOW_ID")
    ids = [w[2]["id"] for w in live_windows(name)]
    ids.sort(key=lambda i: str(i) == kw)  # False primero, la propia al final
    for i in ids:
        subprocess.run(["kitty", "@", "close-window", f"--match=id:{i}"], check=False)
    return len(ids)


def _focus_existing(name, matches, keep):
    """--goto idempotente: si el kittenspace ya tiene ventanas vivas, las
    enfoca en vez de abrir una copia."""
    primary = pick_primary_live(matches)
    target_os = primary[0]["id"]
    n = len(matches)
    if current_os_window_id() == target_os:
        print(f"\u2714 '{name}' ya está abierto en esta ventana ({n} ventana(s) viva(s))")
        return
    subprocess.run(["kitty", "@", "focus-window", f"--match=id:{primary[2]['id']}"],
                   check=False)
    if not keep:
        subprocess.run(["kitty", "@", "close-os-window", "--self"], check=False)
    print(f"\u2714 '{name}' ya estaba abierto ({n} ventana(s) viva(s)), enfocado "
          f"(usa --force para abrir otra copia)"
          f"{' (ventana anterior mantenida, --keep)' if keep else ''}")


# --------------------------------------------------------------- --kill ---
def cmd_kill(args):
    p = make_parser("--kill", "Borra un kittenspace por completo (irreversible).")
    p.add_argument("ref", metavar="ktsp@name")
    p.add_argument("-y", "--yes", action="store_true", help="no pedir confirmación")
    ns = p.parse_args(args)
    name = space_name_from_ref(ns.ref)

    repo, persist = find_space_repo(name)
    if repo is None:
        die(f"'{name}' no existía en ningún lado")

    ad = active_dir(name)
    tags = _space_tags(repo, name)
    live = len(live_windows(name))
    print(f"Se va a eliminar '{name}' ({'persistente' if persist else 'efímero'}):")
    print(f"  - la rama con todo su historial y {len(tags)} tag(s) de imagen/snapshot")
    if os.path.isdir(ad):
        print("  - su worktree activo (está despierto)")
    if live:
        print(f"  - OJO: tiene {live} ventana(s) viva(s); NO se cierran")
    print("Es irreversible.")
    if not confirm("¿Continuar? [y/N] ", ns.yes):
        die("cancelado, no se borró nada")

    with space_lock(name):
        if os.path.isdir(ad):
            git_c(repo, "worktree", "remove", ad, "--force", check=False)
        for t in _space_tags(repo, name):
            git_c(repo, "tag", "-d", t, check=False)
        git_c(repo, "branch", "-D", name, check=False)
        git_c(repo, "reflog", "expire", "--expire=now", "--all", check=False)
        git_c(repo, "gc", "--prune=now", check=False)

    print(f"\u2714 kittenspace '{name}' eliminado por completo "
          f"(rama + tags + worktree activo + gc del repo)")


# ------------------------------------------------------------- --rename ---
def cmd_rename(args):
    p = make_parser("--rename", "Renombra un kittenspace (rama, tags y worktree activo).")
    p.add_argument("ref", metavar="ktsp@old")
    p.add_argument("new", metavar="new")
    ns = p.parse_args(args)

    old = space_name_from_ref(ns.ref)
    new = ns.new[len("ktsp@"):] if ns.new.startswith("ktsp@") else ns.new
    validate_name(new)
    if old == new:
        die("el nombre nuevo es igual al actual")
    repo, _ = find_space_repo(old)
    if repo is None:
        die(f"no existe el kittenspace '{old}'")
    if find_space_repo(new)[0] is not None:
        die(f"ya existe un kittenspace llamado '{new}'")

    with space_lock(old, new):
        if find_space_repo(new)[0] is not None:
            die(f"ya existe un kittenspace llamado '{new}'")
        old_ad, new_ad = active_dir(old), active_dir(new)
        moved = False
        if os.path.isdir(old_ad):
            if os.path.exists(new_ad):
                die(f"ya existe {new_ad}")
            git_c_or_die(repo, "worktree", "move", old_ad, new_ad)
            moved = True

        result = subprocess.run(["git", "-C", repo, "branch", "-m", old, new],
                                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        if result.returncode != 0:
            if moved:
                git_c(repo, "worktree", "move", new_ad, old_ad, check=False)
            die(f"git branch -m falló: {result.stderr.decode(errors='replace').strip()}")

        n_tags = 0
        for prefix in ("img", "snap"):
            out = git_c(repo, "tag", "--list", f"{prefix}/{old}/*", capture=True)
            for t in (x.strip() for x in out.splitlines()):
                if not t:
                    continue
                suffix = t[len(f"{prefix}/{old}/"):]
                git_c(repo, "tag", f"{prefix}/{new}/{suffix}", t)
                git_c(repo, "tag", "-d", t)
                n_tags += 1

    print(f"\u2714 '{old}' renombrado a '{new}' ({n_tags} tag(s) movidos"
          f"{', worktree activo movido' if moved else ''})")
    live = len(live_windows(old))
    if live:
        eprint(f"kittenspace: aviso: {live} ventana(s) viva(s) conservan "
               f"{ENV_NAME_KEY}={old}; ciérralas y vuelve con --goto ktsp@{new}")


# -------------------------------------------------------------- --scrub ---
def _git_bytes(repo, *args, input_bytes=None, env=None):
    return subprocess.check_output(["git", "-C", repo, *args], input=input_bytes,
                                   env=env, stderr=subprocess.DEVNULL)


def _scrub_scan(repo, name, keep_env):
    """(revs, allowed, removed). `allowed` = claves de env declaradas al crear
    el kittenspace (primer commit) + --keep-env. `removed` = {commit: [claves
    de env no declaradas]} en el historial. Nunca incluye valores."""
    revs = _git_bytes(repo, "rev-list", "--reverse", "--first-parent", name).decode().split()
    if not revs:
        return [], set(), {}
    allowed = set(keep_env)
    raw = read_branch_file(repo, revs[0], "metadata.json")
    if raw:
        try:
            first = json.loads(raw)
            if isinstance(first, dict) and isinstance(first.get("env"), dict):
                allowed |= set(first["env"])
        except ValueError:
            pass
    removed = {}
    for c in revs:
        raw = read_branch_file(repo, c, "metadata.json")
        if not raw:
            continue
        try:
            data = json.loads(raw)
        except ValueError:
            continue
        if isinstance(data, dict) and isinstance(data.get("env"), dict):
            extra = sorted(set(data["env"]) - allowed)
            if extra:
                removed[c] = extra
    return revs, allowed, removed


def _scrub_rewrite(repo, revs, allowed):
    """Reescribe la rama commit a commit filtrando metadata.json.env; conserva
    autor, fechas y mensajes. Devuelve {commit_viejo: commit_nuevo}."""
    mapping = {}
    parent = None
    for c in revs:
        new_entries = []
        for line in _git_bytes(repo, "ls-tree", c).decode().splitlines():
            meta, fname = line.split("\t", 1)
            mode, typ, sha = meta.split()
            if fname == "metadata.json":
                try:
                    data = json.loads(_git_bytes(repo, "cat-file", "blob", sha))
                    if isinstance(data, dict) and isinstance(data.get("env"), dict):
                        data["env"] = {k: v for k, v in data["env"].items() if k in allowed}
                        blob = json.dumps(data, indent=2, sort_keys=True).encode()
                        sha = _git_bytes(repo, "hash-object", "-w", "--stdin",
                                         input_bytes=blob).decode().strip()
                except ValueError:
                    pass
            new_entries.append(f"{mode} {typ} {sha}\t{fname}")
        tree = _git_bytes(repo, "mktree",
                          input_bytes=("\n".join(new_entries) + "\n").encode()).decode().strip()
        info = _git_bytes(repo, "log", "-1",
                          "--format=%an%x00%ae%x00%aI%x00%cn%x00%ce%x00%cI%x00%B",
                          c).decode()
        an, ae, a_date, cn, ce, c_date, msg = info.split("\0", 6)
        env = dict(os.environ,
                   GIT_AUTHOR_NAME=an, GIT_AUTHOR_EMAIL=ae, GIT_AUTHOR_DATE=a_date,
                   GIT_COMMITTER_NAME=cn, GIT_COMMITTER_EMAIL=ce, GIT_COMMITTER_DATE=c_date)
        cargs = ["commit-tree", tree] + (["-p", parent] if parent else []) + ["-F", "-"]
        new = _git_bytes(repo, *cargs, input_bytes=(msg.rstrip("\n") + "\n").encode(),
                         env=env).decode().strip()
        mapping[c] = new
        parent = new
    return mapping


def scrub_space(name, keep_env, dry_run, assume_yes):
    repo, _ = find_space_repo(name)
    if repo is None:
        die(f"no existe el kittenspace '{name}'")
    revs, allowed, removed = _scrub_scan(repo, name, keep_env)
    if not removed:
        print(f"'{name}': nada que limpiar")
        return
    keys = sorted({k for ks in removed.values() for k in ks})
    shown = ", ".join(keys[:12]) + ("…" if len(keys) > 12 else "")
    print(f"'{name}': {len(removed)} commit(s) con env no declarado "
          f"({len(keys)} clave(s): {shown})")
    print(f"  se conservan: {', '.join(sorted(allowed)) or '(ninguna)'}")
    if dry_run:
        return
    if not confirm(f"¿Reescribir la historia de '{name}'? Es irreversible [y/N] ", assume_yes):
        print("  omitido")
        return

    with space_lock(name):
        revs, allowed, removed = _scrub_scan(repo, name, keep_env)
        if not removed:
            print(f"'{name}': nada que limpiar")
            return
        mapping = _scrub_rewrite(repo, revs, allowed)
        old_tip, new_tip = revs[-1], mapping[revs[-1]]
        git_c(repo, "update-ref", f"refs/heads/{name}", new_tip, old_tip)
        for t in _space_tags(repo, name):
            old = _git_bytes(repo, "rev-parse", f"{t}^{{commit}}").decode().strip()
            if old in mapping:
                git_c(repo, "tag", "-f", t, mapping[old])
        ad = active_dir(name)
        if os.path.isdir(ad):
            _run_git(["-C", ad, "reset", "-q", "--hard"])
        git_c(repo, "reflog", "expire", "--expire=now", "--all", check=False)
        git_c(repo, "gc", "--prune=now", "-q", check=False)
    print(f"\u2714 '{name}' limpiado: {len(revs)} commit(s) reescritos, env histórico eliminado")


def cmd_scrub(args):
    p = make_parser("--scrub",
                    "Elimina del historial el env no declarado (p. ej. env completo "
                    "guardado por versiones viejas). Reescribe la historia de la rama.")
    p.add_argument("ref", nargs="?", metavar="ktsp@name")
    p.add_argument("--all", action="store_true", help="todos los kittenspaces")
    p.add_argument("--keep-env", type=csv_envnames, default=[], metavar="A,B",
                   help="claves extra a conservar")
    p.add_argument("--dry-run", action="store_true", help="solo informa")
    p.add_argument("-y", "--yes", action="store_true", help="no pedir confirmación")
    ns = p.parse_args(args)

    if ns.all and ns.ref:
        p.error("--all no se combina con un ktsp@name")
    if ns.all:
        names = list_all_spaces()
    elif ns.ref:
        names = [space_name_from_ref(ns.ref)]
    elif current_space_name():
        names = [validate_name(current_space_name())]
    else:
        p.error("indica ktsp@name o --all")
    if not names:
        print("no hay kittenspaces todavía")
        return
    for n in names:
        scrub_space(n, ns.keep_env, ns.dry_run, ns.yes)


# ------------------------------------------------------------- --doctor ---
def cmd_doctor(args):
    p = make_parser("--doctor", "Diagnostica la instalación y el estado de los kittenspaces.")
    p.add_argument("--fix", action="store_true",
                   help="aplica arreglos seguros (poda worktrees fantasma)")
    ns = p.parse_args(args)
    counts = {"warn": 0, "fail": 0}

    def ok(m):
        print(f"  \u2714 {m}")

    def warn(m):
        counts["warn"] += 1
        print(f"  ! {m}")

    def fail(m):
        counts["fail"] += 1
        print(f"  \u2718 {m}")

    print("Entorno")
    try:
        out = subprocess.check_output(["git", "--version"]).decode().strip()
        parts = out.split()[2].split(".")
        good = (int(parts[0]), int(parts[1])) >= MIN_GIT_VERSION
        (ok if good else fail)(f"{out} (se necesita >= {MIN_GIT_VERSION[0]}.{MIN_GIT_VERSION[1]})")
    except Exception:
        fail("no encuentro git o no pude leer su versión")
    if shutil.which("kitty") is None:
        warn("'kitty' no está en PATH")
    else:
        ok("kitty en PATH")
    if os.environ.get("KITTY_WINDOW_ID") is None:
        warn("no estás dentro de una ventana de kitty: no pude comprobar el control remoto")
    elif kitty_ls() is None:
        fail("'kitty @ ls' falla: ¿allow_remote_control yes en kitty.conf?")
    else:
        ok("el control remoto de kitty responde")
    if shutil.which("fzf") is None:
        print("  · fzf no instalado (opcional, para --list -f)")
    dsh = os.environ.get("KITTY_SET_SHELL_DEFAULT")
    if dsh:
        (ok if shutil.which(dsh) else fail)(f"KITTY_SET_SHELL_DEFAULT={dsh}")

    print("Almacenamiento")
    litter = os.path.join(HOME, ".local", "tmp-litter")
    if not os.path.isdir(litter):
        warn(f"{litter} no existe: los efímeros irán a disco normal (ver config-kitten-shell.sh)")
    elif not os.path.ismount(litter):
        warn(f"{litter} no es un tmpfs montado: los efímeros NO se limpian solos al reiniciar")
    else:
        u = shutil.disk_usage(litter)
        pct = u.used * 100 // u.total if u.total else 0
        (warn if pct >= 80 else ok)(
            f"tmpfs montado: {_human(u.used)} de {_human(u.total)} ({pct}%)")

    for label, repo in (("persistente", PERSIST_ROOT), ("efímero", EPHEMERAL_ROOT)):
        if not os.path.isdir(os.path.join(repo, ".git")):
            print(f"  · repo {label}: aún no existe (se crea con --new)")
            continue
        stale, cur = [], None
        for line in git_c(repo, "worktree", "list", "--porcelain", capture=True).splitlines():
            if line.startswith("worktree "):
                cur = line[len("worktree "):]
            elif line.startswith("prunable") and cur:
                stale.append(cur)
        if stale:
            warn(f"repo {label}: {len(stale)} worktree(s) fantasma")
            if ns.fix:
                git_c(repo, "worktree", "prune", check=False)
                ok("  podados (--fix)")
            else:
                print("      arreglo: --doctor --fix")
        else:
            ok(f"repo {label}: sin worktrees fantasma")
        out = git_c(repo, "branch", "--list", "--format=%(refname:short)", capture=True)
        for n in (x.strip() for x in out.splitlines()):
            if n and name_problem(n):
                warn(f"repo {label}: rama con nombre inválido '{n}'")

    if os.path.isdir(ACTIVE_ROOT):
        for d in sorted(os.listdir(ACTIVE_ROOT)):
            if find_space_repo(d)[0] is None:
                warn(f"worktree activo huérfano (la rama ya no existe): {os.path.join(ACTIVE_ROOT, d)}")

    print("Kittenspaces")
    names = list_all_spaces()
    if not names:
        print("  · ninguno todavía")
    for n in names:
        repo, _ = find_space_repo(n)
        _revs, _allowed, removed = _scrub_scan(repo, n, [])
        if removed:
            warn(f"'{n}': historial con env no declarado en {len(removed)} commit(s) "
                 f"→ kittenspace --scrub ktsp@{n}")
        else:
            ok(f"'{n}': sin env no declarado")

    print(f"\n{counts['fail']} error(es), {counts['warn']} aviso(s)")
    sys.exit(1 if counts["fail"] else 0)


# ---------------------------------------------------------------- --list ---
def _live_counts():
    tree = kitty_ls()
    if tree is None:
        return None
    counts = {}
    for _o, _t, win in iter_windows(tree):
        n = (win.get("env") or {}).get(ENV_NAME_KEY)
        if n:
            counts[n] = counts.get(n, 0) + 1
    return counts


def cmd_list(args):
    p = make_parser("--list", "Lista los kittenspaces conocidos.")
    p.add_argument("-f", "--fzf", action="store_true",
                   help="selector interactivo (fzf) y --goto al elegido")
    p.add_argument("--names", action="store_true",
                   help="solo los nombres, uno por línea (para scripts/completions)")
    ns, rest = p.parse_known_args(args)
    if ns.fzf:
        _do_fzf_pick(rest)
        return
    if rest:
        p.error(f"argumentos no reconocidos: {' '.join(rest)}")

    names = list_all_spaces()
    if ns.names:
        if names:
            print("\n".join(names))
        return
    if not names:
        print("no hay kittenspaces todavía (usa --new para crear uno)")
        return

    live = _live_counts()
    for name in names:
        repo, persist = find_space_repo(name)
        awake = os.path.isdir(active_dir(name))
        data = {}
        try:
            if awake:
                data = load_json(os.path.join(active_dir(name), "metadata.json"))
            else:
                raw = read_branch_file(repo, name, "metadata.json") if repo else None
                data = json.loads(raw) if raw else {}
        except Exception:
            data = {}
        roots = {}
        for d in [data.get("cwd")] + [w.get("dir") for w in data.get("windows", [])]:
            info = detect_git_info(d)
            if info:
                roots.setdefault(info["repo_root"], info)
        dirty = sum(1 for i in roots.values() if i.get("dirty"))
        scope = "persist " if persist else "efímero"
        state = "despierto" if awake else "dormido  "
        lv = "-" if live is None else str(live.get(name, 0))
        print(f"{name:<20} {scope} {state}  vivas={lv}  dirty={dirty}/{len(roots)}  "
              f"shell={data.get('shell', '?')}  cwd={data.get('cwd', '?')}")

    litter = os.path.join(HOME, ".local", "tmp-litter")
    if os.path.ismount(litter):
        u = shutil.disk_usage(litter)
        print(f"\ntmpfs {litter}: {_human(u.used)} de {_human(u.total)}")


# ---------------------------------------------------------- --completions --
CMD_OPTS = {
    "--new": ["--init-on", "--dir", "--persist", "--shell", "--env"],
    "--add": ["--dir", "--shell", "--env", "--tab", "--window"],
    "--remove": ["--dir"],
    "--goto": ["--keep", "--force", "--last-snap", "--snap", "--clean", "--relaunch-cmds"],
    "--savesnap": ["--main", "--layout", "--save-env"],
    "--rollback": [],
    "--tuto": ["--nosave", "--commit-all", "--ask", "--include-untracked",
               "--save-env", "--close"],
    "--kill": ["--yes"],
    "--rename": [],
    "--scrub": ["--all", "--keep-env", "--dry-run", "--yes"],
    "--doctor": ["--fix"],
    "--list": ["--fzf", "--names"],
    "--completions": ["bash", "zsh", "fish"],
}
REF_CMDS = ["--add", "--remove", "--goto", "--savesnap", "--rollback", "--tuto",
            "--kill", "--rename", "--scrub"]

_BASH_TPL = r'''# kittenspace — completions para bash (generado por: kittenspace --completions bash)
_kittenspace() {
    local line cur prev cmd opts
    local -a words
    line="${COMP_LINE:0:COMP_POINT}"
    cur="${line##* }"
    read -ra words <<< "$line"
    if [[ "$line" == *" " ]]; then prev="${words[${#words[@]}-1]}"; else prev="${words[${#words[@]}-2]}"; fi
    COMPREPLY=()
    if [ "${#words[@]}" -le 1 ] || { [ "${#words[@]}" -eq 2 ] && [[ "$line" != *" " ]]; }; then
        COMPREPLY=( $(compgen -W "@CMDS@" -- "$cur") )
        return 0
    fi
    cmd="${words[1]}"
    case "$prev" in
        --dir|--cwd|--init-on) COMPREPLY=( $(compgen -d -- "$cur") ); return 0 ;;
    esac
    if [[ "$cur" == ktsp@* ]]; then
        COMPREPLY=( $(compgen -W "$(kittenspace --list --names 2>/dev/null)" -- "${cur#ktsp@}") )
        return 0
    fi
    case "$cmd" in
@CASES@
    esac
    COMPREPLY=( $(compgen -W "$opts" -- "$cur") )
    case "$cmd" in
        @REFS@) [[ -z "$cur" || "ktsp@" == "$cur"* ]] && COMPREPLY+=("ktsp@") ;;
    esac
    return 0
}
complete -F _kittenspace kittenspace
'''

_ZSH_TPL = r'''#compdef kittenspace
# kittenspace — completions para zsh (generado por: kittenspace --completions zsh)
_kittenspace() {
    local -a cmds opts names
    cmds=(@CMDS@)
    if (( CURRENT == 2 )); then
        compadd -- $cmds
        return
    fi
    if [[ $words[CURRENT-1] == (--dir|--cwd|--init-on) ]]; then
        _files -/
        return
    fi
    if [[ $PREFIX == ktsp@* ]]; then
        names=(${(f)"$(kittenspace --list --names 2>/dev/null)"})
        compadd -- ${names/#/ktsp@}
        return
    fi
    case $words[2] in
@CASES@
    esac
    compadd -- $opts
    case $words[2] in
        @REFS@) compadd -S '' -- ktsp@ ;;
    esac
}
compdef _kittenspace kittenspace
'''

_FISH_TPL = r'''# kittenspace — completions para fish (generado por: kittenspace --completions fish)
function __ks_cmd
    set -l t (commandline -opc)
    test (count $t) -ge 2; and test "$t[2]" = "$argv[1]"
end
function __ks_ref_cmd
    set -l t (commandline -opc)
    test (count $t) -ge 2; and contains -- "$t[2]" @REFS_FISH@
end
function __ks_dir_arg
    set -l t (commandline -opc)
    contains -- "$t[-1]" --dir --cwd --init-on
end
function __ks_names
    kittenspace --list --names 2>/dev/null | string replace -r '^' 'ktsp@'
end
complete -c kittenspace -f
complete -c kittenspace -n 'test (count (commandline -opc)) -eq 1' -a '@CMDS@'
complete -c kittenspace -n '__ks_dir_arg' -a '(__fish_complete_directories (commandline -ct))'
complete -c kittenspace -n '__ks_ref_cmd; and not __ks_dir_arg' -a '(__ks_names)'
@PERCMD@
'''


def render_completions(shell):
    cmds = " ".join(COMMANDS)
    refs = "|".join(REF_CMDS)
    if shell == "bash":
        cases = "\n".join(f'        {c}) opts="{" ".join(o)}" ;;' for c, o in CMD_OPTS.items())
        return (_BASH_TPL.replace("@CMDS@", cmds).replace("@CASES@", cases)
                .replace("@REFS@", refs))
    if shell == "zsh":
        cases = "\n".join(f'        {c}) opts=({" ".join(o)}) ;;' for c, o in CMD_OPTS.items())
        return (_ZSH_TPL.replace("@CMDS@", cmds).replace("@CASES@", cases)
                .replace("@REFS@", refs))
    lines = []
    for c, opts in CMD_OPTS.items():
        for o in opts:
            if o.startswith("--"):
                lines.append(f"complete -c kittenspace -n '__ks_cmd {c}' -l {o[2:]}")
            else:
                lines.append(f"complete -c kittenspace -n '__ks_cmd {c}' -a '{o}'")
    return (_FISH_TPL.replace("@CMDS@", cmds).replace("@REFS_FISH@", " ".join(REF_CMDS))
            .replace("@PERCMD@", "\n".join(lines)))


def cmd_completions(args):
    p = make_parser("--completions", "Imprime el script de completions para tu shell.")
    p.add_argument("shell", choices=["bash", "zsh", "fish"])
    ns = p.parse_args(args)
    sys.stdout.write(render_completions(ns.shell))


# ------------------------------------------------------------------ main --
COMMANDS = {
    "--new": cmd_new,
    "--add": cmd_add,
    "--remove": cmd_remove,
    "--goto": cmd_goto,
    "--savesnap": cmd_savesnap,
    "--rollback": cmd_rollback,
    "--tuto": cmd_tuto,
    "--kill": cmd_kill,
    "--list": cmd_list,
    "--rename": cmd_rename,
    "--scrub": cmd_scrub,
    "--doctor": cmd_doctor,
    "--completions": cmd_completions,
}

USAGE = (
    "Uso:\n"
    "  kittenspace --new <name>|--init-on DIR [--dir DIR] [--persist] "
    "[--shell S] [--env K=V]...\n"
    "  kittenspace --add ktsp@name --dir DIR [--shell S] [--env K=V]... "
    "[--tab|--window]\n"
    "  kittenspace --remove ktsp@name --dir DIR\n"
    "  kittenspace --goto ktsp@name|/ruta [--keep] [--force] "
    "[--last-snap [--snap MATCH] [--clean] [--relaunch-cmds]]\n"
    "  kittenspace --savesnap [ktsp@name] [--main [--save-env A,B]|--layout]\n"
    "  kittenspace --rollback [ktsp@name]\n"
    "  kittenspace --tuto [ktsp@name] [--nosave|--commit-all|--ask] "
    "[--include-untracked] [--save-env A,B] [--close]\n"
    "  kittenspace --kill ktsp@name [--yes]\n"
    "  kittenspace --rename ktsp@old new\n"
    "  kittenspace --scrub [ktsp@name|--all] [--keep-env A,B] [--dry-run] [--yes]\n"
    "  kittenspace --doctor [--fix]\n"
    "  kittenspace --list [-f|--fzf|--names]\n"
    "  kittenspace --completions bash|zsh|fish\n"
    "\n"
    "Ayuda de cada comando: kittenspace <--comando> --help\n"
)


def main(argv):
    args = argv[1:]
    if args and args[0] in ("-h", "--help"):
        print(USAGE)
        sys.exit(0)
    if not args or args[0] not in COMMANDS:
        eprint(USAGE)
        sys.exit(1)
    try:
        COMMANDS[args[0]](args[1:])
    except subprocess.CalledProcessError as e:
        cmd_str = " ".join(str(c) for c in e.cmd) if isinstance(e.cmd, (list, tuple)) else str(e.cmd)
        die(f"comando falló inesperadamente: {cmd_str} (exit {e.returncode}). "
            f"Esto es un bug o un estado corrupto — revisá con "
            f"'git -C ~/.local/kittenspaces worktree list' / "
            f"'git -C ~/.local/tmp-litter/kittenspaces worktree list'.")


if __name__ == "__main__":
    main(sys.argv)
