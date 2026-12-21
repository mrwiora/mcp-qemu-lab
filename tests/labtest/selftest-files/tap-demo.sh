#!/bin/sh
# labtest self-test: a TAP 14 stream with every kind of point, using the shipped helper.
. "$LABTEST_LIB"
echo "noise on stdout goes to stderr after sourcing the helper"
lt_ok   "helper works on $(cat /proc/sys/kernel/hostname)"
lt_fail "intentional failure" expected="1" got="2"
lt_skip "not applicable here" "selftest skips this on purpose"
lt_todo "known gap" "tracked elsewhere"
lt_ok   "measured thing" took_ms=42
lt_done
