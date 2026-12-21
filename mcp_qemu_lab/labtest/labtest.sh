# labtest.sh — TAP 14 helper for labtest `tap` steps (POSIX sh). Shipped by qemu-lab to ${run.dir}.
#
#   . "$LABTEST_LIB"                     # prints "TAP version 14"; stdout now goes to stderr
#   lt_ok   "S0 baseline applied"
#   lt_fail "B outage observed" expected=">0 s" got="0 s"
#   lt_skip "M DoT forwarding" "lab egress blocks 853"
#   lt_todo "known issue" "reason"
#   lt_ok   "B self-healed" outage_s=13  # other key=value pairs → labtest.measure (numbers only)
#   lt_done                              # trailing plan 1..N
#
# The TAP stream is written to fd 3 (the original stdout), so output of tools the script runs cannot be
# mistaken for TAP.

exec 3>&1 1>&2
_lt_n=0
printf 'TAP version 14\n' >&3

_lt_esc() { printf '%s' "$1" | sed -e 's/\\/\\\\/g' -e 's/#/\\#/g' | tr '\n' ' '; }
_lt_q() { printf '"%s"' "$(printf '%s' "$1" | sed -e 's/\\/\\\\/g' -e 's/"/\\"/g' | tr '\n' ' ')"; }

_lt_diag() {
    _lt_m="" _lt_o=""
    for _lt_kv in "$@"; do
        _lt_k=${_lt_kv%%=*}
        _lt_v=${_lt_kv#*=}
        case $_lt_k in
            expected|got) _lt_o="$_lt_o    $_lt_k: $(_lt_q "$_lt_v")
" ;;
            evidence) _lt_o="$_lt_o    evidence: [$(_lt_q "$_lt_v")]
" ;;
            *) case $_lt_v in
                   ''|*[!0-9.-]*) printf '# labtest.sh: ignoring non-numeric measure %s\n' "$_lt_k" >&2 ;;
                   *) _lt_m="$_lt_m      $_lt_k: $_lt_v
" ;;
               esac ;;
        esac
    done
    if [ -n "$_lt_m$_lt_o" ]; then
        printf '  ---\n  labtest:\n' >&3
        [ -n "$_lt_m" ] && printf '    measure:\n%s' "$_lt_m" >&3
        [ -n "$_lt_o" ] && printf '%s' "$_lt_o" >&3
        printf '  ...\n' >&3
    fi
    return 0
}

lt_ok() {
    _lt_n=$((_lt_n + 1)); _lt_d=$1; shift
    printf 'ok %d - %s\n' "$_lt_n" "$(_lt_esc "$_lt_d")" >&3
    _lt_diag "$@"
}

lt_fail() {
    _lt_n=$((_lt_n + 1)); _lt_d=$1; shift
    printf 'not ok %d - %s\n' "$_lt_n" "$(_lt_esc "$_lt_d")" >&3
    _lt_diag "$@"
}

lt_skip() {
    _lt_n=$((_lt_n + 1))
    printf 'ok %d - %s # SKIP %s\n' "$_lt_n" "$(_lt_esc "$1")" "$(_lt_esc "${2:-skipped}")" >&3
}

lt_todo() {
    _lt_n=$((_lt_n + 1))
    printf 'not ok %d - %s # TODO %s\n' "$_lt_n" "$(_lt_esc "$1")" "$(_lt_esc "${2:-todo}")" >&3
}

lt_bail() { printf 'Bail out! %s\n' "$(_lt_esc "${1:-}")" >&3; exit 1; }

lt_done() { printf '1..%d\n' "$_lt_n" >&3; }
