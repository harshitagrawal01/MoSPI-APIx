# MoSPI-APIx — Cloud Infrastructure & DevSecOps Pipeline

[![CI/CD Pipeline](https://github.com/harshitagrawal01/MoSPI-APIx/actions/workflows/ci_pipeline.yml/badge.svg)](https://github.com/harshitagrawal01/MoSPI-APIx/actions/workflows/ci_pipeline.yml)

This repository contains the cloud infrastructure, container runtime, orchestration, and security tooling I built for our 6-member **Smart India Hackathon 2026** team project (`MoSPI-APIx` — a daily airfare price-index ingestion pipeline).

**My Role:** I owned the end-to-end **AWS compute, containerization, residential egress networking, Step Functions orchestration, AST patch sandboxing, and CI/CD pipeline** (`infra-compute/`, `scraper-code/Dockerfile`, `master_worker.py`, `patch_validator.py`, `test_guards.py`, and `.github/workflows/ci_pipeline.yml`). A teammate provisioned the base VPC/IAM layer (`infra/core/`), and the rest of the team built the site-specific scrapers and downstream index dashboard.

> *Scope Note: Proprietary site-specific DOM scrapers and raw CSV datasets are omitted from this public repo. All AWS account IDs, emails, and device IPs have been sanitized to RFC-6598 / example placeholders (`123456789012`, `100.64.0.10–12`), and the security guards, unit tests, and Lambda allocator can be run locally in 30 seconds below.*

---

## System Architecture

```mermaid
flowchart TD
    Triggers["EventBridge (12:05 AM Nightly / 6 AM Watchdog) or Manual Run"] --> SFN["AWS Step Functions (mospi-apix-orchestrator)"]
    SFN -->|"1. AllocatePhones"| LambdaAlloc["Helper Lambda (Round-Robin 3x 5G Exit Nodes, max_concurrency=3)"]
    LambdaAlloc --> MapState["2. Dynamic Map State (Per-OTA Fault Isolation)"]

    subgraph FargateCluster["AWS ECS Fargate Spot (4:1 Ratio) — Shared awsvpc Namespace"]
        direction LR
        T1["Task 1 (OTA 1 / 4)\nTailscale SOCKS5 :1055\n-> 5G Exit Node #1"]
        T2["Task 2 (OTA 2 / 5)\nTailscale SOCKS5 :1055\n-> 5G Exit Node #2"]
        T3["Task 3 (OTA 3 / 6)\nTailscale SOCKS5 :1055\n-> 5G Exit Node #3"]
    end

    MapState --> T1
    MapState --> T2
    MapState --> T3

    subgraph SelfHeal["LLM Self-Healing & DevSecOps Sandbox"]
        direction LR
        Healer["Selector Break -> DeepSeek LLM\n(60m Budget, Stripped IAM Creds)"] --> AST{"Python AST Allowlist\n(patch_validator.py)"}
        AST -->|"Disallowed Op"| Drop["Block & Discard"]
        AST -->|"AST Clean"| Canary["Canary Test\n(rules.py Judge)"]
    end

    T1 -->|"On Selector Break"| Healer
    T2 -->|"On Selector Break"| Healer
    T3 -->|"On Selector Break"| Healer
    Canary -->|"Verified + SHA-256 Pinned"| S3

    T1 -->|"Free S3 Gateway Endpoint"| S3[("S3 Data Lake\nprocessed/ | logs/ | backup/ | code-patches/")]
    T2 -->|"Free S3 Gateway Endpoint"| S3
    T3 -->|"Free S3 Gateway Endpoint"| S3
    S3 -.->|"Boot Hot-Swap (Hash + status != rejected)"| T1

    GH["GitHub Actions (Job 4)\nClosed Unmerged auto-heal/* PR"] -.->|"status=rejected"| S3

    MapState -->|"3. AuditS3AndAlert"| LambdaAudit["Helper Lambda (Verify 6/6 Daily CSVs)"]
    S3 -.-> LambdaAudit
    LambdaAudit --> SNS["AWS SNS Email Alert"]
```

---

## Key Engineering Decisions & Trade-Offs

### 1. Cutting Cloud Costs by Dropping the NAT Gateway (`infra/core/` & `infra-compute/`)
In an earlier AWS project, leaving a NAT Gateway running cost over `$33/month` even when idle. Here, we placed Fargate tasks in public subnets locked down with a **zero-inbound security group (`ingress = []`)** and routed all S3 uploads through a **free S3 Gateway VPC Endpoint**. Compute runs on **Fargate Spot (`4:1` Spot-to-On-Demand ratio)** at `2 vCPU / 8 GB RAM`, with `stopTimeout = 120s` and a Python `SIGTERM` handler in `master_worker.py` that flushes partial CSVs and logs to S3 if AWS reclaims a Spot task mid-run. Terraform state is split into `core/terraform.tfstate` and `compute/terraform.tfstate` in S3 so two people never collide on state locks.

### 2. Userspace Tailscale SOCKS5 Residential Egress Mesh (`fargate.tf` & `master_worker.py`)
- **Why residential egress was needed:** Our pipeline only collects publicly visible airfare quotes for a hackathon price-index prototype at a strict, low rate limit (30 searches per portal per day with randomized inter-route pauses). However, Indian travel portals routinely drop or serve empty pages to AWS datacenter ASNs. Routing our low-volume jobs through our own team members' 5G Android devices over Tailscale gave us reliable, clean responses without paid proxy vendors.
- **Why userspace SOCKS5 (`127.0.0.1:1055`):** AWS Fargate strips `CAP_NET_ADMIN` and `/dev/net/tun`, so standard kernel WireGuard VPNs fail at startup. Running `tailscale-sidecar` in userspace mode (`--tun=userspace-networking --socks5-server=localhost:1055`) inside the same `awsvpc` task namespace lets `scraper-container` (`dependsOn: HEALTHY`) route Chrome through localhost without root privileges.
- **Fail-closed egress check:** Before touching any portal, `master_worker.py` launches Chrome via `socks5://127.0.0.1:1055` to check `https://ipinfo.io/json`. If the exit ASN still belongs to a cloud datacenter (`Amazon`, `AWS`, `Google`, `Microsoft`, etc.) after 5 handshake retries, the container aborts immediately.

### 3. Step Functions Orchestration & Fault Isolation (`orchestration.tf` & `lambda_helper.py`)
- **Dynamic concurrency:** `lambda_helper.py` reads `PHONE_IPS`, sets `max_concurrency = len(phone_ips)`, and assigns all 6 portals round-robin across available 5G exit nodes. Adding a 4th phone scales concurrency automatically without editing the state machine.
- **Fault isolation & watchdog:** Each `ecs:runTask.sync` iteration is wrapped in a `Catch` block with `ResultPath = "$.task_result"` so a failure in one portal never aborts the other five. A `6:00 AM IST` watchdog (`"resume_only": true`) retries only missing portals, and each run writes IST-timestamped CSVs (`processed/<YYYY-MM-DD>/<ota>_<HH-MM-SS>.csv`) so repeated manual runs never overwrite earlier snapshots.

### 4. Sandboxing Autonomous LLM DOM Patches (`patch_validator.py`, `master_worker.py`, `ci_pipeline.yml`)
When a portal changes its HTML selectors, our self-healer asks an LLM to propose a small patch. Running AI-generated code inside an AWS container is a serious RCE risk, so I built four layers of defense:
1. **Python AST Allowlist (`common/patch_validator.py`):** Diffs `ast.dump()` node fingerprints against the baseline script and rejects any patch that introduces new imports, alters `open()` arguments, or touches `__import__`, `eval`, `exec`, `subprocess`, or `os.environ`.
2. **Baked SHA-256 Pinning (`Dockerfile`):** Build time writes `/app/baked_hashes.json`. On boot, `master_worker.py` ignores any S3 patch whose `base_file_hash` does not match the current image.
3. **IAM Credential Stripping (`master_worker.py`):** `AWS_CONTAINER_CREDENTIALS_RELATIVE_URI` is stripped from the child scraper process environment before spawning it, and the task IAM role explicitly denies writes to `*/status.json`.
4. **4-Job GitHub Actions CI/CD (`.github/workflows/ci_pipeline.yml`):**
   - **Job 1:** Secret/bloat scan, 8 unit tests, and core AST syntax audit.
   - **Job 2:** Offline `terraform validate` across both `infra/core` and `infra-compute`.
   - **Job 3:** Manual-dispatch Docker Buildx build with in-container smoke tests (`google-chrome`, `xvfb-run`, `xauth`, `baked_hashes.json`) and keyless OIDC push to ECR.
   - **Job 4:** Closed-PR hook that writes `status=rejected` to S3 `status.json` whenever a reviewer closes an unmerged `auto-heal/*` PR.

---

## ⚡ 30-Second Local Verification (No AWS Account Required)

Clone the repo and run the unit tests, AST exploit demo, and 3-phone Lambda allocator locally — no AWS credentials or `pip install` needed:

```bash
git clone https://github.com/harshitagrawal01/MoSPI-APIx.git
cd MoSPI-APIx
```

### 1. Run the 8 Unit Tests (Fare Accounting Judge + AST Security Allowlist)
```bash
python3 scraper-code/tests/test_guards.py
```
*Verifies fare math checks, fake flight rejection, `open("/etc/passwd")` blocking, `__import__("os")` RCE blocking, and `os.environ` exfiltration blocking (`Ran 8 tests in 0.004s — OK`).*

### 2. Run the Interactive AST Exploit & 3-Phone Lambda Allocator Demo
```bash
python3 scripts/demo_verify.py
```
*Runs on Windows, macOS, and Linux. Tests a safe CSS patch vs. a malicious RCE patch against `patch_validator.py`, then simulates `lambda_helper.py` allocating 6 portals across 3 exit nodes (`max_concurrency: 3`).*

### 3. Offline Terraform Validation (Requires Terraform CLI)
```bash
(cd infra/core && terraform init -backend=false && terraform validate)
(cd infra-compute && terraform init -backend=false && terraform validate)
```

---

## Live AWS Execution Proofs (`ap-south-1`, Sensitive IDs Redacted)

### 1. AWS Step Functions Execution Graph
*Full end-to-end succeeded run: `AllocatePhones` -> `RunAllOTAs` (Dynamic Map + `Catch`) -> `AuditS3AndAlert`.*
![AWS Step Functions Graph](docs/screenshots/01-step-functions-graph.png)

### 2. Tailscale 3-Phone Residential Egress Mesh
*Three Android 5G devices connected as `Exit Node` peers (`Expiry disabled`) routing Fargate tasks over Indian 5G carriers.*
![Tailscale 3-Phone 5G Mesh](docs/screenshots/02-tailscale-5g-mesh.png)

### 3. CloudWatch Logs — Sidecar Handshake, 5G ASN Check & 30-Route Start
*Container waits on `127.0.0.1:1055`, confirms Chrome exits via `Reliance Jio` (`Country=IN`), checks S3 patch metadata, and starts the 30-route run.*
![CloudWatch 5G Verified](docs/screenshots/03-cloudwatch-5g-verified.jpg)

### 4. CloudWatch Logs — Exit Code `0` & Automated S3 Flush
*Completed 30-route run uploading the final CSV and execution log to S3 via the VPC Gateway Endpoint.*
![CloudWatch S3 Flush](docs/screenshots/04-cloudwatch-s3-flush.jpg)

### 5. S3 Data Lake Layout (`processed/`, `logs/`, `backup/`)
![S3 Data Lake Root](docs/screenshots/05-s3-data-lake-root.jpg)

### 6. Multi-OTA 30-Route CSV Outputs in S3 (`processed/2026-11-27/`)
![S3 Processed 30-Route CSVs](docs/screenshots/06-s3-processed-30routes.jpg)

### 7. GitHub Actions 4-Job CI/CD Pipeline (Passing in 31s)
![GitHub Actions CI/CD Green](docs/screenshots/07-github-actions-green.png)

---

## Repository Structure

```text
MoSPI-APIx/
├── .github/workflows/
│   └── ci_pipeline.yml              # 4-Job CI/CD: Secret Gate & Tests, Terraform Validate, Manual ECR Push, Rejected PR Sync
├── infra/core/                      # Layer 1 Terraform: Zero-NAT VPC, Public Subnets, Zero-Inbound SG, S3 Gateway Endpoint, ECR, IAM
├── infra-compute/                   # Layer 2 Terraform: ECS Fargate Spot, Tailscale Sidecar, Step Functions, EventBridge, SNS
│   ├── github_oidc.tf               # Keyless GitHub Actions OIDC Provider & Least-Privilege IAM Role (ECR Push + status.json)
│   └── lambda_helper.py             # Dynamic Exit-Node Allocator, Watchdog Resume Filter & S3 CSV Auditor
├── scraper-code/
│   ├── Dockerfile                   # Python 3.11 + Google Chrome + Playwright + Xvfb + Baked SHA-256 Hashes
│   ├── master_worker.py             # Fail-Closed 5G Check, S3 Patch Pull, IAM Credential Stripping, SIGTERM Trap & S3 Flush
│   ├── common/
│   │   ├── patch_validator.py       # Deterministic Python AST (ast.dump) Security Allowlist
│   │   ├── rules.py                 # Immutable Fare Accounting Judge & Route-Window Target Generator
│   │   └── orchestrator_core.py     # Self-Healing Loop with 60-Min Time Budget & AST Gate
│   └── tests/
│       └── test_guards.py           # 8 Unit Tests for rules.py & patch_validator.py
├── scripts/
│   └── demo_verify.py               # Cross-platform local AST exploit & 3-phone Lambda allocator demo
└── docs/screenshots/                # 7 Redacted AWS, Tailscale & GitHub Actions Production Proofs
```
