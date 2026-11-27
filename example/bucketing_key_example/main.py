"""
bucketingKey demo for the Split OpenFeature provider (Python).

Shows that evaluating through OpenFeature with a `bucketingKey` context attribute returns exactly what
the Split SDK returns when called directly with the equivalent Key(matching, bucketing): same treatment,
same config, same impression (keyName / bucketingKey). Runs online against Split stage.

-----------------------------------------------------------------------------------------------------
WHAT CHANGED IN THE API
-----------------------------------------------------------------------------------------------------
Split identifies a user with two keys:

  * matching key  - WHO the user is. Individual targets, segments and targeting rules match on it.
                    In OpenFeature this is the context's `targeting_key`.
  * bucketing key - WHERE the user lands in a percentage rollout. Split hashes this key to pick the
                    bucket (0-99). If you don't set one, Split buckets on the matching key.

Until now the provider always called the SDK with the matching key only, so there was no way to bucket
on anything else. The provider now reads an optional `bucketingKey` context attribute:

  OpenFeature evaluation context                        | Split SDK call made by the provider
  ------------------------------------------------------+-------------------------------------------------
  targeting_key="u1", {plan: "pro"}                     | get_treatment_with_config("u1", flag, {plan})
  targeting_key="u1", {bucketingKey: "b1", plan: "pro"} | get_treatment_with_config(Key("u1", "b1"), flag, {plan})
  targeting_key="u1", {bucketingKey: " b1 ", ...}       | get_treatment_with_config(Key("u1", "b1"), ...)  (trimmed)
  targeting_key="u1", {bucketingKey: "  " | 5 | True}   | get_treatment_with_config("u1", ...)  + warning
  targeting_key="u1", {bucketingKey: None}              | get_treatment_with_config("u1", ...)  (no warning)
  targeting_key=None / ""                               | no SDK call: default value, TARGETING_KEY_MISSING

The 5 rules:
  R1. A non-blank string `bucketingKey` is trimmed and sent as the bucketing key: Key(targeting_key, bk).
  R2. A blank or non-string value (number, bool, dict, list) is ignored with a warning that names the
      attribute and the reason ("blank" / "not a string") but never the value; the evaluation still
      succeeds with the targeting key only. Absent or None is ignored silently.
  R3. `bucketingKey` (exact name only) is removed from the attributes sent to Split. `BucketingKey` and
      `bucketing_key` are ordinary attributes and are forwarded unchanged.
  R4. targeting_key is still required: missing or empty -> default value with TARGETING_KEY_MISSING.
  R5. track() uses the targeting key only. -> NOT APPLICABLE in this provider: openfeature_sdk 0.8.3 has
      no Tracking API, so the Python provider has no track(). Nothing to demo here.

Usage:

    from openfeature import api
    from openfeature.evaluation_context import EvaluationContext

    # Bucket every user of account 42 together: they all land in the same rollout bucket, so a 50/50
    # rollout gives the whole account the same treatment, while individual targets / rules still match
    # on "user-123". Same idea gives one user a stable bucket across identities (anonymous id, device
    # id, logged-in id): use the stable id as bucketingKey.
    context = EvaluationContext(
        targeting_key="user-123",
        attributes={"bucketingKey": "account-42", "plan": "pro"},
    )
    value = api.get_client().get_string_value("my_flag", "off", context)

-----------------------------------------------------------------------------------------------------
HOW THE DEMO WORKS
-----------------------------------------------------------------------------------------------------
One Split factory/client is created here, with a capturing impression listener and impressionsMode
DEBUG (every evaluation produces an impression). The same client is passed to the provider
(`SplitProvider({"SplitClient": client})`), so the OpenFeature path and the direct SDK path share one
cache: any difference in the results comes from the provider, not from the two clients having different
data. Every evaluation runs twice (A: OpenFeature, B: SDK) and the results and impressions are compared.

Run:  ./run.sh     (or: python3 main.py, with openfeature_sdk and splitio_client installed)
"""

import logging
import os
import ssl
import sys
import threading
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parents[1]
# Use the provider from this checkout, not a released version from PyPI.
sys.path.insert(0, str(REPO_ROOT))

from openfeature import api  # noqa: E402
from openfeature.evaluation_context import EvaluationContext  # noqa: E402
from openfeature.exception import ErrorCode  # noqa: E402
from splitio import get_factory  # noqa: E402
from splitio.client.key import Key  # noqa: E402
from splitio.client.listener import ImpressionListener  # noqa: E402
from splitio.exceptions import TimeoutException  # noqa: E402

from split_openfeature_provider import SplitProvider  # noqa: E402

PLACEHOLDER_KEY = "replace-with-your-sdk-key"
OF_DEFAULT = "of-default"
IMPRESSION_TIMEOUT_S = 2.0
PROVIDER_LOGGER = "split_openfeature_provider.split_provider"
ABSENT = object()  # marker: no bucketingKey attribute in the context at all
SWEEP_SIZE = 100


# ---------------------------------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------------------------------
def load_env(path: Path) -> None:
    """Minimal .env reader (KEY=VALUE lines). Real environment variables win over the file."""
    if not path.exists():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        name, value = line.split("=", 1)
        os.environ.setdefault(name.strip(), value.strip().strip('"').strip("'"))


def ensure_ca_bundle() -> None:
    """Give streaming a CA bundle when the interpreter has none.

    The SDK polls over `requests`, which ships its own CAs (certifi), but streaming (SSE) uses plain
    http.client, which relies on the interpreter's OpenSSL CA file. python.org macOS builds have no CA
    file until "Install Certificates.command" is run, so the SSE handshake fails with
    CERTIFICATE_VERIFY_FAILED. In that case, point OpenSSL at certifi. An explicit SSL_CERT_FILE wins.
    """
    if os.environ.get("SSL_CERT_FILE") or os.path.exists(ssl.get_default_verify_paths().openssl_cafile):
        return
    import certifi
    os.environ["SSL_CERT_FILE"] = certifi.where()


def require_config() -> dict:
    load_env(HERE / ".env")
    sdk_key = os.environ.get("SPLIT_API_KEY", "").strip()
    if not sdk_key or sdk_key == PLACEHOLDER_KEY:
        print("SPLIT_API_KEY is not set (or is still the placeholder).\n"
              f"Copy {HERE / '.env.example'} to {HERE / '.env'} and put your Split STAGE server-side SDK key in it.",
              file=sys.stderr)
        sys.exit(2)
    return {
        "key": sdk_key,
        "flag": os.environ.get("SPLIT_FLAG", "bucketing_demo"),
        # The Python SDK takes BASE urls: it appends "splitChanges", "v2/auth", "v1/metrics/..." itself,
        # so the HTTP bases end in /api, and the streaming base is the bare host (it appends /event-stream).
        "sdk": os.environ.get("SPLIT_SDK_URL", "https://sdk.split-stage.io/api"),
        "events": os.environ.get("SPLIT_EVENTS_URL", "https://events.split-stage.io/api"),
        "auth": os.environ.get("SPLIT_AUTH_URL", "https://auth.split-stage.io/api"),
        "streaming": os.environ.get("SPLIT_STREAMING_URL", "https://streaming.split-stage.io"),
        "telemetry": os.environ.get("SPLIT_TELEMETRY_URL", "https://telemetry.split-stage.io/api"),
    }


# ---------------------------------------------------------------------------------------------------
# Capturing impression listener + provider-warning capture
# ---------------------------------------------------------------------------------------------------
class CapturingListener(ImpressionListener):
    """Collects impressions so each evaluation's impression can be inspected."""

    def __init__(self):
        self._cond = threading.Condition()
        self._items = []

    def log_impression(self, data):
        with self._cond:
            self._items.append(data)
            self._cond.notify_all()

    def clear(self):
        with self._cond:
            self._items.clear()

    def wait_for(self, flag: str, timeout: float = IMPRESSION_TIMEOUT_S) -> Optional[dict]:
        def match():
            found = [d for d in self._items if d["impression"].feature_name == flag]
            return found[-1] if found else None
        with self._cond:
            self._cond.wait_for(lambda: match() is not None, timeout)
            return match()


class WarningCapture(logging.Handler):
    def __init__(self):
        super().__init__(level=logging.WARNING)
        self.messages = []

    def emit(self, record):
        self.messages.append(record.getMessage())


# ---------------------------------------------------------------------------------------------------
# One evaluation, both ways
# ---------------------------------------------------------------------------------------------------
@dataclass
class Outcome:
    treatment: Optional[str]
    config: Optional[str]
    impression: Optional[Any]  # splitio.models.impressions.Impression
    attributes: Optional[dict]  # attributes the SDK actually received (from the impression listener)
    warnings: list
    error_code: Optional[ErrorCode] = None


class Demo:
    def __init__(self, cfg: dict):
        self.flag = cfg["flag"]
        self.listener = CapturingListener()
        self.warnings = WarningCapture()
        provider_log = logging.getLogger(PROVIDER_LOGGER)
        provider_log.addHandler(self.warnings)
        provider_log.propagate = False  # shown in the table instead of interleaved with it

        # Shared Split factory: DEBUG impressions + capturing listener, pointed at stage.
        self.factory = get_factory(
            cfg["key"],
            config={"impressionsMode": "DEBUG", "impressionListener": self.listener},
            sdk_api_base_url=cfg["sdk"],
            events_api_base_url=cfg["events"],
            auth_api_base_url=cfg["auth"],
            streaming_api_base_url=cfg["streaming"],
            telemetry_api_base_url=cfg["telemetry"],
        )
        try:
            self.factory.block_until_ready(15)
        except TimeoutException:
            print("Split SDK was not ready after 15s. Check SPLIT_API_KEY (stage, server-side) and the URLs.",
                  file=sys.stderr)
            self.factory.destroy()
            sys.exit(3)
        self.split_client = self.factory.client()

        # The SAME client goes to the provider -> one cache for both paths.
        api.set_provider(SplitProvider({"SplitClient": self.split_client}))
        self.of_client = api.get_client()

    def _capture(self, fn):
        self.listener.clear()
        self.warnings.messages.clear()
        result = fn()
        data = self.listener.wait_for(self.flag)
        imp = data["impression"] if data else None
        attrs = data["attributes"] if data else None
        return result, imp, attrs, list(self.warnings.messages)

    def via_openfeature(self, targeting_key, bucketing=ABSENT) -> Outcome:
        attributes = {"plan": "pro"}
        if bucketing is not ABSENT:
            attributes["bucketingKey"] = bucketing
        context = EvaluationContext(targeting_key=targeting_key, attributes=attributes)

        # NEW API USAGE: bucketingKey goes in the OpenFeature context; string evaluation so any
        # treatment name works. Treatment = variant, Split config = flag_metadata["config"].
        details, imp, attrs, warns = self._capture(
            lambda: self.of_client.get_string_details(self.flag, OF_DEFAULT, context))
        return Outcome(details.variant, (details.flag_metadata or {}).get("config"), imp, attrs, warns,
                       details.error_code)

    def via_sdk(self, targeting_key, expected_bucket: Optional[str]) -> Outcome:
        key = Key(targeting_key, expected_bucket) if expected_bucket is not None else targeting_key
        # REFERENCE: what the provider is expected to do, written by hand against the Split SDK.
        # Attributes are {plan} only: this provider forwards the context attributes (minus bucketingKey)
        # and does not add targetingKey to them.
        (treatment, config), imp, attrs, warns = self._capture(
            lambda: self.split_client.get_treatment_with_config(key, self.flag, {"plan": "pro"}))
        return Outcome(treatment, config, imp, attrs, warns)

    # -----------------------------------------------------------------------------------------------
    def compare(self, of: Outcome, sdk: Outcome, targeting_key, expected_bucket, expect_warning) -> list:
        """Return a list of problems; empty means PASS."""
        problems = []
        if of.treatment != sdk.treatment:
            problems.append(f"treatment {of.treatment!r} != {sdk.treatment!r}")
        if of.config != sdk.config:
            problems.append(f"config {of.config!r} != {sdk.config!r}")
        if of.impression is None or sdk.impression is None:
            problems.append("no impression (OF)" if of.impression is None else "no impression (SDK)")
        else:
            for side, imp in (("OF", of.impression), ("SDK", sdk.impression)):
                if imp.matching_key != targeting_key:
                    problems.append(f"{side} keyName {imp.matching_key!r} != {targeting_key!r}")
                if imp.bucketing_key != expected_bucket:
                    problems.append(f"{side} bucketingKey {imp.bucketing_key!r} != {expected_bucket!r}")
            if of.attributes != sdk.attributes:  # R3: bucketingKey must not reach Split as an attribute
                problems.append(f"attributes {of.attributes} != {sdk.attributes}")
        if expect_warning and len(of.warnings) != 1:
            problems.append(f"expected 1 bucketingKey warning, got {len(of.warnings)}")
        if not expect_warning and of.warnings:
            problems.append(f"unexpected warning: {of.warnings}")
        return problems

    def run_pair(self, targeting_key, bucketing, expected_bucket, expect_warning=False):
        of = self.via_openfeature(targeting_key, bucketing)
        sdk = self.via_sdk(targeting_key, expected_bucket)
        return of, sdk, self.compare(of, sdk, targeting_key, expected_bucket, expect_warning)

    def flag_summary(self) -> str:
        view = self.factory.manager().split(self.flag)
        if view is None:
            return f"flag '{self.flag}' NOT FOUND in this environment - create it first (see README)"
        return (f"flag '{self.flag}': treatments={view.treatments} killed={view.killed} "
                f"default={view.default_treatment} changeNumber={view.change_number}")

    def shutdown(self):
        api.shutdown()
        done = threading.Event()
        self.factory.destroy(done)
        done.wait(5)


# ---------------------------------------------------------------------------------------------------
# Section 1: one row per case
# ---------------------------------------------------------------------------------------------------
@dataclass
class Case:
    name: str
    rule: str
    targeting_key: str
    bucketing: Any  # value of the bucketingKey attribute, or ABSENT
    expected_bucket: Optional[str]  # bucketing key the SDK must see (None = matching key only)
    expect_warning: bool = False


CASES = [
    # R1 baseline: no bucketingKey -> plain matching key, Split buckets on "user-1".
    Case("targetingKey only", "R1", "user-1", ABSENT, None),
    # R1: valid string -> Key("user-1", "bucket-A").
    Case('valid "bucket-A"', "R1", "user-1", "bucket-A", "bucket-A"),
    # R1: surrounding whitespace is trimmed -> same bucket as the previous row.
    Case('padded " bucket-A "', "R1 trim", "user-1", " bucket-A ", "bucket-A"),
    # R1: different user, same bucketing key -> same bucket as user-1 (unless user-2 is targeted).
    Case('user-2 + "bucket-A"', "R1", "user-2", "bucket-A", "bucket-A"),
    # R1: same user, different bucketing key -> may land elsewhere in the rollout.
    Case('user-2 + "bucket-B"', "R1", "user-2", "bucket-B", "bucket-B"),
    # R2: blank -> ignored with a warning, evaluated with the targeting key only.
    Case('blank "   "', "R2 warn", "user-1", "   ", None, True),
    # R2: empty -> same as blank.
    Case('empty ""', "R2 warn", "user-1", "", None, True),
    # R2: number -> "not a string" warning; the value 12345 must not appear in the log.
    Case("number 12345", "R2 warn", "user-1", 12345, None, True),
    # R2: bool -> "not a string" warning.
    Case("bool true", "R2 warn", "user-1", True, None, True),
    # R2: explicit None -> ignored WITHOUT a warning.
    Case("null", "R2 silent", "user-1", None, None),
]


def fmt_imp(imp) -> str:
    if imp is None:
        return "(none)"
    return f"{imp.matching_key}/{imp.bucketing_key if imp.bucketing_key is not None else '-'}"


def section_cases(demo: Demo) -> int:
    print("\nSECTION 1 - one row per case (A = OpenFeature, B = Split SDK direct)")
    header = f"{'case':<22} {'rule':<9} {'OF treatment':<14} {'SDK treatment':<14} " \
             f"{'OF imp key/bucket':<20} {'SDK imp key/bucket':<20} {'warn':<5} result"
    print(header)
    print("-" * len(header))
    failures = 0
    notes = []
    for case in CASES:
        of, sdk, problems = demo.run_pair(case.targeting_key, case.bucketing, case.expected_bucket,
                                          case.expect_warning)
        # R2: the warning must name the attribute and reason but never the value.
        for w in of.warnings:
            if case.bucketing not in (ABSENT, None) and str(case.bucketing).strip() and str(case.bucketing) in w:
                problems.append("warning leaks the value")
        failures += bool(problems)
        print(f"{case.name:<22} {case.rule:<9} {str(of.treatment):<14} {str(sdk.treatment):<14} "
              f"{fmt_imp(of.impression):<20} {fmt_imp(sdk.impression):<20} {'yes' if of.warnings else '-':<5} "
              f"{'PASS' if not problems else 'FAIL'}")
        if problems:
            notes.append(f"  {case.name}: " + "; ".join(problems))
        for w in of.warnings:
            notes.append(f"  {case.name}: warning -> \"{w}\"")
    for n in notes:
        print(n)

    # R4: targeting key is still required, bucketingKey doesn't replace it (no SDK call is made).
    for tk in (None, ""):
        details = demo.of_client.get_string_details(
            demo.flag, OF_DEFAULT, EvaluationContext(targeting_key=tk, attributes={"bucketingKey": "bucket-A"}))
        ok = details.value == OF_DEFAULT and details.error_code == ErrorCode.TARGETING_KEY_MISSING
        failures += not ok
        print(f"  R4 targetingKey={tk!r} + bucketingKey -> value={details.value!r} "
              f"error={details.error_code} {'PASS' if ok else 'FAIL'}")
    return failures


# ---------------------------------------------------------------------------------------------------
# Section 2: sweep
# ---------------------------------------------------------------------------------------------------
def section_sweep(demo: Demo) -> int:
    print(f"\nSECTION 2 - sweep: {SWEEP_SIZE} users, with bucketingKey=\"shared-bucket\" and without")
    mismatches = 0
    dist = {"shared-bucket": (Counter(), Counter()), "no bucketingKey": (Counter(), Counter())}
    for i in range(SWEEP_SIZE):
        tk = f"sweep-user-{i}"
        for group, bucketing, expected in (("shared-bucket", "shared-bucket", "shared-bucket"),
                                           ("no bucketingKey", ABSENT, None)):
            of, sdk, problems = demo.run_pair(tk, bucketing, expected)
            dist[group][0][of.treatment] += 1
            dist[group][1][sdk.treatment] += 1
            if problems:
                mismatches += 1
                if mismatches <= 5:
                    print(f"  MISMATCH {tk} [{group}]: " + "; ".join(problems))
    print(f"  mismatches: {mismatches} / {SWEEP_SIZE * 2}")
    for group, (of_c, sdk_c) in dist.items():
        print(f"  {group:<16} OF : {dict(sorted(of_c.items()))}")
        print(f"  {'':<16} SDK: {dict(sorted(sdk_c.items()))}")
    shared = dist["shared-bucket"][0]
    print("  -> shared-bucket users all got ONE treatment (expected: they share a bucket)" if len(shared) == 1
          else "  -> shared-bucket users got different treatments: some are individually targeted or matched by a rule")
    return mismatches


# ---------------------------------------------------------------------------------------------------
def main() -> int:
    cfg = require_config()
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    ensure_ca_bundle()
    demo = Demo(cfg)
    total_failures = 0
    rounds = 0
    try:
        while True:
            rounds += 1
            print(f"\n================ ROUND {rounds} ================")
            print(demo.flag_summary())
            failures = section_cases(demo) + section_sweep(demo)
            total_failures += failures
            print(f"\nRound {rounds}: {'PASS' if failures == 0 else f'FAIL ({failures} problems)'}")
            try:
                answer = input("\nChange the flag in the UI, then press Enter to evaluate again (q + Enter to quit): ")
            except EOFError:
                answer = "q"
            if answer.strip().lower() == "q":
                break
    except KeyboardInterrupt:
        print()
    finally:
        demo.shutdown()
    print(f"\nRESULT: {'PASS' if total_failures == 0 else 'FAIL'} ({rounds} round(s), {total_failures} problem(s))")
    return 0 if total_failures == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
