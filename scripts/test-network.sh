#!/usr/bin/env bash
# Real-network test: builds the network image and measures real traffic in it.
# No LLM involved, so its answers and outages cannot affect the result.
#   slices/ci/must-pass.json   every target must be met
#   slices/ci/must-fail.json   must be reported as failing: proves the verifier can say no
#   no-isolation-rules.json    must-pass with the controller's drop rules left out: the
#                              verifier must catch the leak
set -uo pipefail

IMAGE=slicing-network-test
MAX_TRIES=3  # exit code 2 = machine too busy to measure, which says nothing about the code

docker build -q -t "$IMAGE" -f docker/network.Dockerfile . >/dev/null || exit 1

# Prints the verifier's output; returns its exit code (0 pass, 1 fail, 2 too busy)
verify() {
  local code
  for try in $(seq "$MAX_TRIES"); do
    docker run --rm --privileged -v /lib/modules:/lib/modules:ro \
      -v "$PWD/slices/ci:/app/slices/ci:ro" "$IMAGE" \
      python -m slicing.verify "$@" --duration 5
    code=$?
    [ "$code" -ne 2 ] && return "$code"
    echo "machine too busy (try $try of $MAX_TRIES), waiting 20 s"
    sleep 20
  done
  return 2
}

echo "=== must pass ==="
verify slices/ci/must-pass.json
pass_code=$?

echo "=== must fail ==="
verify slices/ci/must-fail.json
fail_code=$?

echo "=== must catch the isolation leak ==="
leak_output=$(mktemp)
verify slices/ci/must-pass.json --controller-slices slices/ci/no-isolation-rules.json \
  | tee "$leak_output"
leak_code=${PIPESTATUS[0]}

echo "=== result ==="
status=0
case "$pass_code" in
  0) echo "ok: deployable slices met every target" ;;
  2) echo "ERROR: machine too busy, slices were never measured"; status=1 ;;
  1) echo "FAILED: slices missed their targets"; status=1 ;;
  *) echo "ERROR: the test could not run (exit $pass_code), nothing was measured"; status=1 ;;
esac
case "$fail_code" in
  1) echo "ok: the verifier rejected an impossible target" ;;
  0) echo "FAILED: the verifier passed an impossible target"; status=1 ;;
  2) echo "ERROR: machine too busy, impossible target was never measured"; status=1 ;;
  *) echo "ERROR: the test could not run (exit $fail_code), nothing was measured"; status=1 ;;
esac
if [ "$leak_code" -eq 1 ] && grep -q "isolation leak" "$leak_output"; then
  echo "ok: the verifier caught traffic crossing into an isolated slice"
else
  echo "FAILED: isolation leak not reported (exit $leak_code)"; status=1
fi
exit "$status"
