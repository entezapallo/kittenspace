#!/usr/bin/env bash
# config-kitten-shell.sh
#
# Instala/actualiza el kitten set-shell en ~/.config/kitty:
#   - copia set-shell.py
#   - agrega los binds necesarios a kitty.conf (solo si no existen)
#   - crea ~/.local/tmp-litter y lo registra como tmpfs en /etc/fstab (sudo, una vez)
#   - monta el tmpfs y recarga la config de kitty
#
# Uso:
#   ./config-kitten-shell.sh [--source-dir DIR] [--default-shell NOMBRE]
#                            [--tmpfs-size TAM] [--dry-run]   (TAM por defecto: 64M)
#
# Se puede correr varias veces sin duplicar nada (idempotente).

set -euo pipefail

SOURCE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
KITTY_DIR="${HOME}/.config/kitty"
KITTY_CONF="${KITTY_DIR}/kitty.conf"
KITTEN_NAME="set-shell.py"
LITTER_DIR="${HOME}/.local/tmp-litter"
FSTAB_MARK="# kitty-set-shell tmpfs (config-kitten-shell.sh)"
DEFAULT_SHELL=""
TMPFS_SIZE="64M"
DRY_RUN=0

usage() {
    grep '^#' "$0" | sed -n '2,20p' | sed 's/^# \{0,1\}//'
}

while [ $# -gt 0 ]; do
    case "$1" in
        --source-dir)
            SOURCE_DIR="$2"; shift 2 ;;
        --default-shell)
            DEFAULT_SHELL="$2"; shift 2 ;;
        --tmpfs-size)
            TMPFS_SIZE="$2"; shift 2 ;;
        --dry-run)
            DRY_RUN=1; shift ;;
        -h|--help)
            usage; exit 0 ;;
        *)
            echo "config-kitten-shell: opción desconocida: $1" >&2
            usage; exit 1 ;;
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
step "1/5 Verificando kitten fuente"
KITTEN_SRC="${SOURCE_DIR}/${KITTEN_NAME}"
if [ ! -f "$KITTEN_SRC" ]; then
    echo "No encuentro ${KITTEN_SRC}. Usa --source-dir para indicar dónde está ${KITTEN_NAME}." >&2
    exit 1
fi
log "encontrado: ${KITTEN_SRC}"

if ! command -v python3 >/dev/null 2>&1; then
    echo "python3 no está en PATH; el kitten no podrá correr." >&2
    exit 1
fi
python3 -c "import py_compile,sys; py_compile.compile(sys.argv[1], doraise=True)" "$KITTEN_SRC"
log "sintaxis Python OK"

if ! command -v kitty >/dev/null 2>&1; then
    echo "Aviso: 'kitty' no está en PATH en esta shell; igual continúo con la instalación." >&2
fi

# ---------------------------------------------------------------------
step "2/5 Instalando kitten en ${KITTY_DIR}"
run mkdir -p "$KITTY_DIR"
if [ -f "${KITTY_DIR}/${KITTEN_NAME}" ] && cmp -s "$KITTEN_SRC" "${KITTY_DIR}/${KITTEN_NAME}"; then
    log "ya estaba instalado y es idéntico, no se toca"
else
    run cp "$KITTEN_SRC" "${KITTY_DIR}/${KITTEN_NAME}"
    [ "$DRY_RUN" -eq 0 ] && log "copiado a ${KITTY_DIR}/${KITTEN_NAME}"
fi
run chmod +x "${KITTY_DIR}/${KITTEN_NAME}"

# ---------------------------------------------------------------------
step "3/5 Actualizando kitty.conf (idempotente)"
touch "$KITTY_CONF" 2>/dev/null || true

add_line_if_missing() {
    local line="$1"
    if [ -f "$KITTY_CONF" ] && grep -qxF "$line" "$KITTY_CONF"; then
        log "ya existe: $line"
        return
    fi
    if [ "$DRY_RUN" -eq 1 ]; then
        log "[dry-run] agregaría: $line"
    else
        printf '%s\n' "$line" >> "$KITTY_CONF"
        log "agregado: $line"
    fi
}

if [ -n "$DEFAULT_SHELL" ]; then
    add_line_if_missing "env KITTY_SET_SHELL_DEFAULT=${DEFAULT_SHELL}"
fi

if ! grep -q '^# --- set-shell kitten' "$KITTY_CONF" 2>/dev/null; then
    if [ "$DRY_RUN" -eq 1 ]; then
        log "[dry-run] agregaría bloque de binds set-shell"
    else
        {
            echo ""
            echo "# --- set-shell kitten: nuevas tabs/ventanas usan la shell resuelta ---"
            echo "map kitty_mod+enter launch --type=window kitty +kitten set-shell.py --resolve"
            echo "map kitty_mod+t launch --type=tab kitty +kitten set-shell.py --resolve"
            echo "map kitty_mod+n launch --type=os-window kitty +kitten set-shell.py --resolve"
        } >> "$KITTY_CONF"
        log "bloque de binds agregado"
    fi
else
    log "bloque de binds ya presente, no se duplica"
fi

# ---------------------------------------------------------------------
step "4/5 Configurando ${LITTER_DIR} como tmpfs (se limpia solo en cada boot)"
run mkdir -p "$LITTER_DIR"

case "$TMPFS_SIZE" in
    *[!0-9KkMmGg%]*|"") echo "config-kitten-shell: --tmpfs-size inválido: ${TMPFS_SIZE}" >&2; exit 1 ;;
esac

if grep -qF "$LITTER_DIR" /etc/fstab 2>/dev/null; then
    # ya hay entrada: solo se ajusta size= (antes quedaba fijo en lo que
    # hubiera escrito una versión vieja del script, p. ej. 4M)
    if grep -F "$LITTER_DIR" /etc/fstab | grep -qE "size=${TMPFS_SIZE}([,[:space:]]|$)"; then
        log "entrada de /etc/fstab ya tiene size=${TMPFS_SIZE}"
    else
        log "actualizando size= a ${TMPFS_SIZE} en la entrada existente de /etc/fstab"
        run sudo sed -i "\|${LITTER_DIR}|s/size=[^, \t]*/size=${TMPFS_SIZE}/" /etc/fstab
    fi
    if mountpoint -q "$LITTER_DIR" 2>/dev/null; then
        run sudo mount -o "remount,size=${TMPFS_SIZE}" "$LITTER_DIR"
        log "remontado con size=${TMPFS_SIZE}"
    else
        run sudo mount "$LITTER_DIR"
    fi
elif mountpoint -q "$LITTER_DIR" 2>/dev/null; then
    log "${LITTER_DIR} ya está montado (sin entrada en fstab), no se toca"
else
    UID_N="$(id -u)"
    GID_N="$(id -g)"
    FSTAB_LINE="tmpfs  ${LITTER_DIR}  tmpfs  rw,nosuid,nodev,size=${TMPFS_SIZE},mode=0700,uid=${UID_N},gid=${GID_N}  0  0"
    log "requiere sudo para escribir en /etc/fstab y montar"
    if [ "$DRY_RUN" -eq 1 ]; then
        log "[dry-run] agregaría a /etc/fstab: ${FSTAB_LINE}"
        log "[dry-run] correría: sudo mount ${LITTER_DIR}"
    else
        printf '%s\n%s\n' "$FSTAB_MARK" "$FSTAB_LINE" | sudo tee -a /etc/fstab >/dev/null
        sudo mount "$LITTER_DIR"
        log "agregado a /etc/fstab y montado"
    fi
fi

# ---------------------------------------------------------------------
step "5/5 Recargando configuración de kitty"
if [ "$DRY_RUN" -eq 1 ]; then
    log "[dry-run] correría: kitty @ load-config"
elif command -v kitty >/dev/null 2>&1; then
    if kitty @ load-config 2>/dev/null; then
        log "kitty @ load-config OK"
    else
        log "no se pudo recargar automáticamente (¿allow_remote_control yes en kitty.conf? ¿kitty corriendo?)"
        log "recarga manual: dentro de kitty, presiona ctrl+shift+F5, o reinicia kitty"
    fi
else
    log "'kitty' no disponible en PATH; recarga manualmente"
fi

echo ""
echo "Listo. Prueba con:"
echo "  kitty +kitten set-shell.py session bash"
echo "  kitty +kitten set-shell.py window  reset"
