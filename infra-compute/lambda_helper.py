import os
import json
import boto3
from datetime import datetime, timezone, timedelta

s3 = boto3.client("s3")
sns = boto3.client("sns")
IST = timezone(timedelta(hours=5, minutes=30))

ALL_OTAS = ["easemytrip", "goibibo", "mmt", "ixigo", "cleartrip", "yatra"]


def get_latest_ota_csv(bucket: str, run_date: str, ota: str):
    """Finds the latest timestamped CSV (e.g. processed/2026-11-27/easemytrip_17-35-00.csv)"""
    prefix = f"processed/{run_date}/{ota}"
    try:
        resp = s3.list_objects_v2(Bucket=bucket, Prefix=prefix)
        contents = [
            obj for obj in resp.get("Contents", [])
            if obj["Key"].endswith(".csv")
        ]
        if not contents:
            return None
        contents.sort(key=lambda x: x["LastModified"], reverse=True)
        return contents[0]
    except Exception:
        return None


def lambda_handler(event, context):
    action = event.get("action", "allocate")
    bucket = os.environ["S3_BUCKET_NAME"]
    sns_topic_arn = os.environ.get("SNS_TOPIC_ARN", "")
    phone_ips_raw = os.environ.get("PHONE_IPS", "100.64.0.10")
    phone_ips = [ip.strip() for ip in phone_ips_raw.split(",") if ip.strip()]
    if not phone_ips:
        phone_ips = ["100.64.0.10"]

    run_date = event.get("run_date") or datetime.now(IST).strftime("%Y-%m-%d")
    yg_routes = str(event.get("yg_routes", ""))
    yg_windows = str(event.get("yg_windows", ""))
    resume_only = bool(event.get("resume_only", False))

    if action == "allocate":
        tasks = []
        for idx, ota in enumerate(ALL_OTAS):
            if resume_only and get_latest_ota_csv(bucket, run_date, ota) is not None:
                continue
            phone_ip = phone_ips[idx % len(phone_ips)]
            tasks.append({
                "ota": ota,
                "phone_ip": phone_ip,
                "exit_node_arg": f"--exit-node={phone_ip} --exit-node-allow-lan-access=true",
                "run_date": run_date,
                "yg_routes": yg_routes,
                "yg_windows": yg_windows
            })

        return {
            "run_date": run_date,
            "max_concurrency": min(len(phone_ips), max(1, len(tasks))),
            "tasks": tasks
        }

    elif action == "audit":
        missing_or_empty = []
        verified = []
        for ota in ALL_OTAS:
            latest_obj = get_latest_ota_csv(bucket, run_date, ota)
            if not latest_obj:
                missing_or_empty.append(f"{ota} (MISSING)")
            else:
                size = latest_obj.get("Size", 0)
                fname = latest_obj["Key"].split("/")[-1]
                if size < 100:
                    missing_or_empty.append(f"{fname} (EMPTY: {size}B)")
                else:
                    verified.append(f"{fname} ({size}B)")

        status = "SUCCESS" if len(missing_or_empty) == 0 else "PARTIAL_FAILURE"
        summary = (
            f"MoSPI-APIx Daily Scrape Audit ({run_date})\n"
            f"Status: {status}\n"
            f"Verified ({len(verified)}/6): {', '.join(verified) if verified else 'None'}\n"
            f"Missing/Failed ({len(missing_or_empty)}/6): {', '.join(missing_or_empty) if missing_or_empty else 'None'}"
        )

        if sns_topic_arn:
            subject = f"[MoSPI-APIx] {status}: {len(verified)}/6 OTAs Verified ({run_date})"
            sns.publish(TopicArn=sns_topic_arn, Subject=subject[:100], Message=summary)

        return {
            "run_date": run_date,
            "audit_status": status,
            "verified_count": len(verified),
            "missing_count": len(missing_or_empty),
            "summary": summary
        }

    raise ValueError(f"Unknown action: {action}")
