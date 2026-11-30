"""
Master Worker (Parent Process inside Fargate Container):
  1. Verifies inside Real Google Chrome (via ipinfo.io/json) that traffic exits
     through a 5G Mobile ISP and NEVER leaks through Amazon/AWS Datacenter IP.
  2. Pulls hash-verified & non-rejected AI patches from S3 on boot.
  3. Strips AWS IAM container credentials before spawning <ota>/orchestrator.py.
  4. Traps SIGTERM to flush partial CSVs and logs to S3 before container stop.
  5. Uploads final verified Master CSV, logs, and newly committed AI patches to S3.
"""

import glob
import hashlib
import json
import os
import signal
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from typing import Optional

import boto3
from botocore.exceptions import ClientError
from playwright.sync_api import sync_playwright

from common.patch_validator import validate_candidate_ast

IST = timezone(timedelta(hours=5, minutes=30))

OTA_FOLDERS = {
    "goibibo": "goibibo",
    "easemytrip": "easemytrip",
    "ixigo": "ixigo",
    "cleartrip": "cleartrip",
    "yatra": "yatra",
    "mmt": "mmt/mmt_v3",
}

OTA_SCRIPTS = {
    "goibibo": "goibibo/goibibo.py",
    "easemytrip": "easemytrip/easemytrip.py",
    "ixigo": "ixigo/ixigo.py",
    "cleartrip": "cleartrip/cleartrip.py",
    "yatra": "yatra/yatra.py",
    "mmt": "mmt/mmt_v3/mmt.py",
}

CLOUD_DATACENTER_KEYWORDS = ("amazon", "aws", "ec2", "google cloud", "microsoft", "digitalocean", "hetzner", "linode")

CHILD_PROC: Optional[subprocess.Popen] = None
SIGTERM_RECEIVED = False


def sha256_file(path: str) -> str:
    return hashlib.sha256(open(path, "rb").read()).hexdigest()


def s3_client():
    return boto3.client("s3", region_name="ap-south-1")


def upload_to_s3(local_path: str, bucket: str, s3_key: str) -> bool:
    if not local_path or not os.path.exists(local_path):
        print(f"[-] File not found for S3 upload: {local_path}", flush=True)
        return False
    try:
        s3_client().upload_file(local_path, bucket, s3_key)
        print(f"[+] Uploaded to S3 -> s3://{bucket}/{s3_key}", flush=True)
        return True
    except Exception as e:
        print(f"[!] S3 Upload failed for {local_path}: {e}", flush=True)
        return False


def s3_read_json(bucket: str, key: str) -> Optional[dict]:
    try:
        resp = s3_client().get_object(Bucket=bucket, Key=key)
        return json.loads(resp["Body"].read().decode("utf-8"))
    except ClientError as e:
        if e.response["Error"]["Code"] in ("NoSuchKey", "404", "AccessDenied"):
            return None
        print(f"[~] Warning reading s3://{bucket}/{key}: {e}", flush=True)
        return None
    except Exception as e:
        print(f"[~] Warning parsing s3://{bucket}/{key}: {e}", flush=True)
        return None


def verify_browser_5g_exit_node(proxy_url: str) -> None:
    """
    Fail-Closed Check: Opens Real Google Chrome through the SOCKS5 proxy and
    navigates to https://ipinfo.io/json. Aborts immediately if the exit IP
    belongs to Amazon/AWS or if the 5G exit node tunnel is unreachable.
    """
    print(f"[*] Verifying Fail-Closed 5G Exit Node inside Chrome via {proxy_url}...", flush=True)
    last_err = ""

    for attempt in range(1, 6):
        try:
            with sync_playwright() as p:
                browser = p.chromium.launch(
                    executable_path="/usr/bin/google-chrome",
                    headless=False,
                    proxy={"server": proxy_url},
                    args=["--no-sandbox", "--disable-dev-shm-usage"],
                )
                page = browser.new_page()
                page.goto("https://ipinfo.io/json", timeout=15000, wait_until="domcontentloaded")
                raw_text = page.inner_text("body").strip()
                browser.close()

            info = json.loads(raw_text)
            ip = info.get("ip", "unknown")
            org = info.get("org", "unknown")
            country = info.get("country", "unknown")
            org_lower = org.lower()

            if any(cloud_kw in org_lower for cloud_kw in CLOUD_DATACENTER_KEYWORDS):
                if attempt < 5:
                    raise RuntimeError(f"Exit IP ({ip}) is still Cloud Datacenter '{org}' while Tailscale exit-node attaches")
                print(
                    f"[!] CRITICAL SECURITY ABORT: Browser exit IP ({ip}) belongs to Cloud Datacenter '{org}' after 5 attempts! "
                    f"Refusing to scrape on datacenter IP.",
                    flush=True,
                )
                sys.exit(1)

            print(f"[+] BROWSER 5G VERIFIED (Attempt {attempt}): Exit IP={ip} | Country={country} | ISP={org}", flush=True)
            return
        except Exception as e:
            last_err = str(e)
            print(f"[~] 5G Tunnel warming up (Attempt {attempt}/5): {last_err[:120]}... waiting 5s", flush=True)
            time.sleep(5)

    print(f"[!] FAIL-CLOSED ABORT: Could not verify 5G exit node inside Chrome after 5 attempts. Last error: {last_err}", flush=True)
    sys.exit(1)


def pull_verified_s3_patch(ota: str, bucket: str) -> str:
    """
    Checks S3 for an AI patch for this OTA.
    Applies it ONLY if:
      1. metadata.json's base_file_hash matches /app/baked_hashes.json
      2. status.json is NOT 'rejected'
      3. validate_candidate_ast(baked_code, patch_code) passes
    """
    rel_script = OTA_SCRIPTS[ota]
    abs_script = os.path.join("/app", rel_script)
    baked_hash = sha256_file(abs_script)

    if os.path.exists("/app/baked_hashes.json"):
        try:
            baked_map = json.load(open("/app/baked_hashes.json", encoding="utf-8"))
            baked_hash = baked_map.get(rel_script, baked_hash)
        except Exception:
            pass

    meta = s3_read_json(bucket, f"code-patches/{ota}/metadata.json")
    if not meta:
        print(f"[*] No S3 patch metadata found for '{ota}'. Running baked image code.", flush=True)
        return baked_hash

    patch_base_hash = meta.get("base_file_hash", "")
    if patch_base_hash != baked_hash:
        print(
            f"[~] S3 patch base_file_hash ({patch_base_hash[:10]}...) != baked_hash ({baked_hash[:10]}...). "
            f"Docker image was updated — ignoring stale S3 patch.",
            flush=True,
        )
        return baked_hash

    status_obj = s3_read_json(bucket, f"code-patches/{ota}/status.json")
    if status_obj and status_obj.get("status", "").lower() == "rejected":
        print(f"[-] S3 patch for '{ota}' is marked REJECTED in status.json — skipping patch!", flush=True)
        return baked_hash

    try:
        resp = s3_client().get_object(Bucket=bucket, Key=f"code-patches/{ota}/patch.py")
        patch_code = resp["Body"].read().decode("utf-8")
        base_code = open(abs_script, encoding="utf-8").read()

        ok_ast, reason = validate_candidate_ast(base_code, patch_code)
        if not ok_ast:
            print(f"[!] S3 patch failed AST security check ({reason}) — refusing to apply!", flush=True)
            return baked_hash

        open(abs_script, "w", encoding="utf-8").write(patch_code)
        print(f"[+] Hot-swapped {rel_script} with verified S3 AI patch (base_hash={baked_hash[:10]}...)", flush=True)
    except Exception as e:
        print(f"[~] Could not download/apply S3 patch for '{ota}': {e}", flush=True)

    return baked_hash


def flush_outputs_to_s3(ota: str, ota_dir: str, bucket: str, baked_hash: str, is_partial: bool = False) -> None:
    """Uploads Master CSV, RunningLogs.txt, and any newly committed AI patch to S3."""
    today_str = datetime.now(IST).strftime("%Y-%m-%d")
    tag = "PARTIAL (SIGTERM)" if is_partial else "FINAL"
    print(f"[*] Flushing {tag} outputs for '{ota}' to S3...", flush=True)

    csv_files = glob.glob(os.path.join(ota_dir, "output", "*_flights_*.csv"))
    if csv_files:
        latest_csv = max(csv_files, key=os.path.getmtime)
        run_ts = datetime.now(IST).strftime("%H-%M-%S")
        upload_to_s3(latest_csv, bucket, f"processed/{today_str}/{ota}_{run_ts}.csv")
    else:
        print(f"[-] No Master CSV found in {ota_dir}/output/", flush=True)

    log_file = os.path.join(ota_dir, "RunningLogs.txt")
    if os.path.exists(log_file):
        stamp = datetime.now(IST).strftime("%Y%m%d_%H%M%S")
        suffix = "partial" if is_partial else "final"
        upload_to_s3(log_file, bucket, f"logs/{today_str}/{ota}_{stamp}_{suffix}.log")

    abs_script = os.path.join("/app", OTA_SCRIPTS[ota])
    current_hash = sha256_file(abs_script)
    diffs = sorted(glob.glob(os.path.join(ota_dir, "patches", "*.diff")))
    if diffs and current_hash != baked_hash:
        latest_diff = diffs[-1]
        print(f"[+] Detected newly committed AI Healer patch for '{ota}'! Syncing to S3...", flush=True)
        upload_to_s3(abs_script, bucket, f"code-patches/{ota}/patch.py")
        upload_to_s3(latest_diff, bucket, f"code-patches/{ota}/patch.diff")

        meta_path = "/tmp/patch_metadata.json"
        meta_data = {
            "ota": ota,
            "base_file_hash": baked_hash,
            "patched_file_hash": current_hash,
            "committed_at": datetime.now(IST).isoformat(),
        }
        json.dump(meta_data, open(meta_path, "w", encoding="utf-8"), indent=2)
        upload_to_s3(meta_path, bucket, f"code-patches/{ota}/metadata.json")


def main():
    global CHILD_PROC, SIGTERM_RECEIVED

    ota = os.getenv("OTA", "easemytrip").strip().lower()
    bucket = os.getenv("S3_BUCKET_NAME", "mospi-apix-data-123456789012").strip()
    proxy_url = os.getenv("PROXY_SERVER", "socks5://127.0.0.1:1055").strip()

    if ota not in OTA_FOLDERS:
        print(f"[!] Unknown OTA '{ota}'. Valid: {list(OTA_FOLDERS.keys())}", flush=True)
        sys.exit(1)

    ota_dir = os.path.join("/app", OTA_FOLDERS[ota])
    orchestrator_path = os.path.join(ota_dir, "orchestrator.py")

    # 1. Fail-Closed Browser 5G ISP Verification
    verify_browser_5g_exit_node(proxy_url)

    # 2. Pull verified S3 patch (if any) and record baked hash
    baked_hash = pull_verified_s3_patch(ota, bucket)

    # 3. Register SIGTERM handler for emergency S3 flush
    def _handle_sigterm(signum, frame):
        global SIGTERM_RECEIVED
        SIGTERM_RECEIVED = True
        print(f"\n[!] Received SIGTERM (signal {signum})! Stopping scraper & flushing partial data to S3...", flush=True)
        if CHILD_PROC and CHILD_PROC.poll() is None:
            CHILD_PROC.terminate()
            try:
                CHILD_PROC.wait(timeout=15)
            except subprocess.TimeoutExpired:
                CHILD_PROC.kill()
        flush_outputs_to_s3(ota, ota_dir, bucket, baked_hash, is_partial=True)
        sys.exit(0)

    signal.signal(signal.SIGTERM, _handle_sigterm)
    signal.signal(signal.SIGINT, _handle_sigterm)

    # 4. Prepare isolated child environment (Strip AWS IAM credentials!)
    child_env = os.environ.copy()
    for proxy_var in ("GOIBIBO_PROXY", "EMT_PROXY", "IXIGO_PROXY", "CLEARTRIP_PROXY", "YATRA_PROXY", "MMT_PROXY"):
        child_env[proxy_var] = proxy_url

    child_env.pop("AWS_CONTAINER_CREDENTIALS_RELATIVE_URI", None)
    child_env.pop("AWS_CONTAINER_AUTHORIZATION_TOKEN", None)

    print(f"[*] Starting Orchestrator for OTA='{ota}' via proxy {proxy_url}...", flush=True)
    CHILD_PROC = subprocess.Popen([sys.executable, "-u", orchestrator_path], cwd=ota_dir, env=child_env)
    ret_code = CHILD_PROC.wait()

    if not SIGTERM_RECEIVED:
        print(f"[*] Orchestrator finished with exit code {ret_code}", flush=True)
        flush_outputs_to_s3(ota, ota_dir, bucket, baked_hash, is_partial=False)


if __name__ == "__main__":
    main()
