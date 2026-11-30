"""
Cross-platform interactive verification script (no AWS credentials required).
Demonstrates:
  1. Python AST Security Allowlist blocking an LLM RCE exploit vs allowing a safe CSS patch.
  2. Dynamic 3-Phone Step Functions Allocator Lambda round-robin output (max_concurrency=3).
"""

import json
import os
import sys
import types

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(REPO_ROOT, "scraper-code"))
sys.path.insert(0, os.path.join(REPO_ROOT, "infra-compute"))

from common.patch_validator import validate_candidate_ast


def demo_ast_guard():
    print("=" * 65)
    print("1. DEVSECOPS AST SECURITY ALLOWLIST DEMO (patch_validator.py)")
    print("=" * 65)
    base_code = (
        "def extract_fare(page):\n"
        "    return page.locator('.old-price').inner_text()\n"
    )
    safe_patch = base_code.replace(".old-price", ".new-fare-box")
    evil_patch = base_code + "    __import__('os').system('whoami')\n"

    ok_safe, msg_safe = validate_candidate_ast(base_code, safe_patch)
    ok_evil, msg_evil = validate_candidate_ast(base_code, evil_patch)

    print(f"  [+] Safe CSS Selector Patch -> allowed={ok_safe} | {msg_safe}")
    print(f"  [!] Malicious RCE Patch     -> allowed={ok_evil} | {msg_evil}")
    assert ok_safe is True and ok_evil is False


def demo_lambda_allocator():
    print("\n" + "=" * 65)
    print("2. DYNAMIC 3-PHONE STEP FUNCTIONS ALLOCATOR (lambda_helper.py)")
    print("=" * 65)
    os.environ["S3_BUCKET_NAME"] = "demo-apix-data-lake"
    os.environ["PHONE_IPS"] = "100.64.0.10,100.64.0.11,100.64.0.12"

    # Mock boto3 so reviewers can run this locally without AWS credentials
    sys.modules["boto3"] = types.SimpleNamespace(client=lambda *a, **k: None)

    import lambda_helper

    payload = lambda_helper.lambda_handler({"action": "allocate"}, None)
    print(json.dumps(payload, indent=2))
    assert payload["max_concurrency"] == 3
    assert len(payload["tasks"]) == 6


if __name__ == "__main__":
    demo_ast_guard()
    demo_lambda_allocator()
    print("\n[+] All local interactive verifications passed!")
