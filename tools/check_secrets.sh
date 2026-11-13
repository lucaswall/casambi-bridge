#!/usr/bin/env bash
# RULE 0 backstop: real addresses, credentials and paths in any file git would commit (tracked or
# not yet added), and in commit messages. Shapes only; read your own diff. Site-specific EREs go in
# local/secret_patterns.
#
#   check_secrets.sh                      the tree, and no binary file outside BINARY_OK
#   check_secrets.sh --messages RANGE     the messages of the commits in RANGE (CI: every commit)
#   check_secrets.sh --message-file FILE  one message being written (the commit-msg hook)
set -uo pipefail
cd "$(git rev-parse --show-toplevel)" || exit 2

ipv4='[0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,3}'
mac='[0-9a-fA-F]{2}([-:][0-9a-fA-F]{2}){5}'
key='([Pp][Aa][Ss][Ss][Ww]([Oo][Rr])?[Dd]|[Ss][Ee][Cc][Rr][Ee][Tt]|[Tt][Oo][Kk][Ee][Nn]|API_?KEY|PSK)'
# A quoted literal starting with neither $ nor a space, so `PASSWORD="$$pw"` and a ternary
# (`"... password" : "..."`) pass.
cred="($key|SSID|USER(NAME)?|[Uu]ser(name)?)(\"?:|[[:space:]]*=)?[[:space:]]*\"[^\"\$[:space:]][^\"]{2,}\""
# The same as .env files and shell write it: NAME=value, quoted or not. An empty value, a reference
# ($VAR) and a placeholder (<...>, change-me) pass.
assign="(^|[^A-Za-z0-9_])[A-Z0-9_]*${key^^}[A-Z0-9_]*=[\"']?[^[:space:]\"'\$<#][^[:space:]]*"
# And as YAML, TOML and INI write it, in those files only: in code `password: str` is a type.
conf="$key[A-Za-z0-9_]*[[:space:]]*[:=][[:space:]]*[\"']?[^[:space:]\"'\$<#{][^[:space:]]*"
home='/(home|Users)/[A-Za-z_][A-Za-z0-9_-]*/'
# A colon-less Bluetooth address or a pasted key; test fixtures carry synthetic ones.
hex12='(^|[^0-9a-fA-F-])[0-9a-fA-F]{12}([^0-9a-fA-F-]|$)'
hex32='[0-9a-fA-F]{32}'
export ALLOW='192[.]0[.]2[.]|198[.]51[.]100[.]|203[.]0[.]113[.]|0[.]0[.]0[.]0|127[.]0[.]0[.]1|255[.]255[.]255[.]255|<[A-Z_]+>|your-|placeholder|change-me|00:00:5[eE]:00:53:|00005[eE]0053'
# Binary files allowed in the tree, as an ERE on the path. None yet: a capture or a screenshot is
# where a real address hides from every pattern above.
BINARY_OK='^$'

fail=0
report() {  # label, hits
  if [ -n "$2" ]; then
    printf 'SUSPECT %s\n%s\n' "$1" "$2" | sed 's/^/        /'
    fail=1
  fi
}
allowed() {  # stdin: path:line:match; the allowlist is tested on the matched text alone
  awk '{ t = $0; sub(/^[^:]*:[0-9]+:/, "", t); if (t !~ ENVIRON["ALLOW"]) print }'
}
scan() {  # label, ERE, pathspecs
  local hits
  hits=$(git grep --untracked -nIoE -e "$2" -- "${@:3}" 2>/dev/null | allowed)
  # 1 is "no match"; anything above is a pattern git could not run, which must not pass as clean.
  [ $? -le 1 ] || hits="git grep failed on this pattern"
  report "$1" "$hits"
}
scan_text() {  # label, ERE; the text in $messages
  local hits
  hits=$(printf '%s\n' "$messages" | grep -nIoE -e "$2" 2>/dev/null | sed 's/^/message:/' | allowed)
  [ $? -le 1 ] || hits="grep failed on this pattern"
  report "$1" "$hits"
}
site_patterns() {  # callback: each site ERE, labelled by line and never echoed
  [ -f local/secret_patterns ] || return 0
  local n=0 pat
  while IFS= read -r pat; do
    n=$((n + 1))
    case $pat in '' | '#'*) continue ;; esac
    "$1" "local/secret_patterns:$n" "$pat"
  done <local/secret_patterns
}

mode=tree
case "${1:-}" in
  --messages)
    mode=messages
    # Not merges: their messages are git's own, and a pull request's test merge names two commits.
    messages=$(git log --no-merges --format='%B' "${2:?a revision range}") || exit 2
    ;;
  --message-file)
    mode=messages
    # As git will store it: nothing from `commit -v`'s scissors line on, no comment lines.
    messages=$(awk '/^# -+ >8 -+$/ { exit } !/^#/' "${2:?a message file}")
    ;;
esac
# Commit ids are git's own (revert, cherry-pick -x): a 40-hex id is not a key.
messages=$(printf '%s\n' "${messages:-}" | sed -E 's/(^|[^0-9a-fA-F])[0-9a-f]{40}([^0-9a-fA-F]|$)/\1<COMMIT>\2/g')

if [ "$mode" = messages ]; then
  # Everything a message could carry: no path rules, every pattern.
  for pat in "$ipv4" "$mac" "$cred" "$assign" "$conf" "$home" "$hex12" "$hex32"; do
    scan_text "message /$pat/" "$pat"
  done
  site_patterns_msg() { scan_text "message $1" "$2"; }
  site_patterns site_patterns_msg
else
  for pat in "$ipv4" "$mac" "$cred" "$assign" "$home"; do scan "/$pat/" "$pat" .; done
  scan "/$conf/" "$conf" '*.yml' '*.yaml' '*.toml' '*.ini' '*.cfg' '*.conf' '.env*'
  for pat in "$hex12" "$hex32"; do scan "/$pat/" "$pat" . ':!tests/'; done
  site_patterns_tree() { scan "$1" "$2" .; }
  site_patterns site_patterns_tree
  binaries=$( { git ls-files --eol; git ls-files --eol --others --exclude-standard; } \
              | awk '$1 == "i/-text" || ($1 == "i/" && $2 == "w/-text") { sub(/^[^\t]*\t/, ""); print }' \
              | grep -vE "$BINARY_OK")
  report "binary files (allow one in BINARY_OK only after reading it)" "$binaries"
fi

if [ "$fail" -ne 0 ]; then
  echo "RULE 0: use <HUB_IP> or an RFC 5737 address (192.0.2.x). Real values go in local/." >&2
  exit 1
fi
echo clean
