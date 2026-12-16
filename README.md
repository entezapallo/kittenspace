# 🐱 kittenspace <img src="https://thumb.wikimedia.org/wikipedia/commons/thumb/c/c0/Kisa.svg/330px-Kisa.svg.png" alt="kittenspace" height="200" align="right">

```
  /\_/\    ¡miau! soy tu espacio de trabajo.
 ( o.o )   me acuerdo de tu shell, tu carpeta, tus variables
  > ^ <    y de cómo tenías acomodadas las ventanas.
```

**Entornos de trabajo con nombre para [kitty](https://sw.kovidgoyal.net/kitty/).**
Un *kittenspace* es tu espacio de trabajo completo, un ovillo con todo
enredado adentro: la **shell**, el **directorio**, las **variables de entorno**,
las **ventanas** (tabs y splits) y hasta el **layout**. Todo guardado con
**historial real de versiones en git** 🧶

Armás tu entorno una vez, lo dormís cuando terminás, y mañana lo despertás
con un `--goto` y está todo como lo dejaste. Cero "¿dónde estaba abierto
ese terminal?". 😸

```bash
kittenspace --new tesis --dir ~/proyectos/tesis --persist   # 🐾 nace el gatito
kittenspace --add ktsp@tesis --dir ~/proyectos/tesis-datos --tab
kittenspace --goto ktsp@tesis                 # 😽 despierta con todo el entorno
kittenspace --savesnap ktsp@tesis --layout    # 📸 foto de cómo tenés las ventanas
kittenspace --tuto ktsp@tesis --close         # 😴 siesta (y cierra las ventanas)
```

> 🚧 **Estado:** el gatito ya tiene todas las garras, pero le falta pasar el
> **testing**. Se probó con un `kitty` simulado; falta validarlo en un kitty
> real (ver [Limitaciones conocidas](#-limitaciones-conocidas)).

## 🐟 Qué necesita para vivir

- **kitty** con `allow_remote_control yes` en `kitty.conf` (kittenspace maneja las ventanas con `kitty @`).
- **git ≥ 2.42** (usa `git worktree add --orphan`).
- **python3**.
- Opcionales: `fzf` (para elegir gatito con `--list -f`) y un tmpfs en
  `~/.local/tmp-litter`, el **arenero** 🪣 donde se limpian solos los
  kittenspaces efímeros en cada reinicio.

## 🏠 Adoptar a kittenspace (instalación)

```bash
./install_kittenspace.sh            # copia kittenspace.py + wrapper y crea los symlinks @
./install_kittenspace.sh --dry-run  # solo muestra qué haría, sin tocar nada
```

El instalador:

- verifica git y la sintaxis de los archivos fuente,
- instala `kittenspace.py` y el commandfile `kittenspace` en `~/.config/kitty`,
- crea los symlinks `kittenspace@new`, `@add`, `@list` y `@goto`,
- **no toca tu `kitty.conf`** salvo que pases `--with-binds` (agrega `ctrl+alt+g`
  para `--goto` y `ctrl+alt+n` para `--new`),
- te avisa si `~/.config/kitty` no está en tu `PATH` o si falta `allow_remote_control`.

### 🪣 El arenero (tmpfs, opcional)

```bash
./config-kitten-shell.sh --tmpfs-size 64M
```

Monta `~/.local/tmp-litter` como tmpfs (usa `sudo` para `/etc/fstab`). Es
idempotente, y si ya había una entrada con otro tamaño la actualiza. Este
script también instala el kitten `set-shell.py`.

### 😺 Completions (a mano, por ahora)

```bash
eval "$(kittenspace --completions bash)"   # o zsh / fish
```

El instalador todavía no las instala solo: agregá esa línea a tu
`.bashrc`/`.zshrc`, o guardá la salida en el directorio de completions de tu shell.

## 🧶 Cómo piensa un gatito (conceptos)

Cada kittenspace es una **rama huérfana** en uno de dos repos git:

| Tipo | Repo | Sobrevive al reinicio |
|---|---|---|
| 🏡 Persistente (`--persist`) | `~/.local/kittenspaces` | Sí |
| 🪣 Efímero (por defecto) | `~/.local/tmp-litter/kittenspaces` (tmpfs) | No: se va al arenero |

Mientras trabajás, el kittenspace está **despierto 😸**: tiene un worktree en
`~/.local/tmp-litter/kittenspaces-active/<name>/` con:

- `metadata.json`: `{shell, cwd, env, windows}`
- `snapshot.json`: el layout completo (solo si hubo `--savesnap --layout`)

Cada guardado es un commit con un tag liviano:

- `img/<name>/<timestamp>` → `--savesnap --main` (el estado vivo)
- `snap/<name>/<timestamp>` → `--savesnap --layout` (la foto de las ventanas)

**Hacerlo dormir 😴** (`--tuto`) desmonta el worktree pero conserva la rama y
todo su historial; `--goto` lo despierta de nuevo solito.

Para nombrar a un kittenspace existente se usa el prefijo `ktsp@`, por ejemplo
`ktsp@tesis`. Los nombres admiten letras, dígitos, `.`, `_` y `-` (máximo 64,
empezando con letra o dígito).

## 🐾 Comandos

| Comando | Qué hace |
|---|---|
| `--new <name> [--dir D] [--persist] [--shell S] [--env K=V]...` | 🍼 Nace un kittenspace. `--init-on DIR` le pone de nombre el del directorio. |
| `--add ktsp@x --dir D [--shell S] [--env K=V]... [--tab\|--window]` | 🧶 Le suma una ventana al entorno (split por defecto, o tab). |
| `--remove ktsp@x --dir D` | Le saca una ventana agregada. |
| `--goto ktsp@x\|ruta [--keep] [--force]` | 😽 Lo despierta en una ventana OS nueva. Si ya está abierto, **enfoca** la que existe (`--force` abre otra copia). Cierra la ventana actual salvo `--keep`. |
| `--goto ktsp@x --last-snap [--snap M] [--clean] [--relaunch-cmds]` | 📸 Recrea el último layout guardado. Abre la shell en cada `cwd`; `--relaunch-cmds` relanza también los comandos que corrían. |
| `--savesnap [ktsp@x] [--main [--save-env A,B]\|--layout]` | 📸 Guarda una versión: estado vivo (`--main`) o layout de tabs/splits (`--layout`). |
| `--rollback [ktsp@x]` | ⏪ Vuelve `metadata.json` a la última imagen `--main` (como commit nuevo). |
| `--tuto [ktsp@x] [--nosave\|--commit-all\|--ask] [--include-untracked] [--close]` | 😴 Siesta. `--close` cierra también sus ventanas vivas. |
| `--kill ktsp@x [--yes]` | 🪣 Al arenero: borra todo (rama, tags, worktree). Irreversible; pide confirmación. |
| `--rename ktsp@old new` | 🏷️ Le cambia el nombre (rama, tags y worktree activo). |
| `--scrub [ktsp@x\|--all] [--keep-env A,B] [--dry-run]` | 🧼 Lava del historial el env no declarado. **Reescribe la historia.** |
| `--doctor [--fix]` | 🩺 Veterinario: revisa instalación, arenero, worktrees fantasma y fugas de env. |
| `--list [-f\|--names]` | 😺😺😺 Pasa lista: estado, ventanas vivas, repos sucios. `-f` abre `fzf` para elegir. |
| `--completions bash\|zsh\|fish` | Imprime el script de completions. |

Cada comando tiene su propia ayuda: `kittenspace --goto --help`. También hay un
man page en `kittenspace.1` (el instalador no lo instala: `man ./kittenspace.1`).

### 🐈 Alias `@`

El mismo gatito contesta a distintos nombres vía symlink:
`kittenspace@new` = `kittenspace --new`, y lo mismo para `@add`, `@list` y `@goto`.

## 🔑 Variables de entorno

- **`KITTENSPACE_NAME`**: `--goto` se la pone a **todas** las ventanas que abre.
  Es el collar 🏷️ del gatito: identifica a qué kittenspace pertenece cada
  ventana y permite que `--savesnap`, `--tuto` y `--goto` encuentren sus
  ventanas vivas.
- **`KITTY_SET_SHELL_DEFAULT`**: shell por defecto de `--new` (si no, `bash`).

### 🙀 Cuidado con los secretos

kittenspace **nunca guarda el entorno completo**. En `metadata.json` solo van:

- las variables que declarás con `--env`, y
- las que pidas explícitamente con `--save-env A,B` al guardar.

Así no quedan tokens ni API keys en un repo git (que con `--persist` vive en
disco). Si venís de una versión anterior, `kittenspace --scrub --all --dry-run`
te cuenta qué historial tiene env no declarado.

## 🧹 Repos git ajenos

`--tuto --commit-all` y `--tuto --ask` detectan repos git con cambios sin
commitear en los directorios del kittenspace, para que no se te quede nada
colgado cuando lo dormís:

- `--commit-all`: lista los repos, pide confirmación y comitea **solo archivos
  ya trackeados** (`git add -u`).
- `--ask`: pregunta repo por repo (commit, `git stash` o no tocar).
- `--include-untracked` suma los archivos untracked (`add -A` / `stash -u`).
  Ojo con `.env`, claves, etc. 🙀

## 🔒 Un gatito a la vez (concurrencia)

Los comandos que escriben toman un lock por kittenspace
(`~/.local/tmp-litter/kittenspaces-locks/<name>.lock`). Dos comandos
simultáneos sobre el mismo kittenspace hacen fila; si el lock sigue ocupado
pasados 10 s, el segundo falla con un mensaje claro. Kittenspaces distintos no
se estorban entre sí.

## 🗂️ Qué hay en la caja

| Archivo | Rol |
|---|---|
| `kittenspace.py` | El kitten real: toda la lógica y las validaciones. |
| `kittenspace` | Commandfile de ruteo puro (multi-call): ejecuta `kitty +kitten kittenspace.py`. |
| `kittenspace.1` | Man page. |
| `install_kittenspace.sh` | Instalador (copia archivos, symlinks `@`, binds opcionales). |
| `config-kitten-shell.sh` | Instala `set-shell.py` y configura el arenero (tmpfs `~/.local/tmp-litter`). |

## 🩺 Si el gatito se porta mal

Primero, al veterinario: `kittenspace --doctor` revisa git, kitty, el control
remoto, el arenero y los worktrees huérfanos (`--doctor --fix` poda los fantasma 👻).

- **`kitty @ ls` falla** → falta `allow_remote_control yes` en `kitty.conf`, o
  estás fuera de una ventana de kitty.
- **"está siendo modificado por otro comando"** → otro `kittenspace` tiene el
  lock; reintentá, o fijate que no haya un comando colgado.
- **Los efímeros no se borran al reiniciar** → `~/.local/tmp-litter` no es un
  tmpfs montado; corré `config-kitten-shell.sh`.
- **`git worktree add` se niega a recrear una rama** → worktree fantasma tras
  un reinicio: `kittenspace --doctor --fix`.

```
 /\_/\
( =^.^= )  ¡hasta la próxima siesta! 💤
 (")_(")
```
