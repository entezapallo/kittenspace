#!/usr/bin/env bash
# install_kittenspace.sh
#
# Instala/actualiza kittenspace en ~/.config/kitty a partir de EXACTAMENTE
# dos archivos fuente:
#   - kittenspace.py   (el kitten real: toda la lógica y validaciones)
#   - kittenspace       (commandfile de ruteo puro, multi-call)
#
# Los alias kittenspace@new / @add / @list / @goto NO son archivos aparte:
# el instalador los crea como symlinks al mismo commandfile.
#
# Uso:
#   ./install_kittenspace.sh [--source-dir DIR] [--with-binds] [--dry-run]

set -euo pipefail

SOURCE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
KITTY_DIR="${HOME}/.config/kitty"
KITTY_CONF="${KITTY_DIR}/kitty.conf"
KITTEN_NAME="kittenspace.py"
WRAPPER_NAME="kittenspace"
AT_ALIASES="kittenspace@new kittenspace@add kittenspace@list kittenspace@goto"
MIN_GIT_MAJOR=2
MIN_GIT_MINOR=42
WITH_BINDS=0
DRY_RUN=0

while [ $# -gt 0 ]; do
    case "$1" in
        --source-dir) SOURCE_DIR="$2"; shift 2 ;;
        --with-binds) WITH_BINDS=1; shift ;;
        --dry-run) DRY_RUN=1; shift ;;
        -h|--help)
            grep '^#' "$0" | sed -n '2,15p' | sed 's/^# \{0,1\}//'
            exit 0 ;;
        *)
            echo "install_kittenspace: opción desconocida: $1" >&2
            exit 1 ;;
    esac
done

log()  { printf '  %s\n' "$*"; }
step() { printf '\n== %s ==\n' "$*"; }
run()  {
    if [ "$DRY_RUN" -eq 1 ]; then
        log "[dry-run] $*"
    else
        "$@"
    fi
}

# ---------------------------------------------------------------------
step "1/3 Verificando git y los dos archivos fuente"

if ! command -v git >/dev/null 2>&1; then
    echo "kittenspace necesita git y no está en PATH." >&2
    exit 1
fi
GIT_VERSION_RAW="$(git --version | awk '{print $3}')"
GIT_MAJOR="$(echo "$GIT_VERSION_RAW" | cut -d. -f1)"
GIT_MINOR="$(echo "$GIT_VERSION_RAW" | cut -d. -f2)"
if [ "$GIT_MAJOR" -lt "$MIN_GIT_MAJOR" ] || \
   { [ "$GIT_MAJOR" -eq "$MIN_GIT_MAJOR" ] && [ "$GIT_MINOR" -lt "$MIN_GIT_MINOR" ]; }; then
    echo "kittenspace necesita git >= ${MIN_GIT_MAJOR}.${MIN_GIT_MINOR} (usa 'worktree add --orphan')." >&2
    echo "Tenés ${GIT_VERSION_RAW}. Actualiza git antes de instalar." >&2
    exit 1
fi
log "git ${GIT_VERSION_RAW} OK (>= ${MIN_GIT_MAJOR}.${MIN_GIT_MINOR})"

KITTEN_SRC="${SOURCE_DIR}/${KITTEN_NAME}"
WRAPPER_SRC="${SOURCE_DIR}/${WRAPPER_NAME}"
for f in "$KITTEN_SRC" "$WRAPPER_SRC"; do
    if [ ! -f "$f" ]; then
        echo "No encuentro ${f}. Usa --source-dir para indicar la carpeta correcta." >&2
        exit 1
    fi
done
log "encontrados: ${KITTEN_SRC}, ${WRAPPER_SRC}"

if ! command -v python3 >/dev/null 2>&1; then
    echo "python3 no está en PATH; kittenspace no podrá correr." >&2
    exit 1
fi
python3 -c "import py_compile,sys; py_compile.compile(sys.argv[1], doraise=True)" "$KITTEN_SRC"
log "sintaxis Python OK"
bash -n "$WRAPPER_SRC"
log "sintaxis del commandfile OK"

# ---------------------------------------------------------------------
step "2/3 Instalando en ${KITTY_DIR} (+ symlinks @new/@add/@list/@goto)"
run mkdir -p "$KITTY_DIR"

install_if_changed() {
    local src="$1" dst="$2"
    if [ -f "$dst" ] && [ ! -L "$dst" ] && cmp -s "$src" "$dst"; then
        log "$(basename "$dst") ya estaba instalado y es idéntico, no se toca"
    else
        run cp "$src" "$dst"
        [ "$DRY_RUN" -eq 0 ] && log "copiado a ${dst}"
    fi
    run chmod +x "$dst"
}

install_if_changed "$KITTEN_SRC" "${KITTY_DIR}/${KITTEN_NAME}"
install_if_changed "$WRAPPER_SRC" "${KITTY_DIR}/${WRAPPER_NAME}"

for alias in $AT_ALIASES; do
    target="${KITTY_DIR}/${alias}"
    if [ -L "$target" ] && [ "$(readlink "$target")" = "$WRAPPER_NAME" ]; then
        log "${alias} ya es symlink correcto, no se toca"
    else
        run rm -f "$target"
        run ln -s "$WRAPPER_NAME" "$target"
        log "symlink creado: ${alias} -> ${WRAPPER_NAME}"
    fi
done

case ":${PATH}:" in
    *":${KITTY_DIR}:"*)
        log "PATH ya incluye ${KITTY_DIR}" ;;
    *)
        echo ""
        echo "  Aviso: ${KITTY_DIR} no está en tu PATH todavía."
        echo "    bash/zsh: export PATH=\"\$HOME/.config/kitty:\$PATH\""
        echo "    fish:     fish_add_path \$HOME/.config/kitty"
        echo "    elvish:   set paths = [\$@paths ~/.config/kitty]"
        echo ""
        ;;
esac

# ---------------------------------------------------------------------
step "3/3 Binds opcionales en kitty.conf"
# Ojo: kitty_mod+g ya es 'show_last_command_output' en kitty, por eso los
# binds propios usan ctrl+alt (cámbialos si chocan con tu entorno de escritorio).
BIND_GOTO="map ctrl+alt+g launch --type=overlay kittenspace --goto"
BIND_NEW="map ctrl+alt+n launch --type=overlay kittenspace --new"
if [ "$WITH_BINDS" -eq 1 ]; then
    touch "$KITTY_CONF" 2>/dev/null || true
    if grep -q '^# --- kittenspace: binds' "$KITTY_CONF" 2>/dev/null; then
        log "bloque de binds ya presente, no se duplica"
    elif [ "$DRY_RUN" -eq 1 ]; then
        log "[dry-run] agregaría bloque de binds de kittenspace"
    else
        {
            echo ""
            echo "# --- kittenspace: binds de conveniencia ---"
            echo "$BIND_GOTO"
            echo "$BIND_NEW"
        } >> "$KITTY_CONF"
        log "bloque de binds agregado a ${KITTY_CONF}"
    fi
else
    log "no se tocó kitty.conf. Si quieres binds, agrega a mano (o usa --with-binds):"
    log "  ${BIND_GOTO}"
    log "  ${BIND_NEW}"
fi
log "completions (opcional): eval \"\$(kittenspace --completions bash)\"   # o zsh / fish"
log "requisito: 'allow_remote_control yes' en kitty.conf (kittenspace usa 'kitty @')"
if [ -f "$KITTY_CONF" ] && ! grep -qE '^[[:space:]]*allow_remote_control[[:space:]]+(yes|socket|socket-only)' "$KITTY_CONF"; then
    echo "  Aviso: no encuentro 'allow_remote_control yes' en ${KITTY_CONF}." >&2
fi

echo ""
echo "Listo. Prueba con:"
echo "  kittenspace --new prueba --shell bash --dir \$HOME"
echo "  kittenspace@goto ktsp@prueba --keep"
