#!/usr/bin/env bash
# Run the real environment hook many times at once with the real flock, which
# tests/environment.sh stubs. Only the calls that leave the host are stubbed.
# Needs util-linux flock: run it on an agent host or in a Debian/Ubuntu container.
set -uo pipefail
(( BASH_VERSINFO[0] >= 4 )) && flock --version 2>/dev/null | grep -q util-linux ||
    { echo "SKIP: needs bash 4+ and util-linux flock" >&2; exit 0; }

dir=$(cd "$(dirname "$0")/.." && pwd)
real_sleep=$(command -v sleep)
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
mkdir "$tmp/bin"
# The hook's 30-s inspect limit is cut to 1 s so a hung inspect test is quick.
sed -e "s#/usr/local/libexec/#$dir/#" -e "s#/tmp/docker-pull-locks#$tmp/locks#" -e "s#timeout 30 docker#timeout 1 docker#" \
    -e "s#/tmp/buildkite-ecr-login#$tmp/ecr-login#" \
    "$dir/environment" >"$tmp/environment"

stub() { printf '#!/usr/bin/env bash\n%s\n' "$2" >"$tmp/bin/$1"; chmod +x "$tmp/bin/$1"; }
# AWS_DOWN fails every login after a moment, as a rejected request does.
stub aws "echo call >>$tmp/aws; [[ -z \${AWS_DOWN:-} ]] || { $real_sleep 0.1; exit 1; }; echo password"
stub sleep 'exit 0'
stub buildkite-agent 'exit 0'
stub nvidia-smi 'for n in {1..20}; do echo "  MIG 1g.18gb Device $n: (UUID: MIG-$n)"; done'
stub nvidia-ctk 'for n in {1..20}; do echo "nvidia.com/gpu=MIG-$n"; done'
# A pull lasts PULL_SECONDS and exits PULL_STATUS. mkdir fails if a pull is
# already running, which records an overlap. DELETE_LOCKS deletes the lock
# directory during the pull, as the daily image cleanup can. `docker image
# inspect` finds the image once a pull has succeeded ($tmp/have-image).
# DELETE_LOCKS_ON_INSPECT deletes the lock directory during an inspect;
# inspect call $INSPECT_HANG_FROM and later ones hang for 5 s.
stub docker "[[ \$1 == login ]] && { cat >/dev/null; mkdir -p \$DOCKER_CONFIG; echo \"\\\"\${!#}\\\": {}\" >>\$DOCKER_CONFIG/config.json; exit 0; }
[[ \$1 == image && \$2 == inspect ]] && {
  n=\$(cat $tmp/inspects 2>/dev/null | wc -l); echo inspect >>$tmp/inspects
  [[ -z \${DELETE_LOCKS_ON_INSPECT:-} ]] || rm -rf $tmp/locks
  [[ -z \${INSPECT_HANG_FROM:-} ]] || (( n < INSPECT_HANG_FROM )) || $real_sleep 5
  [[ -f $tmp/have-image ]] && exit 0; echo 'Error response from daemon: No such image' >&2; exit 1; }
echo pull >>$tmp/pulls
mkdir $tmp/pulling 2>/dev/null || echo overlap >>$tmp/overlaps
[[ -z \${DELETE_LOCKS:-} ]] || rm -rf $tmp/locks
$real_sleep \${PULL_SECONDS:-0.2}
rmdir $tmp/pulling 2>/dev/null
[[ \${PULL_STATUS:-0} -ne 0 ]] || touch $tmp/have-image
exit \${PULL_STATUS:-0}"

# run_jobs <how many> [VAR=val...]: leaves one exit status per job in $tmp/status.*
run_jobs() {
    local jobs=$1 n
    shift
    rm -rf "$tmp"/status.* "$tmp"/pulls "$tmp"/overlaps "$tmp"/pulling "$tmp"/locks "$tmp"/aws "$tmp"/docker "$tmp"/ecr-login.* "$tmp"/have-image "$tmp"/inspects
    # STALE_MARKER=1: a prune deleted the image and left its done marker.
    [[ -z ${STALE_MARKER:-} ]] || { mkdir -p "$tmp/locks"; touch "$tmp/locks/test_image_1.lock.done"; }
    for (( n = 1; n <= jobs; n++ )); do
        (
            env "$@" PATH="$tmp/bin:$PATH" DOCKER_CONFIG="$tmp/docker" BUILDKITE_AGENT_NAME="host-$n" \
                BUILDKITE_JOB_ID="job-$n" BUILDKITE_PLUGIN_DOCKER_IMAGE=test/image:1 \
                bash "$tmp/environment" >/dev/null 2>&1
            echo $? >"$tmp/status.$n"
        ) &
    done
    wait
}
count() { cat "$tmp/$1" 2>/dev/null | wc -l | tr -d ' '; }
statuses() { cat "$tmp"/status.* | sort -u | tr '\n' ' '; }
reported() { ls "$tmp"/status.* 2>/dev/null | wc -l | tr -d ' '; }
check() { [[ "$2" == "$3" ]] || { echo "FAIL $1: got '$2', want '$3'"; exit 1; }; }

# The pull works: one job pulls and every other job uses its image.
run_jobs 20
check pull-works-status "$(statuses)" '0 '
check pull-works-pulls "$(count pulls)" 1
printf 'PASS %s\n' pull-works

# A prune deleted the image and left the done marker: one job pulls it again
# under the lock and the others wait, rather than all skipping the lock and
# pulling at once in the docker plugin.
STALE_MARKER=1 run_jobs 20
check stale-marker-reported "$(reported)" 20
check stale-marker-status "$(statuses)" '0 '
check stale-marker-kept "$(ls "$tmp/locks" | grep -c '\.done$')" 1
check stale-marker-pulls "$(count pulls)" 1
check stale-marker-overlaps "$(count overlaps)" 0
printf 'PASS %s\n' stale-marker

# The daily cleanup deletes the lock directory while a job inspects a stale
# marker: the job still opens its lock and pulls.
STALE_MARKER=1 run_jobs 1 DELETE_LOCKS_ON_INSPECT=1
check locks-deleted-on-inspect-status "$(statuses)" '0 '
check locks-deleted-on-inspect-pulls "$(count pulls)" 1
printf 'PASS %s\n' locks-deleted-on-inspect

# A daemon that does not answer an inspect: the job gives up after the limit and
# trusts the marker, at the first look and under the lock.
for from in 0 1; do
    start=$SECONDS
    STALE_MARKER=1 run_jobs 1 INSPECT_HANG_FROM=$from
    check "inspect-hangs-$from-status" "$(statuses)" '0 '
    check "inspect-hangs-$from-pulls" "$(count pulls)" 0
    (( SECONDS - start < 4 )) || { echo "FAIL inspect-hangs-$from: took $(( SECONDS - start )) s"; exit 1; }
    printf 'PASS %s\n' "inspect-hangs-$from"
done

# The pull fails: never two pulls at once, and the waiters fail rather than
# each repeat five attempts, which would be 100 pulls.
run_jobs 20 PULL_STATUS=1
check pull-fails-status "$(statuses)" '205 '
check pull-fails-overlaps "$(count overlaps)" 0
(( $(count pulls) < 50 )) || { echo "FAIL pull-fails: $(count pulls) pulls"; exit 1; }
printf 'PASS %s\n' pull-fails

# The daily cleanup deletes the lock directory during a good pull: the job passes.
run_jobs 1 DELETE_LOCKS=1
check locks-deleted-status "$(statuses)" '0 '
[[ -n $(find "$tmp/locks" -name '*.done' 2>/dev/null) ]] || { echo "FAIL locks-deleted: no done marker"; exit 1; }
printf 'PASS %s\n' locks-deleted

# A quick failed pull drops the login while other jobs still queue for it: they
# log in again and report the pull, never a login failure that did not happen.
run_jobs 20 PULL_STATUS=1 PULL_SECONDS=0.01
check quick-pull-failure-status "$(statuses)" '205 '
printf 'PASS %s\n' quick-pull-failure

# ECR rejects logins: every job reports it, and the waiters try once rather than
# each repeat five attempts, which would be 100 calls.
run_jobs 20 AWS_DOWN=1
check login-down-status "$(statuses)" '202 '
(( $(count aws) < 50 )) || { echo "FAIL login-down: $(count aws) calls"; exit 1; }
printf 'PASS %s\n' login-down
