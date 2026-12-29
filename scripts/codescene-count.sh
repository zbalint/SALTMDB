#!/usr/bin/env bash
# Count full-tree CodeScene findings from an immutable tree or the staged index.
set -euo pipefail
cd "$(dirname "$0")/.."
unset GIT_DIR GIT_WORK_TREE GIT_INDEX_FILE

PINNED_CS='cs version 1.0.58 (b2580d71be8fbfd6a496d7a007062c0c81cd2b60)'
# The same build is pinned in .github/workflows/ci.yml (CODESCENE_BUILD); move both together.
SUPPORTED=(kt pl emx cljc psd1 ex py pyi tsx go cpp vue rs jsx groovy exs js dart c pm h tgr php cc rb vb brs m swift cls hh java efx ts sj erl ps1 cljs ipp cxx psm1 clj trigger mjs mm hxx scala bs cs hpp tcl)
WORK=''
CS_PID=''
TREE=''
COMMIT=''
RULES=''
TRACKED=0
SCANNED=0
NOT_CODE=0
AFTER_RULES=0
SUPPRESSED=0
ADDED_BY_RULES=0
REVISION=''
OUTPUT_DIR=''
SCANNED_PATHS=()
declare -A SCANNED_SET=()
usage() {
  printf '%s\n' 'usage: scripts/codescene-count.sh scan [--out DIR] (REV | --index)' '       scripts/codescene-count.sh compare BASE_DIR CANDIDATE_DIR' >&2
}

fail() {
  printf 'codescene-count: %s\n' "$*" >&2
  cleanup_work
  exit 1
}

usage_fail() {
  usage
  exit 2
}

cleanup_work() {
  if [[ -n "$WORK" && -d "$WORK" ]]; then
    rm -rf -- "$WORK"
  fi
}

kill_scan_child() {
  if [[ -n "$CS_PID" ]]; then
    kill -TERM "$CS_PID" 2>/dev/null || true
    set +e
    wait "$CS_PID"
    set -e
    CS_PID=''
  fi
}

on_signal() {
  trap - INT TERM
  kill_scan_child
  exit 1
}

trap cleanup_work EXIT
trap on_signal INT TERM

require_tools() {
  local tool
  for tool in git cs tar awk sort comm sha256sum mktemp timeout; do
    command -v "$tool" >/dev/null 2>&1 || fail "missing tool: $tool"
  done
}

resolve_output_path() {
  local output=$1
  if [[ "$output" == /* ]]; then
    printf '%s\n' "$output"
  else
    printf '%s/%s\n' "$PWD" "$output"
  fi
}

pin_codescene() {
  local version first
  if ! version="$(CS_DISABLE_VERSION_CHECK=1 cs version 2>/dev/null)"; then
    fail 'cs version failed'
  fi
  first=${version%%$'\n'*}
  [[ "$first" == "$PINNED_CS" ]] || fail "cs build is not pinned: expected '$PINNED_CS', got '$first'"
}

resolve_tree() {
  local revision=$1
  if [[ "$revision" == --index ]]; then
    TREE=$(git write-tree) || fail 'cannot write the staged index as a tree'
    COMMIT='-'
    return
  fi
  [[ "$revision" != -* ]] || usage_fail
  TREE=$(git rev-parse --verify --quiet "$revision^{tree}") || fail "revision does not resolve to a tree: $revision"
  if COMMIT=$(git rev-parse --verify --quiet "$revision^{commit}"); then
    :
  else
    COMMIT='-'
  fi
}

prepare_work() {
  local output=$1
  [[ ! -e "$output" && ! -L "$output" ]] || fail "output directory already exists: $output"
  mkdir -p scratch-codescene
  WORK=$(mktemp -d "$PWD/scratch-codescene/work.XXXXXX")
  mkdir -p "$WORK/checkout" "$WORK/report"
}

export_tree() {
  # git archive honours export-ignore and export-subst; this repository has neither.
  git archive --format=tar "$TREE" | tar -x -C "$WORK/checkout" || fail 'could not export tree'
  git -C "$WORK/checkout" init -q || fail 'could not initialize exported repository'
  RULES='none'
  if git cat-file -e "$TREE:.codescene/code-health-rules.json" 2>/dev/null; then
    git cat-file blob "$TREE:.codescene/code-health-rules.json" > "$WORK/rules.json" || fail 'could not read rules file'
    RULES=$(sha256sum "$WORK/rules.json" | awk '{print $1}')
    rm -f -- "$WORK/checkout/.codescene/code-health-rules.json"
  fi
}

is_supported_extension() {
  local path=$1 ext candidate
  [[ "$path" == *.* ]] || return 1
  ext=${path##*.}
  ext=${ext,,}
  for candidate in "${SUPPORTED[@]}"; do
    [[ "$ext" == "$candidate" ]] && return 0
  done
  return 1
}

has_special_path_character() {
  local path=$1
  [[ "$path" == *:* || "$path" == *'*'* || "$path" == *'?'* || "$path" == *'['* || "$path" == *']'* || "$path" == *'{'* || "$path" == *'}'* || "$path" == *$'\\'* || "$path" == *$'\t'* || "$path" == *$'\n'* ]]
}

select_files() {
  local metadata path mode tracked=0 scanned=0
  SCANNED_PATHS=()
  SCANNED_SET=()
  while IFS=$'\t' read -r -d '' metadata path; do
    tracked=$((tracked + 1))
    mode=${metadata%% *}
    if is_supported_extension "$path"; then
      if [[ "$mode" != 100644 && "$mode" != 100755 ]]; then
        fail "cannot scan symlink or submodule $path"
      fi
      has_special_path_character "$path" && fail "cannot scan $path: it contains a character cs reads specially"
      SCANNED_PATHS+=("$path")
      scanned=$((scanned + 1))
    fi
  done < <(git ls-tree -r -z --full-tree "$TREE")
  ((scanned > 0)) || fail 'tree has no supported code files'
  TRACKED=$tracked
  SCANNED=$scanned
  NOT_CODE=$((tracked - scanned))
  printf '%s\0' "${SCANNED_PATHS[@]}" | LC_ALL=C sort -z > "$WORK/files.list"
  for path in "${SCANNED_PATHS[@]}"; do SCANNED_SET["$path"]=1; done
}

run_codescene_check() {
  local raw=$1 err=$2 status=0
  (cd "$WORK/checkout" && CS_DISABLE_VERSION_CHECK=1 exec timeout 900 cs check --null --file-list "$WORK/files.list") >"$raw" 2>"$err" &
  CS_PID=$!
  wait "$CS_PID" || status=$?
  CS_PID=''
  if ((status == 124)); then
    fail 'cs check timed out after 900 s'
  fi
  ((status == 0)) || fail "cs check exited with status $status"
  [[ ! -s "$err" ]] || fail "cs wrote to stderr: $(head -n 1 "$err")"
}

validate_and_format_findings() {
  local raw=$1 findings=$2 scores=$3 line path score rule detail number count
  declare -A info_counts=()
  touch "$findings" "$scores"
  while IFS= read -r line || [[ -n "$line" ]]; do
    if [[ "$line" =~ ^info:\ (.+):1:\ Code\ health\ score:\ (N/A|[0-9]+\.[0-9]{2})$ ]]; then
      path=${BASH_REMATCH[1]}; score=${BASH_REMATCH[2]}
      [[ -n "${SCANNED_SET[$path]+yes}" ]] || fail "info line names unlisted path: $line"
      info_counts["$path"]=$(( ${info_counts["$path"]:-0} + 1 ))
      printf '%s\t%s\n' "$path" "$score" >> "$scores"
    elif [[ "$line" =~ ^warn:\ (.+):([0-9]+):\ ([A-Za-z, ]+)( \((.*)\))?$ ]]; then
      path=${BASH_REMATCH[1]}; number=${BASH_REMATCH[2]}; rule=${BASH_REMATCH[3]}; detail=${BASH_REMATCH[5]-}
      [[ "$detail" != *$'\t'* ]] || fail "finding detail contains tab: $line"
      [[ -n "${SCANNED_SET[$path]+yes}" ]] || fail "warn line names unlisted path: $line"
      printf '%s\t%s\t%s\t%s\n' "$path" "$number" "$rule" "$detail" >> "$findings"
    else
      fail "unknown CodeScene output line: $line"
    fi
  done < "$raw"
  for path in "${SCANNED_PATHS[@]}"; do
    count=${info_counts["$path"]:-0}
    [[ "$count" -eq 1 ]] || fail "expected exactly one info line for $path, found $count"
  done
  LC_ALL=C sort -t $'\t' -k1,1 -k2,2n -k3,3 -k4,4 "$findings" -o "$findings"
  LC_ALL=C sort -t $'\t' -k1,1 "$scores" -o "$scores"
}


make_summary() {
  local findings=$1 summary=$2 findings_hash path line rule row rest
  local src=0 tests=0 other=0 total=0
  declare -A rule_src=() rule_tests=() rule_other=() rule_total=()
  while IFS= read -r row; do
    [[ -n "$row" ]] || continue
    path=${row%%$'\t'*}
    rest=${row#*$'\t'}
    line=${rest%%$'\t'*}
    rest=${rest#*$'\t'}
    rule=${rest%%$'\t'*}
    [[ -n "$path" ]] || continue
    total=$((total + 1))
    if [[ "$path" == src/* ]]; then
      src=$((src + 1))
      rule_src["$rule"]=$(( ${rule_src["$rule"]:-0} + 1 ))
    elif [[ "$path" == tests/* ]]; then
      tests=$((tests + 1))
      rule_tests["$rule"]=$(( ${rule_tests["$rule"]:-0} + 1 ))
    else
      other=$((other + 1))
      rule_other["$rule"]=$(( ${rule_other["$rule"]:-0} + 1 ))
    fi
    rule_total["$rule"]=$(( ${rule_total["$rule"]:-0} + 1 ))
  done < "$findings"
  findings_hash=$(sha256sum "$findings" | awk '{print $1}')
  {
    printf 'tree %s\ncommit %s\ncs %s\nrules %s\n' "$TREE" "$COMMIT" "$PINNED_CS" "$RULES"
    printf 'files tracked %s scanned %s not-code %s\nfindings %s\n' "$TRACKED" "$SCANNED" "$NOT_CODE" "$total"
    if [[ "$RULES" != none ]]; then
      printf 'after-rules %s\nsuppressed %s\nadded-by-rules %s\n' "$AFTER_RULES" "$SUPPRESSED" "$ADDED_BY_RULES"
    fi
    printf 'category src %s tests %s other %s\nfindings-sha256 %s\n\n' "$src" "$tests" "$other" "$findings_hash"
    printf 'rule\tsrc\ttests\tother\ttotal\n'
    if ((${#rule_total[@]})); then
      printf '%s\n' "${!rule_total[@]}" | LC_ALL=C sort | while IFS= read -r rule; do
        printf '%s\t%s\t%s\t%s\t%s\n' "$rule" "${rule_src[$rule]:-0}" "${rule_tests[$rule]:-0}" "${rule_other[$rule]:-0}" "${rule_total[$rule]}"
      done
    fi
    printf 'total\t%s\t%s\t%s\t%s\n' "$src" "$tests" "$other" "$total"
  } > "$summary"
}

run_rules_pass() {
  local raw=$WORK/raw-rules.txt err=$WORK/cs-rules.err
  CS_DISABLE_VERSION_CHECK=1 cs rules-config validate --config-path "$WORK/rules.json" > /dev/null 2>"$err" || fail "rules configuration validation failed"
  mkdir -p "$WORK/checkout/.codescene"
  cp "$WORK/rules.json" "$WORK/checkout/.codescene/code-health-rules.json"
  run_codescene_check "$raw" "$err"
  validate_and_format_findings "$raw" "$WORK/findings-after-rules.tsv" "$WORK/scores-after-rules.tsv"
  LC_ALL=C sort "$WORK/report/findings.tsv" > "$WORK/findings.base.sorted"
  LC_ALL=C sort "$WORK/findings-after-rules.tsv" > "$WORK/findings.after.sorted"
  comm -23 "$WORK/findings.base.sorted" "$WORK/findings.after.sorted" > "$WORK/report/suppressed.tsv"
  comm -13 "$WORK/findings.base.sorted" "$WORK/findings.after.sorted" > "$WORK/report/added-by-rules.tsv"
  cp "$WORK/findings-after-rules.tsv" "$WORK/report/findings-after-rules.tsv"
  AFTER_RULES=$(awk 'NF {n++} END {print n+0}' "$WORK/findings-after-rules.tsv")
  SUPPRESSED=$(awk 'NF {n++} END {print n+0}' "$WORK/report/suppressed.tsv")
  ADDED_BY_RULES=$(awk 'NF {n++} END {print n+0}' "$WORK/report/added-by-rules.tsv")
}

scan_report() {
  local output
  resolve_tree "$REVISION"
  pin_codescene
  if [[ -n "$OUTPUT_DIR" ]]; then
    output=$OUTPUT_DIR
  else
    output=$(resolve_output_path "scratch-codescene/$TREE")
  fi
  prepare_work "$output"
  export_tree
  select_files
  run_codescene_check "$WORK/raw.txt" "$WORK/cs.err"
  validate_and_format_findings "$WORK/raw.txt" "$WORK/report/findings.tsv" "$WORK/report/scores.tsv"
  AFTER_RULES=0
  SUPPRESSED=0
  ADDED_BY_RULES=0
  if [[ "$RULES" != none ]]; then run_rules_pass; fi
  cp "$WORK/raw.txt" "$WORK/report/cs-output.txt"
  make_summary "$WORK/report/findings.tsv" "$WORK/report/summary.txt"
  mkdir -p "$(dirname "$output")"
  # shortcut: cross-filesystem mv may copy and leave a partial destination if killed; keep output absent on same filesystem.
  mv -T "$WORK/report" "$output"
  printf '%s\n' "$output"
}

summary_field() {
  local summary=$1 key=$2
  awk -v key="$key" '$1 == key {sub(/^[^ ]+ /, ""); print; exit}' "$summary"
}

read_category_counts() {
  local summary=$1 line src_label src_count tests_label tests_count other_label other_count
  line=$(awk '/^category / {print; exit}' "$summary")
  read -r _ src_label src_count tests_label tests_count other_label other_count <<< "$line" || true
  [[ "$src_label" == src ]] && [[ "$src_count" =~ ^[0-9]+$ ]] ||
    fail "category src count missing or invalid"
  [[ "$tests_label" == tests ]] && [[ "$tests_count" =~ ^[0-9]+$ ]] ||
    fail "category tests count missing or invalid"
  [[ "$other_label" == other ]] && [[ "$other_count" =~ ^[0-9]+$ ]] ||
    fail "category other count missing or invalid"
  printf '%s\t%s\t%s\n' "$src_count" "$tests_count" "$other_count"
}

signed_delta() {
  local delta=$1
  if ((delta > 0)); then
    printf '+%s' "$delta"
  else
    printf '%s' "$delta"
  fi
}

print_compare_headers() {
  printf 'base %s %s rules %s\ncandidate %s %s rules %s\n\n' "$1" "$2" "$3" "$4" "$5" "$6"
}

print_category_block() {
  local base_summary=$1 candidate_summary=$2
  local base_counts candidate_counts base_src base_tests base_other
  local candidate_src candidate_tests candidate_other base_total candidate_total delta
  base_counts=$(read_category_counts "$base_summary")
  candidate_counts=$(read_category_counts "$candidate_summary")
  IFS=$'\t' read -r base_src base_tests base_other <<< "$base_counts"
  IFS=$'\t' read -r candidate_src candidate_tests candidate_other <<< "$candidate_counts"
  printf 'category\tbase\tcandidate\tdelta\n'
  delta=$((candidate_src - base_src))
  printf 'src\t%s\t%s\t%s\n' "$base_src" "$candidate_src" "$(signed_delta "$delta")"
  delta=$((candidate_tests - base_tests))
  printf 'tests\t%s\t%s\t%s\n' "$base_tests" "$candidate_tests" "$(signed_delta "$delta")"
  delta=$((candidate_other - base_other))
  printf 'other\t%s\t%s\t%s\n' "$base_other" "$candidate_other" "$(signed_delta "$delta")"
  base_total=$(summary_field "$base_summary" findings)
  candidate_total=$(summary_field "$candidate_summary" findings)
  [[ "$base_total" =~ ^[0-9]+$ ]] || fail 'findings count missing or invalid'
  [[ "$candidate_total" =~ ^[0-9]+$ ]] || fail 'findings count missing or invalid'
  delta=$((candidate_total - base_total))
  printf 'total\t%s\t%s\t%s\n\n' "$base_total" "$candidate_total" "$(signed_delta "$delta")"
}

deltas() {
  local mode=$1 base_findings=$2 candidate_findings=$3
  awk -F '\t' -v mode="$mode" '
    FILENAME == ARGV[1] {
      key = $1 SUBSEP $3
      base[key]++
      next
    }
    {
      key = $1 SUBSEP $3
      candidate[key]++
      rows[++row_count, 1] = $1
      rows[row_count, 2] = $2
      rows[row_count, 3] = $3
      rows[row_count, 4] = $4
    }
    END {
      if (mode == "changed") {
        for (key in base) {
          split(key, parts, SUBSEP)
          delta = candidate[key] - base[key]
          if (delta != 0) {
            sign = delta > 0 ? "+" delta : delta
            print "changed\t" parts[1] "\t" parts[2] "\t" base[key] "\t" (candidate[key] + 0) "\t" sign
          }
        }
        for (key in candidate) {
          if (key in base) continue
          split(key, parts, SUBSEP)
          print "changed\t" parts[1] "\t" parts[2] "\t0\t" candidate[key] "\t+" candidate[key]
        }
      } else {
        for (i = 1; i <= row_count; i++) {
          key = rows[i, 1] SUBSEP rows[i, 3]
          if (candidate[key] > base[key]) {
            print "added\t" rows[i, 1] "\t" rows[i, 2] "\t" rows[i, 3] "\t" rows[i, 4]
          }
        }
      }
    }
  ' "$base_findings" "$candidate_findings"
}


compare_reports() {
  local base=$1 candidate=$2
  local base_summary="$base/summary.txt" candidate_summary="$candidate/summary.txt"
  [[ -f "$base_summary" && -f "$base/findings.tsv" ]] || fail "base report missing summary.txt or findings.tsv"
  [[ -f "$candidate_summary" && -f "$candidate/findings.tsv" ]] || fail "candidate report missing summary.txt or findings.tsv"
  local base_cs candidate_cs
  base_cs=$(summary_field "$base_summary" cs)
  candidate_cs=$(summary_field "$candidate_summary" cs)
  [[ "$base_cs" == "$candidate_cs" ]] || fail 'reports use different cs builds; not comparable'
  local base_tree candidate_tree base_commit candidate_commit base_rules candidate_rules
  base_tree=$(summary_field "$base_summary" tree)
  candidate_tree=$(summary_field "$candidate_summary" tree)
  base_commit=$(summary_field "$base_summary" commit)
  candidate_commit=$(summary_field "$candidate_summary" commit)
  base_rules=$(summary_field "$base_summary" rules)
  candidate_rules=$(summary_field "$candidate_summary" rules)
  print_compare_headers "$base_tree" "$base_commit" "$base_rules" "$candidate_tree" "$candidate_commit" "$candidate_rules"
  print_category_block "$base_summary" "$candidate_summary"
  printf 'changed\tpath\trule\tbase\tcandidate\tdelta\n'
  deltas changed "$base/findings.tsv" "$candidate/findings.tsv" |
    LC_ALL=C sort -t $'\t' -k2,2 -k3,3
  printf '\nadded\tpath\tline\trule\tdetail\n'
  deltas added "$base/findings.tsv" "$candidate/findings.tsv" |
    LC_ALL=C sort -t $'\t' -k2,2 -k3,3n -k4,4
}

scan_command() {
  [[ $# -ge 1 ]] || usage_fail
  OUTPUT_DIR=''
  if [[ "$1" == --out ]]; then
    [[ $# -ge 3 ]] || usage_fail
    OUTPUT_DIR=$(resolve_output_path "$2")
    REVISION=$3
    [[ $# -eq 3 ]] || usage_fail
  else
    [[ $# -eq 1 ]] || usage_fail
    REVISION=$1
  fi
  scan_report
}

main() {
  require_tools
  [[ $# -ge 1 ]] || usage_fail
  case "$1" in
    scan) shift; scan_command "$@" ;;
    compare) [[ $# -eq 3 ]] || usage_fail; compare_reports "$2" "$3" ;;
    *) usage_fail ;;
  esac
}

main "$@"
