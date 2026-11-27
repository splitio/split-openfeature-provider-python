# bucketingKey example

This demo shows that the provider's `bucketingKey` support returns **exactly** what the Split SDK returns
when you call it directly with `Key(matching_key, bucketing_key)`. It compares the treatment, the config and the impression
(`keyName` / `bucketingKey` and the attributes Split received). It runs online against Split **stage**.

The OpenFeature path and the SDK path share **one** Split factory/client. It has a capturing impression listener
and `impressionsMode: DEBUG`. Any difference you see therefore comes from the provider, not from two caches.

## Setup

1. In the Split UI (stage), create a feature flag in the environment that matches your SDK key:
   - name: `bucketing_demo` (or set `SPLIT_FLAG`)
   - treatments: two **string** treatments, e.g. `on` and `off`. Configs are optional, and they are compared if you add them.
   - default rule: percentage rollout **50% on / 50% off**
   - no individual targets and no other rules (for now)
2. Configure the example:
   ```sh
   cd example/bucketing_key_example
   cp .env.example .env        # .env is git-ignored
   # edit .env: SPLIT_API_KEY=<your stage server-side SDK key>
   ```
   The Python SDK takes **base** URLs. HTTP bases end in `/api` because the SDK appends `splitChanges`, `v2/auth` and
   `v1/...` itself. The streaming base is the bare host because the SDK appends `/event-stream`, not `/sse` as the .NET SDK does.
3. Run it:
   ```sh
   ./run.sh                    # creates .venv, installs deps, runs main.py
   # or, with openfeature_sdk + splitio_client already installed:
   python3 main.py
   ```
   The provider is imported from this checkout, not from PyPI. If the key is missing or still the placeholder,
   the script exits with code 2 and prints a message.

### Troubleshooting
- `CERTIFICATE_VERIFY_FAILED` in the `SSEConnection` thread means your Python has no CA bundle. This is common
  with python.org builds on macOS. The SDK's polling still works because `requests` ships its own CAs, but
  streaming uses the system ones. `main.py` falls back to `certifi` automatically. The permanent fix is to run
  `/Applications/Python 3.x/Install Certificates.command`.
- `ERROR splitio.models.splits: Invalid matcher type IN_LARGE_SEGMENT` means another flag in the same environment
  uses a large-segment matcher, which the Python SDK doesn't support. It doesn't affect the demo flag.

## What it prints

**Section 1: one row per case.** A row passes only if OpenFeature and the SDK agree on treatment, config,
impression keyName/bucketingKey and attributes, the bucketing key matches the expected one, and the warning
behaviour is correct.

| case | rule | expected bucketing key |
|---|---|---|
| targetingKey only | R1 | none |
| valid `"bucket-A"` | R1 | `bucket-A` |
| padded `" bucket-A "` | R1 (trim) | `bucket-A` |
| user-2 + `"bucket-A"` | R1 | `bucket-A` |
| user-2 + `"bucket-B"` | R1 | `bucket-B` |
| blank `"   "` | R2 | none + warning |
| empty `""` | R2 | none + warning |
| number `12345` | R2 | none + warning (value not logged) |
| bool `true` | R2 | none + warning |
| `null` | R2 | none, no warning |

After the table, an R4 check confirms that a missing or empty targeting key still returns the default value with
`TARGETING_KEY_MISSING`.

**Section 2: sweep.** 100 users (`sweep-user-0..99`) are each evaluated with `bucketingKey="shared-bucket"` and
without one, through both paths. It prints the mismatch count and the treatment distribution per group.

After each round, change the flag in the UI and press Enter to evaluate again. Enter `q` to quit. The script ends with
`RESULT: PASS|FAIL` and exits non-zero if anything mismatched in any round.

## Demo steps

1. **50/50 rollout.** Every shared-bucket user gets the same treatment, because they all hash `shared-bucket`.
   The no-bucket group splits roughly 50/50. Mismatches: 0.
2. **Add `user-2` as an individual target** of one treatment, e.g. `off`. Press Enter. Both user-2 rows
   (`bucket-A` and `bucket-B`) show that treatment. Individual targets match on the targeting key, so the bucketing
   key does not matter for them.
3. **Change the percentages**, e.g. 10/90 or 0/100. The shared-bucket group switches together: all 100 are still on one
   treatment, possibly a different one. The no-bucket split follows the new percentages.
4. **Kill the flag.** Everyone gets the default treatment, both paths agree, and the result is still PASS.

## Differences from the .NET example

- No `track()` case (R5): `openfeature_sdk` 0.8.3 has no Tracking API, so the Python provider has no `track()`.
- The direct SDK reference call uses attributes `{plan: "pro"}`, not `{targetingKey, plan}`. This provider forwards
  the context attributes (minus `bucketingKey`) and does not add the targeting key to them.
