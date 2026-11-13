#!/usr/bin/env bash
# RULE 0 backstop: real addresses, credentials and paths in any file git would commit (tracked or
# not yet added). Shapes only; read your own diff. Site-specific EREs go in local/secret_patterns.
set -uo pipefail
cd "$(git rev-parse --show-toplevel)" || exit 2

ipv4='[0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,3}'
mac='[0-9a-fA-F]{2}([-:][0-9a-fA-F]{2}){5}'
# A quoted literal starting with neither $ nor a space, so `PASSWORD="$$pw"` and a ternary
# (`"... password" : "..."`) pass.
cred='([Pp][Aa][Ss][Ss][Ww]([Oo][Rr])?[Dd]|[Ss][Ee][Cc][Rr][Ee][Tt]|[Tt][Oo][Kk][Ee][Nn]|API_?KEY|PSK|SSID|USER(NAME)?|[Uu]ser(name)?)("?:|[[:space:]]*=)?[[:space:]]*"[^"$[:space:]][^"]{2,}"'
home='/(home|Users)/[A-Za-z_][A-Za-z0-9_-]*/'
# A colon-less Bluetooth address or a pasted key; test fixtures carry synthetic ones.
hex12='(^|[^0-9a-fA-F-])[0-9a-fA-F]{12}([^0-9a-fA-F-]|$)'
hex32='[0-9a-fA-F]{32}'
export ALLOW='192[.]0[.]2[.]|198[.]51[.]100[.]|203[.]0[.]113[.]|0[.]0[.]0[.]0|127[.]0[.]0[.]1|255[.]255[.]255[.]255|<[A-Z_]+>|your-|placeholder|change-me|00:00:5[eE]:00:53:|00005[eE]0053'

fail=0
scan() {  # label, ERE, pathspecs
  local hits
  # The allowlist is tested on the matched text alone, not the path or the rest of the line.
  hits=$(git grep --untracked -nIoE -e "$2" -- "${@:3}" 2>/dev/null \
         | awk '{ t = $0; sub(/^[^:]*:[0-9]+:/, "", t); if (t !~ ENVIRON["ALLOW"]) print }')
  # 1 is "no match"; anything above is a pattern git could not run, which must not pass as clean.
  [ $? -le 1 ] || hits="git grep failed on this pattern"
  if [ -n "$hits" ]; then
    printf 'SUSPECT %s\n%s\n' "$1" "$hits" | sed 's/^/        /'
    fail=1
  fi
}

for pat in "$ipv4" "$mac" "$cred" "$home"; do scan "/$pat/" "$pat" .; done
for pat in "$hex12" "$hex32"; do scan "/$pat/" "$pat" . ':!tests/'; done
# Labelled by line, never echoed: the patterns are what RULE 0 keeps out of the tree.
if [ -f local/secret_patterns ]; then
  n=0
  while IFS= read -r pat; do
    n=$((n + 1))
    case $pat in '' | '#'*) continue ;; esac
    scan "local/secret_patterns:$n" "$pat" .
  done <local/secret_patterns
fi

if [ "$fail" -ne 0 ]; then
  echo "RULE 0: use <HUB_IP> or an RFC 5737 address (192.0.2.x). Real values go in local/." >&2
  exit 1
fi
echo clean
